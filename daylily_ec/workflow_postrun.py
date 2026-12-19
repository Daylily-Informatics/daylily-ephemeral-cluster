"""Append-only, attempt-bound source-check diagnostics; no workflow acceptance override.

This module is embedded into rendered controllers and read-only probes so an
older installed headnode package cannot hide the local checker's diagnostics.
It uses only the standard library; native version discovery is best effort.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import importlib
import inspect
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import uuid
import zlib
from datetime import datetime, timezone

SCHEMA = "dyec.workflow.source_check.v1"
MAX_BYTES = 1024 * 1024
PHASES = {"before workflow dispatch", "after workflow return"}
REASONS = {"immutable_source_verified": 0, "explicit_dry_source_override": 0,
           "git_work_tree_missing": 25, "selected_dayoa_ref_unresolved": 25,
           "dayoa_head_unresolved": 25, "pinned_dayoa_commit_mismatch": 25,
           "tracked_source_modified": 25, "staged_source_modified": 25,
           "untracked_source_paths": 25, "untracked_inventory_failed": 25}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def native_identity():
    """Report the installed execution package, independently of embedded checker code."""
    try:
        module = importlib.import_module("daylily_ec.versioning")
        version = module.get_version()
        root = Path(module.__file__).resolve().parents[1]
        result = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                                capture_output=True, text=True, check=False)
        commit = result.stdout.strip() if result.returncode == 0 else None
        return {"version": version, "commit": commit}
    except (ImportError, AttributeError, OSError, RuntimeError, ValueError):
        return {"version": None, "commit": None}


def receipt_path(repo_path, attempt_id, *, create=False):
    if str(uuid.UUID(attempt_id)) != attempt_id:
        raise ValueError("source_check_attempt_id_invalid")
    repo = Path(repo_path).absolute()
    if ".." in repo.parts:
        raise ValueError("source_check_repo_path_invalid")
    directory = repo.parent
    for name in (".dyec", "workflow-attempts", attempt_id):
        directory = directory / name
        if directory.is_symlink():
            raise ValueError("source_check_receipt_directory_symlink")
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
    return directory / "source-checks.jsonl"


def _decode(data, repo_path, attempt_id):
    if len(data) > MAX_BYTES or (data and not data.endswith(b"\n")):
        raise ValueError("source_check_receipt_truncated_or_oversized")
    records = []
    for line in data.splitlines():
        item = json.loads(line)
        if not isinstance(item, dict):
            raise ValueError("source_check_receipt_record_not_object")
        digest = item.pop("receipt_sha256")
        if (digest != _digest(item) or item["schema_version"] != SCHEMA
                or item["repo_path"] != str(Path(repo_path).absolute())
                or item["attempt_id"] != attempt_id or item["phase"] not in PHASES
                or type(item["source_check_exit_code"]) is not int
                or REASONS.get(item["reason_code"]) != item["source_check_exit_code"]
                or item["status"] not in {"PASS", "WARN", "FAIL"}
                or (item["status"] == "FAIL") != bool(item["source_check_exit_code"])
                or not all(isinstance(item[key], dict) for key in ("checker", "native_dyec", "dayoa"))
                or not all(isinstance(item[key], list) and all(isinstance(p, str) for p in item[key])
                           for key in ("paths", "classified_runtime_paths"))
                or not isinstance(item["warnings"], list)
                or not all(isinstance(w, dict) and isinstance(w.get("code"), str) for w in item["warnings"])):
            raise ValueError("source_check_receipt_binding_mismatch")
        item["receipt_sha256"] = digest
        records.append(item)
    return records


def _open_receipt(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(fd)
        raise ValueError("source_check_receipt_not_regular")
    return fd


def record_check(*, repo_path, attempt_id, phase, reason, check_rc, paths,
                 allowed_paths, source_ref, expected_commit, actual_commit,
                 checker, workflow_rc=None, controller_rc=None, native=None):
    if phase not in PHASES or type(check_rc) is not int or REASONS.get(reason) != check_rc:
        raise ValueError("source_check_phase_or_exit_invalid")
    native = native_identity() if native is None else native
    warnings = []
    if not native.get("version"):
        warnings.append({"code": "native_dyec_version_unavailable"})
    elif native["version"] != checker.get("version"):
        warnings.append({"code": "dyec_version_mismatch", "native": native, "checker": checker,
                         "disposition": "warning_only; compatibility not asserted"})
    item = {
        "schema_version": SCHEMA, "observed_at": datetime.now(timezone.utc).isoformat(),
        "repo_path": str(Path(repo_path).absolute()), "analysis_root": str(Path(repo_path).absolute().parent),
        "attempt_id": attempt_id, "phase": phase,
        "status": "FAIL" if check_rc else ("WARN" if warnings or reason == "explicit_dry_source_override" else "PASS"),
        "reason_code": reason, "paths": paths, "classified_runtime_paths": allowed_paths,
        "path_encoding": "git quoted path lines; no path normalization",
        "dayoa": {"requested_ref": source_ref, "expected_commit": expected_commit,
                  "actual_commit": actual_commit},
        "checker": checker, "native_dyec": native, "warnings": warnings,
        "workflow_exit_code": workflow_rc, "source_check_exit_code": check_rc,
        "controller_pre_check_exit_code": controller_rc,
        "exit_code_after_source_check": controller_rc if controller_rc else check_rc,
        "scope": "Source immutability only; output acceptance remains with DayOA/engine and required product validators.",
    }
    path = receipt_path(repo_path, attempt_id, create=True)
    with os.fdopen(_open_receipt(path, os.O_RDWR | os.O_CREAT | os.O_APPEND), "a+b") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        existing = stream.read(MAX_BYTES + 1)
        previous = _decode(existing, repo_path, attempt_id)
        before = next((entry for entry in previous if entry["phase"] == "before workflow dispatch"), None)
        item["producer_dyec"] = before["native_dyec"] if before else (
            native if phase == "before workflow dispatch" else None)
        if (item["producer_dyec"] and item["producer_dyec"].get("version")
                and item["producer_dyec"]["version"] != native.get("version")):
            warnings.append({"code": "native_dyec_changed_since_precheck",
                             "producer": item["producer_dyec"], "native_at_check": native,
                             "disposition": "warning_only; original producer identity preserved"})
            if check_rc == 0:
                item["status"] = "WARN"
        item["receipt_sha256"] = _digest(item)
        line = json.dumps(item, sort_keys=True, separators=(",", ":")).encode() + b"\n"
        if len(existing) + len(line) > MAX_BYTES:
            raise ValueError("source_check_receipt_size_limit")
        stream.write(line)
        stream.flush()
        os.fsync(stream.fileno())
    print(f"[{'ERROR' if check_rc else 'WARN' if warnings else 'INFO'}] "
          f"DayOA source check {phase}: {reason}; paths={json.dumps(paths)}; "
          f"workflow_rc={workflow_rc} source_check_rc={check_rc}; "
          f"checker_DYEC={checker.get('version')} native_DYEC={native.get('version')} "
          f"producer_DYEC={(item['producer_dyec'] or {}).get('version')}; receipt={path}")
    for warning in warnings:
        print("[WARN] " + warning["code"] + ": " + json.dumps(warning, sort_keys=True))
    return item


def read_checks(repo_path, attempt_id):
    """Read exact attempt evidence without rerunning checks or rewriting history."""
    path = None
    try:
        path = receipt_path(repo_path, attempt_id)
        with os.fdopen(_open_receipt(path, os.O_RDONLY), "rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            data = stream.read(MAX_BYTES + 1)
        records = _decode(data, repo_path, attempt_id)
        after = [item for item in records if item["phase"] == "after workflow return"]
        return {"available": True, "path": str(path), "sha256": hashlib.sha256(data).hexdigest(),
                "records": records, "after_workflow": after[-1] if after else None}
    except FileNotFoundError:
        return {"available": False, "path": str(path), "reason_code": "source_check_receipt_not_recorded",
                "after_workflow": None}
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return {"available": False, "path": str(path), "reason_code": "source_check_receipt_invalid",
                "error": str(exc), "after_workflow": None}


def readable_summary(payload):
    terminal = payload.get("terminal", {})
    analysis_codes = (terminal.get("day_run_exit_code"), terminal.get("snakemake_exit_code"))
    analysis = "SUCCEEDED" if analysis_codes == (0, 0) else (
        "FAILED" if any(value not in (None, 0) for value in analysis_codes) else "NOT_TERMINAL")
    lines = [f"Workflow: {payload.get('state', 'UNKNOWN')}; analysis: {analysis}; "
             f"controller/day-run/engine rc: {terminal.get('controller_exit_code')}/"
             f"{analysis_codes[0]}/{analysis_codes[1]}"]
    checks = payload.get("source_checks") or {}
    record = checks.get("after_workflow")
    if record:
        lines.append(f"Post-run source check: {record['status']} ({record['reason_code']}); "
                     f"checker DYEC {record['checker'].get('version')}; "
                     f"native DYEC {record['native_dyec'].get('version')}; "
                     f"producer DYEC {(record.get('producer_dyec') or {}).get('version', 'unavailable')}")
        if record["paths"]:
            lines.append("Paths: " + ", ".join(record["paths"]))
        lines.extend("Warning: " + warning["code"] for warning in record["warnings"])
        lines.append("Receipt: " + checks["path"])
    elif terminal.get("controller_exit_code") == 25:
        lines.append("Post-run cause unavailable in this attempt's structured receipt; "
                     "inspect its retained controller log. Original rc=25 is unchanged.")
    if checks.get("reason_code") == "source_check_receipt_invalid":
        lines.append("Warning: source_check_receipt_invalid; original terminal codes are unchanged.")
    return lines


def read_only_source():
    """Ship only the actual reader dependencies in bounded status probes."""
    return "\n\n".join([
        "import fcntl,hashlib,json,os,stat,uuid\nfrom pathlib import Path",
        f"SCHEMA={SCHEMA!r}\nMAX_BYTES={MAX_BYTES!r}\nPHASES={tuple(sorted(PHASES))!r}\nREASONS={REASONS!r}",
        *(inspect.getsource(function) for function in
          (_digest, receipt_path, _decode, _open_receipt, read_checks)),
    ])


def embedded_command(checker):
    source = Path(__file__).read_bytes()
    checker = {**checker, "receipt_writer_sha256": hashlib.sha256(source).hexdigest()}
    encoded = base64.b64encode(zlib.compress(source, 9)).decode()
    bootstrap = "import base64,zlib;exec(compile(zlib.decompress(base64.b64decode(" + repr(encoded) + ")), '<dyec-source-check>', 'exec'))"
    return shlex.join(["python3", "-c", bootstrap, "--checker-json", json.dumps(checker, sort_keys=True)])


def main(argv=None):
    parser = argparse.ArgumentParser()
    for name in ("repo-path", "attempt-id", "phase", "reason", "source-ref", "expected-commit", "actual-commit", "checker-json"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--check-rc", required=True, type=int)
    parser.add_argument("--paths", default="")
    parser.add_argument("--allowed-paths", default="")
    parser.add_argument("--workflow-rc", default="")
    parser.add_argument("--controller-rc", default="")
    args = parser.parse_args(argv)
    try:
        record_check(repo_path=args.repo_path, attempt_id=args.attempt_id, phase=args.phase,
                     reason=args.reason, check_rc=args.check_rc, paths=args.paths.splitlines(),
                     allowed_paths=args.allowed_paths.splitlines(), source_ref=args.source_ref,
                     expected_commit=args.expected_commit, actual_commit=args.actual_commit,
                     checker=json.loads(args.checker_json),
                     workflow_rc=int(args.workflow_rc) if args.workflow_rc else None,
                     controller_rc=int(args.controller_rc) if args.controller_rc else None)
        return args.check_rc
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"[ERROR] source_check_receipt_write_failed: {exc}; "
              f"repo={args.repo_path} attempt={args.attempt_id} phase={args.phase}; "
              f"original_check_rc={args.check_rc} original_workflow_rc={args.workflow_rc}; "
              f"checker={args.checker_json}", file=sys.stderr)
        return 25


if __name__ == "__main__":
    raise SystemExit(main())
