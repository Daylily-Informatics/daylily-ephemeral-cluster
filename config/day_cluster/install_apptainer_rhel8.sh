#!/usr/bin/env bash
# Shared by DRAGEN node bootstrap and an explicitly requested live-node hotfix.
set -Eeuo pipefail

readonly expected_version=1.5.4
readonly package_name=apptainer-1.5.4-1.x86_64.rpm
readonly package_sha256=10642b9adaf9e5aeba3fc318529c9c0032c3884ee171d4f59268a2007243fe75
readonly package_url="https://github.com/apptainer/apptainer/releases/download/v${expected_version}/${package_name}"

if [ "$(id -u)" != 0 ]; then
  echo 'ERROR: invoke this installer with targeted sudo.' >&2
  exit 1
fi
. /etc/os-release
if [ "${VERSION_ID%%.*}" != 8 ] || [ "$(uname -m)" != x86_64 ] || [[ " ${ID_LIKE:-} ${ID:-} " != *rhel* ]]; then
  echo 'ERROR: this installer requires RHEL-compatible 8 on x86_64.' >&2
  exit 1
fi
if rpm -q apptainer-suid >/dev/null 2>&1; then
  echo 'ERROR: apptainer-suid is installed; this contract requires non-setuid Apptainer.' >&2
  exit 1
fi
if [ "$(sysctl -n user.max_user_namespaces)" -le 0 ] || [ ! -c /dev/fuse ]; then
  echo 'ERROR: user namespaces and /dev/fuse must already be available; no security settings were changed.' >&2
  exit 1
fi

exec 9>/run/lock/daylily-apptainer-rhel8.lock
flock -w 300 9
installed_version="$(rpm -q --qf '%{VERSION}' apptainer 2>/dev/null || true)"
if [ "${installed_version}" != "${expected_version}" ]; then
  install -d -m 0755 /var/cache/daylily/apptainer
  package_path="/var/cache/daylily/apptainer/${package_name}"
  package_tmp="$(mktemp "${package_path}.XXXXXX")"
  trap 'rm -f "${package_tmp}"' EXIT
  curl --fail --location --silent --show-error --connect-timeout 30 --max-time 300 \
    "${package_url}" --output "${package_tmp}"
  printf '%s  %s\n' "${package_sha256}" "${package_tmp}" | sha256sum -c -
  install -m 0644 "${package_tmp}" "${package_path}"
  dnf -y --setopt=install_weak_deps=False install "${package_path}"
fi

test "$(rpm -q --qf '%{VERSION}' apptainer)" = "${expected_version}"
test ! -e /usr/libexec/apptainer/bin/starter-suid
test "$(apptainer --version)" = "apptainer version ${expected_version}-1"
command -v singularity
apptainer --version
echo 'DRAGEN non-setuid Apptainer installation verified.'
