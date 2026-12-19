"""Packaged resource access for Daylily Ephemeral Cluster.

This package ships a snapshot of repo assets (config/, etc/, bin/ helpers)
inside the wheel/sdist under ``daylily_ec.resources/payload`` so that
`pip install daylily-ephemeral-cluster` is sufficient to run tools from
any working directory (i.e. without a repo checkout).

At runtime we extract the payload to a stable per-version directory:

  ${XDG_CONFIG_HOME:-~/.config}/daylily/resources/<pkg-version>/

The packaged release is the only active resource identity. Callers that need a
file outside that immutable bundle use the versioned ``dyec resources`` receipt
surface; an environment override would make a rendered request non-portable.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import tempfile
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Iterable

import importlib.resources as ir
from daylily_ec import versioning

INTEL_TEMPLATE_REGION_AZS = (
    "ap-south-1a",
    "ap-south-1b",
    "ap-south-1c",
    "eu-central-1a",
    "eu-central-1b",
    "eu-central-1c",
    "us-east-2a",
    "us-east-2b",
    "us-east-2c",
    "us-west-1a",
    "us-west-1b",
    "us-west-2a",
    "us-west-2b",
    "us-west-2c",
    "us-west-2d",
)
INTEL_SPOT_TEMPLATE_RELPATHS = tuple(
    f"config/day_cluster/intel/{region_az[:-1]}/{region_az}/"
    f"prod_cluster_intel_spot_{region_az}.yaml"
    for region_az in INTEL_TEMPLATE_REGION_AZS
)
INTEL_ONDEMAND_TEMPLATE_RELPATHS = tuple(
    f"config/day_cluster/intel/{region_az[:-1]}/{region_az}/"
    f"prod_cluster_intel_ondemand_{region_az}.yaml"
    for region_az in INTEL_TEMPLATE_REGION_AZS
)
SENTIEON_SINGLE_TEMPLATE_RELPATH = (
    "config/day_cluster/sentieon-single/us-west-2/us-west-2c/"
    "prod_cluster_sentieon-single_us-west-2c.yaml"
)
DRAGEN_TEMPLATE_RELPATH = (
    "config/day_cluster/dragen/us-west-2/us-west-2b/"
    "prod_cluster_dragen_us-west-2b.yaml"
)
SHM_CLUSTER_TEMPLATE_RELPATHS = (
    *INTEL_SPOT_TEMPLATE_RELPATHS,
    *INTEL_ONDEMAND_TEMPLATE_RELPATHS,
    DRAGEN_TEMPLATE_RELPATH,
)
REQUIRED_CLUSTER_TEMPLATE_RELPATHS = (
    *INTEL_SPOT_TEMPLATE_RELPATHS,
    *INTEL_ONDEMAND_TEMPLATE_RELPATHS,
    DRAGEN_TEMPLATE_RELPATH,
    SENTIEON_SINGLE_TEMPLATE_RELPATH,
)


def _xdg_config_home() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    if xdg:
        return Path(xdg).expanduser()
    return Path.home() / ".config"


def _expected_subpaths(root: Path) -> Iterable[Path]:
    # Minimum layout required for the CLI.
    yield root / "config"
    for relative_path in REQUIRED_CLUSTER_TEMPLATE_RELPATHS:
        yield root / relative_path
    yield root / "config" / "day_cluster" / "pcluster_env.yml"
    yield root / "config" / "day_cluster" / "slurm_accounting_mysql_ec2.yml"
    yield root / "config" / "day_cluster" / "slurm_accounting_privatelink.yml"
    yield root / "config" / "day_cluster" / "install_slurm_job_submit_policy.sh"
    yield root / "config" / "day_cluster" / "install_slurm_ipc_policy.sh"
    yield root / "config" / "day_cluster" / "job_submit.lua"
    for name in ("fsx_node_health.py", "fsx_node_health_policy.json", "install_fsx_node_health.sh"):
        yield root / "config" / "day_cluster" / name
    yield root / "environment.yaml"
    yield root / "etc"
    yield root / "bin"
    yield root / "config" / "daylily_pipeline_command_catalog.yaml"


def _validate_resources_dir(root: Path) -> None:
    missing = [str(p) for p in _expected_subpaths(root) if not p.exists()]
    if missing:
        raise FileNotFoundError(
            "Invalid Daylily resources dir. Missing expected paths:\n"
            + "\n".join(missing)
            + "\n\n"
            "Reinstall the exact daylily-ephemeral-cluster release."
        )


def _resources_need_refresh(dest: Path, src: Path) -> bool:
    refresh_rels = (
        "config/daylily_pipeline_command_catalog.yaml",
        *REQUIRED_CLUSTER_TEMPLATE_RELPATHS,
        "config/day_cluster/pcluster_env.yml",
        "config/day_cluster/slurm_accounting_mysql_ec2.yml",
        "config/day_cluster/slurm_accounting_privatelink.yml",
        "config/day_cluster/install_slurm_job_submit_policy.sh",
        "config/day_cluster/install_slurm_ipc_policy.sh",
        "config/day_cluster/job_submit.lua",
        "config/day_cluster/fsx_node_health.py",
        "config/day_cluster/fsx_node_health_policy.json",
        "config/day_cluster/install_fsx_node_health.sh",
        "config/day_cluster/post_install_rhel8_dragen.sh",
        "config/day_cluster/install_apptainer_rhel8.sh",
        "config/day_cluster/post_install_ubuntu_combined.sh",
        "config/day_cluster/sbatch",
        "config/day_cluster/sleep_test.sh",
    )
    for rel in refresh_rels:
        dest_file = dest / rel
        src_file = src / rel
        if not dest_file.is_file() or not src_file.is_file():
            return True
        if dest_file.read_bytes() != src_file.read_bytes():
            return True
    return False


def ensure_extracted() -> Path:
    """Return the filesystem directory containing extracted resources.

    The first access binds this process to its versioned resource snapshot.
    A later checkout update must not refresh that running process's bundle.
    """
    return _extract_for_process(_xdg_config_home(), versioning.get_version())


@lru_cache(maxsize=None)
def _extract_for_process(config_home: Path, version: str) -> Path:
    dest = config_home / "daylily" / "resources" / version
    marker = dest / ".complete"
    dest.parent.mkdir(parents=True, exist_ok=True)
    lock_path = dest.parent / f".{dest.name}.lock"

    payload = ir.files(__name__).joinpath("payload")
    # A version directory is shared by all local DYEC processes. Hold a stable
    # sibling lock across the cache recheck and publish so concurrent startups
    # cannot delete or rename over one another's extraction.
    with lock_path.open("a+b") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        with ir.as_file(payload) as src:
            if marker.is_file() and not _resources_need_refresh(dest, src):
                return dest

            # If a previous extraction partially succeeded, replace it cleanly.
            if dest.exists():
                shutil.rmtree(dest, ignore_errors=True)

            # Copy into a temp dir first, then rename into place.
            tmp_parent = dest.parent
            tmp_dir = Path(
                tempfile.mkdtemp(prefix=f"{dest.name}.tmp-", dir=str(tmp_parent))
            )
            try:
                shutil.copytree(src, tmp_dir, dirs_exist_ok=True, symlinks=True)
                (tmp_dir / ".complete").write_text(
                    f"daylily-ephemeral-cluster resources {version}\n",
                    encoding="utf-8",
                )
                tmp_dir.replace(dest)
            finally:
                # If anything failed before rename, best-effort cleanup.
                if tmp_dir.exists() and tmp_dir != dest:
                    shutil.rmtree(tmp_dir, ignore_errors=True)

            _validate_resources_dir(dest)
            return dest


def resource_path(rel_path: str) -> Path:
    """Return an extracted resource path.

    Parameters
    ----------
    rel_path:
        Repo-relative path inside the payload.
    """
    raw = str(rel_path or "").strip().replace("\\", "/")
    if not raw or raw.startswith("/"):
        raise FileNotFoundError("Resource path must be a non-empty relative payload path")
    rel_path_obj = PurePosixPath(raw)
    if any(part in {"", ".", ".."} for part in rel_path_obj.parts):
        raise FileNotFoundError("Resource path must not contain traversal segments")
    rel = rel_path_obj.as_posix()
    root = ensure_extracted()
    p = root / rel
    if not p.exists():
        raise FileNotFoundError(
            f"Resource not found: {rel_path}\n"
            f"Resolved resources dir: {root}"
        )
    return p
