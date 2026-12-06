#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Top10 / 趋势统计查询接口(数据源:PostgreSQL)

「今天」按 PG 会话时区算(CURRENT_DATE),和改写前一样;时间条件写成范围
(>= 当天 00:00、< 次日 00:00),能走时间列上的索引。以前写成 列::date = CURRENT_DATE,
k8s_events(保留 90 天)/ k8s_pod_alert_days(保留 365 天)每次都全表扫描。

概览页每 30 秒刷新一次,开几个标签页就查几遍:结果按参数缓存 30 秒,同时到达的同参数请求只查一次。
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Any, List, Sequence

from aiohttp import web
from loguru import logger

import db
from auth import env_condition, principal_of
from func_manager.async_cache import AsyncTTLCache

CACHE_TTL = 30
_cache = AsyncTTLCache(ttl=CACHE_TTL, max_items=256)

# 会话时区的当天 [00:00, 次日 00:00)。CURRENT_DATE::timestamptz 是 stable 表达式,执行时只算一次,可以当索引扫描的边界
TODAY_START = "CURRENT_DATE::timestamptz"
TOMORROW_START = "(CURRENT_DATE + 1)::timestamptz"


def _serialize_value(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _rows_to_dicts(rows: Sequence[Sequence[Any]], columns: Sequence[str]) -> List[dict]:
    data: List[dict] = []
    for row in rows:
        item = {column: _serialize_value(row[idx]) for idx, column in enumerate(columns)}
        data.append(item)
    return data


def _build_exception_events_sql(env: str | None, principal=None) -> tuple[str, List[Any], List[str]]:
    # k8s_events 以 (eventuid, k8s) 唯一,每个事件只有一行,不需要再按 eventuid 去重
    # (以前用 row_number() 按 eventuid 取最新一条兜底,只在两个集群的事件 uid 相同时才有区别,
    # 却要把当天所有匹配行按 eventuid 排一次序)
    params: List[Any] = []
    env_filter = ""
    if env:
        params.append(env)
        env_filter = f"            AND k8s = ${len(params)}\n"
    if principal is not None:
        # 只统计当前用户能看到的集群(选了集群时鉴权已校验,这里兜底)
        visible = env_condition(principal, 'k8s', params)
        if visible:
            env_filter += f"            AND {visible}\n"
    # NULLIF:TOP10 的 count 全是 0 时占比给 NULL,不报除零错误
    sql = f"""
    SELECT
        k8s AS env,
        namespace,
        reason,
        kind,
        name,
        message,
        count,
        round(count::numeric / NULLIF(sum(count) OVER (), 0) * 100, 2) AS ratio_percent
    FROM
    (
        SELECT
            k8s,
            namespace,
            reason,
            kind,
            name,
            message,
            count
        FROM k8s_events
        WHERE
            lasttimestamp >= {TODAY_START}
            AND lasttimestamp < {TOMORROW_START}
            AND eventstatus != 'DELETED' AND level <> 'Normal'
{env_filter}        ORDER BY
            count DESC
        LIMIT 10
    ) t
    ORDER BY
        count DESC
    """
    columns = [
        "env",
        "namespace",
        "reason",
        "kind",
        "name",
        "message",
        "count",
        "ratio_percent",
    ]
    return sql, params, columns


def _build_pod_alerts_sql(env: str | None, principal=None) -> tuple[str, List[Any], List[str]]:
    # 一行是一个告警(fingerprint)在开始那天(start_time 的日期)的记录;告警持续时,kubedoor-alarm 每次重发
    # 都在原来那一行上更新 end_time,所以 end_time 可能比 start_time 晚好几天,也可能是 NULL(只触发过一次)。
    # 「今天还在告警」只能看 end_time:它的索引 idx_pod_alert_end_time 由 master 启动后在线创建(func_manager/online_index.py)
    params: List[Any] = []
    env_filter = ""
    if env:
        params.append(env)
        env_filter = f"            AND env = ${len(params)}\n"
    if principal is not None:
        # 只统计当前用户能看到的集群(选了集群时鉴权已校验,这里兜底)
        visible = env_condition(principal, 'env', params)
        if visible:
            env_filter += f"            AND {visible}\n"
    sql = f"""
    SELECT
        env,
        namespace,
        alert_name,
        pod,
        description,
        count_firing,
        round(count_firing::numeric / NULLIF(sum(count_firing) OVER (), 0) * 100, 2) AS ratio_percent
    FROM
    (
        SELECT
            env,
            namespace,
            alert_name,
            pod,
            description,
            count_firing
        FROM k8s_pod_alert_days
        WHERE
            (
                (end_time >= {TODAY_START} AND end_time < {TOMORROW_START})
                OR (start_time >= {TODAY_START} AND start_time < {TOMORROW_START})
            )
{env_filter}        ORDER BY
            count_firing DESC
        LIMIT 10
    ) t
    ORDER BY
        count_firing DESC
    """
    columns = ["env", "namespace", "alert_name", "pod", "description", "count_firing", "ratio_percent"]
    return sql, params, columns


def _build_alert_daily_sql(env: str | None, principal=None) -> tuple[str, List[Any], List[str]]:
    params: List[Any] = []
    env_filter = ""
    if env:
        params.append(env)
        env_filter = f"        AND env = ${len(params)}\n"
    if principal is not None:
        # 只统计当前用户能看到的集群(选了集群时鉴权已校验,这里兜底)
        visible = env_condition(principal, 'env', params)
        if visible:
            env_filter += f"        AND {visible}\n"
    # 按 start_time::date 分组,星期几也要从这个分组表达式上取,否则 PG 会报 GroupingError。
    # 过滤条件写成范围(最近 10 天:9 天前 00:00 到明天 00:00),分组照旧按会话时区的日期
    sql = f"""
    SELECT
        start_time::date AS day,
        CASE
            WHEN start_time::date = CURRENT_DATE THEN '今天'
            WHEN extract(isodow FROM start_time::date) = 1 THEN '周一'
            WHEN extract(isodow FROM start_time::date) = 2 THEN '周二'
            WHEN extract(isodow FROM start_time::date) = 3 THEN '周三'
            WHEN extract(isodow FROM start_time::date) = 4 THEN '周四'
            WHEN extract(isodow FROM start_time::date) = 5 THEN '周五'
            WHEN extract(isodow FROM start_time::date) = 6 THEN '周六'
            WHEN extract(isodow FROM start_time::date) = 7 THEN '周日'
        END AS day_label,
        sum(count_firing) AS daily_alert_count
    FROM k8s_pod_alert_days
    WHERE
        start_time >= (CURRENT_DATE - 9)::timestamptz
        AND start_time < {TOMORROW_START}
{env_filter}    GROUP BY
        start_time::date
    ORDER BY
        day ASC
    """
    columns = ["day", "day_label", "daily_alert_count"]
    return sql, params, columns


async def _query(kind, builder, request):
    """按 (统计项, 集群, 可见集群范围) 缓存:SQL 和参数只由这几样决定,可见范围相同的用户共用结果"""
    env = request.query.get("env") or ""
    principal = principal_of(request)
    sql, params, columns = builder(env, principal)
    key = (kind, env, principal.env_scope())

    async def load():
        # 直接 await 连接池(以前绕默认线程池 + 同步桥,每次占一个线程)
        rows = await db.pg_fetch(sql, *params)
        return _rows_to_dicts(rows, columns)

    return await _cache.get(key, load)


async def top10_events_handler(request: web.Request) -> web.Response:
    try:
        data = await _query("events", _build_exception_events_sql, request)
        return web.json_response({"success": True, "data": data})
    except Exception as exc:
        logger.error(f"查询异常事件TOP10失败: {exc}")
        return web.json_response({"message": str(exc)}, status=500)


async def top10_pod_alerts_handler(request: web.Request) -> web.Response:
    try:
        data = await _query("pod_alerts", _build_pod_alerts_sql, request)
        return web.json_response({"success": True, "data": data})
    except Exception as exc:
        logger.error(f"查询Pod告警TOP10失败: {exc}")
        return web.json_response({"message": str(exc)}, status=500)


async def alert_daily_stats_handler(request: web.Request) -> web.Response:
    try:
        data = await _query("alert_daily", _build_alert_daily_sql, request)
        return web.json_response({"success": True, "data": data})
    except Exception as exc:
        logger.error(f"查询每日告警统计失败: {exc}")
        return web.json_response({"message": str(exc)}, status=500)
