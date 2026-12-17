#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

usage() {
  cat <<'EOF'
Usage: scripts/deploy.sh [--local] [--host <ssh-host>] [--skip-tests] [--restart-api]

Installs the Python modules with backups, startup checks, byte comparison,
and optional API restart.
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
python3 -m py_compile "$REPO_ROOT"/bridge/*.py

if [[ $SKIP_TESTS -eq 0 ]]; then
  echo "==> Running unit tests..."
  (cd "$REPO_ROOT" && python3 -m unittest discover -s tests)
  echo "==> Verifying Swift release build (-O -warnings-as-errors) and all 5 self-tests..."
  SWIFT_TEST_TMP="$(mktemp -d)"
  trap 'rm -rf "$SWIFT_TEST_TMP"' EXIT
  SWIFT_LIB=(
    "$REPO_ROOT/bridge/HostProfile.swift"
    "$REPO_ROOT/bridge/AXCore.swift"
    "$REPO_ROOT/bridge/SidebarNavigator.swift"
    "$REPO_ROOT/bridge/ComposerActions.swift"
    "$REPO_ROOT/bridge/ReplyExtractor.swift"
    "$REPO_ROOT/bridge/ConfirmationRules.swift"
    "$REPO_ROOT/bridge/AutomaticConfirmation.swift"
    "$REPO_ROOT/bridge/ConversationDeletion.swift"
    "$REPO_ROOT/bridge/BridgeDaemon.swift"
    "$REPO_ROOT/bridge/DiagnosticObserver.swift"
    "$REPO_ROOT/bridge/WatchHub.swift"
  )
  cp "$REPO_ROOT/bridge/GeminiDesktopBridge.swift" "$SWIFT_TEST_TMP/main.swift"
  /usr/bin/swiftc -O -warnings-as-errors "$SWIFT_TEST_TMP/main.swift" "${SWIFT_LIB[@]}" -o "$SWIFT_TEST_TMP/bridge_check" -lsqlite3
  for suite in allow attachments markdown quota sidebar; do
    cat "$REPO_ROOT/bridge/GeminiDesktopBridge.swift" "$REPO_ROOT/tests/$suite/main.swift" > "$SWIFT_TEST_TMP/main.swift"
    /usr/bin/swiftc -D BRIDGE_PARSER_TEST -warnings-as-errors "$SWIFT_TEST_TMP/main.swift" "${SWIFT_LIB[@]}" -o "$SWIFT_TEST_TMP/test_$suite" -lsqlite3
    "$SWIFT_TEST_TMP/test_$suite"
  done
  rm -rf "$SWIFT_TEST_TMP"
  trap - EXIT
fi

if [[ $DO_LOCAL -eq 1 ]]; then
  /bin/bash "$REPO_ROOT/scripts/install_python.sh"
fi

for host in ${HOSTS[@]+"${HOSTS[@]}"}; do
  echo "==> Deploying remotely to $host"
  (cd "$REPO_ROOT" && COPYFILE_DISABLE=1 tar -cf - scripts/install_python.sh bridge/*.py bridge/tasks.json) |
    ssh -o BatchMode=yes -o ConnectTimeout=10 "$host" "
    set -euo pipefail
    stage=\$(mktemp -d)
    trap 'rm -rf \"\$stage\"' EXIT
    tar -C \"\$stage\" -xf -
    /bin/bash \"\$stage/scripts/install_python.sh\" --native
    if [[ $RESTART_API -eq 1 ]]; then
      launchctl kickstart -k \"gui/\$(id -u)/local.gemini-desktop-bridge.api\"
    fi
  "
done

echo "==> Deployment complete."
