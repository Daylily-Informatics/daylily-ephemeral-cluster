"""A pinned source revision has a separate validation status."""
from pathlib import Path

import pytest

from daylily_ec.repositories import load_repository_catalog


def test_public_reports_pin_source_and_retain_pending_validation(catalog_release):
    path = Path(__file__).resolve().parents[1] / "config/daylily_pipeline_command_catalog.yaml"
    catalog = load_repository_catalog(path)
    assert catalog.command_catalog_version == 8
    assert catalog_release == "26.0.0"
    commands = catalog.commands_for_dyec_build(catalog_release)
    assert {c.command_id for c in commands} == {"illumina_run_qc", "ont_run_qc", "ultima_run_qc"}
    for command in commands:
        assert command.input_contract == "analysis_inputs_json"
        assert command.validation_pending
        assert not command.validation_runs
        assert not command.validation_evidence_s3_uri_prefix
        assert catalog.test_data_profiles[command.test_data_profile].source_mount_mode == "sequencing_root"
        assert command.git_tag == "24.0.0"
        assert not command.source_release_pending
        command.require_source_release()
        pending = command.model_copy(update={"git_tag": "UNRELEASED-PUBLIC-DAYOA"})
        with pytest.raises(ValueError, match="source preparation only"):
            pending.require_source_release()
