#!/bin/bash
# Starts main.py (GPS + RTK + recorder) once the phone setup is finished.
#
# Called from ~/.bashrc in place of "python3 .../main.py" (see install.sh),
# so the autostart terminal shows the setup progress and then the recorder.
#
#  - SSH logins never start the recorder (a second copy fights over GPIO).
#  - Only one terminal runs it (lock file); others just get a shell.
#  - If the setup portal service is not installed or has failed, main.py
#    starts straight away with the saved settings.

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MAIN="$(dirname "$HERE")/main.py"
STATE_DIR=/run/jetson-setup
SERVICE=jetson-setup-portal.service
LOCK=/tmp/jetson-recorder.lock

if [ -n "$SSH_CONNECTION" ]; then
    echo "[recorder] SSH session: not auto-starting main.py (run it by hand if needed)."
    exit 0
fi

exec 9>"$LOCK"
if ! flock -n 9; then
    echo "[recorder] Already started in another terminal."
    exit 0
fi

if systemctl is-enabled --quiet "$SERVICE" 2>/dev/null; then
    last=""
    while [ ! -e "$STATE_DIR/ready" ]; do
        if systemctl is-failed --quiet "$SERVICE"; then
            echo "[recorder] Setup portal failed; starting with saved settings."
            break
        fi
        msg="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("message",""))' \
               "$STATE_DIR/state.json" 2>/dev/null)"
        if [ -n "$msg" ] && [ "$msg" != "$last" ]; then
            echo "[setup] $msg"
            last="$msg"
        fi
        sleep 1
    done
    [ -e "$STATE_DIR/ready" ] && echo "[setup] $(cat "$STATE_DIR/ready")"
fi

echo "[recorder] Starting $MAIN"
exec python3 "$MAIN"
