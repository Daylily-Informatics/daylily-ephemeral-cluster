"""Launch daylily-omics-analysis inside tmux on the headnode via SSM."""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import os
import posixpath
import re
import shlex
import sys
import tarfile
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import List, Mapping, Optional

from daylily_ec.aws.ssm import (
    resolve_remote_user,
    resolve_headnode_instance_id,
    run_shell,
    wait_for_ssm_online,
)
from daylily_ec.analysis_identity import analysis_results_location, validate_analysis_segment
from daylily_ec.headnode_readiness import validate_headnode_readiness
from daylily_ec.scripts.common import (
    CommandError,
    aws_env,
    need_cmd,
    resolve_cluster,
    resolve_region,
    run_command,
)
from daylily_ec.workflow.dyr_preflight import (
    DYR_EXECUTABLES,
    DyrPreflightOptionsError,
    join_shell_command,
    normalize_dyr_preflight_options,
    split_shell_command,
)
from daylily_ec import versioning
from daylily_ec.workflow_postrun import embedded_command, native_identity

from daylily_ec.version_policy import strict_version_checks
from daylily_ec.workflow_continuation import ContinuationError, literal_command_argv, validate_flags


# Parallel catalog launches can queue readiness and staging commands on the same
# headnode. Use one transport deadline for both; SSM observation includes queue
# time. This bounds transport operations, not the tmux workflow or Slurm jobs.
WORKFLOW_LAUNCH_TRANSPORT_TIMEOUT_SECONDS = 600


def attempt_transcript_capture_shell() -> str:
    """Capture directly to a file; never wait for inherited workflow writers."""
    return r'''set +e
# Keep the foreground command's real interrupt return through normal handling.
# This observer does not terminate or signal a child that ignores Ctrl-C.
trap ':' INT
transcript_sealed=false
transcript_status=0
if [[ "$DRY_PROOF_MODE" == "true" || "$DRY_RUN_MODE" == "false" ]]; then
  transcript_partial="$("$DYEC_CONTROLLER_PYTHON" -m daylily_ec.workflow_continuation begin-transcript \
    --repo-path "$repo_path" --request-json "$CONTINUATION_REQUEST" --attempt-id "$STATUS_ATTEMPT_ID")"
  transcript_status=$?
  if [[ "$transcript_status" -ne 0 ]]; then
    echo "[ERROR] Cannot declare exact dy-r transcript before dispatch."
    exit 28
  fi
  tail -n +1 -f --pid="$DAYLILY_CONTROLLER_PID" -- "$transcript_partial" &
  transcript_mirror_pid=$!
  run_dy_command "$DY_COMMAND" > "$transcript_partial" 2>&1
  day_run_status=$?
  cleanup_controller_helpers "$day_run_status"
  transcript_capture_status=0
  if [[ "$controller_helper_cleanup_failed" != "0" || "$transcript_mirror_status" != "143" ]]; then
    transcript_capture_status=1
  fi
  "$DYEC_CONTROLLER_PYTHON" -m daylily_ec.workflow_continuation seal-transcript \
    --repo-path "$repo_path" --request-json "$CONTINUATION_REQUEST" --attempt-id "$STATUS_ATTEMPT_ID" \
    --exit-code "$day_run_status" --capture-exit-code "$transcript_capture_status"
  transcript_status=$?
  [[ "$transcript_status" -ne 0 ]] || transcript_sealed=true
else
  run_dy_command "$DY_COMMAND"
  day_run_status=$?
fi
workflow_status=$day_run_status
if [[ "$transcript_status" -ne 0 ]]; then
  echo "[ERROR] Complete dy-r transcript unavailable; native return codes remain preserved."
  [[ "$workflow_status" -ne 0 ]] || workflow_status=28
fi'''


def source_check_command() -> str:
    """Ship the selected checker's diagnostics; do not require a headnode upgrade."""
    command = embedded_command({**native_identity(), "controller_source_sha256":
                                hashlib.sha256(Path(__file__).read_bytes()).hexdigest()})
    return '"${DYEC_CONTROLLER_PYTHON:-python3}" ' + command.removeprefix("python3 ")


def post_workflow_integrity_shell() -> str:
    """Trust the native workflow outcome; do not repeat pre-dispatch source checks."""
    return r'''# Native workflow completion is authoritative. Source identity was checked
# before dispatch; do not add an automatic post-success checkout recheck.
post_integrity_status=0'''


def controller_helper_cleanup_shell() -> str:
    """Reap only the two explicitly tracked Bash jobs before releasing root ownership."""
    return r'''
transcript_mirror_pid=""
transcript_mirror_status=0
controller_dag_monitor_pid=""
controller_dag_monitor_status=0
controller_dag_stop=""
controller_helper_cleanup_done=0
controller_helper_cleanup_failed=0
controller_helper_mirror_pid=""
controller_helper_monitor_pid=""
controller_helper_mirror_state=not_started
controller_helper_monitor_state=not_started

controller_helper_active() {
  local tracked_pid="$1"
  local running_jobs
  running_jobs=$'\n'"$(jobs -pr
jobs -ps)"$'\n'
  [[ "$running_jobs" == *$'\n'"$tracked_pid"$'\n'* ]]
}

cleanup_controller_helpers() {
  local original_status="$1"
  if [[ "$controller_helper_cleanup_done" == "1" ]]; then
    return "$controller_helper_cleanup_failed"
  fi
  controller_helper_mirror_pid="$transcript_mirror_pid"
  controller_helper_monitor_pid="$controller_dag_monitor_pid"
  local mirror_pid="$controller_helper_mirror_pid"
  local monitor_pid="$controller_helper_monitor_pid"
  local deadline=$((SECONDS + 5))
  local mirror_state=not_started monitor_state=not_started helper_status=0
  if [[ -n "$controller_dag_stop" ]]; then
    touch -- "$controller_dag_stop" || controller_helper_cleanup_failed=1
  fi
  # Only this shell's running-child job table authorizes a helper signal.
  if [[ -n "$mirror_pid" ]]; then
    if controller_helper_active "$mirror_pid"; then
      kill -TERM "$mirror_pid" || controller_helper_cleanup_failed=1
    fi
    while controller_helper_active "$mirror_pid" && (( SECONDS < deadline )); do sleep 0.1; done
    if controller_helper_active "$mirror_pid"; then
      mirror_state=residual
      controller_helper_cleanup_failed=1
    else
      wait "$mirror_pid"; helper_status=$?
      transcript_mirror_status="$helper_status"
      if [[ "$helper_status" == "127" ]]; then
        mirror_state=unknown_child
        controller_helper_cleanup_failed=1
      else
        mirror_state=reaped
        transcript_mirror_pid=""
      fi
    fi
  fi
  if [[ -n "$monitor_pid" ]]; then
    # Marker lets the monitor finish/reap its foreground poll sleep or copy.
    while controller_helper_active "$monitor_pid" && (( SECONDS < deadline )); do sleep 0.1; done
    if controller_helper_active "$monitor_pid"; then
      monitor_state=residual
      controller_helper_cleanup_failed=1
    else
      wait "$monitor_pid"; controller_dag_monitor_status=$?
      if [[ "$controller_dag_monitor_status" == "127" ]]; then
        monitor_state=unknown_child
        controller_helper_cleanup_failed=1
      elif [[ "$controller_dag_monitor_status" != "0" && "$controller_dag_monitor_status" != "2" ]]; then
        # Reaping a terminated monitor does not prove its foreground child exited.
        monitor_state=abnormal_exit
        controller_helper_cleanup_failed=1
        controller_dag_monitor_pid=""
      else
        monitor_state=reaped
        controller_dag_monitor_pid=""
      fi
    fi
  fi
  controller_helper_mirror_state="$mirror_state"
  controller_helper_monitor_state="$monitor_state"
  controller_helper_cleanup_done=1
  return "$controller_helper_cleanup_failed"
}

publish_controller_helper_cleanup() {
  local original_status="$1"
  python3 - "$DAYLILY_RUN_DIR/controller-helper-cleanup.json" "$original_status" \
    "$controller_helper_cleanup_failed" "$controller_helper_mirror_pid" "$controller_helper_mirror_state" \
    "$controller_helper_monitor_pid" "$controller_helper_monitor_state" "$controller_dag_monitor_status" <<'PYCLEANUP'
import json, os, pathlib, sys
path, status, failed, mirror, mirror_state, monitor, monitor_state, monitor_status = sys.argv[1:]
payload = dict(schema_version='dyec.controller_helper_cleanup.v1',
    controller_pid=int(os.environ['DAYLILY_CONTROLLER_PID']), original_exit_code=int(status),
    status_attempt_id=os.environ['DAYLILY_STATUS_ATTEMPT_ID'],
    controller_session=os.environ['DAYLILY_TMUX_SESSION'], run_dir=os.environ['DAYLILY_RUN_DIR'],
    analysis_root=str(pathlib.Path(os.environ['DAYLILY_REPO_PATH']).parent),
    status='failed' if failed == '1' else 'complete', tracked_helpers_quiescent=failed == '0',
    workflow_quiescence_verified=False, analysis_lock_release_allowed=failed == '0',
    helpers=[dict(name='transcript_mirror', pid=int(mirror) if mirror else None, state=mirror_state),
             dict(name='dag_monitor', pid=int(monitor) if monitor else None, state=monitor_state,
                  exit_code=int(monitor_status) if monitor_state in ('reaped', 'unknown_child', 'abnormal_exit') else None)])
raw = json.dumps(payload, sort_keys=True) + '\n'
destination = pathlib.Path(path)
temporary = destination.with_name(destination.name + '.tmp')
temporary.write_text(raw, encoding='utf-8')
os.replace(temporary, destination)
print('__DYEC_CONTROLLER_HELPER_CLEANUP__=' + raw.rstrip())
PYCLEANUP
  if [[ "$?" != "0" ]]; then
    controller_helper_cleanup_failed=1
    echo '[ERROR] Cannot persist controller helper cleanup receipt; retaining analysis lock.'
  fi
  return "$controller_helper_cleanup_failed"
}

controller_exit_cleanup() {
  local original_status="$1"
  trap - EXIT
  set +e
  cleanup_controller_helpers "$original_status"
  publish_controller_helper_cleanup "$original_status"
  finalize_status_attempt_on_exit "$original_status"
  if [[ "$controller_helper_cleanup_failed" == "0" ]]; then
    release_analysis_lock_on_exit "$original_status"
  else
    echo '[ERROR] Controller helper cleanup incomplete; analysis lock retained, no quiescence claim.'
  fi
  exit "$original_status"
}
'''


STAGE_CONFIG_DISCOVERY_TIMEOUT_SECONDS = 180
CONTROLLER_TARGET_SCHEMA_VERSION = "dyec.controller_target.v2"
RERUN_TRIGGER_CHOICES = ("code", "input", "mtime", "params", "software-env")


def shlex_quote_compressed_python(source: str) -> str:
    payload = base64.b64encode(gzip.compress(source.encode("utf-8"), mtime=0)).decode("ascii")
    command = (
        f"import base64,gzip; exec(gzip.decompress(base64.b64decode({payload!r})).decode('utf-8'))"
    )
    return shlex.quote(command)


@dataclass(frozen=True)
class ControllerTargetReceipt:
    schema_version: str
    controller_id: str
    pid: int
    cwd: str
    log_path: str
    dag_path: str
    analysis_root: str
    status_attempt_id: str

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "controller_id": self.controller_id,
            "pid": self.pid,
            "cwd": self.cwd,
            "log_path": self.log_path,
            "dag_path": self.dag_path,
            "analysis_root": self.analysis_root,
            "status_attempt_id": self.status_attempt_id,
        }


@dataclass(frozen=True)
class WorkflowLaunchInfo:
    session_name: str
    tmux_session_name: str
    run_dir: str
    repo_path: str
    dy_command: str
    controller_target: ControllerTargetReceipt
    target_identity: Optional[dict[str, object]] = None
    continuation_receipt: Optional[dict[str, object]] = None
    continuation_pending: Optional[dict[str, object]] = None


def normalize_remote_path(path: str, *, remote_user: str = "ubuntu") -> str:
    if path.startswith("~/"):
        return path.replace("~/", f"/home/{remote_user}/", 1)
    if path == "~":
        return f"/home/{remote_user}"
    return path



