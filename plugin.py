"""QQPilot 适配器：把 QQPilot 的 ChatCompletion 请求接到 MaiBot 消息网关。

插件通过 ``@MessageGateway`` 同时承担两个方向：
- 入站：QQPilot POST ``/v1/chat/completions``，解析聊天记录后注入 Host；
- 出站：Host 生成的回复写入当前请求的收集器，最终作为 ChatCompletion 返回。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, ClassVar, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import re
import select
import shutil
import socket
import tempfile
import threading
import time
import uuid

from maibot_sdk import Field, MaiBotPlugin, MessageGateway, PluginConfigBase

from .conversation_store import Conversation, ConversationStore
from .helpers import HelperRunner
from .media import (
    detect_attachment_mime,
    detect_image_mime,
    mime_from_name,
    parse_data_url,
    resolve_attachment_extension,
    split_images,
    to_data_url,
)
from .protocol import (
    PLATFORM,
    REPLY_SEPARATOR,
    InboundMessage,
    RequestError,
    build_completion,
    build_empty_completion,
    build_stream_chunks,
    encode_sse,
    message_fingerprint,
    parse_chat_request,
)
from .websocket_client import (
    WEBSOCKETS_AVAILABLE,
    QQPilotWebSocketClient,
    WebSocketError,
)
from .ws_protocol import (
    build_get_chat_names,
    build_outgoing_message,
    build_send_message,
    is_auth_failure,
    new_message_to_inbound,
    response_is_ok,
    response_reason,
)

GATEWAY_NAME = "qqpilot_gateway"
PLUGIN_VERSION = "3.5.0"

TRANSPORT_HTTP = "http"
TRANSPORT_WEBSOCKET = "websocket"
LOGGER_NAME = "plugin.com.na2cr2o7.qqpilot"


class PluginSectionConfig(PluginConfigBase):
    """插件级开关。"""

    __ui_label__ = "插件设置"
    __ui_order__ = 0

    enabled: bool = Field(
        default=True,
        description="是否启用 QQPilot 适配器。",
        json_schema_extra={"label": "启用适配器", "order": 0},
    )
    account_id: str = Field(
        default="qqpilot",
        description="上报给 MaiBot 的账号标识。多个 QQPilot 实例接入时可分别设置。",
        json_schema_extra={"label": "账号标识", "order": 1},
    )
    config_version: str = Field(
        default="3.5.0",
        description="当前配置结构版本。",
        json_schema_extra={"label": "配置版本", "order": 99, "hidden": True, "disabled": True},
    )


class ServerConfig(PluginConfigBase):
    """HTTP 服务配置。"""

    __ui_label__ = "HTTP 服务"
    __ui_order__ = 1

    host: str = Field(
        default="127.0.0.1",
        description="监听地址。只在本机使用 QQPilot 时保持 127.0.0.1；需要局域网访问时改为 0.0.0.0。",
        json_schema_extra={"label": "监听地址", "order": 0},
    )
    port: int = Field(
        default=7749,
        ge=0,
        le=65535,
        description="监听端口，0 表示由系统随机分配。",
        json_schema_extra={"label": "监听端口", "order": 1},
    )
    auth_token: str = Field(
        default="",
        description="可选的 Bearer Token。填写后 QQPilot 的 api_key 必须与之一致。",
        json_schema_extra={"label": "访问令牌", "order": 2},
    )
    max_body_mb: int = Field(
        default=32,
        ge=1,
        le=512,
        description="单个请求体的最大大小（MB）。QQPilot 的图片以 base64 发送，建议不要设置过小。",
        json_schema_extra={"label": "请求体上限 (MB)", "order": 3},
    )


class WebSocketConfig(PluginConfigBase):
    """QQPilot WebSocket 模式配置。"""

    __ui_label__ = "WebSocket 模式"
    __ui_order__ = 2

    enabled: bool = Field(
        default=False,
        description=(
            "启用后适配器作为客户端连接 QQPilot 的 WebSocket 服务器，"
            "接收 QQPilot 主动推送的新消息，并把 MaiBot 的回复通过 SendMessage 发回。"
        ),
        json_schema_extra={"label": "启用 WebSocket 模式", "order": 0},
    )
    auth_token: str = Field(
        default="",
        description=(
            "QQPilot 的 api_key。QQPilot 设置了 api_key 时，所有 WebSocket 请求都要带上"
            "相同的 authorization 字段，且连接后要先发一条这样的请求完成鉴权；"
            "留空时沿用 server.auth_token。"
        ),
        json_schema_extra={"label": "访问令牌", "order": 1},
    )
    url: str = Field(
        default="ws://127.0.0.1:8765",
        description="QQPilot 的 WebSocket 地址；端口由 QQPilot config.ini 的 websocket_port 决定。",
        json_schema_extra={"label": "WebSocket 地址", "order": 2},
    )
    connect_timeout_sec: float = Field(
        default=10.0,
        ge=1.0,
        le=120.0,
        description="建立连接允许的最长等待时间。",
        json_schema_extra={"label": "连接超时 (秒)", "order": 3},
    )
    request_timeout_sec: float = Field(
        default=30.0,
        ge=1.0,
        le=300.0,
        description="发送请求后等待 QQPilot 响应的最长时间。",
        json_schema_extra={"label": "请求超时 (秒)", "order": 4},
    )
    reconnect_min_sec: float = Field(
        default=2.0,
        ge=0.5,
        le=60.0,
        description="断线后第一次重连的等待时间，之后按指数退避递增。",
        json_schema_extra={"label": "重连间隔下限 (秒)", "order": 5},
    )
    reconnect_max_sec: float = Field(
        default=30.0,
        ge=1.0,
        le=600.0,
        description="重连等待时间的上限。",
        json_schema_extra={"label": "重连间隔上限 (秒)", "order": 6},
    )
    max_concurrent_chats: int = Field(
        default=4,
        ge=1,
        le=32,
        description="同时处理多少个聊天的推送。",
        json_schema_extra={"label": "并发聊天数", "order": 7},
    )
    skip_own_messages: bool = Field(
        default=True,
        description="QQPilot 推送里由本账号发出的消息不再注入 MaiBot，避免自问自答。",
        json_schema_extra={"label": "忽略自己的消息", "order": 8},
    )


class ReplyConfig(PluginConfigBase):
    """等待回复的时序配置。"""

    __ui_label__ = "回复等待"
    __ui_order__ = 3

    total_timeout_sec: float = Field(
        default=120.0,
        ge=1.0,
        le=1800.0,
        description="一次请求最多等待多久；QQPilot 自身默认超时为 300 秒。",
        json_schema_extra={"label": "总超时 (秒)", "order": 0},
    )
    idle_timeout_sec: float = Field(
        default=15.0,
        ge=0.5,
        le=600.0,
        description="收到第一条回复后，连续多久没有新回复就结束等待。",
        json_schema_extra={"label": "空闲超时 (秒)", "order": 1},
    )


class HelperConfig(PluginConfigBase):
    """QQPilot 可选辅助程序配置。"""

    __ui_label__ = "QQPilot 辅助程序"
    __ui_order__ = 4

    qqpilot_dir: str = Field(
        default="",
        description=(
            "QQPilot 程序目录：Windows 指向 data 目录（含 get_chat_name*.exe 与 UploadFiles.exe），"
            "Linux-Next 指向仓库根目录（含 scripts/）。留空则不使用辅助程序。"
        ),
        json_schema_extra={"label": "QQPilot 程序目录", "order": 0},
    )
    use_get_chat_name: bool = Field(
        default=True,
        description="启用后用 get_chat_name / get_chat_name2 读取当前聊天标题；找不到或失败时回退到历史归类。",
        json_schema_extra={"label": "读取聊天名称", "order": 1},
    )
    use_upload_files: bool = Field(
        default=True,
        description="启用后用 UploadFiles 直接发送 MaiBot 回复中的文件；找不到或失败时回退到 ChatCompletion 的 files 字段。",
        json_schema_extra={"label": "用 UploadFiles 上传文件", "order": 2},
    )
    timeout_sec: float = Field(
        default=90.0,
        ge=1.0,
        le=600.0,
        description="单次 get_chat_name 或 UploadFiles 调用允许的最长等待时间。",
        json_schema_extra={"label": "辅助程序超时 (秒)", "order": 3},
    )


class AttachmentConfig(PluginConfigBase):
    """ChatCompletion 响应中的附件数量限制。"""

    __ui_label__ = "回复附件"
    __ui_order__ = 5

    max_reply_images: int = Field(
        default=9,
        ge=0,
        le=100,
        description="单个回复最多携带多少张图片，0 表示不限制。",
        json_schema_extra={"label": "最多回复图片数", "order": 0},
    )
    max_reply_audios: int = Field(
        default=3,
        ge=0,
        le=50,
        description="单个回复最多携带多少条音频，0 表示不限制。",
        json_schema_extra={"label": "最多回复音频数", "order": 1},
    )
    max_reply_files: int = Field(
        default=9,
        ge=0,
        le=50,
        description="单个回复最多携带多少个文件，0 表示不限制。已由 UploadFiles 成功发送的文件不占用该数量。",
        json_schema_extra={"label": "最多回复文件数", "order": 2},
    )
    file_blob_dir: str = Field(
        default="",
        description=(
            "MaiBot 文件服务的 blob 目录；留空时自动查找 MaiBot 实例的 data/files。"
            "仅用于解析网关文件段里的 file_ref。"
        ),
        json_schema_extra={"label": "MaiBot 文件存储目录", "order": 3},
    )


class ConversationConfig(PluginConfigBase):
    """会话归类配置。"""

    __ui_label__ = "会话归类"
    __ui_order__ = 6

    single_user_as_private: bool = Field(
        default=True,
        description="当前上下文只有一个用户时按私聊处理（与 QQPilot 自身的判断一致）。",
        json_schema_extra={"label": "单用户视为私聊", "order": 0},
    )
    overlap_threshold: float = Field(
        default=0.1,
        ge=0.0,
        le=1.0,
        description="历史消息重叠比例达到该值时归入已有群聊。",
        json_schema_extra={"label": "消息重叠阈值", "order": 1},
    )
    member_overlap_threshold: float = Field(
        default=0.8,
        ge=0.0,
        le=1.0,
        description="没有足够消息重叠时，参与者重合比例达到该值且会话足够新也可归入已有群聊。",
        json_schema_extra={"label": "参与者重合阈值", "order": 2},
    )
    retention_days: int = Field(
        default=0,
        ge=0,
        le=3650,
        description="会话记录保留天数，0 表示永久保留。",
        json_schema_extra={"label": "会话保留天数", "order": 3},
    )


class DebugConfig(PluginConfigBase):
    """调试日志配置。"""

    __ui_label__ = "调试"
    __ui_order__ = 7

    log_requests: bool = Field(
        default=False,
        description="是否记录每次请求的消息数量与归类结果（不记录完整聊天内容）。",
        json_schema_extra={"label": "记录请求概况", "order": 0},
    )


class QQPilotConfig(PluginConfigBase):
    """QQPilot 适配器完整配置。"""

    plugin: PluginSectionConfig = Field(default_factory=PluginSectionConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    websocket: WebSocketConfig = Field(default_factory=WebSocketConfig)
    reply: ReplyConfig = Field(default_factory=ReplyConfig)
    helper: HelperConfig = Field(default_factory=HelperConfig)
    attachment: AttachmentConfig = Field(default_factory=AttachmentConfig)
    conversation: ConversationConfig = Field(default_factory=ConversationConfig)
    debug: DebugConfig = Field(default_factory=DebugConfig)


@dataclass
class ReplyPiece:
    """Host 发来的一段回复。"""

    text: str = ""
    images: List[str] = field(default_factory=list)
    audios: List[str] = field(default_factory=list)
    files: List[str] = field(default_factory=list)


@dataclass
class OutboundFile:
    """MaiBot 文件回复，以及可选的本地路径和响应回退地址。"""

    name: str = ""
    url: str = ""
    local_path: Optional[Path] = None
    file_ref: str = ""


class ReplyCollector:
    """线程安全地收集一次请求期间 Host 产生的回复。

    ``transport`` 记录这次请求来自哪种通道：HTTP 的回复写回 ChatCompletion 响应，
    WebSocket 的回复则通过 ``SendMessage` 发回 QQPilot。
    ``on_add`` 在每次追加时立刻回调，WebSocket 模式用它把回复即时发出去，
    不必等到整轮等待结束。
    """

    def __init__(
        self,
        *,
        transport: str = TRANSPORT_HTTP,
        on_add: Optional[Callable[["ReplyPiece"], None]] = None,
    ) -> None:
        self._condition = threading.Condition()
        self._pieces: List[ReplyPiece] = []
        self._closed = False
        self._last_reply_at = 0.0
        self.transport = transport
        self._on_add = on_add

    def add(
        self,
        text: str,
        images: Sequence[str] = (),
        audios: Sequence[str] = (),
        files: Sequence[str] = (),
    ) -> None:
        """追加一段回复。"""

        normalized_text = text or ""
        normalized_images = [image for image in images if image]
        normalized_audios = [audio for audio in audios if audio]
        normalized_files = [file for file in files if file]
        if not normalized_text and not normalized_images and not normalized_audios and not normalized_files:
            return
        piece = ReplyPiece(
            text=normalized_text,
            images=normalized_images,
            audios=normalized_audios,
            files=normalized_files,
        )
        with self._condition:
            if self._closed:
                return
            self._pieces.append(piece)
            self._last_reply_at = time.monotonic()
            self._condition.notify_all()
        if self._on_add is not None:
            try:
                self._on_add(piece)
            except Exception:
                # 出站回调失败不应影响 Host 侧的消息处理。
                logging.getLogger(LOGGER_NAME).exception("处理出站回复回调失败")

    def wait(
        self,
        total_timeout_sec: float,
        idle_timeout_sec: float,
        is_disconnected: Optional[Callable[[], bool]] = None,
    ) -> List[ReplyPiece]:
        """等待回复：首条前按总超时，首条后按空闲超时。"""

        deadline = time.monotonic() + max(float(total_timeout_sec), 0.1)
        idle_timeout = max(float(idle_timeout_sec), 0.1)

        with self._condition:
            while not self._closed:
                if callable(is_disconnected) and is_disconnected():
                    break
                now = time.monotonic()
                if self._pieces:
                    target = min(deadline, self._last_reply_at + idle_timeout)
                else:
                    target = deadline
                remaining = target - now
                if remaining <= 0:
                    break
                # 分片等待，便于尽早发现客户端断开，而不是空等完整超时。
                self._condition.wait(timeout=min(remaining, 0.5))
            return list(self._pieces)

    @property
    def has_replies(self) -> bool:
        """是否已经收到至少一段回复。"""

        with self._condition:
            return bool(self._pieces)

    @property
    def closed(self) -> bool:
        """是否已经被外部关闭。"""

        with self._condition:
            return self._closed

    def close(self) -> None:
        """唤醒等待者并阻止后续写入。"""

        with self._condition:
            self._closed = True
            self._condition.notify_all()


class _AdapterHTTPServer(ThreadingHTTPServer):
    """携带插件实例的 ThreadingHTTPServer。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: Tuple[str, int], plugin: "QQPilotPlugin") -> None:
        self.plugin = plugin
        super().__init__(address, _QQPilotRequestHandler)


class _QQPilotRequestHandler(BaseHTTPRequestHandler):
    """处理 QQPilot 的 OpenAI 兼容 HTTP 请求。"""

    protocol_version = "HTTP/1.1"
    server_version = f"QQPilotAdapter/{PLUGIN_VERSION}"

    @property
    def plugin(self) -> "QQPilotPlugin":
        return self.server.plugin  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        self.plugin.logger.debug("HTTP %s - %s", self.address_string(), fmt % args)

    def _common_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Cache-Control", "no-store")

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        body = json_dumps(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._common_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, status: int, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._common_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status: int, message: str, error_type: str = "invalid_request_error") -> None:
        self._send_json(
            status,
            {
                "error": {
                    "message": message,
                    "type": error_type,
                    "code": status,
                }
            },
        )

    def _read_body(self) -> bytes:
        raw_length = self.headers.get("Content-Length", "")
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            raise RequestError(411, "缺少有效的 Content-Length 请求头")
        if length <= 0:
            raise RequestError(400, "请求体为空")
        max_bytes = self.plugin.max_body_bytes
        if length > max_bytes:
            raise RequestError(413, f"请求体过大：{length} 字节，上限 {max_bytes} 字节")
        body = self.rfile.read(length)
        if len(body) != length:
            raise RequestError(400, "请求体读取不完整")
        return body

    def _check_auth(self) -> None:
        token = self.plugin.config.server.auth_token.strip()
        if not token:
            return
        authorization = self.headers.get("Authorization", "").strip()
        expected = f"Bearer {token}"
        if authorization != expected:
            raise RequestError(401, "鉴权失败：请在 QQPilot 中填写正确的 api_key")

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Content-Length", "0")
        self._common_headers()
        self.end_headers()

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/health":
            self._send_json(200, self.plugin.health_payload())
            return
        if path in ("/", ""):
            self._send_text(200, "QQPilot Adapter for MaiBot")
            return
        if path in ("/v1/models", "/models"):
            self._send_json(
                200,
                {
                    "object": "list",
                    "data": [
                        {
                            "id": "qqpilot-mai",
                            "object": "model",
                            "created": int(time.time()),
                            "owned_by": "MaiBot",
                        }
                    ],
                },
            )
            return
        self._send_error_json(404, f"未找到路径：{path}", "not_found_error")

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path not in ("/v1/chat/completions", "/chat/completions"):
            self._send_error_json(404, f"未找到路径：{path}", "not_found_error")
            return

        try:
            # 先读完请求体再鉴权：如果带着未读的 body 直接返回 401，Windows
            # 可能在关闭连接时发送 RST，使客户端读不到本应返回的错误响应。
            raw_body = self._read_body()
            self._check_auth()
            body = parse_json_body(raw_body)
            completion = self.plugin.handle_completion_request(body, is_disconnected=self._client_disconnected)
            if bool(body.get("stream", False)):
                self._send_sse(completion)
            else:
                self._send_json(200, completion)
        except (BrokenPipeError, ConnectionError) as exc:
            # QQPilot 自身超时或主动断开时非常常见，不应再尝试写 500。
            self.plugin.logger.debug("客户端已断开，停止等待：%s", exc)
        except RequestError as exc:
            self.plugin.logger.warning("请求被拒绝：%s", exc.message)
            self._safe_send_error(exc.status_code, exc.message, "invalid_request_error")
        except Exception as exc:
            self.plugin.logger.exception("处理 ChatCompletion 请求失败")
            self._safe_send_error(500, f"适配器内部错误：{exc}", "server_error")

    def _safe_send_error(self, status: int, message: str, error_type: str) -> None:
        """客户端可能已经断开，错误响应失败时只记调试日志。"""

        try:
            self._send_error_json(status, message, error_type)
        except (BrokenPipeError, ConnectionError) as exc:
            self.plugin.logger.debug("客户端已断开，无法返回错误响应：%s", exc)

    def _client_disconnected(self) -> bool:
        """非阻塞检查客户端是否已经关闭连接。"""

        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            if not readable:
                return False
            if self.connection.recv(1, socket.MSG_PEEK) == b"":
                self.close_connection = True
                return True
            return False
        except (OSError, ValueError):
            self.close_connection = True
            return True

    def _send_sse(self, completion: Dict[str, Any]) -> None:
        body = encode_sse(build_stream_chunks(completion))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Connection", "close")
        self._common_headers()
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True


def json_dumps(payload: Dict[str, Any]) -> bytes:
    """以紧凑、保留中文的方式序列化 JSON。"""

    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def parse_json_body(raw_body: bytes) -> Dict[str, Any]:
    """解析请求 JSON 并给出中文错误。"""

    try:
        body = json.loads(raw_body.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise RequestError(400, "请求体不是 UTF-8 编码") from exc
    except json.JSONDecodeError as exc:
        raise RequestError(400, f"请求体不是合法 JSON：{exc.msg}") from exc
    if not isinstance(body, dict):
        raise RequestError(400, "请求体必须是 JSON 对象")
    return body


class QQPilotPlugin(MaiBotPlugin):
    """QQPilot OpenAI ChatCompletion 适配器。"""

    config_model: ClassVar[type[PluginConfigBase] | None] = QQPilotConfig
    config_reload_subscriptions: ClassVar[Sequence[str]] = ()

    def __init__(self) -> None:
        super().__init__()
        self._logger = logging.getLogger(LOGGER_NAME)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._store: Optional[ConversationStore] = None
        self._httpd: Optional[_AdapterHTTPServer] = None
        self._server_thread: Optional[threading.Thread] = None
        self._collectors: Dict[str, ReplyCollector] = {}
        self._collectors_lock = threading.Lock()
        self._helpers: Optional[HelperRunner] = None
        self._ready = False
        self._bound_host = ""
        self._bound_port = 0
        self._active_network: Optional[Tuple[str, int, str, int]] = None
        self._ws_client: Optional[QQPilotWebSocketClient] = None
        self._ws_executor: Optional[ThreadPoolExecutor] = None
        self._ws_sender_task: Optional[asyncio.Task[None]] = None
        self._ws_outbound: Optional["asyncio.Queue[Any]"] = None
        self._ws_backlog: Dict[str, Dict[str, Any]] = {}
        self._ws_chats: Dict[str, str] = {}
        self._ws_chats_lock = threading.Lock()
        self._ws_state = "idle"
        self._active_websocket: Optional[Tuple[Any, ...]] = None

    # ------------------------------------------------------------------ 生命周期

    async def on_load(self) -> None:
        """初始化存储，启动 HTTP 服务并上报网关就绪。"""

        self._loop = asyncio.get_running_loop()
        self._initialize_store()
        self._initialize_helpers()
        if self.config.plugin.enabled:
            started = await self._start_server()
            websocket_started = await self._start_websocket()
            await self._set_ready(started or websocket_started)
            if started:
                self._logger.info(
                    "QQPilot 适配器已就绪：在 QQPilot 中填写 http://%s:%s/v1",
                    self._display_host,
                    self._bound_port,
                )
            if websocket_started:
                self._logger.info(
                    "QQPilot WebSocket 模式已开启：正在连接 %s"
                    "（QQPilot 需把 server_url 设为 websocket）",
                    self.config.websocket.url,
                )
        else:
            self._logger.info("QQPilot 适配器已在配置中禁用，未启动 HTTP 服务")
            await self._set_ready(False)

    async def on_unload(self) -> None:
        """停止服务、唤醒等待中的请求并上报离线。"""

        with self._collectors_lock:
            collectors = list(self._collectors.values())
            self._collectors.clear()
        for collector in collectors:
            collector.close()

        with self._ws_chats_lock:
            self._ws_chats.clear()

        await self._stop_websocket()
        await self._stop_server()
        await self._set_ready(False)
        if self._store is not None:
            self._store.close()
            self._store = None
        self._logger.info("QQPilot 适配器已卸载")

    async def on_config_update(self, scope: str, config_data: Dict[str, Any], version: str) -> None:
        """配置热更新：必要时重启 HTTP 服务与 WebSocket 客户端。"""

        del version
        if scope != "self":
            return

        old_network = self._active_network
        old_websocket = self._websocket_signature()
        self.set_plugin_config(config_data)
        self._initialize_store()
        self._initialize_helpers()

        new_network = self._network_signature()
        new_websocket = self._websocket_signature()
        enabled = self.config.plugin.enabled
        running = self._httpd is not None

        if not enabled:
            if running:
                await self._stop_server()
            await self._stop_websocket()
            await self._set_ready(False)
            self._logger.info("QQPilot 适配器已禁用")
            return

        started = running
        if running and new_network == old_network:
            self._logger.info("QQPilot 配置已更新，HTTP 监听参数未变化，无需重启服务")
        else:
            if running:
                await self._stop_server()
            started = await self._start_server()
            if started:
                self._logger.info(
                    "QQPilot 适配器已按新配置启动：http://%s:%s/v1",
                    self._display_host,
                    self._bound_port,
                )

        websocket_started = self._ws_client is not None
        if new_websocket != old_websocket:
            await self._stop_websocket()
            websocket_started = await self._start_websocket()
            if websocket_started:
                self._logger.info(
                    "QQPilot WebSocket 客户端已按新配置重启：%s",
                    self.config.websocket.url,
                )

        await self._set_ready(started or websocket_started)

    # ------------------------------------------------------------------ 内部状态

    @property
    def logger(self) -> logging.Logger:
        """优先使用 Runner 注入的上下文日志。"""

        if self._ctx is not None:
            return self.ctx.logger
        return self._logger

    @property
    def max_body_bytes(self) -> int:
        return int(self.config.server.max_body_mb) * 1024 * 1024

    @property
    def _display_host(self) -> str:
        if self._bound_host in ("0.0.0.0", "::", ""):
            return "127.0.0.1"
        return self._bound_host

    def _network_signature(self) -> Tuple[str, int, str, int]:
        server = self.config.server
        return (
            server.host.strip() or "127.0.0.1",
            int(server.port),
            server.auth_token.strip(),
            int(server.max_body_mb),
        )

    def _initialize_store(self) -> None:
        """按当前配置初始化或更新存储。"""

        data_dir = Path(self.ctx.paths.data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        if self._store is None:
            self._store = ConversationStore(
                data_dir / "qqpilot.sqlite3",
                overlap_threshold=self.config.conversation.overlap_threshold,
                member_overlap_threshold=self.config.conversation.member_overlap_threshold,
                single_user_as_private=self.config.conversation.single_user_as_private,
            )
            self._store.initialize()
        else:
            self._store.overlap_threshold = self.config.conversation.overlap_threshold
            self._store.member_overlap_threshold = self.config.conversation.member_overlap_threshold
            self._store.single_user_as_private = self.config.conversation.single_user_as_private

        if self.config.conversation.retention_days > 0:
            removed = self._store.prune(self.config.conversation.retention_days)
            if removed:
                self._logger.info("已清理 %s 个超过保留期的 QQPilot 会话", removed)

    def _initialize_helpers(self) -> None:
        """按当前配置重新定位辅助程序。"""

        helper = self.config.helper
        self._helpers = HelperRunner(
            helper.qqpilot_dir,
            use_get_chat_name=helper.use_get_chat_name,
            use_upload_files=helper.use_upload_files,
            timeout_sec=helper.timeout_sec,
            logger=self.logger,
        )
        if helper.qqpilot_dir.strip():
            self.logger.info(
                "QQPilot 辅助程序：get_chat_name=%s，UploadFiles=%s",
                self._helpers.get_chat_name_path or "未找到",
                self._helpers.upload_files_path or "未找到",
            )

    async def _set_ready(self, ready: bool) -> None:
        """向 Host 上报网关状态。"""

        self._ready = False
        try:
            accepted = await self.ctx.gateway.update_state(
                gateway_name=GATEWAY_NAME,
                ready=ready,
                platform=PLATFORM,
                account_id=self.config.plugin.account_id.strip() or "qqpilot",
                scope="primary",
                metadata={"protocol": "qqpilot", "version": PLUGIN_VERSION},
            )
        except Exception:
            self.logger.exception("上报 QQPilot 网关状态失败")
            return
        self._ready = bool(ready and accepted)
        if ready and not accepted:
            self.logger.error("Host 未接受 QQPilot 网关注册，入站消息将无法注入")

    async def _start_server(self) -> bool:
        """在线程中启动 HTTP 服务，返回是否成功。"""

        if self._httpd is not None:
            return True
        try:
            host, port = await asyncio.to_thread(self._start_server_sync)
        except OSError as exc:
            self.logger.error(
                "启动 QQPilot HTTP 服务失败：%s:%s 无法监听（%s）。"
                "请检查端口是否被占用，或在插件配置中修改 server.port。",
                self.config.server.host,
                self.config.server.port,
                exc,
            )
            return False
        except Exception:
            self.logger.exception("启动 QQPilot HTTP 服务时发生未知错误")
            return False
        self._bound_host = host
        self._bound_port = port
        self._active_network = self._network_signature()
        return True

    def _start_server_sync(self) -> Tuple[str, int]:
        host = self.config.server.host.strip() or "127.0.0.1"
        port = int(self.config.server.port)
        httpd = _AdapterHTTPServer((host, port), self)
        thread = threading.Thread(target=httpd.serve_forever, name="qqpilot-http", daemon=True)
        thread.start()
        self._httpd = httpd
        self._server_thread = thread
        return host, int(httpd.server_address[1])

    async def _stop_server(self) -> None:
        """停止 HTTP 服务。"""

        if self._httpd is None:
            return
        await asyncio.to_thread(self._stop_server_sync)

    def _stop_server_sync(self) -> None:
        httpd = self._httpd
        thread = self._server_thread
        self._httpd = None
        self._server_thread = None
        self._bound_host = ""
        self._bound_port = 0
        self._active_network = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)

    # ------------------------------------------------------------------ WebSocket

    def _websocket_auth_token(self) -> str:
        """WebSocket 鉴权令牌。

        优先用 ``[websocket] auth_token``；留空时沿用 ``[server] auth_token``，
        这样同一个 QQPilot api_key 只需要填一次。
        """

        token = self.config.websocket.auth_token.strip()
        if token:
            return token
        return self.config.server.auth_token.strip()

    def _websocket_signature(self) -> Tuple[Any, ...]:
        """WebSocket 相关配置指纹，用于判断是否需要重启客户端。"""

        websocket = self.config.websocket
        return (
            bool(websocket.enabled),
            self._websocket_auth_token(),
            websocket.url.strip(),
            float(websocket.connect_timeout_sec),
            float(websocket.request_timeout_sec),
            float(websocket.reconnect_min_sec),
            float(websocket.reconnect_max_sec),
            int(websocket.max_concurrent_chats),
        )

    async def _start_websocket(self) -> bool:
        """启动 WebSocket 客户端，返回是否成功启动。"""

        if not self.config.websocket.enabled:
            return False
        if self._ws_client is not None:
            return True
        if not WEBSOCKETS_AVAILABLE:
            self.logger.error(
                "未安装 websockets 依赖，无法启用 WebSocket 模式；"
                "请在 MaiBot 运行环境执行 pip install websockets 后重新加载插件"
            )
            return False

        websocket = self.config.websocket
        self._ws_executor = ThreadPoolExecutor(
            max_workers=max(int(websocket.max_concurrent_chats), 1),
            thread_name_prefix="qqpilot-ws",
        )
        self._ws_outbound = asyncio.Queue()
        client = QQPilotWebSocketClient(
            websocket.url.strip(),
            logger=self.logger,
            on_new_message=self._on_websocket_new_message,
            on_state_change=self._on_websocket_state,
            auth_token=self._websocket_auth_token(),
            connect_timeout_sec=websocket.connect_timeout_sec,
            request_timeout_sec=websocket.request_timeout_sec,
            reconnect_min_sec=websocket.reconnect_min_sec,
            reconnect_max_sec=websocket.reconnect_max_sec,
        )
        self._ws_client = client
        try:
            await client.start()
        except WebSocketError as exc:
            self.logger.error("启动 QQPilot WebSocket 客户端失败：%s", exc)
            self._ws_client = None
            executor, self._ws_executor = self._ws_executor, None
            if executor is not None:
                executor.shutdown(wait=False)
            return False
        self._ws_sender_task = asyncio.create_task(self._websocket_sender_loop())
        self._active_websocket = self._websocket_signature()
        return True

    async def _stop_websocket(self) -> None:
        """停止 WebSocket 客户端与出站发送任务。"""

        client, self._ws_client = self._ws_client, None
        if client is not None:
            await client.stop()
        task, self._ws_sender_task = self._ws_sender_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        executor, self._ws_executor = self._ws_executor, None
        if executor is not None:
            executor.shutdown(wait=False)
        self._ws_outbound = None
        self._ws_backlog.clear()
        self._ws_state = "stopped"
        self._active_websocket = None

    def _on_websocket_state(self, state: str) -> None:
        """记录 WebSocket 连接状态。"""

        self._ws_state = state
        if state == "connected":
            token = self._websocket_auth_token()
            if token:
                self.logger.info(
                    "已连接 QQPilot WebSocket：%s（已启用鉴权）",
                    self.config.websocket.url,
                )
            else:
                self.logger.info(
                    "已连接 QQPilot WebSocket：%s"
                    "（未配置令牌，若 QQPilot 设置了 api_key 请填写 [websocket] auth_token）",
                    self.config.websocket.url,
                )
            try:
                asyncio.get_running_loop().create_task(self._report_websocket_chats())
            except RuntimeError:
                pass
        elif state == "reconnecting":
            self.logger.warning(
                "QQPilot WebSocket 已断开，正在尝试重连：%s",
                self.config.websocket.url,
            )

    def _log_websocket_auth_failure(self, context: str) -> None:
        """鉴权失败时给出可操作的提示。"""

        self.logger.error(
            "%s：QQPilot 拒绝了鉴权（未验证）。"
            "请把 QQPilot 的 api_key 填到插件配置的 [websocket] auth_token"
            "（留空时沿用 [server] auth_token）。",
            context,
        )

    async def _report_websocket_chats(self) -> None:
        """连接成功后列出 QQPilot 侧能看到的聊天，便于排查。

        这条请求同时充当鉴权握手：QQPilot 要求新连接先发一条带 ``authorization`` 的
        请求，之后才会向这个连接推送 ``NewMessage``。
        """

        client = self._ws_client
        if client is None:
            return
        try:
            response = await client.request(
                build_get_chat_names(),
                timeout=self.config.websocket.request_timeout_sec,
            )
        except WebSocketError as exc:
            self.logger.debug("获取 QQPilot 聊天列表失败：%s", exc)
            return
        if is_auth_failure(response):
            self._log_websocket_auth_failure("WebSocket 鉴权失败")
            return
        names = response.get("chatNames")
        if isinstance(names, list):
            preview = "、".join(str(name) for name in names[:10])
            self.logger.info("QQPilot 当前可见 %s 个聊天：%s", len(names), preview)

    def _on_websocket_new_message(self, payload: Dict[str, Any]) -> None:
        """收到 QQPilot 的推送；交给工作线程处理，避免阻塞连接读取。"""

        executor = self._ws_executor
        if executor is None:
            return
        try:
            executor.submit(self._process_websocket_payload, payload)
        except RuntimeError:
            self.logger.debug("WebSocket 工作线程池已关闭，忽略本次推送")

    def _process_websocket_payload(self, payload: Dict[str, Any]) -> None:
        """解析一次推送（工作线程）。"""

        try:
            chat_name, messages = new_message_to_inbound(payload)
            if not messages:
                return
            self._process_websocket_messages(chat_name, messages)
        except Exception:
            self.logger.exception("处理 QQPilot WebSocket 推送失败")

    def _process_websocket_messages(
        self,
        chat_name: str,
        messages: Sequence[InboundMessage],
    ) -> None:
        """去重、归类会话，并把新消息交给 Host。"""

        if self._store is None or not self._ready:
            return

        # 与 HTTP 模式一致：先分出普通图片与表情包，再按最终媒体集合算指纹。
        self._classify_inbound_media(messages)

        fingerprints = [message.fingerprint for message in messages]
        # QQPilot 不去重，同一份上下文会被反复推送，先做全局指纹去重。
        known = self._store.known_fingerprints_global(fingerprints)
        fresh = [message for message in messages if message.fingerprint not in known]
        if not fresh:
            if self.config.debug.log_requests:
                self.logger.debug("WebSocket 推送没有新消息，已全部去重")
            return

        # chatName 就是会话列表里的标题，比 OCR 更稳定，也省掉一次截图。
        conversation = self._store.resolve(fresh, chat_name=chat_name)
        # 记住会话与聊天标题的对应关系：WebSocket 是双向通道，
        # MaiBot 的回复随时可能到达，不能只依赖「等待中的请求」。
        self._remember_websocket_chat(conversation.conversation_id, chat_name)
        known.update(self._store.known_fingerprints(conversation.conversation_id, fingerprints))
        fresh = [message for message in fresh if message.fingerprint not in known]
        if not fresh:
            return

        with self._collectors_lock:
            if conversation.conversation_id in self._collectors:
                # 同一会话正在处理上一轮：先攒着，等那一轮结束后接着处理。
                backlog = self._ws_backlog.setdefault(
                    conversation.conversation_id,
                    {"chat_name": chat_name, "messages": []},
                )
                backlog["messages"].extend(fresh)
                return

        self._run_websocket_round(conversation, chat_name, fresh)

    def _run_websocket_round(
        self,
        conversation: Conversation,
        chat_name: str,
        messages: Sequence[InboundMessage],
    ) -> None:
        """处理一轮 WebSocket 消息：注入 Host、等待回复，回复由发送任务发回。"""

        if self._store is None:
            return
        counters = {"images": 0, "audios": 0, "files": 0}
        collector = ReplyCollector(
            transport=TRANSPORT_WEBSOCKET,
            on_add=self._make_websocket_reply_sender(chat_name, counters),
        )
        with self._collectors_lock:
            if conversation.conversation_id in self._collectors:
                backlog = self._ws_backlog.setdefault(
                    conversation.conversation_id,
                    {"chat_name": chat_name, "messages": []},
                )
                backlog["messages"].extend(messages)
                return
            self._collectors[conversation.conversation_id] = collector

        injected = 0
        try:
            # 先记账再注入：私聊的回复要靠参与者记录反查会话，
            # 若 MaiBot 在记账完成前就回复，回复会找不到归属。
            # 自己的消息也要记账，否则 QQPilot 每次推送都会重复命中。
            self._store.record_messages(conversation.conversation_id, messages)
            for message in messages:
                if message.own_by_myself and self.config.websocket.skip_own_messages:
                    continue
                try:
                    self._route_inbound(message, conversation)
                except RequestError as exc:
                    self.logger.warning("WebSocket 消息注入失败：%s", exc.message)
                    continue
                injected += 1
            if injected == 0:
                return
            collector.wait(
                self.config.reply.total_timeout_sec,
                self.config.reply.idle_timeout_sec,
            )
        except Exception:
            self.logger.exception("处理 WebSocket 消息时发生异常")
        finally:
            with self._collectors_lock:
                self._collectors.pop(conversation.conversation_id, None)
                backlog = self._ws_backlog.pop(conversation.conversation_id, None)
            if backlog is not None:
                executor = self._ws_executor
                if executor is not None:
                    try:
                        executor.submit(
                            self._process_websocket_messages,
                            str(backlog.get("chat_name") or chat_name),
                            list(backlog.get("messages") or []),
                        )
                    except RuntimeError:
                        pass

    def _make_websocket_reply_sender(
        self,
        chat_name: str,
        counters: Dict[str, int],
    ) -> Callable[[ReplyPiece], None]:
        """构造出站回调：把每段回复排进队列，由事件循环上的发送任务发出。"""

        loop = self._loop

        def send(piece: ReplyPiece) -> None:
            outbound = self._ws_outbound
            if loop is None or outbound is None:
                return
            try:
                loop.call_soon_threadsafe(outbound.put_nowait, (chat_name, piece, counters))
            except RuntimeError:
                # 事件循环已经关闭，回复无处可发。
                pass

        return send

    def _build_websocket_reply(
        self,
        piece: ReplyPiece,
        counters: Dict[str, int],
    ) -> Optional[Dict[str, Any]]:
        """按附件上限裁剪一段回复，返回 SendMessage 的单条消息。"""

        images = list(piece.images)
        audios = list(piece.audios)
        files = list(piece.files)
        for label, values, limit in (
            ("images", images, self.config.attachment.max_reply_images),
            ("audios", audios, self.config.attachment.max_reply_audios),
            ("files", files, self.config.attachment.max_reply_files),
        ):
            if limit <= 0:
                continue
            remaining = limit - counters.get(label, 0)
            if remaining <= 0:
                values.clear()
                continue
            if len(values) > remaining:
                del values[remaining:]
            counters[label] = counters.get(label, 0) + len(values)

        if not (piece.text or images or audios or files):
            return None
        return build_outgoing_message(piece.text, images, audios, files)

    async def _websocket_sender_loop(self) -> None:
        """把排队的回复通过 WebSocket 的 SendMessage 发回 QQPilot。"""

        outbound = self._ws_outbound
        if outbound is None:
            return
        while True:
            item = await outbound.get()
            if item is None:
                break
            chat_name, piece, counters = item
            message = self._build_websocket_reply(piece, counters)
            if message is None:
                continue
            client = self._ws_client
            if client is None:
                continue
            payload = build_send_message(chat_name, [message])
            try:
                response = await client.request(
                    payload,
                    timeout=self.config.websocket.request_timeout_sec,
                )
            except WebSocketError as exc:
                self.logger.warning("通过 WebSocket 发送回复失败：%s", exc)
                continue
            if is_auth_failure(response):
                self._log_websocket_auth_failure("WebSocket 发送回复被拒绝")
                continue
            if not response_is_ok(response):
                self.logger.warning("QQPilot 拒绝了这条回复：%s", response_reason(response))

    # ------------------------------------------------------------------ 入站

    def handle_completion_request(
        self,
        body: Dict[str, Any],
        *,
        is_disconnected: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """处理一次 ChatCompletion 请求，返回 OpenAI 兼容响应。"""

        if not self._ready:
            raise RequestError(503, "QQPilot 适配器尚未就绪，请查看 MaiBot 日志")
        if self._loop is None or self._store is None:
            raise RequestError(503, "QQPilot 适配器内部状态未初始化")

        parsed = parse_chat_request(body)
        self._classify_inbound_media(parsed.messages)
        if self.config.debug.log_requests:
            self.logger.info(
                "收到 ChatCompletion 请求：model=%s，消息 %s 条，stream=%s",
                parsed.model,
                len(parsed.messages),
                parsed.stream,
            )

        fingerprints = [message.fingerprint for message in parsed.messages]
        # 会话归类可能因保留期、OCR 标题或用户改名而变化；先做全局去重，
        # 避免重复上下文触发一次无意义的 OCR 与 ChatCompletion 等待。
        known = self._store.known_fingerprints_global(fingerprints)
        new_messages = [message for message in parsed.messages if message.fingerprint not in known]

        if not new_messages:
            if self.config.debug.log_requests:
                self.logger.info("上下文没有新消息，返回空回复")
            return build_empty_completion(parsed.model)

        chat_name = self._helpers.get_chat_name() if self._helpers is not None else None
        conversation = self._store.resolve(parsed.messages, chat_name=chat_name)
        known.update(self._store.known_fingerprints(conversation.conversation_id, fingerprints))
        new_messages = [message for message in parsed.messages if message.fingerprint not in known]
        if not new_messages:
            if self.config.debug.log_requests:
                self.logger.info("会话 %s 没有新消息，返回空回复", conversation.conversation_id)
            return build_empty_completion(parsed.model)

        if self.config.debug.log_requests and chat_name:
            self.logger.info(
                "聊天名称 OCR：%s → 会话 %s（%s）",
                chat_name,
                conversation.conversation_id,
                conversation.kind,
            )

        collector = ReplyCollector()
        with self._collectors_lock:
            if conversation.conversation_id in self._collectors:
                raise RequestError(409, "该会话正在处理上一条请求，请稍后重试")
            self._collectors[conversation.conversation_id] = collector

        try:
            for message in new_messages:
                self._route_inbound(message, conversation)
            self._store.record_messages(conversation.conversation_id, new_messages)
            pieces = collector.wait(
                self.config.reply.total_timeout_sec,
                self.config.reply.idle_timeout_sec,
                is_disconnected=is_disconnected,
            )
        finally:
            with self._collectors_lock:
                self._collectors.pop(conversation.conversation_id, None)

        if not pieces:
            if collector.closed:
                self.logger.debug("等待中的 ChatCompletion 请求因插件卸载而结束")
            elif callable(is_disconnected) and is_disconnected():
                self.logger.debug("客户端已断开，停止等待 MaiBot 回复")
            else:
                self.logger.warning(
                    "等待 MaiBot 回复超时：会话=%s，消息=%s，总超时=%.1fs",
                    conversation.conversation_id,
                    len(new_messages),
                    self.config.reply.total_timeout_sec,
                )
            return build_empty_completion(parsed.model)

        text = REPLY_SEPARATOR.join(piece.text for piece in pieces if piece.text)
        images: List[str] = []
        audios: List[str] = []
        files: List[str] = []
        for piece in pieces:
            images.extend(piece.images)
            audios.extend(piece.audios)
            files.extend(piece.files)

        for label, values, limit in (
            ("图片", images, self.config.attachment.max_reply_images),
            ("音频", audios, self.config.attachment.max_reply_audios),
            ("文件", files, self.config.attachment.max_reply_files),
        ):
            if limit > 0 and len(values) > limit:
                self.logger.warning("回复%s %s 个，超过上限 %s，已截断", label, len(values), limit)
                del values[limit:]

        if text or images or audios or files:
            self.logger.info(
                "会话 %s 收到回复：文本 %s 字，图片 %s 张，音频 %s 条，文件 %s 个",
                conversation.conversation_id,
                len(text),
                len(images),
                len(audios),
                len(files),
            )
        return build_completion(parsed.model, text, images, audios, files)

    def _route_inbound(self, message: InboundMessage, conversation: Conversation) -> None:
        """把一条消息提交到 Host 事件循环并等待注入结果。"""

        if self._loop is None:
            raise RequestError(503, "插件事件循环未就绪")
        future = asyncio.run_coroutine_threadsafe(self._route_inbound_async(message, conversation), self._loop)
        try:
            accepted = future.result(timeout=30.0)
        except Exception as exc:
            raise RequestError(502, f"注入 MaiBot 失败：{exc}") from exc
        if not accepted:
            raise RequestError(502, "MaiBot 未接收入站消息，请检查平台与账号配置")

    @staticmethod
    def _classify_inbound_media(messages: Sequence[InboundMessage]) -> None:
        """把普通图片与表情包分开，并按最终媒体集合重算指纹。"""

        for message in messages:
            if not message.images:
                continue
            images, emojis = split_images(message.images)
            if not emojis:
                continue
            message.images = images
            message.emojis = emojis
            message.fingerprint = message_fingerprint(
                message.timestamp_text,
                message.username,
                message.content,
                message.images,
                message.emojis,
            )

    async def _route_inbound_async(self, message: InboundMessage, conversation: Conversation) -> bool:
        """构造标准消息字典并调用网关。"""

        raw_message: List[Dict[str, Any]] = [{"type": "text", "data": {"text": message.plain_text}}]
        for image_url in message.images:
            raw_message.append(self._build_media_segment("image", image_url))
        for emoji_url in message.emojis:
            raw_message.append(self._build_media_segment("emoji", emoji_url))

        message_info: Dict[str, Any] = {
            "platform": PLATFORM,
            "message_id": f"qqpilot-{message.fingerprint[:24]}",
            "time": int(message.timestamp_seconds),
            "user_info": {
                "user_id": message.user_id,
                "user_nickname": message.display_username,
            },
            "additional_config": {"qqpilot_conversation_id": conversation.conversation_id},
        }
        if conversation.kind == "group":
            message_info["group_info"] = {
                "group_id": conversation.conversation_id,
                "group_name": conversation.title,
            }

        accepted = await self.ctx.gateway.route_message(
            gateway_name=GATEWAY_NAME,
            message={
                "message_id": f"qqpilot-{message.fingerprint[:24]}",
                "timestamp": str(float(message.timestamp_seconds)),
                "platform": PLATFORM,
                "account_id": self.config.plugin.account_id.strip() or "qqpilot",
                "scope": "primary",
                "message_info": message_info,
                "raw_message": raw_message,
                "processed_plain_text": message.plain_text,
                "display_message": message.plain_text,
                "is_mentioned": False,
                "is_at": False,
                "is_emoji": bool(message.emojis),
                "is_picture": bool(message.images),
                "is_command": message.plain_text.startswith("/"),
                "is_notify": False,
                "session_id": "",
            },
            route_metadata={
                "self_id": self.config.plugin.account_id.strip() or "qqpilot",
                "connection_id": "primary",
            },
            external_message_id=f"qqpilot-{message.fingerprint[:24]}",
            dedupe_key=f"qqpilot-{message.fingerprint[:24]}",
        )
        if not accepted:
            self.logger.warning("Host 未接收入站消息：%s", message.fingerprint[:16])
        return bool(accepted)

    @staticmethod
    def _build_media_segment(segment_type: str, data_url: str) -> Dict[str, Any]:
        """把 Data URL 转换为 Host 的二进制消息段。"""

        try:
            _, binary = parse_data_url(data_url)
        except ValueError:
            return {"type": "text", "data": {"text": f"[无法解析的{segment_type}]"}}
        digest = hashlib.sha256(binary).hexdigest()
        return {
            "type": segment_type,
            "data": "",
            "hash": digest,
            "binary_data_base64": base64.b64encode(binary).decode("ascii"),
        }

    # ------------------------------------------------------------------ 出站

    @MessageGateway(
        route_type="duplex",
        name=GATEWAY_NAME,
        platform=PLATFORM,
        protocol="qqpilot",
        description="QQPilot ChatCompletion 双工消息网关",
    )
    async def send_to_platform(
        self,
        message: Dict[str, Any],
        route: Optional[Dict[str, Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """接收 Host 出站消息，写入等待中的 ChatCompletion 请求。"""

        del route, metadata, kwargs
        text, images, audios, files = self._extract_outbound(message)
        if not text and not images and not audios and not files:
            return {"success": True, "external_message_id": None, "metadata": {"empty": True}}

        conversation_id = self._outbound_conversation_id(message)
        collector = self._pick_collector(conversation_id)
        websocket_chat = ""
        if collector is None:
            # WebSocket 是双向通道：没有等待中的请求也要把回复推回对应会话。
            websocket_chat = self._websocket_chat_for(conversation_id, message) or ""
            if not websocket_chat:
                self.logger.warning("收到 MaiBot 回复但当前没有等待中的 QQPilot 请求，已丢弃")
                return {
                    "success": True,
                    "external_message_id": None,
                    "metadata": {"dropped": True, "reason": "no_active_request"},
                }

        remaining_files = files
        # WebSocket 模式下文件走 SendMessage 的 files 字段：UploadFiles 只会发给
        # QQ 当前打开的聊天，而 WebSocket 模式的会话由 QQPilot 自己调度。
        is_websocket = collector is None or collector.transport == TRANSPORT_WEBSOCKET
        if files and not is_websocket:
            try:
                remaining_files = await self._upload_outbound_files(files)
            except Exception:
                self.logger.exception("UploadFiles 上传过程发生异常，文件回退到 ChatCompletion 响应")
                remaining_files = files
        file_urls = [file.url for file in remaining_files if file.url]
        if remaining_files:
            skipped = sum(1 for file in remaining_files if not file.url)
            if skipped:
                self.logger.warning("有 %s 个文件既未上传成功，也没有可回退的 URL/base64，已跳过", skipped)

        external_id = f"qqpilot-reply-{uuid.uuid4().hex[:16]}"
        if collector is not None:
            collector.add(text, images, audios, file_urls)
        else:
            self._enqueue_websocket_reply(websocket_chat, text, images, audios, file_urls)
        if self.config.debug.log_requests:
            self.logger.info(
                "投递回复到会话 %s：文本 %s 字，图片 %s 张，音频 %s 条，待返回文件 %s 个",
                conversation_id or websocket_chat or "<fallback>",
                len(text),
                len(images),
                len(audios),
                len(file_urls),
            )
        return {"success": True, "external_message_id": external_id}

    def _extract_outbound(
        self,
        message: Dict[str, Any],
    ) -> Tuple[str, List[str], List[str], List[OutboundFile]]:
        """从 Host 消息中提取文本与图片、音频、文件附件。"""

        texts: List[str] = []
        images: List[str] = []
        audios: List[str] = []
        files: List[OutboundFile] = []
        media_segments = 0
        resolved_media = 0

        raw_message = message.get("raw_message")
        if isinstance(raw_message, list):
            for segment in raw_message:
                if not isinstance(segment, dict):
                    continue
                segment_type = str(segment.get("type") or "").strip().lower()
                data = segment.get("data")
                if segment_type == "text":
                    if isinstance(data, str):
                        texts.append(data)
                    elif isinstance(data, dict):
                        texts.append(str(data.get("text") or ""))
                    continue
                if segment_type == "at" and isinstance(data, dict):
                    nickname = str(data.get("target_user_nickname") or "").strip()
                    if nickname:
                        texts.append(f"@{nickname}")
                    continue
                if segment_type in ("image", "emoji"):
                    media_segments += 1
                    image_url = self._segment_to_data_url(segment, "image/png", kind=segment_type)
                    if image_url:
                        images.append(image_url)
                        resolved_media += 1
                    continue
                if segment_type in ("voice", "audio", "record"):
                    media_segments += 1
                    audio_url = self._segment_to_data_url(segment, "audio/wav", kind="voice")
                    if audio_url:
                        audios.append(audio_url)
                        resolved_media += 1
                    continue
                if segment_type == "file":
                    media_segments += 1
                    file_item = self._extract_outbound_file(segment)
                    if file_item is not None:
                        files.append(file_item)
                        resolved_media += 1

        # 表情包要按图片发出去：MaiBot 的纯文本里只有「[表情包: 描述]」这类占位，
        # 不能拿它当正文，只有媒体完全取不到内容时才退回纯文本。
        if not "".join(texts).strip() and (not media_segments or resolved_media == 0):
            plain_text = message.get("processed_plain_text")
            if isinstance(plain_text, str):
                texts.append(plain_text)
        if media_segments and not resolved_media:
            self.logger.warning("回复中的 %s 个媒体分段都没有取到内容，已退回纯文本", media_segments)

        return "".join(texts).strip(), images, audios, files

    def _segment_to_data_url(
        self,
        segment: Dict[str, Any],
        default_mime: str,
        *,
        kind: str = "image",
    ) -> str:
        """把二进制消息段转换成 QQPilot 可读取的 Data URL 或远程 URL。

        MaiBot 的出站分段里，二进制可能放在 binary_data_base64，也可能直接放在
        data（裸 base64）；两者都没有时，按分段里的 hash 到 MaiBot 的实例数据
        目录找回原件，保证表情包仍然按图片发出去。
        """

        encoded = segment.get("binary_data_base64")
        if isinstance(encoded, str) and encoded:
            url = self._base64_to_data_url(encoded, default_mime)
            if url:
                return url

        data = segment.get("data")
        if isinstance(data, str):
            if data.startswith(("data:", "http://", "https://")):
                return data
            # data 也可能是 MaiBot 的纯文本占位（如「[表情包: 描述]」），
            # 只有确实像媒体内容时才当二进制用。
            url = self._base64_to_data_url(data, default_mime, strict=True)
            if url:
                return url
        if isinstance(data, dict):
            data_url = data.get("url")
            if isinstance(data_url, str) and data_url.startswith(("data:", "http://", "https://")):
                return data_url

        media_hash = str(segment.get("hash") or "").strip()
        if media_hash:
            path = self._media_file_for_hash(media_hash, kind)
            if path is not None:
                try:
                    binary = path.read_bytes()
                except OSError:
                    binary = b""
                if binary:
                    return to_data_url(binary, mime_from_name(path.name, default_mime))
        return ""

    @staticmethod
    def _base64_to_data_url(encoded: str, default_mime: str, *, strict: bool = False) -> str:
        """把裸 base64 转成 Data URL。

        解码失败时返回空字符串；strict 为真时，还要求解码结果确实像目标媒体
        （图片/音频的文件头），避免把纯文本占位当成二进制。
        """

        compact = "".join(encoded.split())
        if not compact:
            return ""
        try:
            binary = base64.b64decode(compact, validate=True)
        except Exception:
            return ""
        if not binary:
            return ""
        mime = default_mime
        if strict:
            if default_mime.startswith("image/"):
                mime = detect_image_mime(binary, fallback="")
            elif default_mime.startswith("audio/"):
                mime = detect_attachment_mime(binary, fallback="")
            else:
                mime = default_mime
            if not mime:
                return ""
        elif default_mime.startswith("image/"):
            mime = detect_image_mime(binary, fallback=default_mime)
        return to_data_url(binary, mime)

    def _instance_media_dir(self) -> Optional[Path]:
        """定位 MaiBot 实例的数据目录（里面是 emoji/ 与 images/）。"""

        try:
            data_dir = Path(self.ctx.paths.data_dir)
        except Exception:
            return None
        for candidate in (data_dir, *data_dir.parents):
            if (candidate / "emoji").is_dir() or (candidate / "images").is_dir():
                return candidate
        return None

    def _media_file_for_hash(self, media_hash: str, kind: str) -> Optional[Path]:
        """按 hash 找回 MaiBot 已落盘的表情包或图片原件。"""

        if not re.fullmatch(r"[0-9a-f]{8,64}", media_hash):
            return None
        root = self._instance_media_dir()
        if root is None:
            return None
        folder = root / ("emoji" if kind == "emoji" else "images")
        if not folder.is_dir():
            return None
        try:
            candidates = sorted(folder.glob(f"{media_hash}.*"))
        except OSError:
            return None
        for path in candidates:
            if path.is_file():
                return path
        return None

    def _extract_outbound_file(self, segment: Dict[str, Any]) -> Optional[OutboundFile]:
        """解析 MaiBot 文件消息段，兼容 FileComponent 的几种负载写法。"""

        data = segment.get("data")
        if isinstance(data, str):
            if data.startswith(("data:", "http://", "https://")):
                return OutboundFile(url=data)
            return None
        if not isinstance(data, dict):
            return None

        name = str(data.get("name") or data.get("file_name") or data.get("filename") or "").strip()
        mime_type = str(data.get("mime_type") or data.get("mime") or "").strip()
        url = str(data.get("url") or data.get("file_url") or "").strip()
        local_path: Optional[Path] = None

        path_text = str(data.get("file_path") or data.get("path") or data.get("local_path") or "").strip()
        if path_text:
            local_candidate = Path(path_text.removeprefix("file://").removeprefix("FILE://"))
            try:
                if local_candidate.is_file():
                    local_path = local_candidate.resolve()
            except OSError:
                pass
        if url.startswith(("file://", "FILE://")):
            local_candidate = Path(url[7:])
            try:
                if local_candidate.is_file():
                    local_path = local_candidate.resolve()
                    url = ""
            except OSError:
                pass
        elif url and not url.startswith(("data:", "http://", "https://")):
            local_candidate = Path(url)
            try:
                if local_candidate.is_file():
                    local_path = local_candidate.resolve()
                url = ""
            except OSError:
                url = ""

        encoded = data.get("base64") or data.get("base64_data") or data.get("binary_data_base64")
        if isinstance(encoded, str) and encoded:
            if encoded.startswith("data:"):
                url = encoded
            else:
                try:
                    binary = base64.b64decode("".join(encoded.split()).encode("ascii"), validate=True)
                except Exception:
                    self.logger.warning("忽略无法解析 base64 的文件附件：%s", name or "<未命名>")
                else:
                    resolved_mime = mime_type or mime_from_name(name)
                    url = to_data_url(binary, resolved_mime)

        file_ref = str(data.get("file_ref") or "").strip()
        if local_path is None and file_ref:
            blob_path = self._resolve_file_reference(file_ref)
            if blob_path is not None:
                local_path = blob_path

        if local_path is not None and not url:
            url = self._read_local_file_as_data_url(local_path, mime_type or mime_from_name(name))

        if not url and local_path is None:
            if file_ref:
                self.logger.warning(
                    "文件段只有 file_ref，但未找到对应的 MaiBot blob，无法发送：%s",
                    name or file_ref[:24],
                )
            return None
        return OutboundFile(name=name, url=url, local_path=local_path, file_ref=file_ref)

    def _file_blob_dir(self) -> Optional[Path]:
        """查找 MaiBot 文件服务的 blob 目录。"""

        configured = self.config.attachment.file_blob_dir.strip()
        if configured:
            path = Path(configured).expanduser()
            if not path.is_absolute():
                path = Path(self.ctx.paths.data_dir) / path
            try:
                return path if path.is_dir() else None
            except OSError:
                return None

        data_dir = Path(self.ctx.paths.data_dir)
        # 标准实例：data/plugins/<plugin_id>/ -> data/files。
        for candidate in (
            data_dir.parent.parent / "files",
            data_dir.parent / "files",
            data_dir / "files",
        ):
            try:
                if candidate.is_dir():
                    return candidate
            except OSError:
                continue
        return None

    def _resolve_file_reference(self, file_ref: str) -> Optional[Path]:
        """把 32 位十六进制 file_ref 解析成本地 blob 路径。

        MaiBot 1.4.11 在消息网关里只传出 file_ref，不提供文件字节，也没有
        可用的聊天文件作用域令牌。因此这里只读取实例 data/files 中与
        file_ref 一一对应的 blob，并拒绝路径穿越和指向目录外的链接。
        """

        if re.fullmatch(r"[0-9a-f]{32}", file_ref) is None:
            return None
        blob_dir = self._file_blob_dir()
        if blob_dir is None:
            return None
        try:
            root = blob_dir.resolve()
            candidate = (root / f"{file_ref}.blob").resolve()
            if candidate.parent != root or not candidate.is_file():
                return None
        except OSError:
            return None
        return candidate

    def _read_local_file_as_data_url(self, path: Path, mime_type: str) -> str:
        """读取本地文件作为 ChatCompletion 回退；过大的文件只交给 UploadFiles。"""

        try:
            if path.stat().st_size > 32 * 1024 * 1024:
                return ""
            return to_data_url(path.read_bytes(), mime_type or mime_from_name(path.name))
        except OSError as exc:
            self.logger.warning("读取本地附件失败：%s（%s）", path, exc)
            return ""

    async def _upload_outbound_files(self, files: Sequence[OutboundFile]) -> List[OutboundFile]:
        """尝试用 UploadFiles 发送文件，返回仍需写入 ChatCompletion 的文件。"""

        if self._helpers is None or not self._helpers.has_upload_files:
            return list(files)

        with tempfile.TemporaryDirectory(prefix="qqpilot-upload-") as temp_dir:
            upload_paths: List[Path] = []
            uploaded_entries: List[OutboundFile] = []
            for file_item in files:
                path = self._materialize_file_for_upload(file_item, Path(temp_dir))
                if path is not None:
                    upload_paths.append(path)
                    uploaded_entries.append(file_item)

            if not upload_paths:
                return list(files)

            ok, detail = await self._helpers.upload_files(upload_paths)
            if not ok:
                self.logger.warning(
                    "UploadFiles 未成功，文件回退到 ChatCompletion 的 files 字段：%s",
                    detail or "未知错误",
                )
                return list(files)

            uploaded_ids = {id(item) for item in uploaded_entries}
            self.logger.info("UploadFiles 已发送 %s 个文件", len(uploaded_entries))
            return [item for item in files if id(item) not in uploaded_ids]

    def _materialize_file_for_upload(
        self,
        file_item: OutboundFile,
        temp_dir: Path,
    ) -> Optional[Path]:
        """把文件临时写到磁盘供 UploadFiles 使用，上传结束后自动删除。"""

        source_path: Optional[Path] = None
        binary = b""
        try:
            if file_item.local_path is not None and file_item.local_path.is_file():
                source_path = file_item.local_path
        except OSError:
            source_path = None
        if source_path is not None:
            mime_type = mime_from_name(file_item.name or source_path.name)
        elif file_item.url.startswith("data:"):
            try:
                mime_type, binary = parse_data_url(file_item.url)
            except ValueError:
                return None
        else:
            return None
        extension = resolve_attachment_extension(mime_type)
        fallback_name = source_path.name if source_path is not None else f"attachment.{extension}"
        original_name = Path((file_item.name or fallback_name).replace("\\", "/")).name.strip()
        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", original_name).strip(" .")[:120]
        if not safe_name:
            safe_name = f"attachment.{extension}"
        elif not Path(safe_name).suffix:
            safe_name = f"{safe_name}.{extension}"
        target_dir = temp_dir / uuid.uuid4().hex[:10]
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / safe_name
        try:
            if source_path is not None:
                shutil.copyfile(source_path, target)
            else:
                target.write_bytes(binary)
        except OSError as exc:
            self.logger.warning("临时写入待上传文件失败：%s", exc)
            return None
        return target

    def _outbound_conversation_id(self, message: Dict[str, Any]) -> Optional[str]:
        """根据 Host 消息中的群/用户信息定位等待中的会话。"""

        message_info = message.get("message_info")
        if not isinstance(message_info, dict):
            return None
        group_info = message_info.get("group_info")
        if isinstance(group_info, dict):
            group_id = str(group_info.get("group_id") or "").strip()
            if group_id:
                return group_id
        user_info = message_info.get("user_info")
        if isinstance(user_info, dict) and self._store is not None:
            user_id = str(user_info.get("user_id") or "").strip()
            if user_id:
                return self._store.private_conversation_for_user(user_id)
        return None

    def _pick_collector(self, conversation_id: Optional[str]) -> Optional[ReplyCollector]:
        """优先精确匹配会话，其次在唯一活跃请求时回退。"""

        with self._collectors_lock:
            if conversation_id and conversation_id in self._collectors:
                return self._collectors[conversation_id]
            collectors = list(self._collectors.values())
            if len(collectors) == 1:
                collector = collectors[0]
                # HTTP 请求与 WebSocket 会话同时存在时，别把 WebSocket 的回复
                # 塞进 HTTP 的等待请求里。
                if collector.transport == TRANSPORT_HTTP and self._is_websocket_conversation(conversation_id):
                    return None
                return collector
            if conversation_id:
                self.logger.debug("未找到会话 %s 对应的等待请求", conversation_id)
            return None

    def _is_websocket_conversation(self, conversation_id: Optional[str]) -> bool:
        """判断这个会话是不是由 WebSocket 通道推送进来的。"""

        if not conversation_id:
            return False
        with self._ws_chats_lock:
            return conversation_id in self._ws_chats

    def _remember_websocket_chat(self, conversation_id: str, chat_name: str) -> None:
        """记住会话与 QQPilot 聊天标题的对应关系。"""

        title = (chat_name or "").strip()
        if not conversation_id or not title:
            return
        with self._ws_chats_lock:
            self._ws_chats[conversation_id] = title

    def _websocket_chat_for(
        self,
        conversation_id: Optional[str],
        message: Dict[str, Any],
    ) -> Optional[str]:
        """找出这条回复该发往的 QQPilot 聊天标题。"""

        with self._ws_chats_lock:
            if conversation_id:
                chat_name = self._ws_chats.get(conversation_id)
                if chat_name:
                    return chat_name
            marker = self._message_conversation_marker(message)
            if marker:
                chat_name = self._ws_chats.get(marker)
                if chat_name:
                    return chat_name
            if len(self._ws_chats) == 1:
                # 只有一个 WebSocket 会话时，回复按它发送。
                return next(iter(self._ws_chats.values()))
        return None

    @staticmethod
    def _message_conversation_marker(message: Dict[str, Any]) -> Optional[str]:
        """读取消息里携带的插件会话标记。"""

        message_info = message.get("message_info")
        if not isinstance(message_info, dict):
            return None
        additional = message_info.get("additional_config")
        if not isinstance(additional, dict):
            return None
        marker = str(additional.get("qqpilot_conversation_id") or "").strip()
        return marker or None

    def _enqueue_websocket_reply(
        self,
        chat_name: str,
        text: str,
        images: Sequence[str],
        audios: Sequence[str],
        files: Sequence[str],
    ) -> None:
        """把回复排进 WebSocket 发送队列，由发送任务用 SendMessage 发回。"""

        outbound = self._ws_outbound
        if outbound is None:
            self.logger.warning("WebSocket 未连接，回复无法发回：%s", chat_name)
            return
        piece = ReplyPiece(
            text=text or "",
            images=list(images),
            audios=list(audios),
            files=list(files),
        )
        item = (chat_name, piece, {"images": 0, "audios": 0, "files": 0})
        loop = self._loop
        try:
            if loop is not None:
                loop.call_soon_threadsafe(outbound.put_nowait, item)
            else:
                outbound.put_nowait(item)
        except RuntimeError:
            self.logger.warning("事件循环已关闭，回复无法发回：%s", chat_name)

    # ------------------------------------------------------------------ 健康检查

    def health_payload(self) -> Dict[str, Any]:
        """返回可直接用于排障的健康状态。"""

        stats = self._store.stats() if self._store is not None else {}
        helpers = self._helpers.describe() if self._helpers is not None else {}
        return {
            "status": "ok" if self._ready else "not_ready",
            "plugin": "QQPilotAdapter",
            "version": PLUGIN_VERSION,
            "gateway": GATEWAY_NAME,
            "listen": {"host": self._bound_host, "port": self._bound_port},
            "active_requests": len(self._collectors),
            "websocket": {
                "enabled": bool(self.config.websocket.enabled),
                "state": self._ws_state,
                "url": self.config.websocket.url,
                "connected": bool(self._ws_client is not None and self._ws_client.connected),
                "chats": len(self._ws_chats),
                "pending_chats": len(self._ws_backlog),
            },
            "store": stats,
            "helpers": helpers,
        }

    @property
    def is_ready(self) -> bool:
        """当前网关是否已就绪。"""

        return self._ready


def create_plugin() -> QQPilotPlugin:
    """SDK 插件工厂函数。"""

    return QQPilotPlugin()
