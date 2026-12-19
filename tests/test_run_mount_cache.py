from __future__ import annotations

import os
import subprocess

import pytest
from typer.testing import CliRunner

from daylily_ec import run_mount_cache as cache
from daylily_ec.cli import app
from daylily_ec.run_mounts import RunMountError


@pytest.fixture
def mounted(tmp_path, monkeypatch):
    fsx = tmp_path / "fsx"
    allowed = fsx / "run_dir_mounts"
    run = allowed / "run-one"
    run.mkdir(parents=True)
    monkeypatch.setattr(cache, "HEADNODE_RUN_MOUNT_ROOT", str(allowed))
    monkeypatch.setattr(cache, "_mount_points", lambda: [(fsx, "lustre")])
    monkeypatch.setattr(cache.shutil, "which", lambda name: "/usr/bin/" + name)
    calls = []
    real_run = cache.subprocess.run

    def release(argv, **kwargs):
        if "hsm_release" not in argv:
            return real_run(argv, **kwargs)
        calls.append(argv)
        assert argv[:4] == ["/usr/bin/sudo", "-n", "/usr/bin/lfs", "hsm_release"]
        assert kwargs["timeout"] == 120
        assert not kwargs.get("shell", False)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(cache.subprocess, "run", release)
    return fsx, run, calls


def test_recursive_release_all_regular_formats_and_literal_argv(mounted):
    _, run, calls = mounted
    sub = run / "cell one"
    sub.mkdir()
    reads = [run / "reads.fastq", sub / "sample ' $(touch nope).fastq.gz", sub / "a.cram", sub / "x.fq.gz"]
    reads += [sub / "a.cram.crai", run / "summary.txt", run / "a.bam", run / "a.bcl", run / "a.cbcl", run / "a.pod5", run / ".hidden", run / "reads.fastq.ora", run / "reads.fq.ora"]
    for p in reads:
        p.write_bytes(b"cached")
    result = cache.release_run_cache(str(run))
    assert result["ok"] and result["files_accepted"] == len(reads)
    assert {p for call in calls for p in call[4:]} == {str(p) for p in reads}
    assert all(p.exists() for p in reads)


def test_patterns_narrow_all_regular_file_types(mounted):
    _, run, calls = mounted
    for name in ("HG002.cram", "NA12878.cram", "HG002.txt", "HG002.fastq.gz"):
        (run / name).write_bytes(b"cached")
    result = cache.release_run_cache(str(run), patterns=["HG00?.cram", "*.txt"])
    assert result["files_accepted"] == 2
    assert {p for call in calls for p in call[4:]} == {str(run / "HG002.cram"), str(run / "HG002.txt")}


@pytest.mark.parametrize("selection", ["root", "writable", "prefix", "dotdot", "relative"])
def test_refuses_outside_namespace_before_any_release(mounted, selection):
    fsx, run, calls = mounted
    choices = {
        "root": str(run.parent), "writable": str(fsx / "analysis_results"),
        "prefix": str(fsx / "run_dir_mounts-other" / "x"),
        "dotdot": str(run / ".." / "run-one"), "relative": "run_dir_mounts/run-one",
    }
    with pytest.raises(RunMountError):
        cache.release_run_cache(choices[selection])
    assert calls == []


def test_symlink_and_hardlink_cannot_release_writable_inode(mounted):
    fsx, run, calls = mounted
    writable = fsx / "analysis_results"
    writable.mkdir()
    source = writable / "a.cram"
    source.touch()
    (run / "linked.cram").symlink_to(source)
    (run / "linked-dir").symlink_to(writable, target_is_directory=True)
    os.link(source, run / "hard.cram")
    result = cache.release_run_cache(str(run))
    assert result["ok"] and result["skipped_links"] == 3
    assert result["files_accepted"] == 0 and calls == []
    result = cache.release_run_cache(str(run / "linked-dir"))
    assert result["skipped_links"] == 1 and not result["files_accepted"]


@pytest.mark.parametrize("where", ["target", "ancestor", "child"])
@pytest.mark.parametrize("marker", [".dyec_rw", ".atlas_rw"])
def test_refuses_writable_marker(mounted, where, marker):
    _, run, calls = mounted
    child = run / "child"
    child.mkdir()
    marker_parent = {"target": run, "ancestor": run.parent, "child": child}[where]
    (marker_parent / marker).touch()
    (child / "a.cram").touch()
    if where == "child":
        result = cache.release_run_cache(str(run))
        assert not result["ok"] and "writable" in result["error"]
    else:
        with pytest.raises(RunMountError, match="writable"):
            cache.release_run_cache(str(run))
    assert not calls


@pytest.mark.parametrize("nested", [False, True])
def test_refuses_non_lustre_and_nested_bind_mounts(mounted, monkeypatch, nested):
    fsx, run, calls = mounted
    (run / "a.cram").write_bytes(b"cached")
    mounts = [(fsx, "lustre"), (run, "lustre")] if nested else [(fsx, "ext4")]
    monkeypatch.setattr(cache, "_mount_points", lambda: mounts)
    with pytest.raises(RunMountError, match="mount"):
        cache.release_run_cache(str(run))
    assert not calls


def test_batches_are_bounded_and_hsm_failure_is_not_success(mounted, monkeypatch):
    _, run, calls = mounted
    monkeypatch.setattr(cache, "MAX_BATCH_BYTES", 600)
    for n in range(150):
        (run / f"{n:03d}.fastq.gz").write_bytes(b"cached")
    result = cache.release_run_cache(str(run))
    assert result["ok"] and result["files_accepted"] == 150
    assert all(len(c[4:]) == 1 for c in calls)
    assert all(sum(len(os.fsencode(p)) + 1 for p in c[4:]) <= 600 for c in calls)
    monkeypatch.setattr(cache.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "file is busy"))
    result = cache.release_run_cache(str(run))
    assert not result["ok"] and result["files_accepted"] == 0
    assert "busy" in result["error"]


def test_single_inode_requests_avoid_fsx_e2big(mounted, monkeypatch):
    _, run, calls = mounted
    accepted = []

    def fsx_release(argv, **kwargs):
        if len(argv[4:]) > 1:
            return subprocess.CompletedProcess(argv, 7, "", "Argument list too long")
        accepted.extend(argv[4:])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(cache.subprocess, "run", fsx_release)
    for n in range(65):
        (run / f"{n:03d}.fastq.gz").write_bytes(b"cached")
    result = cache.release_run_cache(str(run))
    assert result["ok"] and result["files_accepted"] == 65
    assert result["batches_accepted"] == 65
    assert result["unconfirmed_batch_files"] == 0
    assert len(set(accepted)) == 65


def test_cli_directory_only_json_and_failure_rc(mounted, monkeypatch):
    _, run, calls = mounted
    (run / "a.cram").write_bytes(b"cached")
    result = CliRunner().invoke(app, ["--json", "mounts", "release-cache", str(run)])
    assert result.exit_code == 0, result.output
    assert '"files_accepted": 1' in result.output
    calls.clear()
    result = CliRunner().invoke(app, ["mounts", "release-cache", str(run.parent)])
    assert result.exit_code == 1 and not calls


@pytest.mark.parametrize("pattern", ["", "../*", "run/*.cram", "a\\b", "x\0y"])
def test_rejects_path_patterns(mounted, pattern):
    _, run, calls = mounted
    with pytest.raises(RunMountError, match="filename glob"):
        cache.release_run_cache(str(run), patterns=[pattern])
    assert not calls
