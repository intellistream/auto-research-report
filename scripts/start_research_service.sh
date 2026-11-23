#!/usr/bin/env bash
# Start or recover the private Coder research service on its persistent volume.
set -euo pipefail
umask 077

service_root=/root/research-query
service_python="$service_root/venv/bin/python"
service_control="$service_root/venv/bin/supervisorctl"
service_config="$service_root/config/supervisord.conf"

if [[ "$(id -u)" != 0 ]]; then
    printf '%s\n' 'Run this service bootstrap as root.' >&2
    exit 1
fi

mkdir -p "$service_root/run" "$service_root/data" "$service_root/logs"
exec 9>"$service_root/run/bootstrap.lock"
flock -x 9

if ! id researchquery >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home \
        --home-dir "$service_root/data" --shell /sbin/nologin researchquery
fi
setfacl -m u:researchquery:--x /root "$service_root" "$service_root/config"
chown -R researchquery:researchquery "$service_root/data"
chown researchquery:researchquery "$service_root/config/service.json"
chmod 700 "$service_root/data"
chmod 600 "$service_root/config/service.json"

runuser -u researchquery -- "$service_python" -I -B -c \
    'from sage.foundation import BatchFunction, MapFunction, SinkFunction; from sage.runtime import LocalEnvironment, StopSignal'
install -m 600 "$service_root/current/deploy/research/supervisord.conf" "$service_config"

if env -u PYTHONPATH "$service_control" -c "$service_config" pid >/dev/null 2>&1; then
    env -u PYTHONPATH "$service_control" -c "$service_config" reread >/dev/null
    env -u PYTHONPATH "$service_control" -c "$service_config" update >/dev/null
    if ! env -u PYTHONPATH "$service_control" -c "$service_config" status research-api \
        | grep -q 'RUNNING'; then
        env -u PYTHONPATH "$service_control" -c "$service_config" start research-api >/dev/null
    fi
else
    env -u PYTHONPATH "$service_python" -m supervisor.supervisord -c "$service_config" 9>&-
fi
