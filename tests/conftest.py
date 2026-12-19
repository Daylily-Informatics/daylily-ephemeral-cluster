from __future__ import annotations

import datetime as dt
import uuid
from pathlib import Path

import pytest


@pytest.fixture
def catalog_document():
    import yaml

    path = Path(__file__).resolve().parents[1] / "config/daylily_pipeline_command_catalog.yaml"
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.CSafeLoader)


@pytest.fixture
def catalog_release(monkeypatch, catalog_document):
    """Supply the catalog's declared release to tests of released-CLI behavior.

    A PR checkout is not a release. Version resolution/rejection has its own
    unmocked tests; tests of catalog consumers must declare this prerequisite.
    No runtime code or release guard is changed by this fixture.
    """
    from daylily_ec import versioning

    # Schema 8 keeps historical snapshots. The release is the highest numeric
    # build, regardless of where each snapshot's anchors are declared.
    release = max(catalog_document["dyec_builds"], key=lambda v: tuple(map(int, v.split("."))))
    versioning.get_version.cache_clear()
    monkeypatch.setattr(versioning, "_source_tree_version", lambda: release)
    yield release
    versioning.get_version.cache_clear()


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("daylily live aws")
    group.addoption(
        "--run-live-staging-examples",
        action="store_true",
        default=False,
        help="Run live staging example tests against an existing cluster.",
    )
    group.addoption(
        "--live-staging-profile",
        default="",
        help="Required explicit AWS profile for live staging example tests.",
    )
    group.addoption(
        "--live-staging-region",
        default="",
        help="Required explicit AWS region for live staging example tests.",
    )
    group.addoption(
        "--live-staging-cluster",
        default="",
        help="Required explicit existing ParallelCluster name for live staging example tests.",
    )
    group.addoption(
        "--live-staging-reference-s3-uri",
        default="",
        help="Reference S3 URI for live staging example tests.",
    )
    group.addoption(
        "--live-staging-control-data-s3-uri",
        default="",
        help="Control/validation data S3 URI for live staging example tests.",
    )
    group.addoption(
        "--live-staging-stage-s3-uri",
        default="",
        help="Staging S3 URI for live staging example tests.",
    )
    group.addoption(
        "--live-staging-non-dryrun",
        action="store_true",
        default=False,
        help="Launch real workflows instead of dry-runs during live staging example tests.",
    )
    group.addoption(
        "--live-staging-workflow-timeout-minutes",
        type=int,
        default=30,
        help="Maximum minutes to wait for each live staging workflow to finish.",
    )


@pytest.fixture(scope="session")
def live_staging_run_id() -> str:
    timestamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S")
    return f"{timestamp}-{uuid.uuid4().hex[:6]}"

@pytest.fixture(autouse=True)
def operator_settings(monkeypatch, tmp_path_factory):
    """Keep offline tests independent of the developer's storage and license settings."""
    path = tmp_path_factory.mktemp("operator") / "test-site.yaml"
    path.write_text(
        "daylily:\n"
        "  git_ephemeral_cluster_repo: https://github.com/Daylily-Informatics/daylily-ephemeral-cluster.git\n"
        "  analysis_results_bucket: example-results\n"
        "  sentieon_license:\n"
        "    mode: server\n"
        "    endpoint: license.example.invalid:8990\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DAYLILY_CLI_GLOBAL_CONFIG", str(path))
