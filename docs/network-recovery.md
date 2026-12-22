# Gemini 多会话断流恢复

`bridge/bridge_gate.py` 读取 Gemini Desktop 的本机诊断日志。3 秒内出现至少两条响应流的 `Failure diagnostics` 且 iRPC 错误码为 `14` 或 `4` 时，`--node-status` 返回 `ready=false` 和 `block_reason=gemini_network_interrupted`。同一次失败的 `Loop exited`、`RemoteControl` 错误不会重复计数。

已有任务继续读取原回复，暂停原生错误续发和静默超时判定。T3 显示“Gemini 网络中断，正在重连，保留原任务…”。用户确认仍有优先权。新请求可由调度池分配到符合原有账号约束的健康节点。直接提交如果等到门禁超时仍未恢复，返回 `not_submitted`，已存在的任务 ID 仍可查询。

最后一次失败至少 1 秒后收到新响应帧，或设备重新注册成功，解除网络限制。后续流失败会延长等待时间。最后一条失败记录超过 210 秒后限制自行失效，避免旧日志永久占住节点。这个期限覆盖了本次故障中 Gemini 约 160 秒的单次重连等待。

## 可选的本机 Mihomo 联动

安装了 `local.mihomo-smart-selector` 的用户可让 Bridge 通过 `launchctl kickstart` 唤起现有选择器。多个进程共用 `~/.config/mihomo-smart-selector/bridge-probe` 上的文件锁，45 秒内只触发一次。没装选择器的机器仍能拦截新提交和显示重连状态。

`scripts/mihomo-smart-selector.patch` 适用于补丁前 SHA-256 为 `28884d98b9f3aea5ddba2420fa47465e9d3ce0b7eb971b374a220b4f368a4494` 的独立脚本。Bridge 的常规安装脚本不会修改用户的代理。已部署补丁的主机只需运行自测。要在相同版本的其他主机预演补丁，可在仓库根目录运行以下命令。预演只写临时目录。

```bash
set -e
preview="$(mktemp -d)"
cp -p "$HOME/.local/bin/mihomo-smart-selector.py" "$preview/"
/usr/bin/patch -s -d "$preview" -p1 < scripts/mihomo-smart-selector.patch
/usr/bin/python3 -B "$preview/mihomo-smart-selector.py" --self-test
```

当前线路和常规候选全部探测失败时，选择器先复测隔离中的备用线路。只有两次新探测都成功的线路才会提前退出隔离。没有可用线路时保留当前选择。复测遵循原有的暂停、排除和禁用规则，不关闭已建立的连接。`~/.config/mihomo-smart-selector/events.jsonl` 中的 `rescue_probe` 和 `switch` 分别记录复测与实际切换。

## 验证

```bash
/usr/bin/python3 -B -m unittest tests.test_network_recovery
/usr/bin/python3 -B "$HOME/.local/bin/mihomo-smart-selector.py" --self-test
support="$HOME/Library/Application Support/Gemini Desktop Bridge"
"$support/acp.py" --node-status
"$support/doctor.py" --benchmark 3 --json
```

`doctor.py` 检查守护进程和窗口。还应核对 `--node-status` 的网络门禁以及任务库的 `acp_delivered`，才能确认回复已回传。
