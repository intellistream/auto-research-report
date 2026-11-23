#!/usr/bin/env bash
# Start the separate public API and its outbound HTTPS tunnel.
set -euo pipefail
umask 077

service_root=/root/research-query-public
service_python="$service_root/venv/bin/python"
service_control="$service_root/venv/bin/supervisorctl"
service_config="$service_root/config/supervisord.conf"
service_credentials="$service_root/config/service.json"
tunnel_home="$service_root/tunnel-home"
tunnel_binary="$service_root/bin/cloudflared-2026.11.1"

if [[ "$(id -u)" != 0 ]]; then
    printf '%s\n' 'Run this service bootstrap as root.' >&2
    exit 1
fi

mkdir -p "$service_root/run" "$service_root/logs" "$service_root/bin" "$tunnel_home"
exec 9>"$service_root/run/bootstrap.lock"
flock -x 9

for service_user in researchquerypublic researchquerytunnel; do
    if ! id "$service_user" >/dev/null 2>&1; then
        useradd --system --user-group --no-create-home \
            --home-dir "$service_root" --shell /sbin/nologin "$service_user"
    fi
done

service_data="$("$service_python" -I -c '
import json
import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
with open(sys.argv[2], encoding="utf-8") as stream:
    configured = json.load(stream).get("RESEARCH_DATA_DIR")
if not isinstance(configured, str) or not Path(configured).is_absolute():
    raise SystemExit("Set an absolute public RESEARCH_DATA_DIR.")
data = Path(configured).resolve()
reserved = {"bin", "config", "current", "fonts", "logs", "releases", "run", "tunnel-home", "venv"}
if not data.is_relative_to(root) or data == root or data.relative_to(root).parts[0] in reserved:
    raise SystemExit("Public data must stay in a dedicated directory under the public service root.")
print(data)
' "$service_root" "$service_credentials")"

mkdir -p "$service_data"
setfacl -m u:researchquerypublic:--x /root "$service_root" "$service_root/config"
setfacl -m u:researchquerytunnel:--x /root "$service_root" "$service_root/bin"
chown -R researchquerypublic:researchquerypublic "$service_data"
chown researchquerypublic:researchquerypublic "$service_credentials"
chmod 700 "$service_data"
chmod 600 "$service_credentials"
chown researchquerytunnel:researchquerytunnel "$tunnel_home"
chmod 700 "$tunnel_home"

runuser -u researchquerypublic -- test -x "$service_python"
runuser -u researchquerypublic -- test -r "$service_root/current/scripts/run_research_server.py"
runuser -u researchquerytunnel -- test -x "$tunnel_binary"

if env -u PYTHONPATH "$service_control" -c "$service_config" pid >/dev/null 2>&1; then
    env -u PYTHONPATH "$service_control" -c "$service_config" reread >/dev/null
    env -u PYTHONPATH "$service_control" -c "$service_config" update >/dev/null
    for program in research-public-api research-public-tunnel; do
        if ! env -u PYTHONPATH "$service_control" -c "$service_config" status "$program" \
            | grep -Eq '\b(RUNNING|STARTING|BACKOFF)\b'; then
            env -u PYTHONPATH "$service_control" -c "$service_config" start "$program" >/dev/null
        fi
    done
else
    env -u PYTHONPATH "$service_python" -m supervisor.supervisord -c "$service_config" 9>&-
fi
