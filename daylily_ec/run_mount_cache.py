"""Streaming HSM cache release inside DYEC's import-only run namespace."""

from __future__ import annotations

import fnmatch
import base64
import json
import os
import re
import shlex
import shutil
import stat
import sys
from datetime import datetime, timezone
import subprocess
import zlib
from pathlib import Path
from typing import Any, Mapping, Sequence

from daylily_ec.run_mounts import CACHE_WRITEBACK_MARKERS, HEADNODE_RUN_MOUNT_ROOT, RunMountError
from daylily_ec.sequencing_data import SEQUENCING_ROOT

SEQUENCING_HELPER = "/usr/local/sbin/daylily-sequencing-inputs"
# FSx rejects multi-inode requests with E2BIG; use the live-proven bound.
MAX_BATCH_FILES = 1
MAX_BATCH_BYTES = 32768
# Rapid pressure relief: evict material resident data before tiny imported stubs.
RAPID_CACHE_MIN_BYTES = 1024 * 1024
REMOTE_RELEASE_SCHEMA = "dyec.mounts.release_cache.remote.v1"
REMOTE_RELEASE_MARKER = "__DYEC_REMOTE_CACHE_RELEASE__="


class RemoteCacheReleaseError(RunMountError):
    """Carry a typed remote receipt through the CLI error boundary."""

    def __init__(self, message: str, receipt: Mapping[str, Any]) -> None:
        super().__init__(message)
        self.receipt = dict(receipt)


def _mount_points() -> list[tuple[Path, str]]:
    """Read only the kernel mount table; never enumerate DRAs or data files."""
    result = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        left, right = line.split(" - ", 1)
        fields = left.split()
        target = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
        result.append((Path(target), right.split()[0]))
    return result


def _same_lustre_mount(path: Path, mounts: Sequence[tuple[Path, str]], expected: Path) -> None:
    covering = [(p, kind) for p, kind in mounts if path.is_relative_to(p)]
    if not covering:
        raise RunMountError(f"No kernel mount covers {path}.")
    point, kind = max(covering, key=lambda item: len(item[0].parts))
    if point != expected or kind != "lustre":
        raise RunMountError(f"Refusing non-FSx or nested mount at {path}: {point} ({kind}).")


def _guard_directory(path: Path, allowed: Path, mounts: Sequence[tuple[Path, str]]) -> None:
    if not path.is_relative_to(allowed) or path.resolve(strict=True) != path:
        raise RunMountError(f"Directory must stay within {allowed} without symlinks: {path}")
    if not path.is_dir():
        raise RunMountError(f"A directory is required: {path}")
    _same_lustre_mount(path, mounts, allowed if allowed == Path(SEQUENCING_ROOT) else allowed.parent)
    # Markers also protect explicit out-of-band writable directories. DYEC itself
    # forbids writable DRAs anywhere under this reserved namespace.
    current = path
    while current.is_relative_to(allowed):
        for marker in CACHE_WRITEBACK_MARKERS:
            if os.path.lexists(current / marker):
                raise RunMountError(f"Refusing writable run data marked by {current / marker}.")
        if current == allowed:
            break
        current = current.parent


