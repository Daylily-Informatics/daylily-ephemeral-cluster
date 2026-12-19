"""Native operations on one cluster's startup analysis-results association."""
from __future__ import annotations

import fcntl
import json
import os
import shlex
import stat
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3

from daylily_ec.analysis_identity import validate_analysis_segment
from daylily_ec.results_binding import (
    RESULTS_STORAGE_MODE, RESULTS_STORAGE_TAG, binding_from_association, load_headnode_results_binding,
)
from daylily_ec.run_mounts import describe_data_repository_associations

DRAIN_SCHEMA = "dyec.workflow.results_drain.v1"
CACHE_SCHEMA = "dyec.workflow.release_results_cache.v1"
# Match the existing Ursa retirement evidence window.
PROBE_MAX_AGE = timedelta(seconds=300)


def is_mirrored(tags):
    values = {tag.get("Key", tag.get("key")): tag.get("Value", tag.get("value")) for tag in tags}
    mode = values.get(RESULTS_STORAGE_TAG)
    if mode not in (None, RESULTS_STORAGE_MODE):
        raise ValueError(f"Unknown analysis-results storage generation: {mode!r}")
    return mode == RESULTS_STORAGE_MODE


def cluster_results_binding(cluster, region, profile, *, session=None):
    """Identify the generation on its owning stack, including operation from another host."""
    session = session or boto3.Session(region_name=region, profile_name=profile)
    cf = session.client("cloudformation")
    stack, = cf.describe_stacks(StackName=cluster)["Stacks"]
    if stack["StackName"] != cluster:
        raise ValueError("Cluster stack identity mismatch")
    if not is_mirrored(stack["Tags"]):
        return None
    pages = cf.get_paginator("list_stack_resources").paginate(StackName=stack["StackId"])
    ids = [r["PhysicalResourceId"] for page in pages for r in page["StackResourceSummaries"]
           if r["ResourceType"] == "AWS::FSx::FileSystem" and r["ResourceStatus"] != "DELETE_COMPLETE"]
    if len(ids) != 1:
        raise ValueError("Mirrored cluster must own exactly one active filesystem")
    fs_id = ids[0]
    rows = describe_data_repository_associations(session.client("fsx"),
        filters=[{"Name": "file-system-id", "Values": [fs_id]}])
    return results_binding_for_rows(rows, cluster, region)


def results_binding_for_rows(rows, cluster, region):
    expected = f"/analysis_results/{cluster}"
    matches = [row for row in rows if str(row.get("FileSystemPath", "")).rstrip("/") == expected]
    if len(matches) != 1 or matches[0].get("Lifecycle") != "AVAILABLE":
        raise ValueError(f"Expected one AVAILABLE startup results association at {expected}")
    return binding_from_association(cluster_name=cluster, region=region, association=matches[0])


def utc_timestamp(value):
    stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("Quiescence and observation times must include a UTC offset")
    return stamp.astimezone(UTC)


def observe_drain(cloudwatch, *, binding, quiescent_since, fence, now=None):
    """Use only a completed metric period that started after writer quiescence."""
    now = now or datetime.now(UTC)
    since = max(utc_timestamp(quiescent_since), utc_timestamp(fence["closed_at"]))
    if since > now:
        raise ValueError("Quiescence is in the future")
    receipt = {
        "schema_version": DRAIN_SCHEMA, "cluster": binding["cluster_name"],
        "region": binding["region"], "file_system_id": binding["fsx_file_system_id"],
        "association_id": binding["association_id"], "quiescent_since": quiescent_since,
        "admission_closed_at": fence["closed_at"], "retirement_owner": fence["retirement_owner"],
        "observed_at": None, "age_seconds": None, "drained": False, "state": "PENDING",
    }
    start = max(now - PROBE_MAX_AGE, since)
    # CloudWatch rounds down the supplied start time; filter period starts below.
    end = now.replace(second=0, microsecond=0)
    if start >= end:
        return receipt
    result = cloudwatch.get_metric_statistics(
        Namespace="AWS/FSx", MetricName="AgeOfOldestQueuedMessage", Unit="Seconds",
        Dimensions=[{"Name": "FileSystemId", "Value": binding["fsx_file_system_id"]},
                    {"Name": "Publisher", "Value": "AutoExport"}],
        StartTime=start, EndTime=end, Period=60, Statistics=["Maximum"],
    )
    points = [p for p in result["Datapoints"] if start <= p["Timestamp"] < end]
    if points:
        point = max(points, key=lambda p: p["Timestamp"])
        receipt.update(observed_at=point["Timestamp"].isoformat(), age_seconds=point["Maximum"])
        if point["Maximum"] == 0:
            receipt.update(drained=True, state="DRAINED")
    return receipt


