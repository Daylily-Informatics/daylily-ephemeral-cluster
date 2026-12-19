#!/bin/bash
set -Eeuo pipefail
region="${1:?region required}"
boot_s3_uri="${2:?explicit bootstrap source required}"
source_kind="${3:?source kind s3 or local required}"
release_identity="${4:-$boot_s3_uri}"
source /etc/parallelcluster/cfnconfig
role="${cfn_node_type:?node role required}"
cluster="${stack_name:?ParallelCluster stack_name required}"
case "$role" in HeadNode|ComputeFleet) ;; *) echo "Unsupported role: $role" >&2; exit 1;; esac
disabled_receipt=/etc/daylily/fsx-node-health.disabled.json
if [[ "$source_kind" == local ]]; then
  test -n "${4:-}" || { echo "Exact tagged release identity required" >&2; exit 1; }
  # Headnode configuration must retain the explicit bootstrap disable decision.
  if [[ -f "$disabled_receipt" ]]; then
    python3 - "$disabled_receipt" "$role" "$cluster" <<'PY'
import json, pathlib, sys
path, role, cluster = sys.argv[1:]
receipt = json.loads(pathlib.Path(path).read_text())
if (receipt['schema'] != 'dyec.fsx.node_health.installation.v1'
        or receipt['mode'] != 'disabled'
        or receipt['role'] != role or receipt['cluster'] != cluster):
    raise SystemExit('FSx health disable receipt does not match this node role and cluster')
PY
    echo "FSx node health disabled by bootstrap policy; skipping installation"
    exit 0
  fi
fi
health_tmp="$(mktemp -d /tmp/dyec-fsx-health.XXXXXX)"
trap 'rm -rf "$health_tmp"' EXIT
case "$source_kind" in
  s3)
    aws s3 cp "${boot_s3_uri%/}/fsx_node_health_policy.json" "$health_tmp/policy.json" --region "$region" --only-show-errors
    ;;
  local)
    cp "$boot_s3_uri/fsx_node_health_policy.json" "$health_tmp/policy.json"
    ;;
  *) echo "Unsupported explicit source kind: $source_kind" >&2; exit 1;;
esac
policy_mode="$(python3 - "$health_tmp/policy.json" "$role" "$cluster" "$source_kind" <<'PY'
import json, pathlib, sys
path, role, cluster, source_kind = sys.argv[1:]
policy = json.loads(pathlib.Path(path).read_text())
if policy['schema'] != 'dyec.fsx.node_health.v1':
    raise SystemExit('invalid FSx health policy schema')
mode = policy['mode']
config = pathlib.Path('/etc/daylily/fsx-node-health.json')
if source_kind == 'local' and config.exists():
    current = json.loads(config.read_text())
    if current['role'] != role or current['cluster'] != cluster:
        raise SystemExit('existing health installation identity differs; explicit rollout required')
    mode = current['mode']
if mode not in ('disabled', 'observe', 'recover'):
    raise SystemExit('invalid FSx health policy mode')
print(mode)
PY
)"
if [[ "$policy_mode" == disabled ]]; then
  # Python 3.6 on AlmaLinux 8 can record policy without probing Lustre or IMDS.
  python3 - "$health_tmp/disabled.json" "$role" "$cluster" "$release_identity" <<'PY'
import json, pathlib, sys
path, role, cluster, release = sys.argv[1:]
pathlib.Path(path).write_text(json.dumps({
    'schema': 'dyec.fsx.node_health.installation.v1', 'mode': 'disabled',
    'role': role, 'cluster': cluster, 'boot_config_uri': release,
}, indent=2) + '\n')
PY
  install -d -m 0755 /etc/daylily
  install -m 0600 "$health_tmp/disabled.json" "$disabled_receipt"
  echo "FSx node health disabled by policy; skipping observer, probes and systemd installation"
  exit 0
fi
install -d -m 0755 /etc/daylily
install -d -m 0700 /var/lib/daylily/fsx-node-health /var/lib/daylily/fsx-node-health/events
exec 8>/var/lib/daylily/fsx-node-health/service.lock
flock -w 65 8
case "$source_kind" in
  s3) aws s3 cp "${boot_s3_uri%/}/fsx_node_health.py" "$health_tmp/health.py" --region "$region" --only-show-errors ;;
  local) cp "$boot_s3_uri/fsx_node_health.py" "$health_tmp/health.py" ;;
