"""QQPilot WebSocket 模式的端到端集成测试。

用真实的 WebSocket 服务器模拟 QQPilot：客户端连上后推送 ``NewMessage``，
收到 ``SendMessage`` 后回 ``{"ok": true}``。这样能覆盖真实连接、请求响应
配对、以及「推送 → 注入 MaiBot → 回复发回」这条完整链路。
"""

import asyncio
import base64
import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest

from QQPilotAdapter.plugin import QQPilotPlugin

pytest.importorskip("websockets")

from websockets.asyncio.server import serve  # noqa: E402

PNG_1X1 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
    "/x8AAusB9Y9ZQmcAAAAASUVORK5CYII="
)


class FakePaths:
    def __init__(self, root: Path) -> None:
        self.data_dir = root / "data"
        self.runtime_dir = root / "runtime"


class FakeContext:
    def __init__(self, root: Path, gateway: "FakeGateway") -> None:
        self.paths = FakePaths(root)
        self.gateway = gateway
        self.logger = logging.getLogger("test.qqpilot")


class FakeGateway:
    """记录入站消息，并模拟 MaiBot 异步产生回复。"""

    def __init__(
        self,
        plugin: QQPilotPlugin,
        *,
        auto_reply: bool = True,
        reply_parts: Optional[List[List[Dict[str, Any]]]] = None,
    ) -> None:
        self.plugin = plugin
        self.auto_reply = auto_reply
        self.reply_parts = reply_parts or [
            [{"type": "text", "data": {"text": "你好呀"}}],
            [
                {"type": "text", "data": {"text": "第二条"}},
                {"type": "image", "data": "", "binary_data_base64": PNG_1X1},
            ],
        ]
        self.ready = False
        self.messages: List[Dict[str, Any]] = []

    async def update_state(self, **kwargs: Any) -> bool:
        self.ready = bool(kwargs.get("ready"))
        return True

    async def route_message(self, **kwargs: Any) -> bool:
        message = kwargs["message"]
        self.messages.append(message)
        if self.auto_reply:
            asyncio.create_task(self._reply_later(message))
        return True

    async def _reply_later(self, inbound: Dict[str, Any]) -> None:
        message_info = inbound["message_info"]
        for index, parts in enumerate(self.reply_parts):
            await asyncio.sleep(0.05)
            await self.plugin.send_to_platform(
                {
                    "message_info": message_info,
                    "raw_message": parts,
                }
            )


