#!/bin/bash
set -euo pipefail
umask 077

source_dir="$(cd "$(dirname "$0")/../bridge" && pwd)"
profiles_dir="$(cd "$(dirname "$0")/.." && pwd)/profiles"
support="$HOME/Library/Application Support/Gemini Desktop Bridge"
target="$support"
native="$HOME/src/gemini-desktop-bridge-native/bridge"
if [[ -e "$support/bridge-release.json" && "${1:-}" != "--rollback" ]]; then
  echo 'Unified installation detected. Deploy the signed application and its matching runtime together.' >&2
  exit 2
fi
files=(state_machine.py model_driver.py bridge_gate.py daemon_client.py journal_store.py model_identity.py image_routing.py image_transport.py chatstore.py delivery_receipts.py pool_config_sync.py bridge_status.py acp_goal.py superagent_memguard.py superagent_contract.py superagent_worktree.py superagent_orchestrator.py superagent_gc.py superagent_slash.py acp_skills.py acp_errors.py acp_context.py acp_watch.py acp_sync.py t3_adapter.py server.py hot_reload.py acp_turn_runner.py acp_t3_bridge.py pool_router.py pool_failover.py acp.py pool_state.py pool_transport.py acp_pool.py remote_acp.py doctor.py api_server.py gemini_watchdog.py policy_shim.py tasks.json)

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
  "$directory/acp.py" --node-status |
    /usr/bin/python3 -c 'import json, sys; d = json.load(sys.stdin); sys.exit(0 if isinstance(d, dict) and "ready" in d else 1)'
  /usr/bin/python3 - "$directory" <<'PY'
import ast, os, sys

root = sys.argv[1]
py_files = sorted(f for f in os.listdir(root) if f.endswith(".py"))
mod_names = {os.path.splitext(f)[0] for f in py_files}
exports = {}
trees = {}


def collect_defs(stmts, bag):
    for node in stmts:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bag.add(node.name)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    bag.add(t.id)
                elif isinstance(t, (ast.Tuple, ast.List)):
                    for elt in t.elts:
                        if isinstance(elt, ast.Name):
                            bag.add(elt.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            bag.add(node.target.id)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                bag.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    bag.add(alias.asname or alias.name)
        elif isinstance(node, ast.If):
            collect_defs(node.body, bag)
            collect_defs(node.orelse, bag)
        elif isinstance(node, ast.Try):
            collect_defs(node.body, bag)
            for h in node.handlers:
                collect_defs(h.body, bag)
            collect_defs(node.orelse, bag)
            collect_defs(node.finalbody, bag)


for f in py_files:
    m = os.path.splitext(f)[0]
    with open(os.path.join(root, f), encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), filename=f)
    trees[m] = tree
    bag = set()
    collect_defs(tree.body, bag)
    exports[m] = bag

errors = []
for m, tree in trees.items():
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name in mod_names:
                    aliases[a.asname or a.name] = a.name
        elif isinstance(node, ast.ImportFrom) and node.module in mod_names:
            for a in node.names:
                if a.name != "*" and a.name not in exports[node.module]:
                    errors.append(f"{m}.py:{node.lineno}: from {node.module} import {a.name} (missing)")
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            target_mod = aliases.get(node.value.id)
            if target_mod and not (node.attr.startswith("__") and node.attr.endswith("__")) and node.attr not in exports[target_mod]:
                errors.append(f"{m}.py:{node.lineno}: {target_mod}.{node.attr} (missing)")

if errors:
    sys.stderr.write("Cross-module verification failed:\n" + "\n".join(errors) + "\n")
    sys.exit(1)
PY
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
if [[ -d "$profiles_dir" ]]; then
  mkdir -p "$target/profiles"
  for prof in "$profiles_dir"/*.json; do
    [[ -f "$prof" ]] || continue
    prof_name="$(basename "$prof")"
    /usr/bin/install -m 600 "$prof" "$target/profiles/$prof_name"
    if [[ "$target" != "$support" ]]; then
      mkdir -p "$support/profiles"
      ln -sfn "$target/profiles/$prof_name" "$support/profiles/$prof_name"
    fi
  done
fi
verify_bridge "$support"
printf 'Verified ACP startup and installed modules. Backup %s\n' "$backup"
