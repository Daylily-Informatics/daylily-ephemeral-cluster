"""Shared account/region create admission in the existing native registry table.

Typed coordination rows are not cost centers. No table/IAM bootstrap, expiry,
lease stealing, or provider fallback is part of this contract.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from botocore.exceptions import ClientError

from daylily_ec import versioning
from daylily_ec.native_errors import exception_detail
from daylily_ec.aws.cost_centers import (DEFAULT_COST_CENTER_HOME_REGION, DEFAULT_COST_CENTER_TABLE,
                                       REGIONAL_ADMISSION_RECORD_KIND, REGIONAL_ADMISSION_KEY_PREFIX)

SCHEMA = "dyec.regional_admission.v1"
RECORD_KIND = REGIONAL_ADMISSION_RECORD_KIND
KEY_PREFIX = REGIONAL_ADMISSION_KEY_PREFIX
REGIONAL_CLUSTER_CAP = 4
MAX_CAS_ATTEMPTS = 4


class RegionalAdmissionError(RuntimeError):
    pass


def _key(account: str, region: str) -> str:
    return f"{KEY_PREFIX}{account}:{region}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _client(context):
    return context.client("dynamodb", region_name=DEFAULT_COST_CENTER_HOME_REGION)


def _read(client, account: str, region: str) -> dict[str, Any]:
    raw = client.get_item(TableName=DEFAULT_COST_CENTER_TABLE,
                          Key={"cost_center": {"S": _key(account, region)}}, ConsistentRead=True).get("Item")
    if not raw:
        return {"exists": False, "revision": 0, "reservations": {}}
    if (raw.get("record_kind") != {"S": RECORD_KIND}
            or raw.get("account_id") != {"S": account} or raw.get("region") != {"S": region}):
        raise RegionalAdmissionError("regional admission record identity/type is invalid; no reset is permitted")
    try:
        revision = int(raw["revision"]["N"])
        reservations = json.loads(raw["reservations_json"]["S"])
    except (KeyError, TypeError, ValueError):
        raise RegionalAdmissionError("regional admission record is invalid; no reset is permitted") from None
    if revision < 1 or not isinstance(reservations, dict):
        raise RegionalAdmissionError("regional admission revision/reservations are invalid")
    for name, row in reservations.items():
        if (not isinstance(name, str) or not name or not isinstance(row, dict)
                or not isinstance(row.get("reservation_id"), str)
                or row.get("state") not in {"RESERVED", "SUBMITTED", "RECONCILE_REQUIRED"}):
            raise RegionalAdmissionError("regional admission pending reservation is invalid")
    return {"exists": True, "revision": revision, "reservations": reservations}


def _cas(client, account: str, region: str, previous: dict, reservations: dict) -> bool:
    item = {"cost_center": {"S": _key(account, region)}, "record_kind": {"S": RECORD_KIND},
            "account_id": {"S": account}, "region": {"S": region},
            "revision": {"N": str(previous["revision"] + 1)},
            "reservations_json": {"S": json.dumps(reservations, sort_keys=True, separators=(",", ":"))},
            "updated_at": {"S": _now()}}
    condition = {"ConditionExpression": "attribute_not_exists(cost_center)"}
    if previous["exists"]:
        condition = {"ConditionExpression": "record_kind = :kind AND #revision = :revision",
                     "ExpressionAttributeNames": {"#revision": "revision"},
                     "ExpressionAttributeValues": {":kind": {"S": RECORD_KIND},
                                                   ":revision": {"N": str(previous["revision"])}}}
    try:
        client.put_item(TableName=DEFAULT_COST_CENTER_TABLE, Item=item, **condition)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise
    return True


def _provider_names(loader: Callable[[], Any]) -> dict[str, str]:
    result = loader()
    if not result.success:
        raise RegionalAdmissionError("complete regional provider inventory is unavailable: "
                                     + str(result.message or result.stderr or "native provider inventory failed"))
    records = result.json_body.get("clusters")
    if result.json_body.get("nextToken") is not None or result.json_body.get("truncated"):
        raise RegionalAdmissionError("regional provider inventory is partial; admission is blocked")
    if not isinstance(records, list):
        raise RegionalAdmissionError("complete regional provider inventory is invalid")
    names = {}
    for row in records:
        if (not isinstance(row, dict) or not isinstance(row.get("clusterName"), str)
                or not row["clusterName"] or not isinstance(row.get("clusterStatus"), str)
                or not row["clusterStatus"] or row["clusterName"] in names):
            raise RegionalAdmissionError("regional provider identity/status inventory is invalid")
        if row["clusterStatus"] != "DELETE_COMPLETE":
            names[row["clusterName"]] = row["clusterStatus"]
    return names


def _receipt(context, record: dict, providers: dict) -> dict:
    names = sorted(set(providers) | set(record["reservations"]))
    return {"schema_version": SCHEMA, "dyec_version": versioning.get_version(),
            "account_id": context.account_id, "region": context.region,
            "registry_home_region": DEFAULT_COST_CENTER_HOME_REGION,
            "registry_table": DEFAULT_COST_CENTER_TABLE, "record_kind": RECORD_KIND,
            "record_revision": record["revision"], "limit": REGIONAL_CLUSTER_CAP,
            "counted_names": names, "count": len(names), "providers": providers,
            "reservations": record["reservations"], "observed_at": _now(),
            "coordination": "shared_conditional_revision_pending_name_union",
            "scope": "current native DYEC create paths; direct provider/old-client bypasses are outside this gate",
            "automatic_reservation_expiry": False}


def inspect(context, inventory_loader: Callable[[], Any]) -> dict:
    record = _read(_client(context), context.account_id, context.region)
    receipt = _receipt(context, record, _provider_names(inventory_loader))
    return {**receipt, "operation": "inspect", "read_only": True,
            "record_exists": record["exists"], "provider_inventory_complete": True,
            "status": "OBSERVATION_ONLY_NOT_A_RESERVATION",
            "coordination_write_readiness": "NOT_EXERCISED_BY_READ_ONLY_INSPECTION",
            "admission": {"allowed_by_snapshot": receipt["count"] < REGIONAL_CLUSTER_CAP,
                          "reservation_acquired": False}}


def reserve(context, cluster_name: str, inventory_loader: Callable[[], Any], *, limit: int = REGIONAL_CLUSTER_CAP) -> dict:
    if isinstance(limit, bool) or not 1 <= limit <= REGIONAL_CLUSTER_CAP:
        raise RegionalAdmissionError("native regional cluster limit must be1..4; overrides cannot raise the ceiling")
    client = _client(context)
    reservation_id = str(uuid.uuid4())
    for _ in range(MAX_CAS_ATTEMPTS):
        previous = _read(client, context.account_id, context.region)
        providers = _provider_names(inventory_loader)
        if cluster_name in providers or cluster_name in previous["reservations"]:
            raise RegionalAdmissionError("cluster name already has provider state or a held native reservation; no resubmission")
        names = set(providers) | set(previous["reservations"])
        if len(names) + 1 > limit:
            raise RegionalAdmissionError("regional cluster cap4 is full, including pending/uncertain reservations")
        reservations = dict(previous["reservations"])
        reservations[cluster_name] = {"reservation_id": reservation_id, "state": "RESERVED", "created_at": _now(), "stack_arn": None}
        if _cas(client, context.account_id, context.region, previous, reservations):
            record = {"exists": True, "revision": previous["revision"] + 1, "reservations": reservations}
            return {**_receipt(context, record, providers), "operation": "reserve",
                    "cluster_name": cluster_name, "reservation_id": reservation_id, "state": "RESERVED"}
    raise RegionalAdmissionError("regional admission changed concurrently; no provider create was submitted")


def record_submission(context, receipt: dict, result) -> dict:
    """Retain the reservation even if submission result or metadata update is uncertain."""
    cluster = result.json_body.get("cluster")
    cluster = cluster if isinstance(cluster, dict) else {}
    stack = cluster.get("cloudformationStackArn")
    prefix = f"arn:aws:cloudformation:{context.region}:{context.account_id}:stack/{receipt['cluster_name']}/"
    bound_stack = stack if (cluster.get("clusterName") == receipt["cluster_name"]
                            and cluster.get("region") == context.region
                            and isinstance(stack, str) and stack.startswith(prefix)
                            and len(stack) > len(prefix)) else None
    state = "SUBMITTED" if result.success and bound_stack else "RECONCILE_REQUIRED"
    error = {"type": "ConditionalRevisionConflict", "message": "metadata CAS retry bound exhausted"}
    try:
        client = _client(context)
        for _ in range(MAX_CAS_ATTEMPTS):
            previous = _read(client, context.account_id, context.region)
            row = previous["reservations"].get(receipt["cluster_name"])
            if not row or row["reservation_id"] != receipt["reservation_id"]:
                raise RegionalAdmissionError("exact reservation identity changed; reconciliation required")
            reservations = dict(previous["reservations"])
            reservations[receipt["cluster_name"]] = {**row, "state": state, "stack_arn": bound_stack}
            if _cas(client, context.account_id, context.region, previous, reservations):
                return {**receipt, "state": state, "stack_arn": bound_stack,
                        "record_revision": previous["revision"] + 1,
                        "provider_submission_rc": result.returncode,
                        **({"provider_response_error": "Current create response cluster identity/region/stack binding is invalid"}
                           if result.success and not bound_stack else {})}
    except Exception as exc:
        error = exception_detail(exc)
    # Existing reserved row still fences capacity. Never turn a provider0 into
    # provider failure or release a slot because this metadata observation failed.
    return {**receipt, "state": "RECONCILE_REQUIRED", "provider_submission_rc": result.returncode,
            "metadata_update": "UNKNOWN_RESERVATION_REMAINS_HELD", "metadata_update_error": error}


def reconcile_deleted(context, inventory_loader, *, cluster_name: str,
                      reservation_id: str, expected_stack_arn: str) -> dict:
    """Release one explicitly selected reservation after native deletion proof."""
    if not reservation_id or not expected_stack_arn:
        raise RegionalAdmissionError("exact reservation ID and stack ARN are required")
    return _reconcile_deleted(context, inventory_loader, cluster_name=cluster_name,
                              reservation_id=reservation_id, expected_stack_arn=expected_stack_arn)


def reconcile_completed_delete(context, inventory_loader, *, cluster_name: str,
                               expected_stack_arn: str | None) -> dict:
    """Resolve the reservation bound to the exact stack deleted by this workflow."""
    return _reconcile_deleted(context, inventory_loader, cluster_name=cluster_name,
                              reservation_id=None, expected_stack_arn=expected_stack_arn)


def _reconcile_deleted(context, inventory_loader, *, cluster_name: str,
                       reservation_id: str | None, expected_stack_arn: str | None) -> dict:
    allow_absent = reservation_id is None
    client = _client(context)
    for _ in range(MAX_CAS_ATTEMPTS):
        previous = _read(client, context.account_id, context.region)
        row = previous["reservations"].get(cluster_name)
        if row is None and allow_absent:
            return {"schema_version": SCHEMA, "operation": "reconcile_deleted",
                    "account_id": context.account_id, "region": context.region,
                    "cluster_name": cluster_name, "stack_arn": expected_stack_arn,
                    "state": "NOT_APPLICABLE", "provider_mutation": False}
        if (not row or not expected_stack_arn or row.get("stack_arn") != expected_stack_arn
                or (reservation_id is not None and row["reservation_id"] != reservation_id)):
            raise RegionalAdmissionError("exact held reservation/recorded stack binding is required; uncertain unbound attempts stay held")
        reservation_id = row["reservation_id"]
        if cluster_name in _provider_names(inventory_loader):
            raise RegionalAdmissionError("provider cluster still exists; native reservation stays held")
        cfn = context.client("cloudformation")
        stacks = cfn.describe_stacks(StackName=expected_stack_arn).get("Stacks")
        if (not isinstance(stacks, list) or len(stacks) != 1
                or stacks[0].get("StackId") != expected_stack_arn
                or stacks[0].get("StackStatus") != "DELETE_COMPLETE"):
            raise RegionalAdmissionError("exact stack DELETE_COMPLETE proof is unavailable; reservation stays held")
        resources = []
        for page in cfn.get_paginator("list_stack_resources").paginate(StackName=expected_stack_arn):
            rows = page.get("StackResourceSummaries")
            if not isinstance(rows, list):
                raise RegionalAdmissionError("exact deleted stack resource inventory is invalid")
            resources.extend(rows)
        if not resources or any(not isinstance(item, dict) or not (
                item.get("ResourceStatus") == "DELETE_COMPLETE" or (
                    item.get("ResourceType") == "AWS::Logs::LogGroup" and item.get("ResourceStatus") == "DELETE_SKIPPED"))
                for item in resources):
            raise RegionalAdmissionError("stack retains unknown/live resources; reservation stays held")
        reservations = dict(previous["reservations"])
        del reservations[cluster_name]
        if _cas(client, context.account_id, context.region, previous, reservations):
            return {"schema_version": SCHEMA, "operation": "reconcile_deleted",
                    "account_id": context.account_id, "region": context.region,
                    "cluster_name": cluster_name, "reservation_id": reservation_id,
                    "stack_arn": expected_stack_arn, "state": "RELEASED_AFTER_STACK_RESOURCE_PROOF",
                    "record_revision": previous["revision"] + 1, "provider_mutation": False}
    raise RegionalAdmissionError("regional admission changed concurrently; reservation was not released")