def require_drain_receipt(receipt, binding, *, now=None):
    expected = {"schema_version": DRAIN_SCHEMA, "state": "DRAINED", "cluster": binding["cluster_name"],
                "region": binding["region"], "file_system_id": binding["fsx_file_system_id"],
                "association_id": binding["association_id"]}
    if any(receipt.get(k) != v for k, v in expected.items()) or receipt.get("drained") is not True:
        raise ValueError("The results drain receipt does not cover this cluster/association")
    now = now or datetime.now(UTC)
    observed = utc_timestamp(receipt["observed_at"])
    if (not receipt.get("retirement_owner") or type(receipt.get("age_seconds")) not in (int, float) or receipt["age_seconds"] != 0
            or not max(utc_timestamp(receipt["quiescent_since"]), utc_timestamp(receipt["admission_closed_at"]),
                       now - PROBE_MAX_AGE) <= observed <= now):
        raise ValueError("Mirrored retirement requires a fresh post-quiescence export queue zero")


def _record_release_task(receipt, task):
    receipt.update(task_id=task["TaskId"], state=task["Lifecycle"], failure_details=task.get("FailureDetails"))
    status = task.get("Status") or {}
    receipt["status_counts"] = {key: status[key] for key in ("TotalCount", "SucceededCount", "FailedCount")
                                if key in status}
    report = task.get("Report") or receipt.get("report_request") or {}
    report_path = report.get("Path") if report.get("Enabled") else None
    receipt["report_path"] = report_path
    receipt["failure_report_uri"] = f"{report_path.rstrip('/')}/{task['TaskId']}/failures.csv" if report_path else None


def release_file_paths(root: Path, files: list[str]) -> list[Path]:
    """Resolve the explicit selection lexically, without touching file contents."""
    if not 1 <= len(files) <= 100 or len(set(files)) != len(files):
        raise ValueError("Supply 1–100 distinct --file paths")
    paths = []
    for name in sorted(files):
        path = Path(name)
        if (not path.is_absolute() or str(path) != name or ".." in path.parts
                or path == root or not path.is_relative_to(root)
                or any(char in name for char in "\0\r\n*?[]")):
            raise ValueError(f"Expected an exact file path inside {root}: {name!r}")
        paths.append(path)
    return paths


def require_release_files(paths: list[Path]) -> None:
    """Check the selected names on the headnode immediately before submission."""
    from daylily_ec.run_mount_cache import _mount_points, _same_lustre_mount

    mounts = _mount_points()
    for path in paths:
        info = path.lstat()
        if (path.resolve(strict=True) != path or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1):
            raise ValueError(f"Cache release requires a regular file without links: {path}")
        _same_lustre_mount(path, mounts, Path("/fsx"))


def _exact_uuid(value: str | None, option: str) -> str:
    try:
        normalized = str(uuid.UUID(value)) if value is not None else None
    except ValueError as exc:
        raise ValueError(f"{option} requires a canonical UUID") from exc
    if normalized is None or normalized != value:
        raise ValueError(f"{option} requires a canonical UUID")
    return normalized


