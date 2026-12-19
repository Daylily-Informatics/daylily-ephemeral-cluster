"""An explicit live test of eviction, S3 availability and read-on-demand."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import time

import boto3

from daylily_ec.analysis_lock import lock_dir
from daylily_ec.execution_status import attempt_exit_codes, latest_attempt, read_execution_status
from daylily_ec.results_binding import load_headnode_results_binding
from daylily_ec.results_operations import _exact_uuid, release_capsule, release_file_paths, require_release_files
from daylily_ec.results_retirement import CONTROL
from daylily_ec.staging_cache_release import _save


TRIAL_SCHEMA = "dyec.tests.results_cache_release.v1"
TERMINAL = {"SUCCEEDED", "FAILED", "CANCELED"}


def require_successful_controller(root: Path, attempt_id: str) -> None:
    repo = root / "daylily-omics-analysis"
    status = read_execution_status(repo / "status.json", repo_path=str(repo), analysis_root=str(root))
    attempt = latest_attempt(status)
    if (attempt is None or attempt["attempt_id"] != attempt_id or attempt["mode"] != "live"
            or attempt["origin"] != "dyec_controller" or attempt["state"] != "succeeded"
            or any(rc != 0 for rc in attempt_exit_codes(attempt).values())):
        raise ValueError("Post-catalog testing requires the latest successful live controller with rc=0/0/0")


def _space(root: Path, paths: list[Path]) -> dict:
    fs = os.statvfs(root)
    return {
        "free_bytes": fs.f_bavail * fs.f_frsize,
        "allocated_bytes": {str(path): path.stat().st_blocks * 512 for path in paths},
    }


def _read(reader: str, path: Path) -> int:
    return subprocess.run([reader, "--", str(path)], stdout=subprocess.DEVNULL, check=False).returncode


def _released_files(paths: list[Path]) -> set[Path]:
    """A released Lustre file can still report allocated metadata blocks."""
    result = subprocess.run(
        ["sudo", "-n", "lfs", "hsm_state", *map(str, paths)],
        capture_output=True, text=True, check=True, timeout=30,
    )
    lines = result.stdout.splitlines()
    if len(lines) != len(paths):
        raise ValueError("Incomplete Lustre HSM state response")
    released = set()
    for path, line in zip(paths, lines):
        prefix = f"{path}: "
        state = re.fullmatch(r"\(0x[0-9a-fA-F]+\) (.*)", line[len(prefix):])
        if not line.startswith(prefix) or state is None:
            raise ValueError(f"Lustre HSM state does not match {path}")
        if "released" in state[1].split():
            released.add(path)
    return released


def run_results_cache_trial(
    root: Path,
    files: list[str],
    request_id: str,
    *,
    attempt_id: str | None,
    prepared_files: bool,
    reader: str,
    wait_seconds: int,
) -> dict:
    """Resume a saved trial without reissuing release or repeating completed reads."""
    if prepared_files == (attempt_id is not None):
        raise ValueError("Choose --attempt-id for a successful controller or --prepared-files")
    if reader not in {"cat", "zcat"} or wait_seconds <= 0:
        raise ValueError("Choose cat or zcat and a positive wait time")
    _exact_uuid(request_id, "--request-id")
    binding = load_headnode_results_binding()
    mirror = Path(binding["fsx_path"])
    if root.parent != mirror or root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError("Trial requires one canonical root in the cluster results mirror")
    paths = release_file_paths(root, files)
    names = [str(path) for path in paths]
    identity = {
        "analysis_root": str(root), "files": names, "request_id": request_id,
        "attempt_id": attempt_id, "reader": reader, "file_system_id": binding["fsx_file_system_id"],
        "association_id": binding["association_id"], "s3_uri": binding["s3_uri"],
    }
    directory = CONTROL / "cache-release-test" / binding["fsx_file_system_id"] / request_id
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "operation.lock").open("a+") as claim:
        fcntl.flock(claim, fcntl.LOCK_EX | fcntl.LOCK_NB)
        receipt_path = directory / "receipt.json"
        receipt = json.loads(receipt_path.read_text()) if receipt_path.exists() else {
            "schema_version": TRIAL_SCHEMA, "request": identity, "state": "PREPARING", "reads": {},
        }
        if receipt["request"] != identity:
            raise ValueError("The trial request ID already identifies different files or parameters")
        if receipt["state"] in TERMINAL:
            return receipt

        if attempt_id is not None:
            require_successful_controller(root, attempt_id)
        elif (root / "daylily-omics-analysis").exists():
            raise ValueError("A DayOA capsule must use --attempt-id")
        if os.path.lexists(lock_dir(root)):
            raise ValueError("The trial requires an analysis root with no write lock")

        if "before" not in receipt:
            require_release_files(paths)
            for path in sorted(_released_files(paths)):
                rc = _read(reader, path)
                if rc:
                    raise RuntimeError(f"Could not warm {path} with {reader} (rc={rc})")
            receipt["before"] = _space(root, paths)
            if not all(receipt["before"]["allocated_bytes"].values()):
                raise ValueError("Every trial file must have allocated data to release")
            _save(receipt_path, receipt)

        deadline = time.monotonic() + wait_seconds
        while "after_release" not in receipt:
            release = release_capsule(root, attempt_id, files=names, request_id=request_id)
            receipt.update(release=release, state=release["state"])
            if release["state"] == "SUCCEEDED":
                receipt.update(state="READING", after_release=_space(root, paths))
                _save(receipt_path, receipt)
                break
            _save(receipt_path, receipt)
            if release["state"] in TERMINAL or time.monotonic() >= deadline:
                return receipt
            time.sleep(min(15, max(0, deadline - time.monotonic())))

        if "s3_available" not in receipt:
            s3 = boto3.Session(region_name=binding["region"]).client("s3")
            bucket, _, prefix = binding["s3_uri"].removeprefix("s3://").partition("/")
            availability = {}
            for path in paths:
                key = prefix + path.relative_to(mirror).as_posix()
                listing = s3.list_objects_v2(Bucket=bucket, Prefix=key, MaxKeys=1)
                availability[str(path)] = any(item["Key"] == key for item in listing.get("Contents", []))
            receipt["s3_available"] = availability
            _save(receipt_path, receipt)

        for path in paths:
            name = str(path)
            if name not in receipt["reads"]:
                allocated = receipt["after_release"]["allocated_bytes"][name]
                if allocated < receipt["before"]["allocated_bytes"][name]:
                    rc = _read(reader, path)
                    allocated = path.stat().st_blocks * 512
                else:
                    rc = None
                receipt["reads"][name] = {"return_code": rc, "allocated_bytes": allocated}
                _save(receipt_path, receipt)

        receipt["after_read_free_bytes"] = _space(root, [])["free_bytes"]
        receipt["observations"] = {}
        for name in names:
            released = receipt["after_release"]["allocated_bytes"][name]
            read = receipt["reads"][name]
            receipt["observations"][name] = {
                "allocated_bytes_released": receipt["before"]["allocated_bytes"][name] - released,
                "s3_available": receipt["s3_available"][name],
                "read_return_code": read["return_code"],
                "allocated_bytes_rehydrated": read["allocated_bytes"] - released,
            }
        passed = all(
            row["allocated_bytes_released"] > 0 and row["s3_available"]
            and row["read_return_code"] == 0 and row["allocated_bytes_rehydrated"] > 0
            for row in receipt["observations"].values()
        )
        receipt["state"] = "SUCCEEDED" if passed else "FAILED"
        _save(receipt_path, receipt)
        return receipt
