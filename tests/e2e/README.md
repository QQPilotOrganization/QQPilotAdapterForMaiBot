# 模拟 LLM 的端到端冒烟测试

`mock_openai_server.py` 仅用于测试，不会被插件自动加载。它实现 `/v1/chat/completions`，支持普通 JSON 与 SSE：

- 请求工具中包含 `reply` 和 `wait` 时，返回一次合法的 `reply` 工具调用；
- 对话历史里已经有过 `reply` 调用时返回 `wait`，避免重复回复；
- 其他请求（例如 MaiBot 的 replyer）返回 `--reply-text` 指定的固定文本。

它用于验证真实 MaiBot 的入站、Planner、replyer、出站网关和本插件之间的完整链路，不依赖大型模型。

## 手动步骤

1. 停止 MaiBot，备份 `<MaiBot 实例>/host/model_catalog.toml`。
2. 仅在该测试期间，把测试所用 provider 的 `base_url` 改为：

   ```text
   http://127.0.0.1:7800/v1
   ```

3. 启动模拟服务：

   ```powershell
   python tests/e2e/mock_openai_server.py --port 7800 --log temp/e2e/mock_requests.jsonl
   ```

4. 启动 MaiBot，确认插件已就绪后，向 `http://127.0.0.1:7749/v1/chat/completions` 发送一条消息。期望响应包含：

   ```json
   {
     "choices": [
       {
         "message": {
           "role": "assistant",
           "content": "联调成功"
         }
       }
     ]
   }
   ```

5. 测试完成后停止 MaiBot 和模拟服务，恢复 `model_catalog.toml`，删除测试产生的会话、消息与插件数据库，再启动 MaiBot。

`--log` 会记录每次模型请求和模拟响应，便于检查 MaiBot 发出的工具定义、流式标志与最终工具调用。不要把测试用 provider 地址留在正式配置里。
