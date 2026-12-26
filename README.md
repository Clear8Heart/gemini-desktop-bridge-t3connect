# Gemini Bridge

[0.3.0 设计与实施计划](docs/0.3/README.md) · [Alpha 2 运行与设备配对](docs/0.3/alpha2.md) · [发布验收清单](docs/0.3/acceptance.md)

## 三台生产 Mac 的统一升级

`Gemini Bridge.app` 是唯一的菜单栏入口。它内含采用原签名的桌面助手、ACP 模块和 Terminal MCP。版本 0.2.0 支持已有 Bridge 配置的 macOS 13 及以上主机。`deemac` 和 `lamac` 使用 arm64，`win-mac` 使用 x86_64 与 maclator。生产升级使用统一安装包中的 `安装 Gemini Bridge.command`。只检查签名和依赖时附加 `--check`。不要把 App 直接拖进应用程序目录，升级程序还需迁移两个 launchd 服务并保留 T3 路径。

在对应主机的图形登录会话下构建，`host` 必须与本机原签名匹配。主仓 `services/terminal` 包含 Terminal 的 macOS 模块、代理、锁文件与测试。Windows、Cloud 与独立安装脚本继续在 Terminal 仓库维护。保留各机现有 SuperAgent 策略、M6 API、TCC 许可和主机配置。0.3.0 Alpha 只用于隔离验收，生产环境继续使用已验证的 0.2.2。

运行环境目录必须与目标架构匹配，包含独立发行版的 `bin/node`、Node 的 `LICENSE`、`bin/python3.11` 及其 `lib/python3.11/` 标准库和许可证。构建器会拒绝依赖外部动态库的运行时。配置 `BRIDGE_RUNTIME_DIR` 后可执行以下构建检查。

```bash
: "${BRIDGE_RUNTIME_DIR:?请设置独立运行环境目录}"
npm ci --prefix services/terminal --omit=dev --ignore-scripts
npm test --prefix services/terminal
host=deemac # 也可为 lamac 或 win-mac
out="$(mktemp -d)"
/usr/bin/python3 -B scripts/build_unified.py "$host" --runtime "$BRIDGE_RUNTIME_DIR" --output "$out"
/usr/bin/python3 -B scripts/install_unified.py "$out/Gemini Bridge.app" --check
/usr/bin/python3 -B "$HOME/Library/Application Support/Gemini Desktop Bridge/bridge_status.py" doctor
```

忙时升级自动中止。备份路径由安装器打印，位于 `~/Library/Application Support/Gemini Desktop Bridge/unified-backups/`。升级失败会自动恢复。手工回滚时用安装器的 `--rollback` 指定本次升级打印的完整备份目录。保留旧 App 时请勿从备份路径启动。主机签名不同，发布包只适用于对应主机。`win-mac` 禁止运行旧 `script/build_and_run.sh`。

## 旧版独立部署说明（仅供维护未迁移的环境）

本机或远程 Antigravity MCP。桥接通过 macOS 辅助功能控制已登录的 Gemini Desktop，可自动启动 Gemini 并等待窗口。默认工作流是在新会话进入「任务」模式，提交一次并轮询结果，文件读写由 Terminal Bridge MCP 完成。普通问答有单独的工具。

## 自定义节点数量

0.3 的节点名单是配置项。默认配置保留 `deemac`、`lamac`、`win-mac`，也可以在停止 API 且没有未结束任务时扩展或缩减。总数包含当前 Mac，多数门槛为 `floor(N/2)+1`，节点离线时门槛不会降低。容量来自每个节点的 `capacity` 和 `max_capacity`，总池上限为配置节点容量之和。

控制台的「节点管理」页显示已登记节点、当前连通数、所需票数和每台容量。成员变更需重新核对全部公钥证书和名单指纹。只修改 `expected_count` 不会虚构节点或降低投票门槛。

```sh
# 在第一台 Mac 创建身份和总数。N 包含本机
python3 bridge/api_setup.py --root "$HOME/Library/Application Support/Gemini Desktop Bridge/api-v3" \
  init my-mac 100.64.0.10 --count 4 --capacity 3

# 在本机停止 API 后，逐台加入其公共证书和独立核对的 SHA-256
python3 bridge/api_setup.py --root "$HOME/Library/Application Support/Gemini Desktop Bridge/api-v3" \
  pair lab-2 100.64.0.11 lab-2.pem --fingerprint "$LAB2_CERT_SHA256"

# 所有成员登记完毕后生成配置。该命令不会加载 LaunchAgent
python3 bridge/api_setup.py --root "$HOME/Library/Application Support/Gemini Desktop Bridge/api-v3" prepare
```

