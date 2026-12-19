"""Explicit controller ownership, using generated shell and real local lock guards."""

import json
import os
import subprocess
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from daylily_ec import analysis_lock, cli
from daylily_ec.aws.ssm import HeadNodeTarget
from daylily_ec.scripts import daylily_run_omics_analysis_headnode as launch
from daylily_ec.scripts.common import CommandError
from tests.test_cli_registry_v2 import _activate_dayec_runtime
from tests.test_script_entrypoints import _controller_target_marker

BASE = ["--profile", "dev", "--region", "us-west-2", "--cluster", "cluster-a",
        "--git-tag", "18.1.12", "--analysis-id", "analysis", "--executing-entity", "johnm"]
AGENT = "codex-private-refresh-20261012"


@pytest.fixture
def generated(monkeypatch):
    from daylily_ec import results_operations
    monkeypatch.setattr(results_operations, "cluster_results_binding", lambda *_: None)
    scripts = []
    monkeypatch.setattr(launch, "need_cmd", lambda *_: None)
    monkeypatch.setattr(launch, "resolve_region", lambda *_a, **_k: "us-west-2")
    monkeypatch.setattr(launch, "resolve_cluster", lambda *_a, **_k: "cluster-a")
    monkeypatch.setattr(launch, "resolve_headnode_instance_id", lambda *_a, **_k: HeadNodeTarget("cluster-a", "us-west-2", "i-fixture"))
    monkeypatch.setattr(launch, "resolve_remote_user", lambda *_a, **_k: "ubuntu")
    monkeypatch.setattr(launch, "wait_for_ssm_online", lambda *_a, **_k: None)
    monkeypatch.setattr(launch, "validate_headnode_readiness", lambda *_a, **_k: None)
    monkeypatch.setattr(launch, "discover_stage_config", lambda *_a, **_k: launch.RemoteConfig(
        stage_dir="/fsx/stage/run-1", samples_path="/fsx/stage/run-1/samples.tsv",
        specimens_path="/fsx/stage/run-1/specimens.tsv", libraries_path="/fsx/stage/run-1/libraries.tsv"))

    def remote(_instance, _region, script, **_kwargs):
        scripts.append(script)
        return SimpleNamespace(stdout="__DAYLILY_SESSION__=sess-1\n"
            "__DAYLILY_RUN_DIR__=/home/ubuntu/daylily-runs/sess-1\n"
            "__DAYLILY_REPO_PATH__=/fsx/analysis_results/johnm/analysis/daylily-omics-analysis\n"
            "__DAYLILY_DY_COMMAND__=dy-r help\n" + _controller_target_marker(
                "sess-1", "/fsx/analysis_results/johnm/analysis/daylily-omics-analysis") + "\n", stderr="")
    monkeypatch.setattr(launch, "run_shell", remote)

    def generate(agent=None, mode=None, cache_release=False):
        args = BASE + ["--session-name", "sess-1"]
        if mode:
            args += ["--input-contract", "none", "--no-input-staging", "--reuse-existing-analysis-dir",
                "--reuse-local-git-ref", "--reuse-local-git-commit", "a" * 40, "--dy-command", "dy-r help"]
            if mode == "preserved-dry":
                args[args.index("--input-contract") + 1] = "six_manifest"
                args += ["--dry-run"]
            elif mode == "dry":
                args += ["--dry-run", "--revalidate-from-dry-attempt", "00000000-0000-4000-8000-333333333333"]
            else:
                args += ["--continue-from-dry-attempt", "00000000-0000-4000-8000-333333333333",
                    "--expect-dry-proof-sha256", "b" * 64, "--continuation-id", "00000000-0000-4000-8000-333333333333"]
        else:
            args += ["--input-contract", "sample_manifest_v12", "--stage-dir", "/fsx/stage/run-1"]
        if cache_release:
            args += ["--release-results-cache-on-success"]
        if agent is not None:
            args += ["--agent-id", agent]
        assert launch.main(args) == 0
        return scripts[-1].split("cat <<'PAYLOAD' > \"$work_script\"\n", 1)[1].split("\nPAYLOAD\n", 1)[0]
    return generate


