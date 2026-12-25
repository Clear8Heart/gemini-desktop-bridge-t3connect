# 自定义 Mac 的签名包

每台 Mac 单独构建。适用于已有桌面助手、`allow` 服务、Terminal 和本机策略的升级。沿用本机原有的代码签名证书，私钥留在本机钥匙串。节点名为 1–48 个 ASCII 字符，以字母或数字开头，其余可用字母、数字、`_`、`-`、`.`，禁止连续点和 `auto`。`deemac`、`lamac`、`win-mac` 沿用[原构建命令](../../README.md)，三个签名身份均保留。

在本机按 README 准备好依赖和 `BRIDGE_RUNTIME_DIR`。从独立可信记录核对本机代码签名叶证书的 40 位十六进制 SHA-1，设置 `BRIDGE_SIGNING_SHA1`。不要从待安装包提取信任值。Intel Mac 把 `arm64` 改成 `x86_64`。

```sh
host=lab-4
out="$(mktemp -d)"
/usr/bin/python3 -B scripts/build_unified.py "$host" --arch arm64 \
  --signing-sha1 "${BRIDGE_SIGNING_SHA1:?需本机签名证书指纹}" \
  --runtime "${BRIDGE_RUNTIME_DIR:?需独立运行环境}" --output "$out"
```

构建成功后单独保管 `$out/trusted-installer/` 整个目录和终端打印的 `release.json SHA256`。该安装器只信任指定节点。校验时使用本机保留的副本，勿运行未核验包内的脚本。将独立保存的摘要填入 `RELEASE_PIN`。下例中 `stage` 为同时含有 ZIP、`release.json` 和解压后 App 的目录。

```sh
installer="$out/trusted-installer/install_unified.py"
stage="$out"
app="$stage/Gemini Bridge.app"
/usr/bin/python3 -I -B -S "$installer" "$app" --verify-release "$stage/release.json" \
  --host "$host" --trusted-sha256 "${RELEASE_PIN:?需独立保存的 SHA256}"
```

仅校验离线 ZIP 可省略 `"$app"`。完整校验通过后再做本机预检。确认服务空闲且允许切换时执行第二行，保留安装器打印的备份路径以便回滚。

```sh
/usr/bin/python3 -I -B -S "$installer" "$app" --check
/usr/bin/python3 -I -B -S "$installer" "$app"
```
