from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from daylily_ec.analysis_status import (
    AnalysisStatusError,
    collect_analysis_status,
    render_analysis_status,
)
from daylily_ec.cli import app

runner = CliRunner()


def _write_status_v2(
    root: Path,
    *,
    controller_exit_code: int | None = None,
    day_run_exit_code: int | None = None,
    snakemake_exit_code: int | None = None,
    command: str = "bin/day_run target -p -j 5 -k",
) -> None:
    root = root.resolve()
    dayoa = (root / "daylily-omics-analysis").resolve()
    started_at = "2026-07-25T16:37:41Z"
    completed_at = "2026-07-25T16:45:14Z" if controller_exit_code is not None else None

    def child(code: int | None, argv: list[str], *, log: bool = False) -> dict[str, object]:
        state = "running" if code is None else ("succeeded" if code == 0 else "failed")
        payload: dict[str, object] = {
            "state": state,
            "argv": argv,
            "started_at": started_at,
            "completed_at": completed_at if code is not None else None,
            "exit_code": code,
        }
        if log:
            payload.update({"log_path": None, "log_attribution": None})
        return payload

    controller_state = (
        "running"
        if controller_exit_code is None
        else ("succeeded" if controller_exit_code == 0 else "failed")
    )
    attempt = {
        "attempt_id": "00000000-0000-4000-8000-333333333333",
        "sequence": 1,
        "origin": "dyec_controller",
        "mode": "dry_run",
        "requested_command": command,
        "started_at": started_at,
        "completed_at": completed_at,
        "state": controller_state,
        "controller": {
            "state": controller_state,
            "session_name": "session-1",
            "pid": 4242,
            "command": command,
            "started_at": started_at,
            "completed_at": completed_at,
            "exit_code": controller_exit_code,
        },
        "day_run": child(day_run_exit_code, ["bin/day_run", "target"]),
        "snakemake": child(snakemake_exit_code, ["snakemake", "target"], log=True),
    }
    (dayoa / "status.json").write_text(
        json.dumps(
            {
                "schema_version": "daylily.analysis_status.v2",
                "analysis": {
                    "analysis_root": str(root),
                    "repo_path": str(dayoa),
                    "created_at": started_at,
                },
                "updated_at": completed_at or started_at,
                "attempts": [attempt],
            }
        ),
        encoding="utf-8",
    )


def _root(
    tmp_path: Path,
    *,
    complete: bool = False,
    terminal_success_without_progress: bool = False,
) -> Path:
    root = tmp_path / "fsx" / "analysis_results" / "cluster" / "analysis-1"
    dayoa = root / "daylily-omics-analysis"
    log_dir = dayoa / ".snakemake" / "log"
    log_dir.mkdir(parents=True)
    if terminal_success_without_progress:
        log_text = "rule final_report:\nWORKFLOW SUCCESS\nRETURN CODE: 0\n"
    else:
        progress = "10 of 20 steps (50%) done"
        if complete:
            progress = "20 of 20 steps (100%) done"
        log_text = "rule align:\n" + progress + "\n"
    (log_dir / "20260716.snakemake.log").write_text(log_text, encoding="utf-8")
    if complete or terminal_success_without_progress:
        report = dayoa / "results" / "day" / "hg38" / "reports"
        (report / "DAY_final_multiqc_data").mkdir(parents=True)
        (report / "DAY_final_multiqc.html").write_text("html", encoding="utf-8")
        (report / "DAY_final_multiqc_data" / "multiqc_data.json").write_text("{}", encoding="utf-8")
        (report / "dayoa_evidence_manifest.json").write_text("{}", encoding="utf-8")
    _write_status_v2(root)
    return root