def release_run_cache(directory: str, *, patterns: Sequence[str] = ()) -> dict:
    """Release cached input files immediately, with large resident files first.

    Run on the headnode. Pattern arguments are basename globs which only narrow
    the selected files. Reserved input roots are not user-configurable.
    """
    requested = Path(directory)
    modern = requested.is_relative_to(Path(SEQUENCING_ROOT))
    allowed = Path(SEQUENCING_ROOT if modern else HEADNODE_RUN_MOUNT_ROOT)
    if (not requested.is_absolute() or ".." in requested.parts
            or (requested == allowed and not modern) or not requested.is_relative_to(allowed)):
        raise RunMountError("Specify a sequencing input file/directory or the shared sequencing root.")
    if any(not p or "/" in p or "\\" in p or "\0" in p for p in patterns):
        raise RunMountError("--pattern must be a nonempty filename glob, without path separators.")
    mounts = _mount_points()
    _guard_directory(requested if requested.is_dir() and not requested.is_symlink() else requested.parent, allowed, mounts)
    lfs = shutil.which("lfs")
    sudo = shutil.which("sudo")
    if not lfs or not sudo:
        raise RunMountError("Run this command on the FSx headnode with lfs and sudo installed.")
    if modern:
        check = subprocess.run([sudo, "-n", SEQUENCING_HELPER, "check"], capture_output=True, text=True, timeout=30)
        if check.returncode:
            raise RunMountError(f"Sequencing private-view verification failed: {check.stderr.strip()}")
    payload = {
        "schema_version": "dyec.mounts.release_cache.v2",
        "operation": "release-cache",
        "ok": True,
        "directory": str(requested),
        "recursive": requested.is_dir(),
        "patterns": list(patterns),
        "selection": "all_regular_files",
        "files_accepted": 0,
        "unconfirmed_batch_files": 0,
        "skipped_links": 0,
        "skipped_special_files": 0,
        "batches_accepted": 0,
        "release_policy": "streaming_large_cached_first",
        "priority_min_allocated_bytes": RAPID_CACHE_MIN_BYTES,
        "skipped_uncached_files": 0,
        "observed_allocated_bytes_decrease": 0,
        "files_with_remaining_allocated_blocks": 0,
        "progress_stream": "stderr_jsonl",
        "space_semantics": "per_file_observed_blocks_not_net_filesystem_free_space",
    }
    batch: list[str] = []
    batch_bytes = 0

    def progress(event: str, **values: Any) -> None:
        print(json.dumps({
            "schema_version": "dyec.mounts.release_cache.progress.v1",
            "event": event, "observed_at": datetime.now(timezone.utc).isoformat(),
            **values,
        }, sort_keys=True), file=sys.stderr, flush=True)

    def flush() -> None:
        nonlocal batch_bytes
        if not batch:
            return
        # Recheck immediately before dispatch: never follow a moved path into a
        # writable analysis tree, or release an inode hardlinked outside it.
        for name in batch:
            p = Path(name)
            _guard_directory(p.parent, allowed, mounts)
            st = p.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise RunMountError(f"Read file changed type or link count before release: {p}")
            _same_lustre_mount(p, mounts, allowed if modern else allowed.parent)
        path = Path(batch[0])
        before = path.lstat().st_blocks * 512
        progress("release_started", path=str(path), allocated_bytes_before=before)
        result = subprocess.run(
            ([sudo, "-n", SEQUENCING_HELPER, "release", *batch] if modern
             else [sudo, "-n", lfs, "hsm_release", *batch]),
            capture_output=True, text=True, timeout=120, check=False,
        )
        if result.returncode:
            raise RunMountError(
                f"lfs hsm_release exited {result.returncode}; batch of {len(batch)} files "
                f"starting at {batch[0]}: {(result.stderr or result.stdout).strip()[-2000:]}"
            )
        after = path.lstat().st_blocks * 512
        observed_decrease = max(0, before - after)
        payload["observed_allocated_bytes_decrease"] += observed_decrease
        payload["files_with_remaining_allocated_blocks"] += int(after > 0)
        progress("release_accepted", path=str(path), allocated_bytes_before=before,
                 allocated_bytes_after=after, observed_allocated_bytes_decrease=observed_decrease,
                 cumulative_observed_allocated_bytes_decrease=payload["observed_allocated_bytes_decrease"])
        payload["files_accepted"] += len(batch)
        payload["batches_accepted"] += 1
        batch.clear()
        batch_bytes = 0

    def walk_error(error: OSError) -> None:
        raise error

    try:
        recursive = requested.is_dir() and not requested.is_symlink()
        # Stream releases during discovery; never inventory/sort the whole tree first.
        # The second metadata-only pass retains small-file/format coverage while
        # avoiding thousands of helper launches before reaching resident read data.
        for phase in (("large", "small") if recursive else ("file",)):
            progress("phase_started", phase=phase, directory=str(requested))
            entries = (os.walk(requested, followlinks=False, onerror=walk_error)
                       if recursive else [(str(requested.parent), [], [requested.name])])
            count_skips = phase != "small"
            for base, dirs, files in entries:
                parent = Path(base)
                _guard_directory(parent, allowed, mounts)
                for name in dirs[:]:
                    child = parent / name
                    if child.is_symlink():
                        dirs.remove(name)
                        if count_skips:
                            payload["skipped_links"] += 1
                    else:
                        _guard_directory(child, allowed, mounts)
                for name in files:
                    if patterns and not any(fnmatch.fnmatchcase(name, pat) for pat in patterns):
                        continue
                    path = parent / name
                    st = path.lstat()
                    if stat.S_ISLNK(st.st_mode) or st.st_nlink != 1:
                        if count_skips:
                            payload["skipped_links"] += 1
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        if count_skips:
                            payload["skipped_special_files"] += 1
                        continue
                    allocated = st.st_blocks * 512
                    if allocated == 0:
                        if count_skips:
                            payload["skipped_uncached_files"] += 1
                        continue
                    if phase == "large" and allocated < RAPID_CACHE_MIN_BYTES:
                        continue
                    if phase == "small" and allocated >= RAPID_CACHE_MIN_BYTES:
                        continue
                    _same_lustre_mount(path, mounts, allowed if modern else allowed.parent)
                    size = len(os.fsencode(path)) + 1
                    if size > MAX_BATCH_BYTES:
                        raise RunMountError(f"Input path exceeds the release request limit: {path}")
                    batch.append(str(path))
                    batch_bytes = size
                    flush()  # Dispatch now, not at end-of-directory or end-of-traversal.
    except (OSError, RunMountError, subprocess.SubprocessError) as exc:
        payload["ok"] = False
        payload["unconfirmed_batch_files"] = len(batch)
        payload["error"] = str(exc)
        progress("release_failed", error=str(exc), unconfirmed_batch_files=len(batch))
    progress("complete", receipt=payload)
    return payload


