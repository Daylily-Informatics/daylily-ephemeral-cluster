"""Post-run evidence never substitutes for native workflow/output acceptance."""

import json
from pathlib import Path

import pytest

from daylily_ec.workflow_postrun import (
    read_checks, read_only_source, readable_summary, receipt_path, record_check,
)

ATTEMPT = "00000000-0000-4000-8000-333333333333"


@pytest.fixture
def check(tmp_path):
    repo = tmp_path / "analysis" / "daylily-omics-analysis"
    repo.mkdir(parents=True)
    return dict(repo_path=repo, attempt_id=ATTEMPT, phase="after workflow return",
                reason="immutable_source_verified", check_rc=0, paths=[],
                allowed_paths=["gatheredall.dragen_all_callers"], source_ref="19.0.55",
                expected_commit="a" * 40, actual_commit="a" * 40,
                checker={"version": "21.0.51", "commit": "c" * 40},
                native={"version": "21.0.49", "commit": "d" * 40},
                workflow_rc=0, controller_rc=0)


def test_version_difference_is_warning_with_both_identities_and_no_false_qualification(check):
    record = record_check(**check)
    assert record["status"] == "WARN"
    assert record["exit_code_after_source_check"] == 0
    assert record["warnings"][0]["code"] == "dyec_version_mismatch"
    assert record["checker"] == check["checker"]
    assert record["native_dyec"] == check["native"]
    assert "output acceptance remains" in record["scope"]


@pytest.mark.parametrize("failure", ["missing_required_output", "corrupt_required_output"])
def test_native_output_failure_is_still_failed_even_with_clean_source_and_version_warning(check, failure):
    # The genuine engine/required-product failure is an input to this reporting
    # boundary. It must not be reclassified by a clean Git tree or version drift.
    record = record_check(**{**check, "workflow_rc": 1, "controller_rc": 1})
    payload = {"state": "FAILED", "terminal": {"controller_exit_code": 1,
               "day_run_exit_code": 1, "snakemake_exit_code": 1,
               "failure_markers": [{"marker": failure}]},
               "source_checks": read_checks(check["repo_path"], ATTEMPT)}
    assert record["exit_code_after_source_check"] == 1
    summary = "\n".join(readable_summary(payload))
    assert "analysis: FAILED" in summary
    assert "Post-run source check: WARN" in summary
    assert payload["terminal"]["failure_markers"][0]["marker"] == failure


def test_dirty_source_readable_summary_distinguishes_successful_analysis_from_rc25(check):
    record_check(**{**check, "check_rc": 25, "reason": "untracked_source_paths",
                    "paths": ["workflow/generated.py"]})
    payload = {"state": "FAILED", "terminal": {"controller_exit_code": 25,
               "day_run_exit_code": 0, "snakemake_exit_code": 0},
               "source_checks": read_checks(check["repo_path"], ATTEMPT)}
    summary = "\n".join(readable_summary(payload))
    assert "analysis: SUCCEEDED" in summary
    assert "25/0/0" in summary
    assert "untracked_source_paths" in summary and "workflow/generated.py" in summary
    assert "checker DYEC 21.0.51; native DYEC 21.0.49" in summary


def test_repeated_read_only_checks_do_not_rewrite_receipts_or_old_terminal_outcomes(check):
    record_check(**check)
    path = receipt_path(check["repo_path"], ATTEMPT)
    before = path.read_bytes(), path.stat()
    first = read_checks(check["repo_path"], ATTEMPT)
    second = read_checks(check["repo_path"], ATTEMPT)
    assert first == second
    assert (path.read_bytes(), path.stat()) == before


def test_embedded_reader_uses_actual_contract_without_installed_module(check):
    record_check(**check)
    namespace = {}
    exec(compile(read_only_source(), "<isolated-status-reader>", "exec"), namespace)
    assert namespace["read_checks"](check["repo_path"], ATTEMPT) == read_checks(check["repo_path"], ATTEMPT)


def test_native_version_change_preserves_pre_dispatch_producer_and_only_warns(check):
    before = record_check(**{**check, "phase": "before workflow dispatch",
                             "workflow_rc": None, "controller_rc": None})
    after = record_check(**{**check, "native": check["checker"]})
    assert before["native_dyec"]["version"] == "21.0.49"
    assert after["native_dyec"]["version"] == "21.0.51"
    assert after["producer_dyec"] == before["native_dyec"]
    assert after["status"] == "WARN" and after["exit_code_after_source_check"] == 0
    assert after["warnings"][0]["code"] == "native_dyec_changed_since_precheck"
    history = read_checks(check["repo_path"], ATTEMPT)
    assert history["records"][0] == before
    assert history["after_workflow"] == after