def _fake_runner(argv, **_kwargs):
    if argv[:3] == ["ps", "-eo", "pid=,ppid=,etimes=,args="]:
        return subprocess.CompletedProcess(argv, 0, "", "")
    if argv[:2] == ["df", "-Pk"]:
        return subprocess.CompletedProcess(
            argv,
            0,
            "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
            "/dev/fsx 1000000 250000 750000 25% /fsx\n",
            "",
        )
    raise AssertionError(argv)


def _activate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONDA_DEFAULT_ENV", "DAY-EC")
    monkeypatch.setenv("CONDA_PREFIX", "/tmp/dayec")
    monkeypatch.setenv("DAYOA_AGENT_ID", "analysis-status-test")


def test_slim_status_records_visit_and_does_not_claim_empty_queue_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    _activate(monkeypatch)
    monkeypatch.setattr("daylily_ec.analysis_status.shutil.which", lambda _name: None)

    payload = collect_analysis_status(root, mode="slim", runner=_fake_runner)

    assert payload["state"] == "INCOMPLETE_OR_UNKNOWN"
    assert payload["workflow"]["progress"] == {
        "completed": 10,
        "total": 20,
        "percent": 50,
    }
    assert payload["filesystem"]["use_percent"] == 25
    assert payload["slurm"]["available"] is False
    assert payload["visit"]["mode"] == "monitor"
    assert payload["manifests"]["available"] is False
    assert (root / ".dayoa_agent" / "visits").is_dir()
    assert "Progress: 10/20 (50%)" in render_analysis_status(payload)


def test_status_reads_the_controller_json_and_validates_all_six_collections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _root(tmp_path)
    config = root / "daylily-omics-analysis" / "config"
    config.mkdir(parents=True)
    path = config / "controller_analysis_units_inputs.json"
    inputs = {
        "schema_version": "dayoa.analysis_inputs.v1", "kind": "analysis",
        "runs": [], "sources": [], "settings": {"genome_build": "hg38"}, "provenance": {},
        "specimens": [{"SPECIMEN_ID": "specimen-1", "SUBJECT_EUID": "fixture_subject"}],
        "samples": [{"SAMPLEID": "sample-1", "SPECIMEN_ID": "specimen-1"}],
        "libraries": [{"LIBRARY_ID": "library-1", "SAMPLEID": "sample-1"}],
        "sequencing_inputs": [{"SEQUENCING_INPUT_UID": "input-1", "LIBRARY_ID": "library-1",
            "MODALITY": "sr", "LAYOUT": "paired_fastq", "ILMN_R1_PATH": "/data/r1.fastq.gz",
            "ILMN_R2_PATH": "/data/r2.fastq.gz"}],
        "analysis_units": [{"ANALYSIS_UNIT_UID": "analysis-unit-1", "SAMPLEID": "sample-1"}],
        "analysis_unit_inputs": [{"ANALYSIS_UNIT_UID": "analysis-unit-1", "SEQUENCING_INPUT_UID": "input-1",
            "ROLE": "sr", "INPUT_ORDINAL": "1"}],
    }
    path.write_text(json.dumps(inputs))
    _activate(monkeypatch)
    monkeypatch.setattr("daylily_ec.analysis_status.shutil.which", lambda _name: None)

    payload = collect_analysis_status(root, mode="slim", runner=_fake_runner)

    assert payload["manifests"] == {
        "available": True,
        "input_contract": "analysis_inputs_json",
        "files": ["controller_analysis_units_inputs.json"],
        "kind": "analysis",
        "hashes": payload["manifests"]["hashes"],
        "row_counts": {
            "specimens": 1,
            "samples": 1,
            "libraries": 1,
            "sequencing_inputs": 1,
            "analysis_units": 1,
            "analysis_unit_inputs": 1,
        },
        "analysis_units": [
            {
                "analysis_unit_uid": "analysis-unit-1",
                "library_ids": ["library-1"],
                "library_euids": [],
                "sequencing_inputs": [
                    {
                        "sequencing_input_uid": "input-1",
                        "role": "sr",
                        "input_ordinal": 1,
                        "library_id": "library-1",
                        "library_euid": None,
                    }
                ],
            }
        ],
        "lineage_validated": True,
    }

    (config / "units.tsv").write_text(
        "ANALYSIS_UNIT_UID\tSAMPLEID\nanalysis-unit-1\tsample-1\n",
        encoding="utf-8",
    )
    assert collect_analysis_status(root, mode="slim", runner=_fake_runner)["manifests"] == payload["manifests"]
    inputs["analysis_unit_inputs"][0]["SEQUENCING_INPUT_UID"] = "unknown_input"
    path.write_text(json.dumps(inputs))
    with pytest.raises(AnalysisStatusError, match="unknown_input"):
        collect_analysis_status(root, mode="slim", runner=_fake_runner)


