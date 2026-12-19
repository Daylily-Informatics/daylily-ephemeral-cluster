"""Read-only identity check for an explicitly approved campaign invocation.

This does not grant approval, dispatch work, or replace workflow receipts. The
operator supplies the human decision and exact native creation state; every
invocation is checked afresh. There is no default cluster or account.
"""

from __future__ import annotations

import json
import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


CONTEXT_SCHEMA = "dyec.catalog_campaign_context.v1"
CHECK_SCHEMA = "dyec.catalog_campaign_target_check.v1"
_NUMERIC_TAG = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:\.[0-9]+)?$")


class CampaignTargetError(ValueError):
    """An explicit approval, invocation, or native target binding is absent."""


def _object(path: Path) -> dict[str, Any]:
    if not path.is_absolute() or not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
        raise CampaignTargetError(f"Expected an explicit bounded JSON file: {path}")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise CampaignTargetError(f"Expected a JSON object: {path}")
    return value


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(c in value for c in "\r\n\x00"):
        raise CampaignTargetError(f"Missing or invalid explicit {field}")
    return value


def _native_observation(target: dict[str, str]) -> dict[str, str]:
    """Use native DYEC read-only provider helpers; never discover a replacement."""
    from daylily_ec.aws.cluster_tags import stack_id_from_describe_cluster
    from daylily_ec.aws.context import AWSContext
    from daylily_ec.pcluster.runner import describe_cluster
    from daylily_ec.run_mounts import describe_fsx_file_system, resolve_fsx_file_system_id

    aws = AWSContext.build(target["region_az"], profile=target["profile"])
    if aws.account_id != target["account_id"] or aws.region != target["region"]:
        raise CampaignTargetError("Current AWS account/region differs from the approved target")
    described = describe_cluster(target["cluster"], target["region"], profile=target["profile"])
    if not described.success:
        raise CampaignTargetError("Native cluster description failed")
    cluster = described.json_body
    if cluster.get("clusterStatus") not in {"CREATE_COMPLETE", "UPDATE_COMPLETE"}:
        raise CampaignTargetError("The approved cluster is not in a completed lifecycle state")
    if cluster.get("computeFleetStatus") != "RUNNING":
        raise CampaignTargetError("The approved compute fleet is not running")
    head = cluster.get("headNode") or {}
    if head.get("state") != "running":
        raise CampaignTargetError("The approved headnode is not running")
    instance_id = _text(head.get("instanceId"), "current headnode instance")
    reservations = aws.client("ec2").describe_instances(InstanceIds=[instance_id])["Reservations"]
    instances = [instance for reservation in reservations for instance in reservation["Instances"]]
    if len(instances) != 1:
        raise CampaignTargetError("Current headnode EC2 identity is ambiguous")
    fsx_client = aws.client("fsx")
    fsx_id = resolve_fsx_file_system_id(fsx_client, target["cluster"])
    filesystem = describe_fsx_file_system(fsx_client, fsx_id)
    if filesystem.get("Lifecycle") != "AVAILABLE":
        raise CampaignTargetError("The approved FSx filesystem is not available")
    return {
        "profile": aws.profile,
        "account_id": aws.account_id,
        "region": aws.region,
        "region_az": instances[0]["Placement"]["AvailabilityZone"],
        "cluster": _text(cluster.get("clusterName"), "current cluster name"),
        "cluster_stack_id": stack_id_from_describe_cluster(cluster),
        "headnode_instance_id": instance_id,
        "fsx_file_system_id": fsx_id,
    }