class FakeQQPilotServer:
    """模拟 QQPilot 的 WebSocket 服务器。

    对齐上游的鉴权行为：设置了 ``required_api_key`` 时，缺少或写错
    ``authorization`` 的请求一律回 ``{"ok": false, "why": "未验证"}``，
    并且鉴权通过之前不会推送 ``NewMessage``。
    """

    def __init__(self, required_api_key: str = "") -> None:
        self.required_api_key = required_api_key
        self.received: List[Dict[str, Any]] = []
        self.connections: List[Any] = []
        self.initial_pushes: List[Dict[str, Any]] = []
        self._server: Any = None

    async def start(self) -> int:
        self._server = await serve(self._handler, "127.0.0.1", 0)
        return int(self._server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def push(self, payload: Dict[str, Any]) -> None:
        for connection in list(self.connections):
            await connection.send(json.dumps(payload, ensure_ascii=False))

    async def _send_pushes(self, websocket: Any) -> None:
        for payload in self.initial_pushes:
            await websocket.send(json.dumps(payload, ensure_ascii=False))

    async def _handler(self, websocket: Any) -> None:
        self.connections.append(websocket)
        authorized = not self.required_api_key
        try:
            if authorized:
                await self._send_pushes(websocket)
            async for raw in websocket:
                payload = json.loads(raw)
                self.received.append(payload)
                if self.required_api_key and payload.get("authorization") != self.required_api_key:
                    await websocket.send(json.dumps({"ok": False, "why": "未验证"}))
                    continue
                if not authorized:
                    authorized = True
                    await self._send_pushes(websocket)
                await websocket.send(json.dumps({"ok": True}))
        except Exception:  # pragma: no cover - 连接被关闭时正常退出
            pass


def build_plugin(
    tmp_path: Path,
    url: str,
    *,
    reply_timeout: float = 10.0,
    idle_timeout: float = 0.5,
    auto_reply: bool = True,
    reply_parts: Optional[List[List[Dict[str, Any]]]] = None,
    skip_own_messages: bool = True,
    auth_token: str = "",
    server_auth_token: str = "",
) -> tuple[QQPilotPlugin, FakeGateway]:
    plugin = QQPilotPlugin()
    gateway = FakeGateway(plugin, auto_reply=auto_reply, reply_parts=reply_parts)
    plugin.set_plugin_config(
        {
            "plugin": {"enabled": True, "account_id": "test", "config_version": "3.5.0"},
            "server": {
                "host": "127.0.0.1",
                "port": 0,
                "auth_token": server_auth_token,
                "max_body_mb": 8,
            },
            "websocket": {
                "enabled": True,
                "url": url,
                "auth_token": auth_token,
                "connect_timeout_sec": 5.0,
                "request_timeout_sec": 5.0,
                "reconnect_min_sec": 0.5,
                "reconnect_max_sec": 2.0,
                "max_concurrent_chats": 2,
                "skip_own_messages": skip_own_messages,
            },
            "reply": {"total_timeout_sec": reply_timeout, "idle_timeout_sec": idle_timeout},
            "helper": {
                "qqpilot_dir": "",
                "use_get_chat_name": True,
                "use_upload_files": True,
                "timeout_sec": 5.0,
            },
            "attachment": {
                "max_reply_images": 4,
                "max_reply_audios": 4,
                "max_reply_files": 4,
            },
        }
    )
    plugin._set_context(FakeContext(tmp_path, gateway))  # type: ignore[arg-type]
    return plugin, gateway


async def wait_until(
    predicate: Callable[[], Any],
    *,
    timeout: float = 10.0,
    interval: float = 0.05,
) -> Any:
    """轮询等待条件成立，返回其结果；超时返回 None。"""

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        value = predicate()
        if value:
            return value
        await asyncio.sleep(interval)
    return None


def _send_messages(server: FakeQQPilotServer) -> List[Dict[str, Any]]:
    return [item for item in server.received if item.get("operation") == "SendMessage"]


def _new_message(
    chat_name: str,
    username: str,
    content: str,
    *,
    own: bool = False,
    timestamp: str = "2026-10-17T10:00:00.1300132+08:00",
    images: Optional[List[str]] = None,
) -> Dict[str, Any]:
    return {
        "operation": "NewMessage",
        "chatName": chat_name,
        "messages": [
            {
                "time": timestamp,
                "name": username,
                "realName": username,
                "content": content,
                "ownByMySelf": own,
                "image": images or [],
            }
        ],
    }


def test_websocket_push_is_injected_and_reply_is_sent_back(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = FakeQQPilotServer()
        server.initial_pushes = [_new_message("测试群 (8)", "Alice", "大家好")]
        port = await server.start()
        plugin, gateway = build_plugin(tmp_path, f"ws://127.0.0.1:{port}")
        await plugin.on_load()
        try:
            sent = await wait_until(lambda: (_send_messages(server) or None) if len(_send_messages(server)) >= 2 else None)
            assert sent is not None, "没有收到 SendMessage"

            first, second = sent
            # identifier 必须是 QQPilot 会话列表里的原始标题（含人数后缀）。
            assert first["identifier"] == "测试群 (8)"
            assert first["messages"][0]["content"] == "你好呀"

            # 每段回复各发一次请求，等价于 HTTP 模式下的 [[NEXT]] 分隔。
            assert len(first["messages"]) == 1
            assert second["messages"][0]["content"] == "第二条"
            assert second["messages"][0]["image"][0].startswith("data:image/png;base64,")

            # 聊天标题直接决定群会话，不再需要 OCR。
            assert len(gateway.messages) == 1
            group_info = gateway.messages[0]["message_info"]["group_info"]
            expected_id = "qqpilot_group_" + hashlib.sha256("测试群".casefold().encode("utf-8")).hexdigest()[:16]
            assert group_info["group_id"] == expected_id
            assert group_info["group_name"] == "测试群"
            assert gateway.messages[0]["raw_message"][0]["data"]["text"] == "大家好"
        finally:
            await plugin.on_unload()
            await server.stop()

    asyncio.run(scenario())


def test_websocket_duplicate_push_is_deduplicated(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = FakeQQPilotServer()
        push = _new_message("测试群 (8)", "Alice", "大家好")
        server.initial_pushes = [push, push]
        port = await server.start()
        plugin, gateway = build_plugin(tmp_path, f"ws://127.0.0.1:{port}")
        await plugin.on_load()
        try:
            await wait_until(lambda: _send_messages(server) or None)
            await asyncio.sleep(0.5)
            # QQPilot 不去重，同一份上下文会被反复推送，插件必须自己去重。
            assert len(gateway.messages) == 1
        finally:
            await plugin.on_unload()
            await server.stop()

    asyncio.run(scenario())


def test_websocket_own_messages_are_not_injected(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = FakeQQPilotServer()
        server.initial_pushes = [_new_message("测试群 (8)", "我", "自己发的", own=True)]
        port = await server.start()
        plugin, gateway = build_plugin(tmp_path, f"ws://127.0.0.1:{port}")
        await plugin.on_load()
        try:
            await asyncio.sleep(0.8)
            assert gateway.messages == []
            assert _send_messages(server) == []
        finally:
            await plugin.on_unload()
            await server.stop()

    asyncio.run(scenario())


def test_websocket_images_from_push_reach_maibot(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = FakeQQPilotServer()
        server.initial_pushes = [_new_message("测试群 (8)", "Alice", "看图", images=[PNG_1X1])]
        port = await server.start()
        plugin, gateway = build_plugin(tmp_path, f"ws://127.0.0.1:{port}")
        await plugin.on_load()
        try:
            await wait_until(lambda: gateway.messages or None)
            segments = gateway.messages[0]["raw_message"]
            types = [segment["type"] for segment in segments]
            # 1x1 的 PNG 被判定为表情包，与 HTTP 模式一致。
            assert types == ["text", "emoji"]
            assert gateway.messages[0]["is_emoji"] is True
        finally:
            await plugin.on_unload()
            await server.stop()

    asyncio.run(scenario())


def test_websocket_private_chat_reply_returns_to_right_chat(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = FakeQQPilotServer()
        # 私聊在 QQ 会话列表里没有人数后缀。
        server.initial_pushes = [_new_message("Alice", "Alice", "在吗")]
        port = await server.start()
        plugin, gateway = build_plugin(tmp_path, f"ws://127.0.0.1:{port}")
        await plugin.on_load()
        try:
            sent = await wait_until(lambda: _send_messages(server) or None)
            assert sent is not None, "没有收到 SendMessage"
            assert sent[0]["identifier"] == "Alice"
            assert sent[0]["messages"][0]["content"] == "你好呀"

            # 单个参与者且没有人数标记时按私聊处理，不带 group_info。
            assert len(gateway.messages) == 1
            assert "group_info" not in gateway.messages[0]["message_info"]
            assert gateway.messages[0]["message_info"]["user_info"]["user_nickname"] == "Alice"
        finally:
            await plugin.on_unload()
            await server.stop()

    asyncio.run(scenario())


def test_websocket_get_chat_names_request_is_answered(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = FakeQQPilotServer()
        port = await server.start()
        plugin, _ = build_plugin(tmp_path, f"ws://127.0.0.1:{port}")
        await plugin.on_load()
        try:
            requests = await wait_until(
                lambda: [item for item in server.received if item.get("operation") == "GetChatNames"] or None
            )
            assert requests is not None
        finally:
            await plugin.on_unload()
            await server.stop()

    asyncio.run(scenario())




def test_websocket_auth_token_is_attached_to_every_request(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = FakeQQPilotServer(required_api_key="secret")
        server.initial_pushes = [_new_message("测试群 (8)", "Alice", "大家好")]
        port = await server.start()
        plugin, gateway = build_plugin(tmp_path, f"ws://127.0.0.1:{port}", auth_token="secret")
        await plugin.on_load()
        try:
            sent = await wait_until(lambda: _send_messages(server) or None)
            assert sent is not None, "没有收到 SendMessage"
            assert sent[0]["messages"][0]["content"] == "你好呀"
            assert len(gateway.messages) == 1

            # 每一个请求都要带 authorization，包括握手用的 GetChatNames 与 SendMessage。
            assert server.received
            for payload in server.received:
                assert payload.get("authorization") == "secret"
        finally:
            await plugin.on_unload()
            await server.stop()

    asyncio.run(scenario())


def test_websocket_wrong_auth_token_is_rejected(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = FakeQQPilotServer(required_api_key="secret")
        server.initial_pushes = [_new_message("测试群 (8)", "Alice", "大家好")]
        port = await server.start()
        plugin, gateway = build_plugin(tmp_path, f"ws://127.0.0.1:{port}", auth_token="wrong")
        await plugin.on_load()
        try:
            await asyncio.sleep(1.0)
            # 鉴权没过：服务端既不推送也不处理请求。
            assert gateway.messages == []
            assert _send_messages(server) == []
            assert server.received
            assert all(item.get("authorization") == "wrong" for item in server.received)
        finally:
            await plugin.on_unload()
            await server.stop()

    asyncio.run(scenario())


def test_websocket_auth_token_falls_back_to_server_token(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = FakeQQPilotServer(required_api_key="shared")
        server.initial_pushes = [_new_message("测试群 (8)", "Alice", "大家好")]
        port = await server.start()
        plugin, _ = build_plugin(
            tmp_path,
            f"ws://127.0.0.1:{port}",
            auth_token="",
            server_auth_token="shared",
        )
        await plugin.on_load()
        try:
            sent = await wait_until(lambda: _send_messages(server) or None)
            assert sent is not None
            assert all(item.get("authorization") == "shared" for item in server.received)
        finally:
            await plugin.on_unload()
            await server.stop()

    asyncio.run(scenario())

def test_websocket_disabled_keeps_http_mode_only(tmp_path: Path) -> None:
    async def scenario() -> None:
        plugin, _ = build_plugin(tmp_path, "ws://127.0.0.1:1", reply_timeout=1.0)
        disabled = plugin.get_plugin_config_data()
        disabled["websocket"]["enabled"] = False
        await plugin.on_config_update("self", disabled, "3.5.0")
        try:
            assert plugin._ws_client is None
            assert plugin.is_ready
        finally:
            await plugin.on_unload()

    asyncio.run(scenario())


def test_websocket_reply_without_pending_request_is_still_sent(tmp_path: Path) -> None:
    """WebSocket 是双向通道：没有等待中的请求也要把回复推回会话。"""

    async def scenario() -> None:
        server = FakeQQPilotServer()
        server.initial_pushes = [_new_message("测试群 (8)", "Alice", "在吗")]
        port = await server.start()
        plugin, gateway = build_plugin(
            tmp_path,
            f"ws://127.0.0.1:{port}",
            reply_timeout=1.0,
            idle_timeout=0.5,
            auto_reply=False,
        )
        await plugin.on_load()
        try:
            assert await wait_until(lambda: gateway.messages or None)
            # 等这一轮处理完：此时已经没有「等待中的 QQPilot 请求」。
            await asyncio.sleep(1.6)
            assert plugin._collectors == {}

            await plugin.send_to_platform(
                {
                    "message_info": gateway.messages[0]["message_info"],
                    "raw_message": [{"type": "text", "data": {"text": "迟到的回复"}}],
                }
            )
            sent = await wait_until(lambda: _send_messages(server) or None)
            assert sent is not None, "回复没有被发回"
            assert sent[0]["identifier"] == "测试群 (8)"
            assert sent[0]["messages"][0]["content"] == "迟到的回复"
        finally:
            await plugin.on_unload()
            await server.stop()

    asyncio.run(scenario())


def test_websocket_emoji_reply_is_sent_as_image(tmp_path: Path) -> None:
    """表情包要按图片发出去，正文里不能再出现「[表情包: ...]」占位。"""

    async def scenario() -> None:
        server = FakeQQPilotServer()
        server.initial_pushes = [_new_message("测试群 (8)", "Alice", "[表情包]")]
        port = await server.start()
        plugin, gateway = build_plugin(tmp_path, f"ws://127.0.0.1:{port}", auto_reply=False)
        await plugin.on_load()
        try:
            assert await wait_until(lambda: gateway.messages or None)
            await plugin.send_to_platform(
                {
                    "message_info": gateway.messages[0]["message_info"],
                    "raw_message": [
                        {
                            "type": "emoji",
                            "data": "[表情包: 哎笑，腹黑得意，做鬼脸，开心]",
                            "binary_data_base64": PNG_1X1,
                        }
                    ],
                    "processed_plain_text": "[表情包: 哎笑，腹黑得意，做鬼脸，开心]",
                }
            )
            sent = await wait_until(lambda: _send_messages(server) or None)
            assert sent is not None, "回复没有被发回"
            message = sent[0]["messages"][0]
            assert message["content"] == ""
            assert message["image"][0].startswith("data:image/png;base64,")
        finally:
            await plugin.on_unload()
            await server.stop()

    asyncio.run(scenario())


def test_websocket_emoji_segment_with_raw_base64_is_sent_as_image(tmp_path: Path) -> None:
    """MaiBot 的 Seg 格式把裸 base64 放在 data 里，也要能取到图片。"""

    async def scenario() -> None:
        server = FakeQQPilotServer()
        server.initial_pushes = [_new_message("测试群 (8)", "Alice", "[表情包]")]
        port = await server.start()
        plugin, gateway = build_plugin(tmp_path, f"ws://127.0.0.1:{port}", auto_reply=False)
        await plugin.on_load()
        try:
            assert await wait_until(lambda: gateway.messages or None)
            await plugin.send_to_platform(
                {
                    "message_info": gateway.messages[0]["message_info"],
                    "raw_message": [{"type": "emoji", "data": PNG_1X1}],
                    "processed_plain_text": "[表情包]",
                }
            )
            sent = await wait_until(lambda: _send_messages(server) or None)
            assert sent is not None
            message = sent[0]["messages"][0]
            assert message["content"] == ""
            assert message["image"][0].startswith("data:image/png;base64,")
        finally:
            await plugin.on_unload()
            await server.stop()

    asyncio.run(scenario())


def test_websocket_emoji_reply_is_recovered_by_hash(tmp_path: Path) -> None:
    """分段里只剩 hash 时，从 MaiBot 实例数据目录找回表情包原件。"""

    async def scenario() -> None:
        emoji_dir = tmp_path / "data" / "emoji"
        emoji_dir.mkdir(parents=True, exist_ok=True)
        binary = base64.b64decode(PNG_1X1)
        digest = hashlib.sha256(binary).hexdigest()
        (emoji_dir / f"{digest}.png").write_bytes(binary)

        server = FakeQQPilotServer()
        server.initial_pushes = [_new_message("测试群 (8)", "Alice", "[表情包]")]
        port = await server.start()
        plugin, gateway = build_plugin(tmp_path, f"ws://127.0.0.1:{port}", auto_reply=False)
        await plugin.on_load()
        try:
            assert await wait_until(lambda: gateway.messages or None)
            await plugin.send_to_platform(
                {
                    "message_info": gateway.messages[0]["message_info"],
                    "raw_message": [
                        {
                            "type": "emoji",
                            "data": "[表情包: 哎笑]",
                            "hash": digest,
                        }
                    ],
                    "processed_plain_text": "[表情包: 哎笑]",
                }
            )
            sent = await wait_until(lambda: _send_messages(server) or None)
            assert sent is not None
            message = sent[0]["messages"][0]
            assert message["content"] == ""
            assert message["image"][0].startswith("data:image/png;base64,")
        finally:
            await plugin.on_unload()
            await server.stop()

    asyncio.run(scenario())