def _runtime_identity() -> dict[str, Any]:
    """Resolve the exact release identity reported by this DYEC executable."""

    from daylily_ec.versioning import get_release_version
    from daylily_ec.version_policy import check_version, strict_version_checks

    version = get_release_version()
    source_root = Path(__file__).resolve().parents[1]
    if (source_root / ".git").exists():
        commands = {
            "tag_type": ["git", "-C", str(source_root), "cat-file", "-t", f"refs/tags/{version}"],
            "head": ["git", "-C", str(source_root), "rev-parse", "HEAD"],
            "tag_commit": [
                "git", "-C", str(source_root), "rev-parse", f"refs/tags/{version}^{{commit}}",
            ],
            "status": [
                "git", "-C", str(source_root), "status", "--porcelain", "--untracked-files=all",
            ],
        }
        results = {
            name: subprocess.run(command, capture_output=True, text=True, check=False, timeout=30)
            for name, command in commands.items()
        }
        if (results["head"].returncode or results["status"].returncode
                or results["status"].stdout.strip()):
            raise RunMountError("Remote cache release requires an identified, clean DYEC source checkout.")
        check_version(
            not results["tag_type"].returncode and not results["tag_commit"].returncode
            and results["tag_type"].stdout.strip() == "tag"
            and results["head"].stdout.strip().lower()
            == results["tag_commit"].stdout.strip().lower(),
            "Remote cache release source does not match an exact annotated DYEC release: " + version,
            error_type=RunMountError,
        )
    return {
        "schema_version": "dyec.runtime.request.v1",
        "dyec_version": version,
        "dyec_strict": strict_version_checks(),
    }


def _remote_release_script(
    *,
    directory: str,
    patterns: Sequence[str],
    expected_runtime: Mapping[str, Any],
    expected_fsx_file_system_id: str,
    expected_fsx_mount_name: str,
) -> str:
    """Build the bounded Ubuntu headnode request around the local release implementation."""

    from daylily_ec.headnode_receipts import build_runtime_identity_script

    request = {
        "directory": directory,
        "patterns": list(patterns),
        "expected_runtime": dict(expected_runtime),
        "expected_fsx_file_system_id": expected_fsx_file_system_id,
        "expected_fsx_mount_name": expected_fsx_mount_name,
    }
    request_json = json.dumps(request, sort_keys=True, separators=(",", ":"))
    runtime_probe = build_runtime_identity_script().rstrip()
    return f'''set -euo pipefail
runtime_identity="$(
{runtime_probe}
)"
printf '%s\n' "$runtime_identity"
export DAYLILY_REMOTE_RUNTIME_IDENTITY="$runtime_identity"
python3 - <<'PY'
import json
import os
import pwd
import subprocess
import sys

SCHEMA = {REMOTE_RELEASE_SCHEMA!r}
MARKER = {REMOTE_RELEASE_MARKER!r}
request = json.loads({request_json!r})
payload = {{
    "schema_version": SCHEMA,
    "ok": False,
    "phase": "preflight",
    "request": request,
    "runtime": None,
    "mount": None,
    "release": None,
}}
try:
    from daylily_ec.headnode_receipts import parse_runtime_identity
    from daylily_ec.run_mount_cache import release_run_cache

    user = pwd.getpwuid(os.geteuid()).pw_name
    if user != "ubuntu":
        raise RuntimeError(f"Remote cache release requires ubuntu; resolved {{user!r}}.")

    runtime = parse_runtime_identity(os.environ.get("DAYLILY_REMOTE_RUNTIME_IDENTITY"))
    payload["runtime"] = runtime
    if runtime.get("dyec_version") != request["expected_runtime"].get("dyec_version"):
        message = ("Headnode DYEC version mismatch: expected="
                   + str(request["expected_runtime"].get("dyec_version"))
                   + " actual=" + str(runtime.get("dyec_version")))
        if request["expected_runtime"].get("dyec_strict"):
            raise RuntimeError(message)
        payload.setdefault("version_warnings", []).append(message)
        print("!!! DYEC VERSION WARNING — CONTINUING !!! " + message
              + "; compatibility UNVERIFIED; use --dyec-strict to fail.", file=sys.stderr, flush=True)

    mount_process = subprocess.run(
        ["findmnt", "--noheadings", "--nofsroot", "--output", "FSTYPE,SOURCE", "--target", request["directory"]],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    fields = mount_process.stdout.strip().split(None, 1)
    if mount_process.returncode or len(fields) != 2:
        raise RuntimeError("Unable to resolve the target filesystem mount identity.")
    filesystem_type, source = fields
    payload["mount"] = {{"filesystem_type": filesystem_type, "source": source}}
    expected_source_suffix = ":/" + request["expected_fsx_mount_name"]
    if (
        filesystem_type != "lustre"
        or not source.endswith(expected_source_suffix)
    ):
        raise RuntimeError("Target path does not resolve to the expected FSx filesystem identity.")

    payload["phase"] = "release"
    release = release_run_cache(request["directory"], patterns=request["patterns"])
    payload["release"] = release
    payload["ok"] = bool(release.get("ok"))
    if not payload["ok"]:
        payload["error"] = str(release.get("error") or "Cache release was not accepted.")
except Exception as exc:
    payload["error"] = str(exc)
print(MARKER + json.dumps(payload, sort_keys=True, separators=(",", ":")))
PY'''


