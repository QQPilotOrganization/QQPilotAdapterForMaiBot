"""QQPilot WebSocket 协议的数据处理。

QQPilot 在 ``server_url = websocket`` 时会启动一个 WebSocket 服务器
（默认 ``ws://127.0.0.1:8765``，端口由 ``config.ini`` 的
``websocket_port`` 决定）：

- **主动推送** ``NewMessage``：带聊天标题 ``chatName`` 与本次读到的
  全部消息（QQPilot 不去重，同一份上下文会被反复推送）；
- **接受请求** ``GetChatNames`` / ``GetMessages`` / ``SendMessage``，
  返回 ``{"ok":true,...}`` 或 ``{"ok":false,"why":"..."}``。

本模块只做纯数据处理，不依赖网络库，便于单元测试。Windows 版
（``qqpilot5/src/websocket.rs``）与 Linux-Next 版（``src/websocket.ts``）
的协议字段完全一致。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

import base64
import binascii

from .media import detect_image_mime
from .protocol import InboundMessage, message_fingerprint, parse_timestamp, stable_user_id

OPERATION_NEW_MESSAGE = "NewMessage"
OPERATION_GET_CHAT_NAMES = "GetChatNames"
OPERATION_GET_MESSAGES = "GetMessages"
OPERATION_SEND_MESSAGE = "SendMessage"

#: QQPilot 在鉴权失败时返回的 ``why``。
AUTH_FAILED_REASON = "未验证"


def with_authorization(payload: Dict[str, Any], auth_token: str = "") -> Dict[str, Any]:
    """给请求带上 ``authorization`` 字段。

    QQPilot 1.5.21+ 的 WebSocket API：设置了 ``api_key`` 时，每个请求都必须带上
    相同的 ``authorization`` 值，否则返回 ``{"ok": false, "why": "未验证"}``。
    没有设置 ``api_key`` 时不需要这个字段。
    """

    token = (auth_token or "").strip()
    if not token:
        return payload
    return {**payload, "authorization": token}


def build_get_chat_names() -> Dict[str, Any]:
    """构造获取全部聊天名称的请求。

    鉴权握手也用它：QQPilot 要求新连接先发一条带 ``authorization`` 的请求，
    之后才会向这个连接推送 ``NewMessage``。
    """

    return {"operation": OPERATION_GET_CHAT_NAMES}


def build_get_messages(identifier: str) -> Dict[str, Any]:
    """构造读取某个聊天历史消息的请求。"""

    return {"operation": OPERATION_GET_MESSAGES, "identifier": identifier}


def build_send_message(identifier: str, messages: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """构造发送消息的请求。

    ``messages`` 的每一项对应一条 QQ 消息，QQPilot 会按顺序逐条发送，
    因此多段回复拆成多项与 HTTP 模式下用 ``[[NEXT]]`` 分隔的效果一致。
    """

    return {
        "operation": OPERATION_SEND_MESSAGE,
        "identifier": identifier,
        "messages": list(messages),
    }


def build_outgoing_message(
    text: str,
    images: Sequence[str] = (),
    audios: Sequence[str] = (),
    files: Sequence[str] = (),
) -> Dict[str, Any]:
    """把一段回复整理成 ``SendMessage`` 的单条消息。"""

    message: Dict[str, Any] = {"content": text or ""}
    if images:
        message["image"] = list(images)
    if audios:
        message["audios"] = list(audios)
    if files:
        message["files"] = list(files)
    return message


def parse_new_message(payload: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]]]:
    """从推送里取出聊天标题与原始消息列表。

    不是 ``NewMessage`` 推送时返回空标题与空列表。
    """

    if not isinstance(payload, dict):
        return "", []
    if str(payload.get("operation") or "") != OPERATION_NEW_MESSAGE:
        return "", []
    chat_name = str(payload.get("chatName") or "").strip()
    raw_messages = payload.get("messages")
    if not isinstance(raw_messages, list):
        return chat_name, []
    return chat_name, [item for item in raw_messages if isinstance(item, dict)]


def base64_to_data_url(data: str, *, fallback_mime: str = "image/png") -> str:
    """把 QQPilot 推送的裸 base64 图片转成 Data URL。

    已经是 Data URL 或 http(s) 地址时原样返回；无法解码时返回空字符串。
    """

    if not isinstance(data, str) or not data.strip():
        return ""
    text = data.strip()
    if text.startswith(("data:", "http://", "https://")):
        return text
    compact = "".join(text.split())
    if not compact or len(compact) % 4 == 1:
        return ""
    try:
        binary = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError):
        return ""
    if not binary:
        return ""
    mime = detect_image_mime(binary, fallback=fallback_mime)
    return f"data:{mime};base64,{base64.b64encode(binary).decode('ascii')}"


def message_to_inbound(raw: Dict[str, Any]) -> Optional[InboundMessage]:
    """把一条 ``NewMessage`` 消息转成 ``InboundMessage``。

    用户名缺失时返回 None：用户名是 Host 消息模型的必填字段。
    """

    if not isinstance(raw, dict):
        return None
    username = str(raw.get("realName") or raw.get("name") or "").strip()
    if not username:
        return None

    timestamp_text = str(raw.get("time") or "").strip()
    content = str(raw.get("content") or "")
    images: List[str] = []
    raw_images = raw.get("image")
    if isinstance(raw_images, list):
        for item in raw_images:
            url = base64_to_data_url(item) if isinstance(item, str) else ""
            if url:
                images.append(url)

    own_by_myself = bool(raw.get("ownByMySelf"))
    fingerprint = message_fingerprint(timestamp_text, username, content, images, [])
    return InboundMessage(
        timestamp_text=timestamp_text,
        username=username,
        content=content,
        timestamp_seconds=parse_timestamp(timestamp_text),
        images=images,
        emojis=[],
        fingerprint=fingerprint,
        user_id=stable_user_id(username),
        own_by_myself=own_by_myself,
    )


def new_message_to_inbound(payload: Dict[str, Any]) -> Tuple[str, List[InboundMessage]]:
    """把一次 ``NewMessage`` 推送解析成聊天标题与消息列表。"""

    chat_name, raw_messages = parse_new_message(payload)
    messages: List[InboundMessage] = []
    for raw in raw_messages:
        message = message_to_inbound(raw)
        if message is not None:
            messages.append(message)
    return chat_name, messages


def response_is_ok(response: Dict[str, Any]) -> bool:
    """判断 QQPilot 的响应是否成功。"""

    if not isinstance(response, dict):
        return False
    if "ok" in response:
        return bool(response.get("ok"))
    # GetChatNames 成功时返回 {"chatNames": [...]}，没有 ok 字段。
    return "chatNames" in response or "messages" in response


def response_reason(response: Dict[str, Any]) -> str:
    """取出响应里的失败原因。"""

    if not isinstance(response, dict):
        return "未知错误"
    reason = response.get("why")
    if isinstance(reason, str) and reason.strip():
        return reason.strip()
    return "未知错误"


def is_auth_failure(response: Dict[str, Any]) -> bool:
    """判断响应是否是「未验证」。"""

    if not isinstance(response, dict):
        return False
    if response.get("ok") is not False:
        return False
    return str(response.get("why") or "").strip() == AUTH_FAILED_REASON