def test_success_requires_complete_progress_and_all_canonical_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, complete=True)
    _activate(monkeypatch)
    monkeypatch.setattr("daylily_ec.analysis_status.shutil.which", lambda _name: None)

    payload = collect_analysis_status(root, mode="slim", runner=_fake_runner)

    assert payload["state"] == "COMPLETE_ARTIFACTS_RC_UNKNOWN"
    assert payload["canonical_artifacts"]["all_present"] is True
    assert "success is unverified" in payload["warnings"][-1]


def test_status_ignores_post_run_unlock_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, complete=True)
    dayoa = root / "daylily-omics-analysis"
    unlock = dayoa / ".snakemake" / "log" / "20260716T120000.snakemake.log"
    unlock.write_text("Unlocking working directory.\n", encoding="utf-8")
    _activate(monkeypatch)
    monkeypatch.setattr("daylily_ec.analysis_status.shutil.which", lambda _name: None)

    payload = collect_analysis_status(root, mode="slim", runner=_fake_runner)

    assert payload["workflow"]["progress"]["percent"] == 100
    assert payload["workflow"]["master_log"].endswith("20260716.snakemake.log")


def test_run_qc_success_uses_exact_controller_receipt_and_run_qc_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    dayoa = root / "daylily-omics-analysis"
    master = next((dayoa / ".snakemake" / "log").glob("*.snakemake.log"))
    master.write_text(
        "rule produce_illumina_run_qc:\n6 of 6 steps (100%) done\n",
        encoding="utf-8",
    )
    run_qc = dayoa / "results" / "runs" / "run-1" / "run_qc" / "illumina"
    (run_qc / "multiqc_report_data").mkdir(parents=True)
    for relative, content in (
        ("summary.html", "summary"),
        ("summary.tsv", "metric\tvalue\n"),
        ("multiqc_report.html", "multiqc"),
        ("multiqc_report_data/multiqc_data.json", "{}"),
    ):
        (run_qc / relative).write_text(content, encoding="utf-8")
    _write_status_v2(
        root,
        controller_exit_code=0,
        day_run_exit_code=0,
        snakemake_exit_code=0,
        command="bin/day_run produce_illumina_run_qc -p -j 5 -k",
    )
    _activate(monkeypatch)
    monkeypatch.setattr(
        "daylily_ec.analysis_status.shutil.which",
        lambda name: "/bin/tool" if name in {"squeue", "scontrol"} else None,
    )

    def fake(argv, **_kwargs):
        if argv[0] == "ps":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "df":
            return _fake_runner(argv)
        if argv[0] == "squeue":
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    payload = collect_analysis_status(root, mode="slim", runner=fake)

    assert payload["state"] == "SUCCESS"
    assert payload["terminal_evidence"]["controller_exit_code"] == 0
    assert payload["terminal_evidence"]["day_run_exit_code"] == 0
    assert payload["terminal_evidence"]["snakemake_exit_code"] == 0
    assert payload["canonical_artifacts"]["contract"] == "run_qc_illumina"
    assert payload["canonical_artifacts"]["all_present"] is True


