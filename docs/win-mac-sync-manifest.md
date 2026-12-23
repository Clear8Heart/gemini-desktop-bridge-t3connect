# win-mac vs lamac 单向同步清单与边界约定

本清单基于双源真理原则（`win-mac 稳定性 > deemac 稳定性 > 代码整洁 > 运维一致性`）定义 `lamac`（`/ws/code/gemini-desktop-bridge`）向 `win-mac`（`~/src/gemini-desktop-bridge-native`）同步的明确边界。

## 1. 严格保留主机差异（禁止直接覆盖）

| 文件 / 配置 | 原因 |
| :--- | :--- |
| `.host-deploy.env` | 保留各机独立 TCC Signing Identity（`win-mac`: `9F5D8795...`、`lamac`: `6AF8064D...`、`deemac`: `26CBECF5...`） |
| `bridge/api_server.py` | M6 冻结，禁止纳入 Bridge 重构 |
| `bridge/BridgeDaemon.swift` / `AXCore.swift` / `AutomaticConfirmation.swift` / `ComposerActions.swift` / `ReplyExtractor.swift` / `SidebarNavigator.swift` | `win-mac` 为 Hackintosh `x86_64` + `maclator` 兼容源，Swift 变更须单独评估并禁止在 `win-mac` 执行 `script/build_and_run.sh` |
| `~/.policyshim/` 与 `.pth` 钩子 | 外部运行时钩子，禁止自动化脚本触碰 |

## 2. 安全单向同步候选（Python 逻辑层，合入前先在 `lamac` 跑全量单测）

- **状态与路由层**：`bridge/model_identity.py`、`bridge/pool_state.py`、`bridge/pool_router.py`、`bridge/bridge_gate.py`
- **ACP 核心层**：`bridge/acp.py`、`bridge/acp_pool.py`、`bridge/acp_sync.py`、`bridge/server.py`
- **运维与自愈层**：`bridge/gemini_watchdog.py`、`bridge/doctor.py`、`bridge/journal_store.py`

## 3. 同步前必做校验

1. 在 `lamac` 运行 `python3 -m unittest discover -s tests -p "test_*.py"` 确认无回归。
2. 对 `win-mac` 目标文件先做备份，仅同步 Python 文件，不重签、不重启 `Gemini.app`。
3. 同步后执行 `"$HOME/Library/Application Support/Gemini Desktop Bridge/acp.py" --node-status` 验证 `ready=true`。