def check_campaign_target(
    *,
    context_file: Path,
    command_id: str,
    analysis_id: str,
    action: str,
    observe: Callable[[dict[str, str]], dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Check one held-or-approved context; unresolved files fail before AWS.

    ``observe`` is an injectable read-only boundary for focused contract checks.
    Production callers use the native DYEC implementation above.
    """
    context = _object(context_file)
    if context.get("schema_version") != CONTEXT_SCHEMA:
        raise CampaignTargetError("Unknown campaign context schema")
    approval = context.get("approval")
    if not isinstance(approval, dict) or approval.get("status") != "approved":
        raise CampaignTargetError("G2.5 human checkpoint remains held")
    _text(approval.get("evidence"), "original human approval evidence")
    if action not in {"catalog-dry", "workflow-continue"} or action not in approval.get("allowed_actions", []):
        raise CampaignTargetError("This invocation action is outside the recorded human scope")
    target_raw = context.get("target")
    invocation = context.get("invocation")
    if not isinstance(target_raw, dict) or not isinstance(invocation, dict):
        raise CampaignTargetError("Explicit target and invocation objects are required")
    target = {
        key: _text(target_raw.get(key), f"target.{key}")
        for key in (
            "profile", "account_id", "region", "region_az", "cluster",
            "cluster_stack_id", "headnode_instance_id", "fsx_file_system_id",
            "state_file", "state_run_id", "state_sha256",
            "accounting_receipt", "accounting_receipt_sha256",
            "sequencing_receipt", "sequencing_receipt_sha256",
        )
    }
    if not re.fullmatch(r"[0-9]{12}", target["account_id"]):
        raise CampaignTargetError("Account must be the explicit twelve-digit account ID")
    if target["region_az"][:-1] != target["region"]:
        raise CampaignTargetError("Approved AZ and region disagree")
    if not re.fullmatch(r"i-[0-9a-f]{8,17}", target["headnode_instance_id"]):
        raise CampaignTargetError("Headnode must be an actual EC2 instance ID")
    if not re.fullmatch(r"fs-[0-9a-f]{8,17}", target["fsx_file_system_id"]):
        raise CampaignTargetError("FSx must be an actual filesystem ID")
    if (
        not target["cluster_stack_id"].startswith(
            f"arn:aws:cloudformation:{target['region']}:{target['account_id']}:stack/{target['cluster']}/"
        )
        or not target["cluster_stack_id"].rsplit("/", 1)[-1]
    ):
        raise CampaignTargetError("The exact cluster generation ARN is required")
    if invocation.get("command_id") != command_id or invocation.get("analysis_id") != analysis_id:
        raise CampaignTargetError("Invocation differs from the approved command or analysis")
    if invocation.get("action") != action:
        raise CampaignTargetError("Invocation action differs from the approved scope")
    for key in ("dayoa_git_tag", "dyec_version"):
        if not _NUMERIC_TAG.fullmatch(_text(invocation.get(key), f"invocation.{key}")):
            raise CampaignTargetError(f"invocation.{key} requires a released numeric pin")
    for key in ("executing_entity", "cost_center", "dy_command"):
        _text(invocation.get(key), f"invocation.{key}")
    if invocation.get("cluster_budget_name") != target["cluster"]:
        raise CampaignTargetError("Cluster budget must match the approved cluster exactly")
    inputs_json = Path(_text(invocation.get("inputs_json"), "invocation.inputs_json"))
    if not inputs_json.is_absolute() or not inputs_json.is_file():
        raise CampaignTargetError("The exact absolute inputs JSON file is required")
    from daylily_ec.manifest_set import load_analysis_inputs
    load_analysis_inputs(inputs_json)
    if action == "workflow-continue":
        for key in (
            "analysis_root", "reuse_local_git_commit", "continue_from_dry_attempt",
            "expect_dry_proof_sha256", "continuation_id",
        ):
            _text(invocation.get(key), f"invocation.{key}")

    # Root ``dyec create`` owns its saved state, accounting result, and
    # sequencing-input readiness receipt. It does not emit create-request's
    # separate terminal schema. Bind the actual native evidence bytes.
    evidence = {}
    for path_key, hash_key in (
        ("state_file", "state_sha256"),
        ("accounting_receipt", "accounting_receipt_sha256"),
        ("sequencing_receipt", "sequencing_receipt_sha256"),
    ):
        if not re.fullmatch(r"[0-9a-f]{64}", target[hash_key]):
            raise CampaignTargetError(f"Expected an explicit SHA256 for target.{path_key}")
        path = Path(target[path_key])
        evidence[path_key] = _object(path)
        if hashlib.sha256(path.read_bytes()).hexdigest() != target[hash_key]:
            raise CampaignTargetError(f"Native {path_key} differs from its approved digest")
    state = evidence["state_file"]
    expected_state = {
        "cluster_name": target["cluster"], "aws_profile": target["profile"],
        "account_id": target["account_id"], "region": target["region"],
        "region_az": target["region_az"], "run_id": target["state_run_id"],
        "fsx_file_system_id": target["fsx_file_system_id"],
    }
    if any(state.get(key) != value for key, value in expected_state.items()):
        raise CampaignTargetError("Saved native DYEC state differs from the approved target")
    if (
        state.get("slurm_accounting_receipt_path") != target["accounting_receipt"]
        or state.get("sequencing_dra_receipt_path") != target["sequencing_receipt"]
        or state.get("slurm_accounting_outcome") != "ENABLED"
        or state.get("slurm_accounting_recovery_required") is not False
    ):
        raise CampaignTargetError("Saved state does not bind successful native create evidence")
    accounting = evidence["accounting_receipt"]
    if (
        accounting.get("stage_reached") != "complete"
        or accounting.get("requested_mode") != "on"
        or accounting.get("recovery_required") is not False
        or accounting.get("fleet_restored") is not True
        or accounting.get("terminal_cluster_state") not in {"CREATE_COMPLETE", "UPDATE_COMPLETE"}
        or accounting.get("terminal_fleet_state") != "RUNNING"
    ):
        raise CampaignTargetError("Native accounting receipt has not completed successfully")
    sequencing = evidence["sequencing_receipt"]
    association = sequencing.get("association") or {}
    imported = sequencing.get("initial_import_task") or {}
    tags = {tag.get("Key"): tag.get("Value") for tag in association.get("Tags", [])}
    if (
        sequencing.get("schema_version") != "dyec.sequencing_input_readiness.v1"
        or sequencing.get("source_s3_uri") != state.get("sequencing_data_s3_uri")
        or sequencing.get("initial_import_status") != "SUCCEEDED"
        or association.get("AssociationId") != state.get("sequencing_data_repository_association_id")
        or association.get("FileSystemId") != target["fsx_file_system_id"]
        or association.get("Lifecycle") != "AVAILABLE"
        or tags.get("aws:cloudformation:stack-id") != target["cluster_stack_id"]
        or imported.get("FileSystemId") != target["fsx_file_system_id"]
        or imported.get("Lifecycle") != "SUCCEEDED"
        or (imported.get("Status") or {}).get("FailedCount") != 0
    ):
        raise CampaignTargetError("Native sequencing readiness is incomplete or belongs to another target")
    observed = (observe or _native_observation)(target)
    for key in (
        "profile", "account_id", "region", "region_az", "cluster", "cluster_stack_id",
        "headnode_instance_id", "fsx_file_system_id",
    ):
        if observed.get(key) != target[key]:
            raise CampaignTargetError(f"Current {key} differs from the approved cluster creation")
    return {
        "schema_version": CHECK_SCHEMA,
        "target_matches": True,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "context_file": str(context_file),
        "target": observed,
        "invocation": invocation,
        "execution_authorized_by_check": False,
        "dispatched": False,
        "limitations": (
            "Read-only last-check observation, not an atomic dispatch fence. "
            "Use the exact reviewed native invocation immediately; a changed "
            "target or scope returns to the human checkpoint."
        ),
    }
