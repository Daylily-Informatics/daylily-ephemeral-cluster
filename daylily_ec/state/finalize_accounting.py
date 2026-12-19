"""Finalize an existing create snapshot from exact accounting recovery evidence."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from daylily_ec.aws.context import AWSContext
from daylily_ec.pcluster.runner import describe_cluster, describe_compute_fleet
from daylily_ec.state.models import SlurmAccountingReceipt, StateRecord


def _read(path: Path, expected_sha256: str) -> tuple[bytes, dict]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Evidence must be an exact regular file, not a symlink.")
    data = path.read_bytes()
    if len(data) > 4 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != expected_sha256:
        raise ValueError("Evidence changed since review or exceeds the size limit.")
    return data, json.loads(data)


def finalize_accounting_state(*, state_file: Path, state_sha256: str,
                              recovery_receipt: Path, recovery_sha256: str,
                              output_file: Path) -> dict:
    """Write a new snapshot; retain the original failure and heartbeat settings.

    Only the accounting fields change. The recovery must bind the original
    source YAML and the still-existing cluster generation. No AWS mutation,
    cluster creation, inferred state selection, or failure-fence bypass occurs.
    """
    original, state = _read(state_file, state_sha256)
    recovery_data, receipt = _read(recovery_receipt, recovery_sha256)
    StateRecord.model_validate(state)
    if state.get("slurm_accounting_requested_mode") != "on" or state.get(
        "slurm_accounting_outcome"
    ) not in {"WARNING", "RECOVERY REQUIRED"}:
        raise ValueError("The source must be an existing failed accounting create snapshot.")
    source = Path(state["cluster_yaml_path"])
    if source.is_symlink() or not source.is_file():
        raise ValueError("The original cluster YAML is unavailable.")
    expected = {
        "schema_version": "dyec.slurm_accounting_recovery.v1", "ok": True,
        "terminal": True, "status": "complete", "accounting_verified": True,
        "cluster": state["cluster_name"], "region": state["region"],
        "region_az": state["region_az"], "aws_profile": state["aws_profile"],
        "aws_account_id": state["account_id"],
        "cluster_configuration_path": str(source.resolve()),
        "cluster_configuration_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "final_cluster_state": "UPDATE_COMPLETE", "final_fleet_state": "RUNNING",
    }
    if any(type(receipt.get(k)) is not type(v) or receipt[k] != v for k, v in expected.items()):
        raise ValueError("Accounting recovery does not prove this exact successful attempt.")
    update = Path(receipt["update_configuration_path"])
    if (update.is_symlink() or not update.is_file()
            or hashlib.sha256(update.read_bytes()).hexdigest() != receipt["update_configuration_sha256"]):
        raise ValueError("The verified accounting update configuration has changed.")
    aws = AWSContext.build_region(state["region"], profile=state["aws_profile"])
    if aws.account_id != state["account_id"]:
        raise ValueError("Current AWS account differs from the original create.")
    cluster = describe_cluster(state["cluster_name"], state["region"], profile=state["aws_profile"])
    fleet = describe_compute_fleet(state["cluster_name"], state["region"], profile=state["aws_profile"])
    if (not cluster.success or not fleet.success
            or cluster.json_body.get("clusterStatus") != "UPDATE_COMPLETE"
            or fleet.json_body.get("status") != "RUNNING"):
        raise ValueError("Live cluster and fleet do not match the terminal recovery.")
    sequencing = json.loads(Path(state["sequencing_dra_receipt_path"]).read_text())
    association = sequencing["association"]
    tags = {t["Key"]: t["Value"] for t in association["Tags"]}
    if (tags.get("aws:cloudformation:stack-id") != cluster.json_body.get("cloudformationStackArn")
            or association["FileSystemId"] != state["fsx_file_system_id"]
            or association["AssociationId"] != state["sequencing_data_repository_association_id"]
            or sequencing["initial_import_status"] != "SUCCEEDED"):
        raise ValueError("The live cluster generation differs from the original sequencing binding.")
    standard = SlurmAccountingReceipt(
        requested_mode="on", stage_reached="complete", stack_name=receipt["accounting_stack_name"],
        provider_accounting_stack_name=receipt["accounting_stack_name"],
        privatelink_stack_name=receipt.get("privatelink_stack_name") or "",
        consumer_vpc_id=receipt["consumer_vpc_id"], database_name=receipt["database_name"],
        db_username=receipt["db_username"], provider_instance_type=receipt["instance_type"],
        create_approval_flag=receipt["create_slurm_accounting_if_missing"],
        cost_acknowledgement_flag=receipt["acknowledge_slurm_accounting_create_cost"],
        service_created=receipt["service_created"], update_config_path=receipt["update_configuration_path"],
        terminal_cluster_state="UPDATE_COMPLETE", terminal_fleet_state="RUNNING", fleet_restored=True,
    )
    if not output_file.is_absolute() or output_file.parent.resolve() != state_file.parent.resolve():
        raise ValueError("The new snapshot must be beside the original exact state file.")
    accounting_file = output_file.with_suffix(".accounting.json")
    provenance_file = output_file.with_suffix(".recovery.json")
    if any(p.exists() or p.is_symlink() for p in (output_file, accounting_file, provenance_file)):
        raise FileExistsError("Recovery outputs already exist; inspect them instead of overwriting.")
    if state_file.read_bytes() != original or recovery_receipt.read_bytes() != recovery_data:
        raise ValueError("Evidence changed during finalization.")
    result = dict(state)
    result.update(slurm_accounting_outcome="ENABLED", slurm_accounting_recovery_required=False,
                  slurm_accounting_receipt_path=str(accounting_file),
                  slurm_accounting_stack_name=receipt["accounting_stack_name"],
                  slurm_accounting_service_created=receipt["service_created"])
    StateRecord.model_validate(result)
    provenance = {"schema_version": "dyec.state.finalize_accounting.v1", "ok": True,
                  "state_file": str(output_file), "original_state_file": str(state_file),
                  "original_state_sha256": state_sha256, "recovery_receipt": str(recovery_receipt),
                  "recovery_sha256": recovery_sha256, "cluster": state["cluster_name"]}
    for path, payload in ((accounting_file, standard.model_dump(mode="json")),
                          (provenance_file, provenance), (output_file, result)):
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
            handle.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    return provenance
