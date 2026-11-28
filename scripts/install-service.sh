#!/bin/zsh
# ABOUTME: Installs (or reinstalls) the Swarm control plane as a per-user launchd service so it
# ABOUTME: runs 24/7, starts at login, and restarts if it crashes. Builds the web UI first.
set -euo pipefail

LABEL="dev.swarm.control-plane"
REPO_DIR="${0:A:h:h}"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG_DIR="$HOME/swarm-data/logs"
# Settings such as SWARM_ALLOWED_TAILSCALE_LOGINS and SWARM_ALERT_TARGET live in
# ~/swarm-data/.env (read by the server), so reinstalling never resets them.
# Agents and merge checks must see the same tools you get in a terminal. Some harnesses run
# commands in a login shell (your profile's PATH) and others inherit this PATH, so use the login
# shell's PATH here too; otherwise two agents can disagree on, say, which node runs the tests.
LOGIN_PATH="$(zsh -lc 'print -r -- $PATH' 2>/dev/null || echo /opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin)"

APP="$HOME/Applications/Swarm Agents.app"
LAUNCHER="$APP/Contents/MacOS/swarm"

mkdir -p "$LOG_DIR" "$HOME/Library/LaunchAgents"
(cd "$REPO_DIR/web" && npm run build >/dev/null)

# Swarm Agents.app is what launchd runs, so macOS privacy grants (Full Disk Access, Accessibility, Screen
# Recording, Automation) are made to it once and cover every agent. Its binary is ad-hoc signed and
# grants are tied to its exact hash, so it is rebuilt only when its source changes.
SOURCE_HASH="$(cat "$REPO_DIR/macos/launcher.c" "$REPO_DIR/macos/Info.plist" | shasum -a 256 | cut -d' ' -f1)"
if [[ "$(cat "$APP/Contents/Resources/source.sha256" 2>/dev/null)" != "$SOURCE_HASH" ]]; then
  echo "Building $APP (macOS will ask for its permissions again after a rebuild)"
  mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
  cp "$REPO_DIR/macos/Info.plist" "$APP/Contents/Info.plist"
  clang -O2 -Wall -framework IOKit -framework CoreFoundation "$REPO_DIR/macos/launcher.c" -o "$LAUNCHER"
  codesign --force --sign - --identifier dev.swarm.control-plane "$APP"
  echo "$SOURCE_HASH" > "$APP/Contents/Resources/source.sha256"
fi

cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>WorkingDirectory</key><string>$REPO_DIR/server</string>
  <key>ProgramArguments</key>
  <array>
    <string>$LAUNCHER</string>
    <string>$REPO_DIR/server/.venv/bin/python</string>
    <string>-m</string><string>swarm.serve</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$HOME/.local/bin:$HOME/.opencode/bin:$HOME/.grok/bin:$HOME/.cargo/bin:$LOGIN_PATH</string>
    <key>HOME</key><string>$HOME</string>
  </dict>
  <!-- Shows as "Swarm Agents" in System Settings > General > Login Items & Extensions. -->
  <key>AssociatedBundleIdentifiers</key><string>dev.swarm.control-plane</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <!-- Time to stop agent processes cleanly before launchd force-kills the service. -->
  <key>ExitTimeOut</key><integer>30</integer>
  <key>StandardOutPath</key><string>$LOG_DIR/control-plane.log</string>
  <key>StandardErrorPath</key><string>$LOG_DIR/control-plane.log</string>
</dict>
</plist>
PLIST

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
for attempt in {1..40}; do
  launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || break
  sleep 1
done
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Installed $LABEL on http://127.0.0.1:8710 (logs: $LOG_DIR/control-plane.log)"
