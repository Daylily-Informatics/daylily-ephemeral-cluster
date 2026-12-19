"""Shared version resolution helpers for source checkouts and installed dists."""

from __future__ import annotations

import json
import re
import subprocess
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

DIST_NAME = "daylily-ephemeral-cluster"
_SEMVER_TAG = re.compile(r"^\d+\.\d+\.\d+(?:\.\d+)?$")


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _exact_source_tag(root: Path) -> str | None:
    """Return the exact release tag at ``HEAD``, independent of worktree dirt."""
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "describe", "--tags", "--exact-match", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None

    tag = result.stdout.strip()
    if result.returncode == 0 and _SEMVER_TAG.fullmatch(tag):
        return tag
    return None


def _source_tree_version() -> str | None:
    root = _repo_root()
    if not (root / ".git").exists():
        return None

    exact_tag = _exact_source_tag(root)
    if exact_tag is not None:
        return exact_tag

    try:
        from setuptools_scm import get_version as scm_get_version
    except Exception:
        return None

    try:
        return scm_get_version(
            root=str(root),
            version_scheme="guess-next-dev",
            local_scheme="node-and-date",
            fallback_version="0.0.0.dev0",
        )
    except Exception:
        return None


def _installed_version(dist_name: str = DIST_NAME) -> str | None:
    try:
        from importlib.metadata import version

        return version(dist_name)
    except Exception:
        return None


@lru_cache(maxsize=1)
def get_version() -> str:
    """Return the best available version string for the current execution context."""
    version = _source_tree_version()
    if version:
        return version

    version = _installed_version()
    if version:
        return version

    return "0.0.0.dev0"


def get_release_version() -> str:
    """Return the running version, enforcing release format in strict mode."""

    from daylily_ec.version_policy import check_version
    version = get_version().strip()
    check_version(
        bool(_SEMVER_TAG.fullmatch(version)),
        "The running DYEC version is not an exact non-v release tag: "
        f"{version!r}. A published release is recommended.",
    )
    return version


def _installed_vcs_commit() -> str | None:
    """Read installer-recorded PEP 610 provenance, never infer Git from a URL."""
    try:
        direct_url_text = distribution(DIST_NAME).read_text("direct_url.json")
    except PackageNotFoundError:
        return None
    if direct_url_text is None:
        return None
    try:
        direct_url = json.loads(direct_url_text)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Installed configurator direct_url.json is malformed") from exc
    if not isinstance(direct_url, dict):
        raise RuntimeError("Installed configurator direct_url.json must be an object")
    # Plain local-directory and editable installs do not carry VCS provenance.
    # Do not inspect their URL, another checkout, or the current working directory.
    if "dir_info" in direct_url or "archive_info" in direct_url:
        return None
    vcs_info = direct_url.get("vcs_info")
    if not isinstance(vcs_info, dict) or vcs_info.get("vcs") != "git":
        return None
    commit = vcs_info.get("commit_id")
    if not isinstance(commit, str) or re.fullmatch(r"[0-9a-fA-F]{40}", commit) is None:
        raise RuntimeError("Installed configurator VCS provenance lacks a full Git commit_id")
    return commit.lower()


def get_configurator_identity() -> dict[str, object]:
    """Record the actual configurator without substituting its target's version."""
    version = get_version()
    root = _repo_root()
    commit = None
    dirty = None
    if (root / ".git").exists():
        commit = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        dirty = bool(subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            check=True, capture_output=True, text=True,
        ).stdout)
    else:
        commit = _installed_vcs_commit()
        # PEP 610 identifies the installed revision, not a worktree's dirty state.
    return {"version": version, "source_commit": commit, "source_dirty": dirty,
            "release_status": "RELEASED" if _SEMVER_TAG.fullmatch(version) and dirty is not True else "UNRELEASED"}
