"""Cluster-scoped results prefix admission, native binding and recovery."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from daylily_ec import results_binding as mirror


CLUSTER = "Fixture-results"
FSX = "fs-0123456789abcdef0"
DRA = "dra-0123456789abcdef0"
REGION = "us-west-2"
PATH = f"/analysis_results/{CLUSTER}/"
URI = f"s3://example-results/derived/analysis_results/{CLUSTER}/"
PREFIX = mirror.RESULTS_S3_PREFIX + "/" + CLUSTER + "/"


@pytest.mark.parametrize(("suffixes", "allow", "admitted"), [
    ([], False, True),
    ([".hold"], False, True),
    (["sub/.hold"], False, False),
    ([""], False, False),
    ([".hold", "science/output.txt"], False, False),
    (["science/output.txt"], True, True),
])
def test_prefix_admission(suffixes, allow, admitted):
    s3 = MagicMock()
    s3.get_bucket_location.return_value = {"LocationConstraint": REGION}
    s3.list_objects_v2.return_value = {
        "Contents": [{"Key": PREFIX + item} for item in suffixes],
        "IsTruncated": False,
    }
    def admit():
        return mirror.admit_results_prefix(
            s3, cluster_name=CLUSTER, region=REGION, mode="bidirectional", allow_nonempty=allow,
        )

    if admitted:
        result = admit()
        assert result["had_existing_results"] == any(item != ".hold" for item in suffixes)
    else:
        with pytest.raises(ValueError, match="allow-nonempty-analysis-results-prefix"):
            admit()
    s3.list_objects_v2.assert_called_once_with(Bucket="example-results", Prefix=PREFIX, MaxKeys=2)


def test_cross_region_import_refused():
    s3 = MagicMock()
    s3.get_bucket_location.return_value = {"LocationConstraint": "eu-west-1"}
    with pytest.raises(ValueError, match="Bidirectional"):
        mirror.admit_results_prefix(s3, cluster_name=CLUSTER, region=REGION, mode="bidirectional", allow_nonempty=True)


def test_sealed_override_bound_to_specific_cluster_and_mode():
    cfg = SimpleNamespace(
        ephemeral_cluster=SimpleNamespace(config={}),
        results_prefix_admission=mirror.results_create_intent(CLUSTER, "bidirectional", True),
    )
    assert mirror.resolve_results_intent(cfg, cluster_name=CLUSTER, mode=None, allow_nonempty=False)["allow_nonempty"]
    for name, mode in ((CLUSTER + "-other", None), (CLUSTER, "export-only")):
        with pytest.raises(ValueError, match="conflicts with the sealed"):
            mirror.resolve_results_intent(cfg, cluster_name=name, mode=mode, allow_nonempty=False)


@pytest.mark.parametrize("mode", mirror.RESULTS_MODES)
def test_recovery_by_recorded_identity_preserves_source_and_delete_policy(mode):
    fsx = MagicMock()
    policy = {"AutoExportPolicy": {"Events": list(mirror.RESULTS_EVENTS)}}
    if mode == "bidirectional":
        policy["AutoImportPolicy"] = {"Events": list(mirror.RESULTS_EVENTS)}
    association = {
        "FileSystemId": FSX, "AssociationId": DRA, "Lifecycle": "AVAILABLE",
        "FileSystemPath": PATH.rstrip("/"), "DataRepositoryPath": URI,
        "BatchImportMetaDataOnCreate": True, "S3": policy,
    }
    fsx.describe_data_repository_associations.return_value = {"Associations": [association]}
    binding = mirror.resolve_results_binding(
        fsx, fsx_id=FSX, association_id=DRA, cluster_name=CLUSTER, region=REGION, sync_mode=mode,
    )
    assert binding["fsx_path"] == "/fsx" + PATH
    assert binding["s3_uri"] == URI
    assert binding["auto_export_events"] == list(mirror.RESULTS_EVENTS)
    fsx.describe_data_repository_associations.assert_called_once_with(AssociationIds=[DRA])
    with pytest.raises(ValueError, match="Invalid or inconsistent"):
        mirror.validate_results_binding({**binding, "s3_uri": URI + "other/"})


def test_initial_import_accepts_native_task_success():
    fsx = MagicMock()
    fsx.describe_data_repository_tasks.return_value = {"DataRepositoryTasks": [{
        "TaskId": "task-0123456789abcdef0", "Type": "IMPORT_METADATA_FROM_REPOSITORY", "Lifecycle": "SUCCEEDED",
    }]}
    assert mirror.await_initial_results_import(fsx, {"fsx_file_system_id": FSX, "association_id": DRA}) == "task-0123456789abcdef0"
    fsx.describe_data_repository_tasks.assert_called_once_with(Filters=[
        {"Name": "file-system-id", "Values": [FSX]}, {"Name": "data-repository-association-id", "Values": [DRA]},
    ])
