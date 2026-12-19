"""Tests for the delete workflow and CLI."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from daylily_ec.cli import app
from daylily_ec.state.models import StateRecord
from daylily_ec.workflow.delete_cluster import (
    ClusterConfigurationUnavailable,
    DeleteOptions,
    OtherClusterFsxReferenceReport,
    ResolvedDeleteOptions,
    _configured_fsx_ids,
    _detach_fsx_dras_without_s3_delete,
    _resolve_delete_options,
    confirm_delete,
    find_active_fsx_repository_activity,
    find_fsx_associations,
    run_delete_dry_run,
    run_delete_workflow,
)

runner = CliRunner()


def _activate_dayec_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONDA_PREFIX", "/tmp/dayec")
    monkeypatch.setenv("CONDA_DEFAULT_ENV", "DAY-EC")


def _write_state(path: Path) -> None:
    path.write_text(
        StateRecord(
            cluster_name="state-cluster",
            region="us-west-2",
            aws_profile="state-profile",
            account_id="123456789012",
            heartbeat_topic_arn="arn:aws:sns:us-west-2:123456789012:topic",
            heartbeat_schedule_name="schedule-name",
        ).to_sorted_json(),
        encoding="utf-8",
    )


class TestDeleteHelpers:
    def test_resolve_delete_options_uses_state_defaults(self, tmp_path, monkeypatch):
        state_file = tmp_path / "state.json"
        _write_state(state_file)
        monkeypatch.setattr(
            "daylily_ec.workflow.delete_cluster.resolve_profile",
            lambda profile=None: profile or "env-profile",
        )

        resolved, state = _resolve_delete_options(DeleteOptions(None, None, None, state_file))

        assert resolved.cluster_name == "state-cluster"
        assert resolved.region == "us-west-2"
        assert resolved.profile == "state-profile"
        assert state is not None
        assert state.account_id == "123456789012"

    def test_confirm_delete_checks_phrase(self):
        assert confirm_delete(["fs-123"], yes=False, prompt_fn=lambda _: "please delete") is True
        assert confirm_delete(["fs-123"], yes=False, prompt_fn=lambda _: "no") is False

    def test_find_fsx_associations_filters_tags(self):
        paginator = MagicMock()
        paginator.paginate.return_value = [
            {
                "FileSystems": [
                    {
                        "FileSystemId": "fs-match",
                        "Tags": [{"Key": "parallelcluster:cluster-name", "Value": "alpha"}],
                    },
                    {
                        "FileSystemId": "fs-other",
                        "Tags": [{"Key": "parallelcluster:cluster-name", "Value": "beta"}],
                    },
                ]
            }
        ]
        fsx_client = MagicMock()
        fsx_client.get_paginator.return_value = paginator

        assert find_fsx_associations(fsx_client, "alpha") == ["fs-match"]

    def test_find_active_fsx_repository_activity_reports_dras_and_tasks(self):
        fsx_client = MagicMock()
        fsx_client.describe_data_repository_associations.return_value = {
            "Associations": [
                {
                    "AssociationId": "dra-run",
                    "FileSystemPath": "/run_dir_mounts/RUN123/",
                    "DataRepositoryPath": "s3://bucket/RUN123/",
                    "Lifecycle": "AVAILABLE",
                    "S3": {},
                },
                {
                    "AssociationId": "dra-old",
                    "FileSystemPath": "/analysis_results/ubuntu/old/",
                    "DataRepositoryPath": "s3://bucket/analysis_results/ubuntu/old/",
                    "Lifecycle": "DELETED",
                },
            ]
        }
        fsx_client.describe_data_repository_tasks.return_value = {
            "DataRepositoryTasks": [
                {
                    "TaskId": "task-1",
                    "Type": "EXPORT_TO_REPOSITORY",
                    "Lifecycle": "EXECUTING",
                    "Paths": ["/analysis_results/ubuntu/export_1/"],
                },
                {
                    "TaskId": "task-2",
                    "Type": "EXPORT_TO_REPOSITORY",
                    "Lifecycle": "SUCCEEDED",
                },
            ]
        }

        activity = find_active_fsx_repository_activity(fsx_client, ["fs-123"])

        assert [item["association_id"] for item in activity["associations"]] == ["dra-run"]
        assert [item["task_id"] for item in activity["export_tasks"]] == ["task-1"]


def _ready_cluster():
    return MagicMock(success=True, json_body={"clusterName": "alpha", "clusterStatus": "CREATE_COMPLETE"})


class TestDeleteWorkflow:
    @patch("daylily_ec.workflow.delete_cluster.wait_for_deletion")
    @patch("daylily_ec.workflow.delete_cluster.start_delete_cluster")
    @patch("daylily_ec.workflow.delete_cluster.find_fsx_associations")
    @patch("daylily_ec.workflow.delete_cluster.describe_cluster")
    @patch("daylily_ec.workflow.delete_cluster.boto3.Session")
    def test_run_delete_workflow_success(
        self,
        mock_session,
        mock_status,
        mock_find_fsx,
        mock_start_delete,
        mock_wait,
    ):
        resolved = ResolvedDeleteOptions(
            cluster_name="alpha",
            region="us-west-2",
            profile="prof",
            state_file=None,
            yes=True,
            poll_interval=0.01,
        )
        session = MagicMock()
        session.client.return_value = MagicMock()
        mock_session.return_value = session
        mock_status.return_value = _ready_cluster()
        mock_find_fsx.return_value = []
        mock_start_delete.return_value = MagicMock(success=True, stdout="", stderr="")
        mock_wait.return_value = MagicMock(success=True, error="", final_status=None)

        with (
            patch(
                "daylily_ec.workflow.delete_cluster._resolve_delete_options",
                return_value=(resolved, None),
            ),
            patch(
                "daylily_ec.workflow.delete_cluster._discover_delete_fsx_scope",
                return_value=([], OtherClusterFsxReferenceReport({}, {})),
            ),
        ):
            with patch("daylily_ec.workflow.delete_cluster._release_completed_delete_capacity", return_value={}):
                rc = run_delete_workflow(DeleteOptions(None, None, None))

        assert rc == 0
        mock_start_delete.assert_called_once_with("alpha", "us-west-2", profile="prof")
        mock_wait.assert_called_once_with(
            "alpha",
            "us-west-2",
            profile="prof",
            poll_interval=0.01,
        )

    @patch("daylily_ec.workflow.delete_cluster.start_delete_cluster")
    @patch("daylily_ec.workflow.delete_cluster.find_active_fsx_repository_activity")
    @patch("daylily_ec.workflow.delete_cluster.find_fsx_associations")
    @patch("daylily_ec.workflow.delete_cluster.describe_cluster")
    @patch("daylily_ec.workflow.delete_cluster.boto3.Session")
    def test_run_delete_workflow_aborts_on_confirmation(
        self,
        mock_session,
        mock_status,
        mock_find_fsx,
        mock_activity,
        mock_start_delete,
    ):
        resolved = ResolvedDeleteOptions(
            cluster_name="alpha",
            region="us-west-2",
            profile="prof",
            state_file=None,
            yes=False,
            poll_interval=0.01,
        )
        mock_session.return_value = MagicMock()
        mock_status.return_value = _ready_cluster()
        mock_find_fsx.return_value = ["fs-123"]
        mock_activity.return_value = {"associations": [], "export_tasks": []}

        with (
            patch(
                "daylily_ec.workflow.delete_cluster._resolve_delete_options",
                return_value=(resolved, None),
            ),
            patch(
                "daylily_ec.workflow.delete_cluster.confirm_delete",
                return_value=False,
            ),
        ):
            with patch("daylily_ec.workflow.delete_cluster._release_completed_delete_capacity", return_value={}):
                rc = run_delete_workflow(DeleteOptions(None, None, None))

        assert rc == 1
        mock_start_delete.assert_not_called()

    @patch("daylily_ec.workflow.delete_cluster.find_active_fsx_repository_activity")
    @patch("daylily_ec.workflow.delete_cluster.find_fsx_associations")
    @patch("daylily_ec.workflow.delete_cluster.get_cluster_status")
    @patch("daylily_ec.workflow.delete_cluster.boto3.Session")
    def test_run_delete_dry_run_reports_active_dras(
        self,
        mock_session,
        mock_status,
        mock_find_fsx,
        mock_activity,
        capsys,
    ):
        resolved = ResolvedDeleteOptions(
            cluster_name="alpha",
            region="us-west-2",
            profile="prof",
            state_file=None,
            yes=False,
            poll_interval=0.01,
        )
        mock_session.return_value = MagicMock()
        mock_status.return_value = "CREATE_COMPLETE"
        mock_find_fsx.return_value = ["fs-123"]
        mock_activity.return_value = {
            "associations": [
                {
                    "association_id": "dra-run",
                    "file_system_path": "/run_dir_mounts/RUN123/",
                    "data_repository_path": "s3://bucket/RUN123/",
                    "lifecycle": "AVAILABLE",
                    "auto_export_events": [],
                }
            ],
            "export_tasks": [
                {
                    "task_id": "task-1",
                    "paths": ["/analysis_results/ubuntu/export_1/"],
                    "lifecycle": "EXECUTING",
                }
            ],
        }

        with (
            patch(
                "daylily_ec.workflow.delete_cluster._resolve_delete_options",
                return_value=(resolved, None),
            ),
            patch(
                "daylily_ec.workflow.delete_cluster._discover_delete_fsx_scope",
                return_value=(["fs-123"], OtherClusterFsxReferenceReport({}, {})),
            ),
        ):
            rc = run_delete_dry_run(DeleteOptions(None, None, None))

        assert rc == 0
        captured = capsys.readouterr().out
        assert "dra-run" in captured
        assert "task-1" in captured

    def test_configured_fsx_ids_are_read_from_persisted_cluster_config(self):
        with patch(
            "daylily_ec.workflow.delete_cluster._download_cluster_configuration",
            return_value={
                "SharedStorage": [
                    {
                        "StorageType": "FsxLustre",
                        "FsxLustreSettings": {"FileSystemId": "fs-external"},
                    },
                    {
                        "StorageType": "Ebs",
                        "EbsSettings": {"VolumeSize": 100},
                    },
                ]
            },
        ):
            assert _configured_fsx_ids({"clusterConfiguration": {"url": "https://example"}}) == [
                "fs-external"
            ]

    def test_dra_detach_explicitly_preserves_s3(self):
        fsx_client = MagicMock()
        fsx_client.describe_data_repository_associations.return_value = {
            "Associations": [
                {
                    "AssociationId": "dra-1",
                    "Lifecycle": "AVAILABLE",
                }
            ]
        }
        fsx_client.delete_data_repository_association.return_value = {
            "Association": {"AssociationId": "dra-1", "Lifecycle": "DELETING"}
        }

        with patch(
            "daylily_ec.workflow.delete_cluster.wait_for_deleted_association"
        ) as wait_for_deleted:
            _detach_fsx_dras_without_s3_delete(fsx_client, "fs-123", timeout_seconds=1)

        fsx_client.delete_data_repository_association.assert_called_once_with(
            AssociationId="dra-1",
            DeleteDataInFileSystem=False,
        )
        wait_for_deleted.assert_called_once()

    def test_run_delete_workflow_deletes_exclusive_fsx_and_skips_shared_fsx(self, capsys):
        resolved = ResolvedDeleteOptions(
            cluster_name="alpha",
            region="us-west-2",
            profile="prof",
            state_file=None,
            yes=True,
            poll_interval=0.01,
        )
        session = MagicMock()
        session.client.return_value = MagicMock()

        with (
            patch("daylily_ec.workflow.delete_cluster.boto3.Session", return_value=session),
            patch(
                "daylily_ec.workflow.delete_cluster._resolve_delete_options",
                return_value=(resolved, None),
            ),
            patch("daylily_ec.workflow.delete_cluster.describe_cluster", return_value=_ready_cluster()),
            patch(
                "daylily_ec.workflow.delete_cluster._discover_delete_fsx_scope",
                return_value=(
                    ["fs-exclusive", "fs-shared"],
                    OtherClusterFsxReferenceReport({"fs-shared": ["ursa-other"]}, {}),
                ),
            ),
            patch("daylily_ec.workflow.delete_cluster.find_active_fsx_repository_activity", return_value={"associations": [], "export_tasks": []}),
            patch("daylily_ec.workflow.delete_cluster.start_delete_cluster", return_value=MagicMock(success=True)),
            patch("daylily_ec.workflow.delete_cluster.wait_for_deletion", return_value=MagicMock(success=True)),
            patch(
                "daylily_ec.workflow.delete_cluster._find_other_cluster_fsx_references",
                return_value=OtherClusterFsxReferenceReport(
                    {"fs-shared": ["ursa-other"]}, {}
                ),
            ),
            patch("daylily_ec.workflow.delete_cluster._delete_one_attached_fsx", return_value=True) as delete_fsx,
            patch("daylily_ec.aws.fsx_persistent2.find_cluster_bound_file_systems", return_value=[]),
        ):
            with patch("daylily_ec.workflow.delete_cluster._release_completed_delete_capacity", return_value={}):
                rc = run_delete_workflow(DeleteOptions(None, None, None))

        assert rc == 0
        delete_fsx.assert_called_once_with(session.client.return_value, "fs-exclusive")
        captured = capsys.readouterr().out
        assert "Skipping delete of FSx fs-shared" in captured
        assert "ursa-other" in captured

    def test_run_delete_workflow_preserves_fsx_when_remaining_config_is_missing(self, capsys):
        resolved = ResolvedDeleteOptions(
            cluster_name="alpha",
            region="us-west-2",
            profile="prof",
            state_file=None,
            yes=True,
            poll_interval=0.01,
        )
        session = MagicMock()
        session.client.return_value = MagicMock()
        unavailable = {
            "pclu-2009": "the cluster configuration download failed (HTTP 404)."
        }

        with (
            patch("daylily_ec.workflow.delete_cluster.boto3.Session", return_value=session),
            patch(
                "daylily_ec.workflow.delete_cluster._resolve_delete_options",
                return_value=(resolved, None),
            ),
            patch(
                "daylily_ec.workflow.delete_cluster.describe_cluster",
                return_value=_ready_cluster(),
            ),
            patch(
                "daylily_ec.workflow.delete_cluster._discover_delete_fsx_scope",
                return_value=(
                    ["fs-target"],
                    OtherClusterFsxReferenceReport({}, unavailable),
                ),
            ),
            patch(
                "daylily_ec.workflow.delete_cluster.find_active_fsx_repository_activity",
                return_value={"associations": [], "export_tasks": []},
            ),
            patch(
                "daylily_ec.workflow.delete_cluster.start_delete_cluster",
                return_value=MagicMock(success=True),
            ),
            patch(
                "daylily_ec.workflow.delete_cluster.wait_for_deletion",
                return_value=MagicMock(success=True),
            ),
            patch(
                "daylily_ec.workflow.delete_cluster._find_other_cluster_fsx_references",
                return_value=OtherClusterFsxReferenceReport({}, unavailable),
            ),
            patch("daylily_ec.workflow.delete_cluster._delete_one_attached_fsx") as delete_fsx,
            patch("daylily_ec.aws.fsx_persistent2.find_cluster_bound_file_systems", return_value=[]),
        ):
            with patch("daylily_ec.workflow.delete_cluster._release_completed_delete_capacity", return_value={}):
                rc = run_delete_workflow(DeleteOptions(None, None, None))

        assert rc == 0
        delete_fsx.assert_not_called()
        captured = capsys.readouterr().out
        captured = " ".join(captured.split())
        assert "selected cluster can be deleted" in captured
        assert "Skipping delete of FSx fs-target" in captured


class TestDeleteCli:
    def test_cli_delete_passes_options(self, tmp_path, monkeypatch):
        _activate_dayec_runtime(monkeypatch)
        state_file = tmp_path / "state.json"
        state_file.write_text("{}", encoding="utf-8")

        with patch(
            "daylily_ec.workflow.delete_cluster.run_delete_workflow", return_value=0
        ) as mock_run:
            result = runner.invoke(
                app,
                [
                    "delete",
                    "--cluster-name",
                    "alpha",
                    "--region",
                    "us-west-2",
                    "--profile",
                    "prof",
                    "--state-file",
                    str(state_file),
                    "--yes",
                ],
            )

        assert result.exit_code == 0
        options = mock_run.call_args.args[0]
        assert options.cluster_name == "alpha"
        assert options.region == "us-west-2"
        assert options.profile == "prof"
        assert options.state_file == state_file
        assert options.yes is True

    def test_root_json_delete_emits_versioned_plan_receipt(self, monkeypatch):
        _activate_dayec_runtime(monkeypatch)
        with patch(
            "daylily_ec.workflow.delete_cluster.run_delete_dry_run", return_value=0
        ) as mock_run:
            result = runner.invoke(
                app,
                [
                    "--json",
                    "delete",
                    "--cluster-name",
                    "alpha",
                    "--region",
                    "us-west-2",
                    "--profile",
                    "prof",
                    "--dry-run",
                ],
            )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["schema_version"] == "dyec.cluster.delete.v1"
        assert payload["operation"] == "delete"
        assert payload["status"] == "planned"
        assert payload["destructive_action_performed"] is False
        mock_run.assert_called_once()

    def test_root_json_delete_requires_exact_identity(self, monkeypatch):
        _activate_dayec_runtime(monkeypatch)

        result = runner.invoke(app, ["--json", "delete", "--dry-run"])

        assert result.exit_code == 1
        payload = json.loads(result.stdout)
        assert payload == {
            "error": (
                "JSON cluster deletion requires explicit --cluster-name, --region, "
                "and --profile"
            ),
            "error_code": "cluster_delete_identity_required",
            "ok": False,
            "schema_version": "dyec.cluster.delete.v1",
        }

    def test_resolve_delete_options_raises_for_missing_state(self, tmp_path):
        with pytest.raises(RuntimeError, match="State file not found"):
            _resolve_delete_options(DeleteOptions(None, None, None, tmp_path / "missing.json"))

class TestRolledBackClusterOwnership:
    @staticmethod
    def description(**changes):
        return {
            "clusterStatus": "CREATE_FAILED",
            "cloudFormationStackStatus": "ROLLBACK_COMPLETE",
            "cloudformationStackArn": "arn:aws:cloudformation:us-west-2:123456789012:stack/failed/id",
            **changes,
        }

    def test_completed_rollback_without_consumers_never_downloads_missing_config(self):
        from daylily_ec.workflow.delete_cluster import _find_other_cluster_fsx_references

        session = MagicMock()
        session.client.return_value.get_paginator.return_value.paginate.return_value = [
            {"StackResourceSummaries": [
                {"ResourceType": "AWS::EC2::Instance", "ResourceStatus": "DELETE_COMPLETE"},
                {"ResourceType": "AWS::Logs::LogGroup", "ResourceStatus": "DELETE_SKIPPED"},
            ]},
            {"StackResourceSummaries": []},
        ]
        with (
            patch("daylily_ec.workflow.delete_cluster.boto3.Session", return_value=session),
            patch("daylily_ec.workflow.delete_cluster.list_clusters", return_value=MagicMock(
                success=True, json_body={"clusters": [{"clusterName": "failed"}]})),
            patch("daylily_ec.workflow.delete_cluster.describe_cluster", return_value=MagicMock(
                success=True, json_body=self.description())),
            patch("daylily_ec.workflow.delete_cluster._download_cluster_configuration") as download,
            patch("daylily_ec.workflow.delete_cluster.find_fsx_associations", return_value=["fs-retained"]),
        ):
            result = _find_other_cluster_fsx_references(
                MagicMock(), "target", "us-west-2", profile="prof"
            )
        download.assert_not_called()
        # Preserve independently tagged ownership even for a rolled-back stack.
        assert result.references == {"fs-retained": ["failed"]}
        assert result.unavailable_configurations == {}
        session.client.return_value.get_paginator.return_value.paginate.assert_called_once_with(
            StackName=self.description()["cloudformationStackArn"]
        )

    @pytest.mark.parametrize("resource", [
        {"ResourceType": "AWS::FSx::FileSystem", "ResourceStatus": "DELETE_SKIPPED"},
        {"ResourceType": "AWS::EC2::Instance", "ResourceStatus": "DELETE_FAILED"},
        {"ResourceType": "AWS::CloudFormation::Stack", "ResourceStatus": "CREATE_COMPLETE"},
        {"ResourceType": "AWS::EC2::Instance", "ResourceStatus": "CREATE_FAILED"},
    ])
    def test_surviving_or_unknown_resources_require_normal_ownership_check(self, resource):
        from daylily_ec.workflow.delete_cluster import _rollback_has_no_storage_consumers

        session = MagicMock()
        session.client.return_value.get_paginator.return_value.paginate.return_value = [
            {"StackResourceSummaries": []}, {"StackResourceSummaries": [resource]}
        ]
        with patch("daylily_ec.workflow.delete_cluster.boto3.Session", return_value=session):
            assert not _rollback_has_no_storage_consumers(
                self.description(), region="us-west-2", profile="prof"
            )

    @pytest.mark.parametrize("changes", [
        {"clusterStatus": "CREATE_COMPLETE"},
        {"cloudFormationStackStatus": "ROLLBACK_IN_PROGRESS"},
        {"cloudFormationStackStatus": "UPDATE_ROLLBACK_COMPLETE"},
        {"headNode": {"instanceId": "i-active"}},
    ])
    def test_only_fully_rolled_back_failed_creates_are_eligible(self, changes):
        from daylily_ec.workflow.delete_cluster import _rollback_has_no_storage_consumers

        with patch("daylily_ec.workflow.delete_cluster.boto3.Session") as session:
            assert not _rollback_has_no_storage_consumers(
                self.description(**changes), region="us-west-2", profile="prof"
            )
        session.assert_not_called()

    def test_failed_resource_inventory_fails_closed(self):
        from daylily_ec.workflow.delete_cluster import _rollback_has_no_storage_consumers

        session = MagicMock()
        session.client.return_value.get_paginator.return_value.paginate.side_effect = RuntimeError(
            "PRIVATE_PROVIDER_DETAIL"
        )
        with patch("daylily_ec.workflow.delete_cluster.boto3.Session", return_value=session):
            with pytest.raises(RuntimeError, match="could not verify rolled-back cluster resources"):
                _rollback_has_no_storage_consumers(
                    self.description(), region="us-west-2", profile="prof"
                )

    def test_failed_target_with_complete_rollback_uses_resource_proof(self):
        from daylily_ec.workflow.delete_cluster import _discover_delete_fsx_scope

        session = MagicMock()
        session.client.return_value.get_paginator.return_value.paginate.return_value = [
            {"StackResourceSummaries": [
                {"ResourceType": "AWS::EC2::Instance", "ResourceStatus": "DELETE_COMPLETE"},
                {"ResourceType": "AWS::Logs::LogGroup", "ResourceStatus": "DELETE_SKIPPED"},
            ]},
        ]
        with (
            patch("daylily_ec.workflow.delete_cluster.boto3.Session", return_value=session),
            patch("daylily_ec.workflow.delete_cluster.describe_cluster", return_value=MagicMock(
                success=True, json_body=self.description(clusterName="failed"))),
            patch("daylily_ec.workflow.delete_cluster.find_fsx_associations", return_value=[]),
            patch("daylily_ec.workflow.delete_cluster._download_cluster_configuration") as download,
        ):
            ids, report = _discover_delete_fsx_scope(
                MagicMock(), cluster_name="failed", region="us-west-2", profile="prof",
            )
        assert ids == []
        assert report == OtherClusterFsxReferenceReport({}, {})
        download.assert_not_called()
        session.client.return_value.get_paginator.return_value.paginate.assert_called_once_with(
            StackName=self.description()["cloudformationStackArn"]
        )

    @pytest.mark.parametrize("tagged_ids,resources", [
        (["fs-still-owned"], [{"ResourceType": "AWS::EC2::Instance", "ResourceStatus": "DELETE_COMPLETE"}]),
        ([], [{"ResourceType": "AWS::FSx::FileSystem", "ResourceStatus": "DELETE_SKIPPED"}]),
    ])
    def test_failed_target_surviving_storage_still_requires_configuration(self, tagged_ids, resources):
        from daylily_ec.workflow.delete_cluster import _discover_delete_fsx_scope

        session = MagicMock()
        session.client.return_value.get_paginator.return_value.paginate.return_value = [
            {"StackResourceSummaries": resources},
        ]
        with (
            patch("daylily_ec.workflow.delete_cluster.boto3.Session", return_value=session),
            patch("daylily_ec.workflow.delete_cluster.describe_cluster", return_value=MagicMock(
                success=True, json_body=self.description(clusterName="failed"))),
            patch("daylily_ec.workflow.delete_cluster.find_fsx_associations", return_value=tagged_ids),
            patch("daylily_ec.workflow.delete_cluster._download_cluster_configuration",
                  side_effect=RuntimeError("missing configuration")) as download,
        ):
            with pytest.raises(RuntimeError, match="missing configuration"):
                _discover_delete_fsx_scope(
                    MagicMock(), cluster_name="failed", region="us-west-2", profile="prof",
                )
        download.assert_called_once()

    def test_empty_rollback_inventory_is_not_deletion_proof(self):
        from daylily_ec.workflow.delete_cluster import _rollback_has_no_storage_consumers

        session = MagicMock()
        session.client.return_value.get_paginator.return_value.paginate.return_value = [
            {"StackResourceSummaries": []},
        ]
        with patch("daylily_ec.workflow.delete_cluster.boto3.Session", return_value=session):
            with pytest.raises(RuntimeError, match="resource inventory is empty"):
                _rollback_has_no_storage_consumers(
                    self.description(), region="us-west-2", profile="prof",
                )

    def test_rollback_inventory_redacts_url_query_before_display(self):
        from daylily_ec.workflow.delete_cluster import _rollback_has_no_storage_consumers

        session = MagicMock()
        session.client.return_value.get_paginator.return_value.paginate.return_value = [
            {"StackResourceSummaries": [{
                "LogicalResourceId": "WaitHandle",
                "ResourceType": "AWS::CloudFormation::WaitConditionHandle",
                "ResourceStatus": "DELETE_COMPLETE",
                "PhysicalResourceId": "https://example.invalid/handle?token=PRIVATE_VALUE#PRIVATE_FRAGMENT",
            }]},
        ]
        with (
            patch("daylily_ec.workflow.delete_cluster.boto3.Session", return_value=session),
            patch("daylily_ec.workflow.delete_cluster.ui.detail") as detail,
        ):
            assert _rollback_has_no_storage_consumers(
                self.description(), region="us-west-2", profile="prof", report_inventory=True,
            )
        rendered = str(detail.call_args_list)
        assert "https://example.invalid/handle" in rendered
        assert "PRIVATE_VALUE" not in rendered
        assert "PRIVATE_FRAGMENT" not in rendered

    def test_live_cluster_missing_config_preserves_fsx_cleanup_and_names_cluster(self):
        from daylily_ec.workflow.delete_cluster import _find_other_cluster_fsx_references

        with (
            patch("daylily_ec.workflow.delete_cluster.list_clusters", return_value=MagicMock(
                success=True, json_body={"clusters": [{"clusterName": "live-other"}]})),
            patch("daylily_ec.workflow.delete_cluster.describe_cluster", return_value=MagicMock(
                success=True, json_body={"clusterStatus": "CREATE_COMPLETE"})),
            patch("daylily_ec.workflow.delete_cluster._download_cluster_configuration",
                  side_effect=ClusterConfigurationUnavailable(
                      "the cluster configuration download failed (HTTP 404)."
                  )),
        ):
            result = _find_other_cluster_fsx_references(
                MagicMock(), "target", "us-west-2", profile="prof"
            )
        assert result.references == {}
        assert result.unavailable_configurations == {
            "live-other": "the cluster configuration download failed (HTTP 404)."
        }
