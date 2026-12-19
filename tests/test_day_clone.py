from __future__ import annotations

import importlib.util
from importlib.machinery import SourceFileLoader
import os
from pathlib import Path
import shlex
import subprocess

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_day_clone():
    script_path = REPO_ROOT / "bin" / "headnode_utils" / "day-clone"
    loader = SourceFileLoader("day_clone_under_test", str(script_path))
    spec = importlib.util.spec_from_loader("day_clone_under_test", loader)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_configs(
    tmp_path: Path,
    *,
    include_ssh_url: bool = True,
    clone_transport: str = "https",
    auth_mode: str = "none",
) -> tuple[Path, Path, Path]:
    config_dir = tmp_path / "config"
    clone_root = tmp_path / "analysis_results"
    clone_root.mkdir()
    config_dir.mkdir()
    global_config = config_dir / "daylily_cli_global.yaml"
    global_config.write_text(
        f"daylily:\n  analysis_root: {clone_root}\n",
        encoding="utf-8",
    )
    ssh_line = (
        "    ssh_url: git@github.com:Daylily-Informatics/test-repo.git\n" if include_ssh_url else ""
    )
    available_repos = config_dir / "daylily_pipeline_command_catalog.yaml"
    available_repos.write_text(
        "default_repository: test-repo\n"
        "repositories:\n"
        "  test-repo:\n"
        f"    clone_transport: {clone_transport}\n"
        f"    auth_mode: {auth_mode}\n"
        "    https_url: https://github.com/Daylily-Informatics/test-repo.git\n"
        f"{ssh_line}"
        "    default_ref: main\n"
        "    relative_path: test-repo\n",
        encoding="utf-8",
    )
    return global_config, available_repos, clone_root


def _patch_day_clone_paths(module, global_config: Path, available_repos: Path, monkeypatch) -> None:
    monkeypatch.setattr(module, "GLOBAL_CONFIG_PATH", str(global_config))
    monkeypatch.setattr(module, "AVAILABLE_REPOS_PATH", str(available_repos))


def _patch_cluster_name_source(
    module, monkeypatch, tmp_path: Path, text: str = "stack_name=dyec-515\n"
) -> Path:
    cfnconfig = tmp_path / "cfnconfig"
    cfnconfig.write_text(text, encoding="utf-8")
    monkeypatch.setattr(module, "CLUSTER_NAME_CONFIG_PATHS", (str(cfnconfig),))
    for key in module.CLUSTER_NAME_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    return cfnconfig


def _patch_deploy_key_files(module, monkeypatch, tmp_path: Path) -> tuple[Path, Path]:
    deploy_config = tmp_path / "github_deploy_keys.yaml"
    deploy_config.write_text(
        "config_version: 1\n"
        "deploy_keys:\n"
        "  test-repo:\n"
        "    region: us-west-2\n"
        "    secret_arn: arn:aws:secretsmanager:us-west-2:123456789012:secret:test\n",
        encoding="utf-8",
    )
    known_hosts = tmp_path / "github_known_hosts"
    known_hosts.write_text("github.com ssh-ed25519 test-host-key\n", encoding="utf-8")
    monkeypatch.setattr(module, "DEPLOY_KEYS_PATH", str(deploy_config))
    monkeypatch.setattr(module, "GITHUB_KNOWN_HOSTS_PATH", str(known_hosts))
    return deploy_config, known_hosts


def _disable_cluster_name_sources(module, monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(module, "CLUSTER_NAME_CONFIG_PATHS", (str(tmp_path / "missing-cfnconfig"),))
    for key in module.CLUSTER_NAME_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_day_clone_defaults_to_headnode_cluster_name_and_https_transport(monkeypatch, tmp_path):
    module = _load_day_clone()
    global_config, available_repos, clone_root = _write_configs(tmp_path)
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)
    _patch_cluster_name_source(module, monkeypatch, tmp_path)
    clone_calls: list[list[str]] = []

    def fake_run(cmd, check):
        clone_calls.append(cmd)
        assert check is True
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    rc = module.main(["--destination", "analysis", "--repository", "test-repo"])

    assert rc == 0
    assert clone_calls == [
        [
            "git",
            "clone",
            "--recurse-submodules",
            "--branch",
            "main",
            "https://github.com/Daylily-Informatics/test-repo.git",
            str(clone_root / "dyec-515" / "analysis" / "test-repo"),
        ]
    ]


