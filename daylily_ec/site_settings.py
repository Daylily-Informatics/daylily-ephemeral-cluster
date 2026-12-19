"""Operator-managed values shared by create, the headnode and results tools."""

from __future__ import annotations

import os
from pathlib import Path
import re

import yaml


def global_settings() -> dict:
    """Read the operator's global config, independent of the working directory."""
    selected = os.environ.get("DAYLILY_CLI_GLOBAL_CONFIG")
    if selected is None:
        path = Path.home() / ".config/daylily/daylily_cli_global.yaml"
    else:
        path = Path(selected).expanduser()
    with path.open(encoding="utf-8") as stream:
        config = yaml.safe_load(stream)
    if not isinstance(config, dict) or not isinstance(config.get("daylily"), dict):
        raise ValueError(f"Expected a daylily configuration section in {path}.")
    return config["daylily"]


def results_bucket() -> str:
    """The one bucket for the deployment's analysis-results prefix."""
    bucket = global_settings().get("analysis_results_bucket")
    if not isinstance(bucket, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*[a-z0-9]", bucket):
        raise ValueError("Set daylily.analysis_results_bucket to a bucket name, without s3:// or a prefix.")
    return bucket


def license_endpoint() -> str:
    """Only a server address, never credentials, belongs in a boot script."""
    config = global_settings().get("sentieon_license")
    if not isinstance(config, dict) or config.get("mode") != "server":
        raise ValueError("Set daylily.sentieon_license.mode to server.")
    endpoint = config.get("endpoint")
    if not isinstance(endpoint, str) or not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9.-]*:[0-9]{1,5}", endpoint
    ) or not 1 <= int(endpoint.rpartition(":")[2]) <= 65535:
        raise ValueError("Set daylily.sentieon_license.endpoint to the authorized host:port.")
    return endpoint


def repository_url(url: str | None, repository: str) -> str:
    """Select an explicit URL only within the credential helper's two-repository scope."""
    allowed = {"daylily-ephemeral-cluster", "daylily-omics-analysis"}
    if repository not in allowed or not isinstance(url, str) or url not in {
        f"https://github.com/Daylily-Informatics/{repository}.git",
        f"git@github.com:Daylily-Informatics/{repository}.git",
        f"ssh://git@github.com/Daylily-Informatics/{repository}.git",
    }:
        raise ValueError(f"Set an explicit approved GitHub URL for {repository}.")
    return url


def controller_repository() -> str:
    return repository_url(
        global_settings().get("git_ephemeral_cluster_repo"), "daylily-ephemeral-cluster"
    )