节点名必须使用 ASCII 字母、数字、下划线、短横线或点，长度 1–48，不能是 `auto` 或含连续点。新的 Mac 必须使用自己的签名证书和自己的 Terminal Host 身份。

1. 安装 Gemini Desktop 并登录。安装 Apple Command Line Tools 或 Xcode，以便使用系统 Swift 编译器和 Python 3。
2. 在仓库运行 `./script/build_and_run.sh`。
3. 在「系统设置 → 隐私与安全性 → 辅助功能」启用 **Gemini Desktop Bridge**。如果列表里没有它，可手动添加 `~/Applications/Gemini Desktop Bridge.app`。
4. 在 Antigravity 的全局 `~/.gemini/config/mcp_config.json` 的 `mcpServers` 中合并下面的条目。将示例路径里的用户名换成本机用户名。打开新的 Antigravity 会话或重新加载 MCP。

```json
{
  "mcpServers": {
    "gemini-desktop": {
      "command": "/usr/bin/python3",
      "args": ["/Users/YOUR_USER/Library/Application Support/Gemini Desktop Bridge/server.py"]
    }
  }
}
```

也可用 Antigravity CLI 注册。

```sh
agy mcp add gemini-desktop /usr/bin/python3 "$HOME/Library/Application Support/Gemini Desktop Bridge/server.py"
agy mcp list
```

应用和服务端安装在固定的用户路径，可从其他项目使用。运行时使用系统 Python 和 Swift 编译产物。重新运行安装脚本时，辅助应用源码不变就保留现有签名。更新辅助应用后 macOS 可能要求重新开启权限。终端中的安装环境需要有效的 GUI 登录会话，运行时 Mac 要解锁。

运行 `./script/build_and_run.sh --enable-allow` 可启用内置的自动确认。后台服务登录后自动启动，使用 **Gemini Desktop Bridge** 的辅助功能授权，并读取 `~/.gemini-allow.conf` 的匹配规则。Bridge 只检查已有权限，授权在「系统设置」手动管理。创建 `~/.gemini-allow.STOP` 可暂停，移走该文件可恢复。`gemini_health` 的 `allow` 字段报告服务状态，操作日志在 `~/Library/Logs/gemini-desktop-bridge.allow.log`。

Bridge 确认已绑定任务的最后一轮出现 Gemini 原生错误后，会在原会话发送「继续」，并沿用原任务 ID 跟踪，最多尝试五次，每次间隔至少五秒。连续观察到模型正文增长时，T3 Code 才显示模型正在流式输出。成功读到最终正文后，Bridge 将它交付给原轮。未接管的原生错误卡片仍由内置 Allow 处理。待发送消息优先使用窗口，错误提示不会作为聊天正文导入或交付。

Gemini 原生任务弹出可识别的单选卡片时，Bridge 会通过 ACP `elicitation/create` 把问题和选项交给 T3 Code 的内置提问界面。Bridge 将你的选择交给原 Gemini 任务，并继续跟踪同一轮。若客户端未声明支持表单，或原生卡片无法识别或已变化，仍可在 Gemini 中回答。

## 工具

