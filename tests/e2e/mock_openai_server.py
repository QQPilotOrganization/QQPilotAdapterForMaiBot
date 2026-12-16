"""仅用于端到端测试的 OpenAI ChatCompletion 模拟服务。

它不实现通用大模型，只返回两类固定结果：
- 带 reply / wait 工具声明时，返回一次合法的 ``reply`` 工具调用；若历史里
  已有 reply 调用，则返回 ``wait``，避免重复回复。
- 其他请求（例如 MaiBot 的 replyer）返回一段固定文本。

用法：
    python tests/e2e/mock_openai_server.py --port 7800 --reply-text 联调成功
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import argparse
import json
import sys
import threading
import time
import uuid


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts: list[str] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                texts.append(str(part.get("text") or ""))
        return "\n".join(texts)
    return ""


def _tool_name(tool: dict[str, Any]) -> str:
    function = tool.get("function")
    if isinstance(function, dict):
        return str(function.get("name") or "")
    return str(tool.get("name") or "")


def _find_tool(body: dict[str, Any], name: str) -> dict[str, Any] | None:
    raw_tools = body.get("tools")
    if not isinstance(raw_tools, list):
        return None
    for tool in raw_tools:
        if isinstance(tool, dict) and _tool_name(tool) == name:
            return tool
    return None


def _has_prior_reply_call(messages: Any) -> bool:
    if not isinstance(messages, list):
        return False
    for message in messages:
        if not isinstance(message, dict):
            continue
        for tool_call in message.get("tool_calls") or []:
            if not isinstance(tool_call, dict):
                continue
            function = tool_call.get("function")
            if isinstance(function, dict) and function.get("name") == "reply":
                return True
    return False


def _required_value(spec: dict[str, Any]) -> Any:
    enum_values = spec.get("enum")
    if isinstance(enum_values, list) and enum_values:
        return enum_values[0]
    value_type = spec.get("type")
    if value_type == "string":
        return "mock"
    if value_type == "integer":
        return int(spec.get("minimum") or 0)
    if value_type == "number":
        return float(spec.get("minimum") or 0)
    if value_type == "boolean":
        return True
    if value_type == "array":
        return []
    if value_type == "object":
        return {}
    return "mock"


def _tool_arguments(tool: dict[str, Any], reply_text: str) -> dict[str, Any]:
    function = tool.get("function") if isinstance(tool.get("function"), dict) else {}
    parameters = function.get("parameters") if isinstance(function, dict) else None
    schema = parameters if isinstance(parameters, dict) else {}
    properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = schema.get("required") if isinstance(schema.get("required"), list) else []
    args: dict[str, Any] = {
        "chat_anlyze": "用户在私聊中提出一个简单请求，当前对话没有待处理的其他事项。",
        "reply_intent": f"直接回复：{reply_text}",
        "reply_style": "简短表达",
        "after_reply": "wait",
    }
    for key in required:
        if key in args:
            continue
        specs = properties.get(key) if isinstance(properties.get(key), dict) else {}
        args[str(key)] = _required_value(specs)
    return {key: value for key, value in args.items() if not properties or key in properties}


def _tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f"call_mock_{uuid.uuid4().hex[:16]}",
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(arguments, ensure_ascii=False, separators=(",", ":")),
        },
    }


def build_completion(body: dict[str, Any], reply_text: str) -> dict[str, Any]:
    """根据请求中的工具声明构造一个确定的 ChatCompletion 响应。"""

    model = str(body.get("model") or "mock-model")
    reply_tool = _find_tool(body, "reply")
    wait_tool = _find_tool(body, "wait")
    messages = body.get("messages")
    tool_calls: list[dict[str, Any]] = []
    content = reply_text
    finish_reason = "stop"

    if reply_tool is not None and wait_tool is not None:
        if _has_prior_reply_call(messages):
            tool_calls = [_tool_call("wait", _tool_arguments(wait_tool, reply_text))]
        else:
            tool_calls = [_tool_call("reply", _tool_arguments(reply_tool, reply_text))]
        content = ""
        finish_reason = "tool_calls"
    elif wait_tool is not None and _has_prior_reply_call(messages):
        tool_calls = [_tool_call("wait", _tool_arguments(wait_tool, reply_text))]
        content = ""
        finish_reason = "tool_calls"

    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": f"chatcmpl-mock-{uuid.uuid4().hex[:16]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
        "usage": {
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "total_tokens": 2,
        },
    }


def _sse_chunks(body: dict[str, Any], completion: dict[str, Any]) -> list[dict[str, Any]]:
    completion_id = completion["id"]
    created = completion["created"]
    model = completion["model"]
    choice = completion["choices"][0]
    message = choice["message"]
    tool_calls = message.get("tool_calls") or []
    chunks: list[dict[str, Any]] = []

    def add(delta: dict[str, Any], finish_reason: str | None = None) -> None:
        chunks.append(
            {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "delta": delta,
                        "finish_reason": finish_reason,
                    }
                ],
            }
        )

    add({"role": "assistant", "content": ""})
    if tool_calls:
        for index, tool_call in enumerate(tool_calls):
            function = tool_call["function"]
            add(
                {
                    "tool_calls": [
                        {
                            "index": index,
                            "id": tool_call["id"],
                            "type": "function",
                            "function": {"name": function["name"], "arguments": ""},
                        }
                    ]
                }
            )
            add({"tool_calls": [{"index": index, "function": {"arguments": function["arguments"]}}]})
    elif message.get("content"):
        add({"content": message["content"]})
    add({}, choice["finish_reason"])

    stream_options = body.get("stream_options")
    if isinstance(stream_options, dict) and stream_options.get("include_usage"):
        chunks.append(
            {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [],
                "usage": completion["usage"],
            }
        )
    return chunks


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "QQPilotMockOpenAI/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        if self.server.verbose:  # type: ignore[attr-defined]
            super().log_message(fmt, *args)

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        return self.rfile.read(max(length, 0))

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)
        self.close_connection = True

    def _send_sse(self, body: dict[str, Any], completion: dict[str, Any]) -> None:
        chunks = _sse_chunks(body, completion)
        text = "".join(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n" for chunk in chunks)
        text += "data: [DONE]\n\n"
        raw = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)
        self.close_connection = True

    def _log_request(self, path: str, body: dict[str, Any], completion: dict[str, Any]) -> None:
        log_path = self.server.log_path  # type: ignore[attr-defined]
        if log_path is None:
            return
        record = {
            "time": time.time(),
            "path": path,
            "body": body,
            "response": completion,
        }
        with self.server.log_lock:  # type: ignore[attr-defined]
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send_json(200, {"status": "ok", "reply_text": self.server.reply_text})  # type: ignore[attr-defined]
            return
        if path.endswith("/models"):
            self._send_json(
                200,
                {"object": "list", "data": [{"id": "mock-model", "object": "model", "owned_by": "test"}]},
            )
            return
        self._send_json(404, {"error": {"message": "not found", "type": "not_found_error"}})

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if not path.endswith("/chat/completions"):
            self._send_json(404, {"error": {"message": "not found", "type": "not_found_error"}})
            return
        try:
            raw = self._read_body()
            body = json.loads(raw.decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("request body must be a JSON object")
            completion = build_completion(body, self.server.reply_text)  # type: ignore[attr-defined]
            self._log_request(path, body, completion)
            if bool(body.get("stream", False)):
                self._send_sse(body, completion)
            else:
                self._send_json(200, completion)
        except Exception as exc:
            print(f"mock server error: {exc}", file=sys.stderr, flush=True)
            self._send_json(500, {"error": {"message": str(exc), "type": "server_error"}})


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        reply_text: str,
        log_path: Path | None,
        verbose: bool,
    ) -> None:
        self.reply_text = reply_text
        self.log_path = log_path
        self.verbose = verbose
        self.log_lock = threading.Lock()
        super().__init__(address, _Handler)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7800)
    parser.add_argument("--reply-text", default="联调成功")
    parser.add_argument("--log", type=Path, default=None)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    if args.log is not None:
        args.log.parent.mkdir(parents=True, exist_ok=True)
    server = _Server(
        (args.host, args.port),
        reply_text=args.reply_text,
        log_path=args.log,
        verbose=args.verbose,
    )
    print(f"mock OpenAI server listening on http://{args.host}:{args.port}/v1", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
