"""Read-only evidence for retiring an interrupted launch, never a launch replay."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import shlex
from typing import Any

SCHEMA = "dyec.workflow_launch_reconciliation.v1"
TERMINAL = {"Success", "Cancelled", "Failed", "TimedOut"}
MAX_PAGES = 200


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("An explicit timezone is required")
    return parsed.astimezone(timezone.utc)


def pages(client, method, key, **kwargs):
    rows, seen = [], set()
    for _ in range(MAX_PAGES):
        result = getattr(client, method)(**kwargs)
        if not isinstance(result.get(key), list):
            raise ValueError(f"Incomplete {method} inventory")
        rows.extend(result[key])
        token = result.get("NextToken")
        if not token:
            return rows
        if token in seen:
            raise ValueError(f"Repeated {method} page token")
        seen.add(token)
        kwargs["NextToken"] = token
    raise ValueError(f"{method} inventory exceeded bounded pagination")


def transport_history(client, *, instance_id, start, stop):
    # The launch transport addresses exactly one instance. Staging and
    # status commands never create a controller.
    commands = pages(client, "list_commands", "Commands", MaxResults=50, Filters=[
        {"key": "InvokedAfter", "value": start.isoformat()},
        {"key": "InvokedBefore", "value": stop.isoformat()},
    ])
    launches = []
    for command in commands:
        if (command.get("Comment") != "Launch daylily workflow tmux session"
                or instance_id not in (command.get("InstanceIds") or [])):
            continue
        if command.get("Status") not in TERMINAL:
            raise ValueError("A headnode launch transport is still active")
        launches.append({"command_id": command["CommandId"], "status": command["Status"]})
    return launches


def absence_script(analysis_root, session):
    # lstat exact paths only; never enumerate or hydrate sequencing inputs.
    code = '''import json, os, pathlib, subprocess
root = pathlib.Path(ANALYSIS_ROOT)
parent = pathlib.Path('/fsx/analysis_results')
fs = subprocess.run(['findmnt', '-n', '-T', str(parent), '-o', 'FSTYPE'], capture_output=True, text=True, check=True)
if fs.stdout.strip() != 'lustre' or not parent.is_dir():
    raise RuntimeError('Expected analysis Lustre filesystem is not mounted')
for path in [parent, root.parent, pathlib.Path('/home/ubuntu/daylily-runs')]:
    if path.is_symlink():
        raise RuntimeError('Symlinked inspection parent is not accepted')
def absent(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False
sessions = subprocess.run(['tmux', 'list-sessions', '-F', '#{session_name}'],
                          capture_output=True, text=True)
if sessions.returncode != 0 and 'no server running' not in sessions.stderr and 'No such file or directory' not in sessions.stderr:
    sessions.check_returncode()
result = {'session_absent': SESSION not in sessions.stdout.splitlines(),
          'analysis_root': str(root), 'session': SESSION,
          'analysis_root_absent': absent(root),
          'run_dir_absent': absent(pathlib.Path('/home/ubuntu/daylily-runs') / SESSION),
          'filesystem_type': fs.stdout.strip()}
print('__DYEC_LAUNCH_ABSENCE__' + json.dumps(result, sort_keys=True))
'''.replace("ANALYSIS_ROOT", repr(analysis_root)).replace("SESSION", repr(session))
    return "python3 -c " + shlex.quote(code)


def target_instance_evidence(ec2, *, cluster, instance_id):
    from botocore.exceptions import ClientError
    try:
        exact = ec2.describe_instances(InstanceIds=[instance_id])
        instances = [i for r in exact.get("Reservations", []) for i in r.get("Instances", [])]
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "InvalidInstanceID.NotFound":
            raise
        instances = []
    if len(instances) > 1 or any(i.get("InstanceId") != instance_id for i in instances):
        raise ValueError("Unexpected exact instance identity")
    reservations = pages(ec2, "describe_instances", "Reservations", MaxResults=100,
        Filters=[{"Name": "tag:parallelcluster:cluster-name", "Values": [cluster]}])
    cluster_instances = [i for r in reservations for i in r.get("Instances", [])]
    live = [i for i in cluster_instances if (i.get("State") or {}).get("Name") != "terminated"]
    exact_state = (instances[0].get("State") or {}).get("Name") if instances else "absent"
    if instances:
        tags = {t["Key"]: t["Value"] for t in instances[0].get("Tags", [])}
        if tags.get("parallelcluster:cluster-name") != cluster:
            raise ValueError("Exact instance does not belong to the requested cluster")
    return {"instance_id": instance_id, "state": exact_state,
        "cluster_instances": [{"instance_id": i["InstanceId"], "state": i["State"]["Name"]}
                              for i in cluster_instances],
        "target_terminated": exact_state in {"terminated", "absent"} and not live}


def reconcile_launch(*, profile, region, cluster, account_id, instance_id,
        analysis_root, session, launch_window_start, dispatcher_stopped_at,
        dispatcher_stopped, timeout_seconds=180, context=None, clock=None):
    """Return explicit abandonment evidence. Never stop, restart or relaunch work."""
    from daylily_ec.aws.context import AWSContext
    from daylily_ec.aws.ssm import resolve_headnode_instance_id, run_shell
    if not dispatcher_stopped:
        raise ValueError("Confirm the originating dispatcher and its launch subprocesses have stopped")
    if not re.fullmatch(r"/fsx/analysis_results/[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*", analysis_root):
        raise ValueError("An exact analysis root is required")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", session):
        raise ValueError("An exact controller session is required")
    if not re.fullmatch(r"\d{12}", account_id) or not re.fullmatch(r"i-[0-9a-f]{8,17}", instance_id):
        raise ValueError("Exact provider account and headnode identities are required")
    now = (clock or (lambda: datetime.now(timezone.utc)))()
    start, stopped = timestamp(launch_window_start), timestamp(dispatcher_stopped_at)
    if not start <= stopped <= now - timedelta(seconds=120):
        raise ValueError("Launch window must precede a settled, stopped dispatcher")
    ctx = context or AWSContext.build_region(region, profile)
    if (ctx.account_id, ctx.region, ctx.profile) != (account_id, region, profile):
        raise ValueError("Provider context does not match exact requested identity")
    identity = dict(profile=profile, region=region, cluster=cluster, account_id=account_id,
        instance_id=instance_id, analysis_root=analysis_root, session=session,
        launch_window_start=start.isoformat(), dispatcher_stopped_at=stopped.isoformat())
    target = target_instance_evidence(ctx.client("ec2"), cluster=cluster, instance_id=instance_id)
    proof = {"schema_version": SCHEMA, **identity, "observed_at": now.isoformat(),
        "target": target, "provider_mutated": False, "controller_signaled": False,
        "workflow_success": False, "data_deleted": False, "dispatcher_stopped": True}
    if target["target_terminated"]:
        proof.update(disposition="TARGET_TERMINATED", eligible_to_abandon=True)
    else:
        if target["state"] != "running":
            raise ValueError("Target is not running or conclusively terminated")
        if now - start > timedelta(days=29):
            raise ValueError("Launch window is outside retained remote-command history")
        resolved = resolve_headnode_instance_id(cluster, region, profile=profile)
        if resolved.instance_id != instance_id:
            raise ValueError("Current headnode differs from exact launch target")
        ssm = ctx.client("ssm")
        # Stop includes a short request-completion allowance; inspection commands
        # are issued only after the cutoff and never included in this history.
        cutoff = stopped + timedelta(seconds=60)
        commands = transport_history(ssm, instance_id=instance_id, start=start, stop=cutoff)
        path_read = run_shell(instance_id, region, absence_script(analysis_root, session),
            profile=profile, as_user="ubuntu", timeout=timeout_seconds,
            comment="DYEC launch reconciliation exact paths")
        marker = "__DYEC_LAUNCH_ABSENCE__"
        matches = [line[len(marker):] for line in path_read.stdout.splitlines() if line.startswith(marker)]
        if len(matches) != 1:
            raise ValueError("Missing exact path observation")
        paths = json.loads(matches[0])
        if paths != {"analysis_root": analysis_root, "session": session, "session_absent": True,
                "analysis_root_absent": True, "run_dir_absent": True, "filesystem_type": "lustre"}:
            raise ValueError("Launch paths exist; native controller reconciliation is required")
        proof.update(disposition="LAUNCH_ABSENT", eligible_to_abandon=True,
            transport={"complete": True, "commands": commands, "window_end": cutoff.isoformat()},
            paths={**paths, "ssm_command_id": path_read.command_id})
    proof["observed_at"] = (clock or (lambda: datetime.now(timezone.utc)))().isoformat()
    proof["receipt_sha256"] = digest(proof)
    return proof
