"""Cluster deletion workflow for the ``dyec delete`` command."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import boto3
import requests
import typer
import yaml
from botocore.exceptions import ClientError

from daylily_ec import ui
from daylily_ec.aws.context import resolve_profile
from daylily_ec.aws.heartbeat import delete_heartbeat_resources
from daylily_ec.pcluster.monitor import get_cluster_status, wait_for_deletion
from daylily_ec.pcluster.runner import delete_cluster as start_delete_cluster
from daylily_ec.pcluster.runner import describe_cluster, list_clusters
from daylily_ec.run_mounts import RunMountError, wait_for_deleted_association
from daylily_ec.state.models import StateRecord
from daylily_ec.state.store import load_state_record

POLL_INTERVAL_SECONDS = 15.0
CONFIRMATION_TEXT = "please delete"
FSX_CLEANUP_TIMEOUT_SECONDS = 3600
FSX_CLEANUP_POLL_INTERVAL_SECONDS = 30
MAX_CLUSTER_CONFIGURATION_BYTES = 4 * 1024 * 1024


@dataclass
class DeleteOptions:
    cluster_name: Optional[str]
    region: Optional[str]
    profile: Optional[str]
    state_file: Optional[Path] = None
    yes: bool = False
    poll_interval: float = POLL_INTERVAL_SECONDS
    results_drain_receipt: Optional[Path] = None
    force: bool = False
    results_drain: dict[str, Any] | None = field(default=None, init=False)
    capacity_reconciliation: dict[str, Any] | None = field(default=None, init=False)


@dataclass
class ResolvedDeleteOptions:
    cluster_name: str
    region: str
    profile: str
    state_file: Optional[Path]
    yes: bool
    poll_interval: float
    results_drain_receipt: Optional[Path] = None
    force: bool = False


class ClusterConfigurationUnavailable(RuntimeError):
    """A listed cluster has no retrievable persisted configuration object."""


@dataclass(frozen=True)
class OtherClusterFsxReferenceReport:
    """Known FSx references and clusters whose configuration cannot be read."""

    references: dict[str, list[str]]
    unavailable_configurations: dict[str, str]
    mirrored: bool = False
    headnode_instance_id: str | None = None


def _load_state(state_file: Optional[Path]) -> Optional[StateRecord]:
    if state_file is None:
        return None
    path = state_file.expanduser().resolve()
    if not path.is_file():
        raise RuntimeError(f"State file not found: {path}")
    return load_state_record(path)


def _resolve_delete_options(
    options: DeleteOptions,
    *,
    prompt_fn=typer.prompt,
) -> tuple[ResolvedDeleteOptions, Optional[StateRecord]]:
    state = _load_state(options.state_file)

    cluster_name = (options.cluster_name or (state.cluster_name if state else "") or "").strip()
    if not cluster_name:
        cluster_name = str(prompt_fn("Enter the AWS ParallelCluster cluster name")).strip()

    region = (options.region or (state.region if state else "") or "").strip()
    if not region:
        region = str(prompt_fn("Enter the AWS region where the cluster is located")).strip()

    profile_hint = options.profile or (state.aws_profile if state else None)
    profile = resolve_profile(profile_hint)

    return (
        ResolvedDeleteOptions(
            cluster_name=cluster_name,
            region=region,
            profile=profile,
            state_file=options.state_file,
            yes=options.yes,
            poll_interval=options.poll_interval,
            results_drain_receipt=options.results_drain_receipt,
            force=options.force,
        ),
        state,
    )


def find_fsx_associations(fsx_client, cluster_name: str) -> list[str]:
    """Return FSx file system IDs tagged to *cluster_name*."""
    associations: list[str] = []
    paginator = fsx_client.get_paginator("describe_file_systems")
    for page in paginator.paginate():
        for filesystem in page.get("FileSystems", []):
            tags = {
                tag.get("Key"): tag.get("Value")
                for tag in filesystem.get("Tags", [])
                if tag.get("Key")
            }
            if tags.get("parallelcluster:cluster-name") == cluster_name:
                fsx_id = filesystem.get("FileSystemId")
                if fsx_id:
                    associations.append(str(fsx_id))
    return associations


def _download_cluster_configuration(description: Mapping[str, Any]) -> Mapping[str, Any]:
    """Download the exact persisted ParallelCluster YAML from its signed URL."""
    reference = description.get("clusterConfiguration")
    raw_url = str(reference.get("url") or "") if isinstance(reference, Mapping) else ""
    parsed = urlparse(raw_url)
    hostname = str(parsed.hostname or "").lower()
    if parsed.scheme != "https" or not hostname.endswith(".amazonaws.com"):
        raise RuntimeError("the cluster configuration reference is unavailable or invalid")
    try:
        response = requests.get(raw_url, timeout=30, allow_redirects=False)
        response.raise_for_status()
    except requests.RequestException as exc:
        # Say what actually failed. The URL is presigned and carries a
        # versionId, so a scoped deployer holding only s3:GetObject -- not
        # s3:GetObjectVersion -- gets a 403 here and the delete aborts with the
        # cluster still running. Diagnosing that from a generic message means
        # extracting the presigned URL by hand and replaying it.
        status = getattr(getattr(exc, "response", None), "status_code", None)
        detail = f" (HTTP {status})" if status else ""
        hint = ""
        if status == 403:
            hint = (
                " The presigned URL is version-scoped; this usually means the "
                "calling principal is missing s3:GetObjectVersion on the "
                "ParallelCluster configuration bucket."
            )
        error_type = (
            ClusterConfigurationUnavailable if status == 404 else RuntimeError
        )
        raise error_type(f"the cluster configuration download failed{detail}.{hint}") from exc
    content = bytes(response.content)
    if not content or len(content) > MAX_CLUSTER_CONFIGURATION_BYTES:
        raise RuntimeError("the cluster configuration size is invalid")
    try:
        configuration = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        raise RuntimeError("the cluster configuration YAML is invalid") from exc
    if not isinstance(configuration, Mapping):
        raise RuntimeError("the cluster configuration must be a mapping")
    return configuration


def _configured_fsx_ids(description: Mapping[str, Any]) -> list[str]:
    """Return explicit external FSx IDs from one cluster's persisted config."""
    configuration = _download_cluster_configuration(description)
    ids: set[str] = set()
    for storage in configuration.get("SharedStorage") or []:
        if not isinstance(storage, Mapping) or storage.get("StorageType") != "FsxLustre":
            continue
        settings = storage.get("FsxLustreSettings") or {}
        if not isinstance(settings, Mapping):
            continue
        file_system_id = str(settings.get("FileSystemId") or "").strip()
        if file_system_id:
            ids.add(file_system_id)
    return sorted(ids)


