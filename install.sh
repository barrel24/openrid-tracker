#!/usr/bin/env bash
set -euo pipefail
[[ $EUID == 0 ]] || { echo 'Run with sudo'; exit 1; }
cd "$(dirname "$0")"
[[ -r /etc/debian_version && -d /run/systemd/system ]] || { echo 'A Debian-based system running systemd is required'; exit 1; }
for path in /etc/openrid-tracker.env /opt/openrid-tracker /etc/systemd/system/openrid-tracker.service /var/lib/openrid-tracker; do
    [[ ! -e $path && ! -L $path ]] || { printf 'Existing path %s; refusing overwrite\n' "$path"; exit 1; }
done
serial=${1:-/dev/ttyUSB0}
[[ $# -le 1 && $serial =~ ^/dev/[A-Za-z0-9._:/-]+$ ]] || { echo 'Usage: sudo bash install.sh [/dev/serial/by-id/DEVICE]'; exit 1; }
if [[ ! -c $serial ]]; then
    printf 'Serial device %s is currently unavailable. The receiver will retry.\n' "$serial"
fi
apt-get update
apt-get install -y python3 python3-venv ca-certificates curl tzdata
python3 -c 'import platform,sys; sys.exit(not ((3,11) <= sys.version_info[:2] <= (3,14) and platform.machine() in ("x86_64","aarch64")))' ||
    { echo 'OpenRID requires CPython 3.11–3.14 on 64-bit x86 or ARM Linux.'; exit 1; }
if getent passwd openrid >/dev/null || getent group openrid >/dev/null; then
    echo 'Existing openrid account or group. Verify it before attempting a repair.'
    exit 1
fi
useradd --system --user-group --no-create-home --shell /usr/sbin/nologin openrid
usermod -aG dialout openrid
install -d -m 0755 /opt/openrid-tracker
install -d -o openrid -g openrid -m 0700 /var/lib/openrid-tracker
cp main.py aircraft_register.py session_security.py requirements.txt /opt/openrid-tracker/
cp -r static /opt/openrid-tracker/
python3 -m venv /opt/openrid-tracker/venv
/opt/openrid-tracker/venv/bin/pip --isolated install --require-hashes --only-binary=:all: -r requirements.txt
umask 077
python3 - "$serial" <<'PYENV'
import secrets
import sys
from pathlib import Path
p=Path('/etc/openrid-tracker.env')
with p.open('x') as env:
    env.write(f'DRONE_DB=/var/lib/openrid-tracker/tracker.sqlite3\nDRONE_SERIAL_DEVICE={sys.argv[1]}\n'
              f'DRONE_TIMEZONE=UTC\nDRONE_SESSION_SECRET={secrets.token_hex(32)}\n'
              f'DRONE_ADMIN_PASSWORD={secrets.token_urlsafe(24)}\n')
PYENV
umask 022
cat > /etc/systemd/system/openrid-tracker.service <<'UNIT'
[Unit]
Description=OpenRID Tracker
After=network.target
[Service]
User=openrid
Group=openrid
SupplementaryGroups=dialout
EnvironmentFile=/etc/openrid-tracker.env
WorkingDirectory=/opt/openrid-tracker
ExecStart=/opt/openrid-tracker/venv/bin/uvicorn main:app --host 127.0.0.1 --port 8080 --no-proxy-headers
Restart=on-failure
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/openrid-tracker
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now openrid-tracker
for ((attempt=0; attempt<20; attempt++)); do
    if curl --max-time 2 --fail --silent http://127.0.0.1:8080/health >/dev/null; then
        printf 'Open http://127.0.0.1:8080 on the server. For remote access use an SSH local forward.\n'
        printf 'View the initial dashboard password with sudo grep DRONE_ADMIN_PASSWORD /etc/openrid-tracker.env\n'
        exit 0
    fi
    sleep 1
done
systemctl status openrid-tracker --no-pager >&2 || true
echo 'Service did not pass the health check. Installation files were retained for diagnosis.' >&2
exit 1
