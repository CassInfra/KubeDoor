from __future__ import annotations

import json
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import asyncpg
from psycopg.conninfo import make_conninfo

from .domain import AIError, Identity, redact, redact_tool_arguments, redact_tool_rows


def plain(row):
    if row is None:
        return None
    if isinstance(row, (dict, asyncpg.Record)):
        return {k: plain(v) for k, v in dict(row).items()}
    if isinstance(row, (list, tuple)):
        return [plain(v) for v in row]
    if isinstance(row, uuid.UUID):
        return str(row)
    if isinstance(row, datetime):
        return row.isoformat()
    return row


def pg_options() -> dict:
    return {"host": os.getenv("PG_HOST", "localhost"), "port": int(os.getenv("PG_PORT", "5432")),
            "user": os.getenv("PG_USER", "kubedoor"), "password": os.getenv("PG_PASSWORD", ""),
            "database": os.getenv("PG_DATABASE", "kubedoor"),
            "ssl": os.getenv("PG_SSLMODE", "prefer")}


def pg_dsn() -> str:
    options = pg_options()
    options["dbname"] = options.pop("database")
    options["sslmode"] = options.pop("ssl")
    return make_conninfo(**options)


# 运行中补充：每个任务最多排队这么多条还没交给 AI 的
STEER_QUEUE_LIMIT = 10
STEER_ACTIVE = ("running", "waiting_approval")
# 任务终态：到这里就不再执行，写入本轮耗时（回复耗时 = 任务创建到结束的墙钟时间）
RUN_FINISHED = ("completed", "failed", "cancelled")
RUN_ELAPSED_SQL = (
    "GREATEST(1,floor(EXTRACT(epoch FROM (clock_timestamp()-created_at))*1000))::integer"
)
# 本任务还没落进任何一条消息 tools 里的动作：补充把一轮切成几段后，每段只带自己那段的工具卡片。
# 消息表没有 run_id 索引，先按任务所在的会话缩小范围（走 kubedoor_ai_messages_session），否则每次都全表扫描
UNASSIGNED_ACTIONS = (
    "SELECT a.id AS action_id,a.operation AS name,a.source,a.state,a.arguments,a.preview,a.result "
    "FROM kubedoor_ai_actions a WHERE a.run_id=$1::uuid AND NOT EXISTS ("
    "SELECT 1 FROM kubedoor_ai_messages m, jsonb_array_elements(CASE WHEN jsonb_typeof(m.tools)='array' "
    "THEN m.tools ELSE '[]'::jsonb END) t WHERE m.session_id=(SELECT r.session_id FROM kubedoor_ai_runs r WHERE r.id=$1::uuid) "
    "AND m.run_id=$1::uuid AND t->>'action_id'=a.id::text) "
    "ORDER BY a.created_at")
MESSAGE_COLUMNS = "id,session_id,run_id,role,content,scope,tools,memories,reasoning"


def message_args(run: dict, role: str, content: str, tools=None, memories=None, reasoning=None) -> tuple:
    """INSERT kubedoor_ai_messages(MESSAGE_COLUMNS) 的参数：工具卡片去掉凭证指纹，所有字段脱敏。"""
    tools = redact_tool_rows(tools) if tools else tools
    tools, content, memories, reasoning = redact(tools), redact(content), redact(memories or []), redact(reasoning or [])
    return (str(uuid.uuid4()), run["session_id"], run["id"], role, content, run["scope"], tools, memories, reasoning)


