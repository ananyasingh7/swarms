#!/bin/zsh
# ABOUTME: Stops and removes the Swarm launchd service. Data in ~/swarm-data is kept.
set -euo pipefail
LABEL="dev.swarm.control-plane"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
echo "Removed $LABEL"