def _parse_remote_release(stdout: object) -> dict[str, Any]:
    matches = [
        line[len(REMOTE_RELEASE_MARKER) :]
        for line in str(stdout or "").splitlines()
        if line.startswith(REMOTE_RELEASE_MARKER)
    ]
    if len(matches) != 1:
        raise RunMountError("Remote cache release receipt marker was not returned exactly once.")
    try:
        payload = json.loads(matches[0])
    except json.JSONDecodeError as exc:
        raise RunMountError("Remote cache release receipt is not valid JSON.") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != REMOTE_RELEASE_SCHEMA:
        raise RunMountError("Remote cache release receipt schema is invalid.")
    return payload


def _transport_failure_receipt(
    request: Mapping[str, Any],
    resolved: Mapping[str, Any],
    *,
    error: BaseException,
) -> dict[str, Any]:
    """Preserve the original mutation command id when completion is ambiguous."""

    from daylily_ec.aws.ssm import SsmCommandFailedError

    command_id = None
    status = "NOT_STARTED"
    response_code = None
    result = "FAILED_BEFORE_REMOTE_RECEIPT"
    instance_id = resolved.get("headnode_instance_id")
    if isinstance(error, SsmCommandFailedError):
        command_id = error.result.command_id
        instance_id = error.result.instance_id
        status = error.result.status
        response_code = error.result.response_code
        result = "SSM_FAILED"
    elif isinstance(error, TimeoutError):
        match = re.search(r"SSM command '([^']+)'", str(error))
        command_id = match.group(1) if match else None
        status = "UNKNOWN"
        result = "AMBIGUOUS_TIMEOUT"
    ssm = {
        "command_id": command_id,
        "instance_id": instance_id,
        "status": status,
        "response_code": response_code,
        "result": result,
    }
    if command_id:
        ssm["recovery"] = _recovery_command(request, command_id)
    return {
        "schema_version": REMOTE_RELEASE_SCHEMA,
        "operation": "release-cache",
        "ok": False,
        "request": dict(request),
        "resolved": dict(resolved),
        "ssm": ssm,
        "release": None,
        "error": str(error),
    }


def _recovery_command(request: Mapping[str, Any], command_id: str) -> str:
    argv = [
        "dyec",
        "--json",
        "mounts",
        "release-cache",
        str(request["path"]),
        "--remote",
        "--profile",
        str(request["profile"]),
        "--region",
        str(request["region"]),
        "--cluster",
        str(request["cluster"]),
        "--expected-headnode-instance-id",
        str(request["expected_headnode_instance_id"]),
        "--expected-fsx-file-system-id",
        str(request["expected_fsx_file_system_id"]),
        "--timeout-seconds",
        str(request["timeout_seconds"]),
        "--receipt-command-id",
        command_id,
    ]
    for pattern in request.get("patterns") or ():
        argv.extend(("--pattern", str(pattern)))
    if (request.get("expected_runtime") or {}).get("dyec_strict"):
        argv.insert(1, "--dyec-strict")
    return shlex.join(argv)