def test_day_clone_short_destination_and_tag_clone_default_repository(monkeypatch, tmp_path):
    module = _load_day_clone()
    global_config, available_repos, clone_root = _write_configs(tmp_path)
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)
    _patch_cluster_name_source(module, monkeypatch, tmp_path)
    clone_calls: list[list[str]] = []

    def fake_run(cmd, check):
        clone_calls.append(cmd)
        assert check is True
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    rc = module.main(["-d", "analysis", "-t", "2.0.44"])

    assert rc == 0
    assert clone_calls == [
        [
            "git",
            "clone",
            "--recurse-submodules",
            "--branch",
            "2.0.44",
            "https://github.com/Daylily-Informatics/test-repo.git",
            str(clone_root / "dyec-515" / "analysis" / "test-repo"),
        ]
    ]


def test_day_clone_accepts_new_lock_initialized_workspace(monkeypatch, tmp_path):
    module = _load_day_clone()
    global_config, available_repos, clone_root = _write_configs(tmp_path)
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)
    _patch_cluster_name_source(module, monkeypatch, tmp_path)
    workspace = clone_root / "dyec-515" / "analysis"
    (workspace / ".dayoa_agent" / "write.lock").mkdir(parents=True)
    clone_calls: list[list[str]] = []

    def fake_run(cmd, check):
        clone_calls.append(cmd)
        assert check is True
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    rc = module.main(["-d", "analysis", "-t", "2.0.44"])

    assert rc == 0
    assert clone_calls[0][-1] == str(workspace / "test-repo")


def test_day_clone_rejects_lock_initialized_workspace_with_analysis_data(
    monkeypatch, tmp_path, capsys
):
    module = _load_day_clone()
    global_config, available_repos, clone_root = _write_configs(tmp_path)
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)
    _patch_cluster_name_source(module, monkeypatch, tmp_path)
    workspace = clone_root / "dyec-515" / "analysis"
    (workspace / ".dayoa_agent" / "write.lock").mkdir(parents=True)
    (workspace / "existing.txt").write_text("analysis data\n", encoding="utf-8")

    rc = module.main(["-d", "analysis", "-t", "2.0.44"])

    assert rc == 1
    assert "already exists" in capsys.readouterr().err


def test_day_clone_full_sha_clones_then_detaches(monkeypatch, tmp_path):
    module = _load_day_clone()
    global_config, available_repos, clone_root = _write_configs(tmp_path)
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)
    _patch_cluster_name_source(module, monkeypatch, tmp_path)
    clone_calls: list[list[str]] = []
    commit_sha = "9f442ed1f32ecb19cf0163c41d196974f8198364"
    target = str(clone_root / "dyec-515" / "analysis" / "test-repo")

    def fake_run(cmd, **kwargs):
        clone_calls.append(cmd)
        assert kwargs["check"] is True
        if cmd[-3:] == ["rev-parse", "--verify", f"{commit_sha}^{{commit}}"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{commit_sha}\n")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    rc = module.main(["-d", "analysis", "-t", commit_sha])

    assert rc == 0
    assert clone_calls == [
        [
            "git",
            "clone",
            "--recurse-submodules",
            "--no-checkout",
            "https://github.com/Daylily-Informatics/test-repo.git",
            target,
        ],
        ["git", "-C", target, "rev-parse", "--verify", f"{commit_sha}^{{commit}}"],
        ["git", "-C", target, "checkout", "--detach", commit_sha],
        ["git", "-C", target, "submodule", "update", "--init", "--recursive"],
    ]


def test_day_clone_explicit_branch_ref_is_normalized(monkeypatch, tmp_path):
    module = _load_day_clone()
    clone_calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        clone_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    module.clone_repository(
        "git@github.com:Daylily-Informatics/test-repo.git",
        str(tmp_path / "clone"),
        "refs/heads/jem-dev",
    )

    assert clone_calls == [
        [
            "git",
            "clone",
            "--recurse-submodules",
            "--branch",
            "jem-dev",
            "git@github.com:Daylily-Informatics/test-repo.git",
            str(tmp_path / "clone"),
        ]
    ]


def test_day_clone_short_tag_still_requires_destination(monkeypatch, tmp_path, capsys):
    module = _load_day_clone()
    global_config, available_repos, _clone_root = _write_configs(tmp_path)
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)

    rc = module.main(["-t", "2.0.44"])

    assert rc == 1
    assert "--destination (-d) is required" in capsys.readouterr().err


