"""Explicit abandonment of a failed, quiescent native attempt; history is immutable.

This is not a success receipt, process stop, status repair, or lock takeover.
Only subsequent native proof/continuation controls can authorize new work.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
from typing import Any

from daylily_ec.workflow_continuation import (
    ContinuationError, _attempt_dir, _paths, _read, _run, _scheduler, _selected,
    _signed, _verify, _write_new, checked_uuid, digest, now,
)
from daylily_ec.execution_status import attempt_exit_codes

SCHEMA = "dyec.workflow.attempt_reconciliation.v1"
OUTCOME = "abandoned_after_failure"


def _receipt_path(repo: Path, attempt_id: str) -> Path:
    return _attempt_dir(repo, checked_uuid(attempt_id)) / "reconciliation.json"


def _target(repo: Path, attempt: dict[str, Any]) -> dict[str, Any]:
    controller = attempt["controller"]
    session = controller.get("session_name")
    if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]+", session):
        raise ContinuationError("reconciliation_controller_session_invalid")
    target = _read(Path.home() / "daylily-runs" / session / "controller_target.json")
    if (target.get("status_attempt_id") != attempt["attempt_id"]
            or target.get("analysis_root") != str(repo.parent)
            or target.get("cwd") != str(repo)
            or target.get("controller_id") != session
            or target.get("pid") != controller.get("pid")):
        raise ContinuationError("reconciliation_original_controller_identity_mismatch")
    return target


def native_failure_evidence(repo: Path, attempt: dict[str, Any]) -> dict | None:
    """Use the original per-controller home receipt, never the shared root log."""
    target = _target(repo, attempt)
    path = Path.home() / "daylily-runs" / target["controller_id"] / "controller-helper-cleanup.json"
    if not path.exists():
        return None
    value = _read(path)
    if (value.get("schema_version") != "dyec.controller_helper_cleanup.v1"
            or value.get("analysis_root") != str(repo.parent)
            or value.get("status_attempt_id") != attempt["attempt_id"]
            or value.get("controller_pid") != target["pid"]
            or value.get("controller_session") != target["controller_id"]
            or value.get("run_dir") != str(path.parent)):
        raise ContinuationError("reconciliation_failure_receipt_attribution_mismatch")
    code = value.get("original_exit_code")
    if not isinstance(code, int) or isinstance(code, bool) or code < 0:
        raise ContinuationError("reconciliation_failure_receipt_exit_invalid")
    return {"path": str(path), "receipt": value}


def _quiescence(repo: Path, attempt: dict[str, Any]) -> dict[str, Any]:
    scheduler = _scheduler(repo)
    if not scheduler["available"] or not scheduler["complete"] or scheduler["job_ids"]:
        raise ContinuationError("reconciliation_exact_root_scheduler_not_idle")
    result = subprocess.run(["ps", "-eo", "pid=,ppid=,args="], capture_output=True,
                            text=True, check=True, timeout=20)
    if len(result.stdout.encode()) > 8 * 1024 * 1024:
        raise ContinuationError("reconciliation_process_inventory_exceeds_bound")
    processes = {}
    for line in result.stdout.splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) != 3 or not fields[0].isdigit() or not fields[1].isdigit():
            raise ContinuationError("reconciliation_process_inventory_unavailable")
        processes[int(fields[0])] = (int(fields[1]), fields[2])
    pid = attempt["controller"].get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        raise ContinuationError("reconciliation_original_controller_pid_invalid")
    # Native controllers leave their original login shell open after exit.
    # Only a childless idle login shell, or a missing PID, is quiescent.
    observed = processes.get(pid)
    if observed and observed[1] not in {"bash -il", "bash -i -l", "-bash"}:
        raise ContinuationError("reconciliation_original_controller_not_quiescent")
    if any(parent == pid for parent, _ in processes.values()):
        raise ContinuationError("reconciliation_original_controller_has_descendants")
    ancestors = set()
    current = os.getpid()
    while current in processes and current not in ancestors:
        ancestors.add(current)
        current = processes[current][0]
    worker = re.compile(r"(?:^|[ /])(?:dy-r|dy_run|day_run|snakemake)(?:\s|$)")
    for other_pid, (_, command) in processes.items():
        if other_pid in ancestors or not worker.search(command):
            continue
        try:
            cwd = Path(os.readlink(f"/proc/{other_pid}/cwd"))
        except FileNotFoundError:
            if not Path(f"/proc/{other_pid}").exists():
                continue
            raise ContinuationError("reconciliation_candidate_process_attribution_unknown")
        except OSError as exc:
            raise ContinuationError("reconciliation_candidate_process_attribution_unknown") from exc
        if cwd == repo.parent or repo.parent in cwd.parents or str(repo.parent) in command:
            raise ContinuationError("reconciliation_exact_root_worker_is_active")
    return {"observed_at": now(), "scheduler": scheduler,
            "original_controller_pid": pid, "pid_exists": observed is not None,
            "observed_command": observed[1] if observed else None,
            "controller_descendants": [], "exact_root_workers": [],
            "semantics": "quiescence proves absence of active work, never scientific success"}


def _basis(repo: Path, attempt_id: str, reason: str, references: list[str]) -> tuple[dict, dict]:
    _paths(repo)
    _, attempt = _selected(repo, checked_uuid(attempt_id))
    if (attempt["state"] != "running" or attempt.get("origin") != "dyec_controller"
            or attempt.get("mode") != "live"):
        raise ContinuationError("reconciliation_requires_exact_stale_native_live_attempt")
    if not reason.strip() or len(reason) > 2000 or not references or len(references) > 16:
        raise ContinuationError("reconciliation_failure_reason_and_evidence_references_required")
    if any(not item.strip() or len(item) > 4000 for item in references):
        raise ContinuationError("reconciliation_evidence_reference_invalid")
    codes = attempt_exit_codes(attempt)
    if codes["controller_exit_code"] == 0:
        raise ContinuationError("reconciliation_cannot_abandon_recorded_success")
    target = _target(repo, attempt)
    failure = native_failure_evidence(repo, attempt)
    if failure:
        native_exit = failure["receipt"]["original_exit_code"]
        if native_exit == 0:
            raise ContinuationError("reconciliation_cannot_abandon_native_recorded_success")
        if codes["controller_exit_code"] not in (None, native_exit):
            raise ContinuationError("reconciliation_native_failure_exit_conflict")
        codes["controller_exit_code"] = native_exit
    body = {"analysis_root": str(repo.parent), "repo_path": str(repo),
            "attempt_id": attempt_id, "original_attempt_sha256": digest(attempt),
            "original_controller_target": target,
            "dayoa_commit": _run(["git", "-C", str(repo), "rev-parse", "HEAD"]),
            "outcome": OUTCOME, "reported_failure_reason": reason,
            "native_failure_evidence": failure,
            "failure_evidence_references": references, "recorded_exit_codes": codes,
            "unknown_exit_codes_are_not_inferred": True}
    return body, _quiescence(repo, attempt)


def validate_receipt(repo: Path, attempt: dict[str, Any], *, observe: bool) -> dict[str, Any]:
    receipt = _verify(_read(_receipt_path(repo, attempt["attempt_id"])), SCHEMA)
    if (receipt.get("analysis_root") != str(repo.parent)
            or receipt.get("repo_path") != str(repo)
            or receipt.get("attempt_id") != attempt["attempt_id"]
            or receipt.get("original_attempt_sha256") != digest(attempt)
            or receipt.get("outcome") != OUTCOME
            or not receipt.get("approved_by")
            or receipt.get("original_controller_target") != _target(repo, attempt)
            or receipt.get("dayoa_commit") != _run(["git", "-C", str(repo), "rev-parse", "HEAD"])):
        raise ContinuationError("reconciliation_receipt_identity_changed")
    if observe:
        _quiescence(repo, attempt)
    return receipt


def effective_failure(repo: Path, attempt: dict[str, Any]) -> dict | None:
    """Read-only failed outcome overlay; never changes the historical attempt."""
    if attempt["state"] != "running" or attempt.get("origin") != "dyec_controller":
        return None
    path = _receipt_path(repo, attempt["attempt_id"])
    if path.exists():
        receipt = validate_receipt(repo, attempt, observe=False)
        return {"state": "FAILED", "historical_state": attempt["state"],
                "source": str(path), "kind": "operator_reconciliation",
                "controller_exit_code": receipt["recorded_exit_codes"]["controller_exit_code"],
                "reconciliation": receipt, "historical_status_modified": False}
    failure = native_failure_evidence(repo, attempt)
    if failure and failure["receipt"]["original_exit_code"] > 0:
        return {"state": "FAILED", "historical_state": attempt["state"],
                "source": failure["path"] + "#original_exit_code",
                "kind": "attributed_native_controller_failure",
                "controller_exit_code": failure["receipt"]["original_exit_code"],
                "native_failure_evidence": failure, "historical_status_modified": False}
    return None


def reconciled_running_attempts(repo: Path, status: dict[str, Any], *,
                               excluded_attempt_id: str | None = None) -> list[dict] | None:
    """No receipt means the existing mandatory running-attempt fence remains."""
    reconciled = []
    for attempt in status["attempts"]:
        if attempt["state"] != "running" or attempt["attempt_id"] == excluded_attempt_id:
            continue
        if not _receipt_path(repo, attempt["attempt_id"]).exists():
            return None
        receipt = validate_receipt(repo, attempt, observe=True)
        reconciled.append({"attempt_id": attempt["attempt_id"],
                           "receipt_sha256": receipt["receipt_sha256"]})
    return reconciled


def reconcile(repo: Path, attempt_id: str, *, reason: str, references: list[str],
              request: bool, confirm_token: str | None, approved_by: str | None) -> dict:
    from daylily_ec import analysis_lock
    repo = repo.expanduser().absolute()
    path = _receipt_path(repo, attempt_id)
    if path.exists():
        _, attempt = _selected(repo, attempt_id)
        return {"already_applied": True, "reconciliation": validate_receipt(repo, attempt, observe=False)}
    basis, observation = _basis(repo, attempt_id, reason, references)
    token = digest(basis)[:24]
    if request:
        return {"request_only": True, "confirm_token": token, "intended_transition": basis,
                "quiescence": observation, "historical_status_will_be_preserved": True}
    if not approved_by or not approved_by.strip() or confirm_token != token:
        raise ContinuationError("reconciliation_exact_token_and_explicit_human_approval_required")
    if analysis_lock.read_active_lock(repo.parent):
        raise ContinuationError("reconciliation_existing_write_lock_requires_owning_workflow_or_separate_recovery")
    owner = analysis_lock.acquire_lock(repo.parent, operation="write",
        intent="explicit approved failed-attempt reconciliation", human_requestor=approved_by,
        command_summary=f"dyec workflow reconcile-failed-attempt {attempt_id}")
    try:
        fresh_basis, observation = _basis(repo, attempt_id, reason, references)
        if fresh_basis != basis:
            raise ContinuationError("reconciliation_attempt_changed_under_lock")
        receipt = _signed({"schema_version": SCHEMA, **basis, "observed_at": now(),
                           "approved_by": approved_by, "lock_owner": owner,
                           "quiescence": observation,
                           "historical_status_modified": False,
                           "scientific_success": False})
        _write_new(path, receipt)
    finally:
        analysis_lock.release_lock(repo.parent, human_requestor=approved_by,
                                   note="failed-attempt reconciliation operation ended")
    return {"already_applied": False, "reconciliation": receipt}
