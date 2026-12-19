"""Native, append-only analysis export attempts; never export payload evidence.

The fixed control directory is explicitly excluded by the opt-in native
inventory v2 contract. Its mutable journal is not proof of its own S3 copy.
Only this module creates the directory; existing foreign contents fail closed.
"""

from __future__ import annotations

import base64
import fcntl
import functools
import hashlib
import inspect
import json
import os
import signal
import stat
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HISTORY_DIR = ".dyec_export_history"
HISTORY_SCHEMA = "dyec.export_history.v1"
AUDIT_VISIT_PATH = ".dayoa_agent/visits"
EVENT_SCHEMA = "dyec.export_attempt.event.v1"
MARKER = "__DYEC_EXPORT_HISTORY__="
EXCLUSION_POLICY = {
    "path": HISTORY_DIR,
    "schema_version": HISTORY_SCHEMA,
    "audit_visit_path": AUDIT_VISIT_PATH,
    "excluded_from_payload": True,
}
MAX_HISTORY_BYTES = 32 * 1024 * 1024
EVENT_STATES = {"started", "association_submitting", "dra_attached", "submitting", "submitted", "running", "submission_unknown",

                "provider_succeeded", "provider_failed", "provider_canceled", "verified", "inventory_verified",
                "cleanup_requested", "completed", "failed", "interrupted", "observer_returned",
                "workflow_claimed", "workflow_released"}


class ExportHistoryError(RuntimeError):
    pass


class ExportInterrupted(KeyboardInterrupt):
    def __init__(self, message: str, exit_code: int = 143):
        super().__init__(message)
        self.exit_code = exit_code