def test_day_clone_prefers_exported_cluster_name_when_executing_entity_unset(monkeypatch, tmp_path):
    module = _load_day_clone()
    global_config, available_repos, clone_root = _write_configs(tmp_path)
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)
    _disable_cluster_name_sources(module, monkeypatch, tmp_path)
    monkeypatch.setenv("DAYLILY_CLUSTER_NAME", "env-cluster")
    clone_calls: list[list[str]] = []

    def fake_run(cmd, check):
        clone_calls.append(cmd)
        assert check is True
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    rc = module.main(["--destination", "analysis", "--repository", "test-repo"])

    assert rc == 0
    assert clone_calls[0][-1] == str(clone_root / "env-cluster" / "analysis" / "test-repo")


def test_day_clone_requires_cluster_identity_when_executing_entity_unset(
    monkeypatch, tmp_path, capsys
):
    module = _load_day_clone()
    global_config, available_repos, _clone_root = _write_configs(tmp_path)
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)
    _disable_cluster_name_sources(module, monkeypatch, tmp_path)

    rc = module.main(["--destination", "analysis", "--repository", "test-repo"])

    assert rc == 1
    assert "ParallelCluster cluster identity is unavailable" in capsys.readouterr().err


def test_day_clone_uses_explicit_executing_entity(monkeypatch, tmp_path):
    module = _load_day_clone()
    global_config, available_repos, clone_root = _write_configs(tmp_path)
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)
    monkeypatch.setenv("USER", "ubuntu")
    clone_calls: list[list[str]] = []

    def fake_run(cmd, check):
        clone_calls.append(cmd)
        assert check is True
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    rc = module.main(
        [
            "--destination",
            "analysis",
            "--executing-entity",
            "ursa",
            "--repository",
            "test-repo",
        ]
    )

    assert rc == 0
    assert clone_calls[0][-1] == str(clone_root / "ursa" / "analysis" / "test-repo")


def test_day_clone_rejects_unsafe_executing_entity(monkeypatch, tmp_path, capsys):
    module = _load_day_clone()
    global_config, available_repos, _clone_root = _write_configs(tmp_path)
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)

    rc = module.main(
        [
            "--destination",
            "analysis",
            "--executing-entity",
            "../bad",
            "--repository",
            "test-repo",
        ]
    )

    assert rc == 1
    assert "executing_entity" in capsys.readouterr().err


def test_day_clone_ssh_transport_uses_ssh_url(monkeypatch, tmp_path):
    module = _load_day_clone()
    global_config, available_repos, clone_root = _write_configs(
        tmp_path,
        clone_transport="ssh",
    )
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)
    _patch_cluster_name_source(module, monkeypatch, tmp_path)
    clone_calls: list[list[str]] = []

    def fake_run(cmd, check):
        clone_calls.append(cmd)
        assert check is True
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    rc = module.main(["--destination", "analysis", "--repository", "test-repo", "-w", "ssh"])

    assert rc == 0
    assert clone_calls == [
        [
            "git",
            "clone",
            "--recurse-submodules",
            "--branch",
            "main",
            "git@github.com:Daylily-Informatics/test-repo.git",
            str(clone_root / "dyec-515" / "analysis" / "test-repo"),
        ]
    ]


def test_day_clone_ssh_transport_requires_ssh_url(monkeypatch, tmp_path, capsys):
    module = _load_day_clone()
    global_config, available_repos, _clone_root = _write_configs(
        tmp_path,
        include_ssh_url=False,
        clone_transport="ssh",
    )
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)
    _patch_cluster_name_source(module, monkeypatch, tmp_path)

    rc = module.main(["--destination", "analysis", "--repository", "test-repo", "-w", "ssh"])

    assert rc == 1
    assert "does not define a ssh_url" in capsys.readouterr().err


