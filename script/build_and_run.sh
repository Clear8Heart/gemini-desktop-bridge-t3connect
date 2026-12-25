#!/bin/bash
set -euo pipefail

project="$(cd "$(dirname "$0")/.." && pwd)"
support="$HOME/Library/Application Support/Gemini Desktop Bridge"
app="$HOME/Applications/Gemini Desktop Bridge.app"
if [[ -e "$HOME/Applications/Gemini Bridge.app/Contents/Resources/manifest.json" ]]; then
  echo 'Unified installation detected. Use scripts/build_unified.py to keep the signed helper and the console together.' >&2
  exit 2
fi
allow_label="local.gemini-desktop-bridge.allow"
allow_plist="$HOME/Library/LaunchAgents/$allow_label.plist"
enable_allow=false
open_settings=false
for option in "$@"; do
  case "$option" in
    --enable-allow) enable_allow=true ;;
    --request-access) open_settings=true ;;
    *) printf 'Unknown install option: %s\n' "$option" >&2; exit 2 ;;
  esac
done
mkdir -p "$HOME/Applications"
mkdir -p -m 700 "$support"
chmod 700 "$support"

# Prefer a stable persistent Code Signing certificate so macOS TCC pins the
# app's Designated Requirement to the certificate + bundle identifier instead
# of a per-build ad hoc cdhash. Override with GEMINI_BRIDGE_CODESIGN_IDENTITY.
codesign_selection="$(/usr/bin/python3 - "${GEMINI_BRIDGE_CODESIGN_IDENTITY:-}" "$HOME/Library/Keychains/login.keychain-db" <<'PY'
import os
import re
import subprocess
import sys

explicit = sys.argv[1].strip()
login_keychain = sys.argv[2]

if explicit:
    label = "adhoc" if explicit == "-" else explicit
    print(f"{explicit}\t{label}")
    sys.exit(0)

def find_valid(keychain=None):
    cmd = ["/usr/bin/security", "find-identity", "-v", "-p", "codesigning"]
    if keychain and os.path.exists(keychain):
        cmd.append(keychain)
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        return []
    found = []
    seen = set()
    for line in proc.stdout.splitlines():
        # Match strictly valid identities with no trailing policy warning like "(Invalid Key Usage for policy)".
        match = re.match(r'^\s*\d+\)\s+([0-9A-Fa-f]{40})\s+"([^"]+)"\s*$', line)
        if not match:
            continue
        sha1, name = match.group(1).upper(), match.group(2)
        if sha1 not in seen:
            seen.add(sha1)
            found.append((sha1, name))
    return found

identities = find_valid(login_keychain) or find_valid()
if not identities:
    print("-\tadhoc")
    sys.exit(0)

def rank(entry):
    _, name = entry
    lower = name.lower()
    if "gemini desktop bridge" in lower:
        return 0
    if name.startswith("Developer ID Application:"):
        return 1
    if name.startswith("Apple Development:"):
        return 2
    return 3

chosen_sha1, chosen_name = min(identities, key=rank)
print(f"{chosen_sha1}\t{chosen_name}")
PY
)"
IFS=$'\t' read -r codesign_identity codesign_label <<< "$codesign_selection"