| 工具 | 参数 | 行为 |
| --- | --- | --- |
| `gemini_submit_task` | `task_id`、`message`，可选 `directory`、`shared_folder`、`files`、`continue_from_task_id`、`binding_id`、`timeout_seconds`、`model`、`effort` | 新建或继续原生任务。新任务不需要 `directory` 或 `shared_folder`。文件读写通过已连接的 Terminal Bridge 完成。`shared_folder` 仅保留历史调用兼容。 |
| `gemini_list_shared_folders` | 无 | 仅供旧客户端手动查询。T3 Code 提交任务时不调用。 |
| `gemini_discover_tasks` | 可选 `limit`（默认 8，最大 25） | 逐个检查 Gemini 侧栏当前能读取的会话，将已确认的任务及可读历史加入 T3 Code 的导入列表。 |
| `gemini_submit_chat` | `task_id`、`message`，可选 `files`、`continue_from_task_id`、`timeout_seconds`、`model` | 以普通对话模式新建会话，可通过 `files` 附加本地文件，或通过 `continue_from_task_id` 在原对话中继续发送消息并追加文件。 |
| `gemini_list_models` | `mode`（`chat` 或 `task`） | 空闲时读取模型菜单与完整标签。任务模式同时读取当前模型的思考强度，并沿用其他模型先前读取到的档位。 |
| `gemini_get_result` | `task_id` | 返回当前状态或完整回复。建议每隔 3–5 秒查询。 |
| `gemini_get_weekly_quota` | 无 | 读取 Gemini 设置中的五小时与每周用量、剩余比例及重置时间。 |
| `gemini_health` | 无 | 检查 Gemini 窗口是否可用，同时报告辅助功能、键盘权限和内置 Allow 的运行状态。 |
| `gemini_release` | `task_id`、`confirmed: true` | 用户检查旧任务已结束后，解除超时或未确认任务的占用。旧任务 ID 仍会被记录。 |

`task_id` 可使用 1 至 80 位 ASCII 字母、数字、连字符和下划线。为每个不同的动作使用新 ID。重复提交同一 ID 和相同参数只返回已有状态，参数不同会报错。MCP 调用默认跟踪 300 秒，可设为 30 到 86400 秒。T3 Code 跟踪每轮原生任务最多 24 小时，单次回读最多 5 分钟。已超时的最新任务可在原 T3 线程使用 `/sync <task_id>` 继续跟踪。

窗口或菜单临时不可用时，Bridge 在确认仍可安全发送的情况下最多自动重试三次。点击 T3 Code 的停止按钮会取消排队或仍在准备的发送，已提交的原生轮次会在同一任务中点击 Gemini 的停止控件。停止完成前，同一会话的新 prompt 会留在队列里，避免新轮抢占旧轮的窗口焦点。已尝试点击「提交」的任务可通过同一个 `task_id` 查询。

ACP 新建会话时，如果 SSH 在 `initialize` 或首个 `session/new` 返回前意外断开，`remote_acp.py` 最多重连 3 次。每次等待约 1、2、4 秒，分别加上 ±20% 的随机抖动，连接耗时另计。重连后先确认初始化，再转发尚未收到回执的建会请求。客户端关闭输入、收到明确的协议错误或远端命令启动失败时停止重试。若远端已经建会但回执丢失，可能多出一个空会话。重试不会重发 `session/prompt`。

T3 创建的会话重连时先加载已验证的绑定和历史。SSH 断线后，Bridge 仅凭已收到的任务 ID 恢复跟踪。没有任务 ID 时会报告送达状态未知。最新一轮确认未提交时，重复 `/sync` 只报告该轮失败，避免回传较早的答案。确认原问题未送达后可重新提问。已知任务 ID 的旧回复仍可用 `/sync <task_id>` 读取。

在 T3 Code 对运行中的 Gemini 任务使用 Steer 时，补充指令会等原轮结束，再发到同一个 Gemini 会话。等待原轮期间，其他会话可以发送或回读。原轮回复仍可用 `/sync <task_id>` 读取。

`running` 时继续查询，`completed` 携带 `reply`。收到 `timed_out` 或 `submission_unknown` 时，仍按原 ID 查询。客户端或服务重启后状态可恢复。若返回 `conversation_not_found`，先在 Gemini 打开原会话，然后继续用同一 ID 查询。收到 `not_submitted` 时可查看 `code` 和 `detail`，处理后以新 ID 发起一次明确的重试。登录、系统授权及未知弹窗须在 Mac 上处理。桥接只确认预期目录的访问提示。

已绑定的续聊点击发送后先进入 `submission_unknown`，阶段为 `verifying_delivery`。Bridge 根据发送前的消息位置或重复次数，在原会话核对本轮提问。仅看到侧栏“进行中”时会继续等待。窗口读取超时或被抢占不会计入消息缺失次数。多次查找均未找到本轮时会报告 `submission_unconfirmed`。此时 `/sync` 或 `/sync <task_id>` 会回查最新一轮，只有确认提问和回复对应时才取回结果。回查不会重新发送消息，也不会用旧回复填补空缺。

