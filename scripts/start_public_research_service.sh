#!/usr/bin/env bash
# Start the separate public API and its outbound HTTPS tunnel.
set -euo pipefail
umask 077

service_root=/root/research-query-public
service_python="$service_root/venv/bin/python"
service_control="$service_root/venv/bin/supervisorctl"
service_config="$service_root/config/supervisord.conf"
service_credentials="$service_root/config/service.json"
publisher_credentials="$service_root/config/runtime-publisher.json"
publisher_key="$service_root/config/runtime_publish_key"
publisher_known_hosts="$service_root/config/github_known_hosts"
publisher_root="$service_root/publisher"
tunnel_logs="$service_root/logs/tunnel"
tunnel_home="$service_root/tunnel-home"
tunnel_binary="$service_root/bin/cloudflared-2026.11.1"
tunnel_config="$service_root/config/tunnel.json"
publish_endpoint=true

if [[ "$(id -u)" != 0 ]]; then
    printf '%s\n' 'Run this service bootstrap as root.' >&2
    exit 1
fi

# Missing isolation support must stop startup, never select the host network.
for isolation_tool in slirp4netns nft ip mount; do
    if ! command -v "$isolation_tool" >/dev/null 2>&1; then
        printf '%s\n' 'Install slirp4netns, nftables and iproute before starting public research.' >&2
        exit 1
    fi
done
if [[ ! -e /dev/net/tun ]]; then
    mkdir -p /dev/net
    mknod -m 600 /dev/net/tun c 10 200
fi
if [[ ! -c /dev/net/tun || "$(stat -c '%t:%T' /dev/net/tun)" != a:c8 ]]; then
    printf '%s\n' 'A genuine TUN device is required for isolated networking.' >&2
    exit 1
fi

mkdir -p "$service_root/run" "$service_root/logs" "$service_root/bin" \
    "$tunnel_logs" "$tunnel_home" "$publisher_root"
exec 9>"$service_root/run/bootstrap.lock"
flock -x 9

for service_user in researchquerypublic researchquerytunnel researchquerypublisher researchquerysandbox; do
    if ! id "$service_user" >/dev/null 2>&1; then
        useradd --system --user-group --no-create-home \
            --home-dir "$service_root" --shell /sbin/nologin "$service_user"
    fi
done
setfacl -m u:researchquerysandbox:rw- /dev/net/tun
mkdir -p "$service_root/run/inner"
chown researchquerysandbox:researchquerysandbox "$service_root/run/inner"
chmod 700 "$service_root/run/inner"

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
reserved = {"backups", "bin", "config", "current", "fonts", "logs", "publisher", "releases", "run", "sandbox-root", "tunnel-home", "venv"}
if not data.is_relative_to(root) or data == root or data.relative_to(root).parts[0] in reserved:
    raise SystemExit("Public data must stay in a dedicated directory under the public service root.")
print(data)
' "$service_root" "$service_credentials")"

mkdir -p "$service_data"
setfacl -m u:researchquerypublic:--x /root "$service_root" "$service_root/config"
setfacl -m u:researchquerytunnel:--x /root "$service_root" "$service_root/bin" "$service_root/config"
setfacl -m u:researchquerypublisher:--x /root "$service_root" "$service_root/config" \
    "$service_root/logs" "$tunnel_logs"
setfacl -d -m u:researchquerypublisher:r-- "$tunnel_logs"
setfacl -m u:researchquerysandbox:--x "$service_root/config"
setfacl -m u:researchquerysandbox:rwx "$service_root/logs" "$tunnel_logs"
for tunnel_log in "$tunnel_logs"/tunnel.*.log*; do
    if [[ -f "$tunnel_log" ]]; then
        setfacl -m u:researchquerypublisher:r-- "$tunnel_log"
        setfacl -m u:researchquerysandbox:rw- "$tunnel_log"
    fi
done
for service_log in "$service_root/logs"/api.*.log* "$service_root/logs"/publisher.*.log*; do
    if [[ -f "$service_log" ]]; then
        setfacl -m u:researchquerysandbox:rw- "$service_log"
    fi
done
chown -R researchquerypublic:researchquerypublic "$service_data"
chown researchquerypublic:researchquerypublic "$service_credentials"
chmod 700 "$service_data"
chmod 600 "$service_credentials"
chown researchquerytunnel:researchquerytunnel "$tunnel_home"
chmod 700 "$tunnel_home"
chown -R researchquerypublisher:researchquerypublisher "$publisher_root"
chmod 700 "$publisher_root"