def test_day_clone_aws_deploy_key_uses_strict_temporary_ssh_identity(
    monkeypatch,
    tmp_path,
):
    module = _load_day_clone()
    global_config, available_repos, clone_root = _write_configs(
        tmp_path,
        clone_transport="ssh",
        auth_mode="aws_deploy_key",
    )
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)
    _patch_cluster_name_source(module, monkeypatch, tmp_path)
    _patch_deploy_key_files(module, monkeypatch, tmp_path)
    monkeypatch.setattr(
        module,
        "fetch_deploy_key",
        lambda _secret_arn, _region: (
            "-----BEGIN OPENSSH PRIVATE KEY-----\nprivate-test-material\n"
            "-----END OPENSSH PRIVATE KEY-----\n"
        ),
    )
    key_paths: list[str] = []
    clone_calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        clone_calls.append(cmd)
        env = kwargs["env"]
        ssh_command = shlex.split(env["GIT_SSH_COMMAND"])
        key_path = ssh_command[ssh_command.index("-i") + 1]
        key_paths.append(key_path)
        assert os.path.isfile(key_path)
        assert oct(os.stat(key_path).st_mode & 0o777) == "0o600"
        assert "IdentitiesOnly=yes" in ssh_command
        assert "StrictHostKeyChecking=yes" in ssh_command
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    rc = module.main(["--destination", "analysis", "--repository", "test-repo"])

    assert rc == 0
    assert clone_calls[0][0:5] == [
        "git",
        "clone",
        "--recurse-submodules",
        "--branch",
        "main",
    ]
    assert clone_calls[0][-2] == "git@github.com:Daylily-Informatics/test-repo.git"
    assert clone_calls[0][-1] == str(clone_root / "dyec-515" / "analysis" / "test-repo")
    assert key_paths
    assert all(not os.path.exists(path) for path in key_paths)


def test_day_clone_check_auth_uses_deploy_key_without_destination(monkeypatch, tmp_path):
    module = _load_day_clone()
    global_config, available_repos, _clone_root = _write_configs(
        tmp_path,
        clone_transport="ssh",
        auth_mode="aws_deploy_key",
    )
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)
    _patch_deploy_key_files(module, monkeypatch, tmp_path)
    monkeypatch.setattr(
        module,
        "fetch_deploy_key",
        lambda *_args: (
            "-----BEGIN OPENSSH PRIVATE KEY-----\nprivate-test-material\n"
            "-----END OPENSSH PRIVATE KEY-----\n"
        ),
    )
    calls: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    rc = module.main(["--check-auth", "--repository", "test-repo", "--git-tag", "2.0.44"])

    assert rc == 0
    assert calls[0][0] == [
        "git",
        "ls-remote",
        "--exit-code",
        "git@github.com:Daylily-Informatics/test-repo.git",
        "refs/heads/2.0.44",
        "refs/tags/2.0.44",
    ]
    assert "env" in calls[0][1]


def test_day_clone_fetch_existing_uses_configured_deploy_key_transport(monkeypatch, tmp_path):
    module = _load_day_clone()
    global_config, available_repos, _clone_root = _write_configs(
        tmp_path,
        clone_transport="ssh",
        auth_mode="aws_deploy_key",
    )
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)
    _patch_deploy_key_files(module, monkeypatch, tmp_path)
    monkeypatch.setattr(
        module,
        "fetch_deploy_key",
        lambda *_args: (
            "-----BEGIN OPENSSH PRIVATE KEY-----\nprivate-test-material\n"
            "-----END OPENSSH PRIVATE KEY-----\n"
        ),
    )
    existing_repo = tmp_path / "existing-repo"
    existing_repo.mkdir()
    calls: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    rc = module.main(
        [
            "--fetch-existing",
            str(existing_repo),
            "--repository",
            "test-repo",
            "--git-tag",
            "codex/continuation-fix",
        ]
    )

    assert rc == 0
    assert calls[0][0] == [
        "git",
        "-C",
        str(existing_repo),
        "rev-parse",
        "--is-inside-work-tree",
    ]
    assert calls[1][0] == [
        "git",
        "-C",
        str(existing_repo),
        "fetch",
        "--quiet",
        "--tags",
        "git@github.com:Daylily-Informatics/test-repo.git",
        "codex/continuation-fix",
    ]
    assert all("env" in kwargs for _, kwargs in calls)


