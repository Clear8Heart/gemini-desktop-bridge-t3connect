#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BRIDGE_DIR="$REPO_ROOT/bridge"
FILES=("server.py" "acp.py" "remote_acp.py" "state_machine.py" "doctor.py")

usage() {
  cat <<'EOF'
Usage: scripts/deploy.sh [--local] [--host <ssh-host>] [--skip-tests] [--restart-api]

Atomically deploys unified Gemini Desktop Bridge Python modules with backups,
py_compile validation, SHA256 verification, and optional API restart.
EOF
}

DO_LOCAL=0
HOSTS=()
SKIP_TESTS=0
RESTART_API=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --local) DO_LOCAL=1; shift ;;
    --host) HOSTS+=("$2"); shift 2 ;;
    --skip-tests) SKIP_TESTS=1; shift ;;
    --restart-api) RESTART_API=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage; exit 2 ;;
  esac
done

if [[ $DO_LOCAL -eq 0 && ${#HOSTS[@]} -eq 0 ]]; then
  DO_LOCAL=1
fi

echo "==> Checking Python syntax..."
python3 -m py_compile "${FILES[@]/#/$BRIDGE_DIR/}"

if [[ $SKIP_TESTS -eq 0 ]]; then
  echo "==> Running unit tests..."
  (cd "$REPO_ROOT" && python3 -m unittest tests/test_remote_acp.py)
fi

TS="$(date +%Y%m%d-%H%M%S)"

if [[ $DO_LOCAL -eq 1 ]]; then
  LOCAL_DEST="$HOME/Library/Application Support/Gemini Desktop Bridge"
  mkdir -p "$LOCAL_DEST/backups"
  echo "==> Deploying locally to $LOCAL_DEST"
  for f in "${FILES[@]}"; do
    src="$BRIDGE_DIR/$f"
    dst="$LOCAL_DEST/$f"
    if [[ -f "$dst" ]]; then
      cp -p "$dst" "$LOCAL_DEST/backups/${f}.bak-${TS}"
    fi
    tmp="$dst.tmp.$$"
    cp -p "$src" "$tmp"
    mv -f "$tmp" "$dst"
    diff -u "$src" "$dst" >/dev/null
    echo "  [OK] local $f ($(shasum -a 256 "$dst" | awk '{print substr($1,1,16)}'))"
  done
fi

for host in "${HOSTS[@]}"; do
  echo "==> Deploying remotely to $host"
  tar -C "$BRIDGE_DIR" -cf - "${FILES[@]}" | ssh -o BatchMode=yes -o ConnectTimeout=10 "$host" "
    set -euo pipefail
    SUPPORT=\"\$HOME/Library/Application Support/Gemini Desktop Bridge\"
    NATIVE_DIR=\"\$HOME/src/gemini-desktop-bridge-native/bridge\"
    mkdir -p \"\$SUPPORT/backups\"
    if [[ -d \"\$NATIVE_DIR\" ]]; then
      TARGET=\"\$NATIVE_DIR\"
    else
      TARGET=\"\$SUPPORT\"
    fi
    TMPDIR=\"\$(mktemp -d)\"
    trap 'rm -rf \"\$TMPDIR\"' EXIT
    tar -C \"\$TMPDIR\" -xf -
    for f in ${FILES[*]}; do
      if [[ -f \"\$TARGET/\$f\" ]]; then
        cp -p \"\$TARGET/\$f\" \"\$SUPPORT/backups/\${f}.bak-${TS}\"
      fi
      cp -p \"\$TMPDIR/\$f\" \"\$TARGET/\$f.tmp.\$\$\"
      mv -f \"\$TARGET/\$f.tmp.\$\$\" \"\$TARGET/\$f\"
      if [[ \"\$TARGET\" != \"\$SUPPORT\" ]]; then
        ln -sfn \"\$TARGET/\$f\" \"\$SUPPORT/\$f\"
      fi
    done
    python3 -m py_compile ${FILES[*]/#/\"\$SUPPORT/\"/}
    if [[ $RESTART_API -eq 1 ]]; then
      launchctl kickstart -k \"gui/\$(id -u)/local.gemini-desktop-bridge.api\" 2>/dev/null || true
    fi
    for f in ${FILES[*]}; do
      echo \"  [OK] $host \$f (\$(shasum -a 256 \"\$SUPPORT/\$f\" | awk '{print substr(\$1,1,16)}'))\"
    done
  "
done

echo "==> Deployment complete."
