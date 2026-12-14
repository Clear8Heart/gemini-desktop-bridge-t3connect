#!/bin/bash
set -euo pipefail
umask 077

source_dir="$(cd "$(dirname "$0")/../bridge" && pwd)"
support="$HOME/Library/Application Support/Gemini Desktop Bridge"
target="$support"
native="$HOME/src/gemini-desktop-bridge-native/bridge"
files=(state_machine.py host_adapter.py bridge_gate.py daemon_client.py media_store.py journal_store.py acp_goal.py acp_skills.py acp_errors.py acp_context.py acp_watch.py acp_sync.py t3_adapter.py server.py acp.py acp_pool.py remote_acp.py doctor.py api_server.py gemini_watchdog.py policy_shim.py tasks.json local_tools.py tools_server.py)

if [[ "${1:-}" == "--rollback" ]]; then
  backup_dir="${2:-}"
  if [[ -z "$backup_dir" ]]; then
    backup_dir="$(ls -1dt "$support/backups/"* 2>/dev/null | head -n 1 || true)"
  fi
  if [[ -z "$backup_dir" || ! -d "$backup_dir" ]]; then
    echo "No backup directory found for rollback." >&2
    exit 1
  fi
  if [[ -d "$native" && -L "$support/acp.py" ]]; then
    target="$native"
  fi
  for file in "${files[@]}"; do
    if [[ -f "$backup_dir/$file" ]]; then
      cp -p "$backup_dir/$file" "$target/$file"
    fi
    if [[ -f "$backup_dir/support-$file.link" ]]; then
      ln -sfn "$(<"$backup_dir/support-$file.link")" "$support/$file"
    fi
  done
  printf 'Rolled back bridge modules from %s\n' "$backup_dir"
  exit 0
fi

if [[ "${1:-}" == "--native" && -d "$native" ]]; then
  target="$native"
fi
mkdir -p "$support/backups"
stage="$(mktemp -d "$target/.install.XXXXXX")"
trap 'rm -rf "$stage"' EXIT
for file in "${files[@]}"; do
  case "$file" in
    acp.py|acp_pool.py|remote_acp.py|doctor.py|api_server.py|gemini_watchdog.py|tools_server.py) mode=700 ;;
    *) mode=600 ;;
  esac
  /usr/bin/install -m "$mode" "$source_dir/$file" "$stage/$file"
done

verify_bridge() {
  local directory="$1"
  printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":1}}' |
    "$directory/acp.py" |
    /usr/bin/python3 -c 'import json, sys; sys.exit(json.load(sys.stdin)["result"]["agentInfo"]["name"] != "gemini-desktop-bridge")'
  "$directory/acp_pool.py" --help >/dev/null
  "$directory/remote_acp.py" --help >/dev/null
  "$directory/doctor.py" --help >/dev/null
  "$directory/api_server.py" --help >/dev/null
  "$directory/gemini_watchdog.py" --help >/dev/null
}

export PYTHONDONTWRITEBYTECODE=1
verify_bridge "$stage"
backup="$(mktemp -d "$support/backups/$(date +%Y%m%d-%H%M%S).XXXXXX")"
for file in "${files[@]}"; do
  if [[ -f "$target/$file" ]]; then
    cp -pL "$target/$file" "$backup/$file"
  fi
  mv -f "$stage/$file" "$target/$file"
  if [[ "$target" != "$support" && "$(readlink "$support/$file" || true)" != "$target/$file" ]]; then
    if [[ -L "$support/$file" ]]; then
      readlink "$support/$file" > "$backup/support-$file.link"
    fi
    if [[ -f "$support/$file" ]]; then
      cp -pL "$support/$file" "$backup/support-$file"
    fi
    ln -sfn "$target/$file" "$support/$file"
  fi
  cmp "$source_dir/$file" "$support/$file"
done
verify_bridge "$support"
printf 'Verified ACP startup and installed modules. Backup %s\n' "$backup"