def test_day_clone_check_auth_validates_full_sha_with_bounded_fetch(monkeypatch, tmp_path):
    module = _load_day_clone()
    commit_sha = "9f442ed1f32ecb19cf0163c41d196974f8198364"
    calls: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if cmd[-2:] == ["rev-parse", "FETCH_HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{commit_sha}\n")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    module.check_repository_access(
        "git@github.com:Daylily-Informatics/test-repo.git",
        commit_sha,
    )

    assert calls[0][0] == [
        "git",
        "ls-remote",
        "git@github.com:Daylily-Informatics/test-repo.git",
    ]
    assert calls[1][0][0:3] == ["git", "init", "--bare"]
    temp_repo = calls[1][0][3]
    assert calls[2][0] == [
        "git",
        "-C",
        temp_repo,
        "fetch",
        "--depth=1",
        "git@github.com:Daylily-Informatics/test-repo.git",
        commit_sha,
    ]
    assert calls[3][0] == ["git", "-C", temp_repo, "rev-parse", "FETCH_HEAD"]
    assert not os.path.exists(temp_repo)


def test_day_clone_check_auth_accepts_explicit_branch_ref(monkeypatch):
    module = _load_day_clone()
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    module.check_repository_access(
        "git@github.com:Daylily-Informatics/test-repo.git",
        "refs/heads/jem-dev",
    )

    assert calls == [
        [
            "git",
            "ls-remote",
            "--exit-code",
            "git@github.com:Daylily-Informatics/test-repo.git",
            "refs/heads/jem-dev",
        ]
    ]


def test_day_clone_deploy_key_cleanup_survives_clone_failure(monkeypatch, tmp_path, capsys):
    module = _load_day_clone()
    global_config, available_repos, _clone_root = _write_configs(
        tmp_path,
        clone_transport="ssh",
        auth_mode="aws_deploy_key",
    )
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)
    _patch_cluster_name_source(module, monkeypatch, tmp_path)
    _patch_deploy_key_files(module, monkeypatch, tmp_path)
    monkeypatch.setattr(
        module,
        "fetch_deploy_key",
        lambda *_args: (
            "-----BEGIN OPENSSH PRIVATE KEY-----\nprivate-test-material\n"
            "-----END OPENSSH PRIVATE KEY-----\n"
        ),
    )
    key_paths: list[str] = []

    def fake_run(cmd, **kwargs):
        ssh_command = shlex.split(kwargs["env"]["GIT_SSH_COMMAND"])
        key_paths.append(ssh_command[ssh_command.index("-i") + 1])
        raise subprocess.CalledProcessError(128, cmd)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    rc = module.main(["--destination", "analysis", "--repository", "test-repo"])

    assert rc == 1
    assert "Git clone failed with exit code 128" in capsys.readouterr().err
    assert key_paths
    assert all(not os.path.exists(path) for path in key_paths)


def test_day_clone_rejects_transport_override_for_deploy_key_repo(
    monkeypatch,
    tmp_path,
    capsys,
):
    module = _load_day_clone()
    global_config, available_repos, _clone_root = _write_configs(
        tmp_path,
        clone_transport="ssh",
        auth_mode="aws_deploy_key",
    )
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)

    rc = module.main(
        ["--destination", "analysis", "--repository", "test-repo", "--which-one", "https"]
    )

    assert rc == 1
    assert "requires ssh transport" in capsys.readouterr().err


def test_day_clone_requires_explicit_default_repository(monkeypatch, tmp_path, capsys):
    module = _load_day_clone()
    global_config, available_repos, _clone_root = _write_configs(tmp_path)
    available_repos.write_text(
        "repositories:\n"
        "  test-repo:\n"
        "    clone_transport: https\n"
        "    auth_mode: none\n"
        "    https_url: https://github.com/Daylily-Informatics/test-repo.git\n"
        "    default_ref: main\n"
        "    relative_path: test-repo\n",
        encoding="utf-8",
    )
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)

    rc = module.main(["--destination", "analysis"])

    assert rc == 2
    assert "Missing default_repository" in capsys.readouterr().err


def test_day_clone_list_accepts_real_repository_catalog(monkeypatch, tmp_path, capsys):
    module = _load_day_clone()
    global_config, available_repos, _clone_root = _write_configs(tmp_path)
    available_repos.write_text(
        (REPO_ROOT / "config" / "daylily_pipeline_command_catalog.yaml").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)

    rc = module.main(["--list"])

    out = capsys.readouterr()
    assert rc == 0
    assert (
        "day-clone --repository <repo-key> --destination <analysis-id> --git-tag <ref>" in out.out
    )
    assert "day-clone -d <analysis-id> -t <ref>" in out.out
    assert "daylily-omics-analysis" in out.out
    assert "Error:" not in out.err