esac
install -m 0755 "$health_tmp/health.py" /usr/local/sbin/dyec-fsx-node-health
# Local identity is frozen at this instance's bootstrap, never inferred from FSx paths.
python3 - "$health_tmp/policy.json" "$role" "$cluster" "$release_identity" <<'PY'
import json, pathlib, subprocess, sys, urllib.request
policy, role, cluster, release_uri = sys.argv[1:]
p = json.loads(pathlib.Path(policy).read_text())
req = urllib.request.Request('http://169.254.169.254/latest/api/token', method='PUT', headers={'X-aws-ec2-metadata-token-ttl-seconds':'60'})
token = urllib.request.urlopen(req, timeout=3).read().decode()
def metadata(name):
    req = urllib.request.Request('http://169.254.169.254/latest/meta-data/'+name, headers={'X-aws-ec2-metadata-token':token})
    return urllib.request.urlopen(req, timeout=3).read().decode()
mounts = json.loads(subprocess.check_output(['findmnt','-J','-M','/fsx','-o','SOURCE,FSTYPE'], universal_newlines=True))['filesystems']
if len(mounts) != 1 or mounts[0]['fstype'] != 'lustre':
    raise SystemExit('exact /fsx Lustre mount required for health bootstrap')
p.update(role=role, cluster=cluster, instance_id=metadata('instance-id'), private_ip=metadata('local-ipv4'),
         mount_name=mounts[0]['source'].rsplit(':/',1)[1], boot_config_uri=release_uri)
config = pathlib.Path('/etc/daylily/fsx-node-health.json')
if config.exists():
    old = json.loads(config.read_text())
    if any(old[k] != p[k] for k in ('role','cluster','instance_id','mount_name')):
        raise SystemExit('existing health installation identity differs; explicit rollout required')
    p['mode'] = old['mode']
    p['recovery_authorization'] = old['recovery_authorization']
config.write_text(json.dumps(p, indent=2)+'\n'); config.chmod(0o600)
base = pathlib.Path('/var/lib/daylily/fsx-node-health')
for name, value in [('state.json',{'nodes':{},'last_replacement_at':0}),
                    ('status.json',{'status':'NOT_YET_OBSERVED'})]:
    path = base/name
    if not path.exists():
        path.write_text(json.dumps(value)+'\n'); path.chmod(0o600)
PY
if [[ "$role" == HeadNode ]]; then
  # ParallelCluster shares /opt/slurm over its trusted NFS network. The headnode
  # stores this path on EBS. Ordinary workflow users cannot replace snapshots.
  install -d -m 0700 /opt/slurm/var/dyec-fsx-health /opt/slurm/var/dyec-fsx-health/inbox
  action=evaluate
else
  action=probe
fi
cat > /etc/systemd/system/dyec-fsx-node-health.service <<UNIT
[Unit]
Description=DYEC FSx node health ${action}
After=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/dyec-fsx-node-health ${action}
TimeoutStartSec=60
Nice=10
UMask=0077
UNIT
if [[ "$role" == ComputeFleet ]]; then
  cat >> /etc/systemd/system/dyec-fsx-node-health.service <<'UNIT'
ExecStartPost=/usr/bin/systemctl --no-block start dyec-fsx-health-publish.service
UNIT
  cat > /etc/systemd/system/dyec-fsx-health-publish.service <<'UNIT'
[Unit]
Description=Publish DYEC local FSx observation to headnode EBS via ParallelCluster NFS
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/dyec-fsx-node-health publish
TimeoutStartSec=30
UMask=0077
UNIT
fi
cat > /etc/systemd/system/dyec-fsx-node-health.timer <<'UNIT'
[Unit]
Description=DYEC native five-minute FSx health policy
[Timer]
OnBootSec=5min
OnUnitActiveSec=5min
AccuracySec=1s
[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now dyec-fsx-node-health.timer
