# Gemini Bridge 0.3.0 Alpha 2 操作说明

当前为 `deemac` 的 Apple Silicon 测试版本。已安装的 `0.2.2` 可继续工作。安装会切换服务，因此本次只交付离线测试包。保留原 ACP 会话和主机策略的前提是沿用已有安装，不支持把同一个签名包复制给另外两台 Mac 使用。

## 运行边界

- 模型调用走已登录的 Gemini Desktop Task。需要客户端关闭外部执行工具，例如 Pi 使用 `--no-tools`。兼容协议包括 OpenAI Chat Completions、Responses、Anthropic Messages 与原生 `/v1/turns`。
- 客户端 API 只绑定本机 `127.0.0.1`。节点间使用另一个端口和双向 TLS。配对仅允许回环或 Tailscale IPv4 地址。管理通过用户专属目录的 Unix socket 操作，配对时须单独允许对方管理本机。
- 首次配对在每台 Mac 上独立生成身份。只交换 `节点名.pem` 公共证书，通过独立渠道核实证书 SHA-256。`identity.key`、客户端密钥及完整配置留在所属机器。
- 新 API 需要两台以上投票节点可用。只安装一台无法独立执行分布式请求。多数确认失败后先核对原任务，不自动更换机器重发。
- 用户通过控制台创建、轮换和撤销密钥。首发明文仅显示一次。跨入口需要在各机的 `client_identities` 中，把经过核对的本机客户端 ID 映射为同一逻辑身份。不同用户不得使用同一映射。密钥轮换保留原身份，撤销仅影响该机对应密钥。
- 配额采样由用户明确触发，会打开 Gemini 的设置窗口。读不到配额时保留未知状态。未核验目录不自动读取，完全磁盘访问仅按用户选择申请。

## 安装前校验

`release.json` 和 ZIP 应位于同一目录。先用独立取得的可信哈希校验 `release.json`，再检查 ZIP 和解压后的应用签名。离线校验不会启动 Gemini 或重启后台服务。

```sh
/usr/bin/shasum -a 256 -c SHA256SUMS.txt
/usr/bin/codesign --verify --deep --strict 'Gemini Bridge.app'
```

安装脚本仅适用于对应主机的已有 Bridge 配置。切换前需要任务空闲、无待答和提交状态未知的轮次，并保留最新数据快照。切换后要检查旧线程、模型收藏、签名、真实文件访问、服务健康和回滚。`win-mac` 保留 native 软链和 maclator 策略，不运行旧构建脚本。

## 设备配对准备

以下是未来在各台已安装新版本的 Mac 上配置时使用的命令。离线测试不需要运行。先设置环境变量 `NODE_NAME`、`TAILSCALE_IP`、`PEER_NAME`、`PEER_IP`、`PEER_CERT` 和 `PEER_SHA256`。节点名取 `deemac`、`lamac` 或 `win-mac`。

```sh
res="$HOME/Applications/Gemini Bridge.app/Contents/Resources"
python="$res/python/bin/python3"
setup="$res/bridge/api_setup.py"
"$python" -E -s -B "$setup" init "$NODE_NAME" "$TAILSCALE_IP"
"$python" -E -s -B "$setup" pair "$PEER_NAME" "$PEER_IP" "$PEER_CERT" --fingerprint "$PEER_SHA256"
```

对另一台设备重复 `pair`。若允许某台已配对 Mac 查看并调整本机的接单状态、权重、容量及配额采样，单独在对应 `pair` 命令中加入 `--allow-management`。三台均配对完成后，`prepare` 会生成启动配置，默认不会加载 LaunchAgent。启动前另外检查是否存在已绑定端口的 M6 实例。不要覆盖 M6 的 `api_server.py` 或旧凭据文件。

## 接入验收

`GET /health` 返回服务名和版本，`GET /ready` 检查可调度状态。除存活检查外，请求都需要有效任务凭据。使用 `Idempotency-Key` 标识同一次请求的重试。`session_id` 仅用于明确续接。省略时各次请求独立。

`POST /v1/files` 可上传 `filename`、`mime_type`、`data` 组成的 JSON，`data` 为 Base64。使用 `parts` 中的 `{"type":"file","file_id":"..."}` 传入已上传的附件，`GET /v1/files/{file_id}` 按身份下载。单文件最多 10 MiB，每轮最多 10 个附件。

`POST /v1/turns/{id}/steer` 接受 `text` 和可选 `message_id`。`queued_for_next_turn` 表示等待原生轮次完成后追加，原轮次的 `next_turn_id` 指向后续任务。原任务取消、失败时丢弃待发送指令。`POST /v1/turns/{id}/input` 使用当前问题的 `question_id` 和 `answers` 数组。相同问题只接受一次确认答案。

`POST /v1/superagent` 接受 `tasks` 数组。任务可指定 `id`、`input`、`role`、`model`、`environment` 和 `depends_on`。通过 `/v1/superagent/{job_id}` 查询任务树，通过 `/events?after=序号` 读取事件，通过 `/cancel` 取消。编排状态由原始入口持有，子任务由调度器选择执行设备。独立会话没有自动提供项目文件隔离，不要让并行任务写同一目录。