def test_day_clone_list_accepts_list_valued_command_metadata(monkeypatch, tmp_path, capsys):
    module = _load_day_clone()
    global_config, available_repos, _clone_root = _write_configs(tmp_path)
    available_repos.write_text(
        "command_catalog_version: 1\n"
        "default_repository: test-repo\n"
        "repositories:\n"
        "  test-repo:\n"
        "    display_name: Test Repo\n"
        "    clone_transport: https\n"
        "    auth_mode: none\n"
        "    https_url: https://github.com/Daylily-Informatics/test-repo.git\n"
        "    default_ref: main\n"
        "    relative_path: test-repo\n"
        "    analysis_commands:\n"
        "      - command_id: sample_command\n"
        "        targets:\n"
        "          - produce_alignstats\n",
        encoding="utf-8",
    )
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)

    rc = module.main(["--list"])

    assert rc == 0
    assert "test-repo: Test Repo" in capsys.readouterr().out


def test_day_clone_invalid_available_repositories_yaml_exits_2(monkeypatch, tmp_path, capsys):
    module = _load_day_clone()
    global_config, available_repos, _clone_root = _write_configs(tmp_path)
    available_repos.write_text(
        "default_repository: [unterminated\n",
        encoding="utf-8",
    )
    _patch_day_clone_paths(module, global_config, available_repos, monkeypatch)

    rc = module.main(["--list"])

    err = capsys.readouterr().err
    assert rc == 2
    assert "Invalid YAML" in err
    assert str(available_repos) in err


def test_packaged_day_clone_matches_source_day_clone():
    source = REPO_ROOT / "bin" / "headnode_utils" / "day-clone"
    packaged = (
        REPO_ROOT / "daylily_ec" / "resources" / "payload" / "bin" / "headnode_utils" / "day-clone"
    )

    assert packaged.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")


def test_packaged_github_known_hosts_matches_source():
    source = REPO_ROOT / "config" / "github_known_hosts"
    packaged = REPO_ROOT / "daylily_ec" / "resources" / "payload" / "config" / "github_known_hosts"

    assert packaged.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")


def test_packaged_squeue_helpers_match_source_helpers():
    for helper in ("sq", "sqq"):
        source = REPO_ROOT / "bin" / "headnode_utils" / helper
        packaged = (
            REPO_ROOT / "daylily_ec" / "resources" / "payload" / "bin" / "headnode_utils" / helper
        )

        assert packaged.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")


def _offline_git_environment():
    env = os.environ.copy()
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ALLOW_PROTOCOL="file",
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
    )
    return env


def _fixture_git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True, env=_offline_git_environment(),
    ).stdout.strip()


def _six_descendant_repository(tmp_path):
    repo = tmp_path / "origin"
    repo.mkdir()
    _fixture_git(repo, "init", "-b", "fixture-main")
    _fixture_git(repo, "config", "user.name", "Local fixture")
    _fixture_git(repo, "config", "user.email", "fixture@example.invalid")
    tracked = repo / "source.txt"
    tracked.write_text("base\n")
    _fixture_git(repo, "add", "source.txt")
    _fixture_git(repo, "commit", "-m", "base")
    _fixture_git(repo, "tag", "-a", "19.0.54", "-m", "genuine fixture ancestor")
    for number in range(6):
        tracked.write_text(f"descendant {number}\n")
        _fixture_git(repo, "commit", "-am", f"descendant {number}")
    return repo, _fixture_git(repo, "rev-parse", "HEAD")


def _shallow_existing_fixture(tmp_path):
    source, commit = _six_descendant_repository(tmp_path)
    target = tmp_path / "existing"
    _fixture_git(tmp_path, "clone", source.as_uri(), str(target))
    _fixture_git(target, "fetch", "--depth=1", "origin", commit)
    _fixture_git(target, "checkout", "--detach", commit)
    (target / "runtime.yaml").write_text("unchanged: true\n")
    for number in range(6):
        (target / f"manifest{number}.tsv").write_text(f"fixture\t{number}\n")
    return source, target, commit


def _existing_state(target):
    files = [target / "source.txt", target / "runtime.yaml"]
    files.extend(target.glob("manifest*.tsv"))
    files.extend(target / ".git" / name for name in ("config", "index", "FETCH_HEAD"))
    return {
        "head": _fixture_git(target, "rev-parse", "HEAD"),
        "tree": _fixture_git(target, "rev-parse", "HEAD^{tree}"),
        "refs": _fixture_git(target, "show-ref"),
        "files": {str(p.relative_to(target)): p.read_bytes() for p in files},
    }


