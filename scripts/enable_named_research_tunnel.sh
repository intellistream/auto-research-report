#!/usr/bin/env bash
# Add the fixed public tunnel while keeping the current API and Quick Tunnel running.
set -euo pipefail
umask 077

service_root=/root/research-query-public
service_python="$service_root/venv/bin/python"
service_control="$service_root/venv/bin/supervisorctl"
service_config="$service_root/config/supervisord.conf"
named_template="$service_root/current/deploy/research/public-named-supervisord.conf"
tunnel_token="$service_root/config/cloudflared-token"

if [[ "$(id -u)" != 0 ]]; then
    printf '%s\n' 'Run this deployment step as root.' >&2
    exit 1
fi

exec 9>"$service_root/run/bootstrap.lock"
flock -x 9

api_uid="$(id -u researchquerypublic)"
tunnel_uid="$(id -u researchquerytunnel)"
if [[ ! -f "$tunnel_token" || -L "$tunnel_token" || ! -s "$tunnel_token" \
    || "$(stat -c %a -- "$tunnel_token")" != 600 \
    || "$(stat -c %u -- "$tunnel_token")" != "$tunnel_uid" ]]; then
    printf '%s\n' 'Provision a nonempty 0600 cloudflared-token owned by researchquerytunnel.' >&2
    exit 1
fi
if [[ ! -f "$service_config" || -L "$service_config" \
    || "$(stat -c %a -- "$service_config")" != 600 \
    || "$(stat -c %u -- "$service_config")" != 0 \
    || "$(stat -c %a -- "$service_root/config/service.json")" != 600 \
    || "$(stat -c %u -- "$service_root/config/service.json")" != "$api_uid" ]]; then
    printf '%s\n' 'Keep the existing Supervisor and API configuration ownership and 0600 permissions.' >&2
    exit 1
fi

setfacl -m u:researchquerytunnel:--x /root "$service_root" "$service_root/config"
runuser -u researchquerytunnel -- test -r "$tunnel_token"
runuser -u researchquerytunnel -- test -x "$service_root/bin/cloudflared-2026.11.1"
env -u PYTHONPATH "$service_control" -c "$service_config" pid >/dev/null

"$service_python" -I -c '
import configparser
import sys

current, named = configparser.RawConfigParser(), configparser.RawConfigParser()
current.read(sys.argv[1])
named.read(sys.argv[2])
fixed = "program:research-public-fixed-tunnel"
if fixed not in named or current.defaults() != named.defaults():
    raise SystemExit("Named tunnel template is incomplete.")
for section in current.sections():
    if section != fixed and (section not in named or dict(current[section]) != dict(named[section])):
        raise SystemExit("Preserve all existing Supervisor sections when adding the named tunnel.")
if set(named.sections()) - set(current.sections()) - {fixed}:
    raise SystemExit("Named tunnel template contains an unexpected additional section.")
' "$service_config" "$named_template"

pending_config="$service_config.named-pending"
trap 'rm -f -- "$pending_config"' EXIT
install -o root -g root -m 600 -- "$named_template" "$pending_config"
mv -f -- "$pending_config" "$service_config"
env -u PYTHONPATH "$service_control" -c "$service_config" reread
env -u PYTHONPATH "$service_control" -c "$service_config" update research-public-fixed-tunnel
env -u PYTHONPATH "$service_control" -c "$service_config" status \
    research-public-api research-public-tunnel research-public-fixed-tunnel
