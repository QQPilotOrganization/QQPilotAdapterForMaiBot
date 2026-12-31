"""QQPilot WebSocket 客户端。

QQPilot 在 ``server_url = websocket`` 时会启动一个 WebSocket 服务器，把新读到的
聊天消息以 ``NewMessage`` 主动推给客户端，并接受 ``GetChatNames`` /
``GetMessages`` / ``SendMessage`` 请求。

**鉴权**：QQPilot 设置了 ``api_key`` 时，每个请求都必须带上相同的
``authorization`` 字段；并且新连接要先发出这样一条请求完成鉴权，之后才会收到
``NewMessage`` 推送。令牌由本客户端统一持有并附加到每个请求上，调用方无需关心。

**协议没有请求 ID**：响应与推送共用同一条连接。因此这里采用「同一时刻只允许
一个请求在途」的串行策略把响应和请求一一对应；``NewMessage`` 走独立分支，
不会被误当成响应。断线时用哨兵值唤醒等待中的请求，避免一直等到超时。

依赖 ``websockets``（>=13，asyncio 实现），未安装时构造函数会抛出
``WebSocketUnavailableError``，调用方据此降级而不是让插件整体失败。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any, Callable, Dict, Optional

from .ws_protocol import with_authorization

try:  # websockets >= 13 的 asyncio 实现
    from websockets.asyncio.client import connect as _ws_connect

    WEBSOCKETS_AVAILABLE = True
except ImportError:  # pragma: no cover - 环境未安装依赖
    _ws_connect = None  # type: ignore[assignment]
    WEBSOCKETS_AVAILABLE = False

STATE_IDLE = "idle"
STATE_CONNECTING = "connecting"
STATE_CONNECTED = "connected"
STATE_RECONNECTING = "reconnecting"
STATE_STOPPED = "stopped"

# 断线时放进响应队列的哨兵值：不是合法的响应字典。
_DISCONNECTED = object()


class WebSocketError(RuntimeError):
    """WebSocket 客户端的通用错误。"""


class WebSocketUnavailableError(WebSocketError):
    """依赖缺失或连接不可用。"""


class WebSocketTimeoutError(WebSocketError):
    """等待 QQPilot 响应超时。"""


class QQPilotWebSocketClient:
    """连接 QQPilot 的 WebSocket 服务器。

    客户端只负责传输：收到 ``NewMessage`` 时回调上层，其余报文按「一次一个请求」
    的规则配对返回。
    """

    def __init__(
        self,
        url: str,
        *,
        logger: logging.Logger,
        on_new_message: Callable[[Dict[str, Any]], None],
        on_state_change: Optional[Callable[[str], None]] = None,
        auth_token: str = "",
        connect_timeout_sec: float = 10.0,
        request_timeout_sec: float = 30.0,
        reconnect_min_sec: float = 2.0,
        reconnect_max_sec: float = 30.0,
        max_message_bytes: int = 32 * 1024 * 1024,
    ) -> None:
        self.url = url
        self._logger = logger
        self._on_new_message = on_new_message
        self._on_state_change = on_state_change
        self._auth_token = (auth_token or "").strip()
        self._connect_timeout_sec = max(float(connect_timeout_sec), 1.0)
        self._request_timeout_sec = max(float(request_timeout_sec), 1.0)
        self._reconnect_min_sec = max(float(reconnect_min_sec), 0.5)
        self._reconnect_max_sec = max(float(reconnect_max_sec), self._reconnect_min_sec)
        self._max_message_bytes = int(max_message_bytes)

        self._state = STATE_IDLE
        self._task: Optional[asyncio.Task[None]] = None
        self._socket: Any = None
        self._responses: Optional[asyncio.Queue[Any]] = None
        self._request_lock: Optional[asyncio.Lock] = None

    # ------------------------------------------------------------------ 状态

    @property
    def state(self) -> str:
        """当前连接状态。"""

        return self._state

    @property
    def connected(self) -> bool:
        """当前是否已连上 QQPilot。"""

        return self._state == STATE_CONNECTED and self._socket is not None

    def _set_state(self, state: str) -> None:
        if state == self._state:
            return
        self._state = state
        if self._on_state_change is not None:
            try:
                self._on_state_change(state)
            except Exception:  # pragma: no cover - 回调异常不应影响连接
                self._logger.exception("WebSocket 状态回调失败")

    # ------------------------------------------------------------------ 生命周期

    async def start(self) -> None:
        """启动连接线程（协程）。"""

        if not WEBSOCKETS_AVAILABLE:
            raise WebSocketUnavailableError(
                "缺少 websockets 依赖，无法使用 WebSocket 模式；请先安装：pip install websockets"
            )
        if self._task is not None:
            return
        self._responses = asyncio.Queue()
        self._request_lock = asyncio.Lock()
        self._stopped = False
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """关闭连接并停止重连。"""

        self._stopped = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        socket, self._socket = self._socket, None
        if socket is not None:
            with contextlib.suppress(Exception):
                await socket.close()
        self._set_state(STATE_STOPPED)

    # ------------------------------------------------------------------ 连接

    async def _run(self) -> None:
        delay = self._reconnect_min_sec
        while not self._stopped:
            try:
                self._set_state(STATE_CONNECTING)
                async with _ws_connect(
                    self.url,
                    open_timeout=self._connect_timeout_sec,
                    ping_interval=20.0,
                    ping_timeout=20.0,
                    close_timeout=5.0,
                    max_size=self._max_message_bytes,
                ) as socket:
                    self._socket = socket
                    delay = self._reconnect_min_sec
                    self._set_state(STATE_CONNECTED)
                    await self._read_loop(socket)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._logger.warning("QQPilot WebSocket 连接异常：%s", exc)
            finally:
                self._socket = None
                self._notify_disconnected()
            if self._stopped:
                break
            self._set_state(STATE_RECONNECTING)
            self._logger.info("%.1f 秒后重连 QQPilot WebSocket：%s", delay, self.url)
            await asyncio.sleep(delay)
            delay = min(delay * 2, self._reconnect_max_sec)
        self._set_state(STATE_STOPPED)

    async def _read_loop(self, socket: Any) -> None:
        async for raw in socket:
            if self._stopped:
                break
            if isinstance(raw, (bytes, bytearray)):
                text = bytes(raw).decode("utf-8", "replace")
            else:
                text = str(raw)
            self._handle_text(text)

    def _handle_text(self, text: str) -> None:
        try:
            payload = json.loads(text)
        except (json.JSONDecodeError, TypeError, ValueError):
            self._logger.debug("忽略无法解析的 WebSocket 报文")
            return
        if not isinstance(payload, dict):
            return
        if str(payload.get("operation") or "") == "NewMessage":
            try:
                self._on_new_message(payload)
            except Exception:
                self._logger.exception("处理 QQPilot 推送的新消息时出错")
            return
        responses = self._responses
        if responses is not None:
            responses.put_nowait(payload)

    def _notify_disconnected(self) -> None:
        """通知等待中的请求：连接已经断开。"""

        responses = self._responses
        if responses is not None:
            responses.put_nowait(_DISCONNECTED)

    # ------------------------------------------------------------------ 请求

    async def request(
        self,
        payload: Dict[str, Any],
        *,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """发送一个请求并等待它的响应。

        同一时刻只允许一个请求在途：响应队列里可能残留上一次超时后迟到的
        响应，发送前先清空，保证响应与请求一一对应。
        """

        if not WEBSOCKETS_AVAILABLE:
            raise WebSocketUnavailableError("缺少 websockets 依赖")
        socket = self._socket
        responses = self._responses
        lock = self._request_lock
        if socket is None or responses is None or lock is None:
            raise WebSocketUnavailableError("QQPilot WebSocket 尚未连接")
        wait = self._request_timeout_sec if timeout is None else max(float(timeout), 0.1)

        async with lock:
            while not responses.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    responses.get_nowait()
            # 每个请求都带上鉴权字段：QQPilot 设置了 api_key 时缺一个都会被拒绝。
            body = with_authorization(payload, self._auth_token)
            await socket.send(json.dumps(body, ensure_ascii=False))
            try:
                response = await asyncio.wait_for(responses.get(), wait)
            except asyncio.TimeoutError as exc:
                raise WebSocketTimeoutError(f"等待 QQPilot 响应超时（{wait:.1f} 秒）") from exc
        if response is _DISCONNECTED:
            raise WebSocketUnavailableError("QQPilot WebSocket 连接已断开")
        if not isinstance(response, dict):
            raise WebSocketError("QQPilot 返回了无法解析的响应")
        return response