def release_capsule(analysis_root, attempt_id=None, *, retry_task=None, files=None, request_id=None):
    """Submit or reconcile a native release for the selected files or capsule."""
    from daylily_ec.analysis_lock import current_agent_metadata, lock_dir, read_active_lock, _same_agent
    from daylily_ec.execution_status import read_execution_status
    from daylily_ec.staging_cache_release import _save, submit_file_release
    from daylily_ec.results_retirement import CONTROL, admission_guard, capsule_writer_gate

    binding = load_headnode_results_binding()
    root = Path(analysis_root)
    if root.parent != Path(binding["fsx_path"]) or root.resolve(strict=True) != root:
        raise ValueError("Release requires one canonical capsule under the bound cluster results root")
    validate_analysis_segment(root.name, field_name="analysis_id")
    if files is None:
        if request_id is not None:
            raise ValueError("--request-id requires one or more --file paths")
        key = _exact_uuid(attempt_id, "--attempt-id")
        paths = [root]
    else:
        key = _exact_uuid(request_id, "--request-id")
        paths = release_file_paths(root, files)
        if attempt_id is not None:
            _exact_uuid(attempt_id, "--attempt-id")
    repo = root / "daylily-omics-analysis"
    CONTROL.resolve(strict=True)
    control = CONTROL / "cache-release" / binding["fsx_file_system_id"]
    if files is not None:
        control /= "files"
    control /= key
    control.mkdir(parents=True, exist_ok=True)
    with (control / "operation.lock").open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        path = control / "receipt.json"
        identity = {
            "schema_version": CACHE_SCHEMA, "cluster": binding["cluster_name"], "analysis_root": str(root),
            "file_system_id": binding["fsx_file_system_id"], "association_id": binding["association_id"],
            "attempt_id": attempt_id,
        }
        if files is not None:
            identity.update(request_id=request_id, files=[str(file) for file in paths])
        receipt = json.loads(path.read_text()) if path.exists() else {
            **identity, "state": "PREPARING", "task_id": None,
            "client_request_token": str(uuid.uuid4()), "previous_task_ids": [],
        }
        if any(receipt.get(field) != value for field, value in identity.items()):
            raise ValueError("Retained cache-release identity mismatch")
        fsx = boto3.Session(region_name=binding["region"]).client("fsx")
        # Old terminal failures retained the task identity but omitted its counters.
        missing_failure_counts = receipt["state"] in {"FAILED", "CANCELED"} and "status_counts" not in receipt
        if receipt["task_id"] and (missing_failure_counts or receipt["state"] not in {"SUCCEEDED", "FAILED", "CANCELED"}):
            task, = fsx.describe_data_repository_tasks(TaskIds=[receipt["task_id"]])["DataRepositoryTasks"]
            _record_release_task(receipt, task)
            _save(path, receipt)
        if retry_task and retry_task != receipt.get("retry_of"):
            if receipt["task_id"] != retry_task or receipt["state"] not in {"FAILED", "CANCELED"}:
                raise ValueError("Retry requires the exact failed or canceled release task")
            receipt["previous_task_ids"].append(retry_task)
            report = {"Enabled": True, "Scope": "FAILED_FILES_ONLY", "Format": "REPORT_CSV_20191124",
                      "Path": f"{binding['s3_uri']}.dayoa_agent_visits/fsx-cache-release-reports/{key}/"}
            receipt.update(state="PREPARING", task_id=None, retry_of=retry_task, client_request_token=str(uuid.uuid4()),
                           report_request=report, status_counts={}, failure_details=None, report_path=None,
                           failure_report_uri=None)
        if receipt["task_id"]:
            return receipt
        # Checking an owner must not create, refresh or release a lock in the
        # directory FSx is about to release. A controller can submit while it
        # still owns its existing lock. An unowned terminal capsule stays quiet.
        with admission_guard(binding), capsule_writer_gate(binding, root):
            if os.path.lexists(lock_dir(root)):
                if files is not None:
                    raise ValueError("File cache release requires an analysis root with no write lock")
                active = read_active_lock(root)
                if not active or not _same_agent(current_agent_metadata(), active):
                    raise ValueError("Another writer or an incomplete write lock owns this capsule")
            if attempt_id is not None:
                status = read_execution_status(repo / "status.json", repo_path=str(repo), analysis_root=str(root))
                latest = status["attempts"][-1] if status["attempts"] else {}
                if (latest.get("attempt_id") != attempt_id or latest.get("mode") != "live"
                        or latest.get("state") not in {"succeeded", "failed"}):
                    raise ValueError("Cache release requires the capsule's latest terminal live attempt")
            if files is not None:
                require_release_files(paths)
            _save(path, receipt)
            task = submit_file_release(fsx, binding["fsx_file_system_id"],
                                       [str(file.relative_to("/fsx")) for file in paths],
                                       receipt["client_request_token"],
                                       report=receipt.get("report_request"))
            _record_release_task(receipt, task)
            _save(path, receipt)
        return receipt


