"""Noneditable configurator provenance regression source; no installs or Git."""

import json
from types import SimpleNamespace

import pytest

import daylily_ec.versioning as versioning


COMMIT = "a" * 40


@pytest.fixture
def installed_configurator(monkeypatch, tmp_path):
    installed_root = tmp_path / "site-packages"
    installed_root.mkdir()
    unrelated = tmp_path / "unrelated-checkout"
    (unrelated / ".git").mkdir(parents=True)
    monkeypatch.chdir(unrelated)
    monkeypatch.setattr(versioning, "_repo_root", lambda: installed_root)
    monkeypatch.setattr(versioning, "get_version", lambda: "22.0.21.dev3+gaaaaaaa")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("installed provenance must not inspect Git or the current directory")

    monkeypatch.setattr(versioning.subprocess, "run", forbidden)

    def set_metadata(value):
        def distribution(name):
            assert name == versioning.DIST_NAME

            def read_text(filename):
                assert filename == "direct_url.json"
                return json.dumps(value) if value is not None else None

            return SimpleNamespace(read_text=read_text)

        monkeypatch.setattr(versioning, "distribution", distribution)

    return set_metadata


def test_noneditable_vcs_install_records_commit_with_dirty_unknown(installed_configurator):
    installed_configurator({
        "url": "file:///exact/source",
        "vcs_info": {"vcs": "git", "requested_revision": COMMIT, "commit_id": COMMIT},
    })
    assert versioning.get_configurator_identity() == {
        "version": "22.0.21.dev3+gaaaaaaa", "source_commit": COMMIT,
        "source_dirty": None, "release_status": "UNRELEASED",
    }


@pytest.mark.parametrize("metadata", [
    None,
    {"url": "file:///some/git/checkout", "dir_info": {}},
    {"url": "file:///some/git/checkout", "dir_info": {"editable": True}},
    {"url": "https://example.invalid/wheel.whl", "archive_info": {}},
])
def test_absent_or_non_vcs_metadata_does_not_infer_commit(installed_configurator, metadata):
    installed_configurator(metadata)
    identity = versioning.get_configurator_identity()
    assert identity["source_commit"] is None
    assert identity["source_dirty"] is None
    assert identity["version"] == "22.0.21.dev3+gaaaaaaa"


@pytest.mark.parametrize("commit", [None, "main", "aaaaaaa", 42])
def test_invalid_git_commit_id_is_not_reported(installed_configurator, commit):
    installed_configurator({"url": "file:///exact/source", "vcs_info": {"vcs": "git", "commit_id": commit}})
    with pytest.raises(RuntimeError, match="full Git commit_id"):
        versioning.get_configurator_identity()


def test_malformed_installed_metadata_fails_explicitly(installed_configurator, monkeypatch):
    monkeypatch.setattr(versioning, "distribution", lambda _name: SimpleNamespace(read_text=lambda _filename: "{broken"))
    with pytest.raises(RuntimeError, match="direct_url.json is malformed"):
        versioning.get_configurator_identity()
