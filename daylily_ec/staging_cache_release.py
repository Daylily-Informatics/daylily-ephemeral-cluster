"""Native FSx release tasks for explicitly bound, import-only staging files.

This does not extend the reserved namespaces of ``mounts release-cache``.
The provider retains file metadata and refuses release of unexported changes.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any, Sequence

from daylily_ec.run_mounts import CACHE_WRITEBACK_MARKERS, RunMountError


def _save(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as stream:
        json.dump(payload, stream, indent=2, default=str)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def submit_file_release(client, file_system_id: str, paths: list[str], token: str, *,
                        report: dict[str, Any] | None = None) -> dict[str, Any]:
    """Submit the provider's exported-content-only, zero-day release operation."""
    response = client.create_data_repository_task(
        FileSystemId=file_system_id, Type="RELEASE_DATA_FROM_FILESYSTEM", Paths=paths,
        ReleaseConfiguration={"DurationSinceLastAccess": {"Unit": "DAYS", "Value": 0}},
        Report=report if report is not None else {"Enabled": False}, ClientRequestToken=token,
    )
    return response["DataRepositoryTask"]


def release_staging_cache(
    *,
    input_files: Sequence[str],
    association_id: str,
    expected_source_s3_uri: str,
    expected_fsx_file_system_id: str,
    expected_headnode_instance_id: str,
    cluster: str,
    profile: str,
    region: str,
    output_dir: Path,
    timeout_seconds: int,
    resume: bool,
) -> dict[str, Any]:
    """Release only named regular files in one exact staging association."""
    from daylily_ec.aws.ssm import resolve_headnode_instance_id, run_shell
    from daylily_ec.run_mount_cache import _runtime_identity
    from daylily_ec.run_mounts import (
        _build_fsx_client,
        describe_data_repository_associations,
        describe_fsx_file_system,
        resolve_fsx_file_system_id,
    )

    if not all((association_id, expected_source_s3_uri, cluster, profile, region)):
        raise RunMountError("Supply every exact staging association and AWS identity.")
    if not re.fullmatch(r"dra-[0-9a-f]+", association_id):
        raise RunMountError("Invalid staging association id.")
    if not re.fullmatch(r"fs-[0-9a-f]+", expected_fsx_file_system_id):
        raise RunMountError("Invalid expected FSx identity.")
    if not re.fullmatch(r"i-[0-9a-f]+", expected_headnode_instance_id):
        raise RunMountError("Invalid expected headnode identity.")
    if timeout_seconds <= 0 or not 1 <= len(input_files) <= 32:
        raise RunMountError("Supply 1–32 exact input files and a positive timeout.")
    files = list(input_files)
    if len(set(files)) != len(files):
        raise RunMountError("Do not repeat an input file.")
    for name in files:
        path = PurePosixPath(name)
        if (not path.is_absolute() or str(path) != name or ".." in path.parts
                or not path.is_relative_to("/fsx/staging")
                or any(char in name for char in "\0\r\n*?[]")):
            raise RunMountError("Supply exact absolute files under one staging mount; no globs.")

    request = {
        "input_files": files, "association_id": association_id,
        "expected_source_s3_uri": expected_source_s3_uri,
        "expected_fsx_file_system_id": expected_fsx_file_system_id,
        "expected_headnode_instance_id": expected_headnode_instance_id,
        "cluster": cluster, "profile": profile, "region": region,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    with (output_dir / "operation.lock").open("a+") as claim:
        try:
            fcntl.flock(claim, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RunMountError("This native release client is already running.") from exc
        receipt_path = output_dir / "cache_release.json"
        existing = json.loads(receipt_path.read_text()) if receipt_path.exists() else None
        if existing:
            if existing["request"] != request:
                raise RunMountError("The output directory belongs to a different release request.")
            if existing.get("ok") or existing.get("state") in {"FAILED", "CANCELED"}:
                return existing
            if not resume:
                raise RunMountError("Reconcile this retained request with --resume; never replace it.")
        elif resume:
            raise RunMountError("No retained staging release exists to resume.")

        receipt = existing or {
            "schema_version": "dyec.mounts.release_staging_cache.v1",
            "operation": "release-staging-cache", "request": request,
            "runtime": _runtime_identity(), "ok": False, "state": "PREPARING",
            "client_request_token": str(uuid.uuid4()), "task": None,
            "semantics": "Evict eligible S3-backed contents; retain names, metadata and S3 data.",
        }
        _save(receipt_path, receipt)
        client = _build_fsx_client(region=region, profile=profile)
        if not receipt.get("task"):
            target = resolve_headnode_instance_id(cluster, region, profile=profile)
            if target.instance_id != expected_headnode_instance_id:
                raise RunMountError("Current headnode differs from the exact expected identity.")
            if resolve_fsx_file_system_id(client, cluster) != expected_fsx_file_system_id:
                raise RunMountError("The cluster does not select the expected FSx filesystem.")
            associations = describe_data_repository_associations(
                client, association_ids=[association_id]
            )
            if len(associations) != 1:
                raise RunMountError("The exact staging association is unavailable.")
            association = associations[0]
            mount = PurePosixPath(str(association.get("FileSystemPath") or ""))
            export_events = ((association.get("S3") or {}).get("AutoExportPolicy") or {}).get("Events")
            if (association.get("FileSystemId") != expected_fsx_file_system_id
                    or association.get("Lifecycle") != "AVAILABLE"
                    or association.get("DataRepositoryPath") != expected_source_s3_uri
                    or not mount.is_relative_to("/staging") or len(mount.parts) != 3
                    or export_events):
                raise RunMountError("Require the exact AVAILABLE import-only staging association and S3 source.")
            headnode_root = PurePosixPath("/fsx") / str(mount).lstrip("/")
            if any(not PurePosixPath(name).is_relative_to(headnode_root) for name in files):
                raise RunMountError("Every file must belong to the named staging association.")
            filesystem = describe_fsx_file_system(client, expected_fsx_file_system_id)
            mount_name = str((filesystem.get("LustreConfiguration") or {}).get("MountName") or "")
            if not mount_name:
                raise RunMountError("Missing authoritative FSx mount identity.")
            guard_request = {
                "files": files, "root": str(headnode_root), "mount_name": mount_name,
                "writeback_markers": CACHE_WRITEBACK_MARKERS,
            }
            guard = """import json,os,pwd,stat,subprocess
from pathlib import Path
r=json.loads(REQUEST)
def require(condition,message):
 if not condition: raise RuntimeError(message)
require(pwd.getpwuid(os.geteuid()).pw_name=='ubuntu', 'Require Ubuntu headnode user')
root=Path(r['root'])
for name in r['files']:
 p=Path(name)
 require(p.resolve(strict=True)==p, 'Symlink in staging input path')
 st=p.lstat()
 require(stat.S_ISREG(st.st_mode) and st.st_nlink==1, 'Require an unlinked regular input file')
 for parent in [p.parent,*p.parents]:
  if parent.is_relative_to(root):
   require(not any(os.path.lexists(parent / marker) for marker in r['writeback_markers']), 'Writable staging marker')
 m=subprocess.run(['findmnt','--noheadings','--nofsroot','--output','TARGET,FSTYPE,SOURCE','--target',name],check=True,text=True,capture_output=True,timeout=30).stdout.split()
 require(len(m)==3 and m[0]=='/fsx' and m[1]=='lustre' and m[2].endswith(':/'+r['mount_name']), 'Wrong filesystem or nested mount')
print(json.dumps({'ok':True,'files':r['files']}))
""".replace("REQUEST", repr(json.dumps(guard_request)))
            result = run_shell(
                target.instance_id, region, "python3 -c " + shlex.quote(guard),
                profile=profile, as_user="ubuntu", timeout=min(timeout_seconds, 180),
                comment="DYEC exact staging input metadata and FSx identity guard",
            )
            receipt["guard"] = {"command_id": result.command_id, "response_code": result.response_code}
            receipt["association"] = association
            receipt["state"] = "ADMISSION_READY"
            _save(receipt_path, receipt)
            # Save the token before submission. A resumed uncertain admission uses
            # the same native idempotency token, never a replacement task.
            receipt["task"] = submit_file_release(
                client, expected_fsx_file_system_id,
                [str(PurePosixPath(name).relative_to("/fsx")) for name in files],
                receipt["client_request_token"],
            )
            receipt["state"] = receipt["task"]["Lifecycle"]
            _save(receipt_path, receipt)

        deadline = time.monotonic() + timeout_seconds
        while True:
            task = receipt["task"]
            if (task.get("FileSystemId") != expected_fsx_file_system_id
                    or task.get("Type") != "RELEASE_DATA_FROM_FILESYSTEM"
                    or task.get("Paths") != [str(PurePosixPath(name).relative_to("/fsx")) for name in files]):
                raise RunMountError("Retained release task does not match the exact request.")
            receipt["state"] = task["Lifecycle"]
            receipt["ok"] = receipt["state"] == "SUCCEEDED"
            _save(receipt_path, receipt)
            if receipt["state"] in {"SUCCEEDED", "FAILED", "CANCELED"}:
                receipt.pop("pending", None)
                _save(receipt_path, receipt)
                return receipt
            if time.monotonic() >= deadline:
                receipt["pending"] = True
                _save(receipt_path, receipt)
                return receipt
            time.sleep(15)
            tasks = client.describe_data_repository_tasks(TaskIds=[task["TaskId"]])["DataRepositoryTasks"]
            if len(tasks) != 1:
                raise RunMountError("The original native release task is not visible; do not resubmit.")
            receipt["task"] = tasks[0]