@pytest.mark.parametrize("value", [None, True, False, 1, 1.5, "x", [], [{}]])
def test_non_object_json_receipts_are_invalid_in_native_and_embedded_readers(check, value):
    path = receipt_path(check["repo_path"], ATTEMPT, create=True)
    original = (json.dumps(value) + "\n").encode()
    path.write_bytes(original)
    namespace = {}
    exec(compile(read_only_source(), "<isolated-status-reader>", "exec"), namespace)
    for reader in (read_checks, namespace["read_checks"]):
        result = reader(check["repo_path"], ATTEMPT)
        assert result["available"] is False
        assert result["reason_code"] == "source_check_receipt_invalid"
        assert result["error"] == "source_check_receipt_record_not_object"
        assert result["after_workflow"] is None
    with pytest.raises(ValueError, match="source_check_receipt_record_not_object"):
        record_check(**check)
    assert path.read_bytes() == original


def test_valid_dictionary_receipt_still_round_trips_without_rewriting(check):
    record = record_check(**check)
    path = receipt_path(check["repo_path"], ATTEMPT)
    original = path.read_bytes()
    result = read_checks(check["repo_path"], ATTEMPT)
    assert result["available"] is True
    assert result["records"] == [record]
    assert result["after_workflow"] == record
    assert path.read_bytes() == original


@pytest.mark.parametrize("damage", ["hash", "attempt", "truncated"])
def test_corrupt_or_foreign_receipt_is_unavailable_not_a_success(check, damage):
    record_check(**check)
    path = receipt_path(check["repo_path"], ATTEMPT)
    data = path.read_bytes()
    if damage == "truncated":
        path.write_bytes(data[:-3])
    else:
        item = json.loads(data)
        if damage == "hash":
            item["reason_code"] = "forged_success"
        else:
            item["attempt_id"] = "00000000-0000-4000-8000-333333333333"
        path.write_text(json.dumps(item) + "\n")
    result = read_checks(check["repo_path"], ATTEMPT)
    assert result["available"] is False
    assert result["reason_code"] == "source_check_receipt_invalid"
    assert result["after_workflow"] is None
    with pytest.raises(ValueError):
        record_check(**check)


def test_receipt_file_symlink_does_not_write_outside_attempt(check, tmp_path):
    path = receipt_path(check["repo_path"], ATTEMPT, create=True)
    outside = tmp_path / "outside"
    outside.write_text("preserve\n")
    path.symlink_to(outside)
    with pytest.raises(OSError):
        record_check(**check)
    assert outside.read_text() == "preserve\n"


def test_missing_legacy_receipt_does_not_invent_cause_or_rewrite_rc25(check):
    payload = {"state": "FAILED", "terminal": {"controller_exit_code": 25,
               "day_run_exit_code": 0, "snakemake_exit_code": 0},
               "source_checks": read_checks(check["repo_path"], ATTEMPT)}
    summary = "\n".join(readable_summary(payload))
    assert "cause unavailable" in summary and "Original rc=25 is unchanged" in summary
    assert payload["terminal"]["controller_exit_code"] == 25


def test_manual_observation_without_postrun_receipts_is_supported():
    assert "NOT_TERMINAL" in readable_summary({"state": "RUNNING", "source_checks": None})[0]


@pytest.mark.parametrize("json_mode", [False, True])
def test_public_status_human_and_json_views_expose_same_exact_failure_without_remote_action(
    check, monkeypatch, capsys, json_mode,
):
    from daylily_ec import cli
    record_check(**{**check, "check_rc": 25, "reason": "untracked_source_paths",
                    "paths": ["workflow/generated.py"]})
    capsys.readouterr()
    payload = {"state": "FAILED", "terminal": {"controller_exit_code": 25,
               "day_run_exit_code": 0, "snakemake_exit_code": 0},
               "source_checks": read_checks(check["repo_path"], ATTEMPT)}
    monkeypatch.setattr(cli, "_collect_workflow_observability", lambda **kwargs: payload)
    monkeypatch.setattr(cli, "_warn_if_dayec_env_inactive", lambda: None)
    monkeypatch.setattr(cli, "_json_mode", lambda: json_mode)
    cli.workflow_status(receipt_wait_seconds=0)
    text = capsys.readouterr().out
    if json_mode:
        assert json.loads(text) == payload
    else:
        assert "analysis: SUCCEEDED" in text
        assert "Post-run source check: FAIL (untracked_source_paths)" in text
        assert "workflow/generated.py" in text
        assert "21.0.51" in text and "21.0.49" in text
