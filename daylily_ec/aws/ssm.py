"""AWS Systems Manager helpers for PEM-free headnode access and orchestration."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
import zlib
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Dict, Optional

import boto3
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)

PENDING_STATUSES = {"Pending", "InProgress", "Delayed"}
SUCCESS_STATUS = "Success"
DEFAULT_REMOTE_USER = "ubuntu"
DEFAULT_SESSION_DOCUMENT_NAME = "SSM-SessionManagerRunShell"
EC2_REMOTE_USER = "ec2-user"
AUTO_REMOTE_USER = "auto"
SUPPORTED_REMOTE_USERS = (DEFAULT_REMOTE_USER, EC2_REMOTE_USER)
SUPPORTED_REMOTE_USER = DEFAULT_REMOTE_USER
SUPPORTED_SESSION_HOME = f"/home/{DEFAULT_REMOTE_USER}"
# AWS limits a Run Command document plus parameters to 97 KB.  The encoded
# transport wrapper adds substantial overhead, so retain room for its shell and
# document framing rather than attempting a request that AWS must reject.
MAX_RUN_COMMAND_PAYLOAD_BYTES = 80 * 1024
MAX_RUN_COMMAND_COMMENT_LENGTH = 100
LARGE_PAYLOAD_CHUNK_BYTES = 24 * 1024
# SSM exposes only the first 24,000 stdout and 8,000 stderr characters through
# GetCommandInvocation.  DYEC therefore captures every run_shell result on the
# remote host and retrieves it in these bounded transport chunks.  This is a
# protocol constraint, not an output limit: callers receive the complete data.
LOSSLESS_OUTPUT_CHUNK_BYTES = 17 * 1024
# The value below is a transport framing threshold, not an output cap: when a
# compressed packet would not fit in SSM's inline response, the exact same
# bytes are retrieved in verified chunks instead.
LOSSLESS_OUTPUT_INLINE_PACKET_BYTES = 22 * 1024
LOSSLESS_OUTPUT_MANIFEST_MARKER = "__DAYLILY_SSM_OUTPUT_MANIFEST_V1__="
LOSSLESS_OUTPUT_PACKET_MARKER = "__DAYLILY_SSM_OUTPUT_PACKET_V1__="
LOSSLESS_OUTPUT_CHUNK_MARKER = "__DAYLILY_SSM_OUTPUT_CHUNK_V1__="
LOSSLESS_OUTPUT_SCHEMA = "daylily.ssm.output_manifest.v1"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SOURCE_HEADNODE_STARTUP_FILES = (
    "set +e +u; "
    "for f in ~/.bash_profile ~/.bash_login ~/.profile; do "
    'if [[ -f "$f" ]]; then source "$f" || exit $?; break; fi; done; '
    "if [[ -f ~/.bashrc ]]; then source ~/.bashrc || exit $?; fi; "
    "set +e +u"
)
SUPPORTED_SESSION_SHELL_PROFILE = (
    f"cd {SUPPORTED_SESSION_HOME} && "
    "{ stty -ixon -ixoff 2>/dev/null || true; "
    f"exec /bin/bash --login --interactive -c {shlex.quote(SOURCE_HEADNODE_STARTUP_FILES + '; exec /bin/bash --interactive')}; }}"
)


class SsmError(RuntimeError):
    """Base class for SSM-related failures."""


class SessionManagerPluginMissingError(SsmError):
    """Raised when the local Session Manager plugin is not installed."""


class SsmInstanceUnavailableError(SsmError):
    """Raised when the target instance is not managed by SSM."""


class SsmCommandFailedError(SsmError):
    """Raised when an SSM Run Command invocation fails."""

    def __init__(self, message: str, result: "SsmCommandResult") -> None:
        super().__init__(message)
        self.result = result


class SsmCommandTimeoutError(TimeoutError):
    """A client observation deadline expired; remote completion is unknown."""

    def __init__(self, command_id: str, instance_id: str, timeout_seconds: int,
                 remote_status: str, *, started: bool = True) -> None:
        self.command_id = command_id
        self.instance_id = instance_id
        self.timeout_seconds = timeout_seconds
        self.remote_status = remote_status
        action = "complete" if started else "start"
        super().__init__(f"SSM command '{command_id}' did not {action} within {timeout_seconds}s.")


@dataclass(frozen=True)
class HeadNodeTarget:
    """Resolved headnode target for Session Manager operations."""

    cluster_name: str
    region: str
    instance_id: str


@dataclass(frozen=True)
class SsmCommandResult:
    """Normalized result for an SSM Run Command invocation."""

    command_id: str
    instance_id: str
    status: str
    response_code: int
    stdout: str
    stderr: str


def _build_env(*, profile: Optional[str] = None, region: Optional[str] = None) -> Dict[str, str]:
    env = dict(os.environ)
    if profile:
        env["AWS_PROFILE"] = profile
    if region:
        env["AWS_REGION"] = region
        env.setdefault("AWS_DEFAULT_REGION", region)
    return env


def _build_boto_session(*, profile: Optional[str], region: str):
    if profile:
        return boto3.Session(profile_name=profile, region_name=region)
    return boto3.Session(region_name=region)


def require_session_manager_plugin() -> None:
    """Ensure the local Session Manager plugin is installed."""
    if shutil.which("session-manager-plugin"):
        return
    raise SessionManagerPluginMissingError(
        "session-manager-plugin is required for interactive SSM sessions."
    )


def resolve_headnode_instance_id(
    cluster_name: str,
    region: str,
    *,
    profile: Optional[str] = None,
) -> HeadNodeTarget:
    """Resolve the headnode EC2 instance id for a ParallelCluster cluster."""
    commands = [
        [
            "pcluster",
            "describe-cluster",
            "--cluster-name",
            cluster_name,
            "--region",
            region,
        ],
        [
            "pcluster",
            "describe-cluster-instances",
            "--cluster-name",
            cluster_name,
            "--region",
            region,
        ],
    ]
    env = _build_env(profile=profile, region=region)
    errors: list[str] = []

    for cmd in commands:
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                env=env,
            )
        except FileNotFoundError as exc:
            raise SsmError("pcluster CLI not found on PATH.") from exc

        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "unknown error"
            errors.append(detail)
            continue

        try:
            payload = json.loads(result.stdout or "{}")
        except json.JSONDecodeError:
            errors.append(f"Unable to parse {' '.join(cmd[1:3])} output.")
            continue

        head_node = payload.get("headNode") or {}
        instance_id = head_node.get("instanceId")
        if instance_id:
            return HeadNodeTarget(
                cluster_name=cluster_name,
                region=region,
                instance_id=str(instance_id),
            )

        for instance in payload.get("instances", []) or []:
            if instance.get("nodeType") == "HeadNode" and instance.get("instanceId"):
                return HeadNodeTarget(
                    cluster_name=cluster_name,
                    region=region,
                    instance_id=str(instance["instanceId"]),
                )

    if errors:
        raise SsmError(
            f"Unable to resolve head node instance for cluster '{cluster_name}': {errors[-1]}"
        )
    raise SsmError(f"Head node instance not found for cluster '{cluster_name}'.")


def wait_for_ssm_online(
    instance_id: str,
    region: str,
    *,
    profile: Optional[str] = None,
    timeout: int = 600,
    poll_interval: int = 10,
) -> None:
    """Wait until *instance_id* appears as an online SSM managed instance."""
    session = _build_boto_session(profile=profile, region=region)
    client = session.client("ssm")
    deadline = time.time() + timeout

    while time.time() < deadline:
        try:
            response = client.describe_instance_information(
                Filters=[{"Key": "InstanceIds", "Values": [instance_id]}]
            )
        except (BotoCoreError, ClientError) as exc:
            raise SsmError(
                f"Unable to query SSM managed instance state for '{instance_id}': {exc}"
            ) from exc

        info_list = response.get("InstanceInformationList", []) or []
        if info_list:
            ping_status = str(info_list[0].get("PingStatus") or "")
            if ping_status == "Online":
                return

        time.sleep(poll_interval)

    raise SsmInstanceUnavailableError(
        f"Head node instance '{instance_id}' did not become available in SSM within {timeout}s."
    )


def _normalize_remote_path(path: str, *, user: str) -> str:
    if path == "~":
        return f"/home/{user}"
    if path.startswith("~/"):
        return str(PurePosixPath("/home") / user / path[2:])
    return path


def _remote_user_home(as_user: str) -> str:
    return f"/home/{as_user}"


def _session_shell_profile(as_user: str) -> str:
    return (
        f"cd {_remote_user_home(as_user)} && "
        "{ stty -ixon -ixoff 2>/dev/null || true; "
        f"exec /bin/bash --login --interactive -c {shlex.quote(SOURCE_HEADNODE_STARTUP_FILES + '; exec /bin/bash --interactive')}; }}"
    )


def _bash_login_interactive_source_bashrc_invocation(
    script_value: str,
    *,
    require_startup_success: bool = True,
) -> str:
    """Return a bash command that runs *script_value* in the required headnode context.

    ``script_value`` is a shell expression, normally ``"$tmp"`` from the
    transport wrapper.  Keep it out of environment variables and bash ``-c``
    positional arguments because ``sudo -i`` starts a login context that may
    reset environment or argument state before the final interactive bash sees
    it.  Instead, let the outer transport shell expand the already-created temp
    path directly into the inner command string.
    """

    if not require_startup_success:
        # Headnode configure uses this mode to repair an absent or broken
        # DAY-EC environment.  A normal ``bash -ilc`` still reads the user's
        # profile and bashrc before evaluating its command string; on DayOA
        # headnodes those files source the managed bootstrap, which can race
        # the environment reset or reinstall the stale checkout before the
        # repair payload runs.  Keep the required target-user interactive
        # login shell, but explicitly suppress startup files for this one
        # repair boundary.  Configure payloads source every dependency they
        # need themselves.
        repair = "set +e +u; source "
        return " ".join(
            [
                "/bin/bash",
                "--noprofile",
                "--norc",
                "--login",
                "-i",
                "-c",
                f"{shlex.quote(repair)}{script_value}",
            ]
        )

    startup = SOURCE_HEADNODE_STARTUP_FILES
    bootstrap = f"{startup}; source "
    return " ".join(
        [
            "/bin/bash",
            "-ilc",
            f"{shlex.quote(bootstrap)}{script_value}",
        ]
    )


def _require_supported_remote_user(as_user: Optional[str]) -> str:
    if as_user not in SUPPORTED_REMOTE_USERS:
        supported = ", ".join(SUPPORTED_REMOTE_USERS)
        raise SsmError(f"Supported SSM commands must run as one of {supported}; got {as_user!r}.")
    return str(as_user)


def _remote_user_from_platform(platform_name: str, platform_version: str = "") -> str:
    haystack = f"{platform_name} {platform_version}".strip().lower()
    if "ubuntu" in haystack:
        return DEFAULT_REMOTE_USER
    if any(
        marker in haystack
        for marker in (
            "red hat",
            "rhel",
            "amazon linux",
            "almalinux",
            "alma linux",
            "rocky",
            "centos",
        )
    ):
        return EC2_REMOTE_USER
    raise SsmError(
        "Unable to determine supported SSM remote user from managed instance platform "
        f"metadata: PlatformName={platform_name!r}, PlatformVersion={platform_version!r}. "
        f"Pass as_user explicitly as one of {', '.join(SUPPORTED_REMOTE_USERS)}."
    )


def resolve_remote_user(
    instance_id: str,
    region: str,
    *,
    profile: Optional[str] = None,
    as_user: Optional[str] = AUTO_REMOTE_USER,
) -> str:
    """Resolve the remote login user for SSM Run Command.

    ``as_user="auto"`` is explicit platform-based detection. Unknown platforms
    fail hard instead of retrying or silently falling back.
    """
    if as_user != AUTO_REMOTE_USER:
        return _require_supported_remote_user(as_user)

    session = _build_boto_session(profile=profile, region=region)
    client = session.client("ssm")
    try:
        response = client.describe_instance_information(
            Filters=[{"Key": "InstanceIds", "Values": [instance_id]}]
        )
    except (BotoCoreError, ClientError) as exc:
        raise SsmError(
            f"Unable to query SSM managed instance platform for '{instance_id}': {exc}"
        ) from exc

    info_list = response.get("InstanceInformationList", []) or []
    if not info_list:
        raise SsmInstanceUnavailableError(
            f"Head node instance '{instance_id}' is not available in SSM for remote user detection."
        )
    info = info_list[0]
    return _remote_user_from_platform(
        str(info.get("PlatformName") or ""),
        str(info.get("PlatformVersion") or ""),
    )


def _payload_guard(as_user: str) -> str:
    return "\n".join(
        [
            'actual_user="$(id -un)"',
            f'if [ "$actual_user" != "{as_user}" ]; then',
            f'  echo "Daylily SSM payload must run as {as_user}; got $actual_user." >&2',
            "  exit 64",
            "fi",
        ]
    )


def _encode_script_payload(
    script: str,
    *,
    as_user: str,
    require_startup_success: bool = True,
    capture_output: bool = False,
    output_directory: str | None = None,
) -> str:
    """Encode one supported-user shell payload for SSM Run Command.

    Normal :func:`run_shell` calls set ``capture_output`` so SSM's bounded
    inline result fields carry only a small manifest.  Internal transport
    setup/retrieval calls keep it disabled because their output is already
    deliberately tiny.
    """

    user = _require_supported_remote_user(as_user)
    if capture_output:
        if not isinstance(output_directory, str) or not re.fullmatch(
            r"/tmp/daylily-ssm-output-[0-9a-f]{32}", output_directory
        ):
            raise SsmError("lossless SSM output directory is invalid")
    encoded = base64.b64encode(script.encode("utf-8")).decode("ascii")
    writer = (
        "import base64, os, pathlib; "
        "path = pathlib.Path(os.environ['DAYLILY_SSM_TMP']); "
        "path.write_text(base64.b64decode(os.environ['DAYLILY_SSM_B64']).decode('utf-8'), encoding='utf-8')"
    )
    script_env_value = '"$tmp"'
    sudo_prefix = "sudo -iu" if require_startup_success else "sudo -H -u"
    runner = (
        f"{sudo_prefix} {shlex.quote(user)} "
        f"{_bash_login_interactive_source_bashrc_invocation(script_env_value, require_startup_success=require_startup_success)}"
    )
    prefix = [
        # AWS-RunShellScript uses /bin/sh for the transport wrapper on Ubuntu.
        # Keep the wrapper POSIX-safe and run the real payload under the
        # supported headnode shell contract: target user + bash login/
        # interactive semantics. Normal calls require explicit startup
        # success; the configure repair path reaches its payload after a
        # broken automatic login bootstrap so it can reinstall that bootstrap.
        "set +e +u",
        "tmp=$(mktemp /tmp/daylily-ssm-XXXXXX.sh)",
        'mktemp_rc="$?"',
        'if [ "$mktemp_rc" -ne 0 ]; then exit "$mktemp_rc"; fi',
        f"export DAYLILY_SSM_B64={shlex.quote(encoded)}",
        'export DAYLILY_SSM_TMP="$tmp"',
        f"python3 -c {shlex.quote(writer)}",
        'write_rc="$?"',
        'if [ "$write_rc" -ne 0 ]; then rm -f "$tmp"; exit "$write_rc"; fi',
        f'chown {shlex.quote(user)} "$tmp"',
        'chown_rc="$?"',
        'if [ "$chown_rc" -ne 0 ]; then rm -f "$tmp"; exit "$chown_rc"; fi',
        'chmod 700 "$tmp"',
        'chmod_rc="$?"',
        'if [ "$chmod_rc" -ne 0 ]; then rm -f "$tmp"; exit "$chmod_rc"; fi',
    ]
    if not capture_output:
        return "\n".join([*prefix, runner, "rc=$?", 'rm -f "$tmp"', "exit $rc"])

    assert output_directory is not None
    return "\n".join(
        [
            *prefix,
            f"output_dir={shlex.quote(output_directory)}",
            'if ! mkdir "$output_dir"; then rm -f "$tmp"; exit 70; fi',
            f'if ! chown {shlex.quote(user)} "$output_dir"; then rmdir "$output_dir"; rm -f "$tmp"; exit 70; fi',
            'stdout_path="$output_dir/stdout"',
            'stderr_path="$output_dir/stderr"',
            ': > "$stdout_path"',
            'create_stdout_rc="$?"',
            ': > "$stderr_path"',
            'create_stderr_rc="$?"',
            'if [ "$create_stdout_rc" -ne 0 ] || [ "$create_stderr_rc" -ne 0 ]; then rm -f "$tmp"; exit 70; fi',
            f'chown {shlex.quote(user)} "$stdout_path" "$stderr_path"',
            'chown_output_rc="$?"',
            'if [ "$chown_output_rc" -ne 0 ]; then rm -f "$tmp"; exit 70; fi',
            f'{runner} >"$stdout_path" 2>"$stderr_path"',
            "rc=$?",
            f'chown {shlex.quote(user)} "$stdout_path" "$stderr_path"',
            'final_chown_rc="$?"',
            'rm -f "$tmp"',
            'if [ "$final_chown_rc" -ne 0 ]; then exit 70; fi',
            'python3 - "$stdout_path" "$stderr_path" "$rc" <<\'PY\'',
            "import base64, hashlib, json, pathlib, sys, zlib",
            "def describe(path):",
            "    data = pathlib.Path(path).read_bytes()",
            "    return {'path': path, 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}",
            "payload = {",
            f"    'schema_version': {LOSSLESS_OUTPUT_SCHEMA!r},",
            "    'exit_code': int(sys.argv[3]),",
            "    'stdout': describe(sys.argv[1]),",
            "    'stderr': describe(sys.argv[2]),",
            "}",
            "packet = dict(payload)",
            "packet['stdout_b64'] = base64.b64encode(pathlib.Path(sys.argv[1]).read_bytes()).decode('ascii')",
            "packet['stderr_b64'] = base64.b64encode(pathlib.Path(sys.argv[2]).read_bytes()).decode('ascii')",
            "encoded_packet = base64.b64encode(zlib.compress(json.dumps(packet, sort_keys=True, separators=(',', ':')).encode('utf-8'), 9)).decode('ascii')",
            f"if len(encoded_packet) <= {LOSSLESS_OUTPUT_INLINE_PACKET_BYTES}:",
            f"    print({LOSSLESS_OUTPUT_PACKET_MARKER!r} + encoded_packet)",
            "else:",
            f"    print({LOSSLESS_OUTPUT_MANIFEST_MARKER!r} + json.dumps(payload, sort_keys=True, separators=(',', ':')))",
            "PY",
            "exit 0",
        ]
    )


def _run_command_payload(
    instance_id: str,
    client: object,
    payload: str,
    *,
    timeout: Optional[int],
    poll_interval: int,
    comment: str,
) -> SsmCommandResult:
    """Send one already-encoded AWS-RunShellScript payload and await it."""

    response = start_bounded_command(
        client,
        instance_id=instance_id,
        document_name="AWS-RunShellScript",
        parameters={"commands": [payload]},
        timeout=timeout,
        comment=comment,
    )

    command_id = str(response["Command"]["CommandId"])
    deadline = None if timeout is None else time.time() + timeout
    while True:
        try:
            invocation = client.get_command_invocation(
                CommandId=command_id,
                InstanceId=instance_id,
            )
        except client.exceptions.InvocationDoesNotExist:
            if deadline is not None and time.time() >= deadline:
                raise SsmCommandTimeoutError(command_id, instance_id, timeout, "InvocationDoesNotExist", started=False)
            time.sleep(poll_interval)
            continue
        except (BotoCoreError, ClientError) as exc:
            raise SsmError(f"Unable to fetch SSM command invocation '{command_id}': {exc}") from exc

        status = str(invocation.get("Status") or "")
        if status in PENDING_STATUSES:
            if deadline is not None and time.time() >= deadline:
                raise SsmCommandTimeoutError(command_id, instance_id, timeout, status)
            time.sleep(poll_interval)
            continue

        result = SsmCommandResult(
            command_id=command_id,
            instance_id=instance_id,
            status=status,
            response_code=int(invocation.get("ResponseCode") or 0),
            stdout=str(invocation.get("StandardOutputContent") or ""),
            stderr=str(invocation.get("StandardErrorContent") or ""),
        )
        if status != SUCCESS_STATUS or result.response_code != 0:
            raise SsmCommandFailedError(
                f"SSM command '{command_id}' failed with status={status} rc={result.response_code}",
                result,
            )
        return result


def _validate_lossless_output_manifest(
    payload: object,
    *,
    output_directory: str,
) -> dict[str, object]:
    """Validate one manifest used to describe a captured result."""

    if not isinstance(payload, dict) or payload.get("schema_version") != LOSSLESS_OUTPUT_SCHEMA:
        raise SsmError("Lossless SSM output manifest has an invalid schema.")
    exit_code = payload.get("exit_code")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int) or not 0 <= exit_code <= 255:
        raise SsmError("Lossless SSM output manifest has an invalid exit code.")
    for name in ("stdout", "stderr"):
        descriptor = payload.get(name)
        expected_path = f"{output_directory}/{name}"
        if not isinstance(descriptor, dict) or descriptor.get("path") != expected_path:
            raise SsmError(f"Lossless SSM output manifest has an invalid {name} path.")
        byte_count = descriptor.get("bytes")
        digest = descriptor.get("sha256")
        if isinstance(byte_count, bool) or not isinstance(byte_count, int) or byte_count < 0:
            raise SsmError(f"Lossless SSM output manifest has an invalid {name} byte count.")
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise SsmError(f"Lossless SSM output manifest has an invalid {name} digest.")
    return payload


def _parse_lossless_output_manifest(
    stdout: str,
    *,
    output_directory: str,
) -> dict[str, object]:
    """Validate the compact manifest emitted when inline packing cannot fit."""

    manifests = [
        line[len(LOSSLESS_OUTPUT_MANIFEST_MARKER) :]
        for line in stdout.splitlines()
        if line.startswith(LOSSLESS_OUTPUT_MANIFEST_MARKER)
    ]
    if len(manifests) != 1:
        raise SsmError("Lossless SSM output manifest was not returned exactly once.")
    try:
        payload = json.loads(manifests[0])
    except json.JSONDecodeError as exc:
        raise SsmError("Lossless SSM output manifest is malformed JSON.") from exc
    return _validate_lossless_output_manifest(payload, output_directory=output_directory)


def _verify_lossless_output_bytes(
    data: bytes,
    *,
    path: str,
    byte_count: int,
    sha256: str,
) -> bytes:
    """Require a retrieved stdout/stderr byte string to match its manifest."""

    if len(data) != byte_count:
        raise SsmError(
            "Lossless SSM output retrieval has an unexpected total byte count "
            f"for {path}: expected {byte_count}, got {len(data)}."
        )
    actual_sha256 = hashlib.sha256(data).hexdigest()
    if actual_sha256 != sha256:
        raise SsmError(
            "Lossless SSM output retrieval checksum mismatch "
            f"for {path}: expected {sha256}, got {actual_sha256}."
        )
    return data


def _decode_lossless_output_packet(
    stdout: str,
    *,
    output_directory: str,
) -> tuple[dict[str, object], bytes, bytes] | None:
    """Decode an exact inline compressed result, if the wrapper returned one."""

    packets = [
        line[len(LOSSLESS_OUTPUT_PACKET_MARKER) :]
        for line in stdout.splitlines()
        if line.startswith(LOSSLESS_OUTPUT_PACKET_MARKER)
    ]
    if not packets:
        return None
    if len(packets) != 1:
        raise SsmError("Lossless SSM output packet was not returned exactly once.")
    try:
        packed = base64.b64decode(packets[0], validate=True)
        payload = json.loads(zlib.decompress(packed).decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, ValueError, zlib.error, json.JSONDecodeError) as exc:
        raise SsmError("Lossless SSM output packet is malformed.") from exc
    manifest = _validate_lossless_output_manifest(payload, output_directory=output_directory)
    resolved: list[bytes] = []
    for name in ("stdout", "stderr"):
        encoded = payload.get(f"{name}_b64")
        if not isinstance(encoded, str):
            raise SsmError(f"Lossless SSM output packet has no {name} payload.")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise SsmError(f"Lossless SSM output packet has invalid {name} base64.") from exc
        descriptor = manifest[name]
        assert isinstance(descriptor, dict)
        resolved.append(
            _verify_lossless_output_bytes(
                data,
                path=str(descriptor["path"]),
                byte_count=int(descriptor["bytes"]),
                sha256=str(descriptor["sha256"]),
            )
        )
    return manifest, resolved[0], resolved[1]


def _build_lossless_output_chunk_script(*, path: str, offset: int, count: int) -> str:
    """Build one small, exact byte-range reader for a captured output file."""

    if not isinstance(offset, int) or offset < 0:
        raise SsmError("Lossless SSM output offset is invalid.")
    if not isinstance(count, int) or not 1 <= count <= LOSSLESS_OUTPUT_CHUNK_BYTES:
        raise SsmError("Lossless SSM output chunk size is invalid.")
    return "\n".join(
        [
            "set -euo pipefail",
            "python3 - "
            + shlex.quote(path)
            + " "
            + str(offset)
            + " "
            + str(count)
            + " <<'PY'",
            "import base64, pathlib, sys",
            "path = pathlib.Path(sys.argv[1])",
            "offset = int(sys.argv[2])",
            "count = int(sys.argv[3])",
            "with path.open('rb') as handle:",
            "    handle.seek(offset)",
            "    data = handle.read(count)",
            f"print({LOSSLESS_OUTPUT_CHUNK_MARKER!r} + base64.b64encode(data).decode('ascii'))",
            "PY",
        ]
    )


def _run_small_transport_script(
    instance_id: str,
    client: object,
    script: str,
    *,
    as_user: str,
    timeout: Optional[int],
    poll_interval: int,
    comment: str,
    require_startup_success: bool,
) -> SsmCommandResult:
    """Run a bounded internal transport operation without recursive capture."""

    payload = _encode_script_payload(
        script,
        as_user=as_user,
        require_startup_success=require_startup_success,
        capture_output=False,
    )
    if len(payload.encode("utf-8")) > MAX_RUN_COMMAND_PAYLOAD_BYTES:
        raise SsmError("Internal lossless-output transport command exceeds the SSM request limit.")
    return _run_command_payload(
        instance_id,
        client,
        payload,
        timeout=timeout,
        poll_interval=poll_interval,
        comment=comment,
    )


def _fetch_lossless_output_file(
    *,
    instance_id: str,
    client: object,
    path: str,
    byte_count: int,
    sha256: str,
    as_user: str,
    timeout: Optional[int],
    poll_interval: int,
    require_startup_success: bool,
) -> bytes:
    """Retrieve one remote output file fully and verify its advertised digest."""

    received = bytearray()
    for offset in range(0, byte_count, LOSSLESS_OUTPUT_CHUNK_BYTES):
        expected_size = min(LOSSLESS_OUTPUT_CHUNK_BYTES, byte_count - offset)
        response = _run_small_transport_script(
            instance_id,
            client,
            _build_lossless_output_chunk_script(
                path=path,
                offset=offset,
                count=expected_size,
            ),
            as_user=as_user,
            timeout=timeout,
            poll_interval=poll_interval,
            comment="Retrieve Daylily SSM output chunk",
            require_startup_success=require_startup_success,
        )
        chunks = [
            line[len(LOSSLESS_OUTPUT_CHUNK_MARKER) :]
            for line in response.stdout.splitlines()
            if line.startswith(LOSSLESS_OUTPUT_CHUNK_MARKER)
        ]
        if len(chunks) != 1:
            raise SsmError("Lossless SSM output chunk was not returned exactly once.")
        try:
            data = base64.b64decode(chunks[0], validate=True)
        except (binascii.Error, ValueError) as exc:
            raise SsmError("Lossless SSM output chunk is not valid base64.") from exc
        if len(data) != expected_size:
            raise SsmError(
                "Lossless SSM output chunk has an unexpected byte count "
                f"at offset {offset}: expected {expected_size}, got {len(data)}."
            )
        received.extend(data)
    return _verify_lossless_output_bytes(
        bytes(received),
        path=path,
        byte_count=byte_count,
        sha256=sha256,
    )


def _cleanup_lossless_output(
    *,
    instance_id: str,
    client: object,
    output_directory: str,
    as_user: str,
    timeout: Optional[int],
    poll_interval: int,
    require_startup_success: bool,
) -> None:
    """Remove only the exact transient files created for one transport call."""

    script = "\n".join(
        [
            "set -euo pipefail",
            f"rm -f -- {shlex.quote(output_directory + '/stdout')} {shlex.quote(output_directory + '/stderr')}",
            f"rmdir -- {shlex.quote(output_directory)}",
        ]
    )
    _run_small_transport_script(
        instance_id,
        client,
        script,
        as_user=as_user,
        timeout=timeout,
        poll_interval=poll_interval,
        comment="Clean Daylily SSM output",
        require_startup_success=require_startup_success,
    )


def _run_lossless_script(
    instance_id: str,
    client: object,
    script: str,
    *,
    as_user: str,
    timeout: Optional[int],
    poll_interval: int,
    comment: str,
    require_startup_success: bool,
) -> SsmCommandResult:
    """Execute one script and reconstruct its exact complete text result."""

    output_directory = f"/tmp/daylily-ssm-output-{uuid.uuid4().hex}"
    payload = _encode_script_payload(
        script,
        as_user=as_user,
        require_startup_success=require_startup_success,
        capture_output=True,
        output_directory=output_directory,
    )
    if len(payload.encode("utf-8")) > MAX_RUN_COMMAND_PAYLOAD_BYTES:
        raise SsmError("Internal lossless-output command exceeds the SSM request limit.")

    transport_result = _run_command_payload(
        instance_id,
        client,
        payload,
        timeout=timeout,
        poll_interval=poll_interval,
        comment=comment,
    )
    inline_packet = _decode_lossless_output_packet(
        transport_result.stdout,
        output_directory=output_directory,
    )
    manifest = (
        inline_packet[0]
        if inline_packet is not None
        else _parse_lossless_output_manifest(
            transport_result.stdout,
            output_directory=output_directory,
        )
    )
    transport_poll_interval = min(float(poll_interval), 0.25)
    try:
        if inline_packet is not None:
            _, stdout_bytes, stderr_bytes = inline_packet
        else:
            stdout_bytes = _fetch_lossless_output_file(
                instance_id=instance_id,
                client=client,
                path=str((manifest["stdout"] or {})["path"]),
                byte_count=int((manifest["stdout"] or {})["bytes"]),
                sha256=str((manifest["stdout"] or {})["sha256"]),
                as_user=as_user,
                timeout=timeout,
                poll_interval=transport_poll_interval,
                require_startup_success=require_startup_success,
            )
            stderr_bytes = _fetch_lossless_output_file(
                instance_id=instance_id,
                client=client,
                path=str((manifest["stderr"] or {})["path"]),
                byte_count=int((manifest["stderr"] or {})["bytes"]),
                sha256=str((manifest["stderr"] or {})["sha256"]),
                as_user=as_user,
                timeout=timeout,
                poll_interval=transport_poll_interval,
                require_startup_success=require_startup_success,
            )
    finally:
        try:
            _cleanup_lossless_output(
                instance_id=instance_id,
                client=client,
                output_directory=output_directory,
                as_user=as_user,
                timeout=timeout,
                poll_interval=transport_poll_interval,
                require_startup_success=require_startup_success,
            )
        except Exception as exc:  # cleanup cannot invalidate an already-verified result
            logger.warning("Unable to clean transient SSM output at %s: %s", output_directory, exc)

    exit_code = int(manifest["exit_code"])
    result = SsmCommandResult(
        command_id=transport_result.command_id,
        instance_id=instance_id,
        status=SUCCESS_STATUS if exit_code == 0 else "Failed",
        response_code=exit_code,
        stdout=stdout_bytes.decode("utf-8", errors="surrogateescape"),
        stderr=stderr_bytes.decode("utf-8", errors="surrogateescape"),
    )
    if exit_code != 0:
        raise SsmCommandFailedError(
            f"SSM command '{result.command_id}' failed with status={result.status} rc={exit_code}",
            result,
        )
    return result


def start_bounded_command(
    client: object,
    *,
    instance_id: str,
    document_name: str,
    parameters: dict[str, list[str]],
    timeout: Optional[int] = None,
    comment: str,
) -> dict[str, object]:
    """Start one SSM Run Command after enforcing DYEC's transport limit.

    All DYEC SSM Run Command requests must use this gateway.  Shell payloads
    are automatically staged by :func:`run_shell`; other SSM documents fail
    locally if their complete request would exceed the safe limit, rather than
    reaching AWS and failing with ``MaxDocumentSizeExceeded``.
    """

    if len(comment) > MAX_RUN_COMMAND_COMMENT_LENGTH:
        logger.info("Full SSM command description for %s on %s is %s", document_name, instance_id, comment)
    send_kwargs: dict[str, object] = {
        "InstanceIds": [instance_id],
        "DocumentName": document_name,
        "Comment": comment[:MAX_RUN_COMMAND_COMMENT_LENGTH],
        "Parameters": parameters,
    }
    if timeout is not None:
        send_kwargs["TimeoutSeconds"] = max(timeout, 30)
    request_bytes = len(
        json.dumps(send_kwargs, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    if request_bytes > MAX_RUN_COMMAND_PAYLOAD_BYTES:
        guidance = (
            "use run_shell so DYEC stages the content in verified bounded chunks"
            if document_name == "AWS-RunShellScript"
            else "reduce the document parameters or use a document-specific staged input"
        )
        raise SsmError(
            "Refusing oversized SSM Run Command request "
            f"({request_bytes} bytes; DYEC safety limit {MAX_RUN_COMMAND_PAYLOAD_BYTES}): {guidance}."
        )
    try:
        return client.send_command(**send_kwargs)
    except (BotoCoreError, ClientError) as exc:
        raise SsmError(f"Unable to start SSM Run Command on '{instance_id}': {exc}") from exc


def _run_large_script(
    instance_id: str,
    client: object,
    script: str,
    *,
    as_user: str,
    timeout: Optional[int],
    poll_interval: int,
    comment: str,
    require_startup_success: bool,
) -> SsmCommandResult:
    """Stage an oversized script in bounded SSM chunks, verify it, then run it.

    This is a transport change only: the final script still executes under the
    same supported interactive login shell as a normal ``run_shell`` request.
    """

    token = uuid.uuid4().hex
    remote_dir = f"/tmp/daylily-ssm-{token}"
    remote_script = f"{remote_dir}/payload.sh"
    expected_sha256 = hashlib.sha256(script.encode("utf-8")).hexdigest()

    def send_small(stage_script: str, stage_comment: str) -> SsmCommandResult:
        return _run_small_transport_script(
            instance_id,
            client,
            stage_script,
            as_user=as_user,
            timeout=timeout,
            poll_interval=poll_interval,
            comment=stage_comment,
            require_startup_success=require_startup_success,
        )

    try:
        send_small(
            "\n".join(
                [
                    "set -euo pipefail",
                    "umask 077",
                    f"mkdir -p {shlex.quote(remote_dir)}",
                    f": > {shlex.quote(remote_script)}",
                ]
            ),
            "Stage Daylily large payload",
        )
        raw = script.encode("utf-8")
        for offset in range(0, len(raw), LARGE_PAYLOAD_CHUNK_BYTES):
            chunk = base64.b64encode(raw[offset : offset + LARGE_PAYLOAD_CHUNK_BYTES]).decode("ascii")
            send_small(
                "\n".join(
                    [
                        "set -euo pipefail",
                        f"printf '%s' {shlex.quote(chunk)} | base64 --decode >> {shlex.quote(remote_script)}",
                    ]
                ),
                "Stage Daylily large payload chunk",
            )
        verify = send_small(
            "\n".join(
                [
                    "set -euo pipefail",
                    f"actual=$(sha256sum {shlex.quote(remote_script)} | awk '{{print $1}}')",
                    f"test \"$actual\" = {shlex.quote(expected_sha256)}",
                    'printf "__DAYLILY_SSM_PAYLOAD_SHA256__=%s\\n" "$actual"',
                ]
            ),
            "Verify Daylily large payload",
        )
        if f"__DAYLILY_SSM_PAYLOAD_SHA256__={expected_sha256}" not in verify.stdout:
            raise SsmError("Remote Daylily large-payload SHA-256 verification marker was not returned.")
        return _run_lossless_script(
            instance_id,
            client,
            "\n".join(
                [
                    "set -euo pipefail",
                    f"bash {shlex.quote(remote_script)}",
                ]
            ),
            as_user=as_user,
            timeout=timeout,
            poll_interval=poll_interval,
            comment=comment,
            require_startup_success=require_startup_success,
        )
    finally:
        try:
            send_small(
                "\n".join(
                    [
                        "set -euo pipefail",
                        f"rm -f -- {shlex.quote(remote_script)}",
                        f"rmdir -- {shlex.quote(remote_dir)}",
                    ]
                ),
                "Clean Daylily large payload",
            )
        except Exception:
            logger.warning("Unable to clean failed large SSM payload staging at %s", remote_dir)

def run_shell(
    instance_id: str,
    region: str,
    script: str,
    *,
    profile: Optional[str] = None,
    as_user: Optional[str] = DEFAULT_REMOTE_USER,
    timeout: Optional[int] = 300,
    poll_interval: int = 3,
    comment: str = "Daylily remote command",
    require_startup_success: bool = True,
) -> SsmCommandResult:
    """Run *script* on an instance and return its complete result.

    ``require_startup_success=False`` is reserved for the explicit headnode
    configure repair path. Ordinary commands fail when managed startup fails.
    DYEC never treats SSM's inline output fields as complete command output:
    stdout and stderr are captured remotely, retrieved in verified chunks, and
    returned in full.
    """
    resolved_user = resolve_remote_user(
        instance_id,
        region,
        profile=profile,
        as_user=as_user,
    )
    session = _build_boto_session(profile=profile, region=region)
    client = session.client("ssm")
    protected_script = "\n".join([_payload_guard(resolved_user), script])
    probe_payload = _encode_script_payload(
        protected_script,
        as_user=resolved_user,
        require_startup_success=require_startup_success,
        capture_output=True,
        output_directory="/tmp/daylily-ssm-output-00000000000000000000000000000000",
    )
    if len(probe_payload.encode("utf-8")) > MAX_RUN_COMMAND_PAYLOAD_BYTES:
        return _run_large_script(
            instance_id,
            client,
            protected_script,
            as_user=resolved_user,
            timeout=timeout,
            poll_interval=poll_interval,
            comment=comment,
            require_startup_success=require_startup_success,
        )
    return _run_lossless_script(
        instance_id,
        client,
        protected_script,
        as_user=resolved_user,
        timeout=timeout,
        poll_interval=poll_interval,
        comment=comment,
        require_startup_success=require_startup_success,
    )


def write_remote_text(
    instance_id: str,
    region: str,
    remote_path: str,
    content: str,
    *,
    profile: Optional[str] = None,
    as_user: str = DEFAULT_REMOTE_USER,
    require_startup_success: bool = True,
) -> SsmCommandResult:
    """Write text content to *remote_path* via bounded SSM transport.

    UTF-8 text is compressed before base64 transport and restored by the
    remote Python writer. Repeated catalog release blocks therefore do not
    require hundreds of serial SSM requests. Requests that still exceed the
    existing transport limit use :func:`run_shell`'s bounded staging path.
    """
    resolved_user = resolve_remote_user(
        instance_id,
        region,
        profile=profile,
        as_user=as_user,
    )
    target_path = _normalize_remote_path(remote_path, user=resolved_user)
    encoded = base64.b64encode(zlib.compress(content.encode("utf-8"))).decode("ascii")
    heredoc_marker = f"__DAYLILY_REMOTE_TEXT_{uuid.uuid4().hex}__"
    script = "\n".join(
        [
            "set -euo pipefail",
            "python3 -c "
            + shlex.quote(
                "import base64, pathlib, sys, zlib; "
                "path = pathlib.Path(sys.argv[1]); "
                "path.parent.mkdir(parents=True, exist_ok=True); "
                "path.write_bytes(zlib.decompress(base64.b64decode(sys.stdin.buffer.read())))"
            )
            + f" {shlex.quote(target_path)} <<'{heredoc_marker}'",
            encoded,
            heredoc_marker,
        ]
    )
    return run_shell(
        instance_id,
        region,
        script,
        profile=profile,
        as_user=resolved_user,
        require_startup_success=require_startup_success,
        comment=f"Write {target_path}",
    )


def _require_session_preferences(
    region: str,
    *,
    profile: Optional[str] = None,
    as_user: str = DEFAULT_REMOTE_USER,
    session_document_name: str = DEFAULT_SESSION_DOCUMENT_NAME,
) -> None:
    as_user = _require_supported_remote_user(as_user)
    session_document_name = require_session_document_name(session_document_name)
    cmd = [
        "aws",
        "ssm",
        "get-document",
        "--name",
        session_document_name,
        "--document-format",
        "JSON",
        "--query",
        "Content",
        "--output",
        "text",
        "--region",
        region,
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=_build_env(profile=profile, region=region),
        )
    except FileNotFoundError as exc:
        raise SsmError("aws CLI not found on PATH.") from exc

    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown error"
        raise SsmError(
            f"Unable to read Session Manager preferences for {session_document_name!r}: {detail}"
        )

    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise SsmError(
            f"Unable to parse Session Manager preferences for {session_document_name!r}."
        ) from exc

    inputs = payload.get("inputs", {}) if isinstance(payload, dict) else {}
    shell_profile = inputs.get("shellProfile", {}) if isinstance(inputs, dict) else {}
    linux_shell_profile = ""
    if isinstance(shell_profile, dict):
        linux_shell_profile = str(shell_profile.get("linux") or "")
    if inputs.get("runAsEnabled") is not True or inputs.get("runAsDefaultUser") != as_user:
        raise SsmError(
            f"Session Manager must be configured to run shell sessions as {as_user} "
            f"via {session_document_name}."
        )
    login_interactive_ok = (
        "bash -il" in linux_shell_profile
        or "bash -li" in linux_shell_profile
        or ("--login" in linux_shell_profile and "--interactive" in linux_shell_profile)
    )
    bashrc_ok = ".bashrc" in linux_shell_profile
    if not linux_shell_profile or not login_interactive_ok or not bashrc_ok:
        raise SsmError(
            f"Session Manager must source the {as_user} login/interactive bash shell "
            "and ~/.bashrc via "
            f"{session_document_name} shellProfile.linux."
        )
    if not _shell_profile_enters_user_home(linux_shell_profile, as_user=as_user):
        expected_profile = _session_shell_profile(as_user)
        raise SsmError(
            f"Session Manager must cd to {_remote_user_home(as_user)} before starting the "
            f"{as_user} login shell "
            f"via {session_document_name} shellProfile.linux. Expected a shell profile "
            f"like: {expected_profile!r}."
        )


def _shell_profile_enters_user_home(shell_profile: str, *, as_user: str) -> bool:
    normalized = shell_profile.replace('"', "").replace("'", "")
    return any(
        marker in normalized
        for marker in (
            f"cd {_remote_user_home(as_user)}",
            "cd ~",
            "cd $HOME",
            "cd ${HOME}",
        )
    )


def ensure_ubuntu_session_preferences(
    region: str,
    *,
    profile: Optional[str] = None,
) -> None:
    """Validate that Session Manager shell sessions land in the ubuntu login shell."""
    ensure_session_preferences(region, profile=profile, as_user=DEFAULT_REMOTE_USER)


def ensure_session_preferences(
    region: str,
    *,
    profile: Optional[str] = None,
    as_user: str = DEFAULT_REMOTE_USER,
    session_document_name: str = DEFAULT_SESSION_DOCUMENT_NAME,
) -> None:
    """Validate that Session Manager shell sessions land in a supported login shell."""
    _require_session_preferences(
        region, profile=profile, as_user=as_user,
        session_document_name=session_document_name,
    )


def require_session_document_name(value: str) -> str:
    """Require an explicit plain SSM document name, without discovery."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{3,128}", value):
        raise SsmError("Session document name must contain 3-128 letters, digits, '_', '.' or '-'.")
    return value


