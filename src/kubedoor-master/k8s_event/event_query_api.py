#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
K8S事件查询API模块
提供K8S事件的高级查询接口

两个接口都直接 await 连接池(以前绕线程池 + 同步桥,菜单 6 条查询各占一个线程和一个连接)。
"""

from datetime import datetime
from aiohttp import web
from loguru import logger

import db
from utils import day_range
from .pg_event_client import MENU_FIELDS, build_events_query, build_menu_query, clamp_limit


def serialize_datetime_objects(data):
    """将数据中的datetime对象转换为字符串格式"""
    if isinstance(data, list):
        return [serialize_datetime_objects(item) for item in data]
    elif isinstance(data, tuple):
        return tuple(serialize_datetime_objects(item) for item in data)
    elif isinstance(data, dict):
        return {key: serialize_datetime_objects(value) for key, value in data.items()}
    elif isinstance(data, datetime):
        # timestamptz 由 asyncpg 解码成 UTC 时间,先转本地时区(容器 TZ=Asia/Shanghai)再格式化
        return data.astimezone().strftime('%Y-%m-%d %H:%M:%S')
    else:
        return data


def menu_options(values):
    """一个字段的菜单:第一项是 [全部],空值显示成 [空值](只出现一次),其余保持 SQL 里排好的顺序"""
    options = ["[全部]"]
    for value in values or []:
        value = value if value else "[空值]"
        if value not in options:
            options.append(value)
    return options


async def get_k8s_events_menu_options(request):
    """获取K8S事件查询的菜单选项"""
    try:
        # 获取查询参数
        k8s = request.query.get('k8s')
        start_time_str = request.query.get('start_time')
        end_time_str = request.query.get('end_time')
        namespace = request.query.get('namespace')  # 可选参数

        # 验证必填参数
        if not all([k8s, start_time_str, end_time_str]):
            return web.json_response({"code": 400, "message": "缺少必填参数: k8s, start_time, end_time"})
        try:
            start_ts, end_ts = day_range(start_time_str, end_time_str)
        except ValueError:
            return web.json_response({"code": 400, "message": "start_time / end_time 格式应为 YYYY-MM-DD"})

        sql, params = build_menu_query(k8s, start_ts, end_ts, namespace)
        row = await db.pg_fetchrow(sql, *params)
        menu = {out_key: menu_options(row[field] if row else None) for field, out_key in MENU_FIELDS}
        return web.json_response({"success": True, "data": menu})

    except Exception as e:
        logger.error(f"获取菜单选项失败: {e}")
        return web.json_response({"code": 500, "message": f"获取菜单选项失败: {str(e)}"})


def _pick(data, *names):
    """取第一个有值的参数:同一个参数前端和 AI 写法不同"""
    for name in names:
        value = data.get(name)
        if value not in (None, ''):
            return value
    return None


async def query_k8s_events_handler(request):
    """查询K8S事件接口"""
    try:
        # 获取请求体数据
        data = await request.json()

        # 验证必填参数
        required_fields = ['k8s', 'start_time', 'end_time', 'limit']
        for field in required_fields:
            if field not in data:
                return web.json_response({"code": 400, "message": f"缺少必填参数: {field}"})
        try:
            limit = clamp_limit(data['limit'])  # 最多 5000 条
        except (TypeError, ValueError):
            return web.json_response({"code": 400, "message": "limit 必须是整数"})

        sql, params = build_events_query(
            data['k8s'],
            data.get('start_time'),
            data.get('end_time'),
            limit,
            namespace=data.get('namespace'),
            count=data.get('count'),
            level=data.get('level'),
            kind=data.get('kind'),
            name=data.get('name'),
            reason=data.get('reason'),
            # 事件页传 reporting_component / reporting_instance,AI(event_history)和旧调用方传驼峰写法,两种都认。
            # 以前只认驼峰,事件页的「来源」「来源IP」筛选一直没生效
            reporting_component=_pick(data, 'reporting_component', 'reportingComponent'),
            reporting_instance=_pick(data, 'reporting_instance', 'reportingInstance'),
            message=data.get('message'),
            eventstatus=data.get('eventstatus'),
        )
        rows = await db.pg_fetch(sql, *params)

        # 序列化datetime对象
        serialized_result = serialize_datetime_objects([tuple(row) for row in rows])

        return web.json_response({"success": True, "data": serialized_result, "total": len(serialized_result)})

    except Exception as e:
        logger.error(f"查询K8S事件失败: {e}")
        return web.json_response({"code": 500, "message": f"查询失败: {str(e)}"})