def _controller_target_path(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise CommandError(f"controller target {field} must be non-empty text")
    if not value.startswith("/") or posixpath.normpath(value) != value:
        raise CommandError(f"controller target {field} must be a canonical absolute path")
    return value


def _path_within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def parse_controller_target(raw: str) -> ControllerTargetReceipt:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CommandError("controller target receipt is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise CommandError("controller target receipt must be a JSON object")
    required = {
        "schema_version",
        "controller_id",
        "pid",
        "cwd",
        "log_path",
        "dag_path",
        "analysis_root",
        "status_attempt_id",
    }
    if set(payload) != required:
        missing = sorted(required.difference(payload))
        unexpected = sorted(set(payload).difference(required))
        details = []
        if missing:
            details.append("missing " + ", ".join(missing))
        if unexpected:
            details.append("unexpected " + ", ".join(unexpected))
        raise CommandError("controller target receipt fields are invalid: " + "; ".join(details))
    if payload["schema_version"] != CONTROLLER_TARGET_SCHEMA_VERSION:
        raise CommandError(
            "controller target receipt schema must be " + CONTROLLER_TARGET_SCHEMA_VERSION
        )
    controller_id = payload["controller_id"]
    if (
        not isinstance(controller_id, str)
        or not controller_id
        or controller_id != controller_id.strip()
    ):
        raise CommandError("controller target controller_id must be non-empty text")
    pid = payload["pid"]
    if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1:
        raise CommandError("controller target pid must be a positive integer")
    analysis_root = _controller_target_path(payload["analysis_root"], field="analysis_root")
    cwd = _controller_target_path(payload["cwd"], field="cwd")
    log_path = _controller_target_path(payload["log_path"], field="log_path")
    dag_path = _controller_target_path(payload["dag_path"], field="dag_path")
    if cwd != f"{analysis_root}/daylily-omics-analysis":
        raise CommandError(
            "controller target cwd must be the daylily-omics-analysis clone at analysis_root"
        )
    if not _path_within(log_path, cwd):
        raise CommandError("controller target log_path must be within cwd")
    if not _path_within(dag_path, cwd):
        raise CommandError("controller target dag_path must be within cwd")
    if log_path == dag_path:
        raise CommandError("controller target log_path and dag_path must be different")
    status_attempt_id = payload["status_attempt_id"]
    if not isinstance(status_attempt_id, str):
        raise CommandError("controller target status_attempt_id must be a UUID")
    try:
        uuid.UUID(status_attempt_id)
    except (ValueError, AttributeError) as exc:
        raise CommandError("controller target status_attempt_id must be a UUID") from exc
    return ControllerTargetReceipt(
        schema_version=CONTROLLER_TARGET_SCHEMA_VERSION,
        controller_id=controller_id,
        pid=pid,
        cwd=cwd,
        log_path=log_path,
        dag_path=dag_path,
        analysis_root=analysis_root,
        status_attempt_id=status_attempt_id,
    )


def parse_workflow_launch(stdout: str) -> WorkflowLaunchInfo:
    session_name = tmux_session_name = run_dir = repo_path = dy_command = None
    controller_target = None
    target_identity = continuation_receipt = continuation_pending = None
    for line in stdout.splitlines():
        if line.startswith("__DAYLILY_SESSION__="):
            session_name = line.split("=", 1)[1].strip()
        elif line.startswith("__DAYLILY_TMUX_SESSION__="):
            tmux_session_name = line.split("=", 1)[1].strip()
        elif line.startswith("__DAYLILY_RUN_DIR__="):
            run_dir = line.split("=", 1)[1].strip()
        elif line.startswith("__DAYLILY_REPO_PATH__="):
            repo_path = line.split("=", 1)[1].strip()
        elif line.startswith("__DAYLILY_DY_COMMAND__="):
            dy_command = line.split("=", 1)[1].strip()
        elif line.startswith("__DYEC_CONTROLLER_TARGET__="):
            if controller_target is not None:
                raise CommandError("workflow launch reported duplicate controller target receipts")
            controller_target = parse_controller_target(line.split("=", 1)[1].strip())
        elif line.startswith("__DYEC_WORKFLOW_TARGET__="):
            if target_identity is not None:
                raise CommandError("workflow launch reported duplicate target identities")
            target_identity = json.loads(line.split("=", 1)[1])
        elif line.startswith("__DYEC_CONTINUATION_RECEIPT__="):
            if continuation_receipt is not None:
                raise CommandError("workflow launch reported duplicate continuation receipts")
            continuation_receipt = json.loads(line.split("=", 1)[1])
        elif line.startswith("__DYEC_CONTINUATION_PENDING__="):
            if continuation_pending is not None:
                raise CommandError("workflow launch reported duplicate pending receipts")
            continuation_pending = json.loads(line.split("=", 1)[1])
        elif line.startswith("__DAYLILY_ERROR__="):
            raise CommandError(line.split("=", 1)[1])
    if not (
        session_name
        and tmux_session_name
        and run_dir
        and repo_path
        and dy_command
        and controller_target
    ):
        raise CommandError("Tmux session creation did not report success.")
    if controller_target.controller_id != tmux_session_name:
        raise CommandError("workflow tmux session and controller target identifiers disagree")
    expected_analysis_root = posixpath.dirname(repo_path)
    if (
        controller_target.cwd != repo_path
        or controller_target.analysis_root != expected_analysis_root
    ):
        raise CommandError("workflow paths and controller target paths disagree")
    return WorkflowLaunchInfo(
        session_name=session_name,
        tmux_session_name=tmux_session_name,
        run_dir=run_dir,
        repo_path=repo_path,
        dy_command=dy_command,
        controller_target=controller_target,
        target_identity=target_identity,
        continuation_receipt=continuation_receipt,
        continuation_pending=continuation_pending,
    )


def build_default_command(
    target: str,
    genome: str,
    jobs: int,
    containerized: bool,
    dry_run: bool,
    extra: Optional[str],
    producer_overrides: Mapping[str, str | bool | None] | None = None,
) -> str:
    command = [
        "DAY_CONTAINERIZED=true" if containerized else "DAY_CONTAINERIZED=false",
        "dy-r", target, "--inputs-json config/controller_analysis_units_inputs.json", "-p", "-k", f"-j {jobs}",
    ]
    if dry_run:
        command.append("-n")
    if extra:
        command.append(extra)
    try:
        return normalize_dyr_preflight_options(
            " ".join(command),
            overrides=producer_overrides,
        )
    except DyrPreflightOptionsError as exc:
        raise CommandError(str(exc)) from exc


def dy_command_has_dry_run_flag(command: str) -> bool:
    """Return whether a normalized dy-r command includes a dry-run flag."""

    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    return any(
        token in {"--dry-run", "--dryrun"}
        or (token.startswith("-") and not token.startswith("--") and "n" in token[1:])
        for token in tokens
    )


def apply_workflow_execution_options(
    command: str,
    *,
    dry_run: bool,
    rerun_triggers: List[str],
) -> str:
    """Apply public controller execution options to exactly one dy-r command.

    `--dry-run` and `--rerun-triggers` are controller contracts, so they must
    affect custom ``--dy-command`` values as well as DYEC's default command.
    Existing caller-supplied rerun triggers are retained only when the public
    option is omitted; supplying both forms is rejected rather than silently
    composing two conflicting trigger declarations.
    """

    if not dry_run and not rerun_triggers:
        return command
    try:
        tokens = split_shell_command(command)
    except ValueError as exc:
        raise CommandError(f"Unable to parse --dy-command: {exc}") from exc

    executor_indexes = [index for index, token in enumerate(tokens) if token in DYR_EXECUTABLES]
    if len(executor_indexes) != 1:
        raise CommandError(
            "--dry-run and --rerun-triggers require exactly one dy-r or bin/day_run command."
        )
    executor_index = executor_indexes[0]
    segment_end = next(
        (
            index
            for index in range(executor_index + 1, len(tokens))
            if tokens[index] in {";", "&&", "||"}
        ),
        len(tokens),
    )
    command_segment = tokens[executor_index:segment_end]
    has_dry_run = any(
        token in {"--dry-run", "--dryrun"}
        or (token.startswith("-") and not token.startswith("--") and "n" in token[1:])
        for token in command_segment
    )
    has_rerun_triggers = any(
        token == "--rerun-triggers" or token.startswith("--rerun-triggers=")
        for token in command_segment
    )
    if rerun_triggers and has_rerun_triggers:
        raise CommandError(
            "--rerun-triggers cannot be combined with --rerun-triggers embedded in --dy-command."
        )

    injected: List[str] = []
    if rerun_triggers:
        injected.extend(("--rerun-triggers", *rerun_triggers))
    if dry_run and not has_dry_run:
        injected.append("-n")
    if not injected:
        return command
    return join_shell_command(tokens[:segment_end] + injected + tokens[segment_end:])


def _normalize_payload_staging_s3_uri(value: str) -> str:
    cleaned = str(value or "").strip().rstrip("/")
    if not cleaned.startswith("s3://"):
        raise CommandError("--payload-staging-s3-uri must be an s3:// URI.")
    bucket_and_key = cleaned[len("s3://") :]
    if not bucket_and_key or "/" not in bucket_and_key:
        raise CommandError("--payload-staging-s3-uri must include a bucket and prefix.")
    return cleaned


def _write_text_payload(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def stage_workflow_launch_payload(
    *,
    pipeline_script: str,
    args: argparse.Namespace,
    cluster_name: str,
    analysis_id: str,
    inputs_json_content: Optional[str],
    inputs_receipt: Optional[Mapping[str, object]],
) -> str:
    """Upload a workflow launch payload tarball and return its S3 URI."""

    if not args.payload_staging_s3_uri:
        raise CommandError("payload staging requires --payload-staging-s3-uri")
    staging_root = _normalize_payload_staging_s3_uri(args.payload_staging_s3_uri)
    destination = (
        f"{staging_root}/dyec-workflow-launch-payload/{cluster_name}/"
        f"{analysis_id}/{uuid.uuid4().hex}/payload.tgz"
    )
    with tempfile.TemporaryDirectory(prefix="dyec-workflow-payload-") as tmpdir_text:
        tmpdir = Path(tmpdir_text)
        payload_root = tmpdir / "payload"
        _write_text_payload(payload_root / "dyec-controller-launch.sh", pipeline_script)
        if inputs_json_content is not None:
            _write_text_payload(payload_root / "inputs" / "controller_analysis_units_inputs.json", inputs_json_content)
        if inputs_receipt is not None:
            _write_text_payload(payload_root / "inputs" / "dyec_inputs_stage_receipt.json",
                                json.dumps(inputs_receipt, indent=2, sort_keys=True) + "\n")
        manifest = {
            "schema": "dyec.workflow_launch_payload.v1",
            "analysis_id": analysis_id,
            "cluster": cluster_name,
            "repository": args.repository,
            "git_tag": args.git_tag,
            "input_contract": args.input_contract,
            "dy_command": args.dy_command,
            "inputs": ({"target": "config/controller_analysis_units_inputs.json"} if inputs_json_content is not None else None),
            "files": sorted(
                str(path.relative_to(payload_root))
                for path in payload_root.rglob("*")
                if path.is_file()
            ),
        }
        _write_text_payload(
            payload_root / "payload_manifest.json",
            json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        )
        tar_path = tmpdir / "payload.tgz"
        with tarfile.open(tar_path, "w:gz") as archive:
            archive.add(payload_root, arcname=".")
        run_command(
            ["aws", "s3", "cp", str(tar_path), destination],
            capture_output=True,
            env=aws_env(profile=args.profile, region=args.region),
        )
    return destination


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Clone daylily-omics-analysis and launch a workflow inside tmux.",
    )
    parser.add_argument("--profile", default=os.environ.get("AWS_PROFILE"))
    parser.add_argument("--region", help="AWS region for the cluster")
    parser.add_argument("--cluster", help="Exact ParallelCluster name")
    parser.add_argument("--agent-id", help="Explicit stable caller identity for controller locking; no owner discovery.")
    parser.add_argument(
        "--inputs-json",
        help="Canonical analysis inputs JSON file",
    )
    parser.add_argument(
        "--payload-staging-s3-uri",
        help=(
            "Explicit s3://bucket/prefix relay for large launch payloads. When set, DYEC "
            "uploads controller scripts and local inputs there, then the headnode downloads "
            "them into <analysis-root>/bin before starting tmux."
        ),
    )
    parser.add_argument(
        "--remote-user",
        default="auto",
        choices=("auto", "ubuntu", "ec2-user"),
        help=(
            "Headnode login user. auto selects from the cluster/platform class: "
            "Ubuntu/intel DayOA headnodes use ubuntu; DRAGEN/RHEL-style headnodes use ec2-user."
        ),
    )
    parser.add_argument(
        "--input-contract",
        choices=("analysis_inputs_json", "none"),
        default="analysis_inputs_json",
        help="Explicit workflow input contract; analysis commands require analysis_inputs_json.",
    )
    parser.add_argument(
        "--no-input-staging",
        dest="input_staging",
        action="store_false",
        help="Do not copy staged samples/units or write a run context before launching",
    )
    parser.add_argument(
        "--no-default-activation",
        dest="default_activation",
        action="store_false",
        help="Do not run the standard dyoainit plus dy-a Slurm activation before --dy-command",
    )
    parser.add_argument(
        "--day-profile",
        choices=("slurm", "slurm_rhel"),
        default="slurm",
        help="Explicit DayOA activation profile; slurm_rhel selects native DRAGEN.",
    )
    parser.add_argument(
        "--analysis-lock",
        dest="analysis_lock",
        action="store_true",
        help="Acquire an analysis-root write lock for the controller before running dy-r.",
    )
    parser.add_argument(
        "--no-analysis-lock",
        dest="analysis_lock",
        action="store_false",
        help="Do not acquire an analysis-root write lock for this controller.",
    )
    parser.add_argument(
        "--session-name",
        help="Name of the tmux session to create on the head node. Defaults to --analysis-id.",
    )
    parser.add_argument("--release-results-cache-on-success", action="store_true",
                        help="Release eligible capsule data after successful live workflow finalization.")
    parser.add_argument(
        "--analysis-id",
        required=True,
        help="Analysis identifier passed to day-clone -d and used under /fsx/analysis_results.",
    )
    parser.add_argument(
        "--executing-entity",
        "-u",
        help="Accountable executing entity. Mirror-enabled clusters always store the capsule under the cluster name.",
    )
    parser.add_argument(
        "--repository",
        default="daylily-omics-analysis",
        help="Repository key to pass to day-clone",
    )
    parser.add_argument(
        "--git-tag",
        "-t",
        required=True,
        help="Git branch or tag to pass to day-clone",
    )
    parser.add_argument(
        "--cluster-budget-name",
        help="AWS Budget identity; when supplied it must exactly equal --cluster",
    )
    parser.add_argument(
        "--project",
        help="Deprecated alias for --cluster-budget-name",
    )
    parser.add_argument(
        "--cost-center",
        help="Active Slurm cost center; defaults to <cluster>-ccenter",
    )
    parser.add_argument(
        "--pass-on-budget-exceeded",
        action="store_true",
        help="Export DAY_PASS_ON_BUDGET_EXCEEDED for the cluster AWS Budget gate.",
    )
    parser.add_argument(
        "--skip-cluster-budget-check",
        dest="skip_cluster_budget_check",
        action="store_true",
        help="Skip cluster-budget validation in dyoainit (default for the supported flow)",
    )
    parser.add_argument(
        "--strict-cluster-budget-check",
        dest="skip_cluster_budget_check",
        action="store_false",
        help="Enable cluster-budget validation in dyoainit",
    )
    parser.add_argument("--genome", help="Explicit activation genome; staged inputs declare settings.genome_build")
    parser.add_argument("--jobs", type=int, default=6)
    parser.add_argument("--target", default="produce_snv_concordances")
    parser.add_argument("--dy-command", help="Override the dy-r command entirely")
    parser.add_argument(
        "--rerun-triggers",
        action="append",
        choices=RERUN_TRIGGER_CHOICES,
        default=[],
        help=(
            "Explicit Snakemake rerun trigger to add to dy-r. Repeat for multiple triggers; "
            "for example: --rerun-triggers mtime"
        ),
    )
    parser.add_argument("--snakemake-extra", help="Additional arguments appended to dy-r")
    parser.add_argument("--produce-rulegraph", help="Pass true or false to dy-r")
    parser.add_argument("--produce-filegraph", help="Pass true or false to dy-r")
    parser.add_argument("--produce-dag", help="Pass true or false to dy-r")
    parser.add_argument(
        "--no-containerized",
        action="store_true",
        help="Disable DAY_CONTAINERIZED (enabled by default)",
    )
    parser.add_argument(
        "--export-destination-s3-uri",
        help=(
            "S3 auto-export destination. A full destination is preserved; an export root "
            "is expanded to <root>/<cluster>/<analysis-id>/."
        ),
    )
    parser.add_argument(
        "--export-trigger",
        choices=("none", "on-success", "on-fail", "all"),
        default="none",
        help="Auto-export trigger after the workflow exits",
    )
    parser.add_argument(
        "--delete-on-export-success",
        action="store_true",
        help="Delete the FSx analysis directory after a successful requested export",
    )
    parser.add_argument(
        "--replace-existing-analysis-dir",
        action="store_true",
        help=(
            "Explicit retry mode: remove an existing same analysis directory before "
            "launching. Without this flag, existing analysis directories fail hard."
        ),
    )
    parser.add_argument(
        "--reuse-existing-analysis-dir",
        action="store_true",
        help=(
            "Continue an existing analysis directory without replacing it. Requires "
            "--input-contract none and --no-input-staging."
        ),
    )
    parser.add_argument(
        "--reuse-local-git-ref",
        action="store_true",
        help=(
            "For an existing-analysis continuation, resolve the explicit --git-tag "
            "only from the existing local checkout; do not fetch from origin."
        ),
    )
    parser.add_argument(
        "--reuse-local-git-commit",
        default=None,
        help=(
            "Full immutable commit required to exist in the existing checkout. Requires "
            "--reuse-existing-analysis-dir and --reuse-local-git-ref."
        ),
    )
    parser.add_argument(
        "--pinned-source-test-override",
        metavar="REASON",
        help=(
            "Explicit test-only waiver for one already-dirty reused DayOA checkout. "
            "Requires a non-secret reason, --reuse-existing-analysis-dir, "
            "--reuse-local-git-ref, --reuse-local-git-commit, --dry-run, and no export."
        ),
    )
    parser.add_argument("--revalidate-from-dry-attempt", help="Exact existing native dry capsule to revalidate without staging.")
    parser.add_argument("--continue-from-dry-attempt", help="Exact native terminal dry attempt UUID.")
    parser.add_argument("--expect-dry-proof-sha256", help="Expected immutable native dry-proof digest.")
    parser.add_argument("--continuation-id", help="Caller UUID for one durable continuation intent.")
    parser.add_argument("--dry-run", action="store_true")
    parser.set_defaults(
        skip_cluster_budget_check=True,
        input_staging=True,
        default_activation=True,
        analysis_lock=True,
    )
    return parser


def validate_export_args(args: argparse.Namespace) -> None:
    if args.export_destination_s3_uri and args.export_trigger == "none":
        raise CommandError("--export-trigger must not be none when auto-export is requested.")
    if args.export_trigger != "none" and not args.export_destination_s3_uri:
        raise CommandError("--export-destination-s3-uri is required when --export-trigger is set.")
    if args.delete_on_export_success and not args.export_destination_s3_uri:
        raise CommandError("--delete-on-export-success requires --export-destination-s3-uri.")


def validate_controller_agent_id(value: Optional[str]) -> Optional[str]:
    """Validate only an explicitly supplied stable caller identity; never infer an owner."""
    if value is not None and (not isinstance(value, str) or re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value) is None):
        raise CommandError("--agent-id must be 1-128 ASCII letters/digits or _ . : -, starting with a letter/digit")
    return value


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    validate_controller_agent_id(args.agent_id)
    try:
        is_continuation = validate_flags(args)
        if args.dy_command and (is_continuation or (
            args.dry_run and (args.input_contract in {"analysis_inputs_json"} or args.revalidate_from_dry_attempt)
            and args.analysis_lock and not args.pinned_source_test_override
            and args.export_trigger == "none"
        )):
            literal_command_argv(args.dy_command)
    except ContinuationError as exc:
        raise CommandError(str(exc)) from exc

    if not args.profile:
        raise CommandError("AWS profile is required. Set AWS_PROFILE or use --profile.")
    from daylily_ec.aws.cost_centers import CostCenterError, validate_cost_center_name
    from daylily_ec.cost_context import resolve_cost_context

    if (
        args.cluster_budget_name is not None
        and args.project is not None
        and args.cluster_budget_name != args.project
    ):
        raise CommandError(
            "--cluster-budget-name and deprecated --project disagree; "
            "provide one exact cluster budget identity"
        )
    if args.cost_center is not None:
        try:
            args.cost_center = validate_cost_center_name(args.cost_center)
        except CostCenterError as exc:
            raise CommandError(str(exc)) from exc
    validate_export_args(args)
    if args.reuse_existing_analysis_dir:
        if args.replace_existing_analysis_dir:
            raise CommandError(
                "--reuse-existing-analysis-dir cannot be combined with "
                "--replace-existing-analysis-dir."
            )
        if args.input_contract != "none" and not (args.dry_run and args.input_contract in {"analysis_inputs_json"}):
            raise CommandError(
                "--reuse-existing-analysis-dir requires --input-contract none, or "
                "--dry-run --input-contract analysis_inputs_json for a fresh proof of preserved inputs."
            )
        if args.input_staging:
            raise CommandError(
                "--reuse-existing-analysis-dir requires --no-input-staging."
            )
        if args.inputs_json:
            raise CommandError(
                "--reuse-existing-analysis-dir cannot stage or rewrite manifest inputs."
            )
    else:
        if args.reuse_local_git_ref:
            raise CommandError("--reuse-local-git-ref requires --reuse-existing-analysis-dir.")
        if args.reuse_local_git_commit is not None:
            raise CommandError(
                "--reuse-local-git-commit requires --reuse-existing-analysis-dir."
            )
    if args.reuse_local_git_commit is not None:
        if not args.reuse_local_git_ref:
            raise CommandError("--reuse-local-git-commit requires --reuse-local-git-ref.")
        if re.fullmatch(r"[0-9a-f]{40}", args.reuse_local_git_commit) is None:
            raise CommandError(
                "--reuse-local-git-commit must be a lowercase 40-character commit SHA."
            )
    if args.pinned_source_test_override is not None:
        args.pinned_source_test_override = args.pinned_source_test_override.strip()
        if not args.pinned_source_test_override:
            raise CommandError("--pinned-source-test-override requires a non-empty reason.")
        if "\n" in args.pinned_source_test_override or "\r" in args.pinned_source_test_override:
            raise CommandError("--pinned-source-test-override reason must be single-line.")
        if not args.reuse_existing_analysis_dir:
            raise CommandError(
                "--pinned-source-test-override requires --reuse-existing-analysis-dir."
            )
        if not args.reuse_local_git_ref:
            raise CommandError(
                "--pinned-source-test-override requires --reuse-local-git-ref."
            )
        if args.reuse_local_git_commit is None:
            raise CommandError(
                "--pinned-source-test-override requires --reuse-local-git-commit."
            )
        if not args.dry_run:
            raise CommandError("--pinned-source-test-override requires --dry-run.")
        if (
            args.export_destination_s3_uri
            or args.export_trigger != "none"
            or args.delete_on_export_success
        ):
            raise CommandError(
                "--pinned-source-test-override cannot be combined with export or deletion."
            )
    need_cmd("aws")
    need_cmd("pcluster")

    region = resolve_region(args.profile, args.region)
    args.region = region
    cluster_name = resolve_cluster(args.profile, region, args.cluster)
    try:
        cost_context = resolve_cost_context(
            cluster=cluster_name,
            cluster_budget_name=args.cluster_budget_name,
            legacy_project=args.project,
            cost_center=args.cost_center,
        )
    except (CostCenterError, ValueError) as exc:
        raise CommandError(str(exc)) from exc
    if cost_context.legacy_project_used:
        print(
            "[WARN] --project is deprecated; use --cluster-budget-name.",
            file=sys.stderr,
        )
    args.cluster_budget_name = cost_context.cluster_budget
    args.cost_center = cost_context.cost_center
    analysis_id = validate_analysis_segment(args.analysis_id, field_name="analysis_id")
    executing_entity = validate_analysis_segment(
        args.executing_entity or cluster_name,
        field_name="executing_entity",
    )
    from daylily_ec.results_operations import cluster_results_binding
    binding = cluster_results_binding(cluster_name, region, args.profile)
    storage = analysis_results_location(binding=binding, executing_entity=executing_entity, analysis_id=analysis_id)
    source_path = storage["analysis_root"] + "/"
    if binding and not args.analysis_lock:
        raise CommandError("Mirrored controller launch requires the native capsule write lock.")
    if binding and (args.replace_existing_analysis_dir or args.export_destination_s3_uri
                    or args.export_trigger != "none" or args.delete_on_export_success):
        raise CommandError("Mirrored analysis roots prohibit replacement and post-controller explicit exports.")
    if not args.session_name:
        args.session_name = analysis_id
    if args.export_destination_s3_uri:
        from daylily_ec.workflow.export_data import (
            resolve_launch_export_destination_s3_uri,
        )

        args.export_destination_s3_uri = resolve_launch_export_destination_s3_uri(
            args.export_destination_s3_uri,
            source_path=source_path,
            cluster_name=cluster_name,
        )
    target = resolve_headnode_instance_id(cluster_name, region, profile=args.profile)
    wait_for_ssm_online(target.instance_id, region, profile=args.profile, timeout=120)
    remote_user = resolve_remote_user(
        target.instance_id,
        region,
        profile=args.profile,
        as_user=args.remote_user,
    )
    validate_headnode_readiness(
        target.instance_id,
        region,
        profile=args.profile,
        timeout=WORKFLOW_LAUNCH_TRANSPORT_TIMEOUT_SECONDS,
        comment="Validate DAY-EC headnode readiness before workflow launch",
        remote_user=remote_user,
    )

    inputs_json_content: str | None = None
    inputs_receipt: dict[str, object] | None = None
    inputs = None
    if args.inputs_json:
        if args.input_contract != "analysis_inputs_json" or not args.input_staging:
            raise CommandError("--inputs-json requires staged --input-contract analysis_inputs_json")
        from daylily_ec.manifest_set import ManifestSetError, load_analysis_inputs, validation_receipt
        try:
            inputs = load_analysis_inputs(args.inputs_json)
        except (ManifestSetError, OSError) as exc:
            raise CommandError(str(exc)) from exc
        inputs_json_content = inputs.path.read_text(encoding="utf-8")
        inputs_receipt = validation_receipt(inputs)
        recovery = inputs.provenance.get("artifact_recovery")
        if recovery is not None:
            if args.reuse_existing_analysis_dir or args.replace_existing_analysis_dir:
                raise CommandError("artifact recovery requires a fresh, absent analysis capsule")
            from daylily_ec.analysis_recovery import validate_recovery_source
            validate_recovery_source(recovery, verify_source=False)
    elif args.input_staging and args.input_contract == "analysis_inputs_json":
        raise CommandError("analysis_inputs_json staging requires explicit --inputs-json")
    elif args.input_staging:
        raise CommandError("none input contract requires --no-input-staging")

    if inputs is not None:
        selected_genome = inputs.settings.get("genome_build")
        if not isinstance(selected_genome, str) or not selected_genome.strip():
            raise CommandError("controller analysis inputs require explicit settings.genome_build")
        if args.genome is not None and args.genome != selected_genome:
            raise CommandError("--genome must match settings.genome_build")
        args.genome = selected_genome
    elif not args.genome:
        raise CommandError("preserved-capsule or utility launch requires explicit --genome")

    producer_overrides = {
        "--produce-rulegraph": args.produce_rulegraph,
        "--produce-filegraph": args.produce_filegraph,
        "--produce-dag": args.produce_dag,
    }
    if args.dy_command:
        try:
            dy_command = normalize_dyr_preflight_options(
                args.dy_command,
                overrides=producer_overrides,
            )
        except DyrPreflightOptionsError as exc:
            raise CommandError(str(exc)) from exc
    else:
        dy_command = build_default_command(
            target=args.target,
            genome=args.genome,
            jobs=args.jobs,
            containerized=not args.no_containerized,
            dry_run=args.dry_run,
            extra=args.snakemake_extra,
            producer_overrides=producer_overrides,
        )
    tokens = shlex.split(dy_command)
    if any(token in {"--config", "--configfile", "--configfiles"} or token.startswith(("--config=", "--configfile=", "--configfiles=")) for token in tokens):
        raise CommandError("analysis settings must be in controller_analysis_units_inputs.json; separate config overrides are retired")
    if args.input_contract == "analysis_inputs_json":
        input_args = [i for i, token in enumerate(tokens) if token == "--inputs-json" or token.startswith("--inputs-json=")]
        if not input_args:
            dy_command += " --inputs-json config/controller_analysis_units_inputs.json"
        elif len(input_args) != 1:
            raise CommandError("managed launches require exactly one --inputs-json")
        else:
            index = input_args[0]
            value = tokens[index].split("=", 1)[1] if "=" in tokens[index] else (tokens[index + 1] if index + 1 < len(tokens) else "")
            if value != "config/controller_analysis_units_inputs.json":
                raise CommandError("managed launches require --inputs-json config/controller_analysis_units_inputs.json")
    dy_command = apply_workflow_execution_options(
        dy_command,
        dry_run=args.dry_run,
        rerun_triggers=args.rerun_triggers,
    )
    cache_flag = "--release-results-cache-on-success"
    release_results_cache = args.release_results_cache_on_success or cache_flag in shlex.split(dy_command)
    if release_results_cache:
        try:
            tokens = literal_command_argv(dy_command)
        except ContinuationError as exc:
            raise CommandError(str(exc)) from exc
        if binding is None or not args.analysis_lock:
            raise CommandError("Results cache release requires a mirror-enabled cluster and the native analysis lock.")
        if cache_flag not in tokens:
            dy_command = f"{dy_command} {cache_flag}"
    release_after_live = release_results_cache and not dy_command_has_dry_run_flag(dy_command)
    if (
        args.pinned_source_test_override is not None
        and not dy_command_has_dry_run_flag(dy_command)
    ):
        raise CommandError(
            "--pinned-source-test-override requires the effective --dy-command to include -n."
        )

    cluster_budget_arg = shlex.quote(cost_context.cluster_budget)
    cost_center_arg = shlex.quote(args.cost_center) if args.cost_center else ""
    cost_context_sha256_arg = shlex.quote(cost_context.context_sha256)
    cost_context_payload = shlex.quote(
        json.dumps(cost_context.to_dict(), indent=2, sort_keys=True) + "\n"
    )
    cost_context_marker = json.dumps(cost_context.to_dict(), separators=(",", ":"), sort_keys=True)
    pass_on_budget_exceeded_arg = "true" if args.pass_on_budget_exceeded else ""
    repository_literal = json.dumps(args.repository)
    dy_command_literal = shlex.quote(dy_command)
    skip_check = "true" if args.skip_cluster_budget_check else "false"
    input_staging_mode_literal = "true" if args.input_staging else "false"
    default_activation_literal = "true" if args.default_activation else "false"
    analysis_lock_literal = "true" if args.analysis_lock else "false"
    inputs_json_payload = shlex.quote(inputs_json_content or "")
    inputs_receipt_payload = shlex.quote(json.dumps(inputs_receipt, indent=2, sort_keys=True) + "\n" if inputs_receipt else "")
    export_destination_literal = shlex.quote(args.export_destination_s3_uri or "")
    delete_on_export_success = "true" if args.delete_on_export_success else "false"
    replace_existing_analysis_dir = "true" if args.replace_existing_analysis_dir else "false"
    reuse_existing_analysis_dir = "true" if args.reuse_existing_analysis_dir else "false"
    reuse_local_git_ref = "true" if args.reuse_local_git_ref else "false"
    reuse_local_git_commit = args.reuse_local_git_commit or ""
    pinned_source_test_override = args.pinned_source_test_override or ""
    dry_run_mode = "true" if args.dry_run else "false"
    continuation_mode = "true" if is_continuation else "false"
    dry_proof_mode = "true" if (
        args.dry_run and (args.input_contract in {"analysis_inputs_json"} or args.revalidate_from_dry_attempt)
        and args.analysis_lock and not args.pinned_source_test_override
        and args.export_trigger == "none"
    ) else "false"
    # A reused HUOMR2P capsule may have staged its explicit JSON on a previous
    # attempt that stopped at budget admission, before DayOA materialized it.
    freeze_reused_graph_inputs = (
        dry_proof_mode == "true" and args.reuse_existing_analysis_dir
        and args.input_contract == "analysis_inputs_json" and not args.input_staging
        and not args.revalidate_from_dry_attempt and "produce_huomr2p_core" in tokens
    )
    source_inputs = ({"config/controller_analysis_units_inputs.json": inputs.sha256} if inputs is not None else {})
    target_identity = {"profile": args.profile, "region": region, "cluster": cluster_name,
                       "headnode_instance_id": target.instance_id}
    if binding:
        target_identity.update(storage)
    continuation_request = {
        "dyec_version": versioning.get_version(),
        "dyec_strict": strict_version_checks(),
        "continuation_module_sha256": hashlib.sha256(
            Path(__file__).resolve().parents[1].joinpath("workflow_continuation.py").read_bytes()
        ).hexdigest(),
        "target": target_identity, "analysis_id": analysis_id, "executing_entity": executing_entity,
        "dayoa_tag": args.git_tag, "dayoa_commit": reuse_local_git_commit or None,
        "session_name": args.session_name,
        "run_dir": f"/home/{remote_user}/daylily-runs/{args.session_name}",
        "dy_command": dy_command, "input_contract": args.input_contract,
        "source_inputs": source_inputs,
        "input_materialization": "dayoa.settings_materialization.v1" if inputs is not None else None,
        "launch_settings": {
            "repository": args.repository, "default_activation": args.default_activation,
            "genome": args.genome, "day_profile": args.day_profile,
            "containerized": not args.no_containerized,
            "skip_cluster_budget_check": args.skip_cluster_budget_check,
            "pass_on_budget_exceeded": args.pass_on_budget_exceeded,
            "cost_context": cost_context.to_dict(),
        },
        "revalidate_from_dry_attempt": args.revalidate_from_dry_attempt,
        "continuation_id": args.continuation_id,
        "dry_attempt_id": args.continue_from_dry_attempt,
        "dry_proof_sha256": args.expect_dry_proof_sha256,
    }
    if binding:
        continuation_request["launch_settings"].update(
            results_binding=binding, release_results_cache_on_success=release_results_cache)
    continuation_request_literal = shlex.quote(json.dumps(continuation_request, sort_keys=True))
    target_identity_marker = shlex.quote("__DYEC_WORKFLOW_TARGET__=" + json.dumps(target_identity, sort_keys=True))
    write_controller_target_python = shlex.quote(
        "import json, os, pathlib; "
        "path = pathlib.Path(os.environ['DAYLILY_CONTROLLER_TARGET_FILE']); "
        "payload = dict("
        f"schema_version={CONTROLLER_TARGET_SCHEMA_VERSION!r}, "
        "controller_id=os.environ['DAYLILY_TMUX_SESSION'], "
        "pid=int(os.environ['DAYLILY_CONTROLLER_PID']), "
        "cwd=os.environ['DAYLILY_REPO_PATH'], "
        "log_path=os.environ['DAYLILY_CONTROLLER_LOG_PATH'], "
        "dag_path=os.environ['DAYLILY_CONTROLLER_DAG_PATH'], "
        "analysis_root=str(pathlib.PurePosixPath(os.environ['DAYLILY_REPO_PATH']).parent), "
        "status_attempt_id=os.environ['DAYLILY_STATUS_ATTEMPT_ID']); "
        "temporary = path.with_name(path.name + '.tmp'); "
        "temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + '\\n', "
        "encoding='utf-8'); "
        "os.replace(temporary, path)"
    )
    redirect_controller_log = 'exec >> "$CONTROLLER_LOG_PATH" 2>&1'
    finish_controller_log = 'echo "[INFO] Workflow exited with status $workflow_status"'
    before_release = ""
    after_unlock = finish_controller_log
    if binding:
        redirect_controller_log = "exec {controller_stdout}>&1 {controller_stderr}>&2\n" + redirect_controller_log
        before_release = finish_controller_log + """
exec 1>&"$controller_stdout" 2>&"$controller_stderr"
exec {controller_stdout}>&- {controller_stderr}>&-
"""
        after_unlock = ""
    pipeline_script = f"""
set +e +u
set +o pipefail 2>/dev/null || true
REMOTE_USER={shlex.quote(remote_user)}
if [[ "$(id -un)" != "$REMOTE_USER" ]]; then
  echo "__DAYLILY_ERROR__=wrong_user"
  exit 6
	fi
	dayec_conda_profile="$HOME/miniconda3/etc/profile.d/conda.sh"
	if [[ ! -f "$dayec_conda_profile" ]]; then
	  echo "__DAYLILY_ERROR__=missing_dayec_conda_profile"
	  exit 10
	fi
	set +u
	. "$dayec_conda_profile"
	conda activate DAY-EC
	set -u
	if [[ "${{CONDA_DEFAULT_ENV:-}}" != "DAY-EC" ]]; then
	  echo "__DAYLILY_ERROR__=dayec_activation_failed"
	  exit 10
	fi
	python3 -c 'import yaml'
	SESSION_NAME={shlex.quote(args.session_name)}
	ANALYSIS_ID={shlex.quote(analysis_id)}
	EXECUTING_ENTITY={shlex.quote(executing_entity)}
	INPUT_CONTRACT={shlex.quote(args.input_contract)}
	INPUT_STAGING_MODE={input_staging_mode_literal}
	DEFAULT_ACTIVATION={default_activation_literal}
	ANALYSIS_LOCK_MODE={analysis_lock_literal}
	EXPLICIT_AGENT_ID={shlex.quote(args.agent_id or '')}
	INPUTS_JSON_PAYLOAD={inputs_json_payload}
	INPUTS_RECEIPT_PAYLOAD={inputs_receipt_payload}
	CLUSTER_BUDGET_VALUE={cluster_budget_arg}
	COST_CENTER_VALUE={cost_center_arg if cost_center_arg else ""}
	COST_CONTEXT_SHA256={cost_context_sha256_arg}
	COST_CONTEXT_PAYLOAD={cost_context_payload}
	DAY_PASS_ON_BUDGET_EXCEEDED_VALUE={pass_on_budget_exceeded_arg}
	SKIP_CLUSTER_BUDGET_CHECK={skip_check}
	DY_COMMAND={dy_command_literal}
	EXPORT_DESTINATION_S3_URI={export_destination_literal}
	EXPORT_TRIGGER={shlex.quote(args.export_trigger)}
	DELETE_ON_EXPORT_SUCCESS={delete_on_export_success}
	REPLACE_EXISTING_ANALYSIS_DIR={replace_existing_analysis_dir}
	REUSE_EXISTING_ANALYSIS_DIR={reuse_existing_analysis_dir}
	REUSE_LOCAL_GIT_REF={reuse_local_git_ref}
	REUSE_LOCAL_GIT_COMMIT={shlex.quote(reuse_local_git_commit)}
	PINNED_SOURCE_TEST_OVERRIDE={shlex.quote(pinned_source_test_override)}
	DRY_RUN_MODE={dry_run_mode}
	CONTINUATION_MODE={continuation_mode}
	DRY_PROOF_MODE={dry_proof_mode}
	CONTINUATION_REQUEST={continuation_request_literal}
	DYEC_CONTROLLER_PYTHON="$CONDA_PREFIX/bin/python"
	DAYOA_GIT_REF={shlex.quote(args.git_tag)}
	REPO_KEY={shlex.quote(args.repository)}
STATUS_FILE="${{DAYLILY_REPO_PATH}}/status.json"
STATUS_HELPER="${{DAYLILY_REPO_PATH}}/bin/util/analysis_status.py"
TMUX_LOG="${{DAYLILY_TMUX_LOG}}"
CONTROLLER_TARGET_FILE="${{DAYLILY_CONTROLLER_TARGET_FILE}}"
CONTROLLER_LOG_PATH="${{DAYLILY_CONTROLLER_LOG_PATH}}"
CONTROLLER_DAG_PATH="${{DAYLILY_CONTROLLER_DAG_PATH}}"
STATUS_ATTEMPT_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
if [[ -z "$STATUS_ATTEMPT_ID" ]]; then
  echo "[ERROR] Could not generate execution-status attempt ID."
  exit 25
fi
if [[ "$DRY_RUN_MODE" == "true" ]]; then
  STATUS_MODE=dry_run
else
  STATUS_MODE=live
fi

status_v2() {{
  local action="$1"
  shift
  if [[ ! -f "$STATUS_HELPER" ]]; then
    echo "[ERROR] DayOA execution-status v2 helper is missing: $STATUS_HELPER"
    return 25
  fi
  python3 "$STATUS_HELPER" "$action" \
    --status-path "$STATUS_FILE" \
    --repo-path "$repo_path" \
    --analysis-root "$clone_root" \
    --attempt-id "$STATUS_ATTEMPT_ID" \
    --quiet \
    "$@"
}}

export DAYLILY_STATUS_FILE="$STATUS_FILE"
export DAYLILY_STATUS_ATTEMPT_ID="$STATUS_ATTEMPT_ID"
export DAYLILY_CONTROLLER_PID="$BASHPID"
if [[ -n "$PINNED_SOURCE_TEST_OVERRIDE" ]]; then
  if [[ "$REUSE_EXISTING_ANALYSIS_DIR" != "true" \
    || "$REUSE_LOCAL_GIT_REF" != "true" \
    || -z "$REUSE_LOCAL_GIT_COMMIT" \
    || "$INPUT_CONTRACT" != "none" \
    || "$INPUT_STAGING_MODE" != "false" \
    || "$DRY_RUN_MODE" != "true" \
    || "$EXPORT_TRIGGER" != "none" \
    || -n "$EXPORT_DESTINATION_S3_URI" \
    || "$DELETE_ON_EXPORT_SUCCESS" != "false" ]]; then
    echo "[ERROR] Pinned-source test override runtime contract is invalid."
    exit 25
  fi
fi
runtime_tmp_name="${{SESSION_NAME//[^A-Za-z0-9_-]/_}}"
if [[ -z "$runtime_tmp_name" ]]; then
  echo "__DAYLILY_ERROR__=invalid_runtime_tmp_name"
  exit 8
fi
export DAYOA_RUNTIME_TMPDIR="${{DAYOA_RUNTIME_TMPDIR:-/tmp/dayoa-conda-tmp-$runtime_tmp_name}}"
mkdir -p "$DAYOA_RUNTIME_TMPDIR" \
  "$DAYOA_RUNTIME_TMPDIR/pip-cache" \
  "$DAYOA_RUNTIME_TMPDIR/xdg-cache" \
  "$DAYOA_RUNTIME_TMPDIR/pip-build-tracker"
export TMPDIR="$DAYOA_RUNTIME_TMPDIR"
export TMP="$DAYOA_RUNTIME_TMPDIR"
export TEMP="$DAYOA_RUNTIME_TMPDIR"
export PIP_CACHE_DIR="${{PIP_CACHE_DIR:-$DAYOA_RUNTIME_TMPDIR/pip-cache}}"
export XDG_CACHE_HOME="${{XDG_CACHE_HOME:-$DAYOA_RUNTIME_TMPDIR/xdg-cache}}"
export PIP_BUILD_TRACKER="${{PIP_BUILD_TRACKER:-$DAYOA_RUNTIME_TMPDIR/pip-build-tracker}}"
if [[ -n "$EXPLICIT_AGENT_ID" ]]; then
  export DAYOA_AGENT_ID="$EXPLICIT_AGENT_ID"
else
  export DAYOA_AGENT_ID="${{DAYOA_AGENT_ID:-dyec-workflow-$runtime_tmp_name}}"
fi
if [[ -z "$EXPLICIT_AGENT_ID" && ( "$CONTINUATION_MODE" == "true" || "$DRY_PROOF_MODE" == "true" ) ]]; then
  export DAYOA_AGENT_ID="dyec-workflow-$runtime_tmp_name-$STATUS_ATTEMPT_ID"
fi
export DAYOA_EXECUTING_ENTITY="$EXECUTING_ENTITY"
export DAYOA_AGENT_KIND="${{DAYOA_AGENT_KIND:-dyec-cli}}"
export DAYOA_HUMAN_REQUESTOR="${{DAYOA_HUMAN_REQUESTOR:-${{USER:-ubuntu}}}}"
export DAYOA_TMUX_SESSION="${{DAYLILY_TMUX_SESSION}}"
export DAYOA_LEDGER_PATH="${{DAYOA_LEDGER_PATH:-${{DAYLILY_RUN_DIR}}/workflow-launch-ledger.md}}"
analysis_lock_acquired=0
status_attempt_created=0
release_analysis_lock_on_exit() {{
  local status="$1"
  if [[ "$analysis_lock_acquired" == "1" ]]; then
    set +e
    dyec analysis lock release \
      --analysis-root "$clone_root" \
      --human-requestor "$DAYOA_HUMAN_REQUESTOR" \
      --note "dyec workflow launch finished rc=${{status}}" >/dev/null
    local release_status=$?
    set -e
    if [[ "$release_status" != "0" ]]; then
      echo "[WARN] Failed to release analysis lock for $clone_root after rc=${{status}}"
    fi
  fi
}}

finalize_status_attempt_on_exit() {{
  local status="$1"
  if [[ "$status_attempt_created" == "1" && "${{DAYLILY_STATUS_FINALIZED:-0}}" != "1" ]]; then
    if ! status_v2 finish-controller --exit-code "$status"; then
      echo "[ERROR] Failed to finalize clone-resident controller status (rc=$status)."
    fi
  fi
}}

{controller_helper_cleanup_shell()}
trap 'controller_exit_cleanup "$?"' EXIT

clone_root="$(dirname "${{DAYLILY_REPO_PATH}}")"
repo_path="${{DAYLILY_REPO_PATH}}"
mkdir -p "$(dirname "$clone_root")"
if [[ "$REUSE_EXISTING_ANALYSIS_DIR" == "true" ]]; then
  if [[ ! -d "$clone_root" || ! -d "$repo_path" ]]; then
    echo "__DAYLILY_ERROR__=existing_analysis_dir_missing"
    exit 8
  fi
else
  mkdir -p "$clone_root"
fi
if [[ "$ANALYSIS_LOCK_MODE" == "true" ]]; then
  if ! command -v dyec >/dev/null 2>&1; then
    echo "[ERROR] dyec CLI is required on the headnode for analysis-root locking. Run dyec headnode configure, then retry."
    exit 66
  fi
  dyec analysis visit \
    --analysis-root "$clone_root" \
    --mode write \
    --intent "dyec workflow launch $SESSION_NAME" \
    --human-requestor "$DAYOA_HUMAN_REQUESTOR" \
    --note "controller tmux $DAYLILY_TMUX_SESSION" >/dev/null
  if ! dyec analysis lock acquire \
    --analysis-root "$clone_root" \
    --operation write \
    --intent "dyec workflow launch $SESSION_NAME" \
    --human-requestor "$DAYOA_HUMAN_REQUESTOR" \
    --command-summary "$DY_COMMAND" \
    --operation-scope "workflow-launch:$SESSION_NAME" >/dev/null; then
    echo "__DAYLILY_ERROR__=analysis_write_lock_not_acquired"
    exit 28
  fi
  analysis_lock_acquired=1
  export DAYOA_ANALYSIS_LOCK_LIFECYCLE="parent-controller-v1"
fi
if [[ "$CONTINUATION_MODE" == "true" ]]; then
  if ! "$DYEC_CONTROLLER_PYTHON" -m daylily_ec.workflow_continuation validate \
    --repo-path "$repo_path" --request-json "$CONTINUATION_REQUEST"; then
    exit 28
  fi
fi

remove_run_dir_projection_links() {{
  local links_dir="$repo_path/config/run_dir_links"
  local entry
  if [[ ! -e "$links_dir" ]]; then
    return 0
  fi
  if [[ ! -d "$links_dir" ]]; then
    echo "[ERROR] Refusing to export with non-directory run projection path: $links_dir"
    return 1
  fi
  while IFS= read -r -d '' entry; do
    if [[ ! -L "$entry" ]]; then
      echo "[ERROR] Refusing to export with non-symlink run projection: $entry"
      return 1
    fi
    echo "[INFO] Removing run-directory projection before export: $entry -> $(readlink "$entry")"
    rm -- "$entry"
  done < <(find "$links_dir" -mindepth 1 -maxdepth 1 -print0)
  if find "$links_dir" -mindepth 1 -maxdepth 1 -print -quit | grep -q .; then
    echo "[ERROR] Refusing to export with non-empty run projection directory: $links_dir"
    return 1
  fi
  rmdir "$links_dir"
}}

if [[ "$REUSE_EXISTING_ANALYSIS_DIR" == "true" ]]; then
  if ! git -C "$repo_path" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    echo "__DAYLILY_ERROR__=existing_analysis_repo_invalid"
    exit 8
  fi
  if [[ -n "$(git -C "$repo_path" status --porcelain --untracked-files=no)" \
    && -z "$PINNED_SOURCE_TEST_OVERRIDE" ]]; then
    echo "__DAYLILY_ERROR__=existing_analysis_repo_dirty"
    exit 8
  fi
  if [[ "$REUSE_LOCAL_GIT_REF" == "true" ]]; then
    if [[ -n "$REUSE_LOCAL_GIT_COMMIT" ]]; then
      expected_commit="$(git -C "$repo_path" rev-parse --verify "$REUSE_LOCAL_GIT_COMMIT^{{commit}}" 2>/dev/null)" || {{
        echo "__DAYLILY_ERROR__=existing_analysis_local_commit_missing"
        exit 8
      }}
      if [[ "$expected_commit" != "$REUSE_LOCAL_GIT_COMMIT" ]]; then
        echo "__DAYLILY_ERROR__=existing_analysis_local_commit_mismatch"
        exit 8
      fi
    else
      expected_commit="$(git -C "$repo_path" rev-parse --verify "$DAYOA_GIT_REF^{{commit}}" 2>/dev/null)" || {{
        echo "__DAYLILY_ERROR__=existing_analysis_local_ref_missing"
        exit 8
      }}
    fi
  else
    if ! day-clone --repository "$REPO_KEY" --git-tag "$DAYOA_GIT_REF" --fetch-existing "$repo_path"; then
      echo "__DAYLILY_ERROR__=existing_analysis_ref_fetch_failed"
      exit 8
    fi
    expected_commit="$(git -C "$repo_path" rev-parse --verify "FETCH_HEAD^{{commit}}" 2>/dev/null)" || {{
      echo "__DAYLILY_ERROR__=existing_analysis_ref_missing"
      exit 8
    }}
  fi
  if [[ -n "$PINNED_SOURCE_TEST_OVERRIDE" || "$CONTINUATION_MODE" == "true" ]]; then
    actual_commit="$(git -C "$repo_path" rev-parse HEAD)" || {{
      echo "__DAYLILY_ERROR__=existing_analysis_ref_checkout_mismatch"
      exit 8
    }}
  else
    if ! git -C "$repo_path" checkout --detach "$expected_commit"; then
      echo "__DAYLILY_ERROR__=existing_analysis_ref_checkout_mismatch"
      exit 8
    fi
    actual_commit="$(git -C "$repo_path" rev-parse HEAD)"
  fi
  if [[ "$actual_commit" != "$expected_commit" ]]; then
    echo "__DAYLILY_ERROR__=existing_analysis_ref_checkout_mismatch"
    exit 8
  fi
  echo "__DAYLILY_REUSED_ANALYSIS_DIR__=$clone_root"
  echo "__DAYLILY_GIT_REF__=$DAYOA_GIT_REF"
  echo "__DAYLILY_GIT_COMMIT__=$actual_commit"
else
  if ! day-clone \
    --destination "$ANALYSIS_ID" \
    --executing-entity "$EXECUTING_ENTITY" \
    --repository {shlex.quote(args.repository)} \
    --git-tag {shlex.quote(args.git_tag)}; then
    echo "__DAYLILY_ERROR__=analysis_clone_failed"
    exit 8
  fi
fi
mkdir -p "$clone_root/bin"
if [[ -n "${{BASH_SOURCE[0]:-}}" && -f "${{BASH_SOURCE[0]}}" ]]; then
  cp "${{BASH_SOURCE[0]}}" "$clone_root/bin/dyec-controller-launch.sh"
  chmod 0700 "$clone_root/bin/dyec-controller-launch.sh"
fi
cd "$repo_path"
export DAYLILY_STATUS_REPO_PATH="$repo_path"
export DAYLILY_STATUS_ANALYSIS_ROOT="$clone_root"
export DAYLILY_STATUS_MODE="$STATUS_MODE"
cost_context_path="$repo_path/.dyec/cost-context.json"
mkdir -p "$(dirname "$cost_context_path")"
if ! python3 - "$cost_context_path" "$REUSE_EXISTING_ANALYSIS_DIR" "$COST_CONTEXT_PAYLOAD" <<'PYCOSTCONTEXT'
import json
import os
import sys
from pathlib import Path

path = Path(sys.argv[1])
reuse = sys.argv[2] == "true"
expected = json.loads(sys.argv[3])
if set(expected) != {{
    "schema_version",
    "cluster",
    "cluster_budget",
    "cost_center",
    "context_sha256",
}}:
    raise SystemExit("[ERROR] requested cost context has unexpected fields")
if reuse:
    if not path.is_file():
        raise SystemExit("[ERROR] existing analysis is missing .dyec/cost-context.json")
    try:
        observed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"[ERROR] existing cost-context receipt is invalid: {{exc}}") from exc
    if observed != expected:
        raise SystemExit("[ERROR] dry/live cost context drift detected; refusing continuation")
else:
    if path.exists():
        raise SystemExit("[ERROR] fresh analysis unexpectedly contains a cost-context receipt")
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(expected, indent=2, sort_keys=True) + chr(10), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
PYCOSTCONTEXT
then
  echo "__DAYLILY_ERROR__=cost_context_mismatch"
  exit 26
fi
export DYEC_CLUSTER_BUDGET_NAME="$CLUSTER_BUDGET_VALUE"
export DYEC_COST_CENTER_NAME="$COST_CENTER_VALUE"
export DYEC_COST_CONTEXT_SHA256="$COST_CONTEXT_SHA256"
unset PROJECT DAY_PROJECT DAYLILY_COST_CENTER TOTAL_BUDGET USED_BUDGET PERCENT_USED || true
if ! status_v2 start-controller \
  --session-name "$SESSION_NAME" \
  --pid "$BASHPID" \
  --command "$DY_COMMAND" \
  --mode "$STATUS_MODE"; then
  exit 25
fi
status_attempt_created=1
python3 -c {write_controller_target_python}
if [[ "$CONTINUATION_MODE" == "true" ]]; then
  if ! "$DYEC_CONTROLLER_PYTHON" -m daylily_ec.workflow_continuation stage-pending \
    --repo-path "$repo_path" --request-json "$CONTINUATION_REQUEST" \
    --attempt-id "$STATUS_ATTEMPT_ID" --controller-target "$CONTROLLER_TARGET_FILE"; then
    exit 28
  fi
fi
mkdir -p "$(dirname "$CONTROLLER_LOG_PATH")" "$(dirname "$CONTROLLER_DAG_PATH")"
# Keep controller output on a regular file. A tee/process-substitution pipe can
# remain open when workflow descendants inherit it, delaying foreground shell
# completion and terminal receipt persistence until those descendants exit.
{redirect_controller_log}
mkdir -p config
if [[ "$INPUT_STAGING_MODE" == "true" ]]; then
  printf '%s' "$INPUTS_JSON_PAYLOAD" > config/controller_analysis_units_inputs.json
  printf '%s' "$INPUTS_RECEIPT_PAYLOAD" > config/dyec_inputs_stage_receipt.json
  if ! python3 - <<'PYINPUTS'
from pathlib import Path
from daylily_ec.manifest_set import load_analysis_inputs
from daylily_ec.analysis_recovery import materialize_recovery_source
inputs = load_analysis_inputs(Path("config/controller_analysis_units_inputs.json"))
recovery = inputs.provenance.get("artifact_recovery")
if recovery is not None:
    materialize_recovery_source(recovery, destination_analysis_root=Path.cwd().parent)
PYINPUTS
  then
    exit 12
  fi
fi

if [[ ! -f "$HOME/miniconda3/etc/profile.d/conda.sh" ]]; then
  echo "[ERROR] Missing conda profile script at $HOME/miniconda3/etc/profile.d/conda.sh"
  exit 10
fi
. "$HOME/miniconda3/etc/profile.d/conda.sh"
shopt -s expand_aliases

verify_pinned_dayoa_checkout() {{
  local phase="$1"
  local expected_commit=""
  local actual_commit=""
  local unexpected_paths
  local disallowed_paths
  local runtime_path
  local evidence_phase
  local evidence_prefix
  local allowed_runtime_paths=""

  record_checkout_result() {{
    {source_check_command()} \
      --repo-path "$repo_path" --attempt-id "$STATUS_ATTEMPT_ID" --phase "$phase" \
      --reason "$1" --check-rc "$2" --paths "${{3:-}}" \
      --allowed-paths "$allowed_runtime_paths" --source-ref "$DAYOA_GIT_REF" \
      --expected-commit "$expected_commit" --actual-commit "$actual_commit" \
      --workflow-rc "${{day_run_status:-}}" --controller-rc "${{workflow_status:-}}"
  }}

  # These are the only untracked runtime files that the catalog controller is
  # permitted to materialize in a pinned DayOA checkout.  Keep this list exact:
  # accepting an entire directory would turn the immutable-source verifier into
  # a source-mutation bypass.
  # Only the selected profile's three standard dy-a outputs and its template
  # metadata are runtime artifacts; tracked templates remain immutable.
  # The four literal ntc_metrics_inputs entries are source-owned fixture data,
  # not permission to generate code or arbitrary configuration in that directory.
  is_allowed_catalog_runtime_path() {{
    case "$1" in
      gatheredall.dragen_all_callers|gatheredall.dragen_all_callers.log|gatheredall.sentdhuomr.sv|gatheredall.sentdhuomr.sv.log|gatheredall.pangenome_sr|gatheredall.pangenome_sr.log)
        # DayOA declares these exact gather outputs and logs for DRAGEN, Ultima hybrid SV, and pangenome short reads.
        # Do not accept aliases, symlinks, or a broader gatheredall.* namespace.
        [[ -f "$repo_path/$1" && ! -L "$repo_path/$1" ]]
        return $?
        ;;
      .dyec/controller.log|.dyec/controller-dag.png|.dyec/cost-context.json|.dyec/status.json.lock|.dyec/status.json.tmp-*|status.json|analysis_artifacts.tsv|artifact_lineage.tsv|pipeline_details.md|pipeline_workflow_planned.mmd|pipeline_workflow_planned.pdf|pipeline_workflow_checkpoint_*.mmd|pipeline_workflow_checkpoint_*.pdf|pipeline_workflow_final_success.mmd|pipeline_workflow_final_success.pdf|pipeline_workflow_final_failed.mmd|pipeline_workflow_final_failed.pdf|config/controller_analysis_units_inputs.json|config/dyec_inputs_stage_receipt.json|config/concordance/*|config/ntc_metrics_inputs/empty_R1.fastq.gz|config/ntc_metrics_inputs/empty_R2.fastq.gz|config/ntc_metrics_inputs/empty_ont.cram|config/ntc_metrics_inputs/empty_ont.cram.crai|config/day_profiles/{args.day_profile}/.template-source.metadata|config/day_profiles/{args.day_profile}/config.yaml|config/day_profiles/{args.day_profile}/profile_env.bash|config/day_profiles/{args.day_profile}/rule_config.yaml|.java/fonts/*/fcinfo-*.properties|.pki/nssdb/cert9.db|.pki/nssdb/key4.db|.pki/nssdb/pkcs11.txt)

        return 0
        ;;
      *)
        return 1
        ;;
    esac
  }}
  if [[ "$(git -C "$repo_path" rev-parse --is-inside-work-tree 2>/dev/null)" != "true" ]]; then
    echo "[ERROR] DayOA checkout is not a Git work tree during $phase: $repo_path"
    record_checkout_result git_work_tree_missing 25 "$repo_path"
    return $?
  fi
  if ! expected_commit="$(git -C "$repo_path" rev-parse --verify "${{DAYOA_GIT_REF}}^{{commit}}" 2>/dev/null)"; then
    echo "[ERROR] Cannot resolve selected DayOA ref during $phase: $DAYOA_GIT_REF"
    record_checkout_result selected_dayoa_ref_unresolved 25 "$DAYOA_GIT_REF"
    return $?
  fi
  if ! actual_commit="$(git -C "$repo_path" rev-parse --verify HEAD 2>/dev/null)"; then
    echo "[ERROR] Cannot resolve DayOA HEAD during $phase: $repo_path"
    record_checkout_result dayoa_head_unresolved 25 "$repo_path"
    return $?
  fi
  if [[ "$actual_commit" != "$expected_commit" ]]; then
    echo "[ERROR] DayOA HEAD differs from selected ref during $phase: expected=$expected_commit actual=$actual_commit"
    record_checkout_result pinned_dayoa_commit_mismatch 25 "$repo_path"
    return $?
  fi
  if [[ -n "$PINNED_SOURCE_TEST_OVERRIDE" ]]; then
    evidence_phase="${{phase// /_}}"
    evidence_prefix="$DAYLILY_RUN_DIR/pinned-source-test-override-$evidence_phase"
    {{
      printf 'reason=%s\n' "$PINNED_SOURCE_TEST_OVERRIDE"
      printf 'phase=%s\n' "$phase"
      printf 'requested_ref=%s\n' "$DAYOA_GIT_REF"
      printf 'expected_commit=%s\n' "$expected_commit"
      printf 'actual_commit=%s\n' "$actual_commit"
      git -C "$repo_path" status --short --untracked-files=all
    }} > "$evidence_prefix.status.txt"
    git -C "$repo_path" diff --binary -- > "$evidence_prefix.worktree.patch"
    git -C "$repo_path" diff --cached --binary -- > "$evidence_prefix.index.patch"
    git -C "$repo_path" ls-files --others --exclude-standard > "$evidence_prefix.untracked.txt"
    echo "[WARN] Explicit pinned-source test override active during $phase; source evidence recorded at $evidence_prefix.*"
    record_checkout_result explicit_dry_source_override 0
    return $?
  fi
  if ! git -C "$repo_path" diff --quiet --; then
    echo "[ERROR] DayOA tracked source is modified during $phase; controller mutation is forbidden."
    git -C "$repo_path" diff --name-only --
    record_checkout_result tracked_source_modified 25 "$(git -C "$repo_path" diff --name-only --)"
    return $?
  fi
  if ! git -C "$repo_path" diff --cached --quiet --; then
    echo "[ERROR] DayOA staged source is modified during $phase; controller mutation is forbidden."
    git -C "$repo_path" diff --cached --name-only --
    record_checkout_result staged_source_modified 25 "$(git -C "$repo_path" diff --cached --name-only --)"
    return $?
  fi
  if ! unexpected_paths="$(git -C "$repo_path" ls-files --others --exclude-standard)"; then
    echo "[ERROR] Cannot inventory DayOA untracked paths during $phase."
    record_checkout_result untracked_inventory_failed 25 "$repo_path"
    return $?
  fi
  disallowed_paths=""
  while IFS= read -r runtime_path; do
    [[ -z "$runtime_path" ]] && continue
    if ! is_allowed_catalog_runtime_path "$runtime_path"; then
      disallowed_paths+="$runtime_path"$'\\n'
    else
      allowed_runtime_paths+="$runtime_path"$'\\n'
    fi
  done <<< "$unexpected_paths"
  if [[ -n "$disallowed_paths" ]]; then
    echo "[ERROR] DayOA checkout has untracked nonignored entries during $phase; generated source is forbidden."
    printf '%s' "$disallowed_paths"
    record_checkout_result untracked_source_paths 25 "$disallowed_paths"
    return $?
  fi
  echo "[INFO] Verified immutable pinned DayOA checkout during $phase: $actual_commit"
  record_checkout_result immutable_source_verified 0
}}

ensure_dayoa_shortcuts() {{
  if [[ -f "bin/day_activate" ]]; then
    day-activate() {{
      source bin/day_activate "$@"
    }}
    dy-a() {{
      source bin/day_activate "$@"
    }}
  fi
  if [[ -x "bin/day_run" || -f "bin/day_run" ]]; then
    day-run() {{
      bin/day_run "$@"
    }}
    dy-r() {{
      bin/day_run "$@"
    }}
  fi
}}

apply_cost_context() {{
  export DYEC_CLUSTER_BUDGET_NAME="$CLUSTER_BUDGET_VALUE"
  export DYEC_COST_CENTER_NAME="$COST_CENTER_VALUE"
  export DYEC_COST_CONTEXT_SHA256="$COST_CONTEXT_SHA256"
  unset PROJECT DAY_PROJECT DAYLILY_COST_CENTER TOTAL_BUDGET USED_BUDGET PERCENT_USED || true
}}

apply_budget_overrides() {{
  if [[ -n "$DAY_PASS_ON_BUDGET_EXCEEDED_VALUE" ]]; then
    export DAY_PASS_ON_BUDGET_EXCEEDED="$DAY_PASS_ON_BUDGET_EXCEEDED_VALUE"
  fi
}}

run_dy_command() {{
  local command="$1"
  local dyoainit_source_needed=false
  if [[ "$command" == source\\ dyoainit\\;* ]]; then
    dyoainit_source_needed=true
    command="${{command#source dyoainit;}}"
  elif [[ "$command" == .\\ dyoainit\\;* ]]; then
    dyoainit_source_needed=true
    command="${{command#. dyoainit;}}"
  fi
  command="${{command#"${{command%%[![:space:]]*}}"}}"
  if [[ "$dyoainit_source_needed" == "true" ]]; then
    set +u
    set --
    apply_budget_overrides
    source dyoainit "${{dyoa_args[@]}}"
    local source_status=$?
    set +u
    if [[ "$source_status" != "0" ]]; then
      return "$source_status"
    fi
    ensure_dayoa_shortcuts
    apply_cost_context
    apply_budget_overrides
  fi
  set +u
  eval "$command"
  local command_status=$?
  set +u
  return "$command_status"
}}

declare -a dyoa_args=()
dyoa_args+=(--cluster-budget-name "$CLUSTER_BUDGET_VALUE")
dyoa_args+=(--cost-center "$COST_CENTER_VALUE")
if [[ "$SKIP_CLUSTER_BUDGET_CHECK" == "true" ]]; then
  dyoa_args+=(--skip-cluster-budget-check)
else
  dyoa_args+=(--strict-cluster-budget-check)
fi
apply_cost_context
apply_budget_overrides
if [[ "$DEFAULT_ACTIVATION" == "true" ]]; then
  set +e
  set +u
  source dyoainit "${{dyoa_args[@]}}"
  init_status=$?
  set +u
  if [[ "$init_status" != "0" ]]; then
    echo "[ERROR] dyoainit failed with status $init_status"
    exit "$init_status"
  fi
  ensure_dayoa_shortcuts
  apply_cost_context
  apply_budget_overrides
  set +e
  set +u
  dy-a {shlex.quote(args.day_profile)} {shlex.quote(args.genome)}
  activate_status=$?
  set +u
  if [[ "$activate_status" != "0" ]]; then
    echo "[ERROR] dy-a failed with status $activate_status"
    exit "$activate_status"
  fi
fi
if [[ "$INPUT_STAGING_MODE" == "true" || {"true" if freeze_reused_graph_inputs else "false"} == "true" ]]; then
  materialization_source_commit="$(git rev-parse HEAD)"
  python -m daylily_omics_analysis.cli inputs freeze \
    --inputs-json config/controller_analysis_units_inputs.json \
    --profile {shlex.quote(args.day_profile)} --biome AWSPC \
    --genome-build {shlex.quote(args.genome)} \
    --source-version "$DAYOA_GIT_REF" --source-commit "$materialization_source_commit" \
    --in-place
  materialization_status=$?
  if [[ "$materialization_status" != "0" ]]; then
    exit "$materialization_status"
  fi
fi
if ! verify_pinned_dayoa_checkout "before workflow dispatch"; then
  exit 25
fi
if [[ "$DRY_PROOF_MODE" == "true" ]]; then
  if ! "$DYEC_CONTROLLER_PYTHON" -m daylily_ec.workflow_continuation freeze \
    --repo-path "$repo_path" --request-json "$CONTINUATION_REQUEST" \
    --attempt-id "$STATUS_ATTEMPT_ID"; then
    exit 28
  fi
elif [[ "$CONTINUATION_MODE" == "true" ]]; then
  if ! "$DYEC_CONTROLLER_PYTHON" -m daylily_ec.workflow_continuation accept \
    --repo-path "$repo_path" --request-json "$CONTINUATION_REQUEST" \
    --attempt-id "$STATUS_ATTEMPT_ID" --controller-target "$CONTROLLER_TARGET_FILE"; then
    exit 28
  fi
fi

	controller_dag_baseline="$DAYLILY_RUN_DIR/controller-dag-baseline.txt"
	controller_dag_stop="$DAYLILY_RUN_DIR/controller-dag-monitor.stop"
	controller_dag_error="$DAYLILY_RUN_DIR/controller-dag-error.txt"
	controller_dag_source="$DAYLILY_RUN_DIR/controller-dag-source.txt"
	controller_dag_candidate="$repo_path/dags/dag.png"
	rm -f "$controller_dag_stop" "$controller_dag_error" "$controller_dag_source"
	if [[ -f "$controller_dag_candidate" ]]; then
	  stat -c '%y:%s' "$controller_dag_candidate" > "$controller_dag_baseline"
	else
	  : > "$controller_dag_baseline"
	fi

	sync_controller_dag() {{
	  local baseline=""
	  local current=""
	  local allow_empty="${{1:-false}}"
	  if [[ -f "$CONTROLLER_DAG_PATH" ]]; then
	    return 0
	  fi
	  if [[ ! -f "$controller_dag_candidate" ]]; then
	    return 1
	  fi
	  # While dy-r runs, its initial empty placeholder is not a finished render.
	  # After it returns, retain an empty placeholder as explicitly nonfatal.
	  if [[ "$allow_empty" != "true" && ! -s "$controller_dag_candidate" ]]; then
	    return 1
	  fi
	  current="$(stat -c '%y:%s' "$controller_dag_candidate")"
	  if [[ -s "$controller_dag_baseline" ]]; then
	    baseline="$(<"$controller_dag_baseline")"
	  fi
	  if [[ -n "$baseline" && "$current" == "$baseline" ]]; then
	    return 1
	  fi
	  cp --no-clobber -- "$controller_dag_candidate" "$CONTROLLER_DAG_PATH"
	  if [[ ! -f "$CONTROLLER_DAG_PATH" ]]; then
	    printf 'failed to create stable DAG copy from %s\n' "$controller_dag_candidate" \
	      > "$controller_dag_error"
	    return 2
	  fi
	  printf '%s\n' "$controller_dag_candidate" > "$controller_dag_source"
	  return 0
	}}

	monitor_controller_dag() {{
	  # Housekeeping exits through its stop marker, reaping its foreground child.
	  # Do not let controller Ctrl-C terminate this shell while leaving that child.
	  trap '' INT
	  while [[ ! -e "$controller_dag_stop" ]]; do
	    if sync_controller_dag; then
	      return 0
	    fi
	    if [[ -s "$controller_dag_error" ]]; then
	      return 2
	    fi
	    sleep 1
	  done
	  return 0
	}}

	monitor_controller_dag &
	controller_dag_monitor_pid=$!
{attempt_transcript_capture_shell()}
{post_workflow_integrity_shell()}
	status_log_status=0
	if [[ "$transcript_sealed" == "true" ]]; then
	  status_v2 record-snakemake-log \
	    --log-path "${{transcript_partial%.partial}}.log" \
	    --log-attribution "complete immutable dy-r attempt transcript" || status_log_status=$?
	else
	  status_v2 record-snakemake-log \
	    --log-attribution "unavailable: no complete attempt transcript" || status_log_status=$?
	fi
	if [[ "$status_log_status" -ne 0 ]]; then
	  echo "[ERROR] Failed to persist Snakemake log attribution in clone-resident status."
	  [[ "$workflow_status" -ne 0 ]] || workflow_status=25
	fi
	set +e
	cleanup_controller_helpers "$workflow_status"
	sync_controller_dag true
	controller_dag_sync_status=$?
	if [[ "$controller_dag_monitor_status" -eq 2 || "$controller_dag_sync_status" -eq 2 ]]; then
	  echo "[ERROR] Controller DAG evidence was ambiguous or could not be copied"
	  [[ "$workflow_status" -ne 0 ]] || workflow_status=24
	elif [[ "$DY_COMMAND" == *"--produce-dag true"* && ! -f "$CONTROLLER_DAG_PATH" ]]; then
	  echo "[ERROR] DY_COMMAND requested a DAG but no exact new DAG PNG was produced"
	  [[ "$workflow_status" -ne 0 ]] || workflow_status=24
	elif [[ "$DY_COMMAND" == *"--produce-dag true"* && ! -s "$CONTROLLER_DAG_PATH" ]]; then
	  echo "[WARNING] DAG rendering unavailable; retained empty PNG placeholder. Workflow status is unchanged."
	fi
export DAYLILY_STATUS_FINALIZED=1
if ! status_v2 finish-controller --exit-code "$workflow_status"; then
  echo "[ERROR] Failed to finalize clone-resident controller status (rc=$workflow_status)."
  [[ "$workflow_status" -ne 0 ]] || workflow_status=25
fi
publish_controller_helper_cleanup "$workflow_status"
if [[ "$DRY_PROOF_MODE" == "true" && "$controller_helper_cleanup_failed" == "0" ]]; then
  if ! "$DYEC_CONTROLLER_PYTHON" -m daylily_ec.workflow_continuation finish-dry \
    --repo-path "$repo_path" --request-json "$CONTINUATION_REQUEST" \
    --attempt-id "$STATUS_ATTEMPT_ID" --controller-target "$CONTROLLER_TARGET_FILE"; then
    echo "[ERROR] Native dry-proof unavailable; actual workflow return codes are preserved."
  fi
elif [[ "$DRY_PROOF_MODE" == "true" ]]; then
  echo "[ERROR] Native dry-proof withheld: controller helper cleanup incomplete."
fi
{before_release}
if [[ "$controller_helper_cleanup_failed" == "0" ]]; then
  if [[ "{str(release_after_live).lower()}" == "true" && "$STATUS_MODE" == "live" && "$workflow_status" == "0" && "$analysis_lock_acquired" == "1" ]]; then
    if ! dyec --json workflow release-cache --analysis-root "$clone_root" --attempt-id "$STATUS_ATTEMPT_ID"; then
      echo "[ERROR] Results cache release failed for $clone_root attempt $STATUS_ATTEMPT_ID; live workflow rc=0."
    fi
  fi
  release_analysis_lock_on_exit "$workflow_status"
  analysis_lock_acquired=0
fi
{after_unlock}
if [[ ! -d "$clone_root" ]]; then
  exit "$workflow_status"
fi
exec bash -il
"""

    payload_s3_uri = ""
    if args.payload_staging_s3_uri:
        payload_s3_uri = stage_workflow_launch_payload(
            pipeline_script=pipeline_script,
            args=args,
            cluster_name=cluster_name,
            analysis_id=analysis_id,
            inputs_json_content=inputs_json_content,
            inputs_receipt=inputs_receipt,
        )

    if payload_s3_uri:
        work_script_materialization = f"""
payload_archive="$run_dir/workflow-launch-payload.tgz"
payload_dir="$run_dir/payload"
mkdir -p "$payload_dir"
aws s3 cp {shlex.quote(payload_s3_uri)} "$payload_archive" --region {shlex.quote(region)}
tar -xzf "$payload_archive" -C "$payload_dir"
work_script="$payload_dir/dyec-controller-launch.sh"
if [[ ! -s "$work_script" ]]; then
  echo "__DAYLILY_ERROR__=missing_payload_work_script"
  exit 8
fi
chmod 0700 "$work_script"
echo "__DAYLILY_PAYLOAD_S3_URI__={payload_s3_uri}"
"""
    else:
        work_script_materialization = f"""
work_script="$run_dir/dyec-controller-launch.sh"
cat <<'PAYLOAD' > "$work_script"
{pipeline_script}
PAYLOAD
chmod 0700 "$work_script"
"""

    tmux_script = f"""
set +e +u
SESSION_NAME={shlex.quote(args.session_name)}
ANALYSIS_ID={shlex.quote(analysis_id)}
EXECUTING_ENTITY={shlex.quote(executing_entity)}
REPO_KEY={shlex.quote(args.repository)}
REPLACE_EXISTING_ANALYSIS_DIR={replace_existing_analysis_dir}
REUSE_EXISTING_ANALYSIS_DIR={reuse_existing_analysis_dir}
DYEC_CONTROLLER_PYTHON="$HOME/miniconda3/envs/DAY-EC/bin/python"
workspace_parent=$("$DYEC_CONTROLLER_PYTHON" - "$EXECUTING_ENTITY" {shlex.quote(json.dumps(binding))} <<'PYCONFIG'
import json
import sys
from pathlib import Path
import yaml

config = yaml.safe_load((Path.home() / ".config/daylily/daylily_cli_global.yaml").read_text())["daylily"]
expected = json.loads(sys.argv[2])
if expected is not None:
    from daylily_ec.results_binding import headnode_binding_for_config
    if headnode_binding_for_config(config) != expected:
        raise SystemExit("Cluster and headnode results bindings disagree.")
    print(expected["fsx_path"].rstrip("/"))
else:
    if config.get("analysis_results_storage") or Path("/etc/daylily/analysis-results-binding.json").exists():
        raise SystemExit("Legacy cluster identity conflicts with headnode results configuration.")
    root = Path(config["analysis_root"])
    if not root.is_absolute():
        raise SystemExit("Configured analysis root must be absolute.")
    print(root / sys.argv[1])
PYCONFIG
) || exit 8
repo_relative=$("$DYEC_CONTROLLER_PYTHON" - <<'PYREPOS'
from pathlib import Path
import yaml

catalog = yaml.safe_load((Path.home() / ".config/daylily/daylily_pipeline_command_catalog.yaml").read_text())
relative = catalog["repositories"][{repository_literal}]["relative_path"]
if not isinstance(relative, str) or not relative or Path(relative).name != relative or relative in (".", ".."):
    raise SystemExit("Invalid configured repository-relative clone directory.")
print(relative)
PYREPOS
) || exit 8
REMOTE_USER={shlex.quote(remote_user)}
run_dir="/home/$REMOTE_USER/daylily-runs/$SESSION_NAME"
clone_root="$workspace_parent/$ANALYSIS_ID"
repo_path="$clone_root/$repo_relative"
work_script="$run_dir/dyec-controller-launch.sh"
tmux_entrypoint="$run_dir/dyec-controller-entrypoint.sh"
tmux_log="$run_dir/tmux.log"
bootstrap_log="$run_dir/tmux-bootstrap.log"
status_file="$repo_path/status.json"
controller_target_file="$run_dir/controller_target.json"
controller_log_path="$repo_path/.dyec/controller.log"
controller_dag_path="$repo_path/.dyec/controller-dag.png"
CONTINUATION_MODE={continuation_mode}
CONTINUATION_REQUEST={continuation_request_literal}
DYEC_CONTROLLER_PYTHON="$HOME/miniconda3/envs/DAY-EC/bin/python"
if [[ "$CONTINUATION_MODE" == "true" ]]; then
  continuation_claim_output="$("$DYEC_CONTROLLER_PYTHON" -m daylily_ec.workflow_continuation claim \
    --repo-path "$repo_path" --request-json "$CONTINUATION_REQUEST")"
  continuation_claim_rc=$?
  if [[ "$continuation_claim_rc" != "0" ]]; then
    exit "$continuation_claim_rc"
  fi
  if [[ "$continuation_claim_output" != "__DYEC_CONTINUATION_CLAIM__=NEW" ]]; then
    printf '%s\\n' "$continuation_claim_output"
    exit 0
  fi
fi
mkdir -p "$run_dir"
: >"$tmux_log"
export DAYLILY_RUN_DIR="$run_dir"
export DAYLILY_REPO_PATH="$repo_path"
export DAYLILY_TMUX_LOG="$tmux_log"
tmux_session_name="${{SESSION_NAME//[^A-Za-z0-9_-]/_}}"
if [[ -z "$tmux_session_name" ]]; then
  echo "__DAYLILY_ERROR__=invalid_tmux_session_name"
  exit 8
fi
if tmux has-session -t "=$tmux_session_name" 2>/dev/null; then
  echo "__DAYLILY_ERROR__=session_exists"
  exit 8
fi
is_visit_only_analysis_root() {{
  local candidate="$1"
  local entry=""
  local relative=""
  local visit_count=0
  if [[ ! -d "$candidate" || -L "$candidate" ]]; then
    return 1
  fi
  if [[ ! -d "$candidate/.dayoa_agent" || -L "$candidate/.dayoa_agent" ]]; then
    return 1
  fi
  if [[ ! -f "$candidate/.dayoa_agent/owner.json" || -L "$candidate/.dayoa_agent/owner.json" ]]; then
    return 1
  fi
  if [[ ! -d "$candidate/.dayoa_agent/visits" || -L "$candidate/.dayoa_agent/visits" ]]; then
    return 1
  fi
  while IFS= read -r -d '' entry; do
    if [[ -L "$entry" ]]; then
      return 1
    fi
    relative="${{entry#"$candidate/"}}"
    case "$relative" in
      .dayoa_agent|.dayoa_agent/owner.json|.dayoa_agent/visits)
        ;;
      .dayoa_agent/visits/*.jsonl)
        if [[ ! -f "$entry" ]]; then
          return 1
        fi
        visit_count=$((visit_count + 1))
        ;;
      *)
        return 1
        ;;
    esac
  done < <(find "$candidate" -mindepth 1 -print0)
  [[ "$visit_count" -gt 0 ]]
}}
if [[ -e "$clone_root" ]]; then
  if [[ "$REUSE_EXISTING_ANALYSIS_DIR" == "true" ]]; then
    if [[ ! -d "$clone_root" || ! -d "$repo_path" ]]; then
      echo "__DAYLILY_ERROR__=existing_analysis_dir_invalid"
      exit 8
    fi
  elif is_visit_only_analysis_root "$clone_root"; then
    echo "__DAYLILY_VISIT_ONLY_ANALYSIS_ROOT__=$clone_root"
  elif [[ "$REPLACE_EXISTING_ANALYSIS_DIR" != "true" ]]; then
    echo "__DAYLILY_ERROR__=analysis_dir_exists"
    exit 8
  elif [[ -z "$workspace_parent" || -z "$EXECUTING_ENTITY" || -z "$ANALYSIS_ID" ]]; then
    echo "__DAYLILY_ERROR__=unsafe_replace_existing_analysis_dir"
    exit 8
  elif [[ "$clone_root" != "$workspace_parent/$ANALYSIS_ID" || "$clone_root" == "/" ]]; then
    echo "__DAYLILY_ERROR__=unsafe_replace_existing_analysis_dir"
    exit 8
  else
    rm -rf -- "$clone_root"
    echo "__DAYLILY_REPLACED_ANALYSIS_DIR__=$clone_root"
  fi
elif [[ "$REUSE_EXISTING_ANALYSIS_DIR" == "true" ]]; then
  echo "__DAYLILY_ERROR__=existing_analysis_dir_missing"
  exit 8
fi
{work_script_materialization}
{{
  printf '%s\n' '#!/usr/bin/env bash' 'set +e +u'
  printf 'export DAYLILY_RUN_DIR=%q\n' "$run_dir"
  printf 'export DAYLILY_REPO_PATH=%q\n' "$repo_path"
  printf 'export DAYLILY_TMUX_LOG=%q\n' "$tmux_log"
  printf 'export DAYLILY_TMUX_SESSION=%q\n' "$tmux_session_name"
  printf 'export DAYLILY_CONTROLLER_TARGET_FILE=%q\n' "$controller_target_file"
  printf 'export DAYLILY_CONTROLLER_LOG_PATH=%q\n' "$controller_log_path"
  printf 'export DAYLILY_CONTROLLER_DAG_PATH=%q\n' "$controller_dag_path"
  printf 'export DAYLILY_WORK_SCRIPT=%q\n' "$work_script"
  printf '%s\n' \
    'export DAYLILY_TMUX_LOGIN_INTERACTIVE_FLAGS="$-"' \
    'for f in ~/.bash_profile ~/.bash_login ~/.profile; do' \
    '  if [[ -f "$f" ]]; then' \
    '    source "$f" || true' \
    '    break' \
    '  fi' \
    'done' \
    'if [[ -f ~/.bashrc ]]; then' \
    '  source ~/.bashrc || true' \
    'fi' \
    'set +e +u' \
    'DAYLILY_CONTROLLER_STARTUP_JITTER_SECONDS=$((RANDOM % 11))' \
    'echo "[DYEC] randomized ${{DAYLILY_CONTROLLER_STARTUP_JITTER_SECONDS}}-second controller startup delay before shared-runtime bootstrap" | tee -a "$DAYLILY_TMUX_LOG"' \
    'sleep "$DAYLILY_CONTROLLER_STARTUP_JITTER_SECONDS"' \
    'set +e' \
    'bash "$DAYLILY_WORK_SCRIPT" >>"$DAYLILY_TMUX_LOG" 2>&1' \
    'DAYLILY_WORK_SCRIPT_RC=$?' \
    'echo "[DYEC] controller script exited rc=$DAYLILY_WORK_SCRIPT_RC; preserving tmux shell for inspection" | tee -a "$DAYLILY_TMUX_LOG"' \
    'export DAYLILY_LAST_CONTROLLER_RC="$DAYLILY_WORK_SCRIPT_RC"' \
    'exec bash --login --interactive'
}} >"$tmux_entrypoint"
chmod 0700 "$tmux_entrypoint"
tmux new-session -d -s "$tmux_session_name" >"$bootstrap_log" 2>&1
tmux_start_rc=$?
if [[ "$tmux_start_rc" != "0" ]]; then
  echo "__DAYLILY_ERROR__=tmux_start_failed"
  sed -n '1,200p' "$bootstrap_log" || true
  exit "$tmux_start_rc"
fi
tmux_pane_target="$tmux_session_name:0.0"
tmux_pane_ready=false
for _dyec_tmux_wait in $(seq 1 60); do
  if tmux list-panes -t "$tmux_session_name:0" >/dev/null 2>>"$bootstrap_log"; then
    tmux_pane_ready=true
    break
  fi
  sleep 1
done
if [[ "$tmux_pane_ready" != "true" ]]; then
  echo "__DAYLILY_ERROR__=tmux_pane_start_timeout"
  sed -n '1,200p' "$bootstrap_log" || true
  exit 9
fi
tmux_command="source $(printf '%q' "$tmux_entrypoint")"
tmux send-keys -t "$tmux_pane_target" "$tmux_command" C-m >>"$bootstrap_log" 2>&1
tmux_send_rc=$?
if [[ "$tmux_send_rc" != "0" ]]; then
  echo "__DAYLILY_ERROR__=tmux_send_failed"
  sed -n '1,200p' "$bootstrap_log" || true
  exit "$tmux_send_rc"
fi

emit_controller_target() {{
  if [[ ! -s "$controller_target_file" ]]; then
    echo "__DAYLILY_ERROR__=controller_target_missing"
    return 1
  fi
  python3 - "$controller_target_file" <<'PYTARGET'
import json
import sys
from pathlib import Path

payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
print("__DYEC_CONTROLLER_TARGET__=" + json.dumps(payload, separators=(",", ":")))
PYTARGET
}}

# Cloning and controller initialization precede the target receipt. Allow the
# existing transport window instead of declaring failure after only one minute.
SESSION_START_DEADLINE=$((SECONDS + {WORKFLOW_LAUNCH_TRANSPORT_TIMEOUT_SECONDS} - 60))
session_ready=false
quick_status=""
while true; do
  continuation_ready=true
  if [[ "$CONTINUATION_MODE" == "true" && ! -s "$clone_root/.dyec/workflow-continuations/{args.continuation_id or ''}/receipt.json" ]]; then
    continuation_ready=false
  fi
  if tmux has-session -t "=$tmux_session_name" 2>/dev/null && [[ -s "$controller_target_file" && "$continuation_ready" == "true" ]]; then
    session_ready=true
    break
  fi
  if [[ -f "$status_file" ]]; then
    if quick_status="$(python3 - "$status_file" "$controller_target_file" <<'PYQUICK'
import json
import sys
from pathlib import Path

payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
target = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
attempt_id = target.get("status_attempt_id")
attempt = next(
    (item for item in payload.get("attempts", []) if item.get("attempt_id") == attempt_id),
    None,
)
controller = attempt.get("controller") if isinstance(attempt, dict) else None
exit_code = controller.get("exit_code") if isinstance(controller, dict) else None
if isinstance(exit_code, bool) or not isinstance(exit_code, int):
    raise SystemExit(1)
print(f"controller_exit_code={{exit_code}}")
PYQUICK
)"; then
      break
    fi
  fi
  if (( SECONDS >= SESSION_START_DEADLINE )); then
    break
  fi
  sleep 1
done
if [[ "$session_ready" != "true" ]]; then
  if [[ "$CONTINUATION_MODE" == "true" ]]; then
    "$DYEC_CONTROLLER_PYTHON" -m daylily_ec.workflow_continuation emit \
      --repo-path "$repo_path" --request-json "$CONTINUATION_REQUEST"
    exit $?
  fi
  if [[ -n "$quick_status" ]]; then
    echo "__DAYLILY_COMPLETED_QUICKLY__=$quick_status"
    echo "__DAYLILY_SESSION__=$SESSION_NAME"
    echo "__DAYLILY_TMUX_SESSION__=$tmux_session_name"
    echo "__DAYLILY_RUN_DIR__=$run_dir"
    echo "__DAYLILY_REPO_PATH__=$repo_path"
    printf '%s\n' {shlex.quote(f"__DAYLILY_DY_COMMAND__={dy_command}")}
    printf '%s\n' {shlex.quote(f"__DYEC_COST_CONTEXT__={cost_context_marker}")}
    printf '%s\n' {target_identity_marker}
    emit_controller_target
    exit 0
  fi
  if [[ -s "$bootstrap_log" ]]; then
    cat "$bootstrap_log" >&2
  fi
  if [[ -s "$tmux_log" ]]; then
    tail -n 80 "$tmux_log" >&2
  fi
  echo "__DAYLILY_ERROR__=session_start_timeout"
  exit 8
fi
if [[ "$CONTINUATION_MODE" == "true" ]]; then
  "$DYEC_CONTROLLER_PYTHON" -m daylily_ec.workflow_continuation emit \
    --repo-path "$repo_path" --request-json "$CONTINUATION_REQUEST"
  exit $?
fi
echo "__DAYLILY_SESSION__=$SESSION_NAME"
echo "__DAYLILY_TMUX_SESSION__=$tmux_session_name"
echo "__DAYLILY_RUN_DIR__=$run_dir"
echo "__DAYLILY_REPO_PATH__=$repo_path"
printf '%s\n' {shlex.quote(f"__DAYLILY_DY_COMMAND__={dy_command}")}
printf '%s\n' {shlex.quote(f"__DYEC_COST_CONTEXT__={cost_context_marker}")}
printf '%s\n' {target_identity_marker}
emit_controller_target
"""

    result = run_shell(
        target.instance_id,
        region,
        tmux_script,
        profile=args.profile,
        as_user=remote_user,
        timeout=WORKFLOW_LAUNCH_TRANSPORT_TIMEOUT_SECONDS,
        comment="Launch daylily workflow tmux session",
    )
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, file=sys.stderr, end="")

    launch_info = parse_workflow_launch(result.stdout)
    if is_continuation:
        print(f"Native continuation target: tmux session '{launch_info.session_name}'.")
    else:
        print(f"Tmux session '{launch_info.session_name}' created on the head node.")
    print(f"Run state directory: {launch_info.run_dir}")
    print(f"Workflow repo path: {launch_info.repo_path}")
    print(f"Effective dy-r command: {launch_info.dy_command}")
    print(f"Cluster budget: {cost_context.cluster_budget}")
    print(f"Slurm cost center: {cost_context.cost_center}")
    print(f"Cost context SHA-256: {cost_context.context_sha256}")
    print(
        "Controller target: " + json.dumps(launch_info.controller_target.to_dict(), sort_keys=True)
    )
    print(
        "Reconnect with: daylily-ssh-into-headnode --profile {profile} --region {region} --cluster {cluster}".format(
            profile=args.profile,
            region=region,
            cluster=cluster_name,
        )
    )
    print(f"Then run: tmux attach -t {launch_info.session_name}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    try:
        raise SystemExit(main())
    except CommandError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