def _disable_local_software_flow_control() -> None:
    """Let interactive tools receive Ctrl-S/Ctrl-Q through the local terminal."""
    if not os.isatty(0):
        return
    try:
        result = subprocess.run(
            ["stty", "-ixon", "-ixoff"],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise SsmError("stty not found on PATH; unable to prepare local terminal.") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown error"
        raise SsmError(f"Unable to disable local terminal software flow control: {detail}")


def _start_local_software_flow_control_guard() -> subprocess.Popen[str] | None:
    """Keep local XON/XOFF disabled while Session Manager initializes the PTY."""
    if not os.isatty(0):
        return None
    script = (
        "import os, subprocess, sys, time; "
        "parent = int(sys.argv[1]); "
        "cmd = ['stty', '-ixon', '-ixoff']; "
        "devnull = subprocess.DEVNULL; "
        "\nwhile True:\n"
        "    try:\n"
        "        os.kill(parent, 0)\n"
        "    except OSError:\n"
        "        break\n"
        "    try:\n"
        "        with open('/dev/tty', 'rb', buffering=0) as tty:\n"
        "            subprocess.run(cmd, stdin=tty, stdout=devnull, stderr=devnull)\n"
        "    except Exception:\n"
        "        pass\n"
        "    time.sleep(0.1)\n"
    )
    return subprocess.Popen(
        [sys.executable, "-c", script, str(os.getpid())],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )


def start_session(
    instance_id: str,
    region: str,
    *,
    profile: Optional[str] = None,
    as_user: str = AUTO_REMOTE_USER,
    replace_process: bool = False,
    session_document_name: str = DEFAULT_SESSION_DOCUMENT_NAME,
) -> int:
    """Start an interactive Session Manager shell."""
    session_document_name = require_session_document_name(session_document_name)
    as_user = resolve_remote_user(
        instance_id,
        region,
        profile=profile,
        as_user=as_user,
    )
    require_session_manager_plugin()
    ensure_session_preferences(
        region, profile=profile, as_user=as_user,
        session_document_name=session_document_name,
    )
    _disable_local_software_flow_control()
    flow_control_guard = _start_local_software_flow_control_guard()
    cmd = [
        "aws",
        "ssm",
        "start-session",
        "--region",
        region,
        "--target",
        instance_id,
        "--document-name",
        session_document_name,
    ]
    env = _build_env(profile=profile, region=region)
    if replace_process:
        try:
            os.execvpe(cmd[0], cmd, env)
        except FileNotFoundError as exc:
            if flow_control_guard is not None:
                flow_control_guard.terminate()
            raise SsmError("aws CLI not found on PATH.") from exc
        except OSError as exc:
            if flow_control_guard is not None:
                flow_control_guard.terminate()
            raise SsmError(f"Unable to start Session Manager session: {exc}") from exc
    try:
        result = subprocess.run(cmd, env=env)
        return int(result.returncode)
    finally:
        if flow_control_guard is not None:
            flow_control_guard.terminate()
            try:
                flow_control_guard.wait(timeout=2)
            except subprocess.TimeoutExpired:
                flow_control_guard.kill()
