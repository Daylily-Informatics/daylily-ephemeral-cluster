"""Existing outputs stay in place while a new command earns its own dry proof."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from daylily_ec import cli, workflow_continuation as c
from daylily_ec.scripts import daylily_run_omics_analysis_headnode as launch
from daylily_ec.scripts.common import CommandError
from tests.test_cli_registry_v2 import _activate_dayec_runtime
from tests.test_workflow_launch_agent_identity import BASE


def preserved_args():
    return BASE + [
        "--input-contract", "analysis_inputs_json", "--no-input-staging", "--dry-run",
        "--reuse-existing-analysis-dir", "--reuse-local-git-ref",
        "--reuse-local-git-commit", "a" * 40,
        "--dy-command", "dy-r produce_vep --set-resources vep_chromosome:exclusive= -j 6",
        "--rerun-triggers", "mtime", "--export-trigger", "none",
    ]


def test_public_preserved_dry_keeps_command_inputs_and_mtime(monkeypatch):
    _activate_dayec_runtime(monkeypatch)
    captured = []
    monkeypatch.setattr(launch, "main", lambda args: captured.append(args) or 0)
    result = CliRunner().invoke(cli.app, ["workflow", "launch"] + preserved_args())
    assert result.exit_code == 0, result.output
    [args] = captured
    for flag, value in [
        ("--input-contract", "analysis_inputs_json"), ("--rerun-triggers", "mtime"),
        ("--reuse-local-git-commit", "a" * 40),
    ]:
        assert args[args.index(flag) + 1] == value
    assert "--no-input-staging" in args and "--dry-run" in args
    assert "--manifest-dir" not in args and "--runtime-config-file" not in args
    assert "vep_chromosome:exclusive= -j 6" in args[args.index("--dy-command") + 1]


@pytest.mark.parametrize("remove,add", [
    (["--dry-run"], []),
    (["--reuse-local-git-ref"], []),
    (["--reuse-local-git-commit", "a" * 40], []),
    ([], ["--no-analysis-lock"]),
    (["--no-input-staging"], []),
    ([], ["--manifest-dir", "/not-read"]),
    ([], ["--runtime-config-file", "/not-read"]),
    ([], ["--replace-existing-analysis-dir"]),
    ([], ["--bootstrap-test-config"]),
    ([], ["--pinned-source-test-override", "not permitted"]),
    ([], ["--export-destination-s3-uri", "s3://not-used/root"]),
    ([], ["--revalidate-from-dry-attempt", "00000000-0000-4000-8000-333333333333"]),
])
def test_unsafe_preserved_proof_refused_before_host_resolution(monkeypatch, remove, add):
    monkeypatch.setattr(launch, "need_cmd", lambda *_: pytest.fail("must fail locally"))
    args = preserved_args()
    for item in remove:
        args.remove(item)
    if add and add[0] in {"--manifest-dir", "--runtime-config-file", "--bootstrap-test-config"}:
        with pytest.raises(SystemExit) as rejected:
            launch.main(args + add)
        assert rejected.value.code == 2
    else:
        with pytest.raises(CommandError, match="preserved_inputs_proof"):
            launch.main(args + add)


def test_freeze_preserved_inputs_binds_files_command_root_and_source(tmp_path, monkeypatch):
    repo = tmp_path / "analysis_results" / "owner" / "analysis" / "daylily-omics-analysis"
    (repo / "config").mkdir(parents=True)
    names = list(c.RUNTIME_TABLES + c.RUNTIME_RECEIPTS)
    for name in names:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text('{"fixture": true}\n')
    completed = repo / "results" / "completed-output.txt"
    completed.parent.mkdir()
    completed.write_text("preserve\n")
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in [completed, *(repo / n for n in names)]}
    attempt_id = "00000000-0000-4000-8000-333333333333"
    attempt = {"attempt_id": attempt_id, "state": "running", "mode": "dry_run"}
    monkeypatch.setattr(c, "_selected", lambda *_: ({"attempts": [attempt]}, attempt))
    monkeypatch.setattr(c, "_lock_owner", lambda *_: {})
    monkeypatch.setattr(c, "_source", lambda *_: "a" * 40)
    monkeypatch.setattr(c, "_runtime", lambda *_: {"dyec_version": "21.0.35", "dyec_commit": "b" * 40})
    request = {
        "analysis_id": "analysis", "executing_entity": "owner", "dayoa_tag": "19.0.2",
        "dayoa_commit": "a" * 40, "target": {"cluster": "cluster-a"},
        "input_contract": "analysis_inputs_json", "source_inputs": {}, "launch_settings": {},
        "dy_command": "dy-r produce_vep --inputs-json config/controller_analysis_units_inputs.json --set-resources "
                      "vep_chromosome:exclusive= -j 6 --rerun-triggers mtime -n",
    }
    c.freeze(repo, attempt_id, request)
    capsule = json.loads((c._attempt_dir(repo, attempt_id) / "capsule.json").read_text())
    assert capsule["analysis_root"] == str(repo.parent)
    assert capsule["dayoa_commit"] == "a" * 40
    assert {row["relative_path"] for row in capsule["files"]} >= set(names)
    assert capsule["effective_live_argv"] == [
        item for item in capsule["effective_dry_argv"] if item != "-n"
    ]
    assert "vep_chromosome:exclusive=" in capsule["effective_live_argv"]
    assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before}
    c._unchanged(repo, capsule)
    (repo / "config/controller_analysis_units_inputs.json").write_text("changed\n")
    with pytest.raises(c.ContinuationError, match="capsule_inputs_or_projection_changed"):
        c._unchanged(repo, capsule)