def test_full_sha_clone_preserves_complete_ancestry_offline(tmp_path):
    module = _load_day_clone()
    source, commit = _six_descendant_repository(tmp_path)
    target = tmp_path / "clone"

    module.clone_repository(
        source.as_uri(), str(target), commit, git_env=_offline_git_environment(),
    )

    assert _fixture_git(target, "rev-parse", "HEAD") == commit
    assert _fixture_git(target, "rev-parse", "--is-shallow-repository") == "false"
    assert _fixture_git(target, "describe", "--tags", "--abbrev=0") == "19.0.54"
    assert _fixture_git(target, "rev-list", "--count", "19.0.54..HEAD") == "6"


def test_bounded_history_fetch_preserves_existing_capsule_offline(tmp_path):
    module = _load_day_clone()
    source, target, commit = _shallow_existing_fixture(tmp_path)
    before = _existing_state(target)
    assert _fixture_git(target, "rev-list", "--count", "HEAD") == "1"
    _fixture_git(source, "tag", "-a", "unrequested-tag", "-m", "must not fetch")
    _fixture_git(source, "branch", "unrequested-branch")

    module.fetch_existing_repository_ref(
        str(target), source.as_uri(), commit, fetch_depth=7,
        git_env=_offline_git_environment(),
    )

    assert _existing_state(target) == before
    assert _fixture_git(target, "describe", "--tags", "--abbrev=0") == "19.0.54"
    assert _fixture_git(target, "rev-list", "--count", "HEAD") == "7"


def test_full_sha_clone_missing_commit_fails_without_fetch_offline(tmp_path, monkeypatch):
    module = _load_day_clone()
    source, _commit = _six_descendant_repository(tmp_path)
    calls = []
    real_run = subprocess.run

    def record(cmd, **kwargs):
        calls.append(cmd)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(module.subprocess, "run", record)
    with pytest.raises(RuntimeError):
        module.clone_repository(
            source.as_uri(), str(tmp_path / "clone"), "0" * 40,
            git_env=_offline_git_environment(),
        )
    assert not any("fetch" in cmd or "checkout" in cmd for cmd in calls)


@pytest.mark.parametrize("args", [
    ["--fetch-depth", "0", "--fetch-existing", "unused", "--git-tag", "a" * 40],
    ["--fetch-depth", "-1", "--fetch-existing", "unused", "--git-tag", "a" * 40],
    ["--fetch-depth", "7", "--fetch-existing", "unused", "--git-tag", "main"],
    ["--fetch-depth", "7", "--fetch-existing", "unused", "--git-tag", "a" * 39],
    ["--fetch-depth", "7", "--fetch-existing", "unused"],
    ["--fetch-depth", "7", "--git-tag", "a" * 40],
    ["--fetch-depth", "7", "--fetch-existing", "unused", "--git-tag", "a" * 40, "--check-auth"],
    ["--fetch-depth", "7", "--fetch-existing", "unused", "--git-tag", "a" * 40, "--list"],
    ["--fetch-depth", "7", "--fetch-existing", "unused", "--git-tag", "a" * 40,
     "--git-repo", "https://example.invalid/other.git"],
])
def test_bounded_history_invalid_cli_fails_before_git_or_credentials(
    tmp_path, monkeypatch, args,
):
    module = _load_day_clone()
    global_config, catalog, _root = _write_configs(tmp_path)
    _patch_day_clone_paths(module, global_config, catalog, monkeypatch)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Invalid repair must not invoke Git or credentials")

    monkeypatch.setattr(module.subprocess, "run", forbidden)
    monkeypatch.setattr(module, "repository_git_environment", forbidden)
    assert module.main(args) == 1