def _rollback_has_no_storage_consumers(
    description: Mapping[str, Any], *, region: str, profile: str,
    report_inventory: bool = False,
) -> bool:
    """Prove a failed create rolled back, retaining at most diagnostic logs.

    ParallelCluster still lists these stacks even though rollback removed the
    versioned configuration object. This is a lifecycle classification, not a
    missing-configuration fallback. Any other surviving resource requires the
    normal configuration-based ownership check.
    """
    if (
        description.get("clusterStatus") != "CREATE_FAILED"
        or description.get("cloudFormationStackStatus") != "ROLLBACK_COMPLETE"
        or description.get("headNode")
    ):
        return False
    stack_arn = description.get("cloudformationStackArn")
    if not isinstance(stack_arn, str) or not stack_arn:
        raise RuntimeError("rolled-back cluster has no exact CloudFormation stack identity")
    client = boto3.Session(profile_name=profile, region_name=region).client("cloudformation")
    inventory: list[Mapping[str, Any]] = []
    try:
        pages = client.get_paginator("list_stack_resources").paginate(StackName=stack_arn)
        for page in pages:
            resources = page.get("StackResourceSummaries")
            if not isinstance(resources, list):
                raise RuntimeError("invalid resource inventory")
            for resource in resources:
                if not isinstance(resource, Mapping):
                    raise RuntimeError("invalid resource record")
                inventory.append(resource)
                status = resource.get("ResourceStatus")
                if status == "DELETE_COMPLETE":
                    continue
                if (
                    status == "DELETE_SKIPPED"
                    and resource.get("ResourceType") == "AWS::Logs::LogGroup"
                ):
                    continue
                return False
    except Exception:
        raise RuntimeError("could not verify rolled-back cluster resources") from None
    if not inventory:
        raise RuntimeError("rolled-back cluster resource inventory is empty")
    if report_inventory:
        ui.info("Verified completed rollback: no surviving storage consumers.")
        ui.detail("Exact stack", stack_arn)
        ui.detail("Resource count", str(len(inventory)))
        for resource in inventory:
            physical_id = str(resource.get("PhysicalResourceId") or "")
            if urlparse(physical_id).scheme in {"http", "https"}:
                physical_id = urlparse(physical_id)._replace(query="", fragment="").geturl()
            ui.detail(
                str(resource.get("LogicalResourceId") or "unnamed resource"),
                " | ".join((str(resource.get("ResourceType") or ""), physical_id,
                            str(resource.get("ResourceStatus") or ""))),
            )
    return True


