"""Handoff the local identity of a newly bootstrapped Slurm controller.

Slurm assigns an ID when first started without accounting. On the first
database-backed start, slurmdbd must assign or return its own ID. This helper
preserves the original local file and never writes to the accounting database.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
from typing import Optional


def _active_config() -> dict:
    result = subprocess.run(
        ["/opt/slurm/bin/scontrol", "show", "config"], check=True,
        text=True, capture_output=True,
    )
    return {key.strip(): value.strip() for line in result.stdout.splitlines()
            for key, sep, value in [line.partition("=")] if sep}


def _numeric_id(path: Path, cluster: str) -> Optional[int]:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise RuntimeError("Slurm identity must be a regular local file")
    raw = path.read_text().strip()
    if raw == cluster:
        return None
    match = re.fullmatch(re.escape(cluster) + r"\|([0-9]+)", raw)
    if not match:
        raise RuntimeError("The local Slurm identity belongs to a different cluster or format")
    return int(match.group(1))


RECEIPT_PREFIX = "DYEC_FIRST_ACCOUNTING_RECEIPT="


def _require_bootstrap_events(config: dict, cluster: str, local_id: int, database_id: Optional[int]) -> None:
    """Slurm writes multiline controller diagnostics to its configured log."""
    log = Path(config.get("SlurmctldLogFile", ""))
    if not log.is_absolute() or not log.is_file():
        raise RuntimeError("The Slurm controller has no readable configured log file")
    boot = next(int(row.split()[1]) for row in Path("/proc/stat").read_text().splitlines()
                if row.startswith("btime "))
    creation = f"creating clustername file: ClusterName={cluster} ClusterID={local_id}"
    conflict = re.compile(rf'"ClusterID={local_id}"\s+from the state files in StateSaveLocation, '
                          rf'but the DBD thinks it should be "{database_id}"') if database_id is not None else None
    stamp = re.compile(r"^\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?)\]")
    current_boot = created = False
    confirmed = conflict is None
    with log.open(errors="replace") as stream:
        for line in stream:
            when = stamp.match(line)
            if when:
                current_boot = datetime.fromisoformat(when.group(1)).timestamp() >= boot
            if not current_boot:
                continue
            created = created or line.rstrip().endswith(creation)
            confirmed = confirmed or bool(conflict and conflict.search(line))
            if created and confirmed:
                return
    if not created:
        raise RuntimeError("Slurm did not record creation of this bootstrap identity on this boot")
    raise RuntimeError("Slurm did not report the two reviewed IDs on this boot")


def handoff(operation: str, cluster: str, expected_id: Optional[int],
            database_id: Optional[int]) -> dict:
    if operation not in {"stage", "restore"}:
        raise ValueError("Unknown local identity operation")
    if operation == "restore" and expected_id is None:
        raise ValueError("Restoration requires the original bootstrap ID")
    cfg = _active_config()
    if cfg["ClusterName"].casefold() != cluster.casefold():
        raise RuntimeError("The running controller does not own the named cluster")
    cluster = cfg["ClusterName"]
    if cfg["AccountingStorageType"] == "accounting_storage/slurmdbd":
        if operation == "restore" or expected_id is not None:
            raise RuntimeError("The controller already holds a database-backed identity")
        return {"status": "already-accounted"}
    if cfg["AccountingStorageType"] not in {"(null)", "accounting_storage/none"}:
        raise RuntimeError("The running controller has an unsupported accounting identity")

    folder = Path(cfg["StateSaveLocation"])
    if not folder.is_absolute() or folder.resolve() != folder:
        raise RuntimeError("Slurm must name a physical, absolute state directory")
    if folder.stat().st_dev != Path("/").stat().st_dev:
        raise RuntimeError("The Slurm state directory is not on this head node's root filesystem")
    active = folder / "clustername"
    archive = folder / "clustername.dyec-before-first-accounting"
    if operation == "restore":
        if _numeric_id(archive, cluster) != expected_id:
            raise RuntimeError("The retained bootstrap file differs from the requested identity")
        if active.exists():
            if _numeric_id(active, cluster) != expected_id:
                raise RuntimeError("Slurm issued a different active ID; retaining both identities")
        else:
            os.link(archive, active)
        return {"status": "restored", "bootstrap_cluster_id": expected_id, "archive": str(archive)}

    if not active.exists() and not archive.exists():
        if expected_id is not None:
            raise RuntimeError("The reviewed bootstrap identity is missing")
        return {"status": "unassigned"}
    number = _numeric_id(active if active.exists() else archive, cluster)
    if expected_id is not None and expected_id != number:
        raise RuntimeError("The selected first-attachment ID does not match the running cluster")
    if number is None:
        return {"status": "unassigned"}

    # The first non-accounting start must have created this particular ID
    # on this head. A restored or previously registered identity is retained.
    _require_bootstrap_events(cfg, cluster, number, database_id)
    if archive.exists():
        if _numeric_id(archive, cluster) != number:
            raise RuntimeError("An earlier identity archive belongs to a different controller")
        if active.exists() and not active.samefile(archive):
            raise RuntimeError("A new active identity appeared after the archive was issued")
    else:
        os.link(active, archive)
    if active.exists():
        active.unlink()
    # The link contains the original inode. Persist the directory update
    # before the caller submits the first database-backed service restart.
    directory = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return {"status": "archived", "bootstrap_cluster_id": number, "archive": str(archive)}


def on_head(instance: str, region: str, profile: Optional[str], cluster: str,
            operation: str = "stage", expected_id: Optional[int] = None,
            database_id: Optional[int] = None) -> dict:
    from daylily_ec.aws.ssm import run_shell

    argv = ["sudo", "-n", "/usr/bin/python3", "-", operation, cluster]
    if expected_id is not None:
        argv.append(str(expected_id))
    if database_id is not None:
        if expected_id is None:
            raise ValueError("A reviewed database ID requires the original bootstrap ID")
        argv.append(str(database_id))
    # This exact release module runs on the head without installing a new package.
    source = Path(__file__).read_text()
    script = shlex.join(argv) + " <<'DYEC_FIRST_ACCOUNTING_PYTHON'\n" + source + "\nDYEC_FIRST_ACCOUNTING_PYTHON\n"
    result = run_shell(instance, region, script, profile=profile, as_user="auto",
                       comment="Preserve first Slurm accounting identity")
    records = [line.removeprefix(RECEIPT_PREFIX) for line in result.stdout.splitlines()
               if line.startswith(RECEIPT_PREFIX)]
    if len(records) != 1:
        raise RuntimeError("The head did not return its scoped Slurm identity receipt")
    return json.loads(records[0])


if __name__ == "__main__":
    selected_id = int(sys.argv[3]) if len(sys.argv) > 3 else None
    database_id = int(sys.argv[4]) if len(sys.argv) > 4 else None
    print(RECEIPT_PREFIX + json.dumps(handoff(sys.argv[1], sys.argv[2], selected_id, database_id)))