# Avoid changing the signature on reinstall when helper source and signing identity are unchanged.
icon="$project/assets/GeminiDesktopBridge.png"
swift_lib_files=()
while IFS= read -r rel || [[ -n "$rel" ]]; do
  [[ -z "$rel" || "$rel" == \#* ]] && continue
  swift_lib_files+=("$project/$rel")
done < "$project/scripts/swift_sources.txt"
fingerprint="$(
  {
    /usr/bin/shasum -a 256 "$project/bridge/GeminiDesktopBridge.swift" \
      "${swift_lib_files[@]}" \
      "$project/bridge/Info.plist" "$icon" | /usr/bin/awk '{print $1}'
    printf 'codesign:%s\n' "$codesign_identity"
  }
)"
build=""
cleanup() {
  if [[ -n "$build" && -d "$build" ]]; then
    if [[ ! -d "$app" && -d "$build/previous.app" ]]; then
      mv "$build/previous.app" "$app" || true
    fi
    /usr/bin/python3 -c 'import sys, shutil; shutil.rmtree(sys.argv[1], ignore_errors=True)' "$build"
  fi
}
trap cleanup EXIT

if [[ ! -x "$app/Contents/MacOS/GeminiDesktopBridge" ]] ||
   [[ ! -f "$support/helper-source.sha256" ]] ||
   [[ "$(<"$support/helper-source.sha256")" != "$fingerprint" ]]; then
  build="$(/usr/bin/mktemp -d "$HOME/Applications/.gemini-bridge.XXXXXX")"
  staged="$build/Gemini Desktop Bridge.app"
  mkdir -p "$staged/Contents/MacOS" "$staged/Contents/Resources" "$build/AppIcon.iconset"
  for size in 16 32 128 256 512; do
    /usr/bin/sips -z "$size" "$size" "$icon" --out "$build/AppIcon.iconset/icon_${size}x${size}.png" >/dev/null
    retina=$((size * 2))
    /usr/bin/sips -z "$retina" "$retina" "$icon" --out "$build/AppIcon.iconset/icon_${size}x${size}@2x.png" >/dev/null
  done
  /usr/bin/iconutil -c icns "$build/AppIcon.iconset" -o "$staged/Contents/Resources/GeminiDesktopBridge.icns"
  cp "$project/bridge/Info.plist" "$staged/Contents/Info.plist"
  cp "$project/bridge/GeminiDesktopBridge.swift" "$build/main.swift"
  /usr/bin/swiftc -O -warnings-as-errors "$build/main.swift" \
    "${swift_lib_files[@]}" \
    -lsqlite3 -o "$staged/Contents/MacOS/GeminiDesktopBridge"
  /usr/bin/codesign --force --sign "$codesign_identity" "$staged"
  /usr/bin/codesign --verify --strict "$staged"
  if [[ -d "$app" ]]; then
    mv "$app" "$build/previous.app"
  fi
  mv "$staged" "$app"
  printf '%s\n' "$fingerprint" > "$support/helper-source.sha256"
fi

# Python is a separately verified release. A native-only rebuild must never
# overwrite the active ACP workers with an older checkout.
if [[ ! -f "$support/acp.py" || "${GEMINI_INSTALL_PYTHON:-0}" == 1 ]]; then
  /bin/bash "$project/scripts/install_python.sh"
fi
for runtime_lock in allow.lock confirmation-priority.lock; do
  if [[ -e "$support/$runtime_lock" ]]; then
    chmod 666 "$support/$runtime_lock"
  fi
done
if $open_settings; then
  /usr/bin/open -b com.apple.systempreferences
fi
if $enable_allow || [[ -f "$allow_plist" ]]; then
  domain="gui/$(id -u)"
  host_profile_json=""
  if [[ -f "$project/.host-deploy.env" ]]; then
    env_host_name="$(awk -F= '/^HOST_NAME=/{gsub(/^["'\'']|["'\'']$/, "", $2); print $2; exit}' "$project/.host-deploy.env")"
    env_host_profile="$(awk -F= '/^HOST_PROFILE=/{gsub(/^["'\'']|["'\'']$/, "", $2); print $2; exit}' "$project/.host-deploy.env")"
    if [[ -n "$env_host_profile" ]]; then
      if [[ "$env_host_profile" = /* && -f "$env_host_profile" ]]; then
        host_profile_json="$env_host_profile"
      elif [[ -f "$support/$env_host_profile" ]]; then
        host_profile_json="$support/$env_host_profile"
      elif [[ -f "$project/$env_host_profile" ]]; then
        host_profile_json="$project/$env_host_profile"
      fi
    fi
    if [[ -z "$host_profile_json" && -n "$env_host_name" ]]; then
      if [[ -f "$support/profiles/${env_host_name}.json" ]]; then
        host_profile_json="$support/profiles/${env_host_name}.json"
      elif [[ -f "$project/profiles/${env_host_name}.json" ]]; then
        host_profile_json="$project/profiles/${env_host_name}.json"
      fi
    fi
  fi
  if [[ -z "$host_profile_json" ]]; then
    host_short="$(hostname -s | tr '[:upper:]' '[:lower:]')"
    if [[ -f "$support/profiles/${host_short}.json" ]]; then
      host_profile_json="$support/profiles/${host_short}.json"
    elif [[ -f "$project/profiles/${host_short}.json" ]]; then
      host_profile_json="$project/profiles/${host_short}.json"
    fi
  fi
  plist_state="$(/usr/bin/python3 - "$allow_plist" "$allow_label" "$app" "$HOME/Library/Logs" "$host_profile_json" <<'PY'
from pathlib import Path
import plistlib
import sys

destination, label, app, logs, profile_json = sys.argv[1:]
plist = Path(destination)
plist.parent.mkdir(parents=True, exist_ok=True)
log_folder = Path(logs)
log_folder.mkdir(parents=True, exist_ok=True)
payload = {
    "Label": label,
    "ProgramArguments": [str(Path(app) / "Contents/MacOS/GeminiDesktopBridge"), "--daemon"],
    "RunAtLoad": True,
    "KeepAlive": True,
    "StandardErrorPath": str(log_folder / "gemini-desktop-bridge.allow.stderr.log"),
}
if profile_json and Path(profile_json).is_file():
    payload["EnvironmentVariables"] = {"GEMINI_BRIDGE_HOST_PROFILE": profile_json}
data = plistlib.dumps(payload)
if not plist.is_file() or plist.read_bytes() != data:
    pending = plist.with_suffix(".plist.tmp")
    pending.write_bytes(data)
    pending.replace(plist)
    print("changed")
else:
    print("unchanged")
PY
)"
  if $enable_allow; then
    launchctl enable "$domain/$allow_label"
  fi
  if launchctl print "$domain/$allow_label" >/dev/null 2>&1; then
    if [[ "$plist_state" == "changed" ]]; then
      launchctl bootout "$domain/$allow_label" 2>/dev/null || true
      for _ in 1 2 3 4 5 6 7 8 9 10; do
        if launchctl bootstrap "$domain" "$allow_plist" 2>/dev/null; then
          break
        fi
        sleep 0.2
      done
      if ! launchctl print "$domain/$allow_label" >/dev/null 2>&1; then
        launchctl bootstrap "$domain" "$allow_plist"
      fi
    elif [[ -n "$build" ]]; then
      launchctl kill SIGTERM "$domain/$allow_label" 2>/dev/null || launchctl kickstart "$domain/$allow_label"
    fi
  else
    launchctl bootstrap "$domain" "$allow_plist"
  fi
fi

domain="gui/$(id -u)"
shopt -s nullglob
for sync_plist in "$HOME/Library/LaunchAgents"/local.gemini-desktop-bridge.sync.*.plist; do
  sync_label="$(basename "$sync_plist" .plist)"
  launchctl bootout "$domain/$sync_label" 2>/dev/null || true
  rm -f "$sync_plist"
done
shopt -u nullglob

/usr/bin/python3 - "$support/conversation-pins" <<'PY'
import json
from pathlib import Path
import sys
import time

pins_dir = Path(sys.argv[1])
if pins_dir.is_dir():
    now = time.time()
    for pin in pins_dir.glob("*.json"):
        remove = False
        try:
            data = json.loads(pin.read_text(encoding="utf-8"))
            expires_at = data.get("expires_at")
            if isinstance(expires_at, (int, float)):
                remove = expires_at < now
            else:
                remove = pin.stat().st_mtime < now - 3600
        except (OSError, ValueError, TypeError):
            remove = True
        if remove:
            try:
                pin.unlink()
            except OSError:
                pass
PY

printf 'Installed %s\n' "$app" "$support/server.py" "$support/acp.py" "$support/remote_acp.py"
printf 'Code signing identity: %s (%s)\n' "$codesign_label" "$codesign_identity"
if [[ "$codesign_identity" == "-" ]]; then
  printf "WARNING: ad hoc signature in use; macOS Accessibility must be re-granted after every rebuild.\n" >&2
fi