def _lossless_output_directory(stdout: str) -> str:
    """Read the wrapper descriptor only to route into the existing verified decoder."""

    from daylily_ec.aws.ssm import (
        LOSSLESS_OUTPUT_MANIFEST_MARKER,
        LOSSLESS_OUTPUT_PACKET_MARKER,
    )

    rows = stdout.splitlines()
    packet_rows = [row[len(LOSSLESS_OUTPUT_PACKET_MARKER) :] for row in rows if row.startswith(LOSSLESS_OUTPUT_PACKET_MARKER)]
    manifest_rows = [row[len(LOSSLESS_OUTPUT_MANIFEST_MARKER) :] for row in rows if row.startswith(LOSSLESS_OUTPUT_MANIFEST_MARKER)]
    if len(packet_rows) + len(manifest_rows) != 1:
        raise RunMountError("Original SSM command has no single lossless-output descriptor.")
    try:
        if packet_rows:
            payload = json.loads(zlib.decompress(base64.b64decode(packet_rows[0], validate=True)))
        else:
            payload = json.loads(manifest_rows[0])
        stdout_path = str((payload.get("stdout") or {}).get("path") or "")
        stderr_path = str((payload.get("stderr") or {}).get("path") or "")
    except Exception as exc:
        raise RunMountError("Original SSM lossless-output descriptor is invalid.") from exc
    output_directory = str(Path(stdout_path).parent)
    if (
        not re.fullmatch(r"/tmp/daylily-ssm-output-[0-9a-f]{32}", output_directory)
        or stdout_path != output_directory + "/stdout"
        or stderr_path != output_directory + "/stderr"
    ):
        raise RunMountError("Original SSM lossless-output paths are invalid.")
    return output_directory


def _retrieve_existing_command_result(
    *,
    command_id: str,
    instance_id: str,
    profile: str,
    region: str,
    cluster: str,
    timeout_seconds: int,
):
    """Retrieve one original run_shell result without submitting its payload again."""

    from daylily_ec.aws.ssm import (
        PENDING_STATUSES,
        SUCCESS_STATUS,
        SsmCommandResult,
        _build_boto_session,
        _decode_lossless_output_packet,
        _fetch_lossless_output_file,
        _parse_lossless_output_manifest,
    )

    if not re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        command_id,
    ):
        raise RunMountError("--receipt-command-id must be one SSM command UUID.")
    client = _build_boto_session(profile=profile, region=region).client("ssm")
    commands = client.list_commands(CommandId=command_id).get("Commands") or []
    if len(commands) != 1:
        raise RunMountError("Original cache-release SSM command was not found exactly once.")
    command = commands[0]
    if (
        str(command.get("Comment") or "") != f"DYEC release sequencing cache for {cluster}"
        or list(command.get("InstanceIds") or []) != [instance_id]
    ):
        raise RunMountError("SSM command id does not identify this cluster's cache-release operation.")
    invocation = client.get_command_invocation(CommandId=command_id, InstanceId=instance_id)
    status = str(invocation.get("Status") or "")
    response_code = int(invocation.get("ResponseCode") or 0)
    if status in PENDING_STATUSES:
        return SsmCommandResult(command_id, instance_id, status, response_code, "", "")
    transport_stdout = str(invocation.get("StandardOutputContent") or "")
    transport_stderr = str(invocation.get("StandardErrorContent") or "")
    if status != SUCCESS_STATUS or response_code != 0:
        return SsmCommandResult(
            command_id, instance_id, status, response_code, transport_stdout, transport_stderr
        )

    output_directory = _lossless_output_directory(transport_stdout)
    inline = _decode_lossless_output_packet(
        transport_stdout,
        output_directory=output_directory,
    )
    if inline is not None:
        manifest, stdout_bytes, stderr_bytes = inline
    else:
        manifest = _parse_lossless_output_manifest(
            transport_stdout,
            output_directory=output_directory,
        )
        stdout_descriptor = manifest["stdout"]
        stderr_descriptor = manifest["stderr"]
        stdout_bytes = _fetch_lossless_output_file(
            instance_id=instance_id,
            client=client,
            path=str(stdout_descriptor["path"]),
            byte_count=int(stdout_descriptor["bytes"]),
            sha256=str(stdout_descriptor["sha256"]),
            as_user="ubuntu",
            timeout=timeout_seconds,
            poll_interval=0.25,
            require_startup_success=True,
        )
        stderr_bytes = _fetch_lossless_output_file(
            instance_id=instance_id,
            client=client,
            path=str(stderr_descriptor["path"]),
            byte_count=int(stderr_descriptor["bytes"]),
            sha256=str(stderr_descriptor["sha256"]),
            as_user="ubuntu",
            timeout=timeout_seconds,
            poll_interval=0.25,
            require_startup_success=True,
        )
    return SsmCommandResult(
        command_id=command_id,
        instance_id=instance_id,
        status=SUCCESS_STATUS if int(manifest["exit_code"]) == 0 else "Failed",
        response_code=int(manifest["exit_code"]),
        stdout=stdout_bytes.decode("utf-8", errors="surrogateescape"),
        stderr=stderr_bytes.decode("utf-8", errors="surrogateescape"),
    )