runuser -u researchquerytunnel -- test -x "$service_python"
runuser -u researchquerytunnel -- test -r "$service_root/current/scripts/run_research_tunnel.py"
if [[ -e "$tunnel_config" || -L "$tunnel_config" ]]; then
    if [[ ! -f "$tunnel_config" || -L "$tunnel_config" ]]; then
        printf '%s\n' 'Tunnel configuration must be a regular non-symlink file.' >&2
        exit 1
    fi
    chown root:root "$tunnel_config"
    chmod 644 "$tunnel_config"
    # Validate schema and containment before changing the secret's ownership.
    # This metadata-only step deliberately permits permissions to be repaired.
    tunnel_summary="$("$service_python" -I - "$service_root" "$tunnel_config" <<'PY'
import runpy
import sys
from pathlib import Path

helper = runpy.run_path(str(Path(sys.argv[1]) / "current/scripts/run_research_tunnel.py"))
try:
    config = helper["read_config"](Path(sys.argv[2]))
    if config.mode == "named":
        helper["validate_token_file"](config.token_file, Path(sys.argv[2]).parent, private=False)
except (OSError, ValueError):
    raise SystemExit("Invalid tunnel configuration or token file.") from None
print(config.mode)
print(str(config.publish_endpoint).lower())
print(config.token_file or "")
PY
)"
    mapfile -t tunnel_fields <<< "$tunnel_summary"
    publish_endpoint="${tunnel_fields[1]}"
    if [[ "${tunnel_fields[0]}" == named ]]; then
        token_file="${tunnel_fields[2]}"
        if [[ ! -f "$token_file" || -L "$token_file" || "$token_file" != "$service_root/config/"* ]]; then
            printf '%s\n' 'Tunnel token must be a regular file inside the service config directory.' >&2
            exit 1
        fi
        chown researchquerytunnel:researchquerytunnel "$token_file"
        chmod 600 "$token_file"
    fi
    "$service_python" -I "$service_root/current/scripts/run_research_tunnel.py" \
        --config "$tunnel_config" --validate >/dev/null
    runuser -u researchquerytunnel -- "$service_python" -I \
        "$service_root/current/scripts/run_research_tunnel.py" --config "$tunnel_config" --validate >/dev/null
fi

if [[ "$publish_endpoint" == true ]]; then
    for publisher_file in "$publisher_credentials" "$publisher_key" "$publisher_known_hosts"; do
        if [[ ! -f "$publisher_file" || -L "$publisher_file" ]]; then
            printf '%s\n' 'Provision the dedicated runtime publisher configuration, key and known hosts.' >&2
            exit 1
        fi
        chown researchquerypublisher:researchquerypublisher "$publisher_file"
        chmod 600 "$publisher_file"
        runuser -u researchquerypublisher -- test -r "$publisher_file"
    done
    runuser -u researchquerypublisher -- test -x "$service_python"
    runuser -u researchquerypublisher -- test -r "$service_root/current/scripts/publish_research_endpoint.py"
fi

runuser -u researchquerypublic -- test -x "$service_python"
runuser -u researchquerypublic -- test -r "$service_root/current/scripts/run_research_server.py"
runuser -u researchquerypublic -- "$service_python" -I -B -c \
    'from sage.foundation import BatchFunction, MapFunction, SinkFunction; from sage.runtime import LocalEnvironment, StopSignal'
runuser -u researchquerytunnel -- test -x "$tunnel_binary"

install -m 600 "$service_root/current/deploy/research/public-supervisord.conf" "$service_config"
install -m 600 "$service_root/current/deploy/research/public-inner-supervisord.conf" \
    "$service_root/config/inner-supervisord.conf"
if [[ "$publish_endpoint" == false ]]; then
    "$service_python" -I - "$service_root/config/inner-supervisord.conf" <<'PY'
import configparser
import sys

config = configparser.ConfigParser(interpolation=None)
config.read(sys.argv[1])
publisher = config["program:research-public-endpoint-publisher"]
publisher["autostart"] = "false"
publisher["autorestart"] = "false"
with open(sys.argv[1], "w", encoding="utf-8", newline="\n") as stream:
    config.write(stream)
PY
fi
chown researchquerysandbox:researchquerysandbox "$service_root/config/inner-supervisord.conf"

if env -u PYTHONPATH "$service_control" -c "$service_config" pid >/dev/null 2>&1; then
    env -u PYTHONPATH "$service_control" -c "$service_config" reread >/dev/null
    env -u PYTHONPATH "$service_control" -c "$service_config" update >/dev/null
    for program in research-public-isolated; do
        if ! env -u PYTHONPATH "$service_control" -c "$service_config" status "$program" \
            | grep -Eq '\b(RUNNING|STARTING|BACKOFF)\b'; then
            env -u PYTHONPATH "$service_control" -c "$service_config" start "$program" >/dev/null
        fi
    done
else
    env -u PYTHONPATH "$service_python" -m supervisor.supervisord -c "$service_config" 9>&-
fi
