"""Real local journals isolate provider-neutral export tests from headnodes."""
import pytest

from daylily_ec.export_attempts import LocalExportHistory
from daylily_ec.workflow.export_data import analysis_dir_from_source_path


@pytest.fixture(autouse=True)
def local_export_history(tmp_path, monkeypatch):
    def factory(*, source_path, **_kwargs):
        root = tmp_path / "analysis_results" / analysis_dir_from_source_path(source_path)
        root.mkdir(parents=True, exist_ok=True)
        return LocalExportHistory(str(root))
    monkeypatch.setattr("daylily_ec.export_attempts.open_export_history", factory)
    return factory
