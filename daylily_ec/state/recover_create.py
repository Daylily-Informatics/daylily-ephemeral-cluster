"""Recover a pre-accounting state snapshot from exact failed-create evidence."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from daylily_ec.aws.context import AWSContext
from daylily_ec.pcluster.runner import describe_cluster
from daylily_ec.state.models import StateRecord, SlurmAccountingOutcome, SlurmAccountingReceipt
from daylily_ec.state.store import config_dir, write_state_record, write_slurm_accounting_receipt


def recover_create_state(*, preflight_file: Path, cluster_configuration: Path,
                         sequencing_receipt: Path, cost_center: str, results_receipt: Path | None = None,
                         heartbeat_email: str, heartbeat_disabled: bool,
                         accounting_recovery_receipt: Path | None = None) -> dict:
    """Persist only facts bound to the supplied run and live cluster generation.

    This does not create a cluster, change budgets, configure a headnode, or
    enable accounting. Heartbeat must explicitly remain disabled on this
    recovery surface; its original unpersisted schedule is not reconstructed.
    """
    if not heartbeat_disabled:
        raise ValueError("Recovery requires explicit --heartbeat-disabled; no schedule is inferred.")
    paths = [preflight_file, cluster_configuration, sequencing_receipt]
    if any(p.is_symlink() or not p.is_file() for p in paths):
        raise ValueError("Supply exact regular preflight, cluster YAML, and sequencing receipt files.")
    pre = json.loads(preflight_file.read_text())
    cfg = yaml.safe_load(cluster_configuration.read_text())
    seq = json.loads(sequencing_receipt.read_text())
    cluster, region, profile, account, run_id = (
        pre.get(k, "") for k in ("cluster_name", "region", "aws_profile", "account_id", "run_id")
    )
    if not all(isinstance(v, str) and v for v in (cluster, region, profile, account, run_id)):
        raise ValueError("Preflight lacks exact run identity.")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", cluster) or not re.fullmatch(r"\d{14}", run_id):
        raise ValueError("Invalid cluster or run identity.")
    tags = {t["Key"]: t["Value"] for t in cfg.get("Tags", [])}
    if cfg.get("Region") != region or tags.get("aws-parallelcluster-clustername") != cluster:
        raise ValueError("Cluster YAML does not match the preflight identity.")
    checks = {c["id"]: c for c in pre.get("checks", [])}
    required = ["iam.dyec_deploy_key_secret_policy", "iam.dayoa_deploy_key_secret_policy", "s3.role_config"]
    if any(checks.get(k, {}).get("status") != "PASS" for k in required):
        raise ValueError("Required source/key preflight evidence is missing or not PASS.")
    roles = checks["s3.role_config"]["details"]["roles"]
    association = seq.get("association", {})
    if (seq.get("schema_version") != "dyec.sequencing_input_readiness.v1"
            or seq.get("initial_import_status") != "SUCCEEDED"
            or association.get("Lifecycle") != "AVAILABLE"
            or seq.get("source_s3_uri") != roles["sequencing_data"]["uri"]):
        raise ValueError("Sequencing readiness evidence is incomplete or mismatched.")
    association_tags = {t["Key"]: t["Value"] for t in association.get("Tags", [])}
    if association_tags.get("aws:cloudformation:stack-name") != cluster:
        raise ValueError("Sequencing association belongs to another cluster.")
    aws = AWSContext.build_region(region, profile=profile)
    if aws.account_id != account:
        raise ValueError("Current AWS account does not match preflight.")
    described = describe_cluster(cluster, region, profile=profile)
    if not described.success or described.json_body.get("clusterStatus") not in {"CREATE_COMPLETE", "UPDATE_COMPLETE"}:
        raise ValueError("Exact cluster is not in a stable completed state.")
    live = described.json_body
    stack_arn = live.get("cloudformationStackArn", "")
    if f":{account}:stack/{cluster}/" not in stack_arn:
        raise ValueError("Live cluster stack identity does not match preflight.")
    if association_tags.get("aws:cloudformation:stack-id") != stack_arn:
        raise ValueError("Live cluster is a different generation than the sequencing receipt.")
    from daylily_ec.results_binding import (
        RESULTS_DRA_NAME, RESULTS_STORAGE_MODE, RESULTS_STORAGE_TAG, await_initial_results_import, resolve_results_binding, validate_results_binding,
    )
    generation = tags.get(RESULTS_STORAGE_TAG)
    results_dras = [
        dra for storage in cfg.get("SharedStorage", [])
        for dra in (storage.get("FsxLustreSettings") or {}).get("DataRepositoryAssociations", [])
        if dra.get("Name") == RESULTS_DRA_NAME
    ]
    if generation is not None or results_dras:
        if generation != RESULTS_STORAGE_MODE or len(results_dras) != 1:
            raise ValueError("Cannot recover a results DRA with missing or inconsistent storage generation.")
        if results_receipt is None or results_receipt.is_symlink() or not results_receipt.is_file():
            raise ValueError("Mirror generation recovery requires its exact --analysis-results-receipt.")
        evidence = json.loads(results_receipt.read_text())
        recorded = validate_results_binding(evidence["analysis_results_binding"])
        results_binding = resolve_results_binding(
            aws.client("fsx"), fsx_id=association["FileSystemId"], cluster_name=cluster, region=region,
            sync_mode="bidirectional" if results_dras[0].get("AutoImportPolicy") else "export-only",
            association_id=recorded["association_id"],
        )
        if recorded != results_binding:
            raise ValueError("Results DRA recovery receipt belongs to a different generation.")
        if evidence["prefix_admission"]["had_existing_results"] and not evidence.get("initial_import_task_id"):
            await_initial_results_import(aws.client("fsx"), results_binding)
    else:
        if results_receipt is not None:
            raise ValueError("A results receipt cannot be used with a historical cluster configuration.")
        results_binding = None
    # Recover the actual immutable bootstrap policy, rather than applying the
    # StateRecord default to a cluster explicitly created with health disabled.
    boot_uri = cfg["HeadNode"]["CustomActions"]["OnNodeConfigured"]["Args"][1]
    boot = urlsplit(boot_uri)
    if (boot.scheme != "s3" or not boot.netloc or boot.query or boot.fragment
            or not re.search(r"/releases/sha256-[0-9a-f]{64}/?$", boot.path)):
        raise ValueError("Exact immutable bootstrap URI required to recover node-health policy")
    policy_object = aws.client("s3").get_object(
        Bucket=boot.netloc, Key=boot.path.strip("/") + "/fsx_node_health_policy.json",
    )
    policy_bytes = policy_object["Body"].read(65537)
    if (len(policy_bytes) > 65536 or policy_object.get("Metadata", {}).get("daylily-sha256")
            != hashlib.sha256(policy_bytes).hexdigest()):
        raise ValueError("Immutable bootstrap health policy checksum is missing or mismatched")
    health_policy = json.loads(policy_bytes)
    if (health_policy.get("schema") != "dyec.fsx.node_health.v1"
            or health_policy.get("mode") not in {"disabled", "observe", "recover"}):
        raise ValueError("Invalid immutable bootstrap node-health policy")
    recovery_authorized = health_policy["mode"] == "recover"
    expected_authorization = (
        "replace-compute-nodes-and-interrupt-jobs-preserve-fsx-and-controller-locks"
        if recovery_authorized else ""
    )
    if health_policy.get("recovery_authorization") != expected_authorization:
        raise ValueError("Immutable health recovery authorization does not match its mode")
    # Registry read only: never create or raise a budget during state recovery.
    from daylily_ec.aws.cost_centers import get_cost_center
    center = get_cost_center(aws.client("dynamodb"), cost_center)
    if center is None or center.status != "active":
        raise ValueError("The explicit cost center must already be active.")
    root = config_dir()
    output = root / f"state_{cluster}_{run_id}.json"
    recovered_config = root / f"{cluster}_recovered_config_{run_id}.yaml"
    final_hash = hashlib.sha256(cluster_configuration.read_bytes()).hexdigest()
    if output.exists():
        old = json.loads(output.read_text())
        if (old.get("final_cluster_config_sha256") != final_hash
                or old.get("preflight_report_path") != str(preflight_file.resolve())
                or old.get("cfn_stack_name") != stack_arn):
            raise ValueError("Existing state is not owned by this exact recovery.")
        if not accounting_recovery_receipt:
            raise ValueError("Recovery state already exists; provide the terminal accounting receipt to finalize.")
    elif recovered_config.exists() or recovered_config.is_symlink():
        raise ValueError("Recovered config already exists without an owned state; refusing overwrite.")
    settings = {
        "cluster_name": cluster, "sequencing_data_s3_uri": seq["source_s3_uri"],
        "dyec_deploy_key_secret_arn": checks[required[0]]["details"]["secret_arn"],
        "dayoa_deploy_key_secret_arn": checks[required[1]]["details"]["secret_arn"],
        "cost_center_name": cost_center, "cost_center_monthly_cap_usd": str(center.monthly_cap_usd),
        "cost_center_allowed_users": ",".join(center.allowed_users),
        "heartbeat_email": heartbeat_email, "heartbeat_schedule": "",
    }
    if results_binding:
        settings["analysis_results_sync_mode"] = results_binding["sync_mode"]
    state = StateRecord(
        run_id=run_id, cluster_name=cluster, region=region, region_az=pre["region_az"],
        aws_profile=profile, account_id=account, cfn_stack_name=stack_arn,
        cluster_yaml_path=str(cluster_configuration.resolve()),
        preflight_report_path=str(preflight_file.resolve()), final_cluster_config_sha256=final_hash,
        resolved_cli_config_path=str(recovered_config),
        sequencing_data_s3_uri=seq["source_s3_uri"],
        sequencing_data_repository_association_id=association["AssociationId"],
        sequencing_dra_receipt_path=str(sequencing_receipt.resolve()),
        analysis_results_storage=generation or "", analysis_results_binding=results_binding,
        fsx_file_system_id=association["FileSystemId"], fsx_owner="PARALLELCLUSTER",
        fsx_lifecycle="CLUSTER_BOUND", reference_s3_uri=roles["reference"]["uri"],
        fsx_node_health_mode=health_policy["mode"], fsx_node_health_policy=health_policy,
        fsx_node_health_recovery_authorized=recovery_authorized,
        control_data_s3_uri=roles["control_data"]["uri"], stage_s3_uri=roles["staging"]["uri"],
        export_destination_s3_uri=roles["export_destination"]["uri"],
        bucket=roles["reference"]["bucket"], cluster_budget_name=tags["aws-parallelcluster-project"],
        public_subnet_id=cfg["HeadNode"]["Networking"]["SubnetId"],
        heartbeat_requested_mode="off",
        heartbeat_email=heartbeat_email, heartbeat_schedule_expression="",
        slurm_accounting_requested_mode="on",
    )
    if accounting_recovery_receipt:
        receipt = json.loads(accounting_recovery_receipt.read_text())
        expected = {"schema_version": "dyec.slurm_accounting_recovery.v1", "ok": True,
                    "terminal": True, "status": "complete", "cluster": cluster,
                    "region": region, "aws_account_id": account,
                    "cluster_configuration_sha256": final_hash, "accounting_verified": True,
                    "final_cluster_state": "UPDATE_COMPLETE", "final_fleet_state": "RUNNING"}
        if any(receipt.get(k) != v for k, v in expected.items()):
            raise ValueError("Accounting receipt is not a successful exact-run recovery.")
        standard_receipt = SlurmAccountingReceipt(
            requested_mode="on", stage_reached="complete", stack_name=receipt["accounting_stack_name"],
            provider_accounting_stack_name=receipt["accounting_stack_name"],
            update_config_path=receipt["update_configuration_path"],
            terminal_cluster_state=receipt["final_cluster_state"],
            terminal_fleet_state=receipt["final_fleet_state"], fleet_restored=True,
            service_created=receipt["service_created"], database_name=receipt["database_name"],
            db_username=receipt["db_username"], privatelink_stack_name=receipt.get("privatelink_stack_name") or "",
            consumer_vpc_id=receipt["consumer_vpc_id"], provider_instance_type=receipt["instance_type"],
        )
        state.slurm_accounting_outcome = SlurmAccountingOutcome.ENABLED
        state.slurm_accounting_receipt_path = str(write_slurm_accounting_receipt(
            standard_receipt, cluster_name=cluster, run_id=run_id
        ))
        state.slurm_accounting_stack_name = receipt["accounting_stack_name"]
        state.slurm_accounting_service_created = receipt["service_created"]
    recovered_config.write_text(yaml.safe_dump({"ephemeral_cluster": {"config": {
        k: ["USESETVALUE", "", v] for k, v in settings.items()
    }}}, sort_keys=False))
    written = write_state_record(state)
    return {"ok": True, "schema_version": "dyec.state.recover_create.v1", "state_file": str(written),
            "resolved_config": str(recovered_config), "cluster": cluster,
            "heartbeat_enabled": False, "accounting_enabled": state.slurm_accounting_outcome == SlurmAccountingOutcome.ENABLED}
