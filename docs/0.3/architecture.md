# 0.3.0 架构设计

## 依赖方向

```text
已认证的 API 请求 / 旧 ACP 线程
    → 协议适配、身份校验、请求规范化
    → 会话绑定、幂等登记、队列和调度
    → 执行权确认 → 节点模型与 effort 回执
    → 轮次日志 → Bridge Daemon → Gemini Desktop Task
                                  → 原生 MCP → Terminal Host
    ← 已确认的轮次事件、提问、产物和结果
```

SwiftUI 控制台只消费状态与受认证的管理接口。退出界面不结束正在运行的任务。任务密钥、配对管理权限、macOS 文件访问许可分别生效。本机服务通过用户私有的 Unix 域套接字通信，跨机通过经认证的私网接口通信。调用方不指定任意进程、套接字或 SSH 命令。

## 源码与安装

Desktop 为主仓。以 `services/terminal` 保留 macOS Terminal 运行模块、锁文件、许可证、测试和对应 Git 历史。保留 `bridge/`、`console/` 的稳定导入路径，按协议、调度、执行、持久化的依赖边界迁移，避免一次目录搬迁破坏热加载和 T3 启动路径。独立 Terminal 仓库仍可构建其余产品。构建机使用 Swift 工具链和各机对应签名。成品需包含 Bridge 运行所需的 Node、Python、应用资源及运行库。用户项目命令的开发环境独立管理。

## 状态边界

- **入口**负责把客户端标识和重试键映射到稳定的轮次。`user`、API Key 和提示词均不能单独充当会话 ID。
- **集群**维护三成员执行权、版本和路由。节点本地 SQLite 保存日志和缓存。独立 SQLite 文件互拷无法保证唯一执行权。多数确认只授予执行权，无法证明桌面是否已经收到上一条消息。
- **执行节点**持有原生会话、操作锚点、附件及操作状态。提交前持久登记，之后通过原始轮次核对。断线、超时或失去租约时不得根据消息文本猜测成功或自动重投。
- **交付**以游标和已交付 UUID 为准。客户端能重放事件。对已生成但尚未交付的结果保留可恢复状态。过期的问题不得提交给新题卡。
- **权限**由专用签名宿主和系统决定。验证直接读写与 `find`、Python 等子进程的 TCC 责任进程。区分权限检查与真实弹窗。无法验证时显示未知，不能自动申请系统级授权。

## 升级兼容

保留原 `~/Library/Application Support/Gemini Desktop Bridge/`、LaunchAgent 标签、原生助手 Bundle ID、签名要求、已有会话与收藏映射，以及 `win-mac` 的链接目标和适配策略。M6 `api_server.py`、`policy_shim.py`、各机自有 SuperAgent 策略独立校验。数据库升级在副本演练，记录表行数、绑定和迁移版本。保留恢复原版本所需的文件，新写入不得被旧快照静默覆盖。

## 相关决定

[宿主身份](../adr/0007-terminal-host-identity-before-api-migration.md) · [对等节点](../adr/0008-peer-gemini-desktop-api.md) · [访问边界](../adr/0009-local-and-tailnet-api-access.md) · [任务模式](../adr/0010-task-only-api.md) · [会话寿命](../adr/0011-api-session-and-turn-lifetime.md) · [工具执行](../adr/0012-native-mcp-tool-execution.md) · [执行权](../adr/0013-majority-turn-ownership.md) · [更新](../adr/0014-self-contained-rolling-releases.md)
