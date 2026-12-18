# Changelog

## 3.1.0

### 适配新版 QQPilot 与 MaiBot

- 按 QQPilot ChatCompletion 附件协议补齐 `images`、`audios`、`files`，SSE 也会返回三类附件。
- 移除 `save_to_disk`、`ImagePath` 等旧图片持久化和删除策略；回复图片只通过响应字段返回。
- 新增 `UploadFiles` 辅助程序调用，支持 `url`、`base64`、本地路径和 MaiBot `file_ref`；失败时自动回退到 `files` 字段。
- 适配 MaiBot 1.4.x 文件服务：网关只提供 `file_ref` 时，从实例 `data/files` 的 blob 取文件，可用 `file_blob_dir` 覆盖目录。
- 支持出站 `voice` / `audio` / `record` 消息段，转换为 `audios` 附件。
- 新增 `get_chat_name` / `get_chat_name2`（Windows 与 Linux-Next 包装器）读取聊天标题，按标题稳定归类群聊；失败时仍用历史消息归类。
- 完全重复的请求在调用 OCR 前直接返回空回复。
- 新增 `/health` 中的辅助程序可用状态。

### 配置迁移

- 新增 `[helper]`、`[attachment]`；`max_reply_*` 从 `[image]` 移到 `[attachment]`，并增加音频、文件上限与 `file_blob_dir`。
- 旧 `[image]` 的持久化字段不再生效。
- 配置版本更新为 `3.1.0`。

### 验证

- 单元与集成测试共 35 个，全部通过。
- 新增 `tests/e2e/mock_openai_server.py` 模拟 LLM：返回合法的 `reply` 工具调用与固定回复文本，可用于验证真实 MaiBot 的 Planner、replyer、出站网关和本插件全链路。

### 打包

- 移除失败的旧子模块配置，改用 `Self-Compression-Executable` 子模块重新打包。
- 新增 `QQPilotAdapter.SCX` 清单，生成并保留 `QQPilotAdapter.exe`；运行它可生成 `QQPilotAdapter.zip`。

## 2.3.0

### 主要功能

- 重写为 maibot-plugin-sdk 适配器，使用 `on_load` / `on_unload` / `on_config_update` / `create_plugin` 生命周期。
- 修复 `No module named 'plugins.QQPilotAdapter'`：改用包内相对导入，兼容新版插件 Runner 的动态包名。
- 使用 `@MessageGateway` 同时处理 QQPilot 入站消息与 MaiBot 出站回复。
- 回复图片改为写入 `choices[0].message.images` 的 Data URL，适配 QQPilot 1.5.14+。
- 支持非流式 JSON 与 SSE 流式响应。

### 细节

- HTTP 服务改用 `ThreadingHTTPServer`，支持并发请求，并增加 `/health`、`/v1/models`、CORS 与可选 Bearer 鉴权。
- 增加配置项：监听地址/端口、访问令牌、请求体上限、回复总超时/空闲超时、图片落盘与保留策略。
- 会话归类改为“消息重叠度 + 参与者重合度”，避免旧关键词算法把不同群聊混在一起。
- 消息 ID、用户 ID 改为稳定哈希，支持跨进程去重，并修复 Python `hash()` 随机化导致用户 ID 变化的问题。
- 时间解析支持 ISO、`MM-DD HH:MM[:SS]`、`MM月DD日` 等 QQPilot 常见格式。
- 移除对 `colorama` 和全局 `print` 猴补丁的依赖，统一使用插件日志。
- 增加协议、存储与 HTTP 集成测试。
