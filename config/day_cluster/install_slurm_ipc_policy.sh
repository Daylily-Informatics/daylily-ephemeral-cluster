#!/usr/bin/env bash
# Slurm jobs are not login sessions. Keep their IPC alive across SSH logout.
set -euo pipefail
[[ "$(id -u)" == 0 ]] || { echo "IPC policy installation requires root" >&2; exit 1; }
exec 9>/run/lock/daylily-slurm-ipc-policy.lock
flock -w 30 9
systemctl is-active --quiet systemd-logind.service
before_pid="$(systemctl show --property MainPID --value systemd-logind.service)"
[[ "$before_pid" =~ ^[1-9][0-9]*$ ]]
install -d -m 0755 /etc/systemd/logind.conf.d
policy=/etc/systemd/logind.conf.d/90-daylily-slurm-ipc.conf
# Fast path for the Slurm prolog: no rewrite or reload on compliant nodes.
if [[ -f "$policy" ]] && grep -qx 'RemoveIPC=no' "$policy" && \
   [[ "$(busctl get-property org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager RemoveIPC)" == "b false" ]]; then
    printf 'host=%s RemoveIPC=false logind_pid=%s unchanged=true already_compliant=true\n' "$(hostname)" "$before_pid"
    exit 0
fi
staged="$(mktemp /etc/systemd/logind.conf.d/.daylily-slurm-ipc.XXXXXX)"
trap 'rm -f -- "$staged"' EXIT
printf '%s\n' '[Login]' '# Slurm jobs outlive SSH sessions; preserve their IPC on logout.' 'RemoveIPC=no' > "$staged"
chmod 0644 "$staged"
chown root:root "$staged"
mv -f -- "$staged" "$policy"
# Ubuntu systemd 249 supports SIGHUP reload, but has no ExecReload directive.
# Do not restart logind or disturb existing sessions, Slurm, or running jobs.
systemctl kill --kill-who=main --signal=HUP systemd-logind.service
for attempt in 1 2 3 4 5; do
    effective="$(busctl get-property org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager RemoveIPC)"
    [[ "$effective" == "b false" ]] && break
    sleep 1
done
[[ "$effective" == "b false" ]] || { echo "RemoveIPC=no did not become effective" >&2; exit 1; }
after_pid="$(systemctl show --property MainPID --value systemd-logind.service)"
[[ "$before_pid" == "$after_pid" ]] || { echo "logind PID changed unexpectedly" >&2; exit 1; }
systemctl is-active --quiet systemd-logind.service
printf 'host=%s RemoveIPC=false logind_pid=%s unchanged=true\n' "$(hostname)" "$after_pid"

