"""Serialize supported headnode writer admission against cluster retirement."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from functools import wraps
import fcntl
import json
from pathlib import Path

CONTROL = Path("/fsx/.dyec_results_control")


@contextmanager
def admission_guard(binding, *, closing=False):
    if binding is None:
        yield
        return
    if CONTROL.resolve(strict=True) != CONTROL:
        raise RuntimeError("Shared results retirement control directory is unavailable")
    lock = CONTROL / "admission.lock"
    with lock.open("a+") as gate:
        fcntl.flock(gate, (fcntl.LOCK_EX | fcntl.LOCK_NB) if closing else fcntl.LOCK_SH)
        marker = CONTROL / "retiring.json"
        if not closing and marker.exists() and json.loads(marker.read_text())["state"] != "OPEN":
            raise RuntimeError("Controller admission is closed for mirrored cluster retirement")
        yield


@contextmanager
def capsule_writer_gate(binding, root):
    """Serialize a single capsule's writer acquisition and release submission."""
    if binding is None:
        yield
        return
    from daylily_ec.analysis_identity import validate_analysis_segment

    if root.parent != Path(binding["fsx_path"]):
        raise ValueError("Capsule is outside the cluster results association")
    validate_analysis_segment(root.name, field_name="analysis_id")
    folder = CONTROL / "capsule-admission" / binding["association_id"]
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / root.name).open("a+") as gate:
        fcntl.flock(gate, fcntl.LOCK_EX)
        yield


def guard_capsule_mutation(function, *, writer_acquisition=False):
    @wraps(function)
    def guarded(analysis_root, *args, **kwargs):
        from daylily_ec.analysis_lock import _headnode_binding

        root = Path(analysis_root).expanduser().absolute()
        binding = _headnode_binding(root)
        with admission_guard(binding), (capsule_writer_gate(binding, root) if writer_acquisition else nullcontext()):
            return function(analysis_root, *args, **kwargs)
    return guarded


def guard_writer_acquisition(function):
    return guard_capsule_mutation(function, writer_acquisition=True)


def transition_admission(association_id, owner, action, *, epoch=None, closed_at=None):
    """Serialize a single claim's drain, delete handoff, or pre-delete recovery."""
    from daylily_ec.results_binding import load_headnode_results_binding
    from daylily_ec.results_operations import utc_timestamp
    from daylily_ec.staging_cache_release import _save

    binding = load_headnode_results_binding()
    if not owner or binding["association_id"] != association_id:
        raise ValueError("The retirement claim or results association is missing or mismatched")
    marker = CONTROL / "retiring.json"
    with admission_guard(binding, closing=True):
        state = json.loads(marker.read_text()) if marker.exists() else None
        if state and (state["association_id"] != association_id or
                      state["state"] != "OPEN" and state["retirement_owner"] != owner):
            raise ValueError("A different claim or storage generation holds retirement admission")
        if action == "resume":
            if state and state["state"] == "DELETE_DISPATCH":
                raise ValueError("Cannot reopen admission after deletion dispatch began")
            if state and state["state"] == "OPEN" and state["retirement_owner"] != owner:
                raise ValueError("A different claim released this fence")
            if state is None or state["state"] != "OPEN":
                state = {"association_id": association_id, "retirement_owner": owner, "state": "OPEN"}
                _save(marker, state)
            return state
        if action == "invalidate":
            if state and state["state"] == "CLOSED":
                state["state"] = "ACTIVITY"
                _save(marker, state)
            return state
        if action not in {"close", "dispatch"} or epoch is None:
            raise ValueError("Unknown or incomplete retirement transition")
        if state and state["state"] == "OPEN" and state["retirement_owner"] == owner:
            raise ValueError("This claim has already reopened admission; use a new retirement claim")
        since = utc_timestamp(epoch)
        root = Path(binding["fsx_path"])
        if any(entry != root for entry in root.parent.iterdir()):
            raise ValueError("Analysis results exist outside the bound cluster DRA; preserve them before deletion")
        for child in root.iterdir():
            if child.is_symlink() or not child.is_dir():
                continue
            if (child / ".dayoa_agent/write.lock").exists():
                raise ValueError(f"Controller still owns a write lock on {child}")
        journal = root / ".dayoa_agent_visits"
        if journal.exists() and any(log.stat().st_mtime >= since.timestamp() for log in journal.glob("*.jsonl")):
            raise ValueError("Capsule activity resumed after quiescence; renew the claim's drain epoch")
        if action == "dispatch":
            if not state or state["state"] not in {"CLOSED", "DELETE_DISPATCH"} or state["closed_at"] != closed_at:
                raise ValueError("Drain sample predates the current native writer fence")
            state["state"] = "DELETE_DISPATCH"
        elif state and state["state"] in {"CLOSED", "DELETE_DISPATCH"}:
            return state
        else:
            state = {"association_id": association_id, "retirement_owner": owner, "state": "CLOSED",
                     "closed_at": datetime.now(UTC).isoformat()}
        _save(marker, state)
        return state
