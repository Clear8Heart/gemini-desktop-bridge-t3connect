#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
ENV_FILE="$ROOT_DIR/.host-deploy.env"

if [[ ! -f "$ENV_FILE" ]]; then
  echo "[FAIL] Missing $ENV_FILE" >&2
  exit 1
fi

# shellcheck disable=SC1090
source "$ENV_FILE"

ACTUAL_ARCH="$(uname -m)"
if [[ "$ACTUAL_ARCH" != "$HOST_ARCH" ]]; then
  echo "[FAIL] Arch mismatch: expected=$HOST_ARCH actual=$ACTUAL_ARCH" >&2
  exit 1
fi

PROFILE_PATH="$ROOT_DIR/$HOST_PROFILE"
if [[ ! -f "$PROFILE_PATH" ]]; then
  echo "[FAIL] Missing profile: $PROFILE_PATH" >&2
  exit 1
fi

python3 - "$PROFILE_PATH" "$HOST_NAME" "$HOST_ARCH" <<'PY'
import json, sys
path, host, arch = sys.argv[1:4]
with open(path, "r", encoding="utf-8") as f:
    data = json.load(f)
assert data.get("schema_version") == 1, "bad schema_version"
assert data.get("host") == host, f"profile host mismatch: {data.get('host')} != {host}"
assert data.get("expected_arch") == arch, f"profile arch mismatch: {data.get('expected_arch')} != {arch}"
if host == "win-mac":
    assert data["launcher"]["uses_native_launcher"] is True
    assert data["launcher"]["deep_link_transport"] == "ax_sidebar_only"
    assert data["watchdog"]["is_maclator"] is True
    assert data["watchdog"]["maclator_rss_hard_rotate_mb"] == 2200.0
    assert data["swift_budgets"]["window_unavailable_wait_s"] >= 60.0
print(f"[OK] Profile schema & invariants verified: {path}")
PY

if [[ -z "${CODESIGN_SHA1:-}" ]]; then
  echo "[FAIL] CODESIGN_SHA1 is empty in $ENV_FILE" >&2
  exit 1
fi
if ! security find-identity -v -p codesigning | grep -Eq "^[[:space:]]*[0-9]+\\)[[:space:]]+${CODESIGN_SHA1}[[:space:]]+\"[^\"]+\"[[:space:]]*$"; then
  echo "[FAIL] Expected valid codesign SHA1 not found in keychain: $CODESIGN_SHA1 ($CODESIGN_IDENTITY)" >&2
  exit 1
fi
echo "[OK] Keychain signing identity present: $CODESIGN_SHA1 ($CODESIGN_IDENTITY)"

APP_PATH="$HOME/Applications/Gemini Desktop Bridge.app"
if [[ -d "$APP_PATH" ]]; then
  CODESIGN_INFO="$(codesign -dvv "$APP_PATH" 2>&1 || true)"
  ACTUAL_AUTH="$(printf '%s\n' "$CODESIGN_INFO" | awk -F= '/^Authority=/{print $2}' | head -n 1)"
  if [[ "$ACTUAL_AUTH" != "$CODESIGN_IDENTITY" ]]; then
    echo "[FAIL] Installed app Authority mismatch: actual='$ACTUAL_AUTH' expected='$CODESIGN_IDENTITY'" >&2
    exit 1
  fi
  echo "[OK] Installed app TCC Authority matches: $ACTUAL_AUTH"
fi

echo "[PASS] Host deploy gate verified for $HOST_NAME ($ACTUAL_ARCH)"
