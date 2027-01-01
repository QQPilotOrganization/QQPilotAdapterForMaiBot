# Changelog

## 3.5.0

### WebSocket 模式按双向通道处理回复

- WebSocket 模式不再要求「有等待中的 ChatCompletion 请求」：插件记住每个会话与
  QQPilot 聊天标题的对应关系，MaiBot 的回复无论什么时候到达，都直接用
  `SendMessage` 推回对应会话，不会再出现「收到 MaiBot 回复但当前没有等待中的
  QQPilot 请求，已丢弃」。
- 回复归属优先按会话 ID 精确匹配；HTTP 请求与 WebSocket 会话同时存在时，
  不会把 WebSocket 的回复塞进 HTTP 的等待请求。

### 表情包按图片发送

- MaiBot 的出站分段里，表情包/图片/语音的二进制可能放在 `binary_data_base64`，
  也可能直接放在 `data`（裸 base64）；两者都没有时，按分段里的 `hash` 到
  MaiBot 实例的 `data/emoji`、`data/images` 找回原件。
- 媒体回复不再把 MaiBot 纯文本里的「[表情包: 描述]」占位当成正文发出去：
  表情包作为图片发到 QQ，正文保持为空。

### 其他

- 版本号更新为 `3.5.0`（`_manifest.json`、`config.toml`、`config_version`）。

## 3.4.0

### 适配 MaiBot 1.5.0

- `_manifest.json` 的 `host_application` 上限从 `1.4.99` 提到 `1.5.99`：
  MaiBot 1.5.0 之前会落在「兼容升级窗口」内被**以兼容模式加载**并打出警告，
  现在改为正常加载。
- `pillow` 依赖去掉 `<14` 上限：MaiBot 1.5.0 要求 `pillow>=12.3.0`，
  插件若声明 `<14` 会在主程序将来安装 pillow 14 时被判为依赖冲突而**拒绝加载**。
- 适配 1.5.0 的实例目录结构：插件目录由 `MaiBot/plugins/` 变为
  `bots/<实例ID>/plugins/`；README 的安装步骤同步更新。
- 适配器类型不变：`plugin_type = "adapter"`，1.5.x 由适配器专用的 Supervisor 加载。

### 兼容性核对（1.4.11 → 1.5.0）

- 插件 SDK 仍为 2.24.0，`MessageGateway` 装饰器与 `PluginConfigBase` 接口未变。
- Host 侧 `host.route_message` / `host.update_message_gateway_state` 两个 RPC
  方法与参数契约未变，入站注入与出站回填无需改动。
- 标准消息字典构造（`message_utils`）未变，`group_info` / `user_info` 结构照旧。
- 文件服务仍提供 `file_ref`，附件发送链路不受影响。

### 其他

- 版本号更新为 `3.4.0`（`_manifest.json`、`config.toml`、`config_version`）。

## 3.3.0

### 对齐 QQPilot WebSocket API 鉴权（Malachite API v1.0.1）

- QQPilot 的 WebSocket API 新增鉴权：设置 `api_key` 后，每个请求都要带
  `authorization` 字段，且新连接必须先发出一条带鉴权的请求完成握手，
  之后才会收到 `NewMessage` 推送；未鉴权的请求返回 ``{"ok": false, "why": "未验证"}``。
- 新增 `[websocket] auth_token` 配置，值为 QQPilot 的 `api_key`；
  留空时沿用 `[server] auth_token`，同一个 api_key 只需填一次。
- 令牌由 WebSocket 客户端统一持有并附加到**每个**请求上（握手、`GetMessages`、
  `SendMessage`），调用方无需逐处传递，也不会漏发。
- 鉴权失败时日志直接给出可操作提示：把 QQPilot 的 api_key 填到
  `[websocket] auth_token`（或 `[server] auth_token`）。
- 断线重连后会自动重新握手鉴权。
- 未设置 `api_key` 的 QQPilot 不受影响：不带 `authorization` 字段即可，
  与旧版 Linux-Next 行为一致。

### 其他

- 版本号更新为 `3.3.0`（`_manifest.json`、`config.toml`、`config_version`）。
- 单元与集成测试共 57 个，全部通过；新增鉴权握手、令牌回退与鉴权失败的测试。

## 3.2.0

### 支持 QQPilot 的 WebSocket 模式

- 新增 `[websocket]` 配置段：适配器可作为客户端连接 QQPilot 的 WebSocket 服务器
  （QQPilot 把 `server_url` 设为 `websocket` 后启动，默认 `ws://127.0.0.1:8765`）。
- 接收 QQPilot 主动推送的 `NewMessage`，去重、归类会话后注入 MaiBot，
  并把回复通过 `SendMessage` 发回，支持文本、图片、音频与文件。
- 聊天标题直接取自推送里的 `chatName`，不再需要 `get_chat_name` 的 OCR 截图。
- 按 `ownByMySelf` 忽略自己发出的消息，避免自问自答（可用 `skip_own_messages` 关闭）。
- 断线自动重连：按 `reconnect_min_sec` 起指数退避，重连期间的消息会补发。
- 新增 `websockets`（>=13）依赖声明；依赖缺失时插件给出提示，HTTP 模式不受影响。
- 新增 `ws_protocol.py`（协议纯函数）与 `websocket_client.py`（异步客户端）。

### 与 HTTP 模式共存

- 两种模式可以同时开启：HTTP 仍监听 `[server] port`，WebSocket 另外建立客户端连接。
- WebSocket 模式不使用 `UploadFiles`：文件、音频、图片都放进 `SendMessage` 的对应字段，
  由 QQPilot 自己发送（`UploadFiles` 只会发给 QQ 当前打开的聊天）。
- MaiBot 每产出一段回复就立刻发一次 `SendMessage`，多段回复会变成多条 QQ 消息，
  等价于 HTTP 模式下的 `[[NEXT]]` 分隔。

### 其他

- `InboundMessage` 增加 `own_by_myself` 字段。
- `/health` 增加 `websocket` 段（状态、地址、是否已连接、待处理聊天数）。
- 版本号更新为 `3.2.0`（`_manifest.json`、`config.toml`、`config_version`）。
- 单元与集成测试共 52 个，全部通过；新增 WebSocket 协议单元测试与
  用真实 WebSocket 服务器模拟 QQPilot 的端到端集成测试。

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