def identity_from_shell(script, *, dry, continuation, inherited="stale-remote-agent"):
    assignment = next(line.strip() for line in script.splitlines() if line.strip().startswith("EXPLICIT_AGENT_ID="))
    block = script.split('if [[ -n "$EXPLICIT_AGENT_ID" ]]; then', 1)[1].split('export DAYOA_AGENT_KIND=', 1)[0]
    uuid_block = script.split('STATUS_ATTEMPT_ID="$(python3 -c', 1)[1].split('\nif [[ -z "$STATUS_ATTEMPT_ID"', 1)[0]
    program = assignment + '\nSTATUS_ATTEMPT_ID="$(python3 -c' + uuid_block + '\n'
    program += 'original_attempt="$STATUS_ATTEMPT_ID"\nif [[ -n "$EXPLICIT_AGENT_ID" ]]; then' + block
    program += '\nprintf "%s\\n%s\\n%s\\n" "$DAYOA_AGENT_ID" "$STATUS_ATTEMPT_ID" "$original_attempt"\n'
    env = {**os.environ, "CONTINUATION_MODE": str(continuation).lower(), "DRY_PROOF_MODE": str(dry).lower(),
           "runtime_tmp_name": "sess-1", "DAYOA_AGENT_ID": inherited}
    result = subprocess.run(["bash"], input=program, text=True, capture_output=True, env=env)
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


@pytest.mark.parametrize("agent", [None, AGENT])
@pytest.mark.parametrize("dry,continuation", [(False, False), (True, False), (False, True)])
def test_generated_owner_keeps_explicit_identity_and_independent_attempt(generated, agent, dry, continuation):
    script = generated(agent)
    owner, attempt, before = identity_from_shell(script, dry=dry, continuation=continuation)
    assert attempt == before  # Identity assignment cannot modify native attempt attribution.
    import uuid
    assert str(uuid.UUID(attempt)) == attempt
    assert owner == (agent if agent else f"dyec-workflow-sess-1-{attempt}" if dry or continuation else "stale-remote-agent")
    second = identity_from_shell(script, dry=dry, continuation=continuation)
    assert second[1] != attempt
    assert 'export DAYLILY_CONTROLLER_PID="$BASHPID"' in script
    assert 'export DAYLILY_STATUS_ATTEMPT_ID="$STATUS_ATTEMPT_ID"' in script
    assert '--attempt-id "$STATUS_ATTEMPT_ID"' in script
    assert 'workflow_continuation validate' in script and 'workflow_continuation accept' in script


def test_explicit_generated_agent_passes_real_kill_guard_only_for_its_own_lock(generated, tmp_path, monkeypatch):
    root = tmp_path / "analysis_results" / "ubuntu" / "owned"
    root.mkdir(parents=True)
    owner, _, _ = identity_from_shell(generated(AGENT), dry=True, continuation=False)
    monkeypatch.setenv("DAYOA_AGENT_ID", owner)
    analysis_lock.acquire_lock(root, operation="write", intent="explicit-owner fixture")
    assert analysis_lock.assert_operation_allowed(root, operation="kill", intent="same caller stop")["agent_id"] == AGENT
    monkeypatch.setenv("DAYOA_AGENT_ID", "foreign-caller")
    with pytest.raises(analysis_lock.AnalysisLockError, match="foreign write lock"):
        analysis_lock.assert_operation_allowed(root, operation="kill", intent="foreign stop must fail")
    assert analysis_lock.read_active_lock(root)["agent_id"] == AGENT