`files` 接受最多 10 个 Gemini 主机上的普通文件绝对路径。非图片文件通过 Terminal Bridge 的 `read_file` 读取。目录和写入操作使用 `list_directory`、`start_search`、`write_file`。旧参数 `directory` 和 `shared_folder` 只提供路径上下文。普通聊天保留原生图片上传。

### Task 图片传输

在实际执行任务的 Mac 上打开「设置 → 图片传输」。选择保存在该机 Bridge 支持目录的 `image-mode`，下个新任务生效。ACP、原生 Task 和可选 API 共用这套策略。通过 `files` 或客户端附件传图，正文里提到的普通路径不会自动被读取。

- 自动（`auto`，默认）对单图使用原生上传。多图仅在明确指定的模型通过本机视觉验证、Terminal 可用且整组图片可暂存时使用 Terminal。其余情况在发送前整组回退原生上传。
- 原生上传（`native`）始终使用 Gemini 文件选择器。
- Terminal 读取（`terminal`）允许对未验证模型显式试用，包括单图。不会打开文件选择器，预检失败直接报错。支持 PNG、JPEG、GIF 和 WebP，每张最多 10 MiB。

「验证视觉读取」会发起一轮真实 Gemini Task，在空闲的本机验证模型能否读对两张随机色条图。结果按节点、模型、Gemini 和 Bridge 版本保存 7 天。验证消耗账号额度。成功验证只能证明测试时具备读取能力。

Terminal 路径模式会在执行端创建本轮私有副本，要求原生 MCP 逐一读取。Bridge 按返回的图片字节摘要逐张核对。缺少回执或模型明确报告看不到图片时，本轮报错并撤销对应自动验证，不会自动重发用户操作。读取回执不能证明模型理解了画面。终态清理副本，遗留超过 7 天的副本在下一次暂存时清理。

在 maclator 上，带图提交的窗口操作上限为首张 75 秒，每增加一张加 16 秒，仍受请求总时限约束。原生助手操作过附件或草稿后，即使尚未点击发送，ACP 也不会自动重跑整轮提交。若提示上传超时，先核对 Gemini 输入框里是否还有上次的附件，再决定是否重试。

示例：

```json
{
  "task_id": "review-1",
  "message": "阅读附件并列出三条关键结论。",
  "files": [
    "/Users/YOUR_USER/Downloads/report.pdf",
    "/Users/YOUR_USER/Downloads/data.csv"
  ]
}
```

默认严格免打扰模式下，Bridge 通过辅助功能控件填写和提交，不发送全局按键、不挪动鼠标、不借用剪贴板。Gemini 停留在前台时，执行节点连续空闲 30 秒且没有草稿、对话框或按住的鼠标键后，助手可以把主窗口移到 CUA 专属虚拟屏。窗口仍在前台时，只有完整位于当前专属屏且继续空闲，才允许控件输入。手动拉回主屏、关闭虚拟屏、近期输入或未能确认窗口归属会阻止这条路径。请在 Gemini Bridge 设置中查看实际窗口状态和最近的阻止原因。