def test_success_is_verified_only_with_controller_rc_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, complete=True)
    _write_status_v2(
        root,
        controller_exit_code=0,
        day_run_exit_code=0,
        snakemake_exit_code=0,
    )
    _activate(monkeypatch)
    monkeypatch.setattr(
        "daylily_ec.analysis_status.shutil.which",
        lambda name: "/bin/tool" if name in {"tmux", "squeue", "scontrol"} else None,
    )

    def fake(argv, **_kwargs):
        if argv[0] == "ps":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "df":
            return _fake_runner(argv)
        if argv[0] == "squeue":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["tmux", "list-panes"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                f"controller|0|0|999|{root.resolve()}|0|0\n",
                "",
            )
        if argv[:2] == ["tmux", "capture-pane"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                f"run complete in {root.resolve()}\nDAYOA_CONTROLLER_RC=0\n",
                "",
            )
        raise AssertionError(argv)

    payload = collect_analysis_status(root, mode="slim", runner=fake)

    assert payload["state"] == "SUCCESS"
    assert payload["terminal_evidence"]["controller_exit_code"] == 0
    assert payload["terminal_evidence"]["success_verified"] is True


def test_success_uses_v2_results_when_master_log_progress_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, terminal_success_without_progress=True)
    _write_status_v2(
        root,
        controller_exit_code=0,
        day_run_exit_code=0,
        snakemake_exit_code=0,
    )
    _activate(monkeypatch)
    monkeypatch.setattr(
        "daylily_ec.analysis_status.shutil.which",
        lambda name: "/bin/tool" if name in {"squeue", "scontrol"} else None,
    )

    def fake(argv, **_kwargs):
        if argv[0] == "ps":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "df":
            return _fake_runner(argv)
        if argv[0] == "squeue":
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    payload = collect_analysis_status(root, mode="slim", runner=fake)

    assert payload["state"] == "SUCCESS"
    assert payload["terminal_evidence"]["controller_exit_code"] == 0
    assert payload["terminal_evidence"]["day_run_exit_code"] == 0
    assert payload["terminal_evidence"]["snakemake_exit_code"] == 0
    assert payload["terminal_evidence"]["controller_exit_code_source"].endswith(
        "/status.json#attempts/00000000-0000-4000-8000-333333333333/controller/exit_code"
    )
    assert payload["terminal_evidence"]["requirements"]["workflow_progress_complete"] is False
    assert payload["terminal_evidence"]["requirements"]["workflow_terminal_success"] is True
    assert payload["terminal_evidence"]["success_verified"] is True
    assert "INCOMPLETE_OR_UNKNOWN" not in render_analysis_status(payload)


def test_clone_resident_v2_terminalizes_failed_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    _write_status_v2(
        root,
        controller_exit_code=1,
        day_run_exit_code=1,
        snakemake_exit_code=1,
    )
    _activate(monkeypatch)
    monkeypatch.setattr("daylily_ec.analysis_status.shutil.which", lambda _name: None)

    payload = collect_analysis_status(root, mode="slim", runner=_fake_runner)

    assert payload["state"] == "FAILED"
    assert payload["terminal_evidence"]["controller_exit_code"] == 1
    assert payload["terminal_evidence"]["day_run_exit_code"] == 1
    assert payload["terminal_evidence"]["snakemake_exit_code"] == 1
    assert payload["controller"]["run_receipt"]["controller_id"] == "session-1"
    assert payload["controller"]["run_receipt"]["completed_at"] == "2026-07-25T16:45:14Z"


