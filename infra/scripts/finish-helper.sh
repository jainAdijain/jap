#!/usr/bin/env bash
# The JAP helper on this Mac (PRD 1.42, A7), kept running by launchd.
#
#   infra/scripts/finish-helper.sh install   (re)install and start it; it starts again at login
#   infra/scripts/finish-helper.sh remove    stop it and remove it
#   infra/scripts/finish-helper.sh status    whether it runs, and its last lines
#
# Started by make ENV=live finish-helper / finish-helper-off / finish-helper-status. The job
# runs `make ENV=<env> finish-watch`, which keeps one pipe open to the app container and
# opens a job's filled form in a visible browser as soon as Finish now is pressed in its
# panel, on this Mac or from the phone. launchd starts it at login and again whenever it
# stops (KeepAlive). Like agent/schedule.sh, a DOCKER_HOST set when installing is written
# into the plist, so the helper reaches live on its VM, and the command runs in a login
# shell so uv is on the same PATH as in Terminal.
set -u
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
ACTION="${1:-status}"
ENV_NAME="${ENV:-live}"
DATA="${JAP_DATA_HOST_DIR:-data}"
case "$DATA" in /*) ;; *) DATA="$ROOT/$DATA" ;; esac
AGENTS="$HOME/Library/LaunchAgents"
DOMAIN="gui/$(id -u)"
LABEL="com.jap.$ENV_NAME.finish-helper"
PLIST="$AGENTS/$LABEL.plist"
LOG="$DATA/finish-helper.log"

if [ "$(uname -s)" != Darwin ]; then
	echo "finish-helper uses launchd and works on macOS only. Elsewhere, keep"
	echo "  make ENV=$ENV_NAME finish-watch"
	echo "running in a terminal on the machine with the screen."
	exit 1
fi

install() {
	command -v uv >/dev/null || { echo "The helper needs uv on the Mac: brew install uv"; return 1; }
	local envvars=""
	if [ -n "${DOCKER_HOST:-}" ]; then
		envvars=$(printf '\n\t<key>EnvironmentVariables</key>\n\t<dict><key>DOCKER_HOST</key><string>%s</string></dict>' "$DOCKER_HOST")
	fi
	mkdir -p "$AGENTS" "$DATA"
	cat >"$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key><string>$LABEL</string>
	<key>ProgramArguments</key>
	<array>
		<string>/bin/zsh</string><string>-lc</string>
		<string>cd '$ROOT' &amp;&amp; exec make ENV=$ENV_NAME finish-watch</string>
	</array>
	<key>RunAtLoad</key><true/>
	<key>KeepAlive</key><true/>
	<key>ThrottleInterval</key><integer>30</integer>
	<key>ProcessType</key><string>Interactive</string>$envvars
	<key>StandardOutPath</key><string>$LOG</string>
	<key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
PLIST
	launchctl bootout "$DOMAIN" "$PLIST" 2>/dev/null
	launchctl bootstrap "$DOMAIN" "$PLIST" &&
		echo "JAP helper on: Finish now opens the form on this Mac. It starts again at login ($LABEL)."
}

remove() {
	launchctl bootout "$DOMAIN" "$PLIST" 2>/dev/null
	rm -f "$PLIST"
	echo "JAP helper off. Finish now waits until it is on again; make finish still works."
}

status() {
	if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
		echo "JAP helper: on ($LABEL)"
	else
		echo "JAP helper: off. Turn it on with: make ENV=$ENV_NAME finish-helper"
	fi
	[ -f "$LOG" ] && tail -3 "$LOG" | sed 's/^/  /'
	return 0
}

case "$ACTION" in
install) install ;;
remove) remove ;;
status) status ;;
*)
	echo "usage: infra/scripts/finish-helper.sh install|remove|status"
	exit 2
	;;
esac