def _find_other_cluster_fsx_references(
    fsx_client: Any,
    cluster_name: str,
    region: str,
    *,
    profile: str,
) -> OtherClusterFsxReferenceReport:
    """Map known FSx references and report unreadable remaining configurations.

    A missing persisted configuration is not proof that a cluster has no FSx
    attachments.  Callers must preserve target FSx filesystems whenever this
    report contains unavailable configurations.
    """
    inventory = list_clusters(region, profile=profile)
    if not inventory.success:
        raise RuntimeError(inventory.message or inventory.stderr or "unable to list clusters")

    references: dict[str, list[str]] = {}
    unavailable_configurations: dict[str, str] = {}
    for record in inventory.json_body.get("clusters", []):
        other_name = str(record.get("clusterName") or "").strip()
        if not other_name or other_name == cluster_name:
            continue
        description = describe_cluster(other_name, region, profile=profile)
        if not description.success:
            raise RuntimeError(
                f"unable to describe remaining cluster '{other_name}': "
                f"{description.message or description.stderr or 'unknown error'}"
            )
        try:
            empty_rollback = _rollback_has_no_storage_consumers(
                description.json_body, region=region, profile=profile
            )
            referenced_ids = (
                set() if empty_rollback else set(_configured_fsx_ids(description.json_body))
            )
        except ClusterConfigurationUnavailable as exc:
            unavailable_configurations[other_name] = str(exc)
            referenced_ids = set()
        except RuntimeError as exc:
            raise RuntimeError(f"remaining cluster '{other_name}': {exc}") from None
        referenced_ids.update(find_fsx_associations(fsx_client, other_name))
        for file_system_id in referenced_ids:
            references.setdefault(file_system_id, []).append(other_name)
    return OtherClusterFsxReferenceReport(
        references={
            file_system_id: sorted(names)
            for file_system_id, names in references.items()
        },
        unavailable_configurations=dict(sorted(unavailable_configurations.items())),
    )


def _describe_fsx(fsx_client: Any, file_system_id: str) -> Mapping[str, Any] | None:
    try:
        rows = fsx_client.describe_file_systems(FileSystemIds=[file_system_id]).get(
            "FileSystems", []
        )
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code") or "")
        if code in {"FileSystemNotFound", "FileSystemNotFoundException"}:
            return None
        raise
    return rows[0] if rows else None


def _detach_fsx_dras_without_s3_delete(
    fsx_client: Any,
    file_system_id: str,
    *,
    timeout_seconds: int = FSX_CLEANUP_TIMEOUT_SECONDS,
) -> None:
    """Detach every DRA on one FSx without deleting its S3-side data."""
    response = fsx_client.describe_data_repository_associations(
        Filters=[{"Name": "file-system-id", "Values": [file_system_id]}]
    )
    for association in response.get("Associations", []) or []:
        association_id = str(association.get("AssociationId") or "")
        if not association_id:
            continue
        lifecycle = str(association.get("Lifecycle") or "").upper()
        if lifecycle in {"DELETED", "DELETING"}:
            continue
        try:
            deleted = fsx_client.delete_data_repository_association(
                AssociationId=association_id,
                DeleteDataInFileSystem=False,
            )
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code") or "")
            if code in {"DataRepositoryAssociationNotFound", "ResourceNotFoundException"}:
                continue
            raise
        wait_for_deleted_association(
            fsx_client,
            association_id,
            fallback_association=deleted.get("Association") or association,
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=FSX_CLEANUP_POLL_INTERVAL_SECONDS,
        )


