# API Bridge 0.3.0 接口契约草案

这是目标契约。旧 M6 仍由 `bridge/api_server.py` 提供。迁移测试使用独立端口和配置。正式端口须先核对现有监听与配置，默认仅回环，显式启用后允许 Tailscale 私网。管理操作另行验证设备身份。

## 身份、模型和模式

除存活检查外，每个请求需带 `Authorization: Bearer <任务密钥>`。服务端按客户端身份限制会话、事件和产物的可见性。任务密钥可以轮换或撤销。旧纯聊天密钥返回 403，无权执行任务。`mode` 只接受 `task`，`-chat` 别名不创建任务。

| 模型 | 兼容 ID |
|---|---|
| `gemini-helium` | `gemini-8b0ee5cabd04d5ba`、旧 Hydrogen 任务名称 |
| `gemini-neon` | `gemini-5fd0a487730c84de`、`gemini-neon-task`、`gemini-task` |
| `gemini-carbon` | `gemini-4bb5948c97f86429` |
| `gemini-auto` | 按请求与可用模型选择，默认 Neon |

按实时 Task 目录生成列表，名称解析沿用 `model_identity.py`。`model@node` 或显式 `environment` 绑定机器，两者冲突时拒绝。`reasoning_effort` 接受 `auto / low / medium / high / max`，明确不支持时拒绝并返回可选值。原生 MCP 独占工具执行，外部可执行 `tools` 要明确报错。不得把模型输出的文本指令当控制命令。

## Alpha 29 的单机 Web 与 AX 路由

已启用的单机 API 对无会话绑定的纯文本 `POST /v1/chat/completions` 优先使用本机 OpenAI 兼容 Web 服务，默认地址 `http://127.0.0.1:18007`。仅公布上游的 `-task` 模型，并保留本机可用的原生模型。`gemini-neon-task(high)`、`gemini-neon-task@think=high` 与 `reasoning_effort`、`effort`、`reasoning.effort` 可表达思考强度。显式字段优先于模型后缀，多个显式字段必须一致。普通多轮请求由客户端传入消息历史。

`session_id` 或 `conversation_id`、附件、Responses、Messages、原生轮次、SuperAgent、配对集群和 T3 ACP 仍走原生路径，避免丢失原生工具或会话上下文。没有本机 Web 服务时自动使用 AX。Bridge 不代管 Web 服务的登录信息，也不会自动将请求发往另一台机器的 Web 服务。

默认配置可通过 `~/Library/Application Support/Gemini Desktop Bridge/api-v3/bridge.toml` 覆盖，重载本机 API 后生效。`fallback = "off"` 禁用 Web 请求的 AX 回退，`name = "macos_gemini"` 强制使用原生路径。

```toml
[driver]
name = "web2api_gemini"
fallback = "macos_gemini"
url = "http://127.0.0.1:18007"
model = "gemini-neon-task"
```

`GET /ready` 返回 `active_driver`、`native_ready`、`fallback_active`、`primary_block_reason` 和 `cookie_alert`。`GET /health` 仅记录脱敏后的最近告警，历史告警可能在恢复后保留。实际执行路径以 `X-Bridge-Driver` 和轮次中的 `driver` 为准。连接拒绝、明确的鉴权拒绝、429 和服务端 5xx 可在输出前回退。已发送请求却没有收到明确响应、流中断或取消时不再提交到 AX。Web 结果包括上游实际返回的 `reasoning_content`，SSE 以 `[DONE]` 校验完成。

命令行使用现有本机 Task 客户端密钥，由调用环境提供 `GEMINI_BRIDGE_API_KEY`。`mcp` 子命令提供独立 stdio 接口。`bridge_list_conversations` 仅列出本次 MCP 进程使用的命名绑定。该接口不会修改 T3 Provider 或 Gemini Desktop 的 Cloud Terminal 配置。

```bash
res="$HOME/Applications/Gemini Bridge.app/Contents/Resources"
"$res/python/bin/python3" -I -B -S "$res/bridge/api_cli.py" doctor
"$res/python/bin/python3" -I -B -S "$res/bridge/api_cli.py" models
"$res/python/bin/python3" -I -B -S "$res/bridge/api_cli.py" mcp
```

## 请求示例

```http
POST /v1/turns HTTP/1.1
Authorization: Bearer <任务密钥>
Idempotency-Key: example-turn-001
Content-Type: application/json

{"model":"gemini-neon@lamac","session_id":"example-session","messages":[{"role":"user","content":"请检查当前项目的测试状态"}]}
```

```json
{"turn_id":"turn_example","session_id":"example-session","status":"queued"}
```

同一客户端使用同一幂等键重试相同请求返回原轮次，内容冲突返回 409。独立请求不凭用户名合并。提交与重试都需要遵守指定节点约束。附件输入应经过验证、按轮次暂存并在执行节点确认可用，不能忽略图片后只发送文字。

## 资源

| 方法与路径 | 行为 |
|---|---|
| `GET /health` | 存活，不泄露任务、账号和机器明细 |
| `GET /ready` | 调度和原生窗口可用性，附阻断原因 |
| `GET /v1/models` | 可用模型名、支持的强度与能力 |
| `POST /v1/chat/completions` | OpenAI 消息与流式结果，底层始终运行 Task |
| `POST /v1/responses` | OpenAI Responses 输入、结果及事件适配 |
| `POST /v1/messages` | Anthropic Messages 输入、结果及事件适配 |
| `POST /v1/turns` | 持久登记后返回 202 与轮次 ID |
| `GET /v1/turns/{id}` | 返回调用方拥有的状态、模型、节点与结果 |
| `GET /v1/turns/{id}/events` | SSE，按 `Last-Event-ID` 续读 |
| `POST /v1/turns/{id}/input` | 以 `question_id` 和 `answers` 回答当前问题，多选支持数组 |
| `POST /v1/turns/{id}/steer` | 追加指令，明确区分已送达与待下一轮处理 |
| `POST /v1/turns/{id}/cancel` | 请求停止具体轮次，重复请求不产生新副作用 |
| `POST /v1/files`、`GET /v1/files/{id}` | 附件上传与授权产物下载，受任务归属和保留期限制 |
| `POST /v1/superagent`、`GET /v1/superagent/{id}` | 创建编排任务，查询父子关系、状态和交付物 |

## 状态和错误

排队、执行、需输入、提交结果未知、恢复中、完成、失败、取消和超时分别表达。事件包含单调序号、轮次 ID 和类型。断开 HTTP 不取消已登记任务。只有执行驱动确认结果后才能发送成功结束事件。流已开始后按客户端协议发送可识别的失败事件，并保留可查询的失败状态。不得把失败当作普通文本成功结束。

无认证返回 401，无权限 403，资源不可见 404，绑定或问题过期冲突 409，无法支持的参数返回 400，队列满返回 429 并说明重试条件，无法安全获得执行权时明确返回等待或不可用状态。服务端不向普通客户端返回本机绝对路径、凭据或原始堆栈。
