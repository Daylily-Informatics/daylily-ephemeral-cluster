"""Native, file-based dry-proof and same-capsule continuation authority.

The controller calls this module with its own DAY-EC interpreter. Receipts live
outside the pinned DayOA checkout. No identity service or scheduler is introduced.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from daylily_ec.execution_status import (
    attempt_exit_codes,
    controller_attempt,
    read_execution_status,
)


DRY_PROOF_SCHEMA = "dyec.workflow.dry_run_proof.v1"
CONTINUATION_SCHEMA = "dyec.workflow.continuation.v1"
CAPSULE_SCHEMA = "dyec.workflow.capsule.v1"
CLAIM_SCHEMA = "dyec.workflow.continuation_claim.v1"
PENDING_SCHEMA = "dyec.workflow.continuation_pending.v1"
TRANSCRIPT_START_SCHEMA = "dyec.workflow.dy_r_transcript_start.v1"
TRANSCRIPT_SCHEMA = "dyec.workflow.dy_r_transcript.v1"
TRANSCRIPT_ATTRIBUTION = "complete immutable dy-r attempt transcript"
MAX_INPUT_BYTES = 64 * 1024 * 1024
MAX_LOG_BYTES = 128 * 1024 * 1024
RUNTIME_TABLES = ("config/controller_analysis_units_inputs.json",)
RUNTIME_RECEIPTS = ("config/dyec_inputs_stage_receipt.json", ".dyec/cost-context.json")
SUBMITTED_RE = re.compile(r"^Submitted (?:group )?job \S+ with external jobid ['\"]([^'\"]+)['\"]\.\s*$")
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


class ContinuationError(ValueError):
    """A named native continuation gate could not be established."""


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def checked_uuid(value: str) -> str:
    try:
        result = str(uuid.UUID(value))
    except (ValueError, AttributeError) as exc:
        raise ContinuationError("continuation_uuid_invalid") from exc
    if result != value:
        raise ContinuationError("continuation_uuid_not_canonical")
    return result


def checked_sha(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ContinuationError("continuation_sha256_invalid")
    return value


def validate_flags(values: Any) -> bool:
    """Shared validation before either public CLI entry point resolves a host."""
    get = values.get if isinstance(values, dict) else lambda key: getattr(values, key)
    if get("reuse_existing_analysis_dir") and get("input_contract") in {"analysis_inputs_json"}:
        if (not get("dry_run") or not get("reuse_local_git_ref")
                or not get("reuse_local_git_commit") or not get("analysis_lock")
                or not get("dy_command") or not get("executing_entity")):
            raise ContinuationError("preserved_inputs_proof_requires_pinned_locked_explicit_dry")
        if (get("export_trigger") != "none" or any(get(key) for key in (
                "input_staging", "replace_existing_analysis_dir",
                "pinned_source_test_override", "export_destination_s3_uri",
                "delete_on_export_success", "inputs_json", "revalidate_from_dry_attempt",
                "continue_from_dry_attempt", "expect_dry_proof_sha256", "continuation_id",
        ))):
            raise ContinuationError("preserved_inputs_proof_forbids_staging_replacement_export_and_prior_claims")
    revalidate = values.get("revalidate_from_dry_attempt") if isinstance(values, dict) else getattr(values, "revalidate_from_dry_attempt", None)
    if revalidate is not None:
        checked_uuid(revalidate)
        if (not get("dry_run") or not get("reuse_existing_analysis_dir")
                or not get("reuse_local_git_ref") or not get("reuse_local_git_commit")
                or not get("analysis_lock") or get("input_contract") != "none"
                or get("input_staging") or get("pinned_source_test_override")
                or get("export_trigger") != "none"
                or any(get(k) for k in ("continue_from_dry_attempt", "expect_dry_proof_sha256", "continuation_id"))):
            raise ContinuationError("revalidation_requires_exact_capsule_dry_without_staging_or_export")
    selected = [get(key) for key in (
        "continue_from_dry_attempt", "expect_dry_proof_sha256", "continuation_id"
    )]
    if not any(value is not None for value in selected):
        return False
    if not all(selected):
        raise ContinuationError("all_three_continuation_flags_are_required")
    checked_uuid(selected[0])
    checked_sha(selected[1])
    checked_uuid(selected[2])
    if not (get("reuse_existing_analysis_dir") and get("reuse_local_git_ref")
            and get("reuse_local_git_commit") and get("analysis_lock")):
        raise ContinuationError("continuation_requires_local_commit_reuse_and_native_lock")
    if get("input_contract") != "none" or get("input_staging"):
        raise ContinuationError("continuation_cannot_stage_inputs")
    if any(get(key) for key in (
        "dry_run", "replace_existing_analysis_dir",
        "pinned_source_test_override", "export_destination_s3_uri", "delete_on_export_success",
        "inputs_json",
    )) or get("export_trigger") != "none":
        raise ContinuationError("continuation_forbids_staging_replacement_dry_test_and_export")
    if not get("dy_command") or not get("executing_entity"):
        raise ContinuationError("continuation_requires_explicit_command_and_owner")
    return True


def _read(path: Path, *, maximum: int = MAX_INPUT_BYTES) -> dict[str, Any]:
    if path.parent.resolve() != path.parent.absolute():
        raise ContinuationError("native_receipt_parent_is_symlinked")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
        raise ContinuationError("native_receipt_not_a_bounded_regular_file")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ContinuationError("native_receipt_not_an_object")
    return value


def _write_new(path: Path, value: dict[str, Any]) -> None:
    """Publish an immutable receipt completely, without replacing another writer."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.resolve() != path.parent.absolute():
        raise ContinuationError("native_receipt_parent_is_symlinked")
    data = json.dumps(value, sort_keys=True, indent=2) + "\n"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            os.chmod(temporary, 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            os.link(temporary, path)
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temporary.unlink(missing_ok=True)


def _signed(body: dict[str, Any]) -> dict[str, Any]:
    return {**body, "receipt_sha256": digest(body)}


def _verify(value: dict[str, Any], schema: str) -> dict[str, Any]:
    if value.get("schema_version") != schema:
        raise ContinuationError("native_receipt_schema_mismatch")
    if value.get("receipt_sha256") != digest({k: v for k, v in value.items() if k != "receipt_sha256"}):
        raise ContinuationError("native_receipt_digest_mismatch")
    return value


def _run(argv: list[str]) -> str:
    result = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
    if result.returncode != 0:
        raise ContinuationError("native_observation_command_failed")
    return result.stdout.strip()


def _paths(repo: Path) -> Path:
    if (not repo.is_absolute() or repo.resolve() != repo or repo.name != "daylily-omics-analysis"
            or "analysis_results" not in repo.parts or not repo.is_dir()):
        raise ContinuationError("continuation_repo_path_invalid")
    return repo.parent


def _attempt_dir(repo: Path, attempt_id: str) -> Path:
    return _paths(repo) / ".dyec" / "workflow-attempts" / checked_uuid(attempt_id)


def _claim_dir(repo: Path, continuation_id: str) -> Path:
    return _paths(repo) / ".dyec" / "workflow-continuations" / checked_uuid(continuation_id)


def _lock_owner(repo: Path) -> dict[str, Any]:
    owner = _read(_paths(repo) / ".dayoa_agent" / "write.lock" / "owner.json")
    if (not os.environ.get("DAYOA_AGENT_ID")
            or owner.get("agent_id") != os.environ["DAYOA_AGENT_ID"]
            or owner.get("tmux_session") != os.environ.get("DAYLILY_TMUX_SESSION")
            or owner.get("operation") != "write"):
        raise ContinuationError("continuation_native_write_lock_not_owned")
    return owner


def _source(repo: Path, tag: str, expected_commit: str | None = None) -> str:
    commit = _run(["git", "-C", str(repo), "rev-parse", "HEAD"])
    # workflow launch/day-clone accept an explicit branch, tag or full SHA.
    # Resolve only that supplied identity. An ambiguous short name must be
    # qualified by the operator rather than selecting another namespace.
    if re.fullmatch(r"[0-9a-fA-F]{40}", tag):
        source_ref = tag
    elif tag.startswith(("refs/tags/", "refs/heads/")):
        source_ref = tag
    else:
        matches = []
        for ref in (f"refs/tags/{tag}", f"refs/heads/{tag}"):
            result = subprocess.run(
                ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", ref],
                capture_output=True, text=True, timeout=30, check=False,
            )
            if result.returncode == 0:
                matches.append(ref)
            elif result.returncode != 1:
                raise ContinuationError("native_observation_command_failed")
        if not matches:
            raise ContinuationError("continuation_source_ref_unresolvable")
        if len(matches) != 1:
            raise ContinuationError("continuation_source_ref_ambiguous")
        [source_ref] = matches
    tagged = _run(["git", "-C", str(repo), "rev-parse", "--verify", "--end-of-options", f"{source_ref}^{{commit}}"])
    if commit != tagged or (expected_commit is not None and commit != expected_commit):
        raise ContinuationError("continuation_source_commit_mismatch")
    if _run(["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=no"]):
        raise ContinuationError("continuation_tracked_source_dirty")
    return commit


def _runtime(request: dict[str, Any]) -> dict[str, str]:
    from daylily_ec import versioning
    from daylily_ec.version_policy import check_version, set_strict_version_checks, strict_version_checks

    set_strict_version_checks(bool(request.get("dyec_strict", strict_version_checks())))
    package_root = Path(versioning.__file__).resolve().parents[1]
    version = versioning.get_release_version()
    revision = (f"refs/tags/{version}" if strict_version_checks() else
                _run(["git", "-C", str(package_root), "rev-parse", "HEAD"]))
    commit = _source(package_root, revision)
    module_sha = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    if version != request["dyec_version"] or module_sha != request["continuation_module_sha256"]:
        check_version(False, "headnode_dyec_runtime_mismatch: "
                      f"expected_version={request['dyec_version']!r} actual_version={version!r}; "
                      f"expected_module={request['continuation_module_sha256']} actual_module={module_sha}",
                      error_type=ContinuationError)
    return {"dyec_version": version, "dyec_commit": commit}


def literal_command_argv(command: str) -> list[str]:
    if any(character in command for character in ("\n", "\r", "\x00", "$", "`")):
        raise ContinuationError("continuation_requires_literal_single_dy_r_command")
    quote = None
    for character in command:
        if character == "\\" and quote != "'":
            raise ContinuationError("continuation_shell_escaping_is_not_supported_use_literal_quotes")
        if quote is not None:
            if character == quote:
                quote = None
        elif character in {"'", '"'}:
            quote = character
        elif character in ";&|<>()*?[]{}~#":
            raise ContinuationError("continuation_shell_operators_comments_and_expansions_forbidden")
    if quote is not None:
        raise ContinuationError("continuation_command_quote_unclosed")
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    argv = list(lexer)
    index = 1 if argv and argv[0] in {"DAY_CONTAINERIZED=true", "DAY_CONTAINERIZED=false"} else 0
    if len(argv) <= index or argv[index] != "dy-r" or any(token and set(token) <= set(";&|<>") for token in argv):
        raise ContinuationError("continuation_requires_literal_single_dy_r_command")
    return argv


def command_argv(command: str, *, dry: bool) -> list[str]:
    argv = literal_command_argv(command)
    index = 1 if argv[0].startswith("DAY_CONTAINERIZED=") else 0
    dry_flags = [token for token in argv[index + 1:] if token == "--dry-run"
                 or (token.startswith("-") and not token.startswith("--") and "n" in token[1:])]
    if dry_flags != (["-n"] if dry else []):
        raise ContinuationError("continuation_requires_exactly_one_standalone_dry_flag")
    return argv


def _file(repo: Path, relative: str, role: str) -> dict[str, Any]:
    path = repo / relative
    if path.parent.resolve() != path.parent.absolute() or not path.resolve().is_relative_to(repo):
        raise ContinuationError("capsule_input_link_or_external_path")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_INPUT_BYTES:
        raise ContinuationError("capsule_input_not_a_bounded_regular_file")
    return {"relative_path": relative, "role": role, "size_bytes": info.st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _explicit_inputs(argv: list[str]) -> set[str]:
    result = set()
    for index, token in enumerate(argv):
        if token == "--inputs-json":
            if index + 1 == len(argv):
                raise ContinuationError("capsule_inputs_json_argument_missing")
            result.add(argv[index + 1])
        elif token.startswith("--inputs-json="):
            result.add(token.split("=", 1)[1])
        elif token in {"--config", "--configfile", "--configfiles"} or token.startswith(("--config=", "--configfile=", "--configfiles=")):
            raise ContinuationError("legacy_config_arguments_retired_use_inputs_json")
    if result != {"config/controller_analysis_units_inputs.json"}:
        raise ContinuationError("capsule_requires_canonical_in_clone_inputs_json")
    return result


def _inventory(repo: Path, argv: list[str]) -> dict[str, Any]:
    explicit = _explicit_inputs(argv)
    candidates = set(RUNTIME_TABLES) | set(RUNTIME_RECEIPTS) | explicit
    files = []
    absent = []
    for relative in sorted(candidates):
        path = repo / relative
        if not path.exists() and not path.is_symlink():
            if relative in explicit or relative == ".dyec/cost-context.json":
                raise ContinuationError("capsule_explicit_input_missing")
            absent.append(relative)
        else:
            files.append(_file(repo, relative, "runtime_config" if relative in explicit else "staged_input"))
    links = []
    directory = repo / "config" / "run_dir_links"
    if directory.exists() or directory.is_symlink():
        if directory.is_symlink() or not directory.is_dir():
            raise ContinuationError("capsule_run_projection_directory_invalid")
        entries = sorted(directory.iterdir())
        if len(entries) > 1024:
            raise ContinuationError("capsule_run_projection_limit_exceeded")
        for path in entries:
            if not path.is_symlink() or not path.is_dir() or path.resolve().is_relative_to(repo):
                raise ContinuationError("capsule_run_projection_invalid")
            links.append({"relative_path": path.relative_to(repo).as_posix(), "target": str(path.resolve())})
    return {"files": files, "links": links, "absent_runtime_paths": absent}


def _environment() -> dict[str, str | None]:
    # These are execution settings only; never capture the ambient environment.
    return {key: os.environ.get(key) for key in (
        "DAY_ROOT", "DAY_PROFILE", "DAY_PROFILE_DIR", "DAY_CONTAINERIZED",
        "DYEC_CLUSTER_BUDGET_NAME", "DYEC_COST_CENTER_NAME", "DYEC_COST_CONTEXT_SHA256",
        "DAY_PASS_ON_BUDGET_EXCEEDED",
        "DAYOA_ANALYSIS_LOCK_LIFECYCLE",
    )}


def _status(repo: Path) -> dict[str, Any]:
    return read_execution_status(repo / "status.json", repo_path=str(repo), analysis_root=str(_paths(repo)))


def _selected(repo: Path, attempt_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    status = _status(repo)
    matches = [row for row in status["attempts"] if row["attempt_id"] == checked_uuid(attempt_id)]
    if len(matches) != 1 or not isinstance(matches[0].get("controller"), dict):
        raise ContinuationError("continuation_exact_native_attempt_missing")
    attempt = controller_attempt(status, attempt_id=attempt_id, session_name=matches[0]["controller"]["session_name"])
    return status, attempt


def _scheduler(repo: Path) -> dict[str, Any]:
    """Exact-root active-job attribution; disappearing/unreadable rows stay unknown."""
    result = {"available": False, "complete": False, "attribution": "single squeue identity/workdir snapshot filtered to exact analysis root",
              "observed_at": now(), "job_ids": [], "reason_code": None}
    try:
        # One scheduler response contains identity and workdir together. Comparing
        # two cluster-wide inventories rejected idle capsules whenever unrelated
        # workflows submitted or finished jobs between the observations.
        snapshot = _run(["squeue", "--noheader", "--format=%i|%Z"])
        if len(snapshot.encode("utf-8")) > MAX_INPUT_BYTES:
            raise ContinuationError("scheduler_inventory_exceeds_bound")
        seen = set()
        for line in snapshot.splitlines():
            fields = line.split("|", 1)
            if len(fields) != 2:
                raise ContinuationError("scheduler_workdir_unavailable")
            job_id, workdir = (field.strip() for field in fields)
            if re.fullmatch(r"[0-9]+(?:_[0-9]+|_\[[0-9,%-]+\])?", job_id) is None or job_id in seen:
                raise ContinuationError("scheduler_job_identity_invalid")
            seen.add(job_id)
            if not Path(workdir).is_absolute():
                raise ContinuationError("scheduler_workdir_unavailable")
            if Path(workdir).resolve().is_relative_to(repo.parent):
                result["job_ids"].append(job_id)
        result.update(available=True, complete=True)
    except (ContinuationError, OSError, subprocess.SubprocessError) as exc:
        result["reason_code"] = str(exc) if isinstance(exc, ContinuationError) else "scheduler_observation_unavailable"
    return result


def freeze(repo: Path, attempt_id: str, request: dict[str, Any]) -> None:
    _lock_owner(repo)
    status, attempt = _selected(repo, attempt_id)
    binding = request["launch_settings"].get("results_binding")
    storage_scope = binding["cluster_name"] if binding else request["executing_entity"]
    if (status["attempts"][-1] != attempt or attempt["mode"] != "dry_run"
            or attempt["state"] != "running"
            or repo.parent.name != request["analysis_id"]
            or repo.parent.parent.name != storage_scope
            or (binding and repo.parent.parent != Path(binding["fsx_path"]))):
        raise ContinuationError("capsule_native_dry_attempt_or_root_mismatch")
    revalidation = request.get("revalidate_from_dry_attempt")
    if revalidation:
        prior_status, prior = _selected(repo, checked_uuid(revalidation))
        if prior["mode"] != "dry_run" or any(value != 0 for value in attempt_exit_codes(prior).values()):
            raise ContinuationError("revalidation_requires_successful_native_dry")
        proof = _verify(_read(_attempt_dir(repo, revalidation) / "dry-proof.json"), DRY_PROOF_SCHEMA)
        if proof["dry_attempt_sha256"] != digest(prior):
            raise ContinuationError("revalidation_prior_dry_attempt_changed")
        if proof.get("reason_codes") not in ([], ["dry_exact_root_scheduler_not_idle"]):
            raise ContinuationError("revalidation_prior_proof_requires_separate_recovery")
        old = _read(_attempt_dir(repo, revalidation) / "capsule.json")
        if _submitted_transcript(repo, prior, old) != proof["submitted_jobs"]:
            raise ContinuationError("revalidation_prior_dry_transcript_changed")
        if proof["capsule_sha256"] != digest(old) or proof["capsule"] != old:
            raise ContinuationError("revalidation_prior_capsule_digest_mismatch")
        if proof["submitted_jobs"].get("submitted_count") != 0 or not proof["submitted_jobs"].get("complete"):
            raise ContinuationError("revalidation_prior_dry_submission_evidence_missing")
        prior_index = prior_status["attempts"].index(prior)
        for intervening in prior_status["attempts"][prior_index + 1:-1]:
            codes = attempt_exit_codes(intervening)
            if (intervening["state"] == "running" or codes["controller_exit_code"] in (None, 0)
                    or codes["day_run_exit_code"] is not None or codes["snakemake_exit_code"] is not None):
                raise ContinuationError("revalidation_intervening_workflow_requires_separate_recovery")
        for key, value in {**request["target"], "analysis_id": request["analysis_id"],
                           "executing_entity": request["executing_entity"], "dayoa_tag": request["dayoa_tag"],
                           "dayoa_commit": request["dayoa_commit"], "launch_settings": request["launch_settings"]}.items():
            if old[key] != value:
                raise ContinuationError("revalidation_changed_capsule_identity_or_settings")
        if command_argv(request["dy_command"], dry=True) != old["effective_dry_argv"]:
            raise ContinuationError("revalidation_changed_effective_dry_command")
        _unchanged(repo, old, check_environment=True)
        scheduler = _scheduler(repo)
        if not scheduler["available"] or not scheduler["complete"] or scheduler["job_ids"]:
            raise ContinuationError("revalidation_exact_root_scheduler_not_idle")
        request = {**request, "input_contract": old["input_contract"],
                   "input_materialization": "dayoa.settings_materialization.v1" if any(row.get("transformation") == "configuration_materialization" for row in old["supplied_inputs"]) else None,
                   "source_inputs": {row["relative_path"]: row["supplied_sha256"] for row in old["supplied_inputs"]}}
    if request["input_contract"] not in {"analysis_inputs_json"}:
        raise ContinuationError("dry_proof_input_contract_unsupported")
    argv = command_argv(request["dy_command"], dry=True)
    live = list(argv)
    live.remove("-n")
    source = _source(repo, request["dayoa_tag"])
    inventory = _inventory(repo, argv)
    staged = {row["relative_path"]: row["sha256"] for row in inventory["files"]}
    relationships = []
    for relative, supplied_sha in sorted(request["source_inputs"].items()):
        checked_sha(supplied_sha)
        if relative not in staged:
            raise ContinuationError("capsule_supplied_input_not_staged")
        materialized = relative == "config/controller_analysis_units_inputs.json" and request.get("input_materialization") == "dayoa.settings_materialization.v1"
        if not materialized and staged[relative] != supplied_sha:
            raise ContinuationError("capsule_supplied_input_digest_mismatch")
        relationships.append({"relative_path": relative, "supplied_sha256": supplied_sha,
                              "staged_sha256": staged[relative],
                              "transformation": "configuration_materialization" if materialized else "identity"})
    required = {"config/controller_analysis_units_inputs.json", "config/dyec_inputs_stage_receipt.json"}
    if not required.issubset(staged):
        raise ContinuationError("capsule_input_contract_incomplete")
    capsule = {"schema_version": CAPSULE_SCHEMA, "analysis_root": str(repo.parent), "repo_path": str(repo),
               "analysis_id": request["analysis_id"], "executing_entity": request["executing_entity"],
               **_runtime(request), "dayoa_tag": request["dayoa_tag"], "dayoa_commit": source,
               **request["target"], "input_contract": request["input_contract"],
               "revalidated_from_dry_attempt": revalidation,
               "effective_dry_argv": argv, "effective_live_argv": live,
               "launch_settings": request["launch_settings"], "launch_environment": _environment(),
               "supplied_inputs": relationships, **inventory}
    _write_new(_attempt_dir(repo, attempt_id) / "capsule.json", capsule)


def _unchanged(repo: Path, capsule: dict[str, Any], *, check_environment: bool = False) -> None:
    _source(repo, capsule["dayoa_tag"], capsule["dayoa_commit"])
    inventory = _inventory(repo, capsule["effective_dry_argv"])
    if any(inventory[key] != capsule[key] for key in inventory):
        raise ContinuationError("capsule_inputs_or_projection_changed")
    if check_environment and _environment() != capsule["launch_environment"]:
        raise ContinuationError("capsule_execution_environment_changed")


def begin_transcript(repo: Path, attempt_id: str) -> Path:
    """Declare exactly one capture before direct dy-r dispatch, outside DayOA."""
    _lock_owner(repo)
    status, attempt = _selected(repo, attempt_id)
    if status["attempts"][-1] != attempt or attempt["state"] != "running":
        raise ContinuationError("transcript_requires_current_running_attempt")
    argv = shlex.split(attempt["requested_command"])
    directory = _attempt_dir(repo, attempt_id)
    partial = directory / "dy-r.transcript.partial"
    _write_new(directory / "transcript-start.json", _signed({
        "schema_version": TRANSCRIPT_START_SCHEMA, "attempt_id": attempt_id,
        "repo_path": str(repo), "mode": attempt["mode"], "command": attempt["requested_command"], "argv": argv,
        "started_at": now(), "partial_path": str(partial),
    }))
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    return partial


def seal_transcript(repo: Path, attempt_id: str, exit_code: int, capture_exit_code: int) -> None:
    """Publish an independent bounded snapshot after direct dy-r returns."""
    _lock_owner(repo)
    status, attempt = _selected(repo, attempt_id)
    directory = _attempt_dir(repo, attempt_id)
    start = _verify(_read(directory / "transcript-start.json"), TRANSCRIPT_START_SCHEMA)
    if (status["attempts"][-1] != attempt or start["attempt_id"] != attempt_id
            or start["repo_path"] != str(repo) or start["command"] != attempt["requested_command"]
            or start["mode"] != attempt["mode"] or start["argv"] != shlex.split(attempt["requested_command"])
            or any(isinstance(value, bool) or not isinstance(value, int) for value in (exit_code, capture_exit_code))):
        raise ContinuationError("transcript_finish_binding_mismatch")
    if capture_exit_code != 0:
        raise ContinuationError("transcript_capture_failed")
    partial = directory / "dy-r.transcript.partial"
    final = directory / "dy-r.transcript.log"
    if start["partial_path"] != str(partial):
        raise ContinuationError("transcript_partial_path_mismatch")
    # Descendants may retain the writable original FD after dy-r returns.
    # Read a bounded prefix and publish a separate inode; never link/rename it.
    descriptor = os.open(partial, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_LOG_BYTES:
            raise ContinuationError("transcript_not_a_bounded_regular_file")
        content = handle.read(info.st_size)
    if len(content) != info.st_size:
        raise ContinuationError("transcript_snapshot_truncated")
    with tempfile.NamedTemporaryFile(mode="wb", dir=directory, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            os.chmod(temporary, 0o400)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            os.link(temporary, final)
            directory_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temporary.unlink(missing_ok=True)
    _write_new(directory / "transcript.json", _signed({
        "schema_version": TRANSCRIPT_SCHEMA, "attempt_id": attempt_id,
        "repo_path": str(repo), "mode": start["mode"], "command": start["command"], "argv": start["argv"],
        "started_at": start["started_at"], "completed_at": now(), "exit_code": exit_code,
        "capture_exit_code": capture_exit_code, "complete": True,
        "start_receipt_sha256": start["receipt_sha256"], "path": str(final),
        "sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content),
    }))


def _timestamp_value(value: str) -> datetime:
    if not isinstance(value, str):
        raise ContinuationError("transcript_timestamp_missing")
    point = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if point.tzinfo is None:
        raise ContinuationError("transcript_timestamp_not_timezone_bound")
    return point


def _at_or_before_native_timestamp(point: datetime, value: str) -> bool:
    """DayOA's whole-second native stamps represent a truncated second interval."""
    native = _timestamp_value(value)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})", value):
        return point < native + timedelta(seconds=1)
    # Fractional native receipts retain their existing exact ordering contract.
    return point <= native


def validated_transcript(repo: Path, attempt: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
    """Read only a complete sealed capture bound to this exact terminal attempt."""
    if attempt.get("state") not in {"succeeded", "failed"}:
        raise ContinuationError("transcript_native_attempt_not_terminal")
    directory = _attempt_dir(repo, attempt["attempt_id"])
    start = _verify(_read(directory / "transcript-start.json"), TRANSCRIPT_START_SCHEMA)
    receipt = _verify(_read(directory / "transcript.json"), TRANSCRIPT_SCHEMA)
    log = directory / "dy-r.transcript.log"
    if (receipt.get("complete") is not True or receipt.get("capture_exit_code") != 0
            or isinstance(receipt.get("capture_exit_code"), bool)
            or receipt.get("attempt_id") != attempt["attempt_id"]
            or receipt.get("repo_path") != str(repo) or receipt.get("path") != str(log)
            or receipt.get("command") != attempt["requested_command"]
            or receipt.get("mode") != attempt["mode"]
            or shlex.split(receipt["command"]) != receipt["argv"]
            or receipt.get("exit_code") != attempt["day_run"]["exit_code"]
            or isinstance(receipt.get("exit_code"), bool) or not isinstance(receipt.get("exit_code"), int)
            or receipt.get("start_receipt_sha256") != start["receipt_sha256"]
            or any(receipt.get(key) != start.get(key) for key in ("attempt_id", "repo_path", "mode", "command", "argv", "started_at"))):
        raise ContinuationError("dry_transcript_binding_incomplete_or_mismatched")
    capture_start = _timestamp_value(receipt["started_at"])
    capture_end = _timestamp_value(receipt["completed_at"])
    if not (_timestamp_value(attempt["started_at"]) <= capture_start <= capture_end
            and _at_or_before_native_timestamp(capture_start, attempt["day_run"]["started_at"])
            and _timestamp_value(attempt["day_run"]["started_at"]) <= _timestamp_value(attempt["day_run"]["completed_at"])
            <= capture_end
            and _at_or_before_native_timestamp(capture_end, attempt["completed_at"])):
        raise ContinuationError("dry_transcript_timestamps_not_complete")
    info = log.lstat()
    if (log.parent.resolve() != log.parent.absolute() or not stat.S_ISREG(info.st_mode)
            or not 0 < info.st_size <= MAX_LOG_BYTES or info.st_size != receipt["bytes"]
            or isinstance(receipt["bytes"], bool) or not isinstance(receipt["bytes"], int)):
        raise ContinuationError("dry_transcript_unavailable_or_exceeds_bound")
    content = log.read_bytes()
    if hashlib.sha256(content).hexdigest() != receipt["sha256"]:
        raise ContinuationError("dry_transcript_changed_after_seal")
    content.decode("utf-8")
    return receipt, content


def _submitted_transcript(repo: Path, attempt: dict[str, Any], capsule: dict[str, Any]) -> dict[str, Any]:
    receipt, content = validated_transcript(repo, attempt)
    if attempt["mode"] != "dry_run" or command_argv(receipt["command"], dry=True) != capsule["effective_dry_argv"]:
        raise ContinuationError("dry_transcript_command_capsule_mismatch")
    log = Path(receipt["path"])
    lines = [ANSI_RE.sub("", line).strip() for line in content.decode("utf-8").splitlines()]
    completed = [line for line in lines if line.startswith("This was a dry-run (flag -n).")
                 or line == "Nothing to be done (all requested files are present and up to date)."]
    if len(completed) != 1:
        raise ContinuationError("dry_transcript_engine_completion_missing_or_ambiguous")
    job_ids = []
    for line in lines:
        match = SUBMITTED_RE.fullmatch(line)
        if match:
            job_ids.append(match.group(1))
        elif re.search(r"\bSubmitted\s+(?:\w+\s+)?job\b", line):
            raise ContinuationError("dry_transcript_submission_record_ambiguous")
    return {"available": True, "attribution": TRANSCRIPT_ATTRIBUTION,
            "log_path": str(log), "log_sha256": receipt["sha256"], "complete": True,
            "transcript_receipt_sha256": receipt["receipt_sha256"],
            "submitted_count": len(job_ids), "job_ids": job_ids}


def finish_dry(repo: Path, attempt_id: str, target_path: Path) -> dict[str, Any]:
    _lock_owner(repo)
    status, attempt = _selected(repo, attempt_id)
    capsule = _read(_attempt_dir(repo, attempt_id) / "capsule.json")
    target = _read(target_path)
    reasons = []
    if target.get("status_attempt_id") != attempt_id or target.get("cwd") != str(repo):
        raise ContinuationError("dry_controller_target_mismatch")
    if attempt["mode"] != "dry_run" or status["attempts"][-1] != attempt:
        reasons.append("dry_attempt_is_not_latest_native_dry_run")
    from daylily_ec.workflow_reconciliation import reconciled_running_attempts
    reconciliations = reconciled_running_attempts(repo, status)
    if reconciliations is None:
        reasons.append("another_native_attempt_is_still_running")
    codes = attempt_exit_codes(attempt)
    exits = {"controller": codes["controller_exit_code"], "day_run": codes["day_run_exit_code"], "snakemake": codes["snakemake_exit_code"]}
    if any(code != 0 or isinstance(code, bool) for code in exits.values()):
        reasons.append("dry_exit_codes_not_all_zero")
    try:
        _unchanged(repo, capsule, check_environment=True)
    except (ContinuationError, OSError):
        reasons.append("capsule_changed_during_dry_run")
    submitted = {"available": False, "attribution": TRANSCRIPT_ATTRIBUTION,
                 "log_path": str(_attempt_dir(repo, attempt_id) / "dy-r.transcript.log"), "log_sha256": None,
                 "submitted_count": None, "job_ids": [], "complete": False}
    try:
        submitted = _submitted_transcript(repo, attempt, capsule)
    except (ContinuationError, OSError, UnicodeError, ValueError, KeyError, TypeError):
        reasons.append("dry_submitted_jobs_unavailable")
    if submitted["submitted_count"] != 0:
        reasons.append("dry_submitted_jobs_not_zero")
    inactive = all(attempt[key]["state"] in {"succeeded", "failed"} for key in ("controller", "day_run", "snakemake"))
    if not inactive:
        reasons.append("dry_native_execution_not_terminal")
    scheduler = _scheduler(repo)
    if not scheduler["available"] or not scheduler["complete"] or scheduler["job_ids"]:
        reasons.append("dry_exact_root_scheduler_not_idle")
    proof = _signed({"schema_version": DRY_PROOF_SCHEMA, "observed_at": now(),
                     "analysis_root": str(repo.parent), "repo_path": str(repo),
                     "dry_attempt_id": attempt_id, "dry_controller_target": target,
                     "status_path": str(repo / "status.json"), "dry_attempt_sha256": digest(attempt),
                     "mode": attempt["mode"], "exit_codes": exits, "capsule": capsule,
                     "capsule_sha256": digest(capsule), "submitted_jobs": submitted,
                     "controller_inactive": inactive, "scheduler_observation": scheduler,
                     "eligible": not reasons, "reason_codes": reasons,
                     "reconciled_attempts": reconciliations or []})
    _write_new(_attempt_dir(repo, attempt_id) / "dry-proof.json", proof)
    return proof


def _validate_dry(repo: Path, request: dict[str, Any], *, live_attempt: str | None = None,
                  check_environment: bool = False) -> dict[str, Any]:
    proof = _verify(_read(_attempt_dir(repo, request["dry_attempt_id"]) / "dry-proof.json"), DRY_PROOF_SCHEMA)
    if proof["receipt_sha256"] != request["dry_proof_sha256"] or proof.get("eligible") is not True:
        raise ContinuationError("continuation_dry_proof_not_eligible_or_digest_mismatch")
    capsule = proof["capsule"]
    if proof["capsule_sha256"] != digest(capsule) or capsule != _read(_attempt_dir(repo, request["dry_attempt_id"]) / "capsule.json"):
        raise ContinuationError("continuation_capsule_digest_mismatch")
    status, dry = _selected(repo, request["dry_attempt_id"])
    from daylily_ec.workflow_reconciliation import reconciled_running_attempts
    reconciliations = reconciled_running_attempts(repo, status, excluded_attempt_id=live_attempt)
    if reconciliations is None or reconciliations != proof.get("reconciled_attempts", []):
        raise ContinuationError("continuation_unreconciled_attempt_or_reconciliation_changed")
    if digest(dry) != proof["dry_attempt_sha256"]:
        raise ContinuationError("continuation_terminal_dry_attempt_changed")
    if live_attempt is None:
        if status["attempts"][-1] != dry:
            raise ContinuationError("continuation_intervening_native_attempt")
    elif (len(status["attempts"]) < 2 or status["attempts"][-2] != dry
          or status["attempts"][-1]["attempt_id"] != live_attempt
          or status["attempts"][-1]["mode"] != "live"):
        raise ContinuationError("continuation_live_attempt_not_immediately_after_dry")
    if capsule["analysis_root"] != str(repo.parent) or capsule["repo_path"] != str(repo):
        raise ContinuationError("continuation_capsule_root_mismatch")
    for key in ("analysis_id", "executing_entity", "dayoa_tag", "launch_settings"):
        if capsule[key] != request[key]:
            raise ContinuationError("continuation_requested_identity_or_settings_changed")
    if capsule["dayoa_commit"] != request["dayoa_commit"]:
        raise ContinuationError("continuation_requested_source_changed")
    for key, value in {**request["target"], **_runtime(request)}.items():
        if capsule[key] != value:
            raise ContinuationError("continuation_target_or_runtime_changed")
    if command_argv(request["dy_command"], dry=False) != capsule["effective_live_argv"]:
        raise ContinuationError("continuation_effective_command_changed")
    _unchanged(repo, capsule, check_environment=check_environment)
    if _submitted_transcript(repo, dry, capsule) != proof["submitted_jobs"]:
        raise ContinuationError("continuation_dry_transcript_changed")
    scheduler = _scheduler(repo)
    if not scheduler["available"] or not scheduler["complete"] or scheduler["job_ids"]:
        raise ContinuationError("continuation_exact_root_scheduler_not_idle")
    return proof


def claim(repo: Path, request: dict[str, Any]) -> dict[str, Any] | None:
    """Claim one intent before creating tmux; exact duplicates never launch again."""
    directory = _claim_dir(repo, request["continuation_id"])
    request_sha = digest(request)
    lock = repo.parent / ".dayoa_agent" / "write.lock"
    if not directory.exists() and (lock.exists() or lock.is_symlink()):
        raise ContinuationError("continuation_native_write_lock_occupied_before_claim")
    try:
        directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.parent.resolve() != directory.parent.absolute():
            raise ContinuationError("continuation_claim_parent_is_symlinked")
        directory.mkdir(mode=0o700)
    except FileExistsError:
        existing = _verify(_read(directory / "claim.json"), CLAIM_SCHEMA)
        if existing["request_sha256"] != request_sha or existing["request"] != request:
            raise ContinuationError("continuation_id_already_claimed_for_different_request")
        if not (directory / "receipt.json").is_file():
            if (directory / "pending.json").is_file():
                return _verify(_read(directory / "pending.json"), PENDING_SCHEMA)
            raise ContinuationError("continuation_claim_requires_reconciliation_no_relaunch")
        return _verify(_read(directory / "receipt.json"), CONTINUATION_SCHEMA)
    _write_new(directory / "claim.json", _signed({"schema_version": CLAIM_SCHEMA,
               "continuation_id": request["continuation_id"], "request_sha256": request_sha,
               "request": request, "claimed_at": now(), "status": "CLAIMED"}))
    return None


def validate_before_start(repo: Path, request: dict[str, Any]) -> None:
    _lock_owner(repo)
    existing = _verify(_read(_claim_dir(repo, request["continuation_id"]) / "claim.json"), CLAIM_SCHEMA)
    if existing["request_sha256"] != digest(request) or existing["request"] != request:
        raise ContinuationError("continuation_claim_request_mismatch")
    if (_claim_dir(repo, request["continuation_id"]) / "receipt.json").exists():
        raise ContinuationError("continuation_already_accepted_no_second_controller")
    _validate_dry(repo, request)


def stage_pending(repo: Path, attempt_id: str, request: dict[str, Any], target_path: Path) -> None:
    _lock_owner(repo)
    _validate_dry(repo, request, live_attempt=attempt_id)
    target = _read(target_path)
    if target.get("status_attempt_id") != attempt_id or target.get("cwd") != str(repo):
        raise ContinuationError("continuation_live_controller_target_mismatch")
    pending = _signed({"schema_version": PENDING_SCHEMA, "continuation_id": request["continuation_id"],
                       "request_sha256": digest(request), "dry_attempt_id": request["dry_attempt_id"],
                       "dry_proof_sha256": request["dry_proof_sha256"], "live_controller_target": target,
                       "live_attempt_id": attempt_id, "observed_at": now(), "status": "PENDING",
                       "accepted": False, "reason_code": "activation_and_final_capsule_validation_pending"})
    _write_new(_attempt_dir(repo, attempt_id) / "continuation-pending.json", pending)
    _write_new(_claim_dir(repo, request["continuation_id"]) / "pending.json", pending)


def accept(repo: Path, attempt_id: str, request: dict[str, Any], target_path: Path) -> dict[str, Any]:
    owner = _lock_owner(repo)
    proof = _validate_dry(repo, request, live_attempt=attempt_id, check_environment=True)
    target = _read(target_path)
    if target.get("status_attempt_id") != attempt_id or target.get("cwd") != str(repo):
        raise ContinuationError("continuation_live_controller_target_mismatch")
    pending = _verify(_read(_claim_dir(repo, request["continuation_id"]) / "pending.json"), PENDING_SCHEMA)
    if pending["live_controller_target"] != target or pending["request_sha256"] != digest(request):
        raise ContinuationError("continuation_pending_controller_mismatch")
    receipt = _signed({"schema_version": CONTINUATION_SCHEMA, "continuation_id": request["continuation_id"],
                       "request_sha256": digest(request), "dry_attempt_id": request["dry_attempt_id"],
                       "dry_proof_sha256": proof["receipt_sha256"], "capsule_sha256": proof["capsule_sha256"],
                       "live_controller_target": target, "live_attempt_id": attempt_id,
                       "effective_live_argv": proof["capsule"]["effective_live_argv"], "validated_at": now(),
                       "lock_owner": owner, "input_staging": False, "clone_created": False,
                       "source_fetched": False, "status": "ACCEPTED"})
    _write_new(_attempt_dir(repo, attempt_id) / "continuation.json", receipt)
    _write_new(_claim_dir(repo, request["continuation_id"]) / "receipt.json", receipt)
    return receipt


def attempt_receipts(repo: Path, attempt_id: str) -> dict[str, Any]:
    """Read only this selected attempt; missing proof stays explicitly null."""
    directory = _attempt_dir(repo, attempt_id)
    result = {"dry_run_proof": None, "continuation_receipt": None, "continuation_pending": None}
    for key, name, schema in (("dry_run_proof", "dry-proof.json", DRY_PROOF_SCHEMA),
                              ("continuation_receipt", "continuation.json", CONTINUATION_SCHEMA)):
        path = directory / name
        if path.exists() or path.is_symlink():
            receipt = _verify(_read(path), schema)
            identity_key = "dry_attempt_id" if key == "dry_run_proof" else "live_attempt_id"
            if receipt.get(identity_key) != attempt_id:
                raise ContinuationError("native_subreceipt_attempt_mismatch")
            result[key] = receipt
    pending_path = directory / "continuation-pending.json"
    if result["continuation_receipt"] is None and (pending_path.exists() or pending_path.is_symlink()):
        pending = _verify(_read(pending_path), PENDING_SCHEMA)
        if pending.get("live_attempt_id") != attempt_id:
            raise ContinuationError("native_pending_receipt_attempt_mismatch")
        result["continuation_pending"] = pending
    return result


def continuation_readiness(repo: Path, attempt_id: str, proof: dict[str, Any] | None) -> dict[str, Any]:
    """A current observation, never a reservation or a substitute for acquisition."""
    reason = None
    if proof is None:
        reason = "dry_proof_unavailable"
    elif proof.get("eligible") is not True:
        reason = "dry_proof_ineligible"
    else:
        status, attempt = _selected(repo, attempt_id)
        if status["attempts"][-1] != attempt:
            reason = "dry_attempt_not_latest"
        elif proof["dry_attempt_sha256"] != digest(attempt):
            reason = "dry_attempt_changed"
        else:
            try:
                if _submitted_transcript(repo, attempt, proof["capsule"]) != proof["submitted_jobs"]:
                    raise ContinuationError("dry_transcript_changed")
            except (ContinuationError, OSError, UnicodeError, ValueError, TypeError, KeyError):
                reason = "dry_transcript_unavailable_or_changed"
            lock = repo.parent / ".dayoa_agent" / "write.lock"
            if reason is None and (lock.exists() or lock.is_symlink()):
                reason = "analysis_write_lock_present"
    return {"ready": reason is None, "reason_code": reason, "observed_at": now(),
            "semantics": "observation_only_native_lock_acquisition_and_validation_remain_authoritative"}


def emit_launch(repo: Path, request: dict[str, Any], receipt: dict[str, Any]) -> None:
    target = receipt["live_controller_target"]
    if receipt["request_sha256"] != digest(request) or target["cwd"] != str(repo):
        raise ContinuationError("continuation_launch_receipt_mismatch")
    marker = "__DYEC_CONTINUATION_RECEIPT__" if receipt["schema_version"] == CONTINUATION_SCHEMA else "__DYEC_CONTINUATION_PENDING__"
    markers = {"__DAYLILY_SESSION__": request["session_name"],
               "__DAYLILY_TMUX_SESSION__": target["controller_id"],
               "__DAYLILY_RUN_DIR__": request["run_dir"], "__DAYLILY_REPO_PATH__": str(repo),
               "__DAYLILY_DY_COMMAND__": request["dy_command"],
               "__DYEC_COST_CONTEXT__": json.dumps(request["launch_settings"]["cost_context"], separators=(",", ":")),
               "__DYEC_WORKFLOW_TARGET__": json.dumps(request["target"], separators=(",", ":")),
               "__DYEC_CONTROLLER_TARGET__": json.dumps(target, separators=(",", ":")),
               marker: json.dumps(receipt, separators=(",", ":"))}
    for key, value in markers.items():
        print(key + "=" + value)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("claim", "validate", "stage-pending", "accept", "freeze", "finish-dry", "begin-transcript", "seal-transcript", "emit"))
    parser.add_argument("--repo-path", type=Path, required=True)
    parser.add_argument("--request-json", required=True)
    parser.add_argument("--attempt-id")
    parser.add_argument("--controller-target", type=Path)
    parser.add_argument("--exit-code", type=int)
    parser.add_argument("--capture-exit-code", type=int)
    args = parser.parse_args()
    try:
        request = json.loads(args.request_json)
        _paths(args.repo_path)
        if args.action == "claim":
            receipt = claim(args.repo_path, request)
            if receipt is None:
                print("__DYEC_CONTINUATION_CLAIM__=NEW")
            else:
                emit_launch(args.repo_path, request, receipt)
        elif args.action == "validate":
            validate_before_start(args.repo_path, request)
        elif args.action == "freeze":
            freeze(args.repo_path, checked_uuid(args.attempt_id), request)
        elif args.action == "begin-transcript":
            print(begin_transcript(args.repo_path, checked_uuid(args.attempt_id)))
        elif args.action == "seal-transcript":
            seal_transcript(args.repo_path, checked_uuid(args.attempt_id), args.exit_code, args.capture_exit_code)
        elif args.action == "finish-dry":
            proof = finish_dry(args.repo_path, checked_uuid(args.attempt_id), args.controller_target)
            print(json.dumps({"eligible": proof["eligible"], "reason_codes": proof["reason_codes"], "receipt_sha256": proof["receipt_sha256"]}, sort_keys=True))
        elif args.action == "accept":
            accept(args.repo_path, checked_uuid(args.attempt_id), request, args.controller_target)
        elif args.action == "stage-pending":
            stage_pending(args.repo_path, checked_uuid(args.attempt_id), request, args.controller_target)
        else:
            directory = _claim_dir(args.repo_path, request["continuation_id"])
            if (directory / "receipt.json").is_file():
                receipt = _verify(_read(directory / "receipt.json"), CONTINUATION_SCHEMA)
            else:
                receipt = _verify(_read(directory / "pending.json"), PENDING_SCHEMA)
            emit_launch(args.repo_path, request, receipt)
    except (ContinuationError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        code = str(exc) if isinstance(exc, ContinuationError) else "native_continuation_evidence_unavailable"
        print("__DAYLILY_ERROR__=" + code, file=sys.stderr)
        return 28
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
