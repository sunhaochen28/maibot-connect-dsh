# maibot-connect-dsh

> MaiBot 端插件：把 MaiBot 和 DeepSeek Harness（DSH）连起来

配套 DSH 端插件：[sunhaochen28/dsh-connect-maibot](https://github.com/sunhaochen28/dsh-connect-maibot)

本插件在 MaiBot 中启动一个仅监听本机 `127.0.0.1` 的 HTTP 服务（默认端口 `8799`），向 DSH 暴露 MaiBot 的人格、学习内容、长期记忆与内部聊天/发送能力。数据只读，不修改 MaiBot 数据库。

## 功能

- 只读读取 MaiBot 的昵称、用户称呼、人格设定、表达方式、黑话、学习内容、长期记忆与统计信息
- 提供与 MaiBot 的内部聊天接口（`internal_chat.send`）
- 提供经 MaiBot 会话与出站链路向指定 QQ 用户/群发送文本消息的接口
- 插件设置页显示连接状态，并可「测试 DSH 端口」调用 DSH 的 `/maibot-bridge/api/ping`

## 兼容性

- MaiBot Host：`1.3.16` ～ `1.4.99`
- MaiBot SDK：`2.20.0` ～ `2.99.0`
- 插件版本：`1.1.0`

## 安装

1. 把本目录复制到 MaiBot 实例的插件目录：

```bash
cp -r maibot-plugin <MaiBot实例>/plugins/local_sun_maibot-bridge
```

2. 在 MaiBot WebUI 的插件管理中启用 `DSH 桥接`（`local.sun.maibot-bridge`），或重启 MaiBot。
3. 打开插件配置，确认 `[bridge] port`（默认 `8799`）与 DSH 端设置一致；如需鉴权，在两端配置相同 token。
4. 确保 DSH Web 在 `http://127.0.0.1:3080` 运行，DSH 端插件 dsh-connect-maibot 已安装启用。

## 配置（`config.toml`）

```toml
[plugin]
enabled = true
config_version = "1.1.0"

[bridge]
port = 8799
token = ""

[dsh]
port = 3080
token = ""
timeout_seconds = 90.0
```

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `[plugin] enabled` | `true` | 是否启用插件 |
| `[plugin] config_version` | `1.1.0` | 插件配置版本 |
| `[bridge] port` | `8799` | HTTP 监听端口，主机固定为 127.0.0.1 |
| `[bridge] token` | `""` | 非空时校验请求头 `X-Maibot-Bridge-Token`，不匹配返回 401 |
| `[dsh] port` | `3080` | DSH Web 端口（仅用于设置页测试 DSH 连通性与鉴权） |
| `[dsh] token` | `""` | 测试 DSH 时使用的 DSH 端 token（如有） |
| `[dsh] timeout_seconds` | `90.0` | 等待内部聊天回复的超时秒数（5～170） |

## HTTP API

服务地址 `http://127.0.0.1:<bridge.port>/maibot-bridge`。请求与响应均为 JSON；`Content-Type: application/json`。

| 方法 | 路径 | 请求体 | 响应 |
| --- | --- | --- | --- |
| GET | `/ping` | — | `{ "ok": true, "app": "maibot", "version": "1.1.0", "nickname": "..." }` |
| GET | `/profile` | — | `{ "ok": true, "nickname", "user_name", "personality", "learnings", "long_term", "stats": { "learnings", "long_term", "jargons", "expressions", "episodes", "facts" } }` |
| POST | `/chat` | `{ "text": "..." }`（非空，≤2000 字） | `{ "ok": true, "reply": "..." }` |
| POST | `/send` | `{ "user_id" \| "group_id": 数字, "message": "..." }` | `{ "ok": true, "kind": "private" \| "group", "target": "...", "stream_id": "...", "message_id": "..." }` |

- 同时兼容 `userId` / `groupId` / `text` 作为对应字段别名。
- `user_id` 与 `group_id` 必须二选一且为数字；`message` 非空且 ≤2000 字。
- 鉴权：`[bridge] token` 非空时，所有请求需携带 `X-Maibot-Bridge-Token: <token>`，否则返回 401 `{"ok":false,"error":"unauthorized"}`。
- 错误返回：参数非法 400；内部聊天超时 504；上游/发送失败 502，响应体为 `{"ok":false,"error":"..."}`。

`/send` 的发送链路：`ctx.chat.open_session(platform="qq", chat_type="private"|"group", ...)` 取得 `stream_id`，再调用 `ctx.send.text(text, stream_id, return_details=True)`，因此消息会走 MaiBot 的会话与出站适配器（对方看到的发送者是 MaiBot 登录的 QQ）。`/chat` 调用 `ctx.internal_chat.send` 并等待回复，超时时间取 `[dsh] timeout_seconds`。

## 数据与安全

- 仅监听 `127.0.0.1`；请勿将端口暴露到公网。
- 只读查询 MaiBot 数据库与配置，不写入数据库；配置中不保存 DSH 记忆数据。
- 不要提交包含真实 token 的 `config.toml`、数据库、日志或聊天内容到公开仓库。
- 本仓库不包含 QQ 号、本地路径、模型密钥或任何个人数据。

## 许可证

MIT，见 [LICENSE](./LICENSE)。
