"""Execute the remote stop body with mocked processes; never contact AWS."""

import json
import inspect
import os
import pathlib
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import time
import uuid

import pytest

from daylily_ec.cli import workflow_stop
from tests.test_cli_registry_v2 import _activate_dayec_runtime, _patch_headnode_selection


@pytest.mark.parametrize("force,finishes,release,refusal", [
    (False, False, False, None), (False, True, False, None),
    (True, False, False, None), (True, False, True, None),
    (True, False, False, "foreign-lock"), (True, False, False, "foreign-pane"),
    (True, False, False, "foreign-job"), (True, False, False, "valid-jobs"),
    (True, False, False, "prefix-only"),
    (False, True, False, "delayed-completion"),
    (False, True, False, "foreign-attempt"),
    (False, True, False, "native-pid-mismatch"),
    (False, True, False, "foreign-session"),
    (False, True, False, "invalid-pane"),
    (False, True, False, "multiple-panes"),
    (False, True, False, "changed-pane"),
    (False, True, False, "changed-window"),
    (False, True, False, "changed-pane-path"),
    (False, True, False, "ended-before-signal"),
])
def test_graceful_stop_never_escalates(monkeypatch, capsys, tmp_path, force, finishes, release, refusal):
    import daylily_ec.aws.ssm as ssm

    _activate_dayec_runtime(monkeypatch)
    _patch_headnode_selection(monkeypatch)
    from daylily_ec import cli
    from daylily_ec.aws.ssm import HeadNodeTarget
    monkeypatch.setattr(cli, "_resolve_headnode_cli_target", lambda **kwargs:
                        ("daylily", "us-west-2", "cluster-a", HeadNodeTarget("cluster-a", "us-west-2", "i-mock")))
    monkeypatch.setattr(ssm, "wait_for_ssm_online", lambda *args, **kwargs: None)
    monkeypatch.setattr(ssm, "resolve_remote_user", lambda *args, **kwargs: "ubuntu")
    monkeypatch.setenv("DAYOA_AGENT_ID", "actual-caller")
    import daylily_ec.analysis_lock as locks
    def allow(*args, **kwargs):
        if refusal == "foreign-lock":
            raise locks.AnalysisLockError("foreign write lock")
        return {}
    monkeypatch.setattr(locks, "assert_operation_allowed", allow)
    cancel_jobs = refusal in {"foreign-job", "valid-jobs"}
    calls = []
    clock = iter([0, 0, 100])
    monkeypatch.setattr(time, "time", lambda: next(clock))
    sleeps = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    # Model the real Bash-controller/native-attempt topology. tmux says bash
    # throughout, including while dy-r ignores or delays Ctrl-C.
    from tests.test_analysis_status import _write_status_v2
    import daylily_ec.execution_status as status_module
    fixture_root = tmp_path / "capsule"
    fixture_repo = fixture_root / "daylily-omics-analysis"
    fixture_repo.mkdir(parents=True)
    snapshots = {}
    for terminal, code in [(False, None), (True, 130)]:
        _write_status_v2(fixture_root, controller_exit_code=code)
        payload = json.loads((fixture_repo / "status.json").read_text())
        payload["analysis"]["analysis_root"] = "/fsx/analysis_results/owner/analysis"
        payload["analysis"]["repo_path"] = "/fsx/analysis_results/owner/analysis/daylily-omics-analysis"
        payload["attempts"][0]["controller"]["session_name"] = "sess-1"
        snapshots[terminal] = payload
    target = {
        "schema_version": "dyec.controller_target.v2", "controller_id": "sess-1",
        "pid": 4242, "cwd": snapshots[False]["analysis"]["repo_path"],
        "analysis_root": snapshots[False]["analysis"]["analysis_root"],
        "log_path": snapshots[False]["analysis"]["repo_path"] + "/controller.log",
        "dag_path": snapshots[False]["analysis"]["repo_path"] + "/dag.svg",
        "status_attempt_id": "00000000-0000-4000-8000-333333333333",
    }
    if refusal == "foreign-attempt":
        target["status_attempt_id"] = "00000000-0000-4000-8000-444444444444"
    if refusal == "native-pid-mismatch":
        target["pid"] = 4243
    target_path = Path("/home/ubuntu/daylily-runs/sess-1/controller_target.json")
    original_is_file, original_read_text = Path.is_file, Path.read_text
    original_is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda path: False if path == target_path else original_is_symlink(path))
    monkeypatch.setattr(Path, "is_file", lambda path: True if path == target_path else original_is_file(path))
    monkeypatch.setattr(Path, "read_text", lambda path, *args, **kwargs:
                        json.dumps(target) if path == target_path else original_read_text(path, *args, **kwargs))
    status_reads = []
    post_signal_reads = []
    def native_receipt(path, *, repo_path, analysis_root):
        status_reads.append(path)
        # Initial receipt is running. Genuine delayed completion takes three
        # observations after sending Ctrl-C, with Bash still foreground.
        if any(c[:2] == ["tmux", "send-keys"] for c, _ in calls):
            post_signal_reads.append(path)
        after = len(post_signal_reads) >= (3 if refusal == "delayed-completion" else 1)
        if refusal == "ended-before-signal" and len(status_reads) > 1:
            after = True
        return status_module.validate_execution_status(
            snapshots[bool(finishes and after)], repo_path=repo_path, analysis_root=analysis_root)
    monkeypatch.setattr(status_module, "read_execution_status", native_receipt)

    def process(command, **kwargs):
        calls.append((command, kwargs))
        if command[:2] == ["tmux", "has-session"]:
            assert command[-1] == "=sess-1"
            if refusal == "prefix-only":
                # A real prefix target could match sess-1-other; exact target
                # reports no matching session and must never signal that pane.
                return subprocess.CompletedProcess(command, 1, "", "")
            killed = any(c[:2] == ["tmux", "kill-session"] for c, _ in calls)
            return subprocess.CompletedProcess(command, 1 if killed else 0, "", "")
        if command[:2] == ["tmux", "display-message"]:
            return subprocess.CompletedProcess(command, 0, "bash", "")
        if command[:2] == ["tmux", "list-panes"]:
            assert command[command.index("-t") + 1] == "=sess-1"
            pane = "/fsx/analysis_results/other/analysis" if refusal == "foreign-pane" else "/fsx/analysis_results/owner/analysis/daylily-omics-analysis"
            session_name = "sess-1-other" if refusal == "foreign-session" else "sess-1"
            pane_id = "=sess-1" if refusal == "invalid-pane" else "%14"
            window_id = "@2"
            if sum(c[:2] == ["tmux", "list-panes"] for c, _ in calls) > 1:
                if refusal == "changed-pane": pane_id = "%15"
                if refusal == "changed-window": window_id = "@3"
                if refusal == "changed-pane-path": pane += "/config"
            row = f"{session_name}\t$1\t{window_id}\t{pane_id}\t4241\t{pane}\n"
            if refusal == "multiple-panes": row += row.replace("%14", "%15")
            return subprocess.CompletedProcess(command, 0, row, "")
        if command[:2] == ["tmux", "send-keys"]:
            assert command == ["tmux", "send-keys", "-t", "%14", "C-c"]
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[0] == "squeue":
            cancelled = any(c[0] == "scancel" for c, _ in calls)
            return subprocess.CompletedProcess(command, 0, "" if cancelled else "101\tselected-job\n", "")
        if command[0] == "scontrol":
            workdir = "/fsx/analysis_results/other/analysis" if refusal == "foreign-job" else "/fsx/analysis_results/owner/analysis/daylily-omics-analysis"
            return subprocess.CompletedProcess(command, 0, f"JobId=101 UserId=ubuntu({os.getuid()}) WorkDir={workdir}", "")
        if command[:4] == ["dyec", "analysis", "lock", "release"]:
            assert kwargs["env"]["DAYOA_AGENT_ID"] == "actual-caller"
            return subprocess.CompletedProcess(command, 1, "", "Cannot release a lock owned by another agent")
        return subprocess.CompletedProcess(command, 0, "", "")

    def remote(instance, region, script, **kwargs):
        for line in script.splitlines():
            if line.startswith("export "):
                key, value = line[7:].split("=", 1)
                monkeypatch.setenv(key, shlex.split(value)[0])
        body = script.split("python3 - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        monkeypatch.setattr(subprocess, "run", process)
        if finishes:
            monkeypatch.setattr(time, "time", lambda: 0)
        if refusal == "foreign-attempt":
            with pytest.raises(status_module.ExecutionStatusError, match="does not contain controller attempt"):
                exec(compile(body, "remote-stop", "exec"), {})
        elif refusal == "native-pid-mismatch":
            with pytest.raises(SystemExit, match="native controller PID"):
                exec(compile(body, "remote-stop", "exec"), {})
        elif refusal == "prefix-only":
            with pytest.raises(SystemExit, match="exact requested tmux session not found"):
                exec(compile(body, "remote-stop", "exec"), {})
        elif refusal == "foreign-lock":
            with pytest.raises(locks.AnalysisLockError, match="foreign write lock"):
                exec(compile(body, "remote-stop", "exec"), {})
        elif refusal in {"foreign-pane", "foreign-job"}:
            with pytest.raises(SystemExit, match="outside the exact analysis root"):
                exec(compile(body, "remote-stop", "exec"), {})
        elif refusal in {"foreign-session", "invalid-pane"}:
            with pytest.raises(SystemExit, match="identity is invalid"):
                exec(compile(body, "remote-stop", "exec"), {})
        elif refusal == "multiple-panes":
            with pytest.raises(SystemExit, match="exactly one"):
                exec(compile(body, "remote-stop", "exec"), {})
        elif refusal in {"changed-pane", "changed-window", "changed-pane-path"}:
            with pytest.raises(SystemExit, match="changed before stop"):
                exec(compile(body, "remote-stop", "exec"), {})
        elif refusal == "ended-before-signal":
            with pytest.raises(SystemExit, match="ended before stop"):
                exec(compile(body, "remote-stop", "exec"), {})
        elif release:
            with pytest.raises(SystemExit, match="another agent"):
                exec(compile(body, "remote-stop", "exec"), {})
        elif not force and not finishes:
            with pytest.raises(SystemExit, match="tmux preserved"):
                exec(compile(body, "remote-stop", "exec"), {})
        else:
            exec(compile(body, "remote-stop", "exec"), {})
        # Stop here so the harness does not claim a successful remote receipt.
        raise RuntimeError("mock remote body executed")

    monkeypatch.setattr(ssm, "run_shell", remote)
    with pytest.raises(RuntimeError, match="mock remote body executed"):
        workflow_stop(profile="daylily", region="us-west-2", cluster="cluster-a",
                      session="sess-1", run_dir=None,
                      remote_user="ubuntu", cancel_slurm_jobs=cancel_jobs,
                      job_name_pattern="selected-job" if cancel_jobs else None,
                      timeout=120, force_kill_session=force,
                      analysis_root="/fsx/analysis_results/owner/analysis",
                      release_analysis_lock=release)
    killed = any(c[:2] == ["tmux", "kill-session"] for c, _ in calls)
    refused = refusal in {"foreign-lock", "foreign-pane", "foreign-job", "prefix-only", "foreign-attempt", "native-pid-mismatch",
                          "foreign-session", "invalid-pane", "multiple-panes", "changed-pane", "changed-window",
                          "changed-pane-path", "ended-before-signal"}
    assert killed is (force and not refused)
    assert any(c[0] == "scancel" for c, _ in calls) is (refusal == "valid-jobs")
    if refused:
        assert not any(c[:2] == ["tmux", "send-keys"] for c, _ in calls)
    if not force and not refused:
        assert not any(c[:2] == ["tmux", "display-message"] for c, _ in calls)
        assert len(status_reads) >= 2
        marker = capsys.readouterr().out.split("__DAYLILY_WORKFLOW_STOP__=", 1)[1]
        payload = json.loads(marker)
        assert payload["tmux_interrupt_completed"] is finishes
        assert payload["tmux_pane_id"] == "%14" and payload["tmux_window_id"] == "@2"
        assert payload["tmux_session_id"] == "$1"
        if finishes:
            assert payload["controller_attempt_id"] == target["status_attempt_id"]
            assert payload["controller_terminal_receipt"]["exit_code"] == 130
        if refusal == "delayed-completion":
            assert sleeps == [2, 2]


@pytest.mark.parametrize("root,agent,message", [
    (None, "caller", "--analysis-root is required"),
    ("/fsx/analysis_results/owner/analysis", "", "DAYOA_AGENT_ID"),
    ("/fsx/analysis_results", "caller", "must be exactly"),
])
def test_stop_missing_identity_refuses_before_target_resolution(monkeypatch, root, agent, message):
    from daylily_ec import cli
    import typer

    monkeypatch.setenv("DAYOA_AGENT_ID", agent)
    monkeypatch.setattr(cli, "_resolve_headnode_cli_target", lambda **kwargs:
                        pytest.fail("identity refusal must occur before any AWS target resolution"))
    with pytest.raises(typer.BadParameter, match=message):
        workflow_stop(profile="daylily", region="us-west-2", cluster="cluster-a",
                      session="sess-1", run_dir=None, remote_user="ubuntu",
                      cancel_slurm_jobs=False, job_name_pattern=None, timeout=120,
                      force_kill_session=False, analysis_root=root,
                      release_analysis_lock=False)


@pytest.mark.skipif(shutil.which("tmux") is None, reason="local tmux unavailable")
def test_actual_tmux_exact_session_resolves_unique_pane_and_ctrl_c_targets_only_that_pane(tmp_path):
    root = tmp_path.resolve() / "capsule"
    root.mkdir()
    socket = "dyec-pane-test-" + uuid.uuid4().hex[:12]
    def tmux(arguments):
        return subprocess.run(["tmux", "-f", "/dev/null", "-L", socket, *arguments],
                              capture_output=True, text=True)
    def checked(arguments):
        result = tmux(arguments)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()
    def until(predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if predicate(): return
            time.sleep(0.03)
        pytest.fail("private local tmux fixture did not reach expected foreground state")
    try:
        for name in ("sess-1", "sess-1-other"):
            pane = checked(["new-session", "-d", "-P", "-F", "#{pane_id}", "-s", name,
                            "-c", str(root), "bash", "--noprofile", "--norc", "-i"])
            # Detached creation can return before the child enters its working directory.
            # Let the fixture finish starting before invoking the unmodified stop guard.
            until(lambda: checked(["display-message", "-p", "-t", pane, "#{pane_current_path}"])
                  == str(root))
        source = inspect.getsource(workflow_stop)
        function = "def exact_tmux_pane():" + source.split("def exact_tmux_pane():", 1)[1].split(
            "selected_pane = exact_tmux_pane()", 1)[0]
        # Decode only outer f-string formatting in the actual generated Python function.
        function = function.replace("{{", "{").replace("}}", "}").replace("\\\\t", "\\t")
        namespace = dict(pathlib=pathlib, re=re, root=root, session_tmux="sess-1",
                         run=lambda command: tmux(command[1:]))
        exec(compile(function, "actual-generated-pane-resolver", "exec"), namespace)
        selected = namespace["exact_tmux_pane"]()
        other = checked(["list-panes", "-s", "-t", "=sess-1-other", "-F", "#{pane_id}"])
        assert selected["pane_id"] != other
        for pane in (selected["pane_id"], other):
            checked(["send-keys", "-t", pane, "sleep 60; printf NORMAL_COMPLETION", "C-m"])
        other_shell = int(checked(["display-message", "-p", "-t", other, "#{pane_pid}"]))
        def processes():
            raw = subprocess.check_output(["ps", "-axo", "pid=,ppid=,command="], text=True)
            return {int(fields[0]): (int(fields[1]), fields[2]) for line in raw.splitlines()
                    if len(fields := line.split(None, 2)) == 3}
        def foreground_sleep(shell_pid):
            return next((pid for pid, (parent, command) in processes().items()
                         if parent == shell_pid and command.endswith("sleep 60")), None)
        until(lambda: foreground_sleep(selected["pane_pid"]) and foreground_sleep(other_shell))
        selected_sleep = foreground_sleep(selected["pane_pid"])
        other_sleep = foreground_sleep(other_shell)
        assert namespace["exact_tmux_pane"]() == selected
        namespace["selected_pane"] = selected
        interrupt_line = next(line.strip() for line in source.splitlines() if "interrupt = run(" in line)
        exec(compile(interrupt_line, "actual-generated-send-keys", "exec"), namespace)
        assert namespace["interrupt"].returncode == 0
        until(lambda: selected_sleep not in processes())
        assert other_sleep in processes()  # Prefix-related session never receives Ctrl-C.
        checked(["capture-pane", "-p", "-t", selected["pane_id"], "-S", "-20"])
        checked(["new-window", "-t", "=sess-1", "-c", str(root), "bash --noprofile --norc -i"])
        with pytest.raises(SystemExit, match="exactly one"):
            namespace["exact_tmux_pane"]()
    finally:
        tmux(["kill-server"])  # Only this private local test server; no remote/default server.