def test_clone_resident_v2_terminalizes_success_without_optional_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    _write_status_v2(
        root,
        controller_exit_code=0,
        day_run_exit_code=0,
        snakemake_exit_code=0,
    )
    _activate(monkeypatch)
    monkeypatch.setattr(
        "daylily_ec.analysis_status.shutil.which",
        lambda name: "/bin/tool" if name in {"squeue", "scontrol"} else None,
    )

    def fake(argv, **_kwargs):
        if argv[0] == "squeue":
            return subprocess.CompletedProcess(argv, 0, "", "")
        return _fake_runner(argv)

    payload = collect_analysis_status(root, mode="slim", runner=fake)

    assert payload["state"] == "SUCCESS"
    assert payload["terminal_evidence"]["controller_exit_code"] == 0
    assert payload["terminal_evidence"]["requirements"]["exact_run_receipt_success"] is True
    assert payload["terminal_evidence"]["success_verified"] is True
    assert payload["canonical_artifacts"]["all_present"] is False
    assert "exact completed clone-resident v2 receipt" in payload["warnings"][-1]


def test_missing_clone_resident_v2_status_fails_clearly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    (root / "daylily-omics-analysis" / "status.json").unlink()
    _activate(monkeypatch)
    monkeypatch.setattr("daylily_ec.analysis_status.shutil.which", lambda _name: None)

    with pytest.raises(AnalysisStatusError, match="clone-resident status v2 is missing"):
        collect_analysis_status(root, mode="slim", runner=_fake_runner)


def test_historic_home_status_is_not_a_v2_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    (root / "daylily-omics-analysis" / "status.json").unlink()
    home_status = tmp_path / "home" / "ubuntu" / "daylily-runs" / "session-1" / "status.json"
    home_status.parent.mkdir(parents=True)
    home_status.write_text('{"exit_code": 0}', encoding="utf-8")
    _activate(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path / "home" / "ubuntu"))
    monkeypatch.setattr("daylily_ec.analysis_status.shutil.which", lambda _name: None)

    with pytest.raises(AnalysisStatusError, match="clone-resident status v2 is missing"):
        collect_analysis_status(root, mode="slim", runner=_fake_runner)


def test_malformed_clone_resident_v2_status_fails_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    (root / "daylily-omics-analysis" / "status.json").write_text("{}", encoding="utf-8")
    _activate(monkeypatch)
    monkeypatch.setattr("daylily_ec.analysis_status.shutil.which", lambda _name: None)

    with pytest.raises(AnalysisStatusError, match="unexpected keys"):
        collect_analysis_status(root, mode="slim", runner=_fake_runner)


def test_controller_rc_zero_does_not_claim_success_without_scheduler_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, complete=True)
    _write_status_v2(
        root,
        controller_exit_code=0,
        day_run_exit_code=0,
        snakemake_exit_code=0,
    )
    _activate(monkeypatch)
    monkeypatch.setattr(
        "daylily_ec.analysis_status.shutil.which",
        lambda name: "/bin/tmux" if name == "tmux" else None,
    )

    def fake(argv, **_kwargs):
        if argv[0] == "ps":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "df":
            return _fake_runner(argv)
        if argv[:2] == ["tmux", "list-panes"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                f"controller|0|0|999|{root.resolve()}|0|0\n",
                "",
            )
        if argv[:2] == ["tmux", "capture-pane"]:
            return subprocess.CompletedProcess(argv, 0, "DAYOA_CONTROLLER_RC=0\n", "")
        raise AssertionError(argv)

    payload = collect_analysis_status(root, mode="slim", runner=fake)

    assert payload["state"] == "COMPLETE_ARTIFACTS_RC_ZERO_SCHEDULER_UNKNOWN"
    assert payload["terminal_evidence"]["success_verified"] is False
    assert payload["terminal_evidence"]["requirements"]["scheduler_idle"] is False