class Store:
    def __init__(self, pool):
        self.pool = pool

    @classmethod
    async def open(cls):
        async def codec(conn):
            await conn.set_type_codec("jsonb", schema="pg_catalog", encoder=json.dumps, decoder=json.loads)
        pool = await asyncpg.create_pool(**pg_options(), min_size=1, max_size=10, command_timeout=30, init=codec)
        store = cls(pool)
        await pool.execute(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
        return store

    async def fetch(self, sql, *args):
        return plain(await self.pool.fetch(sql, *args))

    async def one(self, sql, *args):
        return plain(await self.pool.fetchrow(sql, *args))

    async def execute(self, sql, *args):
        return await self.pool.execute(sql, *args)

    @asynccontextmanager
    async def transaction(self):
        """One connection inside a transaction, with the same one/fetch/execute helpers."""
        async with self.pool.acquire() as conn, conn.transaction():
            yield Transaction(conn)

    async def session(self, sid: str, identity: Identity, channel="web", include_deleted=False, admin=False):
        """admin=True 时不按用户名过滤（系统管理员查看所有会话）；include_deleted=True 时连软删除的也返回。"""
        if admin:
            sql = "SELECT * FROM kubedoor_ai_sessions WHERE id=$1::uuid AND channel='web'"
            if not include_deleted:
                sql += " AND deleted_at IS NULL"
            row = await self.one(sql, sid)
        elif channel == "web":
            sql = "SELECT * FROM kubedoor_ai_sessions WHERE id=$1::uuid AND username=$2 AND channel='web'"
            if not include_deleted:
                sql += " AND deleted_at IS NULL"
            row = await self.one(sql, sid, identity.username)
        else:
            row = await self.one("SELECT * FROM kubedoor_ai_sessions WHERE id=$1::uuid AND username=$2 AND channel=$3", sid, identity.username, channel)
        if not row:
            raise AIError("会话不存在", 404, "not_found")
        return row

    async def run(self, rid: str, identity: Identity):
        row = await self.one("SELECT * FROM kubedoor_ai_runs WHERE id=$1::uuid AND username=$2", rid, identity.username)
        if not row:
            raise AIError("任务不存在", 404, "not_found")
        return row

    async def event(self, rid: str, kind: str, data: dict):
        async with self.pool.acquire() as conn, conn.transaction():
            seq = await conn.fetchval("UPDATE kubedoor_ai_runs SET event_seq=event_seq+1,updated_at=now() WHERE id=$1::uuid RETURNING event_seq", rid)
            if seq is None:
                return None
            clean = redact(data)
            await conn.execute("INSERT INTO kubedoor_ai_events(run_id,seq,type,data) VALUES($1::uuid,$2,$3,$4)", rid, seq, kind, clean)
            return {"seq": seq, "type": kind, "data": clean}

    async def status(self, rid: str, status: str, error: str | None = None):
        if status in RUN_FINISHED:
            await self.execute("UPDATE kubedoor_ai_runs SET status=$2,error=$3,updated_at=now(),"
                               f"elapsed_ms=COALESCE(elapsed_ms,{RUN_ELAPSED_SQL}) WHERE id=$1::uuid", rid, status, error)
        else:
            await self.execute("UPDATE kubedoor_ai_runs SET status=$2,error=$3,updated_at=now() WHERE id=$1::uuid", rid, status, error)
        await self.event(rid, "status", {"status": status, "error": error})

    async def message(self, run: dict, role: str, content: str, tools=None, memories=None, reasoning=None):
        row = await self.one(f"INSERT INTO kubedoor_ai_messages({MESSAGE_COLUMNS}) VALUES($1::uuid,$2::uuid,$3::uuid,$4,$5,$6,$7,$8,$9) RETURNING *",
                             *message_args(run, role, content, tools, memories, reasoning))
        await self.execute("UPDATE kubedoor_ai_sessions SET updated_at=now() WHERE id=$1::uuid", run["session_id"])
        return row

    # ---- 运行中补充（网页 AI 执行中发的消息，kind='steer'）----

    async def add_steer(self, run: dict, mid: str, content: str):
        """收一条补充。锁住任务行：进行中（running / waiting_approval）且没有请求停止才收，每个任务最多排队
        STEER_QUEUE_LIMIT 条。同一个消息 id 再来一次原样返回（前端重试）。返回 (消息行, 是否新建)。

        轮末的 finish_turn 锁同一行，所以「刚完成」和「收进补充」不会交错：要么补充先进、被带进轮末开的新一轮，
        要么任务先完成、这里报 run_finished（前端等这一轮结束后改成正常发送）。
        """
        async with self.pool.acquire() as conn, conn.transaction():
            existing = await conn.fetchrow("SELECT * FROM kubedoor_ai_messages WHERE id=$1::uuid", mid)
            if existing is None:
                state = await conn.fetchrow("SELECT status,cancel_requested FROM kubedoor_ai_runs WHERE id=$1::uuid FOR UPDATE", run["id"])
                if not state or state["status"] not in STEER_ACTIVE or state["cancel_requested"]:
                    raise AIError("这一轮已经结束，请作为新的问题发送", 409, "run_finished")
                queued = await conn.fetchval(
                    "SELECT count(*) FROM kubedoor_ai_messages WHERE session_id=$1::uuid AND run_id=$2::uuid AND steer_state='queued'",
                    run["session_id"], run["id"])
                if queued >= STEER_QUEUE_LIMIT:
                    raise AIError(f"还有 {queued} 条补充没交给 AI，请等 AI 读取后再发", 409, "too_many_queued")
                row = await conn.fetchrow(
                    f"INSERT INTO kubedoor_ai_messages({MESSAGE_COLUMNS},kind,steer_state,queued_at) "
                    "VALUES($1::uuid,$2::uuid,$3::uuid,'user',$4,$5,NULL,'[]','[]','steer','queued',now()) "
                    "ON CONFLICT (id) DO NOTHING RETURNING *",
                    mid, run["session_id"], run["id"], redact(content), run["scope"])
                if row is not None:
                    await conn.execute("UPDATE kubedoor_ai_sessions SET updated_at=now() WHERE id=$1::uuid", run["session_id"])
                    return plain(row), True
                existing = await conn.fetchrow("SELECT * FROM kubedoor_ai_messages WHERE id=$1::uuid", mid)
        if not existing or str(existing["run_id"]) != str(run["id"]) or existing["kind"] != "steer":
            raise AIError("消息 id 已被占用，请重新发送", 400, "invalid_request")
        return plain(existing), False

    async def withdraw_steer(self, run: dict, mid: str):
        """撤回一条还没交给 AI 的补充；已送达或未送达的返回 None。和领取用的 UPDATE 由行锁互斥。"""
        return await self.one("DELETE FROM kubedoor_ai_messages WHERE id=$1::uuid AND run_id=$2::uuid AND kind='steer' "
                              "AND steer_state='queued' RETURNING id", mid, run["id"])

    async def queued_steers(self, run: dict):
        return await self.fetch("SELECT * FROM kubedoor_ai_messages WHERE session_id=$1::uuid AND run_id=$2::uuid "
                                "AND steer_state='queued' ORDER BY queued_at,id", run["session_id"], run["id"])

    async def steer_resume_seq(self, rid: str) -> int:
        """最后一次把补充交给 AI 的事件序号：这之前的输出都已落成消息，前端恢复时从这之后重放事件。"""
        row = await self.one("SELECT COALESCE(max(seq),0) AS seq FROM kubedoor_ai_events WHERE run_id=$1::uuid AND type='steer'", rid)
        return int((row or {}).get("seq") or 0)

    async def _locked_steers(self, conn, run):
        return [row["id"] for row in await conn.fetch(
            "SELECT id FROM kubedoor_ai_messages WHERE session_id=$1::uuid AND run_id=$2::uuid AND steer_state='queued' "
            "ORDER BY queued_at,id FOR UPDATE", run["session_id"], run["id"])]

    async def _deliver(self, conn, run, ids, after=None):
        """补充改成 delivered，created_at 排在 after 那条消息之后（没有就是现在），逐条 +1 微秒保持发送顺序。"""
        rows = await conn.fetch(
            "WITH base AS (SELECT COALESCE((SELECT created_at FROM kubedoor_ai_messages WHERE id=$2::uuid), clock_timestamp()) AS t), "
            "ordered AS (SELECT id, row_number() OVER (ORDER BY queued_at,id) AS n FROM kubedoor_ai_messages WHERE id=ANY($1::uuid[])) "
            "UPDATE kubedoor_ai_messages m SET steer_state='delivered',created_at=base.t + ordered.n * interval '1 microsecond' "
            "FROM ordered, base WHERE m.id=ordered.id RETURNING m.*", ids, after)
        await conn.execute("UPDATE kubedoor_ai_sessions SET updated_at=now() WHERE id=$1::uuid", run["session_id"])
        # 按真实时间排（plain 之后是字符串，微秒为 0 时 isoformat 会省略小数部分）
        return plain(sorted(rows, key=lambda row: (row["created_at"], str(row["id"]))))

    async def claim_steers(self, run: dict, segment: dict | None = None):
        """把排队中的补充交给 AI（SteeringMiddleware 在主 Agent 每次调模型前调用）。

        一个事务：锁住排队的补充；有的话先把 segment（这之前的输出：content、reasoning；工具卡片取本任务还没落库的
        动作）落成一条助手消息，再把补充改成 delivered、排在这条消息之后。三样都为空时不写助手消息。
        返回 (助手消息行或 None, 补充行列表)；没有排队的补充时什么都不写，返回 (None, [])。
        """
        async with self.pool.acquire() as conn, conn.transaction():
            ids = await self._locked_steers(conn, run)
            if not ids:
                return None, []
            saved = None
            if segment is not None:
                tools = plain(await conn.fetch(UNASSIGNED_ACTIONS, run["id"]))
                content, reasoning = segment.get("content") or "", segment.get("reasoning") or []
                if content.strip() or tools or reasoning:
                    saved = await conn.fetchrow(
                        f"INSERT INTO kubedoor_ai_messages({MESSAGE_COLUMNS},created_at) "
                        "VALUES($1::uuid,$2::uuid,$3::uuid,$4,$5,$6,$7,$8,$9,clock_timestamp()) RETURNING *",
                        *message_args(run, "assistant", content, tools, reasoning=reasoning))
            rows = await self._deliver(conn, run, ids, saved["id"] if saved else None)
        return plain(saved), rows

    async def finish_turn(self, run: dict, switch_env: str | None = None, promote: bool = True):
        """网页对话一轮正常结束（run_graph 落完最终回答之后）。一个事务：锁住任务行；已经请求停止的什么都不改、
        返回 None（run_graph 按停止处理）；否则改成 completed（顺带写 switch_env），再把这一轮结束时还没交给 AI 的
        补充转成新的一轮（_promote；promote=False 时标成 dropped）。

        收补充的接口（add_steer）锁同一行，所以「刚完成」和「收进补充」不会交错：要么补充先进、被带进新的一轮，
        要么这里先完成、那边报 run_finished。不发事件，返回 {"next": {"run", "message"} 或 None, "dropped": [id...]}，
        由 run_graph 按 steer_dropped → status → done 的顺序发出。
        """
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow("SELECT cancel_requested FROM kubedoor_ai_runs WHERE id=$1::uuid FOR UPDATE", run["id"])
            if row is None or row["cancel_requested"]:
                return None
            await conn.execute("UPDATE kubedoor_ai_runs SET status='completed',error=NULL,switch_env=COALESCE($2,switch_env),"
                               f"updated_at=now(),elapsed_ms=COALESCE(elapsed_ms,{RUN_ELAPSED_SQL}) WHERE id=$1::uuid", run["id"], switch_env)
            if not promote:
                rows = await conn.fetch("UPDATE kubedoor_ai_messages SET steer_state='dropped' WHERE session_id=$1::uuid "
                                        "AND run_id=$2::uuid AND steer_state='queued' RETURNING id", run["session_id"], run["id"])
                return {"next": None, "dropped": [str(row["id"]) for row in rows]}
            promoted = await self._promote(conn, run) or {}
            return {"next": promoted if promoted.get("run") else None, "dropped": promoted.get("dropped", [])}

    async def promote_steers(self, run: dict):
        """「立即发送」：这一轮停下之后（Runtime.cancel(keep_steers=True)），锁住任务行把排队的补充转成新的一轮。
        返回值同 _promote；任务还没停下（比如刚好被批准恢复执行）时报 409 run_active，补充不动。"""
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow("SELECT status FROM kubedoor_ai_runs WHERE id=$1::uuid FOR UPDATE", run["id"])
            if row is None:
                return None
            if row["status"] in STEER_ACTIVE:
                raise AIError("这一轮还没有停下来，请稍后再试", 409, "run_active")
            return await self._promote(conn, run)

    async def _promote(self, conn, run: dict):
        """把排队的补充转成新的一轮。调用方已经在事务里锁住旧任务行，而且旧任务已经不是 running / waiting_approval
        （唯一索引 kubedoor_ai_one_active_run：新任务一定在旧任务改成终态之后 INSERT，同一事务里先 UPDATE 再 INSERT 可以）。

        新任务沿用旧任务的会话、账号、权限、范围、Skills 和提示词版本（在 SQL 里取，不经过读出来的字符串）；第一条补充
        改成新任务的提问：id 不变（前端据此把排队区那条换成对话里的提问），内容是全部补充按发送顺序用空行连接，
        created_at 取 clock_timestamp()，排在旧任务最后一条消息之后；其余补充删除。新任务的用户消息在检查点里的 id
        由 run_graph 固定为 user-<新任务 id>，本轮上下文块也由它按新任务生成。
        返回 {"run": 新任务, "message": 新提问}（plain 之后）；没有排队的补充返回 None；会话里已经有别的进行中
        任务时补充没处可去，标成 dropped，返回 {"dropped": [id...]}。
        """
        rows = await conn.fetch(
            "SELECT id,content FROM kubedoor_ai_messages WHERE session_id=$1::uuid AND run_id=$2::uuid AND steer_state='queued' "
            "ORDER BY queued_at,id FOR UPDATE", run["session_id"], run["id"])
        if not rows:
            return None
        ids = [row["id"] for row in rows]
        new_id = str(uuid.uuid4())
        try:
            async with conn.transaction():   # savepoint：撞唯一索引时只回滚这一步
                new_run = await conn.fetchrow(
                    "INSERT INTO kubedoor_ai_runs(id,session_id,username,permission,status,scope,origin,skill_ids,"
                    "idempotency_key,rewindable,prompt_hash) SELECT $2::uuid,session_id,username,permission,'running',scope,"
                    "'chat',skill_ids,NULL,true,prompt_hash FROM kubedoor_ai_runs WHERE id=$1::uuid RETURNING *",
                    run["id"], new_id)
        except asyncpg.UniqueViolationError:
            dropped = await conn.fetch("UPDATE kubedoor_ai_messages SET steer_state='dropped' WHERE id=ANY($1::uuid[]) "
                                       "RETURNING id", ids)
            return {"dropped": [str(row["id"]) for row in dropped]}
        if new_run is None:
            return None
        question = await conn.fetchrow(
            "UPDATE kubedoor_ai_messages SET run_id=$2::uuid,kind=NULL,steer_state=NULL,queued_at=NULL,content=$3,"
            "created_at=clock_timestamp() WHERE id=$1::uuid RETURNING *",
            ids[0], new_id, "\n\n".join(row["content"] for row in rows))
        if len(ids) > 1:
            await conn.execute("DELETE FROM kubedoor_ai_messages WHERE id=ANY($1::uuid[])", ids[1:])
        await conn.execute("UPDATE kubedoor_ai_sessions SET updated_at=now() WHERE id=$1::uuid", run["session_id"])
        return {"run": plain(new_run), "message": plain(question)}

    async def drop_steers(self, run: dict):
        """任务停止 / 失败时还没交给 AI 的补充改成 dropped（未送达），返回它们的 id。"""
        rows = await self.fetch("UPDATE kubedoor_ai_messages SET steer_state='dropped' WHERE session_id=$1::uuid AND run_id=$2::uuid "
                                "AND steer_state='queued' RETURNING id", run["session_id"], run["id"])
        return [row["id"] for row in rows]

    async def connection(self, env):
        return await self.one("SELECT * FROM kubedoor_ai_connections WHERE env=$1", env)

    async def summaries(self):
        return await self.fetch("SELECT env,true AS configured,context,test_status,tested_at,revision,origin FROM kubedoor_ai_connections ORDER BY env")

    async def pending(self, rid):
        rows = await self.fetch("SELECT * FROM kubedoor_ai_actions WHERE run_id=$1::uuid AND state='pending' ORDER BY created_at", rid)
        return redact([{"action_id": r["id"], "name": r["operation"], "tool": r["operation"], "source": r["source"], "arguments": redact_tool_arguments(r["operation"], r["arguments"]), "preview": {k: v for k, v in r["preview"].items() if k != "credential_fingerprint"}, "diff": r["preview"].get("diff"), "command": r["preview"].get("command"), "expires_at": r["expires_at"],
                        "approval_fixed": bool(r.get("approval_fixed")), "ops": r.get("ops") or []} for r in rows])

    async def recover(self):
        """A dispatched mutation is uncertain after a crash, never replay it."""
        await self.execute("UPDATE kubedoor_ai_actions SET state='unknown',result=$1,updated_at=now() WHERE state='dispatching'", {"success": False, "error": {"code": "outcome_unknown", "message": "服务重启时请求已经发出，请查询实际资源状态；不会自动重试。"}})
        rows = await self.fetch("UPDATE kubedoor_ai_runs SET status='failed',error='服务重启，执行结果需要重新核验',updated_at=now() WHERE status='running' RETURNING id,session_id")
        for row in rows:
            # 这些任务不会再继续：还没交给 AI 的补充标成未送达（等待批准的任务不动，批准后照常交给 AI）
            dropped = await self.drop_steers(row)
            if dropped:
                await self.event(row["id"], "steer_dropped", {"ids": dropped})
            await self.event(row["id"], "error", {"code": "runtime_restarted", "message": "服务重启，任务已停止；已提交修改请重新核验。"})
            await self.event(row["id"], "done", {"status": "failed"})

    async def close(self):
        await self.pool.close()


class Transaction:
    def __init__(self, conn):
        self.conn = conn

    async def fetch(self, sql, *args):
        return plain(await self.conn.fetch(sql, *args))

    async def one(self, sql, *args):
        return plain(await self.conn.fetchrow(sql, *args))

    async def execute(self, sql, *args):
        return await self.conn.execute(sql, *args)
