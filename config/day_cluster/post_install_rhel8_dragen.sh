#!/bin/bash

# RHEL8/DRAGEN variant of the production Daylily ParallelCluster node
# configuration script. Runs as a ParallelCluster OnNodeConfigured action.

. "/etc/parallelcluster/cfnconfig"

set -Eeuo pipefail
shopt -s nullglob

export HOME="${HOME:-/root}"

timestamp="$(date +"%Y%m%d_%H%M%S")"
node_type="${cfn_node_type:-unknown}"
slurm_partition="${cfn_scheduler_queue_name:-${cfn_queue_name:-}}"
compute_resource="${cfn_scheduler_compute_resource_name:-${cfn_compute_resource_name:-}}"
node_type_slug="$(echo "${node_type}" | tr '[:upper:]' '[:lower:]')"
local_log_dir="/var/log/daylily"
local_log_fn="${local_log_dir}/$(hostname)_${node_type_slug}_${timestamp}_rhel8_dragen_configure.log"
mkdir -p "${local_log_dir}"
exec > >(tee -a "${local_log_fn}") 2>&1
trap 'rc=$?; echo "[$(date +%Y%m%d_%H%M%S)] ERROR rc=${rc} line=${LINENO}: ${BASH_COMMAND}"; exit ${rc}' ERR

touch "/tmp/$(hostname).dragen_configureBEGIN"