def test_job_counts_are_source_backed_and_dependency_blocked_is_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    dayoa = root / "daylily-omics-analysis"
    master = next((dayoa / ".snakemake" / "log").glob("*.snakemake.log"))
    master.write_text(
        master.read_text(encoding="utf-8")
        + "Submitted job 88 with external jobid '123'.\nFinished job 88.\n",
        encoding="utf-8",
    )
    _activate(monkeypatch)
    monkeypatch.setattr(
        "daylily_ec.analysis_status.shutil.which",
        lambda name: "/bin/tool" if name in {"squeue", "scontrol", "sacct"} else None,
    )

    def fake(argv, **_kwargs):
        if argv[0] == "squeue":
            return subprocess.CompletedProcess(
                argv,
                0,
                "123|i128|1|PD|(null)|1|PENDING|1G|00:00|1|align.HG003_unit\n",
                "",
            )
        if argv[0] == "scontrol":
            return subprocess.CompletedProcess(
                argv,
                0,
                f"JobId=123 WorkDir={dayoa} Reason=Dependency StdOut=/tmp/o StdErr=/tmp/e",
                "",
            )
        if argv[0] == "sacct":
            rows = [
                [
                    "122",
                    "align.HG003_unit",
                    "COMPLETED",
                    "00:01:00",
                    "1",
                    "node-1",
                    "i128",
                    str(dayoa),
                    "0:0",
                    "project-a",
                    "2026-07-16T00:00:00",
                    "2026-07-16T00:01:00",
                    "2026-07-16T00:02:00",
                    "None",
                ],
                [
                    "121",
                    "old.HG003_unit",
                    "CANCELLED by 1000",
                    "00:00:10",
                    "1",
                    "node-1",
                    "i128",
                    str(dayoa),
                    "0:15",
                    "project-a",
                    "2026-07-16T00:00:00",
                    "2026-07-16T00:00:01",
                    "2026-07-16T00:00:11",
                    "None",
                ],
            ]
            return subprocess.CompletedProcess(
                argv,
                0,
                "".join("|".join(row) + "|\n" for row in rows),
                "",
            )
        if argv[0] == "ps":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "df":
            return _fake_runner(argv)
        raise AssertionError(argv)

    payload = collect_analysis_status(root, mode="slim", runner=fake)

    assert payload["job_counts"]["pending"]["value"] == 1
    assert payload["job_counts"]["dependency_blocked"]["value"] == 1
    assert payload["job_counts"]["submitted"]["value"] == 1
    assert payload["job_counts"]["completed"]["value"] == 10
    assert payload["job_counts"]["failed"]["value"] == 1
    assert payload["accounting"]["unique_job_count"] == 2
    assert payload["slurm"]["jobs"][0]["reason"] == "Dependency"


def test_full_status_scopes_slurm_by_exact_workdir_and_tails_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    dayoa = root / "daylily-omics-analysis"
    stdout = dayoa / "slurm-123.out"
    stderr = dayoa / "slurm-123.err"
    stdout.write_text("stage 1\n50% complete\n", encoding="utf-8")
    stderr.write_text("warning only\n", encoding="utf-8")
    _activate(monkeypatch)
    monkeypatch.setattr(
        "daylily_ec.analysis_status.shutil.which",
        lambda name: "/bin/tool" if name in {"squeue", "scontrol"} else None,
    )

    def fake(argv, **_kwargs):
        if argv[0] == "squeue":
            return subprocess.CompletedProcess(
                argv,
                0,
                "123|i128nvme|128|R|node-1|128|RUNNING|N/A|01:00|1|group_core\n"
                "999|i128nvme|128|R|node-2|128|RUNNING|N/A|01:00|1|other\n",
                "",
            )
        if argv[:4] == ["scontrol", "show", "job", "-o"]:
            workdir = dayoa if argv[4] == "123" else tmp_path / "other"
            return subprocess.CompletedProcess(
                argv,
                0,
                f"JobId={argv[4]} WorkDir={workdir} StdOut={stdout} StdErr={stderr}",
                "",
            )
        if argv[0] == "ps":
            return subprocess.CompletedProcess(
                argv,
                0,
                f"1234 1000 90 snakemake --directory {dayoa}\n",
                "",
            )
        if argv[0] == "df":
            return _fake_runner(argv)
        if argv[0] == "ssh":
            return subprocess.CompletedProcess(argv, 0, "cpu.user: 80\nmem.percent: 40", "")
        raise AssertionError(argv)

    payload = collect_analysis_status(root, mode="full", tail_lines=1000, runner=fake)

    assert payload["state"] == "RUNNING"
    assert [job["job_id"] for job in payload["slurm"]["jobs"]] == ["123"]
    assert payload["slurm"]["jobs"][0]["stdout_tail"]["excerpt"][-1] == "50% complete"
    assert payload["slurm"]["jobs"][0]["stdout_tail"]["progress_markers"][-1] == ("50% complete")
    assert payload["node_telemetry"][0]["node"] == "node-1"
    assert payload["node_telemetry"][0]["point_sample_only"] is True