def _compose_remote_receipt(
    *,
    request: Mapping[str, Any],
    resolved: Mapping[str, Any],
    result: Any,
    remote: Mapping[str, Any],
    reconciled: bool,
) -> dict[str, Any]:
    from daylily_ec.version_policy import check_version
    for warning in remote.get("version_warnings") or []:
        check_version(False, str(warning), error_type=RunMountError)
    expected_remote_request = {
        "directory": request["path"],
        "patterns": list(request.get("patterns") or ()),
        "expected_runtime": request["expected_runtime"],
        "expected_fsx_file_system_id": request["expected_fsx_file_system_id"],
        "expected_fsx_mount_name": resolved["fsx_mount_name"],
    }
    original_request = remote.get("request")
    if not isinstance(original_request, Mapping) or {
        key: value for key, value in original_request.items() if key != "expected_runtime"
    } != {
        key: value for key, value in expected_remote_request.items() if key != "expected_runtime"
    }:
        raise RunMountError("Remote cache release receipt does not match the exact request.")
    original_runtime = original_request.get("expected_runtime") or {}
    check_version(
        original_runtime.get("dyec_version") == request["expected_runtime"].get("dyec_version"),
        "Original cache-release request DYEC version differs from reconciliation: "
        f"original={original_runtime.get('dyec_version')!r} current={request['expected_runtime'].get('dyec_version')!r}",
        error_type=RunMountError,
    )
    receipt = {
        "schema_version": REMOTE_RELEASE_SCHEMA,
        "operation": "release-cache",
        "ok": bool(remote.get("ok")),
        "request": dict(request),
        "original_remote_request": dict(original_request),
        "resolved": {**dict(resolved), "runtime": remote.get("runtime")},
        "ssm": {
            "command_id": result.command_id,
            "instance_id": result.instance_id,
            "status": result.status,
            "response_code": result.response_code,
            "result": "SUCCEEDED" if remote.get("ok") else "REMOTE_REJECTED",
            "reconciled": reconciled,
        },
        "release": remote.get("release"),
    }
    if not receipt["ok"]:
        receipt["error"] = str(remote.get("error") or "Remote cache release failed.")
    return receipt


def _completed_receipt_failure(
    request: Mapping[str, Any],
    resolved: Mapping[str, Any],
    *,
    result: Any,
    error: BaseException,
) -> dict[str, Any]:
    return {
        "schema_version": REMOTE_RELEASE_SCHEMA,
        "operation": "release-cache",
        "ok": False,
        "request": dict(request),
        "resolved": dict(resolved),
        "ssm": {
            "command_id": result.command_id,
            "instance_id": result.instance_id,
            "status": result.status,
            "response_code": result.response_code,
            "result": "INVALID_REMOTE_RECEIPT",
            "recovery": _recovery_command(request, result.command_id),
        },
        "release": None,
        "error": str(error),
    }


