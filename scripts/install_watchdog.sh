#!/bin/bash
set -euo pipefail

label="local.gemini-desktop-bridge.watchdog"
plist="$HOME/Library/LaunchAgents/$label.plist"
script_path="$HOME/Library/Application Support/Gemini Desktop Bridge/gemini_watchdog.py"
log_err="$HOME/Library/Logs/gemini-desktop-bridge.watchdog.stderr.log"

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"

cat > "$plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>$label</string>
	<key>ProgramArguments</key>
	<array>
		<string>/usr/bin/python3</string>
		<string>$script_path</string>
	</array>
	<key>StartInterval</key>
	<integer>60</integer>
	<key>RunAtLoad</key>
	<true/>
	<key>StandardErrorPath</key>
	<string>$log_err</string>
</dict>
</plist>
EOF

uid="$(id -u)"
launchctl bootout "gui/$uid/$label" >/dev/null 2>&1 || true
launchctl bootstrap "gui/$uid" "$plist"
launchctl enable "gui/$uid/$label" >/dev/null 2>&1 || true
printf 'Installed and loaded %s (%s)\n' "$label" "$plist"