def test_invalid_mode_fails_clearly(tmp_path: Path) -> None:
    root = _root(tmp_path)
    with pytest.raises(AnalysisStatusError, match="slim.*full"):
        collect_analysis_status(root, mode="wide", runner=_fake_runner)


def test_cli_json_slim_local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _root(tmp_path)
    _activate(monkeypatch)
    monkeypatch.setattr("daylily_ec.analysis_status.shutil.which", lambda _name: None)
    monkeypatch.setattr("daylily_ec.analysis_status.subprocess.run", _fake_runner)

    result = runner.invoke(
        app,
        ["--json", "analysis", "status", "slim", "--analysis-root", str(root)],
    )

    assert result.exit_code == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["workflow"]["progress"]["percent"] == 50


def test_cli_remote_status_uses_supported_ssm_headnode_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import daylily_ec.cli as cli_module

    root = _root(tmp_path)
    _activate(monkeypatch)
    monkeypatch.setattr("daylily_ec.analysis_status.shutil.which", lambda _name: None)
    payload = collect_analysis_status(root, mode="slim", runner=_fake_runner)
    captured: dict[str, object] = {}
    scripts: list[str] = []
    monkeypatch.setattr(
        cli_module,
        "_resolve_headnode_cli_target",
        lambda **_kwargs: (
            "daylily",
            "us-west-2",
            "cluster-a",
            SimpleNamespace(instance_id="i-123"),
        ),
    )
    monkeypatch.setattr("daylily_ec.aws.ssm.wait_for_ssm_online", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("daylily_ec.aws.ssm.resolve_remote_user", lambda *_args, **_kwargs: "ubuntu")

    manifest = {
        "path": "/tmp/dyec-slim-analysis-status-test.json",
        "size": 123,
        "sha256": "b" * 64,
    }

    def fake_run_shell(instance_id, region, script, **kwargs):
        scripts.append(script)
        captured.update(
            {
                "instance_id": instance_id,
                "region": region,
                "script": script,
                "kwargs": kwargs,
            }
        )
        return SimpleNamespace(
            stdout="DAY-EC activated.\n"
            "__DYEC_REMOTE_JSON_MANIFEST__="
            + json.dumps(manifest, sort_keys=True)
            + "\n",
            stderr="",
        )

    monkeypatch.setattr("daylily_ec.aws.ssm.run_shell", fake_run_shell)
    monkeypatch.setattr(cli_module, "_download_remote_json_payload", lambda **_kwargs: payload)

    result = runner.invoke(
        app,
        [
            "--json",
            "analysis",
            "status",
            "slim",
            "--profile",
            "daylily",
            "--region",
            "us-west-2",
            "--cluster",
            "cluster-a",
            "--analysis-root",
            "/fsx/analysis_results/cluster-a/analysis-1",
        ],
    )

    assert result.exit_code == 0, result.stdout + result.stderr
    remote = json.loads(result.stdout)
    assert remote["cluster"]["headnode_instance_id"] == "i-123"
    assert captured["instance_id"] == "i-123"
    assert "dyec --json analysis status slim" in scripts[0]
    assert captured["kwargs"]["as_user"] == "ubuntu"