def _wait_for_fsx_absent(
    fsx_client: Any,
    file_system_id: str,
    *,
    timeout_seconds: int = FSX_CLEANUP_TIMEOUT_SECONDS,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while True:
        filesystem = _describe_fsx(fsx_client, file_system_id)
        if filesystem is None:
            return
        if time.monotonic() >= deadline:
            lifecycle = str(filesystem.get("Lifecycle") or "UNKNOWN")
            raise TimeoutError(
                f"FSx {file_system_id} was not deleted within {timeout_seconds}s; "
                f"last lifecycle={lifecycle}."
            )
        time.sleep(FSX_CLEANUP_POLL_INTERVAL_SECONDS)


def _delete_one_attached_fsx(fsx_client: Any, file_system_id: str) -> bool:
    """Delete one target-only FSx, returning False when it is already absent."""
    filesystem = _describe_fsx(fsx_client, file_system_id)
    if filesystem is None:
        return False
    lifecycle = str(filesystem.get("Lifecycle") or "").upper()
    if lifecycle != "DELETING":
        _detach_fsx_dras_without_s3_delete(fsx_client, file_system_id)
        try:
            fsx_client.delete_file_system(
                FileSystemId=file_system_id,
                LustreConfiguration={"SkipFinalBackup": True},
            )
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code") or "")
            if code in {"FileSystemNotFound", "FileSystemNotFoundException"}:
                return False
            raise
    _wait_for_fsx_absent(fsx_client, file_system_id)
    return True


def _discover_delete_fsx_scope(
    fsx_client: Any,
    *,
    cluster_name: str,
    region: str,
    profile: str,
    details: Mapping[str, Any] | None = None,
) -> tuple[list[str], OtherClusterFsxReferenceReport]:
    """Discover target attachments and prove which ones are shared elsewhere."""
    if details is None:
        description = describe_cluster(cluster_name, region, profile=profile)
        if not description.success:
            raise RuntimeError(
                f"unable to describe target cluster '{cluster_name}': "
                f"{description.message or description.stderr or 'unknown error'}"
            )
        details = description.json_body
    tagged_ids = find_fsx_associations(fsx_client, cluster_name)
    if (
        not tagged_ids
        and details.get("clusterStatus") == "CREATE_FAILED"
        and details.get("cloudFormationStackStatus") == "ROLLBACK_COMPLETE"
    ):
        stack_arn = str(details.get("cloudformationStackArn") or "")
        if (
            details.get("clusterName") != cluster_name
            or f":stack/{cluster_name}/" not in stack_arn
        ):
            raise RuntimeError("rolled-back target cluster identity does not match")
        if _rollback_has_no_storage_consumers(
            details, region=region, profile=profile, report_inventory=True,
        ):
            return [], OtherClusterFsxReferenceReport({}, {})
    try:
        configured_ids = _configured_fsx_ids(details)
    except RuntimeError as exc:
        raise RuntimeError(f"target cluster '{cluster_name}': {exc}") from None
    fsx_ids = sorted(set(tagged_ids) | set(configured_ids))
    if not fsx_ids:
        return [], OtherClusterFsxReferenceReport({}, {})
    from daylily_ec.results_operations import is_mirrored
    other = _find_other_cluster_fsx_references(fsx_client, cluster_name, region, profile=profile)
    return fsx_ids, OtherClusterFsxReferenceReport(
        other.references, other.unavailable_configurations, is_mirrored(details.get("tags") or []),
        (details.get("headNode") or {}).get("instanceId"),
    )



def find_active_fsx_repository_activity(fsx_client, fsx_ids: list[str]) -> dict[str, Any]:
    """Return active DRAs and export tasks for the FSx filesystems being deleted."""
    active_lifecycles = {"AVAILABLE", "CREATING", "UPDATING", "MISCONFIGURED", "FAILED", "DELETING"}
    active_task_lifecycles = {"PENDING", "EXECUTING"}
    activity: dict[str, Any] = {"associations": [], "export_tasks": []}
    for fsx_id in fsx_ids:
        from daylily_ec.run_mounts import describe_data_repository_associations
        for association in describe_data_repository_associations(
            fsx_client, filters=[{"Name": "file-system-id", "Values": [fsx_id]}],
        ):
            lifecycle = str(association.get("Lifecycle") or "")
            if lifecycle.upper() not in active_lifecycles:
                continue
            s3_config = association.get("S3") or {}
            auto_export = (s3_config.get("AutoExportPolicy") or {}).get("Events") or []
            activity["associations"].append(
                {
                    "association_id": association.get("AssociationId"),
                    "file_system_id": fsx_id,
                    "file_system_path": association.get("FileSystemPath"),
                    "data_repository_path": association.get("DataRepositoryPath"),
                    "lifecycle": lifecycle,
                    "auto_export_events": list(auto_export),
                    "native_association": association,
                }
            )
        task_response = fsx_client.describe_data_repository_tasks(
            Filters=[{"Name": "file-system-id", "Values": [fsx_id]}]
        )
        for task in task_response.get("DataRepositoryTasks", []) or []:
            lifecycle = str(task.get("Lifecycle") or "")
            if lifecycle.upper() not in active_task_lifecycles:
                continue
            if str(task.get("Type") or "") != "EXPORT_TO_REPOSITORY":
                continue
            activity["export_tasks"].append(
                {
                    "task_id": task.get("TaskId"),
                    "file_system_id": fsx_id,
                    "lifecycle": lifecycle,
                    "paths": list(task.get("Paths") or []),
                }
            )
    return activity


def _require_results_preservation(options, target, state, activity, *, live):
    """Bind the supported delete to the original mirror, claim epoch and native drain."""
    if options.force:
        return
    from daylily_ec.results_operations import require_drain_receipt, results_binding_for_rows
    from daylily_ec.run_mounts import is_startup_results_association

    rows = [row["native_association"] for row in activity["associations"]
            if is_startup_results_association(str(row["file_system_path"]), str(row["data_repository_path"]))]
    expected = state.analysis_results_binding if state else None
    if not (rows or target.mirrored or expected or options.results_drain_receipt):
        return
    binding = results_binding_for_rows(rows, options.cluster_name, options.region)
    if expected and binding != expected:
        raise ValueError("Live startup results association differs from persisted creation identity")
    if options.results_drain_receipt is not None:
        receipt = json.loads(options.results_drain_receipt.read_text())
        require_drain_receipt(receipt, binding)
    elif not live:
        ui.detail("Results mirror", "Deletion will wait for the FSx automatic export queue to drain.")
        return
    else:
        receipt = _wait_for_results_mirror(options, target, binding)
    if live:
        from daylily_ec.results_operations import change_writer_admission
        change_writer_admission(
            binding=binding, profile=options.profile, instance_id=target.headnode_instance_id,
            quiescent_since=receipt["quiescent_since"], closed_at=receipt["admission_closed_at"],
            retirement_owner=receipt["retirement_owner"], action="dispatch",
        )
    return receipt


def _wait_for_results_mirror(options, target, binding):
    """Wait for the existing export queue with the native writer fence held across retries."""
    from daylily_ec.results_operations import change_writer_admission, observe_drain

    owner = f"dyec-delete:{binding['association_id']}"
    ui.detail("Retirement owner", owner)
    fence = change_writer_admission(
        binding=binding, profile=options.profile, instance_id=target.headnode_instance_id,
        retirement_owner=owner, action="close", quiescent_since=datetime.now(UTC).isoformat(),
    )
    cloudwatch = boto3.Session(profile_name=options.profile, region_name=options.region).client("cloudwatch")
    ui.info("Waiting for the existing FSx automatic export to drain.")
    while True:
        receipt = observe_drain(
            cloudwatch, binding=binding, quiescent_since=fence["closed_at"], fence=fence,
        )
        if receipt["drained"]:
            ui.detail("Results mirror drained", receipt["observed_at"])
            return receipt
        if receipt["observed_at"]:
            ui.detail("Oldest queued change", f"{receipt['age_seconds']} seconds")
        time.sleep(60)


def confirm_delete(fsx_ids: list[str], *, yes: bool, prompt_fn=typer.prompt) -> bool:
    """Return ``True`` when deletion should proceed."""
    if not fsx_ids:
        ui.info("No FSx filesystems associated with the cluster.")
        return True

    ui.warn("FSx filesystems are still associated with the cluster:")
    for fsx_id in fsx_ids:
        ui.detail("FSx", fsx_id)

    if yes:
        ui.info("Skipping confirmation (--yes provided).")
        return True

    confirmation = str(prompt_fn("Type 'please delete' to proceed with cluster deletion")).strip()
    return confirmation == CONFIRMATION_TEXT


def _teardown_heartbeat_best_effort(
    session,
    options: ResolvedDeleteOptions,
    state: Optional[StateRecord],
) -> None:
    try:
        account_id = state.account_id if state and state.account_id else ""
        if not account_id and not (state and state.heartbeat_topic_arn):
            account_id = session.client("sts").get_caller_identity()["Account"]

        result = delete_heartbeat_resources(
            session.client("sns"),
            session.client("scheduler"),
            session.client("lambda"),
            cluster_name=options.cluster_name,
            region=options.region,
            account_id=account_id,
            topic_arn=state.heartbeat_topic_arn if state else "",
            schedule_name=state.heartbeat_schedule_name if state else "",
        )
        if result.deleted_schedule or result.deleted_function or result.deleted_topic:
            ui.info("Heartbeat resources removed where present.")
        else:
            ui.info("Heartbeat resources were already absent or skipped.")
    except Exception as exc:  # noqa: BLE001
        ui.warn(f"Heartbeat teardown skipped: {exc}")


def _release_completed_delete_capacity(resolved: ResolvedDeleteOptions, stack_arn: str | None) -> dict[str, Any]:
    from daylily_ec.aws.context import AWSContext
    from daylily_ec.aws.regional_admission import reconcile_completed_delete
    from daylily_ec.native_errors import exception_detail

    try:
        context = AWSContext.build_region(resolved.region, profile=resolved.profile)
        receipt = reconcile_completed_delete(
            context,
            lambda: list_clusters(resolved.region, profile=resolved.profile),
            cluster_name=resolved.cluster_name,
            expected_stack_arn=stack_arn,
        )
    except Exception as exc:
        error = exception_detail(exc)
        ui.warn(f"Cluster deletion completed; regional capacity still needs reconciliation: {error['message']}")
        return {"state": "HELD_SLOT_RECONCILIATION_REQUIRED", "cluster_name": resolved.cluster_name,
                "region": resolved.region, "stack_arn": stack_arn, "error_detail": error}
    if receipt["state"] == "RELEASED_AFTER_STACK_RESOURCE_PROOF":
        ui.info("Released the deleted cluster's regional admission reservation.")
    return receipt


def run_delete_workflow(options: DeleteOptions) -> int:
    """Delete a ParallelCluster cluster and monitor teardown to completion."""
    try:
        resolved, state = _resolve_delete_options(options)
    except RuntimeError as exc:
        ui.error_panel("Delete failed", str(exc))
        return 1

    ui.phase("DELETE")
    ui.step(f"Preparing cluster deletion for '{resolved.cluster_name}' in {resolved.region}")

    session = boto3.Session(
        profile_name=resolved.profile,
        region_name=resolved.region,
    )
    fsx_client = session.client("fsx")
    target = describe_cluster(resolved.cluster_name, resolved.region, profile=resolved.profile)
    if (not target.success or target.json_body.get("clusterName") != resolved.cluster_name
            or not target.json_body.get("clusterStatus")):
        ui.error_panel(
            "Delete failed",
            target.message or target.stderr or "Exact target cluster identity and status are unavailable.",
        )
        return 1
    details = target.json_body
    existing_status = details.get("clusterStatus")
    stack_arn = details.get("cloudformationStackArn")
    if not isinstance(stack_arn, str) or not stack_arn:
        stack_arn = None

    if existing_status == "DELETE_IN_PROGRESS":
        # An accepted ParallelCluster deletion owns the stack-managed mirror now.
        # Observe the same delete; resources and headnode may already be gone.
        prior = (json.loads(options.results_drain_receipt.read_text())
                 if options.results_drain_receipt and not options.force else None)
        if prior is not None and (prior.get("schema_version") != "dyec.workflow.results_drain.v1"
                or prior.get("cluster") != resolved.cluster_name or prior.get("region") != resolved.region
                or prior.get("drained") is not True):
            ui.error_panel("Delete recovery failed", "Drain receipt belongs to a different operation")
            return 1
        observed = wait_for_deletion(resolved.cluster_name, resolved.region,
                                     profile=resolved.profile, poll_interval=resolved.poll_interval)
        if not observed.success:
            ui.error_panel("Delete recovery pending or failed", str(observed.error or observed.final_status))
            return 1
        options.capacity_reconciliation = _release_completed_delete_capacity(resolved, stack_arn)
        ui.info("Native cluster deletion completed.")
        return 0

    try:
        fsx_ids, other_cluster_report = _discover_delete_fsx_scope(
            fsx_client,
            cluster_name=resolved.cluster_name,
            region=resolved.region,
            profile=resolved.profile,
            details=details,
        )
    except Exception as exc:  # noqa: BLE001
        ui.error_panel(
            "Delete failed",
            f"Could not verify FSx attachments and shared-cluster ownership: {exc}",
        )
        return 1
    from daylily_ec.aws.fsx_persistent2 import find_cluster_bound_file_systems

    shared_fsx_by_cluster = other_cluster_report.references
    unavailable_configurations = other_cluster_report.unavailable_configurations
    cluster_bound_fsx_ids = find_cluster_bound_file_systems(
        fsx_client,
        cluster_name=resolved.cluster_name,
        file_system_ids=fsx_ids,
    )
    if cluster_bound_fsx_ids:
        ui.warn(
            "The following DYEC-owned CLUSTER_BOUND external P2 filesystems will be "
            + (
                "preserved because a remaining cluster configuration is unavailable:"
                if unavailable_configurations
                else "deleted after the ParallelCluster is absent:"
            )
        )
        for fsx_id in cluster_bound_fsx_ids:
            ui.detail("External P2 FSx", fsx_id)
    for fsx_id, cluster_names in sorted(shared_fsx_by_cluster.items()):
        if fsx_id in fsx_ids:
            ui.warn(
                f"FSx {fsx_id} will be preserved because it is also attached to "
                f"remaining cluster(s): {', '.join(cluster_names)}."
            )
    if unavailable_configurations:
        ui.warn(
            "A remaining cluster configuration is unavailable. The selected cluster "
            "can be deleted, but DYEC will preserve every attached FSx filesystem."
        )
        for other_name, reason in unavailable_configurations.items():
            ui.detail("Unavailable cluster configuration", f"{other_name}: {reason}")
    repository_activity = ({"associations": [], "export_tasks": []} if resolved.force
                           else find_active_fsx_repository_activity(fsx_client, fsx_ids))
    if repository_activity["associations"] or repository_activity["export_tasks"]:
        ui.warn("Active FSx data repository activity exists on the cluster filesystem:")
        for association in repository_activity["associations"]:
            ui.detail(
                "DRA",
                "%s %s -> %s (%s)"
                % (
                    association["association_id"],
                    association["file_system_path"],
                    association["data_repository_path"],
                    association["lifecycle"],
                ),
            )
        for task in repository_activity["export_tasks"]:
            ui.detail("Export task", f"{task['task_id']} {task['paths']} ({task['lifecycle']})")
    if not confirm_delete(fsx_ids, yes=resolved.yes):
        ui.warn("Aborting cluster deletion.")
        return 1

    try:
        options.results_drain = _require_results_preservation(
            resolved, other_cluster_report, state, repository_activity, live=True,
        )
    except Exception as exc:
        ui.error_panel("Results preservation blocks cluster deletion", str(exc))
        return 1
    _teardown_heartbeat_best_effort(session, resolved, state)

    delete_result = start_delete_cluster(
        resolved.cluster_name,
        resolved.region,
        profile=resolved.profile,
    )
    if not delete_result.success:
        ui.error_panel(
            "Delete failed to start",
            delete_result.stderr or delete_result.stdout or "pcluster delete-cluster failed.",
        )
        return 1

    monitor_result = wait_for_deletion(
        resolved.cluster_name,
        resolved.region,
        profile=resolved.profile,
        poll_interval=resolved.poll_interval,
    )
    if monitor_result.success:
        try:
            remaining_cluster_report = (
                _find_other_cluster_fsx_references(
                    fsx_client,
                    resolved.cluster_name,
                    resolved.region,
                    profile=resolved.profile,
                )
                if fsx_ids
                else OtherClusterFsxReferenceReport({}, {})
            )
            remaining_shared_fsx = remaining_cluster_report.references
            unavailable_configurations = (
                remaining_cluster_report.unavailable_configurations
            )
            if cluster_bound_fsx_ids:
                from daylily_ec.aws.fsx_persistent2 import (
                    delete_cluster_bound_security_groups,
                )
            else:
                delete_cluster_bound_security_groups = None

            for fsx_id in fsx_ids:
                if unavailable_configurations:
                    ui.warn(
                        f"Skipping delete of FSx {fsx_id}: unable to rule out external "
                        "attachments while remaining cluster configuration is unavailable: "
                        + ", ".join(sorted(unavailable_configurations))
                        + "."
                    )
                    continue
                cluster_names = remaining_shared_fsx.get(fsx_id, [])
                if cluster_names:
                    ui.warn(
                        f"Skipping delete of FSx {fsx_id}: it is still attached to "
                        f"remaining cluster(s) {', '.join(cluster_names)}; deleting it "
                        "could disrupt those clusters."
                    )
                    continue
                if _delete_one_attached_fsx(fsx_client, fsx_id):
                    label = (
                        "Deleted external P2 FSx"
                        if fsx_id in cluster_bound_fsx_ids
                        else "Deleted FSx"
                    )
                    ui.detail(label, fsx_id)

            if delete_cluster_bound_security_groups is not None:
                shared_p2 = set(cluster_bound_fsx_ids) & set(remaining_shared_fsx)
                if unavailable_configurations:
                    ui.warn(
                        "Skipping deletion of the DYEC P2 client security group because "
                        "a remaining cluster configuration is unavailable."
                    )
                elif shared_p2:
                    ui.warn(
                        "Skipping deletion of the DYEC P2 client security group because "
                        "at least one P2 filesystem remains attached to another cluster: "
                        + ", ".join(sorted(shared_p2))
                    )
                else:
                    for security_group_id in delete_cluster_bound_security_groups(
                        session.client("ec2"),
                        cluster_name=resolved.cluster_name,
                    ):
                        ui.detail("Deleted P2 client security group", security_group_id)
        except Exception as exc:  # noqa: BLE001
            ui.error_panel(
                "Cluster deleted; FSx cleanup failed",
                str(exc),
            )
            return 1
        options.capacity_reconciliation = _release_completed_delete_capacity(resolved, stack_arn)
        ui.success_panel(
            "Cluster deleted",
            f"Cluster: {resolved.cluster_name}\nRegion: {resolved.region}",
        )
        return 0

    ui.error_panel(
        "Delete failed",
        monitor_result.error
        or f"Cluster ended in unexpected status: {monitor_result.final_status}",
    )
    return 1


def run_delete_dry_run(options: DeleteOptions) -> int:
    """Inspect the resources that would be affected by a cluster deletion."""
    try:
        resolved, state = _resolve_delete_options(options)
    except RuntimeError as exc:
        ui.error_panel("Delete dry run failed", str(exc))
        return 1

    ui.phase("DELETE DRY RUN")
    ui.step(f"Inspecting cluster deletion target '{resolved.cluster_name}' in {resolved.region}")

    existing_status = get_cluster_status(
        resolved.cluster_name,
        resolved.region,
        profile=resolved.profile,
    )
    if existing_status is None:
        ui.error_panel(
            "Delete dry run failed",
            f"Cluster '{resolved.cluster_name}' does not exist in region '{resolved.region}'.",
        )
        return 1

    session = boto3.Session(
        profile_name=resolved.profile,
        region_name=resolved.region,
    )
    fsx_client = session.client("fsx")
    try:
        fsx_ids, other_cluster_report = _discover_delete_fsx_scope(
            fsx_client,
            cluster_name=resolved.cluster_name,
            region=resolved.region,
            profile=resolved.profile,
        )
    except Exception as exc:  # noqa: BLE001
        ui.error_panel(
            "Delete dry run failed",
            f"Could not verify FSx attachments and shared-cluster ownership: {exc}",
        )
        return 1
    from daylily_ec.aws.fsx_persistent2 import find_cluster_bound_file_systems

    shared_fsx_by_cluster = other_cluster_report.references
    unavailable_configurations = other_cluster_report.unavailable_configurations
    cluster_bound_fsx_ids = find_cluster_bound_file_systems(
        fsx_client,
        cluster_name=resolved.cluster_name,
        file_system_ids=fsx_ids,
    )
    repository_activity = find_active_fsx_repository_activity(fsx_client, fsx_ids)

    try:
        _require_results_preservation(resolved, other_cluster_report, state, repository_activity, live=False)
    except Exception as exc:
        ui.error_panel("Results preservation blocks cluster deletion", str(exc))
        return 1
    ui.info("No AWS resources were changed.")
    ui.detail("Cluster", resolved.cluster_name)
    ui.detail("Region", resolved.region)
    ui.detail("Profile", resolved.profile)
    ui.detail("Current status", existing_status)
    if state and resolved.state_file:
        ui.detail("State file", str(resolved.state_file))
    if fsx_ids:
        ui.warn("FSx filesystems are still associated with the cluster:")
        for fsx_id in fsx_ids:
            ui.detail("FSx", fsx_id)
        if cluster_bound_fsx_ids:
            ui.warn(
                "These DYEC-owned CLUSTER_BOUND external P2 filesystems will also be "
                + (
                    "preserved because a remaining cluster configuration is unavailable:"
                    if unavailable_configurations
                    else "deleted after the ParallelCluster is absent:"
                )
            )
            for fsx_id in cluster_bound_fsx_ids:
                ui.detail("External P2 FSx", fsx_id)
        for fsx_id, cluster_names in sorted(shared_fsx_by_cluster.items()):
            if fsx_id in fsx_ids:
                ui.warn(
                    f"FSx {fsx_id} would be skipped because it is also attached to "
                    f"remaining cluster(s): {', '.join(cluster_names)}."
                )
        if unavailable_configurations:
            ui.warn(
                "A remaining cluster configuration is unavailable. The selected cluster "
                "would be deleted, but every attached FSx filesystem would be preserved."
            )
            for other_name, reason in unavailable_configurations.items():
                ui.detail("Unavailable cluster configuration", f"{other_name}: {reason}")
        if repository_activity["associations"]:
            ui.warn("Active FSx data repository associations are still attached:")
            for association in repository_activity["associations"]:
                auto_export = association["auto_export_events"]
                suffix = f" AutoExport={auto_export}" if auto_export else ""
                ui.detail(
                    "DRA",
                    "%s %s -> %s (%s)%s"
                    % (
                        association["association_id"],
                        association["file_system_path"],
                        association["data_repository_path"],
                        association["lifecycle"],
                        suffix,
                    ),
                )
        if repository_activity["export_tasks"]:
            ui.warn("Active FSx export tasks are still running:")
            for task in repository_activity["export_tasks"]:
                ui.detail("Export task", f"{task['task_id']} {task['paths']} ({task['lifecycle']})")
    else:
        ui.info("No FSx filesystems associated with the cluster.")
    return 0
