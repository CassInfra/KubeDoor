import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


spec = importlib.util.spec_from_file_location("ws_lifecycle", Path(__file__).parents[1] / "func_manager/ws_lifecycle.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class Monitor:
    def __init__(self):
        self.running = False

    async def start_monitoring(self):
        self.running = True

    async def stop_monitoring(self):
        self.running = False


@pytest.mark.asyncio
async def test_monitor_launcher_return_does_not_disconnect_but_closed_ws_cleans_tasks():
    monitor, closed = Monitor(), asyncio.Event()
    finished = []

    async def process(_):
        await closed.wait()

    async def heartbeat(_):
        try:
            await asyncio.Event().wait()
        finally:
            finished.append("heartbeat")

    async def health():
        try:
            await asyncio.Event().wait()
        finally:
            finished.append("health")

    task = asyncio.create_task(module.run_connection_tasks(None, monitor, process, heartbeat, health))
    await asyncio.sleep(0)
    assert monitor.running and not task.done()
    closed.set()
    await asyncio.wait_for(task, 1)
    assert set(finished) == {"heartbeat", "health"}
    assert not monitor.running


@pytest.mark.asyncio
async def test_cancelling_connection_supervisor_stops_monitor_and_children():
    monitor = Monitor()

    async def waiting(*args):
        await asyncio.Event().wait()

    task = asyncio.create_task(module.run_connection_tasks(None, monitor, waiting, waiting, waiting))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not monitor.running


class FakeWs:
    """aiohttp ClientWebSocketResponse 的替身:block 时发送卡住(模拟 master 不读),hang_close 时关闭握手卡住"""

    def __init__(self, messages=()):
        self.closed = False
        self.sent = []
        self.block = False
        self.hang_close = False
        self.messages = list(messages)

    async def send_str(self, data):
        if self.block:
            await asyncio.Event().wait()
        self.sent.append(data)

    async def close(self):
        if self.hang_close:
            await asyncio.Event().wait()
        self.closed = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.messages:
            raise StopAsyncIteration
        return self.messages.pop(0)


@pytest.mark.asyncio
async def test_send_timeout_marks_connection_broken():
    raw = FakeWs()
    conn = module.MasterConnection(raw, send_timeout=0.05, ack_timeout=30)
    await conn.send_json({"type": "heartbeat"})
    assert json.loads(raw.sent[0]) == {"type": "heartbeat"}
    assert not conn.closed
    conn.check_alive()

    raw.block = True  # master 不读了:发送卡在 drain 上
    with pytest.raises(ConnectionResetError):
        await conn.send_json({"type": "heartbeat"})
    assert conn.closed and conn.broken
    raw.block = False
    with pytest.raises(ConnectionResetError):  # 判定失效后立即失败,不会再卡住其它发送方
        await conn.send_str("x")
    assert len(raw.sent) == 1
    with pytest.raises(ConnectionResetError):  # 心跳任务据此断开重连
        conn.check_alive()


@pytest.mark.asyncio
async def test_ack_timeout_applies_only_after_master_acked(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    conn = module.MasterConnection(FakeWs(), send_timeout=1, ack_timeout=30)
    now[0] += 3600
    conn.check_alive()  # 旧版 master 从不回 ack:不启用这项判断
    conn.on_ack()
    now[0] += 29
    conn.check_alive()
    now[0] += 2  # 回过 ack 之后 30 秒以上没再回:master 没在处理这条连接
    with pytest.raises(ConnectionResetError):
        conn.check_alive()
    assert conn.closed


@pytest.mark.asyncio
async def test_close_is_bounded_and_iteration_is_delegated():
    raw = FakeWs(messages=["m1", "m2"])
    conn = module.MasterConnection(raw, send_timeout=1, ack_timeout=30)
    assert [msg async for msg in conn] == ["m1", "m2"]
    raw.hang_close = True  # 对端不读,关闭握手发不出去
    await asyncio.wait_for(conn.close(0.05), 1)


# ---------------------------------------------------------------------- 到 master 的 WebSocket 压缩(permessage-deflate)

import aiohttp  # noqa: E402
import pytest_asyncio  # noqa: E402
from aiohttp import WSCloseCode, WSMsgType, web  # noqa: E402

WS_MAX_MSG_SIZE = 16 * 1024 * 1024  # 和 agent、master 一致


@pytest.mark.parametrize("version,expected", [
    ("3.9.0", 0), ("3.12.15", 0), ("3.13.0", 0), ("3.13.1", 0),  # 发送被取消后压缩器状态会乱(#11725)
    ("3.13.2", 0), ("3.13.3", 0), ("3.13.5", 0), ("3.14.0", 0), ("3.14.1", 0),  # 3.13.3 实测先 ping/pong 再收压缩帧会断开
    ("3.14.2", 0), ("3.14.3", 0),  # 首帧是控制帧时把之后的压缩帧当协议错误(#13274)
    ("3.14.4", 15), ("3.14.5", 15), ("3.15.0", 15), ("4.0.0a1", 15),
])
def test_compress_is_requested_only_on_safe_aiohttp_versions(version, expected):
    assert module.ws_compress_wbits(version) == expected


def test_compress_defaults_to_the_installed_aiohttp():
    assert module.ws_compress_wbits() == module.ws_compress_wbits(aiohttp.__version__)


@pytest_asyncio.fixture(params=[True, False], ids=["master-accepts", "master-declines"])
async def master_ws(request):
    """和 master 的 websocket_handler 一样的服务端参数;master-declines 模拟不接受压缩的服务端(或去掉协商头的代理)"""
    state = SimpleNamespace(accepts=request.param, compress=None, received=[], errors=[])

    async def handler(req):
        ws = web.WebSocketResponse(max_msg_size=WS_MAX_MSG_SIZE, heartbeat=30, compress=state.accepts)
        await ws.prepare(req)
        state.compress = ws.compress
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                state.received.append(msg.data)
                if msg.data == "echo":
                    await ws.send_str(json.dumps({"type": "response", "response": {"data": ["x" * 100] * 10000}}))
            elif msg.type == WSMsgType.ERROR:
                state.errors.append(str(msg.data))
        return ws

    app = web.Application()
    app.router.add_get("/ws", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    state.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/ws"
    yield state
    await runner.cleanup()


def big_pod_list(rows):
    return json.dumps({"type": "response", "request_id": "1", "response": {"success": True, "data": [
        {"namespace": "ns", "name": f"web-7d9f8c6b5-{i:05d}", "status": "Running", "node_name": f"10.0.0.{i % 200}",
         "containers": [{"name": "app", "ready": True, "state": "Running", "restart_count": 0}]}
        for i in range(rows)
    ]}})


@pytest.mark.asyncio
async def test_compression_is_negotiated_or_falls_back_and_large_messages_arrive_intact(master_ws):
    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(master_ws.url, max_msg_size=WS_MAX_MSG_SIZE, heartbeat=20,
                                      compress=module.ws_compress_wbits()) as ws:
            # 本机 aiohttp 低于 3.14.4 时 agent 不请求压缩(见 ws_compress_wbits)
            expected = module.ws_compress_wbits() if master_ws.accepts else 0
            assert ws.compress == expected
            message = big_pod_list(30000)  # 约 5MB 的回包
            assert len(message) > 4 * 1024 * 1024
            await ws.send_str(message)
            await ws.send_str("echo")
            reply = await ws.receive(timeout=10)
            assert reply.type == WSMsgType.TEXT and len(json.loads(reply.data)["response"]["data"]) == 10000
    assert master_ws.compress == expected
    assert master_ws.received == [message, "echo"]


@pytest.mark.asyncio
async def test_message_size_limit_still_applies_to_the_uncompressed_size(master_ws):
    """压缩后只有几十 KB,但解开超过 16MB:master 和不压缩时一样按超限断开(agent 发送前按原文大小检查)"""
    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(master_ws.url, max_msg_size=WS_MAX_MSG_SIZE, heartbeat=20,
                                      compress=module.ws_compress_wbits()) as ws:
            await ws.send_str("a" * (WS_MAX_MSG_SIZE + 1))
            msg = await ws.receive(timeout=10)
            assert (msg.type, msg.data) == (WSMsgType.CLOSE, WSCloseCode.MESSAGE_TOO_BIG)
    assert master_ws.received == []
    assert len(master_ws.errors) == 1 and "exceeds" in master_ws.errors[0] and str(WS_MAX_MSG_SIZE) in master_ws.errors[0]


@pytest.mark.asyncio
async def test_compressed_frames_still_work_after_protocol_ping_pong(master_ws):
    """协议层心跳(ping/pong 控制帧不压缩)先于数据帧时,之后的压缩数据帧两个方向都正常(aiohttp #13274 的场景)"""
    if not module.ws_compress_wbits():
        # 只针对压缩;本机 aiohttp 不开压缩时跳过(3.13 上这个 0.1 秒心跳的场景不压缩也会断开)
        pytest.skip(f"aiohttp {aiohttp.__version__} 不开 WebSocket 压缩")
    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(master_ws.url, max_msg_size=WS_MAX_MSG_SIZE, heartbeat=0.1,
                                      compress=module.ws_compress_wbits()) as ws:
            await asyncio.sleep(0.35)  # 没有数据往来,agent 先 ping、master 回 pong
            assert not ws.closed
            await ws.send_str("echo")
            reply = await ws.receive(timeout=5)
            assert reply.type == WSMsgType.TEXT and json.loads(reply.data)["type"] == "response"
    assert master_ws.received == ["echo"]