@pytest.mark.parametrize("mismatch", ["origin", "head", "nonshallow", "depth", "nested"])
def test_bounded_history_local_mismatch_fails_without_fetch_offline(
    tmp_path, monkeypatch, mismatch,
):
    module = _load_day_clone()
    source, target, commit = _shallow_existing_fixture(tmp_path)
    if mismatch == "nonshallow":
        _fixture_git(target, "fetch", "--unshallow", "origin")
    before = _existing_state(target)
    selected = target
    if mismatch == "nested":
        selected = target / "nested"
        selected.mkdir()
    real_run = subprocess.run
    calls = []

    def record(cmd, **kwargs):
        calls.append(cmd)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(module.subprocess, "run", record)
    with pytest.raises(module.ConfigError):
        module.fetch_existing_repository_ref(
            str(selected), source.as_uri() + ("/wrong" if mismatch == "origin" else ""),
            "f" * 40 if mismatch == "head" else commit,
            fetch_depth=1 if mismatch == "depth" else 7,
            git_env=_offline_git_environment(),
        )
    assert not any("fetch" in cmd for cmd in calls)
    assert _existing_state(target) == before


@pytest.mark.parametrize("fetch_fails", [False, True])
def test_bounded_history_uses_normal_managed_auth_once_and_cleans_up(
    tmp_path, monkeypatch, fetch_fails,
):
    module = _load_day_clone()
    global_config, catalog, _root = _write_configs(
        tmp_path, clone_transport="ssh", auth_mode="aws_deploy_key",
    )
    _patch_day_clone_paths(module, global_config, catalog, monkeypatch)
    _patch_deploy_key_files(module, monkeypatch, tmp_path)
    monkeypatch.setattr(module, "fetch_deploy_key", lambda *_args: (
        "-----BEGIN OPENSSH PRIVATE KEY-----\nfixture-only-not-a-key\n"
        "-----END OPENSSH PRIVATE KEY-----\n"
    ))
    target = tmp_path / "existing"
    target.mkdir()
    commit = "a" * 40
    url = "git@github.com:Daylily-Informatics/test-repo.git"
    calls = []
    key_paths = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        values = {
            "--show-toplevel": str(target), "origin": url, "HEAD^{commit}": commit,
            "--is-shallow-repository": "true", "HEAD": "1",
            "--format=%(refname) %(objectname)": f"refs/tags/19.0.54 {'b' * 40}",
        }
        if "fetch" in cmd:
            ssh = shlex.split(kwargs["env"]["GIT_SSH_COMMAND"])
            key = ssh[ssh.index("-i") + 1]
            key_paths.append(key)
            assert Path(key).is_file()
            assert "IdentitiesOnly=yes" in ssh and "StrictHostKeyChecking=yes" in ssh
            assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
            if fetch_fails:
                raise subprocess.CalledProcessError(128, cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=values.get(cmd[-1], ""))

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    rc = module.main([
        "--repository", "test-repo", "--fetch-existing", str(target),
        "--git-tag", commit, "--fetch-depth", "7",
    ])
    assert rc == (1 if fetch_fails else 0)
    fetches = [cmd for cmd in calls if "fetch" in cmd]
    assert fetches == [[
        "git", "-C", str(target), "fetch", "--depth=7", "--no-tags",
        "--no-recurse-submodules", "--no-write-fetch-head", "--no-auto-maintenance",
        "--no-write-commit-graph", "--refmap=", url, commit,
    ]]
    assert not any("checkout" in cmd or "ls-remote" in cmd for cmd in calls)
    assert key_paths and all(not Path(p).exists() for p in key_paths)


def test_bounded_history_wrong_origin_rejected_before_managed_credentials(tmp_path, monkeypatch):
    module = _load_day_clone()
    global_config, catalog, _root = _write_configs(
        tmp_path, clone_transport="ssh", auth_mode="aws_deploy_key",
    )
    _patch_day_clone_paths(module, global_config, catalog, monkeypatch)
    target = tmp_path / "existing"
    target.mkdir()

    def fake_run(cmd, **kwargs):
        assert "fetch" not in cmd
        return subprocess.CompletedProcess(
            cmd, 0, stdout=str(target) if cmd[-1] == "--show-toplevel" else "wrong-origin",
        )

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Source mismatch must fail before managed credentials")

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    monkeypatch.setattr(module, "repository_git_environment", forbidden)
    assert module.main([
        "--repository", "test-repo", "--fetch-existing", str(target),
        "--git-tag", "a" * 40, "--fetch-depth", "7",
    ]) == 1


def test_full_sha_clone_ref_mismatch_never_checks_out(monkeypatch, tmp_path):
    module = _load_day_clone()
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="b" * 40 + "\n")

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="does not match requested SHA"):
        module.clone_repository("fixture-only", str(tmp_path / "clone"), "a" * 40)
    assert not any("fetch" in cmd or "checkout" in cmd for cmd in calls)