region="${1:?region argument is required}"
boot_s3_uri="${2:?cluster boot-config S3 URI is required}"
boot_s3_uri="${boot_s3_uri%/}"
spot_price_warn_threshold="${3:?spot price warn threshold argument is required}"
storage_mode="${4:?storage mode argument is required; use fsx or nofsx}"
# Four-argument RHEL8 templates predate the mixed CPU/FPGA topology.
# Their head skipped FPGA validation and every compute node required DRAGEN.
node_role="${5-dragen}"
if (( $# >= 6 )); then
  if (( $# != 6 )) || [[ "$6" != mirror-v1 || "${storage_mode}" != fsx ]]; then
    echo "ERROR: unsupported analysis-results hook generation or argument count" >&2
    exit 64
  fi
  results_generation=mirror-v1
else
  results_generation=""
fi
case "${storage_mode}" in
  fsx|nofsx) ;;
  *)
    echo "ERROR: unsupported DRAGEN node configuration storage mode: ${storage_mode}" >&2
    echo "Expected third arg to be exactly 'fsx' or 'nofsx'." >&2
    exit 64
    ;;
esac
python3 - "${spot_price_warn_threshold}" <<'PY'
import sys

try:
    value = float(sys.argv[1])
except ValueError as exc:
    raise SystemExit(f"spot price warn threshold must be numeric: {sys.argv[1]!r}") from exc
if value <= 0:
    raise SystemExit(f"spot price warn threshold must be > 0: {value}")
PY

references_root="/fsx/references"
runtime_assets_root="${references_root}/runtime_assets"
environment_cache_root="/fsx/resources/environments"
work_root="/fsx/work"
run_mounts_root="/fsx/run_dir_mounts"
reference_wait_timeout_seconds=7200
reference_wait_interval_seconds=15
spot_lifecycle_state_dir="/var/lib/daylily/spot_lifecycle"
spot_lifecycle_state_file="${spot_lifecycle_state_dir}/metadata.env"

echo "[$timestamp] Running post_install_rhel8_dragen.sh ${region} ${boot_s3_uri} ${storage_mode} ${spot_price_warn_threshold} on $(hostname) as ${node_type}"
echo "[$timestamp] Local log: ${local_log_fn}"

if [ "${storage_mode}" = "fsx" ]; then
  start_wait="$(date +%s)"
  until [ -d /fsx ]; do
    elapsed="$(($(date +%s) - start_wait))"
    if [ "${elapsed}" -ge 600 ]; then
      echo "ERROR: /fsx mount is missing after 600s in fsx mode" >&2
      ls -la / >&2 || true
      exit 1
    fi
    echo "Waiting for /fsx mount (${elapsed}/600s)"
    sleep 10
  done
  install -d -m 1777 /fsx/logs
  fsx_log_fn="/fsx/logs/$(hostname)_${node_type_slug}_${timestamp}_rhel8_dragen_configure.log"
  exec > >(tee -a "${local_log_fn}" "${fsx_log_fn}") 2>&1
  echo "[$timestamp] FSx log: ${fsx_log_fn}"
fi

metadata() {
  local path="$1"
  local token
  token="$(curl -fsS -X PUT "http://169.254.169.254/latest/api/token" -H "X-aws-ec2-metadata-token-ttl-seconds: 21600")"
  curl -fsS -H "X-aws-ec2-metadata-token: ${token}" "http://169.254.169.254/latest/meta-data/${path}"
}

resolve_saved_results_generation() {
  aws cloudformation describe-stacks --region "${region}" --stack-name "${stack_name:?}" \
    --query 'Stacks[0].Tags' --output json | python3 -c '
import json, sys
tags = {t["Key"]: t["Value"] for t in json.load(sys.stdin)}
if tags.get("aws-parallelcluster-clustername") != sys.argv[1]:
    sys.exit("Saved cluster identity does not match the ParallelCluster node")
key = "dyec:analysis-results-storage"
if key in tags and tags[key] != "mirror-v1":
    sys.exit("Unsupported analysis-results generation: " + repr(tags[key]))
print(tags.get(key, "legacy"))
' "${stack_name}"
}

resolve_cluster_name_for_tags() {
  if [ -n "${cfn_cluster_name:-}" ]; then
    echo "${cfn_cluster_name}"
    return 0
  fi
  if [ -n "${stack_name:-}" ]; then
    echo "${stack_name}"
    return 0
  fi
  echo "ERROR: unable to resolve cluster name from /etc/parallelcluster/cfnconfig" >&2
  return 1
}

resolve_cluster_cache_namespace() {
  local stack_id
  local stack_generation
  if [ -z "${stack_name:-}" ]; then
    echo "ERROR: stack_name is required from /etc/parallelcluster/cfnconfig for the DayOA cache namespace" >&2
    return 1
  fi
  if [[ ! "${stack_name}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    echo "ERROR: invalid ParallelCluster stack_name for the DayOA cache namespace: ${stack_name}" >&2
    return 1
  fi
  stack_id="$(aws cloudformation describe-stacks \
    --region "${region}" \
    --stack-name "${stack_name}" \
    --query 'Stacks[0].StackId' \
    --output text)"
  if [[ ! "${stack_id}" =~ ^arn:aws[^:]*:cloudformation:[^:]+:[0-9]+:stack/${stack_name}/[0-9a-f-]+$ ]]; then
    echo "ERROR: unable to resolve an immutable CloudFormation stack generation for ${stack_name}: ${stack_id}" >&2
    return 1
  fi
  stack_generation="${stack_id##*/}"
  printf '%s-%s\n' "${stack_name}" "${stack_generation}"
}

repair_compute_cluster_tags() {
  if [ "${node_type}" != "ComputeFleet" ]; then
    return 0
  fi
  local cluster_name_for_tags
  local instance_id
  cluster_name_for_tags="$(resolve_cluster_name_for_tags)"
  instance_id="$(metadata instance-id)"
  if [ -z "${region}" ] || [ -z "${instance_id}" ]; then
    echo "ERROR: region or instance id missing; cannot repair compute cluster tags" >&2
    exit 1
  fi
  aws ec2 create-tags \
    --resources "${instance_id}" \
    --tags \
      Key=parallelcluster:cluster-name,Value="${cluster_name_for_tags}" \
      Key=aws-parallelcluster-clustername,Value="${cluster_name_for_tags}" \
    --region "${region}"
}

wait_for_dir() {
  local path="$1"
  local label="$2"
  local timeout_seconds="$3"
  local interval_seconds="$4"
  local start
  local elapsed

  start="$(date +%s)"
  until [ -d "${path}" ]; do
    elapsed="$(($(date +%s) - start))"
    if [ "${elapsed}" -ge "${timeout_seconds}" ]; then
      echo "ERROR: expected ${label} is missing after ${timeout_seconds}s: ${path}" >&2
      local parent_dir
      parent_dir="$(dirname "${path}")"
      if [ -e "${parent_dir}" ]; then
        ls -la "${parent_dir}" >&2 || true
      fi
      exit 1
    fi
    echo "Waiting for ${label}: ${path} (${elapsed}/${timeout_seconds}s)"
    sleep "${interval_seconds}"
  done
}

wait_for_file() {
  local path="$1"
  local label="$2"
  local timeout_seconds="$3"
  local interval_seconds="$4"
  local start
  local elapsed

  start="$(date +%s)"
  until [ -s "${path}" ]; do
    elapsed="$(($(date +%s) - start))"
    if [ "${elapsed}" -ge "${timeout_seconds}" ]; then
      echo "ERROR: ${label} not found or empty after ${timeout_seconds}s: ${path}" >&2
      ls -la "$(dirname "${path}")" >&2 || true
      exit 1
    fi
    echo "Waiting for ${label}: ${path} (${elapsed}/${timeout_seconds}s)"
    sleep "${interval_seconds}"
  done
}

rebuild_rhel_rpmdb() {
  echo "Rebuilding RHEL rpm database before package install retry."
  rm -f /var/lib/rpm/__db*
  rpm --rebuilddb
  rpm -qa >/dev/null
  dnf clean all
}

dnf_install_with_rpmdb_repair() {
  local log_file="/var/log/daylily/dnf_install_required_rhel_packages_${timestamp}.log"
  if dnf -y install "$@" 2>&1 | tee "${log_file}"; then
    return 0
  fi

  if ! grep -Eq "rpmdb|DB_RUNRECOVERY|rpmdb open failed|cannot open Packages database|cannot open Packages index" "${log_file}"; then
    echo "ERROR: dnf install failed without an rpmdb corruption signature; see ${log_file}" >&2
    return 1
  fi

  echo "RHEL rpm database failure detected during dnf install; repairing rpmdb and retrying once."
  rebuild_rhel_rpmdb
  dnf -y install "$@"
}

install_required_rhel_packages() {
  local marker="/var/lib/daylily/rhel8_dragen_packages_done"
  if [ -f "${marker}" ]; then
    echo "RHEL package marker exists: ${marker}"
    return 0
  fi

  install -d -m 0755 /var/lib/daylily
  if ! rpm -qa >/dev/null 2>&1; then
    echo "RHEL rpm database validation failed; rebuilding rpmdb before dnf install."
    rebuild_rhel_rpmdb
  fi
  dnf_install_with_rpmdb_repair \
    atop \
    bzip2 \
    cronie \
    emacs-nox \
    findutils \
    git \
    gzip \
    java-11-openjdk \
    jq \
    numactl \
    procps-ng \
    rsync \
    tar \
    tmux \
    unzip \
    util-linux \
    wget \
    which \
    xz \
    zip
  touch "${marker}"
}

ensure_user() {
  local user_name="$1"
  local group_name="$2"
  local home_dir="$3"
  if ! getent group "${group_name}" >/dev/null; then
    groupadd "${group_name}"
  fi
  if ! id "${user_name}" >/dev/null 2>&1; then
    useradd --create-home --home-dir "${home_dir}" --gid "${group_name}" --groups wheel "${user_name}"
  fi
}

allow_imds_for_user() {
  local user_name="$1"
  local uid

  uid="$(id -u "${user_name}")"
  if ! iptables -S PARALLELCLUSTER_IMDS >/dev/null 2>&1; then
    echo "ParallelCluster IMDS owner chain is absent; no user-specific IMDS rule needed for ${user_name}."
    return 0
  fi
  if iptables -C PARALLELCLUSTER_IMDS -d 169.254.169.254/32 -m owner --uid-owner "${uid}" -j ACCEPT 2>/dev/null; then
    echo "IMDS access already allowed for ${user_name} uid ${uid}."
    return 0
  fi
  echo "Allowing IMDS access for ${user_name} uid ${uid} through PARALLELCLUSTER_IMDS."
  iptables -I PARALLELCLUSTER_IMDS 1 -d 169.254.169.254/32 -m owner --uid-owner "${uid}" -j ACCEPT
}

configure_rclone_if_available() {
  if ! command -v rclone >/dev/null 2>&1; then
    echo "RHEL package set does not provide rclone; skipping rclone.conf creation."
    return 0
  fi
  mkdir -p "${HOME}/.config/rclone"
  cat <<EOF > "${HOME}/.config/rclone/rclone.conf"
[daylily]
type = s3
provider = AWS
env_auth = true
region = ${region}
EOF
}

log_spot_price() {
  local instance_type
  local instance_id
  local availability_zone
  local spot_price
  local log_file
  local recorded_at
  local recorded_at_epoch

  instance_type="$(metadata instance-type)"
  instance_id="$(metadata instance-id)"
  availability_zone="$(metadata placement/availability-zone)"
  spot_price="$(aws ec2 describe-spot-price-history \
    --instance-types "${instance_type}" \
    --region "${region}" \
    --availability-zone "${availability_zone}" \
    --product-description "Linux/UNIX" \
    --query 'SpotPriceHistory[0].SpotPrice' \
    --output text)"

  if [ "${storage_mode}" = "fsx" ]; then
    log_file="/fsx/scratch/$(hostname)_spot_price.log"
    warn_log_file="/fsx/scratch/spot_price_warn_exception_messages.log"
  else
    log_file="/var/log/daylily/$(hostname)_spot_price.log"
    warn_log_file="/var/log/daylily/spot_price_warn_exception_messages.log"
  fi
  recorded_at="$(date -u '+%Y-%m-%d %H:%M:%S')"
  recorded_at_epoch="$(date -u +%s)"
  echo "${recorded_at} - Node type: ${node_type}, Partition: ${slurm_partition}, Compute resource: ${compute_resource}, Hostname: $(hostname), Instance id: ${instance_id}, Region: ${region}, AZ: ${availability_zone}, Instance type: ${instance_type}, Spot price: ${spot_price} USD/hour" >> "${log_file}"
  write_spot_price_warn_exception \
    "${spot_price}" \
    "${spot_price_warn_threshold}" \
    "${warn_log_file}" \
    "${recorded_at}" \
    "${recorded_at_epoch}" \
    "${node_type}" \
    "${slurm_partition}" \
    "${compute_resource}" \
    "$(hostname)" \
    "${instance_id}" \
    "${region}" \
    "${availability_zone}" \
    "${instance_type}" \
    "${log_file}" \
    "$(resolve_cluster_name_for_tags)"

  install -d -m 0755 "${spot_lifecycle_state_dir}"
  {
    printf 'NODE_TYPE=%s\n' "${node_type}"
    printf 'SLURM_PARTITION=%s\n' "${slurm_partition}"
    printf 'COMPUTE_RESOURCE=%s\n' "${compute_resource}"
    printf 'HOSTNAME=%s\n' "$(hostname)"
    printf 'INSTANCE_ID=%s\n' "${instance_id}"
    printf 'REGION=%s\n' "${region}"
    printf 'AVAILABILITY_ZONE=%s\n' "${availability_zone}"
    printf 'INSTANCE_TYPE=%s\n' "${instance_type}"
    printf 'SPOT_PRICE=%s\n' "${spot_price}"
    printf 'LOG_FILE=%s\n' "${log_file}"
    printf 'START_RECORDED_AT=%s\n' "${recorded_at}"
    printf 'START_RECORDED_AT_EPOCH=%s\n' "${recorded_at_epoch}"
  } > "${spot_lifecycle_state_file}"
  chmod 0644 "${spot_lifecycle_state_file}"
}

write_spot_price_warn_exception() {
  local spot_price="$1"
  local threshold="$2"
  local warn_log_file="$3"
  local recorded_at="$4"
  local recorded_at_epoch="$5"
  local current_node_type="$6"
  local current_partition="$7"
  local current_compute_resource="$8"
  local current_hostname="$9"
  local current_instance_id="${10}"
  local current_region="${11}"
  local current_availability_zone="${12}"
  local current_instance_type="${13}"
  local source_log_file="${14}"
  local current_cluster="${15}"

  if [ "${current_node_type}" != "ComputeFleet" ]; then
    return 0
  fi
  install -d -m 1777 "$(dirname "${warn_log_file}")"
  python3 - \
    "${spot_price}" \
    "${threshold}" \
    "${warn_log_file}" \
    "${recorded_at}" \
    "${recorded_at_epoch}" \
    "${current_node_type}" \
    "${current_partition}" \
    "${current_compute_resource}" \
    "${current_hostname}" \
    "${current_instance_id}" \
    "${current_region}" \
    "${current_availability_zone}" \
    "${current_instance_type}" \
    "${source_log_file}" \
    "${current_cluster}" <<'PY'
import json
import sys

spot_price = float(sys.argv[1])
threshold = float(sys.argv[2])
if spot_price <= threshold:
    raise SystemExit(0)

path = sys.argv[3]
row = {
    "schema_version": "dyec.spot_price_warn_exception.v1",
    "recorded_at": sys.argv[4],
    "recorded_at_epoch": sys.argv[5],
    "event": "node_start",
    "node_type": sys.argv[6],
    "slurm_partition": sys.argv[7],
    "compute_resource": sys.argv[8],
    "hostname": sys.argv[9],
    "instance_id": sys.argv[10],
    "region": sys.argv[11],
    "availability_zone": sys.argv[12],
    "instance_type": sys.argv[13],
    "spot_price_usd_per_hour": spot_price,
    "warn_threshold_usd_per_hour": threshold,
    "source_log_file": sys.argv[14],
    "cluster": sys.argv[15],
}
with open(path, "a", encoding="utf-8") as handle:
    handle.write(json.dumps(row, sort_keys=True) + "\n")
PY
}

install_spot_lifecycle_hooks() {
  if [ "${node_type}" != "ComputeFleet" ]; then
    echo "Spot lifecycle shutdown logging is enabled only on ComputeFleet nodes; skipping for ${node_type}."
    return 0
  fi
  if [ ! -s "${spot_lifecycle_state_file}" ]; then
    echo "ERROR: spot lifecycle metadata was not persisted: ${spot_lifecycle_state_file}" >&2
    exit 1
  fi

  install -d -m 0755 /opt/daylily/bin "${spot_lifecycle_state_dir}" /var/log/daylily
  cat > /opt/daylily/bin/daylily-spot-lifecycle-event <<'EOF'
#!/bin/bash
set -Eeuo pipefail

event="${1:?event argument is required}"
shutdown_reason="${2:-}"
state_file="/var/lib/daylily/spot_lifecycle/metadata.env"
state_dir="/var/lib/daylily/spot_lifecycle"
error_log="/var/log/daylily/spot_lifecycle_shutdown_errors.log"

if [ ! -s "${state_file}" ]; then
  printf '%s ERROR: missing spot lifecycle state: %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "${state_file}" >> "${error_log}"
  exit 0
fi

# shellcheck disable=SC1090
source "${state_file}"

recorded_at="$(date -u '+%Y-%m-%d %H:%M:%S')"
recorded_at_epoch="$(date -u +%s)"
line="${recorded_at} - Event: ${event}, Node type: ${NODE_TYPE}, Partition: ${SLURM_PARTITION}, Compute resource: ${COMPUTE_RESOURCE}, Hostname: ${HOSTNAME}, Instance id: ${INSTANCE_ID}, Region: ${REGION}, AZ: ${AVAILABILITY_ZONE}, Instance type: ${INSTANCE_TYPE}, Spot price: ${SPOT_PRICE} USD/hour, Recorded epoch: ${recorded_at_epoch}"

case "${event}" in
  interruption_notice)
    interruption_action=""
    interruption_time=""
    if [ -s "${state_dir}/interruption_action" ]; then
      read -r interruption_action < "${state_dir}/interruption_action"
    fi
    if [ -s "${state_dir}/interruption_time" ]; then
      read -r interruption_time < "${state_dir}/interruption_time"
    fi
    if [ -z "${interruption_action}" ] || [ -z "${interruption_time}" ]; then
      printf '%s ERROR: interruption_notice missing action/time metadata\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" >> "${error_log}"
      exit 1
    fi
    line="${line}, Interruption action: ${interruption_action}, Interruption time: ${interruption_time}"
    ;;
  shutdown)
    if [ -z "${shutdown_reason}" ]; then
      shutdown_reason="systemd-stop"
    fi
    line="${line}, Shutdown reason: ${shutdown_reason}"
    ;;
  *)
    printf '%s ERROR: unsupported spot lifecycle event: %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "${event}" >> "${error_log}"
    exit 1
    ;;
esac

if ! printf '%s\n' "${line}" >> "${LOG_FILE}"; then
  printf '%s ERROR: failed writing lifecycle event to %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "${LOG_FILE}" >> "${error_log}"
fi
EOF
  chmod 0755 /opt/daylily/bin/daylily-spot-lifecycle-event

  cat > /opt/daylily/bin/daylily-spot-interruption-watch <<'EOF'
#!/bin/bash
set -Eeuo pipefail

state_dir="/var/lib/daylily/spot_lifecycle"
notice_marker="${state_dir}/interruption_notice_logged"

imds_token() {
  curl -fsS -X PUT "http://169.254.169.254/latest/api/token" -H "X-aws-ec2-metadata-token-ttl-seconds: 21600"
}

while true; do
  token="$(imds_token)"
  if body="$(curl -fsS -H "X-aws-ec2-metadata-token: ${token}" "http://169.254.169.254/latest/meta-data/spot/instance-action" 2>/dev/null)"; then
    action="$(printf '%s\n' "${body}" | sed -n 's/.*"action"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')"
    interruption_time="$(printf '%s\n' "${body}" | sed -n 's/.*"time"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')"
    if [ -z "${action}" ] || [ -z "${interruption_time}" ]; then
      echo "ERROR: IMDS spot instance-action did not include action and time: ${body}" >&2
      exit 1
    fi
    if [ ! -f "${notice_marker}" ]; then
      printf '%s\n' "${action}" > "${state_dir}/interruption_action"
      printf '%s\n' "${interruption_time}" > "${state_dir}/interruption_time"
      /opt/daylily/bin/daylily-spot-lifecycle-event interruption_notice
      touch "${notice_marker}"
    fi
  fi
  sleep 5
done
EOF
  chmod 0755 /opt/daylily/bin/daylily-spot-interruption-watch

  cat > /etc/systemd/system/daylily-spot-lifecycle-shutdown.service <<'EOF'
[Unit]
Description=Daylily spot lifecycle shutdown logger
DefaultDependencies=no
Before=shutdown.target reboot.target halt.target poweroff.target umount.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/true
ExecStop=/opt/daylily/bin/daylily-spot-lifecycle-event shutdown systemd-stop
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
EOF

  cat > /etc/systemd/system/daylily-spot-interruption-watch.service <<'EOF'
[Unit]
Description=Daylily spot interruption watcher
After=network-online.target daylily-spot-lifecycle-shutdown.service
Wants=network-online.target

[Service]
Type=simple
ExecStart=/opt/daylily/bin/daylily-spot-interruption-watch
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

  systemctl daemon-reload
  systemctl enable --now daylily-spot-lifecycle-shutdown.service
  systemctl enable --now daylily-spot-interruption-watch.service
}

link_cached_entries() {
  local source_dir="$1"
  local dest_dir="$2"
  local requirement="${3:-required}"

  install -d -m 1777 "${dest_dir}"
  local source_paths=("${source_dir}"/*)
  if [ "${#source_paths[@]}" -eq 0 ]; then
    if [ "${requirement}" = "optional" ]; then
      echo "No optional cached entries found under ${source_dir}; skipping"
      return 0
    fi
    echo "ERROR: no cached entries found under ${source_dir}" >&2
    exit 1
  fi

  for source_path in "${source_paths[@]}"; do
    local dest_path="${dest_dir}/$(basename "${source_path}")"
    if [ -e "${dest_path}" ] || [ -L "${dest_path}" ]; then
      echo "Cached entry already present, leaving in place: ${dest_path}"
    else
      ln -s "${source_path}" "${dest_path}"
      echo "Seeded cached entry: ${dest_path} -> ${source_path}"
    fi
  done
}

wait_for_reference_data() {
  echo "Waiting for required DayOA role entries from FSx DRAs"
  wait_for_dir "${references_root}" "reference DRA path" "${reference_wait_timeout_seconds}" "${reference_wait_interval_seconds}"
  wait_for_dir "${runtime_assets_root}" "runtime assets path" "${reference_wait_timeout_seconds}" "${reference_wait_interval_seconds}"
  wait_for_dir "${references_root}/genomic_data" "genomic reference data" "${reference_wait_timeout_seconds}" "${reference_wait_interval_seconds}"
  wait_for_dir "${runtime_assets_root}/tool_specific_resources" "tool-specific runtime resources" "${reference_wait_timeout_seconds}" "${reference_wait_interval_seconds}"
  wait_for_file "${runtime_assets_root}/tool_specific_resources/womtool_87.jar" "womtool_87.jar" "${reference_wait_timeout_seconds}" "${reference_wait_interval_seconds}"
}

make_role_data_read_only() {
  for role_root in "${references_root}" "${runtime_assets_root}"; do
    if [ ! -d "${role_root}" ]; then
      echo "ERROR: role data directory not found: ${role_root}" >&2
      exit 1
    fi
    chmod a-w "${role_root}"
    stat -c "Role data permissions: %A %n" "${role_root}"
  done
}

prepare_common_writable_dirs() {
  install -d -m 1777 /tmp/jobs
  if [ "${storage_mode}" = "fsx" ]; then
    install -d -m 1777 \
      /fsx/scratch \
      /fsx/tmp \
      "${work_root}" \
      "${run_mounts_root}" \
      "${environment_cache_root}"
    if [[ -z "${results_generation}" ]]; then
      results_generation="$(resolve_saved_results_generation)"
    fi
    if [[ "${results_generation}" == mirror-v1 ]]; then
      # DRA creation owns the cluster child. A scaling worker must not reset
      # permissions on a shared directory already in use.
      mkdir -p -m 0755 /fsx/analysis_results
    else
      install -d -m 0777 /fsx/analysis_results
      chmod a+rwx /fsx/analysis_results
    fi
    stat -c "Writable DayOA directory: %A %U:%G %n" \
      /fsx/scratch \
      /fsx/tmp \
      "${work_root}" \
      "${run_mounts_root}" \
      "${environment_cache_root}" \
      /fsx/analysis_results
  fi
}

prepare_headnode_writable_dirs() {
  if [[ "${results_generation}" == legacy ]]; then
    install -d -m 0775 -o ubuntu -g ubuntu /fsx/analysis_results/ubuntu
    install -d -m 0775 -o daylily -g daylily /fsx/analysis_results/daylily
  fi
  install -d -m 0775 -o ubuntu -g ubuntu \
    "${work_root}/ubuntu" \
    "${work_root}/ubuntu/containers" \
    "${work_root}/ubuntu/nextflow" \
    "${work_root}/ubuntu/sarek"
  install -d -m 0775 -o daylily -g daylily \
    "${work_root}/daylily" \
    "${work_root}/daylily/containers" \
    "${work_root}/daylily/nextflow" \
    "${work_root}/daylily/sarek"
}

prepare_dayoa_environment_cache() {
  local cluster_cache_namespace
  local user_name

  cluster_cache_namespace="$(resolve_cluster_cache_namespace)"
  install -d -m 1777 \
    "${environment_cache_root}/apptainer" \
    "${environment_cache_root}/apptainer/cache" \
    "${environment_cache_root}/apptainer/cache/net" \
    "${environment_cache_root}/conda" \
    "${environment_cache_root}/containers" \
    "${environment_cache_root}/nextflow"

  link_cached_entries \
    "${runtime_assets_root}/cached_envs/apptainer_cache/cache/net" \
    "${environment_cache_root}/apptainer/cache/net" \
    optional

  link_cached_entries \
    "${runtime_assets_root}/cached_envs/nextflow" \
    "${environment_cache_root}/nextflow" \
    optional

  for user_name in ubuntu daylily ec2-user; do
    install -d -m 1777 \
      "${environment_cache_root}/conda/${user_name}/${cluster_cache_namespace}" \
      "${environment_cache_root}/containers/${user_name}/${cluster_cache_namespace}"
    if find "${environment_cache_root}/conda/${user_name}/${cluster_cache_namespace}" \
      -mindepth 1 -maxdepth 1 -type l -print -quit | grep -q .; then
      echo "ERROR: legacy linked Conda environments are forbidden in the cluster-scoped cache: ${environment_cache_root}/conda/${user_name}/${cluster_cache_namespace}" >&2
      exit 1
    fi
    link_cached_entries \
      "${runtime_assets_root}/cached_envs/containers" \
      "${environment_cache_root}/containers/${user_name}/${cluster_cache_namespace}" \
      optional
  done
}

install_runtime_profiles() {
  if [ "${node_type}" = "HeadNode" ]; then
    local cluster_cache_namespace
    cluster_cache_namespace="$(resolve_cluster_cache_namespace)"
    cat > /etc/profile.d/daylily-cluster-cache-namespace.sh <<EOF
# Managed by DAY-EC node setup. ParallelCluster stack names are stable across node replacement.
export DAYOA_CLUSTER_CACHE_NAMESPACE="${cluster_cache_namespace}"
EOF
    chmod 0644 /etc/profile.d/daylily-cluster-cache-namespace.sh
  fi

  cat <<'EOF' > /etc/profile.d/daylily-sentieon-license.sh
# Managed by DAY-EC node setup. Sentieon clients use the dedicated regional service.
export SENTIEON_LICENSE="__DAYLILY_LICENSE_ENDPOINT__"
EOF
  chmod 0644 /etc/profile.d/daylily-sentieon-license.sh

  cat <<'EOF' > /etc/profile.d/daylily-rhel8-dragen.sh
# Managed by DAY-EC RHEL8 DRAGEN node setup.
export PATH="/opt/edico/bin:${PATH}"
export DRAGEN_INSTALL_DIR="${DRAGEN_INSTALL_DIR:-/opt/edico}"
export DRAGEN_BIN_DIR="${DRAGEN_BIN_DIR:-/opt/edico/bin}"
EOF
  chmod 0644 /etc/profile.d/daylily-rhel8-dragen.sh

  cat <<'EOF' > /etc/profile.d/daylily-runtime-cache.sh
# Managed by DAY-EC node setup.
if [ -n "${USER:-}" ] && [ "${USER}" != "root" ] && [ -d /fsx/work ]; then
  export DAYLILY_WORK_ROOT="${DAYLILY_WORK_ROOT:-/fsx/work/${USER}}"
  export DAYLILY_APPTAINER_CACHE="${DAYLILY_APPTAINER_CACHE:-/fsx/resources/environments/apptainer}"
  export DAYLILY_CONTAINER_CACHE="${DAYLILY_CONTAINER_CACHE:-${DAYLILY_WORK_ROOT}/containers}"
  export DAYLILY_NEXTFLOW_CACHE="${DAYLILY_NEXTFLOW_CACHE:-${DAYLILY_WORK_ROOT}/nextflow}"
  export DAYLILY_NEXTFLOW_SEED_CACHE="${DAYLILY_NEXTFLOW_SEED_CACHE:-/fsx/resources/environments/nextflow}"
  export NXF_HOME="${NXF_HOME:-${DAYLILY_NEXTFLOW_CACHE}/home}"
  export NXF_WORK="${NXF_WORK:-${DAYLILY_NEXTFLOW_CACHE}/work}"
  export NXF_SINGULARITY_CACHEDIR="${NXF_SINGULARITY_CACHEDIR:-${DAYLILY_CONTAINER_CACHE}}"
  export NXF_APPTAINER_CACHEDIR="${NXF_APPTAINER_CACHEDIR:-${DAYLILY_CONTAINER_CACHE}}"
  export SINGULARITY_CACHEDIR="${SINGULARITY_CACHEDIR:-${DAYLILY_APPTAINER_CACHE}}"
  export APPTAINER_CACHEDIR="${APPTAINER_CACHEDIR:-${DAYLILY_APPTAINER_CACHE}}"
fi
EOF
  chmod 0644 /etc/profile.d/daylily-runtime-cache.sh
}

install_womtool_link() {
  local source_path="${runtime_assets_root}/tool_specific_resources/womtool_87.jar"
  if [ ! -s "${source_path}" ]; then
    echo "ERROR: womtool_87.jar missing under ${runtime_assets_root}/tool_specific_resources" >&2
    exit 1
  fi
  ln -sfn "${source_path}" /usr/local/bin/womtool.jar
  chmod a+r /usr/local/bin/womtool.jar
  echo "Linked Womtool: /usr/local/bin/womtool.jar -> ${source_path}"
}

install_apptainer() {
  install_s3_executable "install_apptainer_rhel8.sh" \
    /usr/local/sbin/install-daylily-apptainer-rhel8
  /usr/local/sbin/install-daylily-apptainer-rhel8
}

install_s3_executable() {
  local s3_key="$1"
  local destination="$2"
  local temp_path

  temp_path="$(mktemp "${destination}.download.XXXXXX")"
  aws s3 cp "${boot_s3_uri}/${s3_key}" "${temp_path}"
  install -m 0755 "${temp_path}" "${destination}"
  rm -f "${temp_path}"
}


install_sequencing_input_mount() {
  install_s3_executable "sequencing_inputs.py" /usr/local/sbin/daylily-sequencing-inputs
  cat > /etc/systemd/system/daylily-sequencing-inputs.service <<'UNIT'
[Unit]
Description=Read-only sequencing input projection
RequiresMountsFor=/fsx
After=remote-fs.target
Before=multi-user.target slurmd.service supervisord.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/daylily-sequencing-inputs setup
RemainAfterExit=yes
TimeoutStartSec=7300

[Install]
WantedBy=multi-user.target
UNIT
  for daemon in slurmd supervisord; do
    mkdir -p "/etc/systemd/system/$daemon.service.d"
    printf '%s\n' '[Unit]' 'Requires=daylily-sequencing-inputs.service' 'After=daylily-sequencing-inputs.service' > "/etc/systemd/system/$daemon.service.d/sequencing-inputs.conf"
  done
  systemctl daemon-reload
  systemctl enable daylily-sequencing-inputs.service
  if ! systemctl start daylily-sequencing-inputs.service; then
    journalctl --unit daylily-sequencing-inputs.service --no-pager -n 60 >&2 || true
    return 1
  fi
  /usr/local/sbin/daylily-sequencing-inputs check
}


install_fsx_node_health() {
  install_s3_executable "install_fsx_node_health.sh" /usr/local/sbin/install-dyec-fsx-node-health
  /usr/local/sbin/install-dyec-fsx-node-health "${region}" "${boot_s3_uri}" s3
}

install_slurm_submission_policy() {
  install -d -m 0755 /opt/daylily/bin
  install_s3_executable \
    "install_slurm_job_submit_policy.sh" \
    /opt/daylily/bin/install_slurm_job_submit_policy
  /opt/daylily/bin/install_slurm_job_submit_policy "${region}" "${boot_s3_uri}"
}

install_tagging_script() {
  install -d -m 0755 /opt/slurm/sbin
  cat <<'EOF' > /opt/slurm/sbin/check_tags.sh
#!/bin/bash
set -euo pipefail

source /etc/profile || true
TOKEN=$(curl -fsS -X PUT "http://169.254.169.254/latest/api/token" -H "X-aws-ec2-metadata-token-ttl-seconds: 21600")
region=$(curl -fsS -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/placement/region)
aws configure set region "$region"

update=0
active_users=""
active_jobs=""
tag_userid=""
tag_jobid=""

if [ ! -f /tmp/jobs/jobs_users ] || [ ! -f /tmp/jobs/jobs_ids ]; then
  exit 0
fi

active_users=$(sort -u /tmp/jobs/jobs_users | tr '\n' ' ' | sed 's/[[:space:]]*$//')
active_jobs=$(sort /tmp/jobs/jobs_ids | tr '\n' ' ' | sed 's/[[:space:]]*$//')
echo "$active_users" > /tmp/jobs/tmp_jobs_users
echo "$active_jobs" > /tmp/jobs/tmp_jobs_ids

if [ ! -f /tmp/jobs/tag_userid ] || [ ! -f /tmp/jobs/tag_jobid ]; then
  echo "$active_users" > /tmp/jobs/tag_userid
  echo "$active_jobs" > /tmp/jobs/tag_jobid
  update=1
else
  tag_userid=$(cat /tmp/jobs/tag_userid)
  tag_jobid=$(cat /tmp/jobs/tag_jobid)
  if [ "$active_users" != "$tag_userid" ]; then
    echo "$active_users" > /tmp/jobs/tag_userid
    update=1
  fi
  if [ "$active_jobs" != "$tag_jobid" ]; then
    echo "$active_jobs" > /tmp/jobs/tag_jobid
    update=1
  fi
fi

if [ "$update" -eq 1 ]; then
  TOKEN=$(curl -fsS -X PUT "http://169.254.169.254/latest/api/token" -H "X-aws-ec2-metadata-token-ttl-seconds: 21600")
  MyInstID=$(curl -fsS -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/instance-id)
  aws ec2 create-tags --resources "$MyInstID" --tags Key=aws-parallelcluster-username,Value="$(cat /tmp/jobs/tag_userid)" --region "$region"
  aws ec2 create-tags --resources "$MyInstID" --tags Key=aws-parallelcluster-jobid,Value="$(cat /tmp/jobs/tag_jobid)" --region "$region"
fi
EOF
  chmod 0755 /opt/slurm/sbin/check_tags.sh
}

install_compute_tag_cron() {
  install_tagging_script
  systemctl enable --now crond
  echo "* * * * * /opt/slurm/sbin/check_tags.sh" | crontab -
}

install_headnode_slurm_wrappers() {
  install -d -m 0755 /opt/slurm/sbin

  if [ ! -e /opt/slurm/sbin/sbatch ]; then
    mv /opt/slurm/bin/sbatch /opt/slurm/sbin/sbatch
  else
    echo "Original sbatch already present: /opt/slurm/sbin/sbatch"
  fi
  install_s3_executable "sbatch" /opt/slurm/bin/sbatch

  if [ ! -e /opt/slurm/sbin/srun ]; then
    mv /opt/slurm/bin/srun /opt/slurm/sbin/srun
  else
    echo "Original srun already present: /opt/slurm/sbin/srun"
  fi
  ln -sfn /opt/slurm/bin/sbatch /opt/slurm/bin/srun
  install_s3_executable "sleep_test.sh" /opt/slurm/bin/sleep_test.sh
}

install_slurm_job_hooks() {
  local prolog_dir="/opt/slurm/etc/scripts/prolog.d"
  local epilog_dir="/opt/slurm/etc/scripts/epilog.d"

  install -d -m 0755 "${prolog_dir}" "${epilog_dir}"
  cat <<'EOF' > "${prolog_dir}/50_daylily_job_tags"
#!/bin/bash
set -euo pipefail
install -d -m 1777 /tmp/jobs
echo "${SLURM_JOB_USER}" >> /tmp/jobs/jobs_users
echo "${SLURM_JOBID}" >> /tmp/jobs/jobs_ids
EOF

  cat <<'EOF' > "${epilog_dir}/50_daylily_job_tags"
#!/bin/bash
set -euo pipefail
sed -i "0,/${SLURM_JOB_USER}/d" /tmp/jobs/jobs_users 2>/dev/null || true
sed -i "0,/${SLURM_JOBID}/d" /tmp/jobs/jobs_ids 2>/dev/null || true
EOF

  chmod 0755 \
    "${prolog_dir}/50_daylily_job_tags" \
    "${epilog_dir}/50_daylily_job_tags"
}

configure_kernel_and_shm() {
  cat <<'EOF' >/etc/sysctl.d/90-daylily-rhel8-dragen.conf
vm.nr_hugepages=2048
vm.hugetlb_shm_group=27
kernel.unprivileged_userns_clone=1
user.max_user_namespaces=15076
EOF
  sysctl --system

  local total_mem
  local shm_size_kb
  local shm_size_mb
  total_mem="$(awk '/MemTotal/ {print $2}' /proc/meminfo)"
  shm_size_kb="$((total_mem * 80 / 100))"
  shm_size_mb="$((shm_size_kb / 1024))"
  mount -o remount,size="${shm_size_mb}M" /dev/shm
  df -h /dev/shm
}

configure_dragen_memlock_limits() {
  local limits_file="/etc/security/limits.d/99-edico.conf"
  local memlock_pattern='^\*[[:space:]]+-[[:space:]]+memlock[[:space:]]+'

  if ! grep -Eq "${memlock_pattern}" "${limits_file}"; then
    echo "ERROR: expected DRAGEN memlock entry is missing: ${limits_file}" >&2
    exit 1
  fi
  sed -i -E "s|${memlock_pattern}.*|*      -    memlock   unlimited|" "${limits_file}"
  grep -Eq '^\*[[:space:]]+-[[:space:]]+memlock[[:space:]]+unlimited$' "${limits_file}"
}

validate_dragen_host() {
  case "${node_type}" in
    HeadNode)
      echo "Skipping DRAGEN host validation on HeadNode; DRAGEN is required only on ComputeFleet nodes."
      return 0
      ;;
    ComputeFleet)
      ;;
    *)
      echo "ERROR: unsupported ParallelCluster node type for DRAGEN validation: ${node_type}" >&2
      exit 1
      ;;
  esac

  case "${node_role}" in
    dragen)
      ;;
    cpu)
      echo "Skipping DRAGEN FPGA validation on explicitly configured CPU compute node $(hostname)."
      return 0
      ;;
    *)
      echo "ERROR: unsupported compute node role for host validation: ${node_role}" >&2
      exit 1
      ;;
  esac

  if [ ! -x /opt/edico/bin/dragen ]; then
    echo "ERROR: /opt/edico/bin/dragen is missing or not executable on $(hostname)" >&2
    exit 1
  fi
  /opt/edico/bin/dragen --version
  if [ ! -e /dev/dragen ]; then
    echo "ERROR: /dev/dragen is missing on DRAGEN compute node $(hostname)" >&2
    exit 1
  fi
  ls -l /dev/dragen
}

aws configure set region "${region}"
repair_compute_cluster_tags
ulimit -n 16384

install_required_rhel_packages
configure_rclone_if_available
ensure_user ubuntu ubuntu /home/ubuntu
ensure_user daylily daylily /home/daylily
allow_imds_for_user ubuntu
install_runtime_profiles
prepare_common_writable_dirs
if [[ "${storage_mode}" == fsx ]]; then
  install_sequencing_input_mount
fi
configure_dragen_memlock_limits
configure_kernel_and_shm
log_spot_price
install_spot_lifecycle_hooks
validate_dragen_host
install_slurm_job_hooks

if [ "${storage_mode}" = "fsx" ]; then
  wait_for_reference_data
  make_role_data_read_only
  install_womtool_link
  install_apptainer
else
  echo "No-FSx DRAGEN mode selected; skipped FSx reference, cache, Womtool, and Apptainer setup."
fi

if [ "${node_type}" = "HeadNode" ]; then
  echo "[$(date +%Y%m%d_%H%M%S)] Running HeadNode RHEL8 DRAGEN configure actions"
  if [ "${storage_mode}" = "fsx" ]; then
    prepare_dayoa_environment_cache
    prepare_headnode_writable_dirs
    echo "DayOA Conda environments use an empty cluster-scoped writable cache; container and Nextflow caches are seeded from ${runtime_assets_root}/cached_envs into ${environment_cache_root}"
  fi
  install_headnode_slurm_wrappers
  install_slurm_submission_policy
  touch "/tmp/$(hostname).postslurmcfg"
elif [ "${node_type}" = "ComputeFleet" ]; then
  echo "[$(date +%Y%m%d_%H%M%S)] Running ComputeFleet RHEL8 DRAGEN configure actions"
  install_compute_tag_cron
else
  echo "Unknown ParallelCluster node type ${node_type}; common RHEL8 DRAGEN configuration complete."
fi

# No-FSx DRAGEN clusters have no Lustre client to observe.
if [[ "${storage_mode}" == fsx ]]; then
  install_fsx_node_health
fi

touch "/tmp/$(hostname).dragen_configureDONE"
echo "[$(date +%Y%m%d_%H%M%S)] post_install_rhel8_dragen.sh complete"
