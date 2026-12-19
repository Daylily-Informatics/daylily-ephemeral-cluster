"""CLI for native cluster-results mirror operations."""
from pathlib import Path
from typing import Annotated, Optional

import boto3
import typer
from cli_core_yo import output

from daylily_ec.results_operations import (
    CACHE_SCHEMA, DRAIN_SCHEMA, change_writer_admission, cluster_results_binding, observe_drain, release_capsule,
    run_headnode_results,
)


def _retirement_target(cluster, region, profile, fs_id, dra_id):
    from daylily_ec.aws.ssm import resolve_headnode_instance_id

    session = boto3.Session(profile_name=profile, region_name=region)
    binding = cluster_results_binding(cluster, region, profile, session=session)
    if (not binding or binding["fsx_file_system_id"] != fs_id or binding["association_id"] != dra_id):
        raise ValueError("The requested storage identity differs from the startup results DRA")
    target = resolve_headnode_instance_id(cluster, region, profile=profile)
    return session, binding, target.instance_id


def results_drain(
    cluster: str = typer.Option(..., "--cluster"),
    region: str = typer.Option(..., "--region"),
    profile: str = typer.Option(..., "--profile"),
    file_system_id: str = typer.Option(..., "--file-system-id"),
    association_id: str = typer.Option(..., "--association-id"),
    retirement_owner: str = typer.Option(..., "--retirement-owner", help="Stable token for this retirement claim."),
    quiescent_since: str = typer.Option(..., "--quiescent-since", help="UTC time the current retirement claim became quiescent."),
):
    """Observe the native FSx automatic export queue after writers are quiescent."""
    try:
        session, binding, target = _retirement_target(cluster, region, profile, file_system_id, association_id)
        fence = change_writer_admission(binding=binding, profile=profile, instance_id=target,
                                        retirement_owner=retirement_owner, action="close", quiescent_since=quiescent_since)
        payload = observe_drain(session.client("cloudwatch"), binding=binding, quiescent_since=quiescent_since, fence=fence)
    except Exception as exc:
        output.emit_json({"schema_version": DRAIN_SCHEMA, "state": "ERROR", "error": str(exc)})
        raise typer.Exit(1)
    output.emit_json(payload)


def results_resume(
    cluster: str = typer.Option(..., "--cluster"),
    region: str = typer.Option(..., "--region"),
    profile: str = typer.Option(..., "--profile"),
    file_system_id: str = typer.Option(..., "--file-system-id"),
    association_id: str = typer.Option(..., "--association-id"),
    retirement_owner: str = typer.Option(..., "--retirement-owner"),
):
    """Reopen results admission for an abandoned pre-delete retirement claim."""
    schema = "dyec.workflow.results_resume.v1"
    try:
        _, binding, target = _retirement_target(cluster, region, profile, file_system_id, association_id)
        result = change_writer_admission(binding=binding, profile=profile, instance_id=target,
                                         retirement_owner=retirement_owner, action="resume")
        output.emit_json(dict(result, schema_version=schema, cluster=cluster, region=region, file_system_id=file_system_id))
    except Exception as exc:
        output.emit_json({"schema_version": schema, "state": "ERROR", "error": str(exc)})
        raise typer.Exit(1)


def workflow_release_cache(
    analysis_root: Path = typer.Option(..., "--analysis-root", help="One exact root under the cluster results mirror."),
    attempt_id: Optional[str] = typer.Option(None, "--attempt-id", help="Latest terminal live attempt UUID. Required for whole-capsule release."),
    retry_task: Optional[str] = typer.Option(None, "--retry-task", help="Issue a new release only after this exact failed task."),
    cluster: Optional[str] = typer.Option(None, "--cluster", help="Run the operation through the selected headnode."),
    region: Optional[str] = typer.Option(None, "--region"),
    profile: Optional[str] = typer.Option(None, "--profile"),
    files: Annotated[Optional[list[str]], typer.Option("--file", help="Repeatable exact absolute file path within the root.")] = None,
    request_id: Annotated[Optional[str], typer.Option("--request-id", help="UUID for one file release. Reuse it to observe that task.")] = None,
):
    """Release named files or a terminal capsule from the FSx cache."""
    try:
        arguments = {"analysis_root": str(analysis_root), "attempt_id": attempt_id, "retry_task": retry_task}
        if files or request_id is not None:
            arguments.update(files=files or None, request_id=request_id)
        if any((cluster, region, profile)):
            from daylily_ec.aws.ssm import resolve_headnode_instance_id, resolve_remote_user

            if not all((cluster, region, profile)) or analysis_root.parent != Path("/fsx/analysis_results") / cluster:
                raise ValueError("Remote release requires exact cluster, region, profile and matching capsule")
            target = resolve_headnode_instance_id(cluster, region, profile=profile)
            remote_user = resolve_remote_user(target.instance_id, region, profile=profile, as_user="auto")
            payload = run_headnode_results("release", arguments, instance_id=target.instance_id, region=region,
                                           profile=profile, remote_user=remote_user)
            if payload.get("schema_version") != CACHE_SCHEMA:
                raise ValueError("Headnode did not return a results cache release receipt")
        else:
            payload = release_capsule(**arguments)
    except Exception as exc:
        output.emit_json({"schema_version": CACHE_SCHEMA, "state": "ERROR", "error": str(exc)})
        raise typer.Exit(1)
    output.emit_json(payload)
    if payload["state"] in {"FAILED", "CANCELED", "ERROR"}:
        raise typer.Exit(1)


def tests_results_cache_release(
    analysis_root: Path = typer.Option(..., "--analysis-root", help="Exact root in the FSx results mirror."),
    files: list[str] = typer.Option(..., "--file", help="Repeatable exact file to release and read."),
    request_id: str = typer.Option(..., "--request-id", help="UUID identifying this live trial."),
    attempt_id: Optional[str] = typer.Option(None, "--attempt-id", help="Latest live catalog attempt with rc=0/0/0."),
    prepared_files: bool = typer.Option(False, "--prepared-files", help="Test prepared files outside a DayOA capsule."),
    reader: str = typer.Option("cat", "--reader", help="Read each released file with cat or zcat."),
    wait_seconds: int = typer.Option(900, "--wait-seconds", help="How long to observe the same native release task."),
):
    """On the headnode, test release and rehydration after catalog success or data preparation."""
    from daylily_ec.results_cache_trial import TRIAL_SCHEMA, run_results_cache_trial

    try:
        payload = run_results_cache_trial(
            analysis_root, files, request_id, attempt_id=attempt_id,
            prepared_files=prepared_files, reader=reader, wait_seconds=wait_seconds,
        )
    except Exception as exc:
        output.emit_json({"schema_version": TRIAL_SCHEMA, "state": "ERROR", "error": str(exc)})
        raise typer.Exit(1)
    output.emit_json(payload)
    if payload["state"] != "SUCCEEDED":
        raise typer.Exit(1)
