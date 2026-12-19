from __future__ import annotations

from pathlib import Path
import re

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]

SUPPORTED_DOCS = [
    REPO_ROOT / "README.md",
    REPO_ROOT / "CONTRIBUTING.md",
    REPO_ROOT / "docs" / "DAY_EC_ENVIRONMENT.md",
    REPO_ROOT / "docs" / "aws_setup.md",
    REPO_ROOT / "docs" / "cli_reference.md",
    REPO_ROOT / "docs" / "monitoring_and_troubleshooting.md",
    REPO_ROOT / "docs" / "operations.md",
    REPO_ROOT / "docs" / "overview.md",
    REPO_ROOT / "docs" / "pip_install.md",
    REPO_ROOT / "docs" / "quickest_start.md",
    REPO_ROOT / "docs" / "testing_and_debugging.md",
    REPO_ROOT / "docs" / "sequencing_input_contract.md",
]

SUPPORTED_SCRIPT_ROOTS = [
    REPO_ROOT / "bin",
    REPO_ROOT / "daylily_ec" / "resources" / "payload" / "bin",
]

SUPPORTED_CONFIG_ROOTS = [
    REPO_ROOT / "config",
    REPO_ROOT / "daylily_ec" / "resources" / "payload" / "config",
]

BANNED_PATTERNS = {
    r"\b--pem\b": "legacy PEM CLI flag",
    r"\.pem\b": "legacy PEM file guidance",
    r"\bssh -i\b": "direct PEM-based SSH command",
    r"\bssh_key_name\b": "legacy SSH key config field",
    r"\bkey pairs?\b": "legacy login-key guidance",
    r"\bPEM_PATH\b": "legacy PEM environment variable",
    r"\bStrictHostKeyChecking\b": "legacy SSH option",
    r"\bUserKnownHostsFile\b": "legacy SSH option",
    r"\bsudo -iu ubuntu\b": "manual user-switch instruction",
    r"\bsudo su - ubuntu\b": "manual user-switch instruction",
    r"\bgit_ephemeral_cluster_repo_ssh\b": "unsupported SSH repository config field",
    r"\bscp\b": "legacy SSH file copy command",
}

DEPLOY_KEY_SSH_OPTION_PATHS = {
    Path("bin/headnode_utils/day-clone"),
    Path("daylily_ec/resources/payload/bin/headnode_utils/day-clone"),
}
DEPLOY_KEY_SSH_OPTION_PATTERNS = {
    r"\bStrictHostKeyChecking\b",
    r"\bUserKnownHostsFile\b",
}


def _iter_supported_script_files():
    for root in SUPPORTED_SCRIPT_ROOTS:
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            if "legacy" in path.parts:
                continue
            if "quarantine" in path.parts:
                continue
            if "__pycache__" in path.parts:
                continue
            if path.suffix in {".pyc", ".pyo"}:
                continue
            yield path


def _find_banned_refs(path: Path):
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return []
    hits = []
    relative_path = path.relative_to(REPO_ROOT)
    for lineno, line in enumerate(text.splitlines(), start=1):
        for pattern, label in BANNED_PATTERNS.items():
            if (
                relative_path in DEPLOY_KEY_SSH_OPTION_PATHS
                and pattern in DEPLOY_KEY_SSH_OPTION_PATTERNS
            ):
                continue
            if re.search(pattern, line):
                hits.append(f"{relative_path}:{lineno}: {label}: {line.strip()}")
    return hits


def _iter_supported_config_files():
    for root in SUPPORTED_CONFIG_ROOTS:
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            if "__pycache__" in path.parts:
                continue
            if path.suffix in {".pyc", ".pyo"}:
                continue
            yield path


def test_supported_docs_have_no_pem_references():
    failures = []
    for path in SUPPORTED_DOCS:
        failures.extend(_find_banned_refs(path))
    if failures:
        pytest.fail("Supported docs still contain PEM references:\n" + "\n".join(failures))


def test_supported_scripts_have_no_pem_references():
    failures = []
    for path in _iter_supported_script_files():
        failures.extend(_find_banned_refs(path))
    if failures:
        pytest.fail(
            "Supported scripts still contain unsupported SSH/PEM references:\n"
            + "\n".join(failures)
        )


def test_supported_configs_have_no_pem_references():
    failures = []
    for path in _iter_supported_config_files():
        failures.extend(_find_banned_refs(path))
    if failures:
        pytest.fail(
            "Supported configs still contain unsupported PEM references:\n" + "\n".join(failures)
        )


def test_legacy_payload_assets_are_absent_from_source_and_runtime_bundle():
    assert not (REPO_ROOT / "bin" / "legacy").exists()
    assert not (REPO_ROOT / "daylily_ec" / "resources" / "payload" / "bin" / "legacy").exists()
    assert not (REPO_ROOT / "daylily_ec" / "resources" / "payload" / "quarantine").exists()
