#!/bin/bash
# Install systemd oneshot + timer for Splunk Frozen Retention Policy v2.1.0 (Python)

set -euo pipefail

SERVICE_PATH="/etc/systemd/system/Splunk_Frozen_Policy.service"
TIMER_PATH="/etc/systemd/system/Splunk_Frozen_Policy.timer"
SCRIPT_PATH="${SCRIPT_PATH:-/root/scripts/splunk_frozen_retention_policy.py}"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3)}"

if [[ ! -f "$SCRIPT_PATH" ]]; then
    echo "Error: retention script not found: $SCRIPT_PATH" >&2
    exit 1
fi
if [[ -z "$PYTHON_BIN" ]]; then
    echo "Error: python3 not found" >&2
    exit 1
fi

cat >"$SERVICE_PATH" <<EOF
[Unit]
Description=Splunk Frozen Policy Service
After=network.target local-fs.target remote-fs.target

[Service]
# simple (not oneshot): systemctl status shows "active (running)" while a run
# is in progress, then "inactive (dead)" with status=0/SUCCESS when it is done.
# Do NOT add RemainAfterExit=yes: the unit would stay active and the timer
# would never start it again.
Type=simple
ExecStart=$PYTHON_BIN $SCRIPT_PATH
User=root
# A run on petabytes can take hours: never kill it for "start timeout"
# (DefaultTimeoutStartSec / a oneshot start job would terminate it).
TimeoutStartSec=infinity
RuntimeMaxSec=infinity
TimeoutStopSec=120
# Keep the run light on a busy indexer / storage host, but do NOT use
# IOSchedulingClass=idle: on a SIEM disk that is never idle it starves the
# run completely (it only gets I/O when nobody else wants any).
Nice=10
CPUSchedulingPolicy=batch
IOSchedulingClass=best-effort
IOSchedulingPriority=7
StandardOutput=journal
StandardError=journal
EOF

cat >"$TIMER_PATH" <<EOF
[Unit]
Description=Run Splunk Frozen Policy Service every 24 hours

[Timer]
OnBootSec=5min
OnUnitActiveSec=24h
Unit=Splunk_Frozen_Policy.service
Persistent=true

[Install]
WantedBy=timers.target
EOF

chmod 750 "$SCRIPT_PATH"

systemctl daemon-reload
systemctl disable Splunk_Frozen_Policy.service 2>/dev/null || true
systemctl enable Splunk_Frozen_Policy.timer
systemctl start Splunk_Frozen_Policy.timer

echo "Timer created and started successfully (simple service, timer-only enable)."
echo "Check status with: systemctl status Splunk_Frozen_Policy.timer"
