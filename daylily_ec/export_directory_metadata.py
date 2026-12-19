"""Explicit S3 directory timestamp transfer after a completed native export.

The ordinary inspector remains strict. Planning never grants preservation or
deletion acceptance. Apply copies only existing zero-byte directory objects,
then requires the complete ordinary source/S3 inspection to pass.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from daylily_ec.export_inventory import InventoryError


def plan_digest(plan: dict) -> str:
    return hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _private_owner_acl(acl: dict) -> dict:
    owner = acl.get("Owner", {}).get("ID")
    grants = acl.get("Grants")
    if (not isinstance(owner, str) or not owner or not isinstance(grants, list) or len(grants) != 1
            or grants[0].get("Permission") != "FULL_CONTROL"
            or grants[0].get("Grantee", {}).get("Type") != "CanonicalUser"
            or grants[0].get("Grantee", {}).get("ID") != owner):
        raise InventoryError("Directory metadata reconciliation requires an unchanged private owner-only S3 ACL")
    return {"owner_id": owner, "permission": "FULL_CONTROL"}


def reconcile_directory_metadata(*, client, inspect_export, source_lock_probe,
                                 apply: bool, expected_plan_sha256: str | None,
                                 receipt_file: Path) -> dict:
    """Plan or execute one exact, source-bound directory metadata transfer."""
    if receipt_file.exists() or receipt_file.is_symlink():
        raise InventoryError("Directory metadata receipt must use a new explicit file")
    receipt_file.parent.mkdir(parents=True, exist_ok=True)
    if apply and (not expected_plan_sha256 or len(expected_plan_sha256) != 64):
        raise InventoryError("Apply requires the reviewed directory metadata plan SHA256")
    if not apply and expected_plan_sha256 is not None:
        raise InventoryError("Expected plan SHA256 is only valid with --apply")
    source_lock_probe()
    updates = []
    inspection = inspect_export(directory_metadata_plan=updates)
    for update in updates:
        acl = client.get_object_acl(Bucket=update["bucket"], Key=update["key"])
        update["acl_before"] = _private_owner_acl(acl)
    plan = {
        "schema_version": "dyec.exports.directory_metadata.plan.v1",
        "cluster_name": inspection["cluster_name"], "region": inspection["region"],
        "fsx_file_system_id": inspection["fsx_file_system_id"],
        "source_path": inspection["source_path"],
        "destination_s3_uri": inspection["destination_s3_uri"],
        "association_id": inspection["association_id"], "task_id": inspection["task_id"],
        "inventory_sha256": inspection["destination_s3_evidence"]["manifest_sha256"],
        "updates": updates,
    }
    if "retained_association_provenance" in inspection:
        plan["schema_version"] = "dyec.exports.directory_metadata.plan.v2"
        plan["inspection_provenance"] = {
            "retained_association": inspection["retained_association_provenance"],
            "task_window": {"started_after": inspection["started_after"],
                            "started_before": inspection["started_before"]},
            "cloudtrail": inspection["cloudtrail"],
        }
    digest = plan_digest(plan)
    receipt = {"schema_version": "dyec.exports.directory_metadata.receipt.v1", "plan": plan,
               "plan_sha256": digest, "apply": apply, "ok": False,
               "status": "planned", "completed_updates": [], "s3_delete_requested": False,
               "fsx_delete_requested": False, "source_timestamps_modified": False,
               "strict_s3_inventory_verified": False, "preservation_acceptance_verified": False,
               "planning_inspection": inspection}

    def save():
        receipt["observed_at"] = datetime.now(timezone.utc).isoformat()
        temporary = receipt_file.with_name(receipt_file.name + ".tmp")
        temporary.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        temporary.replace(receipt_file)

    save()
    if not apply:
        receipt["ok"] = True
        save()
        return receipt
    if digest != expected_plan_sha256:
        receipt["status"] = "plan_changed"
        save()
        raise InventoryError("Fresh directory metadata plan differs from the reviewed SHA256; no copy performed")
    try:
        for update in updates:
            bucket, key = update["bucket"], update["key"]
            before = client.head_object(Bucket=bucket, Key=key)
            if (not key.endswith("/") or before.get("ContentLength") != 0
                    or before.get("ETag") != update["etag"]
                    or before.get("LastModified").isoformat() != update["last_modified"]
                    or before.get("Metadata") != update["metadata_before"]
                    or "SSECustomerAlgorithm" in before):
                raise InventoryError("Directory object changed before metadata copy: " + key)
            if _private_owner_acl(client.get_object_acl(Bucket=bucket, Key=key)) != update["acl_before"]:
                raise InventoryError("Directory ACL changed before metadata copy: " + key)
            properties = dict(update["copy_properties"])
            for field in ("Expires", "ObjectLockRetainUntilDate"):
                if field in properties:
                    properties[field] = datetime.fromisoformat(properties[field])
            copied = client.copy_object(
                Bucket=bucket, Key=key, CopySource={"Bucket": bucket, "Key": key},
                CopySourceIfMatch=update["etag"],
                MetadataDirective="REPLACE", Metadata=update["metadata_after"],
                TaggingDirective="COPY", **properties,
            )
            copy_result = copied.get("CopyObjectResult") or {}
            if not copy_result.get("ETag"):
                raise InventoryError("S3 metadata copy returned no attributable object result: " + key)
            completed = {"path": update["path"], "key": key, "etag": copy_result["ETag"],
                         "version_id": copied.get("VersionId"), "verified": False}
            receipt["completed_updates"].append(completed)
            receipt["status"] = "applying"
            save()
            after = client.head_object(Bucket=bucket, Key=key)
            if (after.get("ContentLength") != 0 or after.get("ETag") != copy_result["ETag"]
                    or after.get("Metadata") != update["metadata_after"]
                    or _private_owner_acl(client.get_object_acl(Bucket=bucket, Key=key)) != update["acl_before"]):
                raise InventoryError("Copied directory metadata/ACL did not verify: " + key)
            for field, value in update["copy_properties"].items():
                observed = after.get(field)
                if hasattr(observed, "isoformat"):
                    observed = observed.isoformat()
                if observed != value:
                    raise InventoryError("Copied directory object property changed: " + key + ": " + field)
            completed["verified"] = True
            save()
        source_lock_probe()
        strict = inspect_export()
        if strict["destination_s3_evidence"]["verified"] is not True:
            raise InventoryError("Ordinary strict preservation inspection did not pass after reconciliation")
        receipt.update(ok=True, status="verified", strict_s3_inventory_verified=True,
                       strict_inspection=strict)
        save()
        return receipt
    except Exception as exc:
        receipt.update(status="failed", error=str(exc))
        save()
        raise
