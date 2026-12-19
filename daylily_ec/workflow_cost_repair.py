"""Explicit cost-artifact repair for an inactive, never-submitted native attempt.

The pinned checkout, inputs, status, transcripts and old proofs are unchanged.
All repair history is outside the DayOA checkout. A new native dry is required.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import uuid

from daylily_ec import analysis_lock
from daylily_ec.cost_context import parse_cost_context, resolve_cost_context
from daylily_ec.execution_status import attempt_exit_codes
from daylily_ec.workflow_continuation import (
    ANSI_RE, SUBMITTED_RE, ContinuationError, _paths, _read, _selected,
    _signed, _verify, _write_new, checked_sha, checked_uuid, digest, now, validated_transcript,
)
from daylily_ec.workflow_reconciliation import _quiescence, _target

SCHEMA = "dyec.workflow.cost_context_repair.v1"
MARKER = "__DYEC_COST_CONTEXT_REPAIR__="


def terminal_basis(repo: Path, attempt_id: str) -> dict:
    status, attempt = _selected(repo, checked_uuid(attempt_id))
    codes = attempt_exit_codes(attempt)
    supported = ((attempt["mode"] == "dry_run" and attempt["state"] == "succeeded"
                  and all(code == 0 for code in codes.values()))
                 or (attempt["mode"] == "live" and attempt["state"] == "failed"
                     and all(type(code) is int and code > 0 for code in codes.values())))
    if (not supported or status["attempts"][-1] != attempt
            or any(row["state"] == "running" for row in status["attempts"])):
        raise ContinuationError("cost_repair_requires_latest_terminal_dry_success_or_live_failure")
    target = _target(repo, attempt)
    transcript, content = validated_transcript(repo, attempt)
    for raw in content.decode("utf-8").splitlines():
        line = ANSI_RE.sub("", raw).strip()
        if SUBMITTED_RE.fullmatch(line) or re.search(r"\bSubmitted\s+(?:\w+\s+)?job\b", line):
            raise ContinuationError("cost_repair_requires_zero_submitted_jobs")
    return {"attempt_id": attempt_id, "attempt_sha256": digest(attempt),
            "terminal_exit_codes": codes, "mode": attempt["mode"],
            "controller_target": target, "submitted_jobs": 0,
            "transcript_receipt_sha256": transcript["receipt_sha256"]}


def _preserve_bytes(path: Path, content: bytes) -> None:
    with path.open("xb") as handle:
        os.chmod(path, 0o600)
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())


def repair(repo: Path, *, cluster: str, cluster_budget_name: str, cost_center: str,
           attempt_id: str, expected_context_sha256: str, requested_by: str,
           reason: str, existing_center: dict, producer: dict) -> dict:
    repo = repo.expanduser().absolute()
    root = _paths(repo)
    checked_sha(expected_context_sha256)
    checked_uuid(attempt_id)
    if (not requested_by.strip() or requested_by != requested_by.strip()
            or not reason.strip() or len(reason) > 2000):
        raise ContinuationError("cost_repair_attribution_and_reason_required")
    after = resolve_cost_context(cluster=cluster, cluster_budget_name=cluster_budget_name,
                                 cost_center=cost_center).to_dict()
    if (existing_center.get("cost_center") != cost_center
            or existing_center.get("status") != "active"):
        raise ContinuationError("cost_repair_requires_explicit_existing_active_center")
    request = {"repo_path": str(repo), "cluster": cluster,
               "attempt_id": attempt_id, "expected_context_sha256": expected_context_sha256,
               "after": after, "requested_by": requested_by, "reason": reason}
    key = digest(request)
    directory = root / ".dyec" / "cost-context-repairs" / key
    completed = directory / "completed.json"
    if completed.exists():
        receipt = _verify(_read(completed), SCHEMA)
        if receipt.get("request") != request or receipt.get("status") != "REPAIRED":
            raise ContinuationError("cost_repair_existing_receipt_identity_mismatch")
        return {**receipt, "already_applied": True}
    if analysis_lock.read_active_lock(root):
        raise ContinuationError("cost_repair_existing_write_lock_no_takeover")
    prior_agent = os.environ.get("DAYOA_AGENT_ID")
    os.environ["DAYOA_AGENT_ID"] = "dyec-cost-context-repair:" + str(uuid.uuid4())
    owner = None
    try:
        owner = analysis_lock.acquire_lock(root, operation="write", intent=reason,
            human_requestor=requested_by, command_summary="dyec workflow repair-cost-context")
        basis = terminal_basis(repo, attempt_id)
        # This is the existing exact-root inactivity gate, not a cluster-wide hold.
        quiescence = _quiescence(repo, _selected(repo, attempt_id)[1])
        context_path = repo / ".dyec" / "cost-context.json"
        observed = _read(context_path)
        before_context = parse_cost_context(observed)
        prepared_path = directory / "prepared.json"
        resumed = prepared_path.exists()
        if resumed:
            prepared = _verify(_read(prepared_path), SCHEMA)
            if prepared.get("request") != request or prepared.get("terminal_basis") != basis:
                raise ContinuationError("cost_repair_prepared_identity_changed")
            if observed not in (prepared["before"], after):
                raise ContinuationError("cost_repair_uncertain_outcome_context_changed")
        else:
            if (before_context.cluster != cluster or before_context.cluster_budget != cluster_budget_name
                    or before_context.context_sha256 != expected_context_sha256
                    or observed == after):
                raise ContinuationError("cost_repair_exact_old_context_or_unchanged_budget_mismatch")
            # Existing receipt ancestry is checked by _read; history ancestry must
            # also remain regular and outside the pinned source checkout.
            for parent in (root / ".dyec", root / ".dyec" / "cost-context-repairs", directory):
                if parent.is_symlink():
                    raise ContinuationError("cost_repair_history_parent_symlink")
                parent.mkdir(mode=0o700, exist_ok=True)
            before_bytes = context_path.read_bytes()
            backup = directory / "before.json"
            if backup.exists():
                # A crash after the durable backup but before PREPARED changed
                # no context. Resume that same operation without rewriting it.
                if backup.is_symlink() or backup.read_bytes() != before_bytes:
                    raise ContinuationError("cost_repair_existing_before_snapshot_conflict")
            else:
                _preserve_bytes(backup, before_bytes)
            prepared = _signed({"schema_version": SCHEMA, "status": "PREPARED",
                "request": request, "analysis_root": str(root), "before": observed,
                "before_file_sha256": hashlib.sha256(before_bytes).hexdigest(),
                "terminal_basis": basis, "existing_center": existing_center,
                "producer": producer, "lock_owner": owner, "prepared_at": now()})
            _write_new(prepared_path, prepared)
        if observed != after:
            # Same filesystem, temporary outside DayOA: no untracked source file
            # is left in the checkout even if the process is interrupted.
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                                             prefix="after-", delete=False) as handle:
                temporary = Path(handle.name)
                try:
                    os.chmod(temporary, 0o600)
                    handle.write(json.dumps(after, indent=2, sort_keys=True) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                    os.replace(temporary, context_path)
                    descriptor = os.open(context_path.parent, os.O_RDONLY)
                    try:
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
                finally:
                    temporary.unlink(missing_ok=True)
        receipt = _signed({"schema_version": SCHEMA, "ok": True, "status": "REPAIRED",
            "request": request, "analysis_root": str(root), "before": prepared["before"],
            "after": after, "before_path": str(directory / "before.json"),
            "prepared_receipt_path": str(prepared_path), "receipt_path": str(completed),
            "terminal_basis": basis, "quiescence": quiescence, "existing_center": existing_center,
            "producer": producer, "completed_at": now(), "resumed_prepared_operation": resumed,
            "dayoa_source_inputs_and_status_modified": False, "old_proofs_modified": False,
            "fresh_normal_dry_required": True, "new_continuation_required": True,
            "registry_or_budget_modified": False})
        _write_new(completed, receipt)
        return receipt
    finally:
        if owner is not None:
            analysis_lock.release_lock(root, human_requestor=requested_by,
                                       note="explicit cost-context repair ended")
        if prior_agent is None:
            os.environ.pop("DAYOA_AGENT_ID", None)
        else:
            os.environ["DAYOA_AGENT_ID"] = prior_agent


def build_remote_script(request: dict, *, remote_user: str) -> str:
    """Carry the released native implementation; no headnode package upgrade."""
    import base64
    import zlib
    from daylily_ec.headnode_control import _remote_python_script
    package = Path(__file__).parent
    names = ("aws.cost_centers", "cost_context", "analysis_lock", "execution_status",
             "workflow_continuation", "workflow_reconciliation", "workflow_cost_repair")
    sources = {"daylily_ec." + name: package.joinpath(*name.split(".")).with_suffix(".py").read_text()
               for name in names}
    encoded = base64.b64encode(zlib.compress(json.dumps(sources).encode())).decode()
    body = "import base64,json,sys,types,zlib\n"
    body += "for name in ('daylily_ec','daylily_ec.aws'):\n m=types.ModuleType(name);m.__path__=[];sys.modules[name]=m\n"
    body += f"sources=json.loads(zlib.decompress(base64.b64decode({encoded!r})))\n"
    body += "for name,source in sources.items():\n m=types.ModuleType(name);m.__file__='<released-native:'+name+'>';sys.modules[name]=m;parent,_,leaf=name.rpartition('.');setattr(sys.modules[parent],leaf,m);exec(compile(source,m.__file__,'exec'),m.__dict__)\n"
    body += f"request=json.loads({json.dumps(request)!r})\n"
    body += "from pathlib import Path\nfrom daylily_ec.workflow_cost_repair import repair,MARKER\n"
    body += "try:\n result=repair(Path(request.pop('repo_path')),**request)\nexcept Exception as exc:\n print(MARKER+json.dumps({'ok':False,'error':str(exc)}));raise\n"
    body += "print(MARKER+json.dumps(result,sort_keys=True))\n"
    return _remote_python_script(body, remote_user=remote_user)


def parse_remote_result(stdout: str) -> dict:
    rows = [line[len(MARKER):] for line in stdout.splitlines() if line.startswith(MARKER)]
    if len(rows) != 1:
        raise ContinuationError("cost_repair_native_result_missing_or_ambiguous")
    return json.loads(rows[0])