def export_interrupt_guard(function):
    """Record catchable SIGTERM in the owning command; restore its handler."""
    @functools.wraps(function)
    def guarded(*args, **kwargs):
        if threading.current_thread() is not threading.main_thread():
            return function(*args, **kwargs)
        previous = signal.getsignal(signal.SIGTERM)
        def interrupted(_signal, _frame):
            raise ExportInterrupted("SIGTERM")
        signal.signal(signal.SIGTERM, interrupted)
        try:
            return function(*args, **kwargs)
        finally:
            signal.signal(signal.SIGTERM, previous)
    return guarded


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _digest(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _root(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or any(p in {".", ".."} for p in value.split("/") if p):
        raise ExportHistoryError("history requires an exact absolute analysis root")
    parts = path.parts
    if "analysis_results" not in parts or len(parts) != parts.index("analysis_results") + 3:
        raise ExportHistoryError("history requires analysis_results/<owner>/<analysis>")
    for parent in [path, *path.parents]:
        if parent.is_symlink():
            raise ExportHistoryError("export history must not traverse symlinks")
    if not path.is_dir():
        raise ExportHistoryError(f"analysis root does not exist: {path}")
    return path


def _identity(value: dict) -> dict:
    required = {"source_path", "destination_s3_uri", "export_kind", "selected_scope"}
    if not isinstance(value, dict) or not required <= value.keys():
        raise ExportHistoryError("export attempt requires explicit source, destination and selected scope")
    if not isinstance(value["selected_scope"], dict):
        raise ExportHistoryError("selected scope must be an explicit object")
    return json.loads(json.dumps(value))


def native_export_scope(identity: dict) -> dict:
    """Describe only the selected paths already owned by the native request."""
    source = identity["source_path"]
    paths = list(identity["selected_scope"]["task_paths"])
    parts = source.strip("/").split("/")
    entire_root = len(parts) == 3 and parts[0] == "analysis_results" and paths == [source]
    return {
        "selection": "entire_analysis_root" if entire_root else "selected_paths",
        "source_path": source,
        "task_paths": paths,
    }



class LocalExportHistory:
    def __init__(self, root: str):
        self.root = _root(root)
        self.directory = self.root / HISTORY_DIR

    def _open(self, create: bool, *, write: bool = True):
        if not self.directory.exists():
            if not create:
                return None
            try:
                self.directory.mkdir(mode=0o700)
                marker = self.directory / "schema.json"
                with marker.open("x", encoding="utf-8") as handle:
                    json.dump({"schema_version": HISTORY_SCHEMA}, handle)
                    handle.flush()
                    os.fsync(handle.fileno())
            except FileExistsError:
                pass  # Another native initializer won; validate its complete result.
        if self.directory.is_symlink() or not self.directory.is_dir():
            raise ExportHistoryError("unsafe export-history control directory")
        children = {p.name for p in self.directory.iterdir()}
        if not children <= {"schema.json", "events.jsonl"}:
            raise ExportHistoryError("foreign data in reserved export-history directory")
        marker = self.directory / "schema.json"
        try:
            fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                if json.loads(handle.read(4097)) != {"schema_version": HISTORY_SCHEMA}:
                    raise ExportHistoryError("invalid export-history owner marker")
        except (OSError, ValueError) as exc:
            raise ExportHistoryError("invalid export-history owner marker") from exc
        flags = (os.O_RDWR | os.O_APPEND if write else os.O_RDONLY) | os.O_NOFOLLOW
        if create:
            flags |= os.O_CREAT
        try:
            fd = os.open(self.directory / "events.jsonl", flags, 0o600)
        except FileNotFoundError:
            if not create:
                raise ExportHistoryError("incomplete export-history initialization")
            raise
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise ExportHistoryError("export-history journal must be a regular file")
        return os.fdopen(fd, "a+" if write else "r", encoding="utf-8")

    def _read(self, handle) -> list[dict]:
        handle.seek(0)
        raw = handle.read(MAX_HISTORY_BYTES + 1)
        if len(raw.encode()) > MAX_HISTORY_BYTES:
            raise ExportHistoryError("export history exceeds the journal bound")
        if raw and not raw.endswith("\n"):
            raise ExportHistoryError("interrupted/partial journal record; preserve and reconcile it")
        events, previous = [], None
        for line in raw.splitlines():
            try:
                event = json.loads(line)
                digest = event.pop("event_sha256")
                valid = (event["schema_version"] == EVENT_SCHEMA
                         and event["analysis_root"] == str(self.root)
                         and event["sequence"] == len(events) + 1
                         and event["previous_event_sha256"] == previous
                         and _digest(event) == digest)
                uuid.UUID(event["attempt_id"])
            except (KeyError, ValueError, TypeError) as exc:
                raise ExportHistoryError("damaged export-attempt history") from exc
            if not valid:
                raise ExportHistoryError("export-attempt history identity/hash-chain mismatch")
            event["event_sha256"] = digest
            events.append(event)
            previous = digest
        return events

    def _append(self, handle, events: list[dict], attempt_id: str, state: str, fields: dict) -> dict:
        previous = next((e for e in reversed(events) if e["attempt_id"] == attempt_id), None)
        inherited = {k: v for k, v in (previous or {}).items() if k not in {
            "event_sha256", "previous_event_sha256", "sequence", "event_id", "observed_at", "state",
        }}
        event = {**inherited, **fields, "schema_version": EVENT_SCHEMA,
                 "analysis_root": str(self.root), "attempt_id": attempt_id,
                 "event_id": str(uuid.uuid4()), "sequence": len(events) + 1,
                 "previous_event_sha256": events[-1]["event_sha256"] if events else None,
                 "observed_at": _utc(), "state": state}
        if "native_export_scope" in event:
            # Omit the retired non-gating placeholder only in the new event.
            # Historical event bytes and their digest chain remain unchanged.
            event["verification"] = {
                key: value for key, value in event.get("verification", {}).items()
                if key != "full_root_preservation_verified"
            }

        if previous and event.get("identity") != previous.get("identity"):
            raise ExportHistoryError("an attempt cannot change source, destination or scope")
        event["event_sha256"] = _digest(event)
        line = json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n"
        if os.fstat(handle.fileno()).st_size + len(line.encode()) > MAX_HISTORY_BYTES:
            raise ExportHistoryError("export history would exceed the journal bound; existing bytes were retained")
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
        return event

    def read(self) -> dict:
        from daylily_ec.analysis_lock import write_visit
        write_visit(self.root, mode="read", intent="read native export attempt history")
        handle = self._open(False, write=False)
        if handle is None:
            return {"available": False, "events": [], "history_path": str(self.directory / "events.jsonl")}
        with handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            events = self._read(handle)
        return {"available": True, "events": events, "history_path": str(self.directory / "events.jsonl"),
                "snapshot_exclusion": EXCLUSION_POLICY,
                "journal_s3_copy_verified": False}

    def begin(self, identity: dict, *, attempt_id: str | None = None, workflow_managed: bool = False) -> dict:
        identity = _identity(identity)
        source_prefix = "/analysis_results/" + "/".join(self.root.parts[-2:]) + "/"
        if not identity["source_path"].startswith(source_prefix):
            raise ExportHistoryError("attempt source does not belong to this exact analysis root")
        paths = identity["selected_scope"].get("task_paths")
        if not isinstance(paths, list) or not paths or any(not isinstance(p, str) or not p.startswith(identity["source_path"]) for p in paths):
            raise ExportHistoryError("attempt task scope escapes its declared source")
        from daylily_ec.analysis_lock import write_visit
        write_visit(self.root, mode="export", intent="record native export attempt before provider submission")
        with self._open(True) as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            events = self._read(handle)
            latest = {e["attempt_id"]: e for e in events}
            if attempt_id is not None:
                uuid.UUID(attempt_id)
                found = latest.get(attempt_id)
                if found is None:
                    raise ExportHistoryError("unknown attempt id; historical success is never backfilled")
                if found["identity"] != identity:
                    raise ExportHistoryError("resume source/destination/scope differs from the retained attempt")
                return found
            active = [e for e in latest.values() if not e.get("terminal", False)]
            if active:
                if len(active) != 1 or active[0]["identity"] != identity:
                    raise ExportHistoryError("an unresolved export attempt already owns this root")
                return active[0]
            return self._append(handle, events, str(uuid.uuid4()), "started", {
                "identity": identity, "started_at": _utc(), "completed_at": None,
                "workflow_managed": workflow_managed, "terminal": False,
                "retry_of_attempt_id": next((e["attempt_id"] for e in reversed(events)
                                              if e["state"] == "started"), None),
                "snapshot_exclusion": EXCLUSION_POLICY, "provider_lifecycle": None,
                "native_export_scope": native_export_scope(identity),
                "native_export_result": {"state": "not_completed"},
                "snapshot_fidelity_assessment": "not_assessed",
                "verification": {"provider_task_succeeded": False,
                    "payload_snapshot_verified": False, "journal_s3_copy_verified": False},

            })

    def claim_workflow(self, attempt_id: str, owner_id: str) -> dict:
        """Atomically own DRA/verification/cleanup and promote prepared attempts."""
        uuid.UUID(owner_id)
        with self._open(False) as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            events = self._read(handle)
            previous = next((e for e in reversed(events) if e["attempt_id"] == attempt_id), None)
            if previous is None:
                raise ExportHistoryError("unknown workflow attempt")
            if previous.get("workflow_owner_id"):
                return {"acquired": False, "reason": "another workflow owns this attempt", "attempt": previous}
            if previous.get("submission_request") and not previous.get("task_id"):
                return {"acquired": False, "reason": "submission outcome requires reconciliation", "attempt": previous}
            event = self._append(handle, events, attempt_id, "workflow_claimed", {
                "workflow_owner_id": owner_id, "workflow_managed": True,
                "terminal": False, "completed_at": None,
                "native_export_scope": native_export_scope(previous["identity"]),
                "snapshot_fidelity_assessment": "not_assessed",

            })
            return {"acquired": True, "attempt": event}

    def owns_workflow(self, attempt_id: str, owner_id: str) -> dict:
        events = self.read()["events"]
        previous = next((e for e in reversed(events) if e["attempt_id"] == attempt_id), None)
        return {"owned": previous is not None and previous.get("workflow_owner_id") == owner_id}

    def release_workflow(self, attempt_id: str, owner_id: str, *, reason: str) -> dict:
        """Release only the exact owner; this never submits or detaches work."""
        with self._open(False) as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            events = self._read(handle)
            previous = next((e for e in reversed(events) if e["attempt_id"] == attempt_id), None)
            if previous is None or previous.get("workflow_owner_id") != owner_id:
                raise ExportHistoryError("workflow owner changed; no ownership was released")
            return self._append(handle, events, attempt_id, "workflow_released", {
                "workflow_owner_id": None, "workflow_owner_release_reason": reason,
                "workflow_observer_result": previous["state"],
            })

    def recover_failed_workflow(self, attempt_id: str, owner_id: str) -> dict:
        """Release one retained claim only for a proven quota-rejected DRA request."""
        uuid.UUID(attempt_id)
        uuid.UUID(owner_id)
        from daylily_ec.analysis_lock import write_visit
        write_visit(self.root, mode="export",
                    intent=f"recover definitive quota-rejected export claim {attempt_id} for owner {owner_id}")
        handle = self._open(False)
        if handle is None:
            raise ExportHistoryError("no retained failed workflow history; no claim changed")
        with handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            events = self._read(handle)
            selected = [event for event in events if event["attempt_id"] == attempt_id]
            if not selected:
                raise ExportHistoryError("unknown failed workflow attempt")
            previous = selected[-1]
            if previous.get("workflow_owner_id") != owner_id:
                raise ExportHistoryError("expected failed workflow owner differs; no claim changed")
            quota_message = "You have reached the maximum allowed DRAs for this filesystem."
            provider = previous.get("association_provider_error") or {}
            structured_rejection = (
                previous.get("association_submission_state") == "rejected"
                and provider.get("Code") == "BadRequest" and provider.get("Message") == quota_message
            )
            # The original v1 controller persisted the native rejection verbatim.
            # This explicit recovery accepts only that exact recorded quota case.
            recorded_native_rejection = previous.get("failure_reason") == (
                "Unable to create export data repository association: An error occurred (BadRequest) "
                "when calling the CreateDataRepositoryAssociation operation: " + quota_message
            )
            if not (previous.get("terminal") is True and previous["state"] == "failed"
                    and (structured_rejection or recorded_native_rejection)):
                raise ExportHistoryError("claim recovery requires a terminal definitive CreateDRA quota rejection")
            if previous.get("association_submission_state") in {"submitting", "unknown"}:
                raise ExportHistoryError("association submission is unresolved; claim remains fenced")
            forbidden = ("association_record", "task_id", "submission_request", "client_request_token",
                         "deletion_dispatched", "deletion_completed", "detached")
            if any(event.get(key) for event in selected for key in forbidden):
                raise ExportHistoryError("resource/task/deletion evidence exists; reconcile its owning lifecycle")
            if any(event["state"] in {"submitting", "submitted", "submission_unknown", "cleanup_requested"}
                   for event in selected):
                raise ExportHistoryError("unknown submission/deletion outcome; claim remains fenced")
            return self._append(handle, events, attempt_id, "workflow_released", {
                "workflow_owner_id": None,
                "workflow_owner_release_reason": "explicit recovery of definitive CreateDRA quota rejection",
                "released_failed_workflow_owner_id": owner_id,
                "workflow_observer_result": previous["state"],
                "terminal": True,
            })


    def claim_submission(self, attempt_id: str, fsx_file_system_id: str,
                         *, workflow_owner_id: str | None = None) -> dict:
        """Persist the sole submission owner and exact request under one lock."""
        with self._open(False) as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            events = self._read(handle)
            previous = next((e for e in reversed(events) if e["attempt_id"] == attempt_id), None)
            if previous is None:
                raise ExportHistoryError("unknown submission attempt")
            if previous.get("workflow_owner_id") != workflow_owner_id:
                return {"acquired": False, "reason": "workflow ownership differs", "attempt": previous}
            if previous.get("fsx_file_system_id") not in {None, fsx_file_system_id}:
                raise ExportHistoryError("retained attempt filesystem differs; no replacement was submitted")
            if previous.get("task_id"):
                return {"acquired": False, "existing_task": True, "attempt": previous}
            if (previous.get("submission_request") or previous.get("terminal")
                    or previous["state"] not in {"started", "dra_attached", "workflow_claimed", "workflow_released"}):
                return {"acquired": False, "reason": "prior submission has an uncertain outcome or is terminal",
                        "attempt": previous}
            identity = previous["identity"]
            report = (identity["destination_s3_uri"].rstrip("/")
                      + "/_daylily_monitor/fsx-export/" + attempt_id + "/export-report/")
            request = {"FileSystemId": fsx_file_system_id, "Type": "EXPORT_TO_REPOSITORY",
                "Paths": identity["selected_scope"]["task_paths"],
                "Report": {"Enabled": True, "Path": report, "Format": "REPORT_CSV_20191124",
                           "Scope": "FAILED_FILES_ONLY"},
                "ClientRequestToken": attempt_id, "Tags": [{"Key": "dyec:export-attempt", "Value": attempt_id}]}
            event = self._append(handle, events, attempt_id, "submitting", {
                "submission_owner_id": str(uuid.uuid4()), "submission_request": request,
                "submission_request_sha256": _digest(request), "report_path": report,
                "client_request_token": attempt_id, "fsx_file_system_id": fsx_file_system_id,
                "submission_state": "submitting", "terminal": False,
            })
            return {"acquired": True, "attempt": event, "request": request}

    def event(self, attempt_id: str, state: str, *, expected_workflow_owner_id: str | None = None,
              **fields) -> dict:
        if state not in EVENT_STATES:
            raise ExportHistoryError("unsupported native export-attempt state")
        reserved = {"event_sha256", "previous_event_sha256", "sequence", "event_id",
                    "schema_version", "analysis_root", "observed_at", "identity", "started_at",
                    "workflow_owner_id", "workflow_managed", "submission_owner_id",
                    "submission_request", "submission_request_sha256"}
        if reserved & fields.keys():
            raise ExportHistoryError("event cannot replace immutable attempt/history identity fields")
        handle = self._open(False)
        if handle is None:
            raise ExportHistoryError("cannot update an unknown export history")
        with handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            events = self._read(handle)
            previous = next((e for e in reversed(events) if e["attempt_id"] == attempt_id), None)
            if previous is None:
                raise ExportHistoryError("cannot update an unknown attempt")
            if (expected_workflow_owner_id is not None
                    and previous.get("workflow_owner_id") != expected_workflow_owner_id):
                raise ExportHistoryError("workflow ownership changed; retained attempt was not mutated")
            if (previous.get("provider_lifecycle") in {"SUCCEEDED", "FAILED", "CANCELED"}
                    and fields.get("provider_lifecycle", previous["provider_lifecycle"]) != previous["provider_lifecycle"]):
                raise ExportHistoryError("provider terminal-state regression; retained history was not changed")
            if state == "provider_succeeded" and previous.get("workflow_managed"):
                fields["terminal"] = bool(previous.get("terminal") and previous.get("detached"))
            if previous.get("terminal") and previous.get("detached") and fields.get("terminal") is False:
                fields["terminal"] = True
            if "verification" in fields:
                fields["verification"] = {**previous["verification"], **fields["verification"]}
            if fields.get("terminal") is True and "completed_at" not in fields:
                fields["completed_at"] = previous.get("completed_at") or _utc()
            # Repeated provider observations are idempotent, not fictitious reruns.
            if previous["state"] == state and all(previous.get(k) == v for k, v in fields.items()):
                return previous
            return self._append(handle, events, attempt_id, state, fields)


def _dispatch(request: dict) -> dict:
    history = LocalExportHistory(request["root"])
    operation = request["operation"]
    if operation == "read":
        return history.read()
    if operation == "begin":
        return history.begin(request["identity"], attempt_id=request.get("attempt_id"),
                             workflow_managed=request.get("workflow_managed", False))
    if operation == "event":
        return history.event(request["attempt_id"], request["state"], **request.get("fields", {}))
    if operation in {"claim_workflow", "owns_workflow", "release_workflow", "recover_failed_workflow"}:

        return getattr(history, operation)(request["attempt_id"], request["owner_id"], **request.get("fields", {}))
    if operation == "claim_submission":
        return history.claim_submission(request["attempt_id"], request["fsx_file_system_id"],
                                        workflow_owner_id=request.get("workflow_owner_id"))
    raise ExportHistoryError("unknown export-history operation")


def build_history_script(request: dict) -> str:
    # Ship the responsible product implementation, never an external wrapper or
    # an import of a new package that the existing headnode has not deployed.
    source = inspect.getsource(sys.modules[__name__])
    encoded = base64.b64encode(json.dumps(request).encode()).decode()
    return ("set -euo pipefail\npython3 - <<'DYEC_HISTORY'\n" + source
            + f"\nrequest = json.loads(base64.b64decode({encoded!r}))\n"
            + f"print({MARKER!r} + json.dumps(_dispatch(request), sort_keys=True))\nDYEC_HISTORY\n")


class RemoteExportHistory:
    def __init__(self, root: str, *, cluster: str, region: str, profile: str | None):
        self.root, self.cluster, self.region, self.profile = root, cluster, region, profile
        self.target = None

    def _call(self, operation: str, **fields) -> dict:
        from daylily_ec.aws.ssm import resolve_headnode_instance_id, run_shell
        if self.target is None:
            self.target = resolve_headnode_instance_id(self.cluster, self.region, profile=self.profile)
        result = run_shell(self.target.instance_id, self.region,
            build_history_script({"root": self.root, "operation": operation, **fields}),
            profile=self.profile, as_user="auto", timeout=180, comment="DYEC native export attempt history")
        rows = [line[len(MARKER):] for line in result.stdout.splitlines() if line.startswith(MARKER)]
        if len(rows) != 1:
            raise ExportHistoryError("native export-history receipt missing or ambiguous")
        return json.loads(rows[0])

    def read(self) -> dict:
        return self._call("read")

    def begin(self, identity: dict, **fields) -> dict:
        return self._call("begin", identity=identity, **fields)

    def event(self, attempt_id: str, state: str, **fields) -> dict:
        return self._call("event", attempt_id=attempt_id, state=state, fields=fields)

    def claim_workflow(self, attempt_id: str, owner_id: str) -> dict:
        return self._call("claim_workflow", attempt_id=attempt_id, owner_id=owner_id)

    def recover_failed_workflow(self, attempt_id: str, owner_id: str) -> dict:
        return self._call("recover_failed_workflow", attempt_id=attempt_id, owner_id=owner_id)


    def owns_workflow(self, attempt_id: str, owner_id: str) -> dict:
        return self._call("owns_workflow", attempt_id=attempt_id, owner_id=owner_id)

    def release_workflow(self, attempt_id: str, owner_id: str, *, reason: str) -> dict:
        return self._call("release_workflow", attempt_id=attempt_id, owner_id=owner_id, fields={"reason": reason})

    def claim_submission(self, attempt_id: str, fsx_file_system_id: str, **fields) -> dict:
        return self._call("claim_submission", attempt_id=attempt_id, fsx_file_system_id=fsx_file_system_id, **fields)


def open_export_history(*, source_path: str, cluster_name: str | None,
                        region: str, profile: str | None):
    from daylily_ec.workflow.export_data import analysis_headnode_path, analysis_dir_from_source_path
    root = "/fsx/analysis_results/" + analysis_dir_from_source_path(source_path)
    if Path(root).is_dir():
        return LocalExportHistory(root)
    if not cluster_name:
        raise ExportHistoryError("remote analysis export logging requires exact --cluster; no headnode is guessed")
    return RemoteExportHistory(root, cluster=cluster_name, region=region, profile=profile)


def reconcile_attempt(history, attempt_id: str, fsx_client, *, task_id: str | None = None) -> dict:
    """Observe retained provider work once. Never create a task or invent history."""
    events = history.read()["events"]
    attempt = next((e for e in reversed(events) if e["attempt_id"] == attempt_id), None)
    if attempt is None:
        raise ExportHistoryError("unknown attempt id; no historical attempt is invented")
    retained_task_id = attempt.get("task_id")
    if retained_task_id and task_id and retained_task_id != task_id:
        raise ExportHistoryError("a retained provider task id cannot be replaced")
    task_id = task_id or retained_task_id
    if not task_id:
        return {**attempt, "reconciliation_required": True,
                "reason": "no retained provider task id; submission outcome remains unknown"}
    tasks = fsx_client.describe_data_repository_tasks(TaskIds=[task_id]).get("DataRepositoryTasks") or []
    if len(tasks) != 1 or tasks[0].get("TaskId") != task_id:
        raise ExportHistoryError("retained provider task is missing or ambiguous")
    task = tasks[0]
    if (task.get("Type") != "EXPORT_TO_REPOSITORY"
            or task.get("FileSystemId") != attempt.get("fsx_file_system_id")
            or task.get("Paths") != attempt["identity"]["selected_scope"]["task_paths"]):
        raise ExportHistoryError("provider task source/filesystem identity mismatch (including task type)")
    if not retained_task_id:
        tags = {t.get("Key"): t.get("Value") for t in task.get("Tags", [])}
        if (tags.get("dyec:export-attempt") != attempt_id
                or (task.get("Report") or {}).get("Path") != attempt.get("report_path")):
            raise ExportHistoryError("uncertain submission requires the exact provider attempt tag and report path")
    lifecycle = str(task.get("Lifecycle") or "UNKNOWN")
    previous_lifecycle = attempt.get("provider_lifecycle")
    if previous_lifecycle in {"SUCCEEDED", "FAILED", "CANCELED"} and lifecycle != previous_lifecycle:
        raise ExportHistoryError("provider terminal-state regression; retained history was not changed")
    state = {"SUCCEEDED": "provider_succeeded", "FAILED": "provider_failed",
             "CANCELED": "provider_canceled", "EXECUTING": "running"}.get(lifecycle, "submitted")
    fields = {"task_id": task_id, "provider_lifecycle": lifecycle,
              "verification": {"provider_task_succeeded": lifecycle == "SUCCEEDED"},
              "failure_reason": task.get("FailureDetails") or None}
    if lifecycle in {"FAILED", "CANCELED"} or (lifecycle == "SUCCEEDED" and not attempt["workflow_managed"]):
        fields["terminal"] = True
    for key, field in [("CreationTime", "task_created_at"), ("StartTime", "task_started_at"), ("EndTime", "task_completed_at")]:
        if isinstance(task.get(key), datetime):
            fields[field] = task[key].astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return history.event(attempt_id, state, **fields)


def record_inspection(history, receipt: dict) -> dict:
    """Bind verification to an existing attempt. Never backfill an old export."""
    events = history.read()["events"]
    matched = {e["attempt_id"]: e for e in events
               if e.get("task_id") == receipt.get("task_id")
               and e["identity"]["source_path"] == receipt.get("source_path")
               and e["identity"]["destination_s3_uri"] == receipt.get("destination_s3_uri")}
    if not matched:
        return {"updated": False, "reason": "no tracked attempt; historical start/success not invented"}
    if len(matched) != 1:
        raise ExportHistoryError("inspection task maps to ambiguous attempt histories")
    attempt_id = next(iter(matched))
    native = receipt.get("evidence_kind") == "native_inventory"
    evidence = receipt.get("destination_s3_evidence") or {}
    history.event(attempt_id, "inventory_verified" if native else "verified",
        verification={"provider_task_succeeded": receipt.get("task_lifecycle") == "SUCCEEDED",
                      "payload_snapshot_verified": native and evidence.get("verified") is True,
                      "full_root_preservation_verified": False, "journal_s3_copy_verified": False},
        inventory_manifest_sha256=evidence.get("manifest_sha256"),
        pre_export_manifest_sha256=evidence.get("pre_export_manifest_sha256"),
        verification_scope=receipt.get("completion_scope", "clone_status_and_destination_listing"),
        verification_phase=receipt.get("verification_phase"),
        inspection_receipt=receipt)
    return {"updated": True, "attempt_id": attempt_id}
