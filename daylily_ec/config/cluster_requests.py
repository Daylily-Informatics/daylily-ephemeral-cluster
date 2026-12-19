from __future__ import annotations

from pathlib import Path
from daylily_ec.results_binding import validate_sync_mode
from daylily_ec.sequencing_data import normalize_sequencing_uri

from daylily_ec.config.models import ConfigFile, Triplet
from daylily_ec.config.triplets import ensure_required_keys, write_config


def build_noninteractive_cluster_config(
    *,
    cluster_name: str,
    ssh_key_name: str,
    reference_s3_uri: str,
    control_data_s3_uri: str,
    stage_s3_uri: str,
    export_destination_s3_uri: str,
    sequencing_data_s3_uri: str,
    analysis_results_sync_mode: str = "bidirectional",
    contact_email: str | None = None,
) -> ConfigFile:
    """Build a non-interactive cluster request config with explicit S3 roles."""

    values = {
        "cluster_name": cluster_name,
        "ssh_key_name": ssh_key_name,
        "sequencing_data_s3_uri": normalize_sequencing_uri(sequencing_data_s3_uri),
        "analysis_results_sync_mode": validate_sync_mode(analysis_results_sync_mode),
        "reference_s3_uri": reference_s3_uri,
        "control_data_s3_uri": control_data_s3_uri,
        "stage_s3_uri": stage_s3_uri,
        "export_destination_s3_uri": export_destination_s3_uri,
        "enforce_budget": "true",
    }
    if contact_email:
        values["budget_email"] = contact_email

    cfg = ConfigFile()
    ensure_required_keys(cfg)
    for key, value in values.items():
        cfg.ephemeral_cluster.config[key] = Triplet(
            action="USESETVALUE",
            default_value="",
            set_value=str(value),
        )
    return cfg


def write_noninteractive_cluster_config(
    *,
    dest: str | Path,
    cluster_name: str,
    ssh_key_name: str,
    reference_s3_uri: str,
    control_data_s3_uri: str,
    stage_s3_uri: str,
    export_destination_s3_uri: str,
    sequencing_data_s3_uri: str,
    analysis_results_sync_mode: str = "bidirectional",
    contact_email: str | None = None,
) -> Path:
    """Write a day-ec cluster request config and return the written path."""

    path = Path(dest)
    cfg = build_noninteractive_cluster_config(
        cluster_name=cluster_name,
        ssh_key_name=ssh_key_name,
        sequencing_data_s3_uri=sequencing_data_s3_uri,
        analysis_results_sync_mode=analysis_results_sync_mode,
        reference_s3_uri=reference_s3_uri,
        control_data_s3_uri=control_data_s3_uri,
        stage_s3_uri=stage_s3_uri,
        export_destination_s3_uri=export_destination_s3_uri,
        contact_email=contact_email,
    )
    write_config(cfg, path)
    return path