def release_run_cache_remote(
    directory: str,
    *,
    patterns: Sequence[str],
    profile: str,
    region: str,
    cluster: str,
    expected_headnode_instance_id: str,
    expected_fsx_file_system_id: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    """Release cache through the exact cluster headnode with typed identity evidence."""

    from daylily_ec.aws.ssm import (
        resolve_headnode_instance_id,
        resolve_remote_user,
        run_shell,
        wait_for_ssm_online,
    )
    from daylily_ec.run_mounts import (
        _build_fsx_client,
        describe_fsx_file_system,
        resolve_fsx_file_system_id,
    )

    values = {
        "profile": profile,
        "region": region,
        "cluster": cluster,
        "expected_headnode_instance_id": expected_headnode_instance_id,
        "expected_fsx_file_system_id": expected_fsx_file_system_id,
    }
    if any(not str(value or "").strip() for value in values.values()):
        raise RunMountError("Remote cache release requires explicit profile, region, cluster, expected headnode, and expected FSx identities.")
    if not re.fullmatch(r"i-[0-9a-f]+", expected_headnode_instance_id):
        raise RunMountError("Expected headnode instance id is invalid.")
    if not re.fullmatch(r"fs-[0-9a-f]+", expected_fsx_file_system_id):
        raise RunMountError("Expected FSx filesystem id is invalid.")
    if timeout_seconds <= 0:
        raise RunMountError("Remote cache release timeout must be positive.")

    expected_runtime = _runtime_identity()
    request = {
        "path": directory,
        "patterns": list(patterns),
        "timeout_seconds": timeout_seconds,
        "profile": profile,
        "region": region,
        "cluster": cluster,
        "expected_headnode_instance_id": expected_headnode_instance_id,
        "expected_fsx_file_system_id": expected_fsx_file_system_id,
        "expected_runtime": expected_runtime,
    }
    resolved: dict[str, Any] = {
        "profile": profile,
        "region": region,
        "cluster": cluster,
        "headnode_instance_id": None,
        "fsx_file_system_id": None,
        "fsx_mount_name": None,
        "remote_user": None,
        "runtime": None,
    }
    try:
        target = resolve_headnode_instance_id(cluster, region, profile=profile)
        resolved["headnode_instance_id"] = target.instance_id
        if target.instance_id != expected_headnode_instance_id:
            raise RunMountError("Resolved headnode instance does not match --expected-headnode-instance-id.")

        fsx_client = _build_fsx_client(region=region, profile=profile)
        fsx_file_system_id = resolve_fsx_file_system_id(fsx_client, cluster)
        resolved["fsx_file_system_id"] = fsx_file_system_id
        if fsx_file_system_id != expected_fsx_file_system_id:
            raise RunMountError("Resolved FSx filesystem does not match --expected-fsx-file-system-id.")
        filesystem = describe_fsx_file_system(fsx_client, fsx_file_system_id)
        mount_name = str((filesystem.get("LustreConfiguration") or {}).get("MountName") or "")
        if not mount_name:
            raise RunMountError("Resolved FSx filesystem has no Lustre mount identity.")
        resolved["fsx_mount_name"] = mount_name

        remote_user = resolve_remote_user(
            target.instance_id,
            region,
            profile=profile,
            as_user="auto",
        )
        if remote_user != "ubuntu":
            raise RunMountError("Remote cache release requires an Ubuntu headnode.")
        resolved["remote_user"] = remote_user

        wait_for_ssm_online(
            target.instance_id,
            region,
            profile=profile,
            timeout=min(timeout_seconds, 120),
        )
        result = run_shell(
            target.instance_id,
            region,
            _remote_release_script(
                directory=directory,
                patterns=patterns,
                expected_runtime=expected_runtime,
                expected_fsx_file_system_id=expected_fsx_file_system_id,
                expected_fsx_mount_name=mount_name,
            ),
            profile=profile,
            as_user="ubuntu",
            timeout=timeout_seconds,
            comment=f"DYEC release sequencing cache for {cluster}",
        )
        try:
            remote = _parse_remote_release(result.stdout)
            receipt = _compose_remote_receipt(
                request=request,
                resolved=resolved,
                result=result,
                remote=remote,
                reconciled=False,
            )
        except Exception as exc:
            receipt = _completed_receipt_failure(request, resolved, result=result, error=exc)
            raise RemoteCacheReleaseError(str(exc), receipt) from exc
        if not receipt["ok"]:
            raise RemoteCacheReleaseError(str(receipt["error"]), receipt)
        return receipt
    except RemoteCacheReleaseError:
        raise
    except Exception as exc:
        receipt = _transport_failure_receipt(request, resolved, error=exc)
        raise RemoteCacheReleaseError(str(exc), receipt) from exc


def reconcile_run_cache_remote(
    directory: str,
    *,
    patterns: Sequence[str],
    profile: str,
    region: str,
    cluster: str,
    expected_headnode_instance_id: str,
    expected_fsx_file_system_id: str,
    timeout_seconds: int,
    receipt_command_id: str,
) -> dict[str, Any]:
    """Recover the typed result of one original release without executing it again."""

    from daylily_ec.aws.ssm import resolve_headnode_instance_id, resolve_remote_user
    from daylily_ec.run_mounts import (
        _build_fsx_client,
        describe_fsx_file_system,
        resolve_fsx_file_system_id,
    )

    expected_runtime = _runtime_identity()
    request = {
        "path": directory,
        "patterns": list(patterns),
        "timeout_seconds": timeout_seconds,
        "profile": profile,
        "region": region,
        "cluster": cluster,
        "expected_headnode_instance_id": expected_headnode_instance_id,
        "expected_fsx_file_system_id": expected_fsx_file_system_id,
        "expected_runtime": expected_runtime,
    }
    resolved: dict[str, Any] = {
        "profile": profile,
        "region": region,
        "cluster": cluster,
        "headnode_instance_id": None,
        "fsx_file_system_id": None,
        "fsx_mount_name": None,
        "remote_user": None,
        "runtime": None,
    }
    try:
        if timeout_seconds <= 0:
            raise RunMountError("Remote cache release timeout must be positive.")
        if not re.fullmatch(r"i-[0-9a-f]+", expected_headnode_instance_id):
            raise RunMountError("Expected headnode instance id is invalid.")
        if not re.fullmatch(r"fs-[0-9a-f]+", expected_fsx_file_system_id):
            raise RunMountError("Expected FSx filesystem id is invalid.")

        target = resolve_headnode_instance_id(cluster, region, profile=profile)
        resolved["headnode_instance_id"] = target.instance_id
        if target.instance_id != expected_headnode_instance_id:
            raise RunMountError("Resolved headnode instance does not match --expected-headnode-instance-id.")
        fsx_client = _build_fsx_client(region=region, profile=profile)
        fsx_file_system_id = resolve_fsx_file_system_id(fsx_client, cluster)
        resolved["fsx_file_system_id"] = fsx_file_system_id
        if fsx_file_system_id != expected_fsx_file_system_id:
            raise RunMountError("Resolved FSx filesystem does not match --expected-fsx-file-system-id.")
        filesystem = describe_fsx_file_system(fsx_client, fsx_file_system_id)
        mount_name = str((filesystem.get("LustreConfiguration") or {}).get("MountName") or "")
        if not mount_name:
            raise RunMountError("Resolved FSx filesystem has no Lustre mount identity.")
        resolved["fsx_mount_name"] = mount_name
        remote_user = resolve_remote_user(
            target.instance_id,
            region,
            profile=profile,
            as_user="auto",
        )
        if remote_user != "ubuntu":
            raise RunMountError("Remote cache release requires an Ubuntu headnode.")
        resolved["remote_user"] = remote_user

        result = _retrieve_existing_command_result(
            command_id=receipt_command_id,
            instance_id=target.instance_id,
            profile=profile,
            region=region,
            cluster=cluster,
            timeout_seconds=timeout_seconds,
        )
        if result.status != "Success" or result.response_code != 0:
            receipt = {
                "schema_version": REMOTE_RELEASE_SCHEMA,
                "operation": "release-cache",
                "ok": False,
                "request": request,
                "resolved": resolved,
                "ssm": {
                    "command_id": result.command_id,
                    "instance_id": result.instance_id,
                    "status": result.status,
                    "response_code": result.response_code,
                    "result": "PENDING" if result.status in {"Pending", "InProgress", "Delayed"} else "SSM_FAILED",
                    "reconciled": True,
                },
                "release": None,
                "error": "Original cache-release command is not successfully terminal.",
            }
            raise RemoteCacheReleaseError(str(receipt["error"]), receipt)
        try:
            remote = _parse_remote_release(result.stdout)
            receipt = _compose_remote_receipt(
                request=request,
                resolved=resolved,
                result=result,
                remote=remote,
                reconciled=True,
            )
        except Exception as exc:
            receipt = _completed_receipt_failure(request, resolved, result=result, error=exc)
            receipt["ssm"]["reconciled"] = True
            raise RemoteCacheReleaseError(str(exc), receipt) from exc
        if not receipt["ok"]:
            raise RemoteCacheReleaseError(str(receipt["error"]), receipt)
        return receipt
    except RemoteCacheReleaseError:
        raise
    except Exception as exc:
        receipt = {
            "schema_version": REMOTE_RELEASE_SCHEMA,
            "operation": "release-cache",
            "ok": False,
            "request": request,
            "resolved": resolved,
            "ssm": {
                "command_id": receipt_command_id,
                "instance_id": resolved.get("headnode_instance_id"),
                "status": "UNKNOWN",
                "response_code": None,
                "result": "RECONCILIATION_FAILED",
                "reconciled": True,
            },
            "release": None,
            "error": str(exc),
        }
        raise RemoteCacheReleaseError(str(exc), receipt) from exc