@pytest.mark.parametrize("mode", ["dry", "preserved-dry", "continuation"])
def test_actual_native_dry_and_continuation_generation_preserves_explicit_owner(generated, mode):
    script = generated(AGENT, mode=mode)
    dry = mode in {"dry", "preserved-dry"}
    assert ("DRY_PROOF_MODE=true" if dry else "CONTINUATION_MODE=true") in script
    syntax = subprocess.run(["bash", "-n"], input=script, capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr
    owner, attempt, original = identity_from_shell(script, dry=dry, continuation=mode == "continuation")
    assert owner == AGENT and attempt == original
    assert 'if [[ "$ANALYSIS_LOCK_MODE" == "true" ]]' in script
    assert 'dyec analysis lock acquire' in script
    if mode == "preserved-dry":
        assert "SAMPLE_CONFIG_MODE=false" in script
        assert "INPUT_STAGING_MODE=false" in script
        assert "RUNTIME_CONFIG_SHA256=''" in script


@pytest.mark.parametrize("defect", ["incomplete_flags", "no_native_lock", "staging"])
def test_explicit_owner_does_not_relax_native_continuation_admission(monkeypatch, defect):
    monkeypatch.setattr(launch, "need_cmd", lambda *_: pytest.fail("invalid continuation must fail before tools"))
    args = BASE + ["--agent-id", AGENT, "--continue-from-dry-attempt", "00000000-0000-4000-8000-333333333333"]
    if defect != "incomplete_flags":
        args += ["--expect-dry-proof-sha256", "b" * 64, "--continuation-id", "00000000-0000-4000-8000-333333333333",
            "--reuse-existing-analysis-dir", "--reuse-local-git-ref", "--reuse-local-git-commit", "a" * 40,
            "--input-contract", "none", "--no-input-staging", "--dy-command", "dy-r help"]
        if defect == "no_native_lock":
            args += ["--no-analysis-lock"]
        else:
            args.remove("--no-input-staging")  # Staging is the parser default.
    with pytest.raises(CommandError, match="continuation"):
        launch.main(args)


@pytest.mark.parametrize("value", ["", " leading", "trailing ", "two words", "$(touch /tmp/injection)",
    "x;exit", "x\ny", "x'y", "x`id`", "x/../y", "ü", "x" * 129])
def test_invalid_explicit_agent_refuses_before_tools(monkeypatch, value):
    monkeypatch.setattr(launch, "need_cmd", lambda *_: pytest.fail("invalid identity must refuse locally"))
    with pytest.raises(CommandError, match="--agent-id"):
        launch.main(BASE + ["--agent-id", value])


@pytest.mark.parametrize("agent", [None, AGENT])
def test_public_launch_forwards_only_explicit_agent(monkeypatch, agent):
    _activate_dayec_runtime(monkeypatch)
    captured = []
    monkeypatch.setattr(launch, "main", lambda argv: captured.append(argv) or 0)
    monkeypatch.setenv("DAYOA_AGENT_ID", "unrequested-local-owner")
    args = ["workflow", "launch"] + BASE + ["--input-contract", "none", "--no-input-staging"]
    if agent is not None:
        args += ["--agent-id", agent]
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert bool("--agent-id" in captured[0]) is bool(agent)
    if agent:
        assert captured[0][captured[0].index("--agent-id") + 1] == agent


def test_public_launch_refuses_injection_before_entrypoint(monkeypatch):
    _activate_dayec_runtime(monkeypatch)
    monkeypatch.setattr(launch, "main", lambda *_: pytest.fail("invalid identity must refuse before launch"))
    result = CliRunner().invoke(cli.app, ["workflow", "launch"] + BASE + ["--input-contract", "none",
        "--no-input-staging", "--agent-id", "x; touch /tmp/injection"])
    assert result.exit_code != 0 and "--agent-id" in result.output

@pytest.mark.parametrize("mode,first_rc,expected", [
    ("dry", 0, False), ("continuation", 0, True), ("continuation", 9, False),
])
def test_managed_results_release_follow_on(generated, monkeypatch, mode, first_rc, expected):
    from daylily_ec import results_operations
    binding = {"cluster_name": "cluster-a", "fsx_path": "/fsx/analysis_results/cluster-a/",
               "s3_uri": "s3://example/analysis_results/cluster-a/"}
    monkeypatch.setattr(results_operations, "cluster_results_binding", lambda *_: binding)
    script = generated(AGENT, mode=mode, cache_release=True)
    command_line = next(line.strip() for line in script.splitlines() if line.strip().startswith("DY_COMMAND="))
    assert "--release-results-cache-on-success" in command_line
    start = script.index('if [[ "$controller_helper_cleanup_failed" == "0" ]]; then',
                         script.index('elif [[ "$DRY_PROOF_MODE" == "true" ]]; then'))
    closeout = script[start:script.index('echo "[INFO] Workflow exited', start)]
    env = {**os.environ, "STATUS_MODE": "dry_run" if mode == "dry" else "live",
           "controller_helper_cleanup_failed": "0", "analysis_lock_acquired": "1",
           "workflow_status": str(first_rc), "STATUS_ATTEMPT_ID": "attempt",
           "clone_root": "/fsx/analysis_results/cluster-a/analysis"}
    run = subprocess.run(["bash"], input='dyec() { echo "$*"; return 7; }\n'
                         + 'release_analysis_lock_on_exit() { echo "unlock $1"; }\n'
                         + closeout, env=env, text=True, capture_output=True, check=True)
    assert ("--json workflow release-cache --analysis-root /fsx/analysis_results/cluster-a/analysis"
            in run.stdout) == expected
    assert run.stdout.splitlines()[-1] == f"unlock {first_rc}"
