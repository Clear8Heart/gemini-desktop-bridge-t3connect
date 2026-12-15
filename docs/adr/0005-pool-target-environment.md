# ADR 0005: 多端调度指定工作环境（软偏好 + 自动回切）

- **状态**: Implemented
- **日期**: 2026-12-14
- **涉及模块**: `bridge/acp_pool.py`、`tests/test_acp_pool.py`

## 背景

当前 `acp_pool.py` 在多台 Mac（如 `win-mac`、`lamac`）之间按 4D 并发指标自动分配新会话，并通过 `sticky_routes` 保持设备黏性与故障转移。但在实际使用中，不同机器的本机环境、MCP 工具、文件目录和运行时形态（`native` vs `maclator`）存在差异，用户需要能够显式指定某会话或新建会话默认运行在哪个工作环境，同时又不因单台机器临时锁屏或离线而完全阻塞工作流。

## 决策汇总

1. **环境粒度**：以 `pool.json` 中的执行节点为粒度（`auto` 及各已配置节点 `id`），节点支持可选 `label` 显示别名。
2. **交互入口与范围**：同时支持 **ACP 原生 `configOptions` 下拉框** 与 **`/env` 斜杠命令**；新建会话与已有会话均支持热切换；支持单会话指定与全局新建默认（`/env default` / `pool.json` `default_node`）。
3. **不可用处理（软偏好可回退）**：显式指定的节点离线、锁屏或熔断时，自动 failover 到其他就绪节点并通过 `agent_thought_chunk` 明确提示降级原因；不清空用户的 `preferred_node`。
4. **恢复后自动回切**：当首选节点恢复就绪且未熔断时，下一轮自动同步 `binding` 与 `Goal` 状态并切回首选节点，同时提示已恢复。

## 详细设计

### 1. 配置模型（`NodeConfig` / `PoolConfig`）

- `NodeConfig` 新增 `label: str | None = None`（`pool.json` 节点配置支持 `"label"`，未设置时回退到 `node.id`）。
- `PoolConfig` 新增 `default_node: str | None = None`（来自 `pool.json` `"default_node"` 或 CLI `--default-node`；`"auto"` 归一化为 `None`）。
- 展示名称辅助函数：若 `label` 存在且不等于 `id`，下拉框显示 `"{label} ({id})"`，否则显示 `id`。

### 2. 持久化状态（`PoolStateStore` / `pool-state.sqlite3`）

- `sticky_routes` 表新增列 `preferred_node TEXT`（迁移方式与 `robin_conversation_id` 一致，`PRAGMA table_info` 检查后 `ALTER TABLE`）：
  - `preferred_node` 与实际运行节点 `node_id` 解耦：`node_id` 记录当前实际执行节点，`preferred_node` 记录用户显式指定的首选环境（`NULL`/空表示 `auto`）。
  - 降级 failover 仅更新 `node_id`，不覆盖 `preferred_node`。
- 新增 `pool_settings(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL)` 表，存储全局默认 `default_node`。
  - 生效优先级：`pool_settings['default_node']` > `PoolConfig.default_node` > `auto`。
- `push_sticky_to_peer` 与 `--record-sticky` 透传可选 `--preferred-node`，保持跨节点路由表一致。

### 3. 交互入口

#### A. ACP `configOptions` 下拉框
- 在 `acp_pool.py` 统一为 `session/new`、`session/load`、`session/set_config_option` 的返回结果注入：
  ```json
  {
    "id": "environment",
    "category": "environment",
    "name": "工作环境",
    "type": "select",
    "currentValue": "<preferred_node or 'auto'>",
    "options": [
      {"value": "auto", "name": "自动调度"},
      {"value": "win-mac", "name": "..."},
      {"value": "lamac", "name": "..."}
    ]
  }
  ```
- `acp_pool.py` 拦截 `session/set_config_option` 中 `configId == "environment"` 的请求，在路由器内直接完成校验、偏好保存与热切换，不透传给下游 `acp.py`，并返回最新的 `configOptions`（缓存/沿用该会话原有的 `model`/`effort` 选项 + 更新后的 `environment` 选项）。
- 当该会话存在进行中的 `session/prompt` 时拒绝切换，返回错误提示等待当前轮次完成。