额度工具返回 `five_hour` 与 `weekly`，两个对象各自报告状态、用量、剩余比例和界面显示的重置时间。顶层字段继续对应周额度，兼容原有调用。界面只显示已使用百分比时，剩余比例按 `100 - 已使用百分比` 计算，并用 `remaining_source` 标明来源。缺失值返回 `null`。查询使用 Gemini 原生设置页。调用结束时会尝试关闭本次查询打开的设置窗口，已打开的设置窗口会保留。Google 将「当前用量」对应的短周期说明为五小时。[Gemini 官方额度说明](https://support.google.com/gemini/answer/16275805)

先调用 `gemini_list_models`，再将可用条目的完整 `label` 填入 `model`，将 `efforts` 中的 `value` 填入 `effort`。空的 `efforts` 表示 Bridge 尚未观察到可选档位。提交前 Bridge 会核对实际的选择，验证失败时返回错误。省略参数时沿用 Gemini 当前设置。Bridge 会优先在可用的任务输入区读取菜单，必要时打开空白输入页。

任务提示中会带一个短标记供桥接核对会话。任务记录和已完成回复保存在 `~/Library/Application Support/Gemini Desktop Bridge/tasks.sqlite3`，其父目录仅本用户有访问权。Gemini Desktop 的注册目录和历史由 Gemini 自身管理。桥接依赖 Gemini 当前的辅助功能控件，中文界面已实测。Gemini 界面变化可能导致控件诊断状态，修改配置前可先运行 `gemini_health`。

## 可选 HTTP API

`./scripts/deploy.sh --local` 会一并安装 `api_server.py`，安装本身不会启动 HTTP 服务或创建密钥。已有 WinMac 原生部署可用 `./scripts/deploy.sh --host win-mac` 更新。该命令会备份旧文件和原 API 软链目标，把运行入口切到原生部署目录，保留 Web 仓库。空闲时可加 `--restart-api` 重启远端已注册的 API 服务。

手动启动时运行 `"$HOME/Library/Application Support/Gemini Desktop Bridge/api_server.py"`。默认监听 `127.0.0.1:8787`，已有 LaunchAgent 的 `--host` 和 `--port` 参数优先。首次启动会在同一目录生成 `api-key.json`。通过 `Authorization: Bearer <key>` 或 `X-API-Key` 传入密钥。`api_key` 默认使用任务模式，`chat_only_key` 只允许聊天。

`GET /health` 只检查 HTTP 进程。带认证的 `GET /ready` 还检查 Bridge 和 Gemini 窗口，窗口未就绪会返回 503。`GET /v1/models` 列出可用选项。`POST /v1/chat/completions` 接受文本消息并支持 `stream`。连续对话可复用 `user` 或响应中的 `X-Gemini-Conversation-Id`。同一用户或会话已有请求在处理时，新的请求返回 409，避免重复发送。连接中断后先检查原会话，再决定是否重新发送。

## 测量本机调用延迟

在运行 Gemini 的 Mac 上执行 `"${HOME}/Library/Application Support/Gemini Desktop Bridge/doctor.py" --benchmark 10 --json`。每轮先测 `ping` 的本地套接字往返时间，再用 `health` 读取 Gemini 窗口。两轮之间等待一秒。测量期间不会启动应用、切换会话或提交消息。

先看 `statuses` 里的各状态次数。`ready_p50_ms` 和 `ready_p95_ms` 只统计就绪样本，全部失败时为 `null`。有任意失败时命令返回 1。建议分别在空闲和生成回复时采样，记录当时的负载。模型生成用时和窗口帧率需要单独测量。

## 在 T3 Code 继续手动创建的任务

在 Gemini Desktop 打开要同步的「任务」，展开侧栏，然后在同一台 Mac 上绑定。

```sh
/usr/bin/python3 "$HOME/Library/Application Support/Gemini Desktop Bridge/acp.py" --bind
```

在 T3 Code 的 provider 设置中添加 **ACP Registry → Local command**，名称填 **Gemini Desktop Bridge**，可执行文件填上面 `acp.py` 的绝对路径。在项目的 ACP 会话列表导入绑定的任务。手机端连接这台 Mac 后，打开导入的线程即可继续发送文本。模型选择器使用最近一次 `gemini_list_models`（`mode: task`）的结果，思考强度只在所选模型支持时出现。「Use Gemini’s current model」沿用 App 当前选择。

ACP 按模型名维持 ID。说明文字、菜单顺序、大小写和名称前的版本号变化时，收藏和历史会话继续使用原 ID。提交时 Bridge 读取最新的 Gemini 菜单文案。Hydrogen 到氦有单独的兼容映射，过渡版本按「氦 / Neon / Carbon」完整文案生成的 ID 也可选用。同名变体同时出现时按完整文案区分，防止误选。

## 通过 T3 Connect 让 lamac 使用 deemac 上的 Gemini Bridge

T3 Connect 是跨设备使用 Gemini Bridge 的主链路。lamac 作为 T3 Code 客户端选择 deemac 环境，ACP 进程、Gemini 登录状态、辅助功能控制、任务队列、停止和回复读取都在 deemac 的 T3 Code 服务中运行。当前 Gemini Bridge 的 provider instance ID 保持为 `gemini-desktop-bridge`。

先在 deemac 启用 T3 Connect，并确认 Bridge 的 ACP 可以在本机启动。

```sh
t3 up --connect
/usr/bin/python3 "$HOME/Library/Application Support/Gemini Desktop Bridge/acp.py"
```

在 lamac 启用 T3 Connect，然后在 T3 Code 的 **Settings → Sharing & access → Environments** 中确认 deemac 已连接。环境的访问级别需要保持 `full-access`，状态应显示为 reachable。

```sh
t3 up --connect
t3 environment list --json
```

打开 lamac 上的项目，在环境选择器中选择 deemac，再选择 **Gemini Desktop Bridge**。T3 Code 会在 deemac 环境启动已有的 `acp.py`。lamac 的 provider 列表不需要复制本地 Gemini Desktop 安装，也不需要复制 deemac 的 Gemini 登录状态。

同一个 deemac 环境中的多个 lamac 线程共享 Bridge 的任务日志、队列和 UI 锁。不同 T3 Code 客户端通过同一个 deemac 环境提交时，队列会按 Bridge 的任务顺序处理。停止、Steer、`elicitation/create` 和 `/sync` 都通过 T3 Connect 的线程链路回到 deemac。

模型切换和上下文交接继续使用 `gemini-desktop-bridge` 这个 provider instance ID。T3 Connect 负责把线程上下文、附件和状态请求送到 deemac，Bridge 只读取 deemac 上的 T3 状态和 Gemini 状态。deemac 的本地 `T3CODE_HOME` 不需要暴露给 lamac。

可以在 deemac 上检查环境和连接状态。

```sh
t3 connect status --json
t3 environment list --json
```

如果 lamac 的 CLI 提示 `ServerOwnsDatabaseError`，说明运行中的 T3 Code 服务和 CLI 版本不同。通过 T3 Code 桌面设置检查环境连接，待两者版本一致后再使用 CLI 查询。不要为了执行查询停止正在运行的 T3 Code 服务。

## 在 lamac 通过 SSH 使用 deemac 上的 Gemini Bridge

让 deemac 运行 Gemini Desktop 和 Bridge，让 lamac 运行 T3 Code 的 ACP 客户端。远程传输只转发 ACP stdio，Gemini 的登录状态、辅助功能控制、任务排队、停止和回答提问都留在 deemac 上。

先在 deemac 完成上面的安装，并确认下面的命令可以在 deemac 本地运行。

```sh
/usr/bin/python3 "$HOME/Library/Application Support/Gemini Desktop Bridge/acp.py"
```

在 lamac 的 SSH 配置中加入 deemac 的主机别名。使用密钥认证，避免 ACP 启动后等待交互式密码。

```sshconfig
Host deemac
    HostName <deemac-address>
    User dee
    IdentityFile ~/.ssh/<key>
```

先在 lamac 上运行一次 `ssh deemac true`，确认主机指纹并验证密钥登录。远程 ACP 使用 `BatchMode=yes`，不会把密码或主机确认提示读进 ACP stdin。

lamac 不需要安装 Gemini Desktop。在仓库内运行 `./scripts/deploy.sh --local` 可安装 Python 模块并验证 ACP 启动。手动安装时把 `state_machine.py`、`server.py`、`acp.py` 和 `remote_acp.py` 放在同一目录。

```sh
support="$HOME/Library/Application Support/Gemini Desktop Bridge"
mkdir -p "$support"
install -m 600 bridge/state_machine.py "$support/state_machine.py"
install -m 600 bridge/server.py "$support/server.py"
install -m 700 bridge/acp.py "$support/acp.py"
install -m 700 bridge/remote_acp.py "$support/remote_acp.py"
```

在 **ACP Registry → Local command** 中添加或编辑 `gemini-desktop-bridge` 这个 provider instance。

```text
Name: Gemini Desktop Bridge
Executable: /usr/bin/python3
Arguments:
  /Users/YOUR_USER/Library/Application Support/Gemini Desktop Bridge/remote_acp.py
  --host
  deemac
  --remote-acp
  /Users/dee/Library/Application Support/Gemini Desktop Bridge/acp.py
```

也可以用环境变量替代参数。路径是 deemac 上的路径，`GEMINI_BRIDGE_REMOTE_ACP` 默认值为 deemac 用户目录下的 `Library/Application Support/Gemini Desktop Bridge/acp.py`。

```sh
export GEMINI_BRIDGE_SSH_HOST=deemac
export GEMINI_BRIDGE_REMOTE_ACP='/Users/dee/Library/Application Support/Gemini Desktop Bridge/acp.py'
/usr/bin/python3 "$HOME/Library/Application Support/Gemini Desktop Bridge/remote_acp.py"
```

远程 ACP 会自动把 lamac ACP 进程收到的 `T3CODE_THREAD_ID` 原样传给 deemac，并清除远端的 `T3CODE_HOME`。不要在 SSH 配置中依赖 `SendEnv` 或给远端设置另一个线程 ID。这样从其他模型切换到 Gemini Bridge 时，`Context handoff` 会继续命中同一个 T3 线程，新的历史条目按远程 Gemini 会话去重。

provider instance ID 必须保持 `gemini-desktop-bridge`，这样现有的 `thread:provider:acpRegistry:provider-instance:gemini-desktop-bridge:native-thread:` 线程前缀和交接记录仍然有效。若界面只允许通过名称生成 ID，就使用 `Gemini Desktop Bridge` 作为名称，并编辑已有条目的命令路径。一个新的 `Gemini Desktop Bridge on deemac` 条目会产生另一条线程前缀，不能接管已有线程。

lamac 上的 `file://` 资源和 T3 Code 附件会编码成 ACP 内嵌资源，远端写入 Bridge 临时目录，供 Terminal Bridge 读取。每个文件上限为 10 MiB，单个 prompt 最多 10 个附件，无须共享目录或额外 SCP 会话。lamac 的 T3 状态库中已有的文件 diff 会补进交接文本。

SSH 的 stderr 会留在本地 stderr，ACP stdout 只保留 JSON-RPC。正常的 `session/prompt` 是同步请求，lamac 会保持 ACP 请求打开，直到 deemac 上的 Gemini 任务进入完成或失败状态，再收到 `end_turn` 和回复。`elicitation/create`、同会话排队、Steer、停止和恢复会透明穿过隧道。远程模式不启用 `--watch`，正常完成后不需要手动发送 `/sync`。用户主动取消、跟踪超时或 SSH 断线后，可以在同一 Gemini 会话发送 `/sync` 或 `/sync <task_id>` 恢复已经提交的轮次。这个模式适用于没有 T3 Connect 的安装。

### 使用 Tailscale 连接 deemac

远程包装器使用普通 OpenSSH 连接，因此可以直接使用 Tailscale 的 MagicDNS 名称或 `100.x.y.z` 地址，不需要增加新的传输协议。先在 lamac 确认两台设备已经进入同一个 tailnet。

```sh
tailscale status
tailscale ip -4
```

使用 MagicDNS 时，在 lamac 的 `~/.ssh/config` 中将 `HostName` 写成 deemac 的 Tailscale 名称。

```sshconfig
Host deemac-ts
    HostName deemac.<tailnet-name>.ts.net
    User dee
    IdentityFile ~/.ssh/<key>
```

也可以直接使用 Tailscale IPv4 地址。

```sshconfig
Host deemac-ts
    HostName 100.x.y.z
    User dee
    IdentityFile ~/.ssh/<key>
```

远端是 macOS Desktop 时，优先使用 macOS 自带的 `sshd`，让普通 SSH 连接通过 Tailscale 的 MagicDNS 或 100.x 地址到达它。只有远端节点确实启用了 Tailscale SSH server component 时，才按对应 policy 决定是否保留 `IdentityFile`。包装器仍然调用 `ssh`，不要把 `GEMINI_BRIDGE_SSH` 设置成 `tailscale`。先验证非交互连接，再把主机别名填入 ACP Registry。

```sh
ssh -o BatchMode=yes deemac-ts true
/usr/bin/python3 "$HOME/Library/Application Support/Gemini Desktop Bridge/remote_acp.py" \
  --host deemac-ts
```

T3 Code 的 `delegate_task` 可以选用 `gemini-desktop-bridge`。每个子代理使用独立的 Gemini 原生 Task，完成后由 T3 Code 把结果交回父会话。多个新任务同时启动时，后续发送会等待上一条取得原生任务 ID，等待期间释放窗口，最多等待 6 分钟并可取消。任务绑定后可同时运行。Gemini 内的文件操作通过 Terminal Bridge 完成，T3 Code 的 worktree 路径作为普通文本上下文传递，不会自动打开 Gemini 共享文件夹选择器。

打开 Gemini App 中的旧任务，再打开 T3 Code 项目的 **ACP 会话列表 → Gemini Desktop Bridge**。列表读取当前任务，导入时回放 Gemini 中可读的消息。要批量加入侧栏里的任务，可在 Gemini 空闲时运行 `--discover`。同一个 Gemini 任务重复发现仍使用同一个会话 ID。

```bash
bridge="$HOME/Library/Application Support/Gemini Desktop Bridge/acp.py"
"$bridge" --folders
"$bridge" --discover 8
```

`--folders` 和 `--default-folder` 仅用于兼容旧任务。新任务不会读取或选择 Gemini 共享文件夹。文件读写统一走 Terminal Bridge。

导入读取辅助功能当前暴露的消息。长历史、折叠的任务详情和附件可能只暴露一部分。T3 Code 的 `/sync` 会打开对应的原生任务，并从可验证的历史位置读取新消息。开启自动同步需要 T3 CLI 位于 `~/.local/bin/t3`，且 provider ID 为 `gemini-desktop-bridge`。

Gemini 重开后，如果 T3 Code 还在等待同一轮，Bridge 会先读取原生任务。若该轮已丢失，且原生会话仍停在发送前记录的上一轮，Bridge 会用同一个任务 ID 补发原请求并继续跟踪。对于升级前就卡住的轮次，可运行 `acp.py --recover-turn <binding_id> <task_id>`，它也会核对 T3 Code 的活跃轮次和原生会话。

```sh
/usr/bin/python3 "$HOME/Library/Application Support/Gemini Desktop Bridge/acp.py" --watch <binding_id>
```

自动同步每隔 8 秒检查一次绑定任务。侧栏显示「准备就绪」或失败时，Bridge 可以切到对应任务读取，再通过 T3 Code 线程的 `/sync` 取回增量。把 `--watch` 换成 `--unwatch` 可关闭该任务的自动同步。

在已导入的 Gemini 原生任务线程中，若提交后 T3 Code 停止等待，Bridge 会启用该会话的后台同步并保留原任务 ID。原生任务完成后，后台通过 `/sync <task_id>` 将回复同步到原线程。

用 `--status <binding_id>` 查看 T3 Code 的 `t3_status` 和 `running`。`running` 包含排队、准备、启动、运行和等待状态。多个已绑定任务可以同时运行，同一会话一次处理一轮。提交优先使用 Gemini 窗口，发出后释放窗口，回复随后轮询。Bridge 从侧栏读到「进行中」时留在当前窗口内容，读到「准备就绪」或失败时回到对应会话取结果。轮询中的任务若仍在侧栏但没有状态标记，每 30 秒最多补查一次。内置 Allow 与提交和回读共用辅助功能锁。「需要注意」由 Allow 核对会话 ID 后处理。未发送草稿和对话框会阻止自动切换。

续聊、活动任务回读和手动 `/sync` 找不到已绑定的侧栏行时，会尝试 Gemini 原生搜索，再尝试展开或向下翻页。搜索标题用于找候选，Bridge 以打开后实际选中的原生会话 ID 为准。回读暂时未定位到任务时继续跟踪原轮，找到等待确认的任务后由内置 Allow 处理。

从其他提供方切回已绑定的 Gemini 任务时，Bridge 会发送 T3 Code 交接中新增的需求、回复、改动路径和执行结果。T3 本机记录里有对应的 diff 时会一并带上。短交接随新消息发送，长交接使用临时 Markdown 文件。已有的 Gemini 历史和已确认交接的条目按会话去重。文件由 Terminal Bridge 读取。

## Antigravity 分工

Antigravity 负责拆解要求和明确目录范围。无文件访问的文本工作可交给对话工具，需要访问本地文件的工作交给任务工具。Antigravity 自己执行命令、读实际文件、看 diff、跑测试和给出最终结论。将 Gemini 的回复当作待核验的结果。

要断开 MCP，可以用 `agy mcp remove gemini-desktop` 或在配置中仅删除对应条目。随后可在系统设置撤销辅助功能权限。

图标由 `script/make_icon.swift` 生成，源图在 `assets/GeminiDesktopBridge.png`。安装脚本将其打包成多尺寸 macOS `.icns`。

## 许可

本项目使用 [MIT 许可证](LICENSE)。
