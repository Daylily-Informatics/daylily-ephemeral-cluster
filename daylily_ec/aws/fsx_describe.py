"""Exact read-only FSx disposition, independent of a surviving cluster."""

from __future__ import annotations

import re
import json
from datetime import datetime, timezone
from typing import Any

from botocore.exceptions import ClientError

from daylily_ec import versioning
from daylily_ec.aws.context import AWSContext

SCHEMA = "dyec.fsx.describe.v1"


def describe_exact_fsx(*, profile: str, region: str, account_id: str,
                       filesystem_id: str, context: AWSContext | None = None) -> dict[str, Any]:
    """Bind caller account, then read only the exact supplied filesystem ID."""
    if (not profile or not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-\d+", region)
            or not re.fullmatch(r"\d{12}", account_id)
            or not re.fullmatch(r"fs-(?:[0-9a-f]{8}|[0-9a-f]{17})", filesystem_id)):
        raise ValueError("explicit profile, region, 12-digit account and exact FSx ID are required")
    if context is None:
        context = AWSContext.build_region(region, profile=profile)
    if context.account_id != account_id:
        raise ValueError("FSx read caller account differs from the explicit account binding")
    payload = {"schema_version": SCHEMA, "ok": True, "operation": "describe",
               "dyec_version": versioning.get_version(), "profile": profile,
               "region": region, "account_id": account_id,
               "filesystem_id": filesystem_id, "read_only": True,
               "observed_at": datetime.now(timezone.utc).isoformat(),
               "cluster_discovery_required": False}
    try:
        response = context.client("fsx").describe_file_systems(FileSystemIds=[filesystem_id])
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code") or "")
        if code not in {"FileSystemNotFound", "FileSystemNotFoundException"}:
            raise
        return {**payload, "state": "ABSENT", "exists": False,
                "absence_source": code, "filesystem": None}
    rows = response.get("FileSystems")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise RuntimeError("exact FSx provider response is invalid; absence is not established")
    row = rows[0]
    arn = str(row.get("ResourceARN") or "").split(":", 5)
    if (row.get("FileSystemId") != filesystem_id or len(arn) != 6
            or arn[0] != "arn" or arn[2:5] != ["fsx", region, account_id]
            or arn[5] != f"file-system/{filesystem_id}"
            or not isinstance(row.get("Lifecycle"), str) or not row["Lifecycle"]):
        raise RuntimeError("exact FSx provider identity/lifecycle does not match the requested scope")
    lustre = row.get("LustreConfiguration") or {}
    return {**payload, "state": "PRESENT", "exists": True, "filesystem": {
        "file_system_id": filesystem_id, "lifecycle": row["Lifecycle"],
        "file_system_type": row.get("FileSystemType"),
        "storage_capacity_gib": row.get("StorageCapacity"),
        "storage_type": row.get("StorageType"),
        "deployment_type": lustre.get("DeploymentType"),
        "per_unit_storage_throughput": lustre.get("PerUnitStorageThroughput"),
    }, "administrative_actions": json.loads(json.dumps(row.get("AdministrativeActions", []), default=str))}
