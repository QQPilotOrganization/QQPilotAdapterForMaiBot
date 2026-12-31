"""QQPilot WebSocket 协议处理的单元测试。"""

import base64

from QQPilotAdapter.ws_protocol import (
    build_get_chat_names,
    build_get_messages,
    build_outgoing_message,
    build_send_message,
    base64_to_data_url,
    is_auth_failure,
    message_to_inbound,
    new_message_to_inbound,
    parse_new_message,
    response_is_ok,
    response_reason,
    with_authorization,
)

PNG_1X1 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
    "/x8AAusB9Y9ZQmcAAAAASUVORK5CYII="
)


def test_base64_to_data_url_detects_png() -> None:
    url = base64_to_data_url(PNG_1X1)
    assert url.startswith("data:image/png;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == base64.b64decode(PNG_1X1)


def test_base64_to_data_url_keeps_existing_urls() -> None:
    assert base64_to_data_url("data:image/jpeg;base64,AAAA") == "data:image/jpeg;base64,AAAA"
    assert base64_to_data_url("https://example.com/a.png") == "https://example.com/a.png"


def test_base64_to_data_url_rejects_broken_data() -> None:
    assert base64_to_data_url("") == ""
    assert base64_to_data_url("!!!not base64!!!") == ""


def test_parse_new_message_reads_chat_name_and_messages() -> None:
    payload = {
        "operation": "NewMessage",
        "chatName": "测试群 (8)",
        "messages": [{"time": "2026-10-17 10:00:00", "name": "Alice", "content": "在吗"}],
    }
    chat_name, messages = parse_new_message(payload)
    assert chat_name == "测试群 (8)"
    assert len(messages) == 1

    assert parse_new_message({"operation": "SendMessage"}) == ("", [])
    assert parse_new_message({"chatName": "x"}) == ("", [])


def test_message_to_inbound_uses_real_name_and_converts_images() -> None:
    message = message_to_inbound(
        {
            "time": "2026-10-17T10:00:00.1300132+08:00",
            "name": "昵称",
            "realName": "真实名",
            "content": "你好",
            "ownByMySelf": False,
            "image": [PNG_1X1],
        }
    )
    assert message is not None
    assert message.username == "真实名"
    assert message.content == "你好"
    assert message.own_by_myself is False
    assert len(message.images) == 1
    assert message.images[0].startswith("data:image/png;base64,")
    assert message.fingerprint
    assert message.user_id.startswith("qqpilot_user_")
    assert message.timestamp_seconds > 0


def test_message_to_inbound_marks_own_messages_and_requires_username() -> None:
    own = message_to_inbound(
        {"time": "2026-10-17 10:00:00", "name": "我", "content": "自己发的", "ownByMySelf": True}
    )
    assert own is not None
    assert own.own_by_myself is True

    assert message_to_inbound({"time": "2026-10-17 10:00:00", "content": "没有用户名"}) is None


def test_new_message_to_inbound_skips_invalid_entries() -> None:
    chat_name, messages = new_message_to_inbound(
        {
            "operation": "NewMessage",
            "chatName": "群",
            "messages": [
                {"time": "2026-10-17 10:00:00", "name": "Alice", "content": "第一条"},
                {"time": "2026-10-17 10:00:01", "content": "没有用户名"},
            ],
        }
    )
    assert chat_name == "群"
    assert len(messages) == 1
    assert messages[0].content == "第一条"


def test_build_requests_match_qqpilot_protocol() -> None:
    assert build_get_chat_names() == {"operation": "GetChatNames"}
    assert build_get_messages("群名") == {"operation": "GetMessages", "identifier": "群名"}

    payload = build_send_message("群名", [{"content": "你好"}])
    assert payload == {
        "operation": "SendMessage",
        "identifier": "群名",
        "messages": [{"content": "你好"}],
    }


def test_build_outgoing_message_keeps_attachments() -> None:
    message = build_outgoing_message(
        "文字",
        images=["data:image/png;base64,AAA"],
        audios=[],
        files=["data:text/plain;base64,BBB"],
    )
    assert message["content"] == "文字"
    assert message["image"] == ["data:image/png;base64,AAA"]
    assert "audios" not in message
    assert message["files"] == ["data:text/plain;base64,BBB"]


def test_with_authorization_adds_token_only_when_present() -> None:
    assert with_authorization({"operation": "GetChatNames"}) == {"operation": "GetChatNames"}
    assert with_authorization({"operation": "GetChatNames"}, "") == {"operation": "GetChatNames"}
    assert with_authorization({"operation": "GetChatNames"}, "  ") == {"operation": "GetChatNames"}

    payload = with_authorization({"operation": "GetChatNames"}, " secret ")
    assert payload["authorization"] == "secret"
    assert payload["operation"] == "GetChatNames"


def test_is_auth_failure_detects_unverified() -> None:
    assert is_auth_failure({"ok": False, "why": "未验证"}) is True
    assert is_auth_failure({"ok": False, "why": "不存在的群聊"}) is False
    assert is_auth_failure({"ok": True}) is False
    assert is_auth_failure({}) is False

def test_response_helpers() -> None:
    assert response_is_ok({"ok": True}) is True
    assert response_is_ok({"ok": False, "why": "不存在的群聊"}) is False
    assert response_is_ok({"chatNames": ["a"]}) is True
    assert response_is_ok({}) is False
    assert response_reason({"ok": False, "why": "未提取到消息"}) == "未提取到消息"
    assert response_reason({"ok": False}) == "未知错误"
