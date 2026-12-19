"""Explicit, identity-bound Lustre capacity expansion through the native FSx API."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from daylily_ec import versioning
from daylily_ec.aws.context import AWSContext
from daylily_ec.aws.fsx_describe import describe_exact_fsx

SCHEMA = "dyec.fsx.expand.v1"


def expand_exact_fsx(*, profile: str, region: str, account_id: str,
                     filesystem_id: str, storage_capacity_gib: int,
                     client_request_token: str) -> dict[str, Any]:
    """Submit a capacity-only request; AWS owns admissibility and async completion."""
    context = AWSContext.build_region(region, profile=profile)
    before = describe_exact_fsx(profile=profile, region=region, account_id=account_id,
                                filesystem_id=filesystem_id, context=context)
    if not before["exists"]:
        raise ValueError("The exact filesystem does not exist")
    filesystem = before["filesystem"]
    if filesystem["file_system_type"] != "LUSTRE":
        raise ValueError("dyec fsx expand supports Lustre filesystems only")
    current = filesystem["storage_capacity_gib"]
    if storage_capacity_gib < current:
        raise ValueError(f"Capacity cannot decrease: current={current} GiB, requested={storage_capacity_gib} GiB")
    payload = {
        "schema_version": SCHEMA, "ok": True, "operation": "expand",
        "dyec_version": versioning.get_version(), "profile": profile,
        "region": region, "account_id": account_id, "filesystem_id": filesystem_id,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "previous_capacity_gib": current, "requested_capacity_gib": storage_capacity_gib,
        "client_request_token": client_request_token,
    }
    if storage_capacity_gib == current:
        return {**payload, "status": "ALREADY_AT_REQUESTED_CAPACITY", "request_submitted": False,
                "administrative_actions": before["administrative_actions"]}
    response = context.client("fsx").update_file_system(
        FileSystemId=filesystem_id, StorageCapacity=storage_capacity_gib,
        ClientRequestToken=client_request_token,
    )
    updated = response["FileSystem"]
    return {
        **payload, "status": "ACCEPTED", "request_submitted": True,
        "provider_request_id": response["ResponseMetadata"]["RequestId"],
        "reported_capacity_gib": updated["StorageCapacity"],
        "filesystem_lifecycle": updated["Lifecycle"],
        "administrative_actions": updated.get("AdministrativeActions", []),
        "semantics": "Native request accepted; administrative actions report asynchronous progress. No post-update readback performed.",
    }