#### B. `/env` 斜杠命令
- 在 `acp_pool.py` 处理 `session/prompt` 时，对纯文本 `/env ...` 命令直接本地拦截并返回结果，不触发下游 Gemini 提交；同时在 `available_commands_update` 通知中追加 `/env` 命令说明。
- 支持子命令（节点参数同时支持精确匹配 `node.id` 与不区分大小写的 `label`）：
  - `/env` 或 `/env status`：展示当前会话首选环境、实际所在节点、全局默认环境，以及各池节点实时就绪/负载状态。
  - `/env <node|auto>`：设置当前会话的首选环境（并按需热切换）。
  - `/env default <node|auto>`：更新 `pool_settings['default_node']`，影响后续新建会话默认环境。

### 4. 调度、软偏好降级与自动回切状态机

- **新建会话 (`session/new`)**：
  1. 解析全局默认 `preferred = effective_default_node()`。
  2. 若 `preferred` 非空：探测节点，若 `preferred` 就绪且未熔断则分配到 `preferred`；否则用 `select_idle_node` 降级到其他就绪节点，记录 `preferred_node=preferred`、`node_id=fallback`，并异步发送 `agent_thought_chunk` 提示已降级。
  3. 若 `preferred` 为空（`auto`）：沿用现有 4D 并发调度。
- **已有会话路由 (`resolve_session_node(session_id, for_new=False)`)**：
  1. **单写保护优先**：若 `known_binding_id` 当前在某就绪节点有 `active_bindings` 或有效 `binding_lease`，仍路由至该节点，防止并发双写。
  2. **软偏好生效（`preferred_node` 非空）**：
     - 跳过 `session_nodes` 内存短路当且仅当当前缓存节点 `!= preferred_node`（确保降级后的下一轮会重新探测首选节点是否恢复）。
     - 若 `preferred_node` 就绪且未熔断：
       - 若实际节点已是 `preferred_node`：直接路由。
       - 若实际节点是其他节点（降级后恢复或刚热切换）：执行 `_failover_binding` 同步 `binding` + `Goal` 到 `preferred_node`，更新 `sticky_routes.node_id` 与 `session_failover_aliases`，发送 `agent_thought_chunk` 提示「首选工作环境 `<label>` 已恢复/就绪，本轮已切回执行」。
     - 若 `preferred_node` 不可用或处于熔断冷却期：
       - 调用 `select_idle_node(..., exclude_nodes=degraded | {preferred_node})` 选择最优备选节点，同步 `binding` + `Goal`，保留 `preferred_node` 不变，发送 `agent_thought_chunk` 提示「首选工作环境 `<label>` 当前不可用（`<reason>`），已自动降级到 `<fallback>` 执行；恢复后下一轮将自动切回」。
  3. **自动模式（`preferred_node` 为空）**：完全沿用现有 sticky + failover 行为。
- **发送前静默 failover（`_attempt_silent_failover`）**：
  - 触发时保留原 `sticky_routes.preferred_node`；若该会话有显式 `preferred_node`，补发 `agent_thought_chunk` 告知已从首选环境降级到备选节点。
- **已有会话热切换（下拉框 / `/env <target>`）**：
  - 校验无 in-flight prompt；写入 `preferred_node`。
  - 若 `<target>` 为具体节点且与当前 `node_id` 不同：探测 `<target>`，就绪则立即同步 `binding` + `Goal` 并更新 `node_id` 与 `session_nodes`；若 `<target>` 暂不可用，仍保存 `preferred_node` 并提示当前状态，待下一轮发送时按软偏好规则执行或降级。

## 测试覆盖计划

在 `tests/test_acp_pool.py` 新增单元测试覆盖：
1. `NodeConfig.label`、`PoolConfig.default_node` 与 `pool_settings` 持久化读写。
2. `session/new` / `session/load` 注入 `environment` `configOptions`，及 `session/set_config_option(configId="environment")` 拦截与 in-flight 拒绝。
3. `/env`、`/env <node|auto>`、`/env default <node|auto>` 解析与执行。
4. 软偏好降级（首选不可用 -> failover + 保留 `preferred_node` + 提示）与恢复后下一轮自动回切（同步 binding/Goal + 切回 + 提示）。
5. 已有会话热切换同步 `binding` 与 `Goal`，以及单写 `binding_lease` 保护不被破坏。
