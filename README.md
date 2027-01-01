# QQPilotAdapter

把 [QQPilot](https://github.com/QQPilotOrganization/QQPilot) / QQPilotLinux-Next 的 OpenAI ChatCompletion 请求接入 [MaiBot](https://docs.mai-mai.org/) 的第三方适配器。

当前版本：**3.5.0**。适配 MaiBot 1.3.x–1.5.x（实测 1.5.0 / SDK 2.24.0）与 QQPilot 新版附件协议。

## 功能

- 接收 QQPilot 的聊天记录，注入 MaiBot，并把 MaiBot 回复作为 ChatCompletion 返回。
- 支持 **QQPilot 的 WebSocket 模式**：适配器作为客户端连上 QQPilot 的 WebSocket 服务器，接收 QQPilot 主动推送的新消息，并把回复通过 `SendMessage` 发回。
- 支持文本、图片、表情包、音频、文件；支持普通 JSON 与 SSE。
- 回复图片/音频/文件写入 `choices[0].message.images` / `audios` / `files`，不再依赖本插件把图片保存到磁盘。
- 可选调用 QQPilot 的 `UploadFiles` 直接上传文件；失败时自动回退到 ChatCompletion 的 `files`。
- 可选调用 `get_chat_name` / `get_chat_name2` 读取聊天标题，稳定区分群聊；失败时回退到历史消息归类。
- 按消息指纹去重，支持会话保留期、Bearer 鉴权、客户端断开检测和配置热更新。

## 安装

1. 将整个目录放到 MaiBot 实例的插件目录下（目录名保持不变）：
   - MaiBot 1.4.x：`MaiBot/plugins/QQPilotAdapter/`
   - MaiBot 1.5.x：实例目录改为 `bots/<实例ID>/plugins/QQPilotAdapter/`
   或者运行仓库根目录下的 `QQPilotAdapter.exe`，它会在当前目录生成 `QQPilotAdapter.zip`，然后在 MaiBot 的插件管理界面中选择该压缩包安装。

   ![alt text](image-4.png)

2. 确认 MaiBot 运行环境有 `maibot-plugin-sdk` 与 `Pillow`；当前 `_manifest.json` 支持 MaiBot 1.3.x–1.5.x、SDK 2.10+。
   插件以 `plugin_type = "adapter"` 声明，1.5.x 会由适配器专用的 Supervisor 加载。
3. 启动 MaiBot，确认日志出现：
   ```text
   QQPilot 适配器已就绪：在 QQPilot 中填写 http://127.0.0.1:7749/v1
   ```
4. 在 QQPilot 的服务器地址中填写：

   ```text
   http://127.0.0.1:7749/v1
   ```

   `model` 可任意填写，插件会原样回显。若设置了 `server.auth_token`，QQPilot 的 `api_key` 必须填写相同值。

## 重新打包

仓库已包含 `Self-Compression-Executable` 子模块、打包清单 `QQPilotAdapter.SCX`，以及生成并保留的 `QQPilotAdapter.exe`、`QQPilotAdapter.zip`。

初始化子模块后，在仓库根目录执行：

```powershell
git submodule update --init Self-Compression-Executable
.\Self-Compression-Executable\SCX.exe .\QQPilotAdapter.SCX
.\QQPilotAdapter.exe
```

第一条打包命令按 `QQPilotAdapter.SCX` 生成新的 `QQPilotAdapter.exe`；运行该 exe 后会在当前目录生成 `QQPilotAdapter.zip`。若要修改打包内容，编辑 `QQPilotAdapter.SCX` 后重新执行这两条打包命令。

## WebSocket 模式（QQPilot 1.5.21+ / Linux-Next）

QQPilot 的 WebSocket 模式下不再调用 LLM 自动回复，而是启动一个 WebSocket 服务器，
把新读到的消息以 `NewMessage` 主动推给客户端。本插件可以切换成这个模式：适配器作为
**客户端**连接 QQPilot，收到推送后注入 MaiBot，再把回复通过 `SendMessage` 发回。

### 使用步骤

1. 在 QQPilot 的「模型与接口」页把「服务器」选为 **WebSocket**（即 `config.ini` 里
   `server_url = websocket`），并按 QQPilot 的要求**启用无障碍树**。
2. 确认 QQPilot 监听的端口（`config.ini` 的 `websocket_port`，默认 `8765`）。
3. 在插件配置里打开 `[websocket] enabled`，并把 `url` 指向同一个地址：

   ```toml
   [websocket]
   enabled = true
   url = "ws://127.0.0.1:8765"
   ```

4. 日志出现 `已连接 QQPilot WebSocket` 即表示接通。

### 鉴权

QQPilot 设置了 `api_key` 时，WebSocket API 会开启鉴权：

- 每个请求都要带上 `authorization` 字段，值与 QQPilot 的 `api_key` 相同；
- 新连接必须先发出一条带鉴权的请求（插件用 `GetChatNames` 做握手），之后才会收到
  `NewMessage` 推送；鉴权不通过的请求返回 ``{"ok": false, "why": "未验证"}``。

插件把令牌统一加在每个请求上，配置方式：

```toml
[websocket]
enabled = true
auth_token = "你的 api_key"   # 留空时沿用 server.auth_token
```

> 同一个 QQPilot `api_key` 通常同时用于 HTTP 模式的 Bearer 鉴权，因此
> `[websocket] auth_token` 留空即可沿用 `[server] auth_token`，只填一次。
> 令牌不匹配时日志会直接提示「QQPilot 拒绝了鉴权（未验证）」。

### 与 HTTP 模式的关系

两种模式可以同时开着，插件会分别维护：

- HTTP 模式仍然监听 `[server] port`，供 QQPilot 用 OpenAI ChatCompletion 协议调用；
- WebSocket 模式额外建立一个到 QQPilot 的客户端连接。

QQPilot 一次只会用其中一种协议，因此不会互相干扰。切换 QQPilot 的模式不需要改插件配置。

### WebSocket 模式的行为差异

- **聊天标题直接可用**：`NewMessage` 自带 `chatName`（会话列表里的标题），比 OCR 稳定，
  因此 WebSocket 模式不调用 `get_chat_name`。
- **必须自己去重**：QQPilot 不做去重，每次推送都带完整上下文，插件按消息指纹去重。
- **自己的消息不再回灌**：QQPilot 会标注 `ownByMySelf`，这类消息默认只记账不注入 MaiBot，
  避免自问自答（可用 `skip_own_messages` 关闭）。
- **文件走 `SendMessage`**：WebSocket 模式下不使用 `UploadFiles`（它只会发给 QQ 当前打开的
  聊天），文件、音频、图片都放进 `SendMessage` 的对应字段由 QQPilot 自己发送。
- **回复即时发出**：MaiBot 每产出一段回复就立刻发一次 `SendMessage`，不必等整轮等待结束；
  多段回复会变成多条 QQ 消息，等价于 HTTP 模式下的 `[[NEXT]]` 分隔。
- **回复不依赖等待中的请求**：WebSocket 是双向通道，插件记住会话与聊天标题的
  对应关系，MaiBot 的回复随时到达都直接推回对应会话，不会因为那一轮已经结束被丢弃。
- **表情包按图片发送**：MaiBot 的表情包作为图片放进 `SendMessage` 的 `image` 字段，
  正文里不会再出现「[表情包: 描述]」这类占位文本。
- **断线自动重连**：连接断开后按 `reconnect_min_sec` 起指数退避重连，重连期间的消息会补发。

### WebSocket 相关配置

| 配置 | 默认值 | 说明 |
|---|---|---|
| `[websocket] enabled` | `false` | 是否启用 WebSocket 模式 |
| `[websocket] auth_token` | `""` | QQPilot 的 `api_key`；留空时沿用 `server.auth_token` |
| `[websocket] url` | `ws://127.0.0.1:8765` | QQPilot 的 WebSocket 地址 |
| `[websocket] connect_timeout_sec` | `10.0` | 建连超时 |
| `[websocket] request_timeout_sec` | `30.0` | 等待 QQPilot 响应的超时 |
| `[websocket] reconnect_min_sec` | `2.0` | 首次重连等待时间 |
| `[websocket] reconnect_max_sec` | `30.0` | 重连等待上限 |
| `[websocket] max_concurrent_chats` | `4` | 同时处理多少个聊天的推送 |
| `[websocket] skip_own_messages` | `true` | 是否忽略自己发出的消息 |

> WebSocket 模式需要 `websockets`（>=13）依赖，已写入 `_manifest.json` 的 `dependencies`。
> 依赖缺失时插件会在日志里给出提示，HTTP 模式不受影响。

## 配置

配置文件为插件目录下的 `config.toml`：

```toml
[plugin]
enabled = true
account_id = "qqpilot"
config_version = "3.5.0"

[server]
host = "127.0.0.1"
port = 7749
auth_token = ""
max_body_mb = 32

[websocket]
enabled = false
auth_token = ""
url = "ws://127.0.0.1:8765"
connect_timeout_sec = 10.0
request_timeout_sec = 30.0
reconnect_min_sec = 2.0
reconnect_max_sec = 30.0
max_concurrent_chats = 4
skip_own_messages = true

[reply]
total_timeout_sec = 120.0
idle_timeout_sec = 15.0

[helper]
qqpilot_dir = ""
use_get_chat_name = true
use_upload_files = true
timeout_sec = 90.0

[attachment]
max_reply_images = 9
max_reply_audios = 3
max_reply_files = 9
file_blob_dir = ""

[conversation]
single_user_as_private = true
overlap_threshold = 0.1
member_overlap_threshold = 0.8
retention_days = 0

[debug]
log_requests = false
```

### 版本迁移

- 旧版 `[image]` 的 `path`、`save_to_disk`、`delete_after_next_request`、`ImagePath`、`deleteImageInTheNextRequest` 已移除。回复图片始终通过 QQPilot ChatCompletion API 的原生 `images` 字段返回到 QQPilot，不再持久化保存。
- 数量限制移到 `[attachment]`；辅助程序设置放在 `[helper]`。旧配置中的未知字段不会让插件报错，但不会再生效，请按上面的新结构补充配置。
- 3.2.0 新增 `[websocket]` 段。旧配置没有这一段时会使用默认值（`enabled = false`），行为与 3.1.0 完全一致。

## QQPilot 辅助程序（可选）

`[helper] qqpilot_dir` 指向辅助程序所在目录：

| 平台 | 建议目录 | 目录内应有 |
|---|---|---|
| Windows QQPilot | `data` 目录（与 `config.ini` 同级） | `get_chat_name.exe` 或 `get_chat_name2.exe`、`UploadFiles.exe` |
| QQPilotLinux-Next | 仓库根目录 | `scripts/get_chat_name.sh`、`scripts/UploadFiles.sh` |

插件会自动搜索配置目录本身及其 `data`、`scripts` 子目录。留空、找不到或未启用时，不会阻止主流程，而是使用回退逻辑。

### get_chat_name / get_chat_name2

- Windows 同时支持 `get_chat_name.exe`（Windows OCR）与 `get_chat_name2.exe`，不必改名。
- `get_chat_name2.exe` 直接运行并读取标准输出；需要 `config.ini`、`getChatName.ini` 等文件与程序位于同一目录。
- `get_chat_name.exe` 会优先尝试 `-l zh-Hans-CN -o <临时文件>`，也兼容把 `get_chat_name2.exe` 改名后的用法。
- Linux-Next 调用 `scripts/get_chat_name.sh --json` 并读取 JSON 中的 `name`。
- 群标题末尾的 `(53)` / `（53）` 会被视为人数并去掉，人数变化不会新建会话；人数标记或多个参与者表示群聊，单个参与者且没有人数标记时按私聊处理。
- 程序缺失、超时、退出码非 0 或没有可用输出时，回退到历史消息重叠度与参与者重合度归类。

`get_chat_name` 依赖截图与 OCR，需要 QQ 窗口处于前台且显示目标聊天。

### UploadFiles

- 启用后，MaiBot 回复里的文件（`file` 消息段）会直接交给 `UploadFiles` 发送到当前 QQ 聊天，不再放入 ChatCompletion 的 `files` 字段。
- 支持 MaiBot 文件段的 `url`、`base64`/`base64_data`、本地路径，以及 1.4.x/1.5.x 文件服务的 `file_ref`。
- 内联文件会临时写入系统临时目录供上传，调用结束后自动删除；这是上传过程的临时文件，不是旧的“保存回复图片”功能。
- `UploadFiles` 未配置、超时或退出码非 0 时，文件会回退到 ChatCompletion 的 `files` 字段（Data URL 或远程 URL）。
- 图片与音频不走 `UploadFiles`，仍由 QQPilot 从 `images` / `audios` 字段读取。
- `UploadFiles` 会立即向当前聊天发送文件，发送顺序可能早于文字回复。

## ChatCompletion 响应

非流式响应示例：

```json
{
  "choices": [
    {
      "message": {
        "role": "assistant",
        "content": "回复文本",
        "images": [
          { "type": "image_url", "image_url": { "url": "data:image/png;base64,..." } }
        ],
        "audios": [
          { "type": "audio_url", "audio_url": { "url": "data:audio/wav;base64,..." } }
        ],
        "files": [
          { "type": "file_url", "file_url": { "url": "data:text/plain;base64,..." } }
        ]
      }
    }
  ]
}
```

SSE 模式会在包含正文的 `delta` 中一并返回 `images`、`audios`、`files`。多段文本仍用 `[[NEXT]]` 连接。

### MaiBot file_ref 的解析

MaiBot 1.4.x/1.5.x 的消息网关在文件消息段里通常只提供 `file_ref`，不提供文件字节。插件会：

1. 默认查找 MaiBot 实例的 `data/files/<file_ref>.blob`；
2. 校验 `file_ref` 为 32 位十六进制并确认文件位于该目录内；
3. 用原文件名临时复制后再交给 `UploadFiles`，或读取内容作为 `files` 回退。

如果 MaiBot 文件存储使用自定义目录，请把 `[attachment] file_blob_dir` 指向实际的 `files` 目录。若无法找到 blob，日志会给出提示并跳过该文件，不影响文本回复。

## 会话归类与去重

- 有 OCR 聊天标题时：群聊使用标题的稳定哈希作为会话 ID；私聊仍使用用户名派生 ID。
- 没有标题、程序失败或未启用时：单用户按私聊处理；多用户按历史消息重叠度与参与者重合度归类。
- 已注入消息按“会话 + 消息指纹”去重，并额外做全局指纹去重；QQPilot 重复携带旧上下文时不会再次触发 MaiBot。
- 完全重复的请求会在调用 OCR 前直接返回空回复。

## 排障

- `No module named 'plugins.QQPilotAdapter'`：确认使用 3.x，插件目录名为 `QQPilotAdapter`，并使用相对导入。
- `启动 QQPilot HTTP 服务失败`：端口被占用；修改 `server.port` 后重启或热更新配置。
- `QQPilot 适配器尚未就绪`：查看 MaiBot 日志中的网关注册或配置错误。
- 健康检查：`GET http://127.0.0.1:7749/health`。其中 `helpers.get_chat_name.available`、`helpers.upload_files.available` 可用于确认程序是否被找到；`websocket.state` 与 `websocket.connected` 可用于确认 WebSocket 模式是否接通。
- 群聊被拆成多个会话：检查 `get_chat_name` 是否稳定返回相同标题；必要时关闭 `use_get_chat_name` 改走历史归类。WebSocket 模式直接使用 `NewMessage` 自带的 `chatName`，不受此项影响。
- 文件没有发出：确认 `UploadFiles.exe` 与配置目录正确、QQ 窗口可操作，并查看日志中的回退提示。
- WebSocket 连不上：确认 QQPilot 的 `server_url = websocket`、`websocket_port` 与插件的 `[websocket] url` 一致，并且 QQPilot 已启用无障碍树（否则 QQPilot 会直接退出）。
- WebSocket 提示「拒绝了鉴权（未验证）」：QQPilot 设置了 `api_key`，但插件没填对。把同一个值填到 `[websocket] auth_token`（或 `[server] auth_token`）即可。
- WebSocket 收到消息但没有回复：查看日志里的「通过 WebSocket 发送回复失败」与「QQPilot 拒绝了这条回复」，后者会带上 QQPilot 返回的 `why`（例如「不存在的群聊」）。

## 测试

在已安装 `maibot-plugin-sdk`、Pillow、websockets、pytest 的环境中执行：

```powershell
python -m pytest tests -q
```

当前测试覆盖协议解析、三类附件响应、SSE、去重、OCR 会话归类、辅助程序发现与调用、UploadFiles 成功/失败回退、`file_ref` 解析和 HTTP 集成；WebSocket 部分包含协议单元测试，以及用真实 WebSocket 服务器模拟 QQPilot 的端到端集成测试（推送 → 注入 MaiBot → `SendMessage` 发回、去重、忽略自己的消息、图片分类）。

没有足够复杂的模型时，可以用 [模拟 LLM 的端到端测试](tests/e2e/README.md) 验证真实 MaiBot 的 Planner、replyer、消息网关和本插件之间的完整链路。

## 限制

- 与主动回复类插件不兼容：没有等待中的 ChatCompletion 请求时，MaiBot 的主动消息没有可返回的通道。
- 群号仍由插件推断，QQPilot 请求不含真实 QQ 群号；OCR 标题可能受窗口遮挡影响。
- 远程 HTTP 文件 URL 不会下载后交给 UploadFiles，而是直接回退到 `files` 字段。
- 只有 `file_ref` 且找不到对应 blob 的文件无法发送。
- WebSocket 模式必须由 QQPilot 开启无障碍树后才能读到消息；QQPilot 侧没有鉴权，地址只应使用本机或受信任的内网。
- WebSocket 协议没有请求 ID，插件按「同一时刻只发一个请求」与响应配对；因此 WebSocket 模式下的 `GetMessages` 等请求与回复发送会串行排队。