RESULTS_MARKER = "__DYEC_HEADNODE_RESULTS__="
RESULTS_PROTOCOL = "dyec.headnode.results_operation.v1"


def run_headnode_results(operation, arguments, *, instance_id, region, profile, remote_user):
    """Frame the installed headnode operation even when login scripts print banners."""
    from daylily_ec.aws.ssm import SsmCommandFailedError, run_shell
    from daylily_ec.headnode_control import HeadnodeControlError, _parse_marker_payload

    code = f"""import json, sys
from daylily_ec.results_operations import release_capsule
from daylily_ec.results_retirement import transition_admission

name, args = sys.argv[1], json.loads(sys.argv[2])
envelope = {{"schema_version": {RESULTS_PROTOCOL!r}, "ok": False}}
try:
    if name == "release":
        result = release_capsule(**args)
        envelope["ok"] = result["state"] not in ("FAILED", "CANCELED", "ERROR")
    elif name == "transition":
        result = transition_admission(**args)
        envelope["ok"] = True
    else:
        raise ValueError("Unknown results operation: " + name)
    envelope["result"] = result
except Exception as error:
    envelope["error"] = str(error)
print({RESULTS_MARKER!r} + json.dumps(envelope, separators=(",", ":")))
sys.exit(0 if envelope["ok"] else 1)
"""
    command = '"$HOME/miniconda3/envs/DAY-EC/bin/python" ' + shlex.join(
        ["-c", code, operation, json.dumps(arguments)]
    )
    def parse(stdout):
        return _parse_marker_payload(stdout, marker=RESULTS_MARKER, schema=RESULTS_PROTOCOL)

    try:
        response = run_shell(instance_id, region, command, profile=profile, as_user=remote_user,
                             timeout=120, comment=f"DYEC cluster results {operation}")
    except SsmCommandFailedError as exc:
        # SSM transports both native operation failures and failures before the
        # operation executes. Only a complete native failure frame owns the former.
        try:
            envelope = parse(exc.result.stdout)
        except HeadnodeControlError:
            raise exc
        if exc.result.response_code != 1 or envelope["ok"]:
            raise
    else:
        envelope = parse(response.stdout)
    if "error" in envelope:
        raise ValueError(f"Headnode results {operation}: {envelope['error']}")
    return envelope["result"]


def change_writer_admission(*, binding, profile, instance_id, retirement_owner, action,
                            quiescent_since=None, closed_at=None):
    """Drive the headnode retirement fence and observe all-user work at drain or delete."""
    from daylily_ec.aws.ssm import resolve_remote_user, run_shell
    from daylily_ec.headnode_control import build_controller_inventory_script, parse_controller_inventory_output
    from daylily_ec.workflow.compute_fleet import build_cluster_queue_probe_script, parse_cluster_queue_probe_output

    if not instance_id:
        raise ValueError("Results retirement requires the cluster's exact headnode")
    remote_user = resolve_remote_user(instance_id, binding["region"], profile=profile, as_user="auto")
    def transition(next_action):
        payload = {"association_id": binding["association_id"], "owner": retirement_owner, "action": next_action,
                   "epoch": quiescent_since, "closed_at": closed_at}
        return run_headnode_results("transition", payload, instance_id=instance_id, region=binding["region"],
                                    profile=profile, remote_user=remote_user)

    if action == "resume":
        return transition("resume")
    script = (build_controller_inventory_script(max_controllers=1, max_tmux_panes=1,
                                                max_slurm_jobs=1, all_users=True, remote_user=remote_user)
              + "\n" + build_cluster_queue_probe_script(remote_user=remote_user))
    response = run_shell(instance_id, binding["region"], script, profile=profile, as_user=remote_user,
                         timeout=120, comment="Inspect current controllers and cluster-wide Slurm work")
    controllers = parse_controller_inventory_output(response.stdout)
    queue = parse_cluster_queue_probe_output(response.stdout)
    if (not controllers["ok"] or not controllers["controller_count_authoritative"]
            or controllers["controller_count"] or not queue["ok"] or queue["job_count"]):
        transition("invalidate")
        raise ValueError("Active or unknown cluster work invalidates the results drain receipt")
    return transition(action)
