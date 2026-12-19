"""Tests for CP-017: Wire Workflow + Swap Entrypoint.

Tests cover:
1. _extract_selected helper
2. _noop_heartbeat_result helper
3. run_preflight_only function
4. run_create_workflow function (early exits)
5. Module exports
6. Exit code constants
7. configure_headnode function
"""

from __future__ import annotations

import json
import subprocess
from decimal import Decimal
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

import daylily_ec.aws.cloudformation as cloudformation
import daylily_ec.aws.context as aws_context
import daylily_ec.aws.ec2 as aws_ec2
import daylily_ec.aws.heartbeat as aws_heartbeat
import daylily_ec.aws.iam as aws_iam
import daylily_ec.aws.slurm_accounting as aws_slurm_accounting
import daylily_ec.aws.spot_pricing as spot_pricing
import daylily_ec.config.triplets as triplets
import daylily_ec.pcluster.monitor as pcluster_monitor
import daylily_ec.pcluster.runner as pcluster_runner
import daylily_ec.render.renderer as renderer
import daylily_ec.workflow.create_cluster as create_cluster_module
from daylily_ec.aws.idle_cost import IdleClusterCostEstimate
from daylily_ec.aws.ssm import SsmCommandFailedError, SsmCommandResult
from daylily_ec.config.models import ConfigFile, Triplet
from daylily_ec.state import store as state_store
from daylily_ec.state.models import CheckResult, CheckStatus, PreflightReport
from daylily_ec.workflow.create_cluster import (
    DEFAULT_COST_CENTER_MONTHLY_CAP_USD,
    DEFAULT_REGIONAL_CLUSTER_CAP,
    EXIT_AWS_FAILURE,
    EXIT_DRIFT,
    EXIT_SUCCESS,
    EXIT_TOOLCHAIN,
    EXIT_VALIDATION_FAILURE,
    _build_connection_command,
    _build_headnode_conda_environment_reset_command,
    _default_budget_email,
    _default_cluster_name,
    _extract_selected,
    _is_valid_fsx_size,
    _is_valid_headnode_instance_type,
    _noop_heartbeat_result,
    _read_headnode_root_volume_spec,
    _require_values,
    _resolve_cluster_name,
    _resolve_config_value,
    _resolve_fsx_deployment_type,
    _resolve_fsx_persistent2_throughput,
    _resolve_fsx_size,
    _resolve_headnode_instance_type,
    _resolve_persistent2_config,
    _resolve_post_create_inputs,
    _resolve_s3_role_config_value,
    _validate_cluster_name,
    attach_headnode_managed_policy,
    az_cluster_template_relative_path,
    configure_headnode,
    evaluate_regional_cluster_cap,
    make_repository_catalog_preflight_step,
    normalize_create_cluster_type,
    parse_create_repo_overrides,
    resolve_cluster_template_yaml,
    resolve_dayoa_deploy_key_inputs,
    resolve_dragen_create_inputs,
    resolve_dyec_deploy_key_inputs,
    run_preflight,
    validate_create_cluster_type_region,
    validate_dragen_cluster_contract,
    validate_regional_cluster_cap_options,
    validate_sentieon_single_cluster_contract,
    validate_startup_dra_contract,
)

# ── Exit code constants ─────────────────────────────────────────────────


class TestExitCodes:
    def test_exit_success(self):
        assert EXIT_SUCCESS == 0

    def test_exit_validation_failure(self):
        assert EXIT_VALIDATION_FAILURE == 1

    def test_exit_aws_failure(self):
        assert EXIT_AWS_FAILURE == 2

    def test_exit_drift(self):
        assert EXIT_DRIFT == 3

    def test_exit_toolchain(self):
        assert EXIT_TOOLCHAIN == 4


class TestBudgetEmailDefault:
    def test_requires_operator_contact_email(self, monkeypatch):
        monkeypatch.delenv("DAY_CONTACT_EMAIL", raising=False)

        assert _default_budget_email() == ""

    def test_environment_override_remains_authoritative(self, monkeypatch):
        monkeypatch.setenv("DAY_CONTACT_EMAIL", "operator@example.com")

        assert _default_budget_email() == "operator@example.com"

    def test_source_and_packaged_templates_request_contact_email(self):
        root = Path(__file__).resolve().parent.parent
        template_paths = (
            root / "config" / "daylily_ephemeral_cluster_template.yaml",
            root
            / "daylily_ec"
            / "resources"
            / "payload"
            / "config"
            / "daylily_ephemeral_cluster_template.yaml",
        )

        for path in template_paths:
            config = yaml.safe_load(path.read_text(encoding="utf-8"))
            assert config["ephemeral_cluster"]["config"]["budget_email"] == [
                "PROMPTUSER",
                "",
                "",
            ]
            assert config["ephemeral_cluster"]["config"]["cost_center_monthly_cap_usd"] == [
                "PROMPTUSER",
                "500",
                "",
            ]


class TestClusterBootConfigPublish:
    def test_publishes_expected_boot_files(self, tmp_path):
        source_dir = tmp_path / "boot"
        source_dir.mkdir()
        for name in create_cluster_module.CLUSTER_BOOT_CONFIG_FILENAMES:
            (source_dir / name).write_text(f"content for {name}\n", encoding="utf-8")

        calls = []

        class FakeS3:
            def put_object(self, **kwargs):
                calls.append(kwargs)

        release_uri = create_cluster_module.cluster_boot_config_release_uri(
            base_uri="s3://references/runtime_assets/cluster_boot_config",
            source_dir=source_dir,
        )
        uploaded = create_cluster_module.publish_cluster_boot_config(
            FakeS3(),
            cluster_boot_s3_uri=release_uri,
            source_dir=source_dir,
        )

        assert uploaded == [
            f"{release_uri}/{name}" for name in create_cluster_module.CLUSTER_BOOT_CONFIG_FILENAMES
        ]
        assert [call["Bucket"] for call in calls] == ["references"] * len(calls)
        assert [call["Key"] for call in calls] == [
            f"{release_uri.removeprefix('s3://references/')}/{name}"
            for name in create_cluster_module.CLUSTER_BOOT_CONFIG_FILENAMES
        ]
        assert all(call["IfNoneMatch"] == "*" for call in calls)
        assert all(len(call["Metadata"]["daylily-sha256"]) == 64 for call in calls)

    def test_rejects_mutable_shared_destination(self, tmp_path):
        source_dir = tmp_path / "boot"
        source_dir.mkdir()
        for name in create_cluster_module.CLUSTER_BOOT_CONFIG_FILENAMES:
            (source_dir / name).write_text(f"content for {name}\n", encoding="utf-8")

        with pytest.raises(ValueError, match="immutable release prefix"):
            create_cluster_module.publish_cluster_boot_config(
                SimpleNamespace(),
                cluster_boot_s3_uri="s3://references/runtime_assets/cluster_boot_config",
                source_dir=source_dir,
            )

    def test_release_uri_changes_with_bundle_content(self, tmp_path):
        source_dir = tmp_path / "boot"
        source_dir.mkdir()
        for name in create_cluster_module.CLUSTER_BOOT_CONFIG_FILENAMES:
            (source_dir / name).write_text(f"content for {name}\n", encoding="utf-8")
        first = create_cluster_module.cluster_boot_config_release_uri(
            base_uri="s3://references/runtime_assets/cluster_boot_config",
            source_dir=source_dir,
        )
        (source_dir / "sbatch").write_text("changed\n", encoding="utf-8")
        second = create_cluster_module.cluster_boot_config_release_uri(
            base_uri="s3://references/runtime_assets/cluster_boot_config",
            source_dir=source_dir,
        )

        assert first != second
        assert "/releases/sha256-" in first
        assert "/releases/sha256-" in second


def test_attach_headnode_managed_policy_is_headnode_only_and_idempotent(tmp_path):
    policy_arn = "arn:aws:iam::123456789012:policy/DayECHeadnodeDayOAClone"
    path = tmp_path / "cluster.yaml"
    path.write_text(
        """
HeadNode:
  Iam:
    AdditionalIamPolicies:
      - Policy: arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore
Scheduling:
  SlurmQueues:
    - Name: i128
      Iam:
        AdditionalIamPolicies:
          - Policy: arn:aws:iam::123456789012:policy/runtime
""",
        encoding="utf-8",
    )

    attach_headnode_managed_policy(path, policy_arn)
    attach_headnode_managed_policy(path, policy_arn)

    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    head_policies = [item["Policy"] for item in payload["HeadNode"]["Iam"]["AdditionalIamPolicies"]]
    queue_policies = [
        item["Policy"]
        for item in payload["Scheduling"]["SlurmQueues"][0]["Iam"]["AdditionalIamPolicies"]
    ]
    assert head_policies.count(policy_arn) == 1
    assert policy_arn not in queue_policies


def test_attach_headnode_managed_policy_rejects_compute_attachment(tmp_path):
    policy_arn = "arn:aws:iam::123456789012:policy/DayECHeadnodeDayOAClone"
    path = tmp_path / "cluster.yaml"
    path.write_text(
        f"""
HeadNode:
  Iam:
    AdditionalIamPolicies: []
Scheduling:
  SlurmQueues:
    - Name: i128
      Iam:
        AdditionalIamPolicies:
          - Policy: {policy_arn}
""",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="must not be attached to compute queue"):
        attach_headnode_managed_policy(path, policy_arn)


def test_resolve_dayoa_deploy_key_inputs_requires_matching_account_and_region():
    cfg = ConfigFile.model_validate(
        {
            "ephemeral_cluster": {
                "config": {
                    "dayoa_deploy_key_secret_arn": [
                        "USESETVALUE",
                        "",
                        "arn:aws:secretsmanager:us-west-2:123456789012:secret:dayoa",
                    ],
                    "dayoa_deploy_key_policy_arn": [
                        "USESETVALUE",
                        "",
                        "arn:aws:iam::123456789012:policy/DayECHeadnodeDayOAClone",
                    ],
                }
            }
        }
    )

    inputs = resolve_dayoa_deploy_key_inputs(
        cfg,
        region_az="us-west-2d",
        account_id="123456789012",
        non_interactive=True,
    )

    assert inputs.region == "us-west-2"
    assert inputs.secret_arn.endswith(":secret:dayoa")
    assert inputs.policy_arn.endswith(":policy/DayECHeadnodeDayOAClone")


def test_resolve_dyec_deploy_key_inputs_requires_matching_account_and_region():
    cfg = ConfigFile.model_validate(
        {
            "ephemeral_cluster": {
                "config": {
                    "dyec_deploy_key_secret_arn": [
                        "USESETVALUE",
                        "",
                        "arn:aws:secretsmanager:us-west-2:123456789012:secret:dyec",
                    ],
                    "dyec_deploy_key_policy_arn": [
                        "USESETVALUE",
                        "",
                        "arn:aws:iam::123456789012:policy/DayECHeadnodeDYECClone",
                    ],
                }
            }
        }
    )

    inputs = resolve_dyec_deploy_key_inputs(
        cfg,
        region_az="us-west-2d",
        account_id="123456789012",
        non_interactive=True,
    )

    assert inputs.region == "us-west-2"
    assert inputs.secret_arn.endswith(":secret:dyec")
    assert inputs.policy_arn.endswith(":policy/DayECHeadnodeDYECClone")


class TestClusterBootConfigPublishContinued:
    def test_rejects_legacy_fsx_data_boot_file(self, tmp_path):
        source_dir = tmp_path / "boot"
        source_dir.mkdir()
        for name in create_cluster_module.CLUSTER_BOOT_CONFIG_FILENAMES:
            body = "echo ok\n"
            if name == "sbatch":
                body = "ls /fsx/data\n"
            (source_dir / name).write_text(body, encoding="utf-8")

        class FakeS3:
            def put_object(self, **_kwargs):
                raise AssertionError("legacy boot file must not be uploaded")

        with pytest.raises(ValueError, match="/fsx/data"):
            release_uri = create_cluster_module.cluster_boot_config_release_uri(
                base_uri="s3://references/runtime_assets/cluster_boot_config",
                source_dir=source_dir,
            )
            create_cluster_module.publish_cluster_boot_config(
                FakeS3(),
                cluster_boot_s3_uri=release_uri,
                source_dir=source_dir,
            )

    def test_allows_reference_compat_symlink_boot_contract(self, tmp_path):
        source_dir = tmp_path / "boot"
        source_dir.mkdir()
        for name in create_cluster_module.CLUSTER_BOOT_CONFIG_FILENAMES:
            body = "echo ok\n"
            if name == "post_install_ubuntu_combined.sh":
                body = 'reference_compat_root="/fsx/data"\nln -sfn "${references_root}" "${reference_compat_root}"\n'
            (source_dir / name).write_text(body, encoding="utf-8")

        class FakeS3:
            def __init__(self):
                self.calls = []

            def put_object(self, **kwargs):
                self.calls.append(kwargs)

        fake_s3 = FakeS3()
        release_uri = create_cluster_module.cluster_boot_config_release_uri(
            base_uri="s3://references/runtime_assets/cluster_boot_config",
            source_dir=source_dir,
        )
        uploaded = create_cluster_module.publish_cluster_boot_config(
            fake_s3,
            cluster_boot_s3_uri=release_uri,
            source_dir=source_dir,
        )

        assert len(uploaded) == len(create_cluster_module.CLUSTER_BOOT_CONFIG_FILENAMES)
        assert len(fake_s3.calls) == len(create_cluster_module.CLUSTER_BOOT_CONFIG_FILENAMES)

    def test_rejects_extra_fsx_data_use_even_with_reference_compat_contract(self, tmp_path):
        source_dir = tmp_path / "boot"
        source_dir.mkdir()
        for name in create_cluster_module.CLUSTER_BOOT_CONFIG_FILENAMES:
            body = "echo ok\n"
            if name == "post_install_ubuntu_combined.sh":
                body = 'reference_compat_root="/fsx/data"\nls /fsx/data\n'
            (source_dir / name).write_text(body, encoding="utf-8")

        class FakeS3:
            def put_object(self, **_kwargs):
                raise AssertionError("legacy boot file must not be uploaded")

        with pytest.raises(ValueError, match="/fsx/data"):
            release_uri = create_cluster_module.cluster_boot_config_release_uri(
                base_uri="s3://references/runtime_assets/cluster_boot_config",
                source_dir=source_dir,
            )
            create_cluster_module.publish_cluster_boot_config(
                FakeS3(),
                cluster_boot_s3_uri=release_uri,
                source_dir=source_dir,
            )


class TestAzClusterTemplateResolution:
    def test_parses_repository_overrides_fail_closed(self) -> None:
        assert parse_create_repo_overrides(["daylily-omics-analysis:sentieon-single"]) == {
            "daylily-omics-analysis": "sentieon-single"
        }
        assert parse_create_repo_overrides(None) == {}

        with pytest.raises(ValueError, match="<repo-key>:<git-ref>"):
            parse_create_repo_overrides(["daylily-omics-analysis"])
        with pytest.raises(ValueError, match="more than once"):
            parse_create_repo_overrides(
                [
                    "daylily-omics-analysis:first",
                    "daylily-omics-analysis:second",
                ]
            )

    def test_normalizes_known_cluster_types(self) -> None:
        assert normalize_create_cluster_type("intel") == "intel"
        assert normalize_create_cluster_type("RHEL") == "rhel"
        assert normalize_create_cluster_type("DRAGEN") == "dragen"
        assert normalize_create_cluster_type("SENTIEON-SINGLE") == "sentieon-single"

    def test_rejects_unknown_cluster_type(self) -> None:
        with pytest.raises(ValueError, match="--cluster-type"):
            normalize_create_cluster_type("gpu")

    def test_az_cluster_template_relative_path_uses_region_and_region_az(self) -> None:
        assert az_cluster_template_relative_path("intel", "us-west-2d") == Path(
            "config/day_cluster/intel/us-west-2/us-west-2d/prod_cluster_intel_spot_us-west-2d.yaml"
        )
        assert az_cluster_template_relative_path("rhel", "us-west-2c") == Path(
            "config/day_cluster/rhel/us-west-2/us-west-2c/prod_cluster_rhel_us-west-2c.yaml"
        )
        assert az_cluster_template_relative_path("dragen", "us-west-2b") == Path(
            "config/day_cluster/dragen/us-west-2/us-west-2b/prod_cluster_dragen_us-west-2b.yaml"
        )
        assert az_cluster_template_relative_path("sentieon-single", "us-west-2c") == Path(
            "config/day_cluster/sentieon-single/us-west-2/us-west-2c/"
            "prod_cluster_sentieon-single_us-west-2c.yaml"
        )

    def test_sentieon_single_rejects_any_az_except_us_west_2c(self) -> None:
        validate_create_cluster_type_region("sentieon-single", "us-west-2c")

        with pytest.raises(ValueError, match="supported only in us-west-2c"):
            validate_create_cluster_type_region("sentieon-single", "us-west-2d")

    def test_sentieon_single_rejects_explicit_template_override(self, tmp_path: Path) -> None:
        explicit = tmp_path / "custom.yaml"
        explicit.write_text("Region: us-west-2\n", encoding="utf-8")
        cfg = ConfigFile()
        cfg.ephemeral_cluster.config["cluster_template_yaml"] = Triplet(
            action="USESETVALUE",
            default_value="",
            set_value=str(explicit),
        )

        with pytest.raises(ValueError, match="canonical us-west-2c template"):
            resolve_cluster_template_yaml(
                cfg,
                region_az="us-west-2c",
                cluster_type="sentieon-single",
                resource_path_fn=lambda rel: Path(rel),
            )

    def test_sentieon_single_pinned_types_exclude_x_family_for_separate_spot_quota(
        self,
    ) -> None:
        pinned_types = {
            instance_type
            for instance_types in create_cluster_module.SENTIEON_SINGLE_QUEUE_INSTANCE_TYPES.values()
            for instance_type in instance_types
        }

        assert pinned_types
        assert all(not instance_type.lower().startswith("x") for instance_type in pinned_types)

    def test_sentieon_single_template_enforces_fixed_single_node_contract(
        self, tmp_path: Path
    ) -> None:
        template = Path(
            "config/day_cluster/sentieon-single/us-west-2/us-west-2c/"
            "prod_cluster_sentieon-single_us-west-2c.yaml"
        ).read_text(encoding="utf-8")
        substitutions = {key: "value" for key in renderer.ALL_SUBSTITUTION_KEYS}
        substitutions.update(
            {
                "REGSUB_REGION": "us-west-2",
                "REGSUB_PUB_SUBNET": "subnet-public",
                "REGSUB_PRIVATE_SUBNET": "subnet-private",
                "REGSUB_CLUSTER_NAME": "sentieon-test",
                "REGSUB_HEADNODE_INSTANCE_TYPE": "r7i.2xlarge",
                "REGSUB_S3_BUCKET_INIT": "s3://private-assets/boot",
                "REGSUB_S3_IAM_POLICY": ("arn:aws:iam::123456789012:policy/dayec-cluster"),
                "REGSUB_S3_REFERENCE_BUCKET": "references",
                "REGSUB_S3_CONTROL_DATA_BUCKET": "controls",
                "REGSUB_S3_STAGE_BUCKET": "stage",
                "REGSUB_S3_EXPORT_BUCKET": "export",
                "REGSUB_S3_REFERENCE_URI": "s3://references",
                "REGSUB_S3_SEQUENCING_URI": "s3://sequencing/basecalls",
                "REGSUB_DETAILED_MONITORING": "false",
                "REGSUB_DELETE_LOCAL_ROOT": "true",
                "REGSUB_SAVE_FSX": "Delete",
                "REGSUB_ENFORCE_BUDGET": '"true"',
                "REGSUB_SPOT_PRICE_WARN_THRESHOLD": '"8.00"',
                "REGSUB_SLURM_ACCOUNTING_HEADNODE_NETWORKING": "",
                "REGSUB_SLURM_ACCOUNTING_DATABASE": "",
            }
        )
        from daylily_ec.results_binding import results_substitutions
        substitutions.update(results_substitutions(substitutions["REGSUB_CLUSTER_NAME"], "bidirectional"))
        rendered = renderer.render_template(template, substitutions)
        cluster_yaml = tmp_path / "cluster.yaml"
        cluster_yaml.write_text(rendered, encoding="utf-8")

        validate_startup_dra_contract(cluster_yaml)
        validate_sentieon_single_cluster_contract(cluster_yaml)

        payload = yaml.safe_load(rendered)
        queues = payload["Scheduling"]["SlurmQueues"]
        assert [queue["Name"] for queue in queues] == [
            "i8",
            "i96nvme",
            "i128nvme",
            "i192nvme",
            "i384nvme",
        ]
        for queue in queues:
            assert len(queue["ComputeResources"]) == 1
            resource = queue["ComputeResources"][0]
            assert resource["MinCount"] == 0
            assert resource["MaxCount"] == 12
            assert resource["Efa"]["Enabled"] is False
            assert queue["CapacityType"] == "SPOT"
            assert queue["AllocationStrategy"] == "price-capacity-optimized"

        queues[0]["ComputeResources"][0]["MaxCount"] = 13
        cluster_yaml.write_text(yaml.safe_dump(payload), encoding="utf-8")
        with pytest.raises(ValueError, match="MinCount 0 and MaxCount 12"):
            validate_sentieon_single_cluster_contract(cluster_yaml)

    def test_dragen_rejects_explicit_template_override(self, tmp_path: Path) -> None:
        explicit = tmp_path / "custom.yaml"
        explicit.write_text("Region: us-west-2\n", encoding="utf-8")
        cfg = ConfigFile()
        cfg.ephemeral_cluster.config["cluster_template_yaml"] = Triplet(
            action="USESETVALUE",
            default_value="",
            set_value=str(explicit),
        )

        with pytest.raises(ValueError, match="canonical AZ-scoped template"):
            resolve_cluster_template_yaml(
                cfg,
                region_az="us-west-2b",
                cluster_type="dragen",
                resource_path_fn=lambda rel: Path(rel),
            )

    def test_dragen_requires_explicit_private_inputs(self) -> None:
        with pytest.raises(ValueError, match="pcluster_backport_manifest"):
            resolve_dragen_create_inputs(
                ConfigFile(),
                cluster_type="dragen",
                region_az="us-west-2b",
            )

    @patch("daylily_ec.pcluster.backport.load_operational_backport")
    def test_dragen_resolves_qualified_manifest_and_secret_arns(self, load_backport) -> None:
        load_backport.return_value = SimpleNamespace(image_region="us-west-2")
        cfg = ConfigFile()
        for key, value in {
            "pcluster_backport_manifest": "/private/backport.yaml",
            "dragen_license_secret_arn": (
                "arn:aws:secretsmanager:us-west-2:123456789012:secret:dayec/dragen"
            ),
            "dragen_license_policy_arn": (
                "arn:aws:iam::123456789012:policy/dayec-dragen-license-read"
            ),
        }.items():
            cfg.ephemeral_cluster.config[key] = Triplet(
                action="USESETVALUE",
                default_value="",
                set_value=value,
            )

        inputs = resolve_dragen_create_inputs(
            cfg,
            cluster_type="dragen",
            region_az="us-west-2b",
        )

        assert inputs is not None
        assert inputs.backport is load_backport.return_value
        assert inputs.license_secret_arn.endswith(":secret:dayec/dragen")

    def test_dragen_template_enforces_mixed_spot_contract(self, tmp_path: Path) -> None:
        template = Path(
            "config/day_cluster/dragen/us-west-2/us-west-2b/prod_cluster_dragen_us-west-2b.yaml"
        ).read_text(encoding="utf-8")
        secret_arn = "arn:aws:secretsmanager:us-west-2:123456789012:secret:dayec/dragen"
        policy_arn = "arn:aws:iam::123456789012:policy/dayec-dragen-license-read"
        cookbook_uri = "s3://private-assets/backports/cookbook.tgz"
        ami_id = "ami-0123456789abcdef0"
        substitutions = {key: "value" for key in renderer.ALL_SUBSTITUTION_KEYS}
        substitutions.update(
            {
                "REGSUB_REGION": "us-west-2",
                "REGSUB_PUB_SUBNET": "subnet-public",
                "REGSUB_PRIVATE_SUBNET": "subnet-private",
                "REGSUB_CLUSTER_NAME": "dragen-test",
                "REGSUB_HEADNODE_INSTANCE_TYPE": "r7i.2xlarge",
                "REGSUB_DRAGEN_PCLUSTER_AMI": ami_id,
                "REGSUB_DRAGEN_LICENSE_SECRET_ARN": secret_arn,
                "REGSUB_DRAGEN_LICENSE_POLICY_ARN": policy_arn,
                "REGSUB_PCLUSTER_COOKBOOK_URI": cookbook_uri,
                "REGSUB_S3_BUCKET_INIT": "s3://private-assets/boot",
                "REGSUB_S3_IAM_POLICY": ("arn:aws:iam::123456789012:policy/dayec-cluster"),
                "REGSUB_S3_REFERENCE_BUCKET": "references",
                "REGSUB_S3_CONTROL_DATA_BUCKET": "controls",
                "REGSUB_S3_STAGE_BUCKET": "stage",
                "REGSUB_S3_EXPORT_BUCKET": "export",
                "REGSUB_S3_REFERENCE_URI": "s3://references",
                "REGSUB_S3_SEQUENCING_URI": "s3://sequencing/basecalls",
                "REGSUB_FSX_SIZE": "4800",
                "REGSUB_DETAILED_MONITORING": "false",
                "REGSUB_DELETE_LOCAL_ROOT": "true",
                "REGSUB_SAVE_FSX": "Delete",
                "REGSUB_MAX_COUNT_192I_M": "1",
                "REGSUB_MAX_COUNT_128I_M": "1",
                "REGSUB_MAX_COUNT_384I": "1",
                "REGSUB_MAX_COUNT_192I_NVME_M": "1",
                "REGSUB_ENFORCE_BUDGET": '"true"',
                "REGSUB_SPOT_PRICE_WARN_THRESHOLD": '"8.00"',
                "REGSUB_SLURM_ACCOUNTING_HEADNODE_NETWORKING": "",
                "REGSUB_SLURM_ACCOUNTING_DATABASE": "",
            }
        )
        from daylily_ec.results_binding import results_substitutions
        substitutions.update(results_substitutions(substitutions["REGSUB_CLUSTER_NAME"], "bidirectional"))
        rendered = renderer.render_template(template, substitutions)
        cluster_yaml = tmp_path / "cluster.yaml"
        cluster_yaml.write_text(rendered, encoding="utf-8")
        inputs = create_cluster_module.DragenCreateInputs(
            backport=SimpleNamespace(
                image_ami_id=ami_id,
                cookbook_bundle_uri=cookbook_uri,
            ),
            license_secret_arn=secret_arn,
            license_policy_arn=policy_arn,
        )

        validate_dragen_cluster_contract(cluster_yaml, inputs)

        payload = yaml.safe_load(rendered)
        queues = payload["Scheduling"]["SlurmQueues"]
        assert [queue["Name"] for queue in queues] == [
            "dragen",
            "dragen-ondemand",
            "i192",
            "i128shm",
            "i192shm",
            "i384shm",
            "i192nvme",
            "i96nvme",
            "i128nvme",
            "i384nvme",
        ]
        assert queues[0]["CustomActions"]["OnNodeConfigured"]["Args"][-2:] == ["dragen", "mirror-v1"]
        assert queues[1]["CapacityType"] == "ONDEMAND"
        assert queues[1]["CustomActions"]["OnNodeConfigured"]["Args"][-2:] == ["dragen", "mirror-v1"]
        assert queues[1]["ComputeResources"][0]["Name"] == "f26xlargeod"
        assert "SpotPrice" not in queues[1]["ComputeResources"][0]
        for queue in queues[2:]:
            configured = queue["CustomActions"]["OnNodeConfigured"]
            if queue["Name"].endswith("nvme"):
                install, verify = configured["Sequence"]
                assert verify["Script"].endswith("/prepare_rhel8_cpu_nvme.sh")
                assert verify["Args"] == ["verify", ami_id, queue["Name"]]
                assert install["Args"][-2:] == ["cpu", "mirror-v1"]
            else:
                assert configured["Args"][-2:] == ["cpu", "mirror-v1"]
            policies = [item["Policy"] for item in queue["Iam"]["AdditionalIamPolicies"]]
            assert policy_arn not in policies
            assert queue["ComputeResources"][0]["Efa"]["Enabled"] is False

        missing_cluster_ami = rendered.replace(
            f"  CustomAmi: {ami_id}\nHeadNode:",
            "HeadNode:",
            1,
        )
        cluster_yaml.write_text(missing_cluster_ami, encoding="utf-8")
        with pytest.raises(ValueError, match="cluster-wide AMI"):
            validate_dragen_cluster_contract(cluster_yaml, inputs)

        broken = rendered.replace("MaxCount: 12", "MaxCount: 13", 1)
        cluster_yaml.write_text(broken, encoding="utf-8")
        with pytest.raises(ValueError, match="MinCount 0 and integer MaxCount between 1 and 12"):
            validate_dragen_cluster_contract(cluster_yaml, inputs)

        missing_cpu_queue = yaml.safe_load(rendered)
        missing_cpu_queue["Scheduling"]["SlurmQueues"] = missing_cpu_queue["Scheduling"][
            "SlurmQueues"
        ][:2]
        cluster_yaml.write_text(yaml.safe_dump(missing_cpu_queue), encoding="utf-8")
        with pytest.raises(
            ValueError,
            match="dragen, dragen-ondemand, i192, i128shm, i192shm, i384shm, i192nvme, i96nvme, i128nvme, and i384nvme",
        ):
            validate_dragen_cluster_contract(cluster_yaml, inputs)

        bad_cpu_role = rendered.replace("        - cpu\n", "        - dragen\n", 1)
        cluster_yaml.write_text(bad_cpu_role, encoding="utf-8")
        with pytest.raises(ValueError, match="explicit CPU role"):
            validate_dragen_cluster_contract(cluster_yaml, inputs)

    def test_resolves_az_template_when_config_has_no_explicit_template(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        template = (
            tmp_path
            / "config/day_cluster/intel/us-west-2/us-west-2d/prod_cluster_intel_spot_us-west-2d.yaml"
        )
        template.parent.mkdir(parents=True)
        template.write_text("Region: ${REGSUB_REGION}\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)

        cfg = ConfigFile()

        resolved = resolve_cluster_template_yaml(
            cfg,
            region_az="us-west-2d",
            cluster_type="intel",
            resource_path_fn=lambda rel: (_ for _ in ()).throw(FileNotFoundError(rel)),
        )

        assert resolved == (
            "config/day_cluster/intel/us-west-2/us-west-2d/prod_cluster_intel_spot_us-west-2d.yaml"
        )

    def test_explicit_cluster_template_set_value_wins(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        explicit = tmp_path / "custom.yaml"
        explicit.write_text("Region: ${REGSUB_REGION}\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        cfg = ConfigFile()
        cfg.ephemeral_cluster.config["cluster_template_yaml"] = Triplet(
            action="USESETVALUE",
            default_value="",
            set_value=str(explicit),
        )

        resolved = resolve_cluster_template_yaml(
            cfg,
            region_az="us-west-2d",
            cluster_type="intel",
            resource_path_fn=lambda rel: (_ for _ in ()).throw(FileNotFoundError(rel)),
        )

        assert resolved == str(explicit)

    def test_missing_az_template_fails_hard(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.chdir(tmp_path)
        cfg = ConfigFile()

        with pytest.raises(FileNotFoundError, match="prod_cluster_rhel_us-west-2d.yaml"):
            resolve_cluster_template_yaml(
                cfg,
                region_az="us-west-2d",
                cluster_type="rhel",
                resource_path_fn=lambda rel: (_ for _ in ()).throw(FileNotFoundError(rel)),
            )


class TestStartupDraContract:
    def test_accepts_dedicated_results_and_input_startup_dras(self, tmp_path):
        config = tmp_path / "cluster.yaml"
        config.write_text(
            """
Tags:
  - Key: aws-parallelcluster-clustername
    Value: fixture
  - Key: dyec:analysis-results-storage
    Value: mirror-v1
SharedStorage:
  - Name: fsx
    StorageType: FsxLustre
    FsxLustreSettings:
      DataRepositoryAssociations:
        - Name: analysis-results
          FileSystemPath: /analysis_results/fixture/
          DataRepositoryPath: s3://example-results/derived/analysis_results/fixture/
          BatchImportMetaDataOnCreate: true
          AutoImportPolicy: [NEW, CHANGED, DELETED]
          AutoExportPolicy: [NEW, CHANGED, DELETED]
        - Name: reference-data
          FileSystemPath: /references/
          DataRepositoryPath: s3://references/
        - Name: sequencing-run-data
          FileSystemPath: /sequencing_run_data/
          DataRepositoryPath: s3://sequencing/basecalls/
          BatchImportMetaDataOnCreate: true
          AutoImportPolicy: [NEW, CHANGED]
""",
            encoding="utf-8",
        )

        validate_startup_dra_contract(config)

    def test_rejects_unexpected_startup_dra(self, tmp_path):
        config = tmp_path / "cluster.yaml"
        config.write_text(
            """
Tags:
  - Key: aws-parallelcluster-clustername
    Value: fixture
  - Key: dyec:analysis-results-storage
    Value: mirror-v1
SharedStorage:
  - Name: fsx
    StorageType: FsxLustre
    FsxLustreSettings:
      DataRepositoryAssociations:
        - Name: analysis-results
          FileSystemPath: /analysis_results/fixture/
          DataRepositoryPath: s3://example-results/derived/analysis_results/fixture/
          BatchImportMetaDataOnCreate: true
          AutoImportPolicy: [NEW, CHANGED, DELETED]
          AutoExportPolicy: [NEW, CHANGED, DELETED]
        - Name: reference-data
          FileSystemPath: /references/
          DataRepositoryPath: s3://references/
        - Name: sequencing-run-data
          FileSystemPath: /sequencing_run_data/
          DataRepositoryPath: s3://sequencing/basecalls/
          BatchImportMetaDataOnCreate: true
          AutoImportPolicy: [NEW, CHANGED]
        - Name: control-data
          FileSystemPath: /control_data/
          DataRepositoryPath: s3://control-data/
""",
            encoding="utf-8",
        )

        with pytest.raises(ValueError, match="requires results, references and sequencing-input DRAs"):
            validate_startup_dra_contract(config)


# ── _extract_selected ───────────────────────────────────────────────────


class TestExtractSelected:
    def test_found(self):
        report = PreflightReport(
            checks=[
                CheckResult(
                    id="s3.bucket_select",
                    status=CheckStatus.PASS,
                    details={"selected": "my-bucket-name"},
                ),
            ],
        )
        assert _extract_selected(report, "s3.bucket_select", "selected") == "my-bucket-name"

    def test_not_found_check(self):
        report = PreflightReport(
            checks=[
                CheckResult(id="other.check", status=CheckStatus.PASS),
            ],
        )
        assert _extract_selected(report, "s3.bucket_select", "selected") == ""

    def test_missing_detail_key(self):
        report = PreflightReport(
            checks=[
                CheckResult(
                    id="s3.bucket_select",
                    status=CheckStatus.PASS,
                    details={"region": "us-west-2"},
                ),
            ],
        )
        assert _extract_selected(report, "s3.bucket_select", "selected") == ""

    def test_empty_report(self):
        report = PreflightReport()
        assert _extract_selected(report, "any", "key") == ""


# ── _noop_heartbeat_result ──────────────────────────────────────────────


class TestNoopHeartbeatResult:
    def test_attributes(self):
        result = _noop_heartbeat_result()
        assert result.success is False
        assert result.topic_arn == ""
        assert result.schedule_name == ""
        assert result.role_arn == ""
        assert result.error == "skipped"


class TestRepositoryCatalogPreflight:
    @pytest.mark.usefixtures("catalog_release")
    def test_valid_checked_in_catalog_passes(self):
        catalog_path = (
            Path(__file__).resolve().parents[1]
            / "config"
            / ("daylily_pipeline_command_catalog.yaml")
        )
        report = PreflightReport()

        result = make_repository_catalog_preflight_step(catalog_path)(report)

        check = result.checks[-1]
        assert check.id == "config.repository_catalog"
        assert check.status == CheckStatus.PASS
        assert check.details["path"] == str(catalog_path)
        assert check.details["repository_count"] >= 1
        assert check.details["command_count"] == 3


    def test_malformed_catalog_fails_with_headnode_day_clone_context(self, tmp_path):
        catalog_path = tmp_path / "daylily_pipeline_command_catalog.yaml"
        catalog_path.write_text(
            "command_catalog_version: [unterminated\n",
            encoding="utf-8",
        )
        report = PreflightReport()

        result = make_repository_catalog_preflight_step(catalog_path)(report)

        check = result.checks[-1]
        assert check.id == "config.repository_catalog"
        assert check.status == CheckStatus.FAIL
        assert check.details["path"] == str(catalog_path)
        assert "while parsing a flow sequence" in check.details["error"]
        assert check.details["error"] in check.remediation
        assert "Headnode configuration would fail" in check.remediation
        assert "day-clone consumes this file" in check.remediation

    def test_malformed_catalog_short_circuits_preflight_pipeline(self, monkeypatch, tmp_path):
        catalog_path = tmp_path / "daylily_pipeline_command_catalog.yaml"
        catalog_path.write_text(
            "command_catalog_version: [unterminated\n",
            encoding="utf-8",
        )
        called = False

        def later_step(report: PreflightReport) -> PreflightReport:
            nonlocal called
            called = True
            return report

        monkeypatch.setattr(
            create_cluster_module,
            "write_preflight_report",
            lambda report: None,
        )

        result = run_preflight(
            PreflightReport(),
            steps=[make_repository_catalog_preflight_step(catalog_path), later_step],
        )

        assert called is False
        assert result.failed_checks[0].id == "config.repository_catalog"


class TestWorkflowResolutionHelpers:
    def test_resolve_config_value_uses_default_non_interactive(self):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"cluster_name": ["PROMPTUSER", "example-cluster", ""]},
                    "template_defaults": {},
                }
            }
        )

        value = _resolve_config_value(
            cfg,
            "cluster_name",
            "Cluster name",
            non_interactive=True,
            default_fallback="prod",
        )

        assert value == "example-cluster"

    @patch("daylily_ec.workflow.create_cluster.typer.prompt", return_value="chosen-cluster")
    def test_resolve_config_value_prompts_interactively(self, mock_prompt):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"cluster_name": ["PROMPTUSER", "example-cluster", ""]},
                    "template_defaults": {},
                }
            }
        )

        value = _resolve_config_value(
            cfg,
            "cluster_name",
            "Cluster name",
            non_interactive=False,
            default_fallback="prod",
        )

        assert value == "chosen-cluster"
        mock_prompt.assert_called_once()

    @patch("daylily_ec.aws.s3.list_role_candidate_uris")
    @patch("daylily_ec.workflow.create_cluster.typer.prompt")
    def test_resolve_s3_role_auto_selects_single_candidate(self, mock_prompt, mock_candidates):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"reference_s3_uri": ["PROMPTUSER", "", ""]},
                    "template_defaults": {},
                }
            }
        )
        mock_candidates.return_value = ["s3://example-reference/"]

        value = _resolve_s3_role_config_value(
            cfg,
            "reference_s3_uri",
            "Reference S3 URI",
            role="reference",
            aws_ctx=SimpleNamespace(region="us-west-2"),
            non_interactive=False,
        )

        assert value == "s3://example-reference/"
        mock_prompt.assert_not_called()

    @patch("daylily_ec.aws.s3.list_role_candidate_uris")
    @patch("daylily_ec.workflow.create_cluster.typer.prompt")
    def test_resolve_export_destination_auto_selects_single_candidate(
        self,
        mock_prompt,
        mock_candidates,
    ):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"export_destination_s3_uri": ["PROMPTUSER", "", ""]},
                    "template_defaults": {},
                }
            }
        )
        mock_candidates.return_value = ["s3://example-sequencing/derived/"]

        value = _resolve_s3_role_config_value(
            cfg,
            "export_destination_s3_uri",
            "Export destination S3 URI",
            role="export_destination",
            aws_ctx=SimpleNamespace(region="us-west-2"),
            non_interactive=False,
        )

        assert value == "s3://example-sequencing/derived/"
        mock_prompt.assert_not_called()

    @patch("daylily_ec.aws.s3.list_role_candidate_uris")
    @patch("daylily_ec.workflow.create_cluster.typer.prompt", return_value="1")
    def test_resolve_s3_role_respects_disabled_auto_select(
        self,
        mock_prompt,
        mock_candidates,
        monkeypatch,
    ):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"reference_s3_uri": ["PROMPTUSER", "", ""]},
                    "template_defaults": {},
                }
            }
        )
        mock_candidates.return_value = ["s3://example-reference/"]
        monkeypatch.setenv("DAY_DISABLE_AUTO_SELECT", "1")

        value = _resolve_s3_role_config_value(
            cfg,
            "reference_s3_uri",
            "Reference S3 URI",
            role="reference",
            aws_ctx=SimpleNamespace(region="us-west-2"),
            non_interactive=False,
        )

        assert value == "s3://example-reference/"
        mock_prompt.assert_called_once()

    @patch("daylily_ec.aws.s3.list_role_candidate_uris")
    @patch("daylily_ec.workflow.create_cluster.typer.prompt", return_value="2")
    def test_resolve_s3_role_prompts_when_multiple_candidates(self, _mock_prompt, mock_candidates):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"stage_s3_uri": ["PROMPTUSER", "", ""]},
                    "template_defaults": {},
                }
            }
        )
        mock_candidates.return_value = [
            "s3://example-staging/",
            "s3://example-sequencing/staged_external_data/",
        ]

        value = _resolve_s3_role_config_value(
            cfg,
            "stage_s3_uri",
            "Stage S3 URI",
            role="staging",
            aws_ctx=SimpleNamespace(region="us-west-2"),
            non_interactive=False,
        )

        assert value == "s3://example-sequencing/staged_external_data/"

    @patch("daylily_ec.aws.s3.list_role_candidate_uris")
    @patch(
        "daylily_ec.workflow.create_cluster.typer.prompt",
        return_value="s3://manual-reference/",
    )
    def test_resolve_s3_role_prompts_for_uri_when_no_candidates(
        self,
        _mock_prompt,
        mock_candidates,
    ):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"reference_s3_uri": ["PROMPTUSER", "", ""]},
                    "template_defaults": {},
                }
            }
        )
        mock_candidates.return_value = []

        value = _resolve_s3_role_config_value(
            cfg,
            "reference_s3_uri",
            "Reference S3 URI",
            role="reference",
            aws_ctx=SimpleNamespace(region="us-west-2"),
            non_interactive=False,
        )

        assert value == "s3://manual-reference/"

    @patch("daylily_ec.aws.s3.list_role_candidate_uris")
    def test_resolve_s3_role_non_interactive_does_not_discover(self, mock_candidates):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"reference_s3_uri": ["PROMPTUSER", "s3://default-ref/", ""]},
                    "template_defaults": {},
                }
            }
        )

        value = _resolve_s3_role_config_value(
            cfg,
            "reference_s3_uri",
            "Reference S3 URI",
            role="reference",
            aws_ctx=SimpleNamespace(region="us-west-2"),
            non_interactive=True,
        )

        assert value == "s3://default-ref/"
        mock_candidates.assert_not_called()

    def test_require_values_reports_missing_labels(self):
        msg = _require_values({"bucket": "b", "public subnet": "", "IAM policy ARN": ""})
        assert msg == "Missing required values: public subnet, IAM policy ARN"

    def test_post_create_inputs_default_allowed_budget_user_is_ubuntu(self):
        cfg = ConfigFile.model_validate(
            {"ephemeral_cluster": {"config": {}, "template_defaults": {}}}
        )

        values = _resolve_post_create_inputs(
            cfg,
            cluster_name="cluster-a",
            non_interactive=True,
            disable_budget_enforcement=False,
            budget_email_default="ops@example.com",
            allowed_budget_users_default="ubuntu",
            slurm_accounting="off",
        )

        assert values.allowed_budget_users == "ubuntu"
        assert values.enforce_budget == "true"

    def test_post_create_inputs_default_cost_center_values(self):
        cfg = ConfigFile.model_validate(
            {"ephemeral_cluster": {"config": {}, "template_defaults": {}}}
        )

        values = _resolve_post_create_inputs(
            cfg,
            cluster_name="cluster-a",
            non_interactive=True,
            disable_budget_enforcement=False,
            budget_email_default="ops@example.com",
            allowed_budget_users_default="ubuntu",
            slurm_accounting="on",
        )

        assert values.cost_center_name == "cluster-a-ccenter"
        assert values.cost_center_monthly_cap_usd == DEFAULT_COST_CENTER_MONTHLY_CAP_USD
        assert values.cost_center_monthly_cap_usd == "500"

    def test_local_budget_email_fallback_does_not_change_heartbeat_default(self):
        cfg = ConfigFile.model_validate(
            {"ephemeral_cluster": {"config": {}, "template_defaults": {}}}
        )

        values = _resolve_post_create_inputs(
            cfg,
            cluster_name="cluster-a",
            non_interactive=True,
            disable_budget_enforcement=False,
            budget_email_default="local-context@example.org",
            heartbeat_email_default="legacy-default@example.org",
            allowed_budget_users_default="ubuntu",
            slurm_accounting="off",
        )

        assert values.budget_email == "local-context@example.org"
        assert values.heartbeat_email == "legacy-default@example.org"

    def test_create_yaml_budget_email_precedes_the_local_budget_fallback(self):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {
                        "budget_email": ["USESETVALUE", "", "yaml-budget@example.org"],
                    },
                    "template_defaults": {},
                }
            }
        )

        values = _resolve_post_create_inputs(
            cfg,
            cluster_name="cluster-a",
            non_interactive=True,
            disable_budget_enforcement=False,
            budget_email_default="local-context@example.org",
            heartbeat_email_default="legacy-default@example.org",
            allowed_budget_users_default="ubuntu",
            slurm_accounting="off",
        )

        assert values.budget_email == "yaml-budget@example.org"
        assert values.heartbeat_email == "yaml-budget@example.org"

    def test_post_create_inputs_prompts_with_cost_center_defaults(self):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {
                        "enforce_budget": ["USESETVALUE", "", "true"],
                        "budget_email": ["USESETVALUE", "", "ops@example.com"],
                        "budget_amount": ["USESETVALUE", "", "200"],
                        "global_budget_amount": ["USESETVALUE", "", "1000"],
                        "allowed_budget_users": ["USESETVALUE", "", "ubuntu"],
                        "cost_center_name": ["PROMPTUSER", "", ""],
                        "cost_center_monthly_cap_usd": ["PROMPTUSER", "", ""],
                        "cost_center_allowed_users": ["USESETVALUE", "", "ubuntu"],
                        "heartbeat_email": ["USESETVALUE", "", "ops@example.com"],
                        "heartbeat_schedule": ["USESETVALUE", "", "rate(6 hours)"],
                        "heartbeat_scheduler_role_arn": [
                            "USESETVALUE",
                            "",
                            "arn:aws:iam::123456789012:role/heartbeat",
                        ],
                    },
                    "template_defaults": {},
                }
            }
        )
        prompts = []

        def accept_default(label, *, default=None):
            prompts.append((label, default))
            return default

        with patch(
            "daylily_ec.workflow.create_cluster.typer.prompt",
            side_effect=accept_default,
        ):
            values = _resolve_post_create_inputs(
                cfg,
                cluster_name="example-cluster",
                non_interactive=False,
                disable_budget_enforcement=False,
                budget_email_default="operator@example.invalid",
                allowed_budget_users_default="ubuntu",
                slurm_accounting="on",
            )

        assert prompts == [
            ("Cost center name", "example-cluster-ccenter"),
            ("Cost center monthly cap (USD)", "500"),
        ]
        assert values.cost_center_name == "example-cluster-ccenter"
        assert values.cost_center_monthly_cap_usd == "500"

    def test_build_connection_command_uses_ssm_helper(self):
        cmd = _build_connection_command(
            "example-cluster",
            region="us-west-2",
            profile="daylily",
        )
        assert (
            cmd
            == "daylily-ssh-into-headnode --profile daylily --region us-west-2 --cluster example-cluster"
        )

    def test_reads_exact_headnode_root_volume_from_template(self, tmp_path):
        template = tmp_path / "cluster.yaml"
        template.write_text(
            """
HeadNode:
  LocalStorage:
    RootVolume:
      Size: 421
      VolumeType: gp3
""".lstrip(),
            encoding="utf-8",
        )

        assert _read_headnode_root_volume_spec(str(template)) == ("gp3", 421)

    def test_is_valid_fsx_size(self):
        for size in ("1200", "2400", "4800", "7200", "9600", "12000", "14400"):
            assert _is_valid_fsx_size(size) is True
        for size in ("3600", "6000", "1250", "abc", "0"):
            assert _is_valid_fsx_size(size) is False

    def test_resolve_fsx_size_non_interactive_requires_explicit_value(self):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"fsx_fs_size": ["PROMPTUSER", "4800", ""]},
                    "template_defaults": {},
                }
            }
        )

        with pytest.raises(
            ValueError,
            match="Non-interactive cluster creation requires an explicit fsx_fs_size",
        ):
            _resolve_fsx_size(cfg, non_interactive=True)

    def test_resolve_fsx_size_non_interactive_uses_explicit_value(self):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"fsx_fs_size": ["USESETVALUE", "", "9600"]},
                    "template_defaults": {},
                }
            }
        )

        assert _resolve_fsx_size(cfg, non_interactive=True) == "9600"

    @pytest.mark.parametrize("default_value", ["3600", "6000", "1250"])
    def test_resolve_fsx_size_rejects_invalid_default(self, default_value):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"fsx_fs_size": ["PROMPTUSER", default_value, ""]},
                    "template_defaults": {},
                }
            }
        )

        with patch("daylily_ec.workflow.create_cluster.typer.echo"):
            with pytest.raises(ValueError, match=rf"Invalid FSx size '{default_value}'"):
                _resolve_fsx_size(cfg, non_interactive=True)

    def test_resolve_fsx_size_prompts_with_menu(self):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"fsx_fs_size": ["PROMPTUSER", "", ""]},
                    "template_defaults": {},
                }
            }
        )

        with (
            patch(
                "daylily_ec.workflow.create_cluster.typer.prompt", return_value="2"
            ) as mock_prompt,
            patch("daylily_ec.workflow.create_cluster.typer.echo") as mock_echo,
        ):
            assert _resolve_fsx_size(cfg, non_interactive=False) == "2400"

        assert [call.args[0] for call in mock_echo.call_args_list] == [
            "Choose FSx Lustre file system size (GiB).",
            "Smallest allowed sizes:",
            "  [1] 1200",
            "  [2] 2400",
            "  [3] 4800",
            "  [4] 7200",
            "  [5] 9600",
            "  [6] 12000",
            "  [7] 14400",
        ]
        mock_prompt.assert_called_once()
        assert mock_prompt.call_args.kwargs["default"] == "4800"

    def test_resolve_fsx_size_accepts_explicit_valid_size(self):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"fsx_fs_size": ["PROMPTUSER", "", ""]},
                    "template_defaults": {},
                }
            }
        )

        with (
            patch(
                "daylily_ec.workflow.create_cluster.typer.prompt", return_value="9600"
            ) as mock_prompt,
            patch("daylily_ec.workflow.create_cluster.typer.echo"),
        ):
            assert _resolve_fsx_size(cfg, non_interactive=False) == "9600"

        mock_prompt.assert_called_once()

    @pytest.mark.parametrize("deployment_type", ["SCRATCH_2", "PERSISTENT_2"])
    def test_resolve_fsx_deployment_type_non_interactive_accepts_explicit_value(
        self,
        deployment_type,
    ):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {
                        "fsx_deployment_type": [
                            "USESETVALUE",
                            "",
                            deployment_type,
                        ]
                    }
                }
            }
        )

        assert _resolve_fsx_deployment_type(cfg, non_interactive=True) == deployment_type

    def test_resolve_fsx_deployment_type_interactive_prompts(self):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"fsx_deployment_type": ["PROMPTUSER", "PERSISTENT_2", ""]}
                }
            }
        )

        with (
            patch(
                "daylily_ec.workflow.create_cluster.typer.prompt", return_value="1"
            ) as mock_prompt,
            patch("daylily_ec.workflow.create_cluster.typer.echo") as mock_echo,
        ):
            assert _resolve_fsx_deployment_type(cfg, non_interactive=False) == "SCRATCH_2"

        assert mock_prompt.call_count == 1
        assert mock_prompt.call_args.kwargs["default"] == "2"
        assert [call.args[0] for call in mock_echo.call_args_list] == [
            "Choose FSx for Lustre deployment type.",
            "  [1] SCRATCH_2",
            "  [2] PERSISTENT_2",
        ]

    def test_resolve_fsx_deployment_type_non_interactive_rejects_missing_value(self):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"fsx_deployment_type": ["PROMPTUSER", "PERSISTENT_2", ""]}
                }
            }
        )

        with pytest.raises(
            ValueError,
            match=("Non-interactive cluster creation requires an explicit fsx_deployment_type"),
        ):
            _resolve_fsx_deployment_type(cfg, non_interactive=True)

    def test_resolve_persistent2_throughput_interactive_prompts(self):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"fsx_throughput_mbps_per_tib": ["PROMPTUSER", "1000", ""]}
                }
            }
        )

        with (
            patch(
                "daylily_ec.workflow.create_cluster.typer.prompt", return_value="4"
            ) as mock_prompt,
            patch("daylily_ec.workflow.create_cluster.typer.echo"),
        ):
            assert (
                _resolve_fsx_persistent2_throughput(
                    cfg,
                    non_interactive=False,
                )
                == "1000"
            )

        assert mock_prompt.call_args.kwargs["default"] == "4"

    def test_resolve_persistent2_throughput_non_interactive_rejects_missing_value(
        self,
    ):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"fsx_throughput_mbps_per_tib": ["PROMPTUSER", "1000", ""]}
                }
            }
        )

        with pytest.raises(
            ValueError,
            match=(
                "Non-interactive cluster creation requires an explicit fsx_throughput_mbps_per_tib"
            ),
        ):
            _resolve_fsx_persistent2_throughput(
                cfg,
                non_interactive=True,
            )

    def test_resolve_persistent2_config_uses_explicit_selection(self):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {
                        "fsx_throughput_mbps_per_tib": [
                            "USESETVALUE",
                            "",
                            "500",
                        ],
                        "fsx_lustre_version": ["USESETVALUE", "", "2.15"],
                        "fsx_metadata_mode": ["USESETVALUE", "", "UNSPECIFIED"],
                        "fsx_encryption_mode": [
                            "USESETVALUE",
                            "",
                            "AWS_MANAGED_FSX",
                        ],
                        "fsx_owner": ["USESETVALUE", "", "PARALLELCLUSTER"],
                        "fsx_lifecycle": ["USESETVALUE", "", "CLUSTER_BOUND"],
                        "sweep_protection_tag": [
                            "USESETVALUE",
                            "",
                            "dyec-preserve=true",
                        ],
                    }
                }
            }
        )

        resolved = _resolve_persistent2_config(
            cfg,
            deployment_type="PERSISTENT_2",
            fsx_size="9600",
            non_interactive=True,
        )

        assert resolved is not None
        assert resolved["fsx_deployment_type"] == "PERSISTENT_2"
        assert resolved["fsx_fs_size"] == "9600"
        assert resolved["fsx_throughput_mbps_per_tib"] == "500"

    def test_resolve_scratch_config_does_not_require_throughput(self):
        cfg = ConfigFile.model_validate({"ephemeral_cluster": {"config": {}}})

        assert (
            _resolve_persistent2_config(
                cfg,
                deployment_type="SCRATCH_2",
                fsx_size="2400",
                non_interactive=True,
            )
            is None
        )

    def test_valid_headnode_instance_types_are_ordered_smallest_to_largest(self):
        assert _is_valid_headnode_instance_type("r7i.2xlarge") is True
        assert _is_valid_headnode_instance_type("r7i.16xlarge") is True
        assert _is_valid_headnode_instance_type("m5.xlarge") is False

    def test_resolve_headnode_instance_type_uses_approved_configured_value(self):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"headnode_instance_type": ["USESETVALUE", "", "r7i.8xlarge"]},
                    "template_defaults": {},
                }
            }
        )

        assert _resolve_headnode_instance_type(cfg, non_interactive=True) == "r7i.8xlarge"

    def test_resolve_headnode_instance_type_rejects_unapproved_value(self):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"headnode_instance_type": ["USESETVALUE", "", "m5.xlarge"]},
                    "template_defaults": {},
                }
            }
        )

        with pytest.raises(ValueError, match="approved headnode instance types"):
            _resolve_headnode_instance_type(cfg, non_interactive=True)

    def test_resolve_headnode_instance_type_prompts_with_approved_menu(self):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"headnode_instance_type": ["PROMPTUSER", "r7i.2xlarge", ""]},
                    "template_defaults": {},
                }
            }
        )

        with (
            patch(
                "daylily_ec.workflow.create_cluster.typer.prompt",
                return_value="3",
            ) as mock_prompt,
            patch("daylily_ec.workflow.create_cluster.typer.echo") as mock_echo,
        ):
            assert _resolve_headnode_instance_type(cfg, non_interactive=False) == "r7i.8xlarge"

        assert [call.args[0] for call in mock_echo.call_args_list] == [
            "Choose headnode instance type (approved types, smallest to largest).",
            "  [1] r7i.2xlarge (default)",
            "  [2] r7i.4xlarge",
            "  [3] r7i.8xlarge",
            "  [4] r7i.16xlarge",
        ]
        mock_prompt.assert_called_once()


class TestClusterNameValidation:
    def test_default_cluster_name_uses_user_environment(self, monkeypatch):
        monkeypatch.setenv("USER", "jmajor")

        assert _default_cluster_name() == "jmajor-clu"

    def test_resolve_cluster_name_prompts_with_user_default(self, monkeypatch):
        monkeypatch.setenv("USER", "jmajor")
        cfg = ConfigFile.model_validate(
            {"ephemeral_cluster": {"config": {}, "template_defaults": {}}}
        )

        def accept_default(_label, *, default=None):
            return default

        with patch(
            "daylily_ec.workflow.create_cluster.typer.prompt",
            side_effect=accept_default,
        ) as mock_prompt:
            assert _resolve_cluster_name(cfg, non_interactive=False) == "jmajor-clu"

        mock_prompt.assert_called_once_with("Cluster name", default="jmajor-clu")

    def test_source_and_packaged_templates_defer_cluster_name_to_user_environment(self):
        root = Path(__file__).resolve().parent.parent
        template_paths = (
            root / "config" / "daylily_ephemeral_cluster_template.yaml",
            root
            / "daylily_ec"
            / "resources"
            / "payload"
            / "config"
            / "daylily_ephemeral_cluster_template.yaml",
        )

        for path in template_paths:
            config = yaml.safe_load(path.read_text(encoding="utf-8"))
            assert config["ephemeral_cluster"]["config"]["cluster_name"] == [
                "PROMPTUSER",
                "",
                "",
            ]

    @pytest.mark.parametrize(
        "cluster_name",
        [
            "frz-260509",
            "cluster1",
            "a2345",
            "a-1-b",
            "splitdra-ref-260526",
            "sent-hg003-5x-0712",
        ],
    )
    def test_cluster_names_allow_numbers_after_first_character(self, cluster_name):
        assert _validate_cluster_name(cluster_name) == cluster_name

    @pytest.mark.parametrize(
        ("cluster_name", "message"),
        [
            ("260509-frz", "start with a lowercase letter"),
            ("frz_260509", "contain only lowercase letters, digits, and hyphens"),
            ("sent-liscC", "lowercase"),
            ("A2345", "lowercase"),
            ("frz", "5-20 characters"),
            ("a" * 21, "5-20 characters"),
        ],
    )
    def test_invalid_cluster_names_fail_with_actionable_rules(self, cluster_name, message):
        with pytest.raises(ValueError, match=message):
            _validate_cluster_name(cluster_name)

    def test_resolve_cluster_name_rejects_invalid_config_before_aws(self):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"cluster_name": ["USESETVALUE", "", "260509-frz"]},
                    "template_defaults": {},
                }
            }
        )

        with pytest.raises(ValueError, match="start with a lowercase letter"):
            _resolve_cluster_name(cfg, non_interactive=True)

    def test_resolve_cluster_name_reprompts_until_name_is_compliant(self):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"cluster_name": ["PROMPTUSER", "example-cluster", ""]},
                    "template_defaults": {},
                }
            }
        )

        with (
            patch(
                "daylily_ec.workflow.create_cluster.typer.prompt",
                side_effect=["sent-liscC", "a" * 21, "sent-liscc"],
            ) as mock_prompt,
            patch("daylily_ec.workflow.create_cluster.typer.echo") as mock_echo,
        ):
            assert _resolve_cluster_name(cfg, non_interactive=False) == "sent-liscc"

        assert mock_prompt.call_count == 3
        errors = [str(call.args[0]) for call in mock_echo.call_args_list]
        assert any("lowercase" in error for error in errors)
        assert any("5-20 characters" in error for error in errors)

    def test_resolve_cluster_name_reprompts_for_invalid_configured_value(self):
        cfg = ConfigFile.model_validate(
            {
                "ephemeral_cluster": {
                    "config": {"cluster_name": ["USESETVALUE", "", "sent-liscC"]},
                    "template_defaults": {},
                }
            }
        )

        with (
            patch(
                "daylily_ec.workflow.create_cluster.typer.prompt",
                return_value="sent-liscc",
            ) as mock_prompt,
            patch("daylily_ec.workflow.create_cluster.typer.echo") as mock_echo,
        ):
            assert _resolve_cluster_name(cfg, non_interactive=False) == "sent-liscc"

        mock_prompt.assert_called_once()
        assert any("lowercase" in str(call.args[0]) for call in mock_echo.call_args_list)

    @patch("daylily_ec.aws.context.AWSContext.build")
    def test_create_workflow_rejects_invalid_cluster_name_before_aws(
        self, mock_build, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        config_path = tmp_path / "invalid_cluster.yaml"
        config_path.write_text(
            "\n".join(
                [
                    "ephemeral_cluster:",
                    "  config:",
                    "    cluster_name: [USESETVALUE, '', 260509-frz]",
                    "  template_defaults: {}",
                ]
            ),
            encoding="utf-8",
        )

        from daylily_ec.workflow.create_cluster import run_create_workflow

        rc = run_create_workflow(
            "us-west-2b",
            profile="test",
            config_path=str(config_path),
            non_interactive=True,
        )

        assert rc == EXIT_VALIDATION_FAILURE
        mock_build.assert_not_called()

    @patch("daylily_ec.aws.context.AWSContext.build")
    def test_preflight_rejects_too_long_cluster_name_before_aws(
        self, mock_build, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        config_path = tmp_path / "too_long_cluster.yaml"
        config_path.write_text(
            "\n".join(
                [
                    "ephemeral_cluster:",
                    "  config:",
                    f"    cluster_name: [USESETVALUE, '', {'a' * 61}]",
                    "  template_defaults: {}",
                ]
            ),
            encoding="utf-8",
        )

        from daylily_ec.workflow.create_cluster import run_preflight_only

        rc = run_preflight_only(
            "us-west-2b",
            profile="test",
            config_path=str(config_path),
            non_interactive=True,
        )

        assert rc == EXIT_VALIDATION_FAILURE
        mock_build.assert_not_called()


# ── Module exports ──────────────────────────────────────────────────────


class TestWorkflowExports:
    def test_exports(self):
        import daylily_ec.workflow as wf

        assert hasattr(wf, "run_create_workflow")
        assert hasattr(wf, "run_preflight_only")
        assert hasattr(wf, "run_preflight")
        assert hasattr(wf, "should_abort")
        assert hasattr(wf, "exit_code_for")
        assert hasattr(wf, "EXIT_SUCCESS")
        assert hasattr(wf, "EXIT_VALIDATION_FAILURE")
        assert hasattr(wf, "EXIT_AWS_FAILURE")
        assert hasattr(wf, "EXIT_DRIFT")
        assert hasattr(wf, "EXIT_TOOLCHAIN")


# ── run_preflight_only — AWS context failure ────────────────────────────


class TestRunPreflightOnly:
    @patch("daylily_ec.aws.context.AWSContext.build")
    def test_aws_context_failure(self, mock_build, tmp_path, monkeypatch):
        """AWS context build failure returns EXIT_AWS_FAILURE."""
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        monkeypatch.setenv("AWS_PROFILE", "test")
        mock_build.side_effect = RuntimeError("no creds")

        from daylily_ec.workflow.create_cluster import run_preflight_only

        config_path = tmp_path / "explicit-fsx.yaml"
        config_path.write_text(
            "\n".join(
                [
                    "ephemeral_cluster:",
                    "  config:",
                    "    cluster_name: [USESETVALUE, '', test-cluster]",
                    "    fsx_deployment_type: [USESETVALUE, '', SCRATCH_2]",
                    "    fsx_fs_size: [USESETVALUE, '', '2400']",
                    "  template_defaults: {}",
                ]
            ),
            encoding="utf-8",
        )

        rc = run_preflight_only(
            "us-west-2b",
            profile="test",
            config_path=str(config_path),
            non_interactive=True,
        )
        assert rc == EXIT_AWS_FAILURE


# ── run_create_workflow — AWS context failure ───────────────────────────


class TestRunCreateWorkflow:
    def test_regional_cluster_cap_defaults_to_four(self):
        assert validate_regional_cluster_cap_options(None) == DEFAULT_REGIONAL_CLUSTER_CAP == 4

    @pytest.mark.parametrize("invalid_cap", [0, -1])
    def test_regional_cluster_cap_rejects_values_below_one(self, invalid_cap):
        with pytest.raises(ValueError, match="at least 1"):
            validate_regional_cluster_cap_options(invalid_cap)

    @pytest.mark.parametrize(
        ("increase_ack", "risk_ack", "missing_flag"),
        [
            (False, False, "--acknowledge-regional-cap-increase"),
            (True, False, "--acknowledge-regional-cap-risk"),
            (False, True, "--acknowledge-regional-cap-increase"),
        ],
    )
    def test_regional_cluster_cap_increase_requires_both_acknowledgements(
        self,
        increase_ack,
        risk_ack,
        missing_flag,
    ):
        with pytest.raises(ValueError, match="ceiling is4"):
            validate_regional_cluster_cap_options(
                6,
                acknowledge_regional_cap_increase=increase_ack,
                acknowledge_regional_cap_risk=risk_ack,
            )

    def test_regional_cluster_cap_rejects_misleading_acknowledgements(self):
        with pytest.raises(ValueError, match="valid only with an explicit"):
            validate_regional_cluster_cap_options(
                4,
                acknowledge_regional_cap_increase=True,
                acknowledge_regional_cap_risk=True,
            )

    def test_regional_cluster_cap_counts_every_status_except_exact_delete_complete(self):
        decision = evaluate_regional_cluster_cap(
            cluster_name="requested-cluster",
            effective_cap=5,
            records=[
                {"clusterName": "deleted-cluster", "clusterStatus": "DELETE_COMPLETE"},
                {"clusterName": "lowercase-delete", "clusterStatus": "delete_complete"},
                {"clusterName": "failed-cluster", "clusterStatus": "CREATE_FAILED"},
            ],
        )

        assert decision.current_count == 2
        assert decision.projected_count == 3
        assert decision.counted_records == (
            ("lowercase-delete", "delete_complete"),
            ("failed-cluster", "CREATE_FAILED"),
        )

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"global_spot_max_cost": 10.01},
            {"spot_cost_limit_pct": 0.99},
            {"spot_cost_limit_pct": 2.21},
            {"write_spot_pricing_warn_threshold": 0},
        ],
    )
    @patch("daylily_ec.aws.context.AWSContext.build")
    def test_spot_pricing_validation_failure_before_aws(
        self,
        mock_build,
        kwargs,
        tmp_path,
        monkeypatch,
    ):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

        from daylily_ec.workflow.create_cluster import run_create_workflow

        rc = run_create_workflow(
            "us-west-2b",
            profile="test",
            non_interactive=True,
            **kwargs,
        )

        assert rc == EXIT_VALIDATION_FAILURE
        mock_build.assert_not_called()

    @patch("daylily_ec.aws.context.AWSContext.build")
    def test_regional_cap_override_validation_runs_before_aws(
        self, mock_build, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

        rc = create_cluster_module.run_create_workflow(
            "us-west-2b",
            profile="test",
            non_interactive=True,
            regional_cluster_cap=6,
            acknowledge_regional_cap_increase=True,
        )

        assert rc == EXIT_VALIDATION_FAILURE
        mock_build.assert_not_called()

    @patch("daylily_ec.aws.context.AWSContext.build")
    def test_aws_context_failure(self, mock_build, tmp_path, monkeypatch):
        """AWS context build failure returns EXIT_AWS_FAILURE."""
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        monkeypatch.setenv("AWS_PROFILE", "test")
        mock_build.side_effect = RuntimeError("no creds")

        from daylily_ec.workflow.create_cluster import run_create_workflow

        config_path = tmp_path / "explicit-fsx.yaml"
        config_path.write_text(
            "\n".join(
                [
                    "ephemeral_cluster:",
                    "  config:",
                    "    cluster_name: [USESETVALUE, '', test-cluster]",
                    "    fsx_deployment_type: [USESETVALUE, '', SCRATCH_2]",
                    "    fsx_fs_size: [USESETVALUE, '', '2400']",
                    "  template_defaults: {}",
                ]
            ),
            encoding="utf-8",
        )

        rc = run_create_workflow(
            "us-west-2b",
            profile="test",
            config_path=str(config_path),
            non_interactive=True,
            slurm_accounting="off",
        )
        assert rc == EXIT_AWS_FAILURE

    def test_fourth_projected_cluster_is_allowed(self, tmp_path, monkeypatch):
        clusters = [
            {"clusterName": f"cluster-{index}", "clusterStatus": "CREATE_COMPLETE"}
            for index in range(3)
        ]

        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
            regional_clusters=clusters,
        )

        assert records["rc"] == EXIT_SUCCESS
        assert records["baseline_stack_calls"] == 1
        assert records["regional_cluster_list_calls"] == [
            ("us-west-2", {"profile": "daylily", "executable": "pcluster"})
        ]

    def test_fifth_projected_cluster_is_blocked_before_mutations(self, tmp_path, monkeypatch):
        clusters = [
            {"clusterName": f"cluster-{index}", "clusterStatus": "CREATE_COMPLETE"}
            for index in range(4)
        ]

        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
            regional_clusters=clusters,
        )

        assert records["rc"] == EXIT_VALIDATION_FAILURE
        assert records["baseline_stack_calls"] == 0
        assert "cluster_budget_kwargs" not in records
        assert ("phase", "PREFLIGHT") not in records["events"]
        assert "cluster-0=CREATE_COMPLETE" in records["failures"][0]
        assert "projected=5, cap=4" in records["failures"][0]

    def test_same_existing_cluster_name_does_not_increase_projection(self, tmp_path, monkeypatch):
        clusters = [
            {"clusterName": "example-cluster", "clusterStatus": "CREATE_COMPLETE"},
            {"clusterName": "cluster-one", "clusterStatus": "CREATE_COMPLETE"},
            {"clusterName": "cluster-two", "clusterStatus": "UPDATE_IN_PROGRESS"},
            {"clusterName": "cluster-three", "clusterStatus": "CREATE_FAILED"},
        ]

        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
            regional_clusters=clusters,
        )

        assert records["rc"] == EXIT_SUCCESS
        cap_details = [value for key, value in records["details"] if key == "Regional cluster cap"]
        assert cap_details == ["current=4, projected=4, cap=4"]

    def test_regional_cluster_list_failure_fails_closed_before_mutations(
        self, tmp_path, monkeypatch
    ):
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
            regional_cluster_list_result=SimpleNamespace(
                success=False,
                returncode=2,
                message="pcluster list-clusters failed with exit code 2",
            ),
        )

        assert records["rc"] == EXIT_AWS_FAILURE
        assert records["baseline_stack_calls"] == 0
        assert "cluster_budget_kwargs" not in records
        assert "failed closed" in records["failures"][0]

    def test_malformed_regional_cluster_inventory_fails_closed_before_mutations(
        self, tmp_path, monkeypatch
    ):
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
            regional_cluster_list_result=SimpleNamespace(
                success=True,
                returncode=0,
                message="",
                json_body={"clusters": "not-a-list"},
            ),
        )

        assert records["rc"] == EXIT_AWS_FAILURE
        assert records["baseline_stack_calls"] == 0
        assert "cluster_budget_kwargs" not in records
        assert "does not contain a clusters list" in records["failures"][0]

    def test_cap_above_four_is_blocked_even_with_both_acknowledgements(self, tmp_path, monkeypatch):
        clusters = [
            {"clusterName": f"cluster-{index}", "clusterStatus": "CREATE_COMPLETE"}
            for index in range(5)
        ]

        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
            regional_clusters=clusters,
            run_kwargs={
                "regional_cluster_cap": 6,
                "acknowledge_regional_cap_increase": True,
                "acknowledge_regional_cap_risk": True,
            },
        )

        assert records["rc"] == EXIT_VALIDATION_FAILURE
        cap_details = [value for key, value in records["details"] if key == "Regional cluster cap"]
        assert cap_details == []

    def test_collects_budget_and_heartbeat_inputs_before_dry_run(self, tmp_path, monkeypatch):
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=True,
            head_node_ip="54.1.2.3",
            say_available=False,
            config_overrides={
                "sequencing_data_s3_uri": ["PROMPTUSER", "", ""],
                "cost_center_name": ["PROMPTUSER", "project-a", ""],
                "cost_center_monthly_cap_usd": ["PROMPTUSER", "200", ""],
                "cost_center_allowed_users": ["PROMPTUSER", "ubuntu", ""],
            },
        )

        assert records["rc"] == EXIT_SUCCESS
        assert records["prompt_labels"] == [
            "Budget email",
            "Budget amount",
            "Global budget amount",
            "Allowed budget users",
            "Cost center name",
            "Cost center monthly cap (USD)",
            "Cost center allowed users (comma-separated)",
            "Heartbeat email",
            "Heartbeat schedule",
            "Heartbeat scheduler role ARN (leave blank to skip)",
            "Sequencing data input S3 URI",
        ]

        dry_run_phase_index = records["events"].index(("phase", "DRY-RUN VALIDATION"))
        create_phase_index = records["events"].index(("phase", "CREATE CLUSTER"))
        budget_index = records["events"].index(("ensure_cluster_budget", None))
        cost_center_index = records["events"].index(("ensure_active_cost_center", "bjuice"))
        resolve_role_index = records["events"].index(("resolve_scheduler_role", None))
        prompt_indices = [
            idx for idx, event in enumerate(records["events"]) if event[0] == "prompt"
        ]

        assert prompt_indices
        assert max(prompt_indices) < dry_run_phase_index
        assert budget_index < dry_run_phase_index
        assert cost_center_index < dry_run_phase_index
        assert create_phase_index < resolve_role_index
        assert records["global_budget_kwargs"]["email"] == "johnm@staff.example.invalid"
        assert records["global_budget_kwargs"]["amount"] == "200"
        assert records["global_budget_kwargs"]["allowed_users"] == "root"
        assert records["cluster_budget_kwargs"]["email"] == "johnm@staff.example.invalid"
        assert records["cluster_budget_kwargs"]["cluster_name"] == "example-cluster"
        assert records["cost_center_kwargs"]["name"] == "bjuice"
        assert records["cost_center_kwargs"]["monthly_cap_usd"] == "200"
        assert records["cost_center_kwargs"]["allowed_users"] == ("ubuntu",)
        assert records["cost_center_kwargs"]["owner_emails"] == ("johnm@staff.example.invalid",)
        assert records["cost_center_kwargs"]["notes"] == ""
        assert records["heartbeat_kwargs"]["email"] == "johnm@staff.example.invalid"
        assert records["heartbeat_kwargs"]["schedule_expression"] == "rate(60 minutes)"
        assert "budget_project" not in records["next_run_values"]
        assert records["next_run_values"]["enforce_budget"] == "true"
        assert records["next_run_values"]["budget_email"] == "johnm@staff.example.invalid"
        assert records["next_run_values"]["heartbeat_email"] == "johnm@staff.example.invalid"
        assert records["next_run_values"]["heartbeat_schedule"] == "rate(60 minutes)"
        assert records["next_run_values"]["heartbeat_scheduler_role_arn"] == ""
        assert records["resolve_scheduler_role_kwargs"]["preconfigured"] == ""
        assert records["next_run_values"]["dyec_deploy_key_secret_arn"].endswith(
            ":secret:dayec/dyec-key"
        )
        assert records["next_run_values"]["dyec_deploy_key_policy_arn"].endswith(
            ":policy/DayECHeadnodeDYECClone"
        )
        assert records["next_run_values"]["dayoa_deploy_key_secret_arn"].endswith(
            ":secret:dayec/dayoa-key"
        )
        assert records["next_run_values"]["dayoa_deploy_key_policy_arn"].endswith(
            ":policy/DayECHeadnodeDayOAClone"
        )
        assert records["configure_headnode_kwargs"]["dayoa_deploy_key_region"] == "us-west-2"
        assert records["configure_headnode_kwargs"]["dyec_deploy_key_region"] == "us-west-2"
        assert records["configure_headnode_kwargs"]["dyec_deploy_key_secret_arn"].endswith(
            ":secret:dayec/dyec-key"
        )
        assert records["configure_headnode_kwargs"]["dayoa_deploy_key_secret_arn"].endswith(
            ":secret:dayec/dayoa-key"
        )

    def test_noninteractive_create_uses_budget_email_as_cost_center_owner(
        self, tmp_path, monkeypatch
    ):
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
            config_overrides={
                "budget_email": ["USESETVALUE", "", "owner@example.org"],
                "cost_center_name": ["USESETVALUE", "", "p-19012-ccenter"],
            },
        )

        assert records["rc"] == EXIT_SUCCESS
        assert records["prompt_labels"] == []
        assert records["cost_center_kwargs"]["owner_emails"] == ("owner@example.org",)

    def test_collects_every_prompt_before_baseline_provisioning(self, tmp_path, monkeypatch):
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=True,
            head_node_ip="54.1.2.3",
            say_available=False,
            policy_candidates=["arn:policy:existing-a", "arn:policy:existing-b"],
            config_overrides={
                "enable_detailed_monitoring": ["PROMPTUSER", "false", ""],
                "delete_local_root": ["PROMPTUSER", "true", ""],
                "spot_instance_allocation_strategy": [
                    "PROMPTUSER",
                    "price-capacity-optimized",
                    "",
                ],
            },
        )

        assert records["rc"] == EXIT_SUCCESS
        assert {
            "Enable detailed monitoring",
            "Delete local root",
            "Spot allocation strategy",
        }.issubset(records["prompt_labels"])
        assert records["prompt_labels"].count("Enter selection number") == 1
        first_provisioning_index = records["events"].index(("ensure_pcluster_env_stack", None))
        prompt_indices = [
            index for index, event in enumerate(records["events"]) if event[0] == "prompt"
        ]
        assert prompt_indices
        assert max(prompt_indices) < first_provisioning_index
        assert ("Subnets", "pub=subnet-pub  priv=subnet-priv") in records["details"]
        assert ("Policy", "arn:policy:existing-a") in records["details"]
        assert records["render_substitutions"]["REGSUB_DETAILED_MONITORING"] == "false"
        assert records["render_substitutions"]["REGSUB_DELETE_LOCAL_ROOT"] == "true"
        assert (
            records["render_substitutions"]["REGSUB_ALLOCATION_STRATEGY"]
            == "price-capacity-optimized"
        )

    def test_create_output_never_prints_deploy_key_secret_arns(self, tmp_path, monkeypatch):
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
        )

        assert records["rc"] == EXIT_SUCCESS
        assert ("DYEC deploy-key secret", "validated") in records["details"]
        assert ("DayOA deploy-key secret", "validated") in records["details"]

        user_facing_output = repr(
            {
                "details": records["details"],
                "echoes": records["echoes"],
                "warnings": records["warnings"],
                "failures": records["failures"],
                "success_panel": records["success_panel"],
            }
        )
        for secret_arn in (
            "arn:aws:secretsmanager:us-west-2:123456789012:secret:dayec/dyec-key",
            "arn:aws:secretsmanager:us-west-2:123456789012:secret:dayec/dayoa-key",
        ):
            assert secret_arn not in user_facing_output

    def test_budget_project_override_is_rejected(self, tmp_path, monkeypatch):
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
            run_kwargs={
                "budget_project": "project-alpha",
                "disable_budget_enforcement": True,
            },
        )

        assert records["rc"] == EXIT_VALIDATION_FAILURE

    def test_disable_budget_enforcement_renders_skip_without_budget_project(
        self, tmp_path, monkeypatch
    ):
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
            run_kwargs={
                "disable_budget_enforcement": True,
            },
        )

        assert records["rc"] == EXIT_SUCCESS
        assert records["cluster_budget_kwargs"]["cluster_name"] == "example-cluster"
        substitutions = records["render_substitutions"]
        assert substitutions["REGSUB_PROJECT"] == "example-cluster"
        assert substitutions["REGSUB_ENFORCE_BUDGET"] == '"skip"'
        assert "budget_project" not in records["next_run_values"]
        assert records["next_run_values"]["enforce_budget"] == "skip"

    def test_spot_warn_threshold_renders_as_custom_action_string_arg(self, tmp_path, monkeypatch):
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
        )

        assert records["rc"] == EXIT_SUCCESS
        substitutions = records["render_substitutions"]
        assert substitutions["REGSUB_SPOT_PRICE_WARN_THRESHOLD"] == '"8.00"'
        table_path = (
            records["config_dir"]
            / f"{records['render_cluster_name']}-{records['render_run_id']}.md"
        )
        table_text = table_path.read_text(encoding="utf-8")
        assert "| Max Bid $/vCPU-hr |" in table_text
        assert "| i128 | 0 | 1 | 0.0000 | 0.0000 | 1.0000 | 0.0094 |" in table_text
        assert any(str(table_path) in info for info in records["infos"])

    def test_broad_max_counts_populate_rendered_subtype_counts(self, tmp_path, monkeypatch):
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
            config_overrides={
                "max_count_8I": ["USESETVALUE", "1", "16"],
                "max_count_96I_NVME": ["USESETVALUE", "1", "16"],
                "max_count_128I": ["USESETVALUE", "1", "16"],
                "max_count_192I": ["USESETVALUE", "1", "16"],
                "max_count_384I": ["USESETVALUE", "1", "16"],
                "max_count_128I_C": ["USESETVALUE", "1", ""],
                "max_count_128I_M": ["USESETVALUE", "1", ""],
                "max_count_128I_R": ["USESETVALUE", "1", ""],
                "max_count_128I_NVME": ["USESETVALUE", "1", ""],
                "max_count_192I_C": ["USESETVALUE", "1", ""],
                "max_count_192I_M": ["USESETVALUE", "1", ""],
                "max_count_192I_R": ["USESETVALUE", "1", ""],
                "max_count_192I_NVME_C": ["USESETVALUE", "1", ""],
                "max_count_192I_NVME_M": ["USESETVALUE", "1", ""],
                "max_count_192I_NVME_R": ["USESETVALUE", "1", ""],
                "max_count_192I_HUGENVME": ["USESETVALUE", "1", ""],
                "max_count_384I_NVME_C": ["USESETVALUE", "1", ""],
                "max_count_384I_NVME_M": ["USESETVALUE", "1", ""],
                "max_count_384I_NVME_R": ["USESETVALUE", "1", ""],
            },
        )

        assert records["rc"] == EXIT_SUCCESS
        substitutions = records["render_substitutions"]
        for key in [
            "REGSUB_MAX_COUNT_8I",
            "REGSUB_MAX_COUNT_96I_NVME",
            "REGSUB_MAX_COUNT_128I",
            "REGSUB_MAX_COUNT_192I",
            "REGSUB_MAX_COUNT_384I",
            "REGSUB_MAX_COUNT_128I_C",
            "REGSUB_MAX_COUNT_128I_M",
            "REGSUB_MAX_COUNT_128I_R",
            "REGSUB_MAX_COUNT_128I_NVME",
            "REGSUB_MAX_COUNT_192I_C",
            "REGSUB_MAX_COUNT_192I_M",
            "REGSUB_MAX_COUNT_192I_R",
            "REGSUB_MAX_COUNT_192I_NVME_C",
            "REGSUB_MAX_COUNT_192I_NVME_M",
            "REGSUB_MAX_COUNT_192I_NVME_R",
            "REGSUB_MAX_COUNT_192I_HUGENVME",
            "REGSUB_MAX_COUNT_384I_NVME_C",
            "REGSUB_MAX_COUNT_384I_NVME_M",
            "REGSUB_MAX_COUNT_384I_NVME_R",
        ]:
            assert substitutions[key] == "16"

        next_run_values = records["next_run_values"]
        for key in [
            "max_count_8I",
            "max_count_96I_NVME",
            "max_count_128I",
            "max_count_192I",
            "max_count_384I",
            "max_count_128I_C",
            "max_count_128I_M",
            "max_count_128I_R",
            "max_count_128I_NVME",
            "max_count_192I_C",
            "max_count_192I_M",
            "max_count_192I_R",
            "max_count_192I_NVME_C",
            "max_count_192I_NVME_M",
            "max_count_192I_NVME_R",
            "max_count_192I_HUGENVME",
            "max_count_384I_NVME_C",
            "max_count_384I_NVME_M",
            "max_count_384I_NVME_R",
        ]:
            assert next_run_values[key] == "16"

    def test_stale_subtype_max_count_cannot_override_broad_user_count(self, tmp_path, monkeypatch):
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
            config_overrides={
                "max_count_128I": ["USESETVALUE", "1", "16"],
                "max_count_128I_C": ["USESETVALUE", "1", "7"],
            },
        )

        assert records["rc"] == EXIT_SUCCESS
        substitutions = records["render_substitutions"]
        assert substitutions["REGSUB_MAX_COUNT_128I"] == "16"
        assert substitutions["REGSUB_MAX_COUNT_128I_C"] == "16"
        assert substitutions["REGSUB_MAX_COUNT_128I_M"] == "16"
        legacy_warnings = [
            warning
            for warning in records["warnings"]
            if "Ignoring legacy unprompted subtype max-count keys" in warning
        ]
        assert len(legacy_warnings) == 1
        assert "max_count_128I_C" in legacy_warnings[0]

    def test_prompts_only_public_max_counts_and_propagates_each_answer(self, tmp_path, monkeypatch):
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=True,
            head_node_ip="54.1.2.3",
            say_available=False,
            config_overrides={
                "max_count_8I": ["PROMPTUSER", "1", ""],
                "max_count_96I_NVME": ["PROMPTUSER", "1", ""],
                "max_count_128I": ["PROMPTUSER", "1", ""],
                "max_count_192I": ["PROMPTUSER", "1", ""],
                "max_count_384I": ["PROMPTUSER", "1", ""],
                "max_count_128I_C": ["USESETVALUE", "1", "1"],
                "max_count_192I_NVME_R": ["USESETVALUE", "1", "1"],
                "max_count_384I_NVME_R": ["USESETVALUE", "1", "1"],
            },
        )

        assert records["rc"] == EXIT_SUCCESS
        max_count_prompts = [
            label for label in records["prompt_labels"] if label.startswith("Max ")
        ]
        assert max_count_prompts == [
            "Max 8xlarge count",
            "Max 96-vCPU local-NVMe count",
            "Max 128xlarge count",
            "Max 192xlarge count",
            "Max 384xlarge count",
        ]
        substitutions = records["render_substitutions"]
        assert substitutions["REGSUB_MAX_COUNT_8I"] == "8"
        assert substitutions["REGSUB_MAX_COUNT_96I_NVME"] == "9"
        assert substitutions["REGSUB_MAX_COUNT_128I_C"] == "12"
        assert substitutions["REGSUB_MAX_COUNT_192I_NVME_R"] == "19"
        assert substitutions["REGSUB_MAX_COUNT_384I_NVME_R"] == "38"

    def test_prints_idle_cost_and_connection_command(self, tmp_path, monkeypatch):
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=True,
        )

        assert records["rc"] == EXIT_SUCCESS
        assert records["echoes"][-3:] == [
            "daylily-ssh-into-headnode --profile daylily --region us-west-2 --cluster example-cluster",
            "Idle cluster hourly estimate: $1.9611/hour",
            "...fin!",
        ]
        assert "$1.9611/hour" in records["success_panel"][1]
        assert "FSx SCRATCH_2 2400 GiB" in records["success_panel"][1]
        assert records["idle_cost_kwargs"] == {
            "region": "us-west-2",
            "headnode_instance_type": "r7i.2xlarge",
            "root_volume_type": "gp3",
            "root_volume_gib": 421,
            "fsx_deployment_type": "SCRATCH_2",
            "fsx_capacity_gib": 2400,
            "fsx_throughput_mbps_per_tib": "",
        }
        assert records["subprocess_calls"] == [
            ["/bin/sh", "-lc", "command -v say >/dev/null 2>&1"],
            ["say", "Onward to daylily!"],
        ]

    def test_prints_describe_cluster_fallback_when_headnode_ip_is_missing(
        self, tmp_path, monkeypatch
    ):
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
        )

        assert records["rc"] == EXIT_SUCCESS
        assert records["echoes"][-3:] == [
            "daylily-ssh-into-headnode --profile daylily --region us-west-2 --cluster example-cluster",
            "Idle cluster hourly estimate: $1.9611/hour",
            "...fin!",
        ]
        assert records["subprocess_calls"] == [["/bin/sh", "-lc", "command -v say >/dev/null 2>&1"]]

    def test_initial_create_ignores_legacy_accounting_config_and_renders_without_it(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            aws_slurm_accounting,
            "ensure_slurm_accounting_db",
            lambda *_args, **_kwargs: pytest.fail(
                "default create must not resolve Slurm accounting"
            ),
        )

        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
            config_overrides={
                "slurm_accounting_enabled": ["USESETVALUE", "", "true"],
                "slurm_accounting_create_db": ["USESETVALUE", "", "true"],
                "slurm_accounting_stack_name": [
                    "USESETVALUE",
                    "",
                    "legacy-stack-must-be-ignored",
                ],
                "slurm_accounting_database_name": [
                    "USESETVALUE",
                    "",
                    "legacy-database-must-be-ignored",
                ],
                "slurm_accounting_db_username": [
                    "USESETVALUE",
                    "",
                    "legacy-user-must-be-ignored",
                ],
                "slurm_accounting_instance_type": [
                    "USESETVALUE",
                    "",
                    "legacy-instance-must-be-ignored",
                ],
            },
        )

        assert records["rc"] == EXIT_SUCCESS
        assert not any(key.startswith("slurm_accounting_") for key in records["next_run_values"])
        assert records["render_substitutions"]["REGSUB_SLURM_ACCOUNTING_HEADNODE_NETWORKING"] == ""
        assert records["render_substitutions"]["REGSUB_SLURM_ACCOUNTING_DATABASE"] == ""
        assert not any(key.startswith("Accounting ") for key, _value in records["details"])

    def test_base_state_is_persisted_before_postcreate_accounting(self, tmp_path, monkeypatch):
        from daylily_ec.workflow.postcreate_slurm_accounting import (
            ACCOUNTING_OUTCOME_ENABLED,
            PostCreateSlurmAccountingResult,
        )

        result = PostCreateSlurmAccountingResult(
            requested_mode="on",
            outcome=ACCOUNTING_OUTCOME_ENABLED,
            create_approval_flag=False,
            cost_acknowledgement_flag=False,
            stage_reached="complete",
            terminal_cluster_state="UPDATE_COMPLETE",
            terminal_fleet_state="RUNNING",
            fleet_restored=True,
        )
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
            postcreate_result=result,
        )

        events = records["events"]
        first_state_index = events.index(("write_state_record", ""))
        accounting_index = events.index(("run_postcreate_slurm_accounting", None))
        receipt_index = events.index(("write_slurm_accounting_receipt", None))
        final_state_index = events.index(("write_state_record", "ENABLED"))
        assert events.index(("wait_for_creation", None)) < events.index(
            ("configure_headnode", None)
        )
        assert events.index(("configure_headnode", None)) < events.index(("ensure_heartbeat", None))
        assert events.index(("ensure_heartbeat", None)) < first_state_index
        assert first_state_index < accounting_index < receipt_index < final_state_index
        assert records["postcreate_kwargs"]["cluster_configuration"].is_file()
        initial_source = records["configure_headnode_kwargs"]["sequencing_data_s3_uri"]
        assert records["postcreate_kwargs"]["configure_replacement_headnode"]("i-replacement")
        assert records["configure_headnode_kwargs"]["sequencing_data_s3_uri"] == initial_source


    def test_accounting_warning_is_always_a_failed_create(self, tmp_path, monkeypatch):
        from daylily_ec.workflow.postcreate_slurm_accounting import (
            ACCOUNTING_OUTCOME_WARNING,
            PostCreateSlurmAccountingResult,
        )

        warning_result = PostCreateSlurmAccountingResult(
            requested_mode="on",
            outcome=ACCOUNTING_OUTCOME_WARNING,
            create_approval_flag=False,
            cost_acknowledgement_flag=False,
            stage_reached="service_preparation",
            terminal_cluster_state="CREATE_COMPLETE",
            error_stage="service_preparation",
        )
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
            postcreate_result=warning_result,
        )

        assert records["rc"] == EXIT_AWS_FAILURE
        assert "Accounting:[/] WARNING" in records["error_panel"][1]
        assert records["error_panel"][0] == (
            "CLUSTER BASE CREATED · SLURM ACCOUNTING FAILED"
        )

    @pytest.mark.parametrize(
        "mode,outcome,stage,recovery_required",
        [
            ("off", "OFF", "off", False),
            ("on", "ENABLED", "complete", False),
            ("on", "WARNING", "verification", False),
            ("on", "RECOVERY REQUIRED", "update_wait", True),
        ],
    )
    def test_final_panel_distinguishes_accounting_outcomes(
        self,
        tmp_path,
        monkeypatch,
        mode,
        outcome,
        stage,
        recovery_required,
    ):
        from daylily_ec.workflow.postcreate_slurm_accounting import (
            PostCreateSlurmAccountingResult,
        )

        result = PostCreateSlurmAccountingResult(
            requested_mode=mode,
            outcome=outcome,
            create_approval_flag=False,
            cost_acknowledgement_flag=False,
            stage_reached=stage,
            terminal_cluster_state=(
                "UPDATE_ROLLBACK_FAILED" if recovery_required else "CREATE_COMPLETE"
            ),
            terminal_fleet_state=("STOPPED" if recovery_required else "RUNNING"),
            error_stage=(stage if outcome in {"WARNING", "RECOVERY REQUIRED"} else ""),
            recovery_required=recovery_required,
        )
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
            run_kwargs={"slurm_accounting": mode},
            postcreate_result=result,
        )

        expected_rc = (
            EXIT_AWS_FAILURE if mode == "on" and outcome != "ENABLED" else EXIT_SUCCESS
        )
        panel_key = "error_panel" if expected_rc == EXIT_AWS_FAILURE else "success_panel"
        assert records["rc"] == expected_rc
        assert f"Accounting:[/] {outcome}" in records[panel_key][1]

    def test_explicit_network_and_policy_config_skip_baseline_stack(self, tmp_path, monkeypatch):
        records = _run_stubbed_create_workflow(
            tmp_path,
            monkeypatch,
            interactive=False,
            head_node_ip="54.1.2.3",
            say_available=False,
            config_overrides={
                "public_subnet_id": ["USESETVALUE", "", "subnet-explicit-pub"],
                "private_subnet_id": ["USESETVALUE", "", "subnet-explicit-priv"],
                "iam_policy_arn": [
                    "USESETVALUE",
                    "",
                    "arn:aws:iam::123456789012:policy/pclusterTagsAndBudget",
                ],
            },
        )

        assert records["rc"] == EXIT_SUCCESS
        assert records["baseline_stack_calls"] == 0
        assert (
            "Subnets",
            "pub=subnet-explicit-pub  priv=subnet-explicit-priv",
        ) in records["details"]
        assert (
            "Policy",
            "arn:aws:iam::123456789012:policy/pclusterTagsAndBudget",
        ) in records["details"]


# ── configure_headnode ───────────────────────────────────────────────


class TestConfigureHeadnode:
    @pytest.fixture(autouse=True)
    def offline_headnode_network(self, monkeypatch):
        # Headnode setup starts after FSx readiness. These cases have no DRA.
        monkeypatch.setattr("daylily_ec.aws.fsx_network.require_cluster",
                            lambda *, cluster, region, profile: {"storage": []})

    @pytest.fixture(autouse=True)
    def _running_release(self, monkeypatch, catalog_release):
        monkeypatch.setattr(
            "daylily_ec.versioning.get_release_version",
            lambda: "16.1.85",
        )
        monkeypatch.setattr(
            "daylily_ec.workflow.create_cluster._resolve_headnode_cluster_cache_namespace",
            lambda cluster_name, region, profile: f"{cluster_name}-00000000-0000-0000-0000-000000000000",
        )

    def test_force_reset_cleans_all_conda_caches_after_removing_named_environments(self):
        reset_lines = _build_headnode_conda_environment_reset_command().splitlines()

        assert reset_lines.count("conda clean --all --yes") == 1
        assert reset_lines.index("done") < reset_lines.index("conda clean --all --yes")
        assert reset_lines.index("conda clean --all --yes") < reset_lines.index(
            'rm -f "$HOME/.config/daylily/headnode_dayoa_bootstrap.tsv"'
        )

    @patch("daylily_ec.workflow.create_cluster.validate_headnode_readiness")
    @patch("daylily_ec.aws.ssm.write_remote_text")
    @patch("daylily_ec.aws.ssm.run_shell")
    def test_running_dyec_release_requires_matching_ref_and_verifies_install(
        self,
        mock_run_shell,
        mock_write_remote_text,
        mock_validate_headnode_readiness,
        tmp_path,
        monkeypatch,
    ):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DAYLILY_EC_REPO_ROOT", raising=False)
        mock_run_shell.return_value = SimpleNamespace(stdout="", stderr="")
        mock_validate_headnode_readiness.return_value = SimpleNamespace(command_id="cmd-ready")

        ok = configure_headnode(
            cluster_name="test-cluster",
            head_node_instance_id="i-abc123",
            region="us-west-2",
            profile="test",
            dyec_deploy_key_secret_arn="arn:aws:secretsmanager:us-west-2:123456789012:secret:dyec",
            dyec_deploy_key_region="us-west-2",
            dyec_repo_url="git@github.com:Daylily-Informatics/daylily-ephemeral-cluster.git",
            dyec_repo_ref="16.1.85",
        )

        assert ok is True
        verify_call = mock_run_shell.call_args_list[-1]
        assert verify_call.kwargs["comment"] == "Verify installed DYEC version"
        assert verify_call.kwargs["require_startup_success"] is True
        assert "dyec --version" in verify_call.args[2]
        assert "Daylily Ephemeral Cluster 16.1.85" in verify_call.args[2]
        mock_write_remote_text.assert_called()

    def test_running_dyec_release_rejects_mismatched_ref(self, monkeypatch):
        from daylily_ec.version_policy import reset_version_policy
        reset_version_policy()
        monkeypatch.setenv("DYEC_STRICT_VERSION_CHECKS", "1")
        assert not configure_headnode(
            "test-cluster",
            "i-abc123",
            "us-west-2",
            "test",
            dyec_deploy_key_secret_arn="arn:aws:secretsmanager:us-west-2:123456789012:secret:dyec",
            dyec_deploy_key_region="us-west-2",
            dyec_repo_url="git@github.com:Daylily-Informatics/daylily-ephemeral-cluster.git",
            dyec_repo_ref="16.1.84",
        )

    @patch("daylily_ec.aws.ssm.run_shell")
    def test_development_version_cannot_configure_headnode(self, mock_run_shell, monkeypatch):
        monkeypatch.setattr(
            "daylily_ec.versioning.get_release_version",
            lambda: (_ for _ in ()).throw(RuntimeError("development version")),
        )

        assert not configure_headnode(
            "test-cluster",
            "i-abc123",
            "us-west-2",
            "test",
            dyec_repo_url="https://github.com/Daylily-Informatics/daylily-ephemeral-cluster.git",
            dyec_repo_ref="16.1.85",
        )
        mock_run_shell.assert_not_called()

    @patch("daylily_ec.workflow.create_cluster.validate_headnode_readiness")
    @patch("daylily_ec.aws.ssm.write_remote_text")
    @patch("daylily_ec.aws.ssm.run_shell")
    def test_active_controller_blocks_all_headnode_mutation(
        self,
        mock_run_shell,
        mock_write_remote_text,
        mock_validate_headnode_readiness,
    ):
        mock_run_shell.side_effect = SsmCommandFailedError(
            "controller active",
            SsmCommandResult(
                command_id="cmd-guard",
                instance_id="i-abc123",
                status="Failed",
                response_code=1,
                stdout="",
                stderr="Refusing headnode configuration while a DayOA controller is active",
            ),
        )

        assert not configure_headnode(
            cluster_name="test-cluster",
            head_node_instance_id="i-abc123",
            region="us-west-2",
            profile="test",
        )
        mock_run_shell.assert_called_once()
        assert mock_run_shell.call_args.kwargs["comment"] == "Verify no active DayOA controller"
        mock_write_remote_text.assert_not_called()
        mock_validate_headnode_readiness.assert_not_called()

    @patch("daylily_ec.workflow.create_cluster.validate_headnode_readiness")
    @patch("daylily_ec.aws.ssm.write_remote_text")
    @patch("daylily_ec.aws.ssm.run_shell")
    def test_success_path(
        self,
        mock_run_shell,
        mock_write_remote_text,
        mock_validate_headnode_readiness,
        tmp_path,
        monkeypatch,
    ):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DAYLILY_EC_REPO_ROOT", raising=False)

        mock_run_shell.return_value = SimpleNamespace(stdout="", stderr="")
        mock_validate_headnode_readiness.return_value = SimpleNamespace(command_id="cmd-ready")

        ok = configure_headnode(
            cluster_name="test-cluster",
            head_node_instance_id="i-abc123",
            region="us-west-2",
            profile="test",
        )
        assert ok is True
        assert mock_run_shell.call_count == 3
        assert [c.kwargs.get("timeout") for c in mock_run_shell.call_args_list] == [None, 7200, None]
        assert [c.kwargs["as_user"] for c in mock_run_shell.call_args_list] == ["ubuntu"] * 3
        assert [c.kwargs["require_startup_success"] for c in mock_run_shell.call_args_list] == [False, False, True]
        serial = mock_run_shell.call_args_list[1].args[2]
        assert "flock -n 9" in serial
        assert serial.index("Configure cluster-scoped") < serial.index("Clone repository") < serial.index("Install Miniconda")
        guard_cmd = mock_run_shell.call_args_list[0].args[2]
        assert "Refusing headnode configuration while a DayOA controller is active" in guard_cmd
        namespace_cmd = mock_run_shell.call_args_list[1].args[2]
        assert "DAYOA_CLUSTER_CACHE_NAMESPACE" in namespace_cmd
        assert "for cache_user in ubuntu daylily ec2-user" in namespace_cmd
        assert "Legacy linked Conda environments are forbidden" in namespace_cmd
        installer = (Path(__file__).resolve().parents[1] / "bin/install_miniconda").read_text()
        assert "./bin/install_miniconda" in serial
        assert "conda tos accept" not in serial
        assert "config --add channels bioconda" in installer
        assert "config --add channels conda-forge" in installer
        assert "config --remove channels defaults" in installer
        assert "config --set channel_priority strict" in installer
        assert 'source "$repo_dir/activate"' in serial
        rebuild_cmd = mock_run_shell.call_args_list[-2].args[2]
        assert 'mktemp -d "$dayec_conda_pkgs_root/configure.XXXXXX"' in rebuild_cmd
        assert 'export CONDA_PKGS_DIRS="$dayec_conda_pkgs"' in rebuild_cmd
        assert 'rm -rf -- "$dayec_conda_pkgs"' in rebuild_cmd
        assert rebuild_cmd.index("python -m pip --version") < rebuild_cmd.index(
            "python -m pip install --editable ."
        )
        assert "python -m pip install --upgrade 'pygraphviz==2.0.1'" in rebuild_cmd
        assert "python -m pip install --upgrade pygraphviz" not in rebuild_cmd
        assert "pygraphviz DAY-EC import OK" in rebuild_cmd
        assert "sudo install -o root -g root -m 0755" in rebuild_cmd
        assert '"$repo_dir/config/day_cluster/sbatch" /opt/slurm/bin/sbatch' in rebuild_cmd
        assert "cmp --silent" in rebuild_cmd
        verify_cmd = mock_run_shell.call_args_list[-1].args[2]
        assert "Daylily Ephemeral Cluster 16.1.85" in verify_cmd
        assert "dyec --version" in verify_cmd
        mock_validate_headnode_readiness.assert_called_once_with(
            "i-abc123",
            "us-west-2",
            sequencing_data_s3_uri="",
            profile="test",
            timeout=120,
            comment="Validate DAY-EC headnode readiness",
            repo_name="daylily-ephemeral-cluster",
            remote_user="ubuntu",
        )
        mock_write_remote_text.assert_not_called()

    @patch("daylily_ec.workflow.create_cluster.validate_headnode_readiness")
    @patch("daylily_ec.aws.ssm.write_remote_text")
    @patch("daylily_ec.aws.ssm.run_shell")
    def test_writes_only_deploy_key_reference_to_headnode(
        self,
        mock_run_shell,
        mock_write_remote_text,
        mock_validate_headnode_readiness,
        tmp_path,
        monkeypatch,
    ):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DAYLILY_EC_REPO_ROOT", raising=False)
        mock_run_shell.return_value = SimpleNamespace(stdout="", stderr="")
        mock_validate_headnode_readiness.return_value = SimpleNamespace(command_id="cmd-ready")
        secret_arn = (
            "arn:aws:secretsmanager:us-west-2:123456789012:secret:dayec/github-deploy-keys/dayoa"
        )

        ok = configure_headnode(
            cluster_name="test-cluster",
            head_node_instance_id="i-abc123",
            region="us-west-2",
            profile="test",
            dayoa_deploy_key_secret_arn=secret_arn,
            dayoa_deploy_key_region="us-west-2",
        )

        assert ok is True
        mock_write_remote_text.assert_called_once()
        args = mock_write_remote_text.call_args.args
        assert args[2] == "~/.config/daylily/github_deploy_keys.yaml"
        payload = yaml.safe_load(args[3])
        assert payload == {
            "config_version": 1,
            "deploy_keys": {
                "daylily-omics-analysis": {
                    "region": "us-west-2",
                    "secret_arn": secret_arn,
                }
            },
        }
        assert "PRIVATE KEY" not in args[3]

    @patch("daylily_ec.workflow.create_cluster.validate_headnode_readiness")
    @patch("daylily_ec.aws.ssm.write_remote_text")
    @patch("daylily_ec.aws.ssm.run_shell")
    def test_github_token_installs_branch_agnostic_helper_without_persisting_token(
        self,
        mock_run_shell,
        mock_write_remote_text,
        mock_validate_headnode_readiness,
        tmp_path,
        monkeypatch,
    ):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DAYLILY_EC_REPO_ROOT", raising=False)
        mock_run_shell.return_value = SimpleNamespace(stdout="", stderr="")
        mock_validate_headnode_readiness.return_value = SimpleNamespace(command_id="cmd-ready")
        secret_arn = "arn:aws:secretsmanager:us-west-2:123456789012:secret:dayec/github-token"

        ok = configure_headnode(
            cluster_name="test-cluster",
            head_node_instance_id="i-abc123",
            region="us-west-2",
            profile="test",
            github_token_secret_arn=secret_arn,
            github_token_region="us-west-2",
        )

        assert ok is True
        assert [call.args[2] for call in mock_write_remote_text.call_args_list] == [
            "~/.config/daylily/daylily-github-credential.py",
            "~/.config/daylily/github_token.json",
        ]
        token_reference = json.loads(mock_write_remote_text.call_args_list[1].args[3])
        assert token_reference == {
            "config_version": 1,
            "region": "us-west-2",
            "secret_arn": secret_arn,
        }
        assert "token-value" not in mock_write_remote_text.call_args_list[1].args[3]
        helper_setup = mock_run_shell.call_args_list[1].args[2]
        assert "credential.useHttpPath true" in helper_setup
        assert "credential.interactive false" in helper_setup
        assert "daylily-github-credential" in helper_setup
        assert "git@github.com:Daylily-Informatics/" in helper_setup
        assert "ssh://git@github.com/Daylily-Informatics/" in helper_setup
        clone_command = mock_run_shell.call_args_list[-2].args[2]
        assert "git clone https://github.com/" in clone_command

    @patch("daylily_ec.workflow.create_cluster.validate_headnode_readiness")
    @patch("daylily_ec.aws.ssm.write_remote_text")
    @patch("daylily_ec.aws.ssm.run_shell")
    def test_dyec_deploy_key_bootstraps_exact_private_repo_without_persisting_key(
        self,
        mock_run_shell,
        mock_write_remote_text,
        mock_validate_headnode_readiness,
        tmp_path,
        monkeypatch,
    ):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DAYLILY_EC_REPO_ROOT", raising=False)
        mock_run_shell.return_value = SimpleNamespace(stdout="", stderr="")
        mock_validate_headnode_readiness.return_value = SimpleNamespace(command_id="cmd-ready")
        dyec_secret_arn = (
            "arn:aws:secretsmanager:us-west-2:123456789012:secret:dayec/github-deploy-keys/dyec"
        )
        dayoa_secret_arn = (
            "arn:aws:secretsmanager:us-west-2:123456789012:secret:dayec/github-deploy-keys/dayoa"
        )

        ok = configure_headnode(
            cluster_name="test-cluster",
            head_node_instance_id="i-abc123",
            region="us-west-2",
            profile="test",
            dyec_deploy_key_secret_arn=dyec_secret_arn,
            dyec_deploy_key_region="us-west-2",
            dyec_repo_url="git@github.com:Daylily-Informatics/daylily-ephemeral-cluster.git",
            dyec_repo_ref="16.1.85",
            dayoa_deploy_key_secret_arn=dayoa_secret_arn,
            dayoa_deploy_key_region="us-west-2",
        )

        assert ok is True
        assert mock_write_remote_text.call_count == 2
        known_hosts_call, references_call = mock_write_remote_text.call_args_list
        assert known_hosts_call.args[2] == "~/.config/daylily/github_known_hosts"
        assert "github.com ssh-ed25519" in known_hosts_call.args[3]
        assert references_call.args[2] == "~/.config/daylily/github_deploy_keys.yaml"
        assert yaml.safe_load(references_call.args[3]) == {
            "config_version": 1,
            "deploy_keys": {
                "daylily-ephemeral-cluster": {
                    "region": "us-west-2",
                    "secret_arn": dyec_secret_arn,
                },
                "daylily-omics-analysis": {
                    "region": "us-west-2",
                    "secret_arn": dayoa_secret_arn,
                },
            },
        }
        clone_cmd = mock_run_shell.call_args_list[-2].args[2]
        assert (
            "git clone git@github.com:Daylily-Informatics/daylily-ephemeral-cluster.git "
            "daylily-ephemeral-cluster"
        ) in clone_cmd
        assert "git checkout --detach refs/tags/16.1.85" in clone_cmd
        assert dyec_secret_arn in clone_cmd
        assert "StrictHostKeyChecking=yes" in clone_cmd
        assert "IdentitiesOnly=yes" in clone_cmd
        assert "mktemp -d" in clone_cmd
        assert "trap 'rm -rf" in clone_cmd
        assert "--query SecretString --output text" in clone_cmd
        assert 'ssh-keygen -y -f "$dayec_key_dir/deploy_key" >/dev/null' in clone_cmd
        assert "tail -n 1" not in clone_cmd

    @patch("daylily_ec.workflow.create_cluster.validate_headnode_readiness")
    @patch("daylily_ec.aws.ssm.write_remote_text")
    @patch("daylily_ec.aws.ssm.run_shell")
    def test_can_configure_headnode_as_ec2_user(
        self,
        mock_run_shell,
        mock_write_remote_text,
        mock_validate_headnode_readiness,
        tmp_path,
        monkeypatch,
    ):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DAYLILY_EC_REPO_ROOT", raising=False)

        mock_run_shell.return_value = SimpleNamespace(stdout="", stderr="")
        mock_validate_headnode_readiness.return_value = SimpleNamespace(command_id="cmd-ready")

        ok = configure_headnode(
            cluster_name="dragen-cluster",
            head_node_instance_id="i-drg123",
            region="us-west-2",
            profile="test",
            remote_user="ec2-user",
        )

        assert ok is True
        assert len(mock_run_shell.call_args_list) == 3
        assert all(call.kwargs["as_user"] == "ec2-user" for call in mock_run_shell.call_args_list)
        mock_validate_headnode_readiness.assert_called_once_with(
            "i-drg123",
            "us-west-2",
            sequencing_data_s3_uri="",
            profile="test",
            timeout=120,
            comment="Validate DAY-EC headnode readiness",
            repo_name="daylily-ephemeral-cluster",
            remote_user="ec2-user",
        )
        mock_write_remote_text.assert_not_called()

    @patch("daylily_ec.workflow.create_cluster.validate_headnode_readiness")
    @patch("daylily_ec.aws.ssm.write_remote_text")
    @patch("daylily_ec.aws.ssm.run_shell")
    def test_login_shell_validation_failure_is_fatal(
        self,
        mock_run_shell,
        mock_write_remote_text,
        mock_validate_headnode_readiness,
        tmp_path,
        monkeypatch,
    ):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DAYLILY_EC_REPO_ROOT", raising=False)

        mock_run_shell.return_value = SimpleNamespace(stdout="", stderr="")
        mock_validate_headnode_readiness.side_effect = SsmCommandFailedError(
            "validation failed",
            SsmCommandResult(
                command_id="cmd-1",
                instance_id="i-abc123",
                status="Failed",
                response_code=1,
                stdout="",
                stderr="CONDA_DEFAULT_ENV not DAY-EC",
            ),
        )

        ok = configure_headnode(
            cluster_name="test-cluster",
            head_node_instance_id="i-abc123",
            region="us-west-2",
            profile="test",
        )
        assert ok is False
        assert mock_run_shell.call_count == 3
        mock_validate_headnode_readiness.assert_called_once()
        mock_write_remote_text.assert_not_called()

    @patch("daylily_ec.workflow.create_cluster.validate_headnode_readiness")
    @patch("daylily_ec.aws.ssm.write_remote_text")
    @patch("daylily_ec.aws.ssm.run_shell")
    def test_miniconda_installation_failure_is_fatal(
        self,
        mock_run_shell,
        mock_write_remote_text,
        mock_validate_headnode_readiness,
        tmp_path,
        monkeypatch,
    ):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DAYLILY_EC_REPO_ROOT", raising=False)

        mock_run_shell.side_effect = [
            SimpleNamespace(stdout="", stderr=""),
            SsmCommandFailedError(
                "installation failed",
                SsmCommandResult(
                    command_id="cmd-1",
                    instance_id="i-abc123",
                    status="Failed",
                    response_code=1,
                    stdout="",
                    stderr="Miniconda installation failed",
                ),
            ),
        ]

        ok = configure_headnode(
            cluster_name="test-cluster",
            head_node_instance_id="i-abc123",
            region="us-west-2",
            profile="test",
        )
        assert ok is False
        assert mock_run_shell.call_count == 2
        assert "./bin/install_miniconda" in mock_run_shell.call_args_list[-1].args[2]
        mock_validate_headnode_readiness.assert_not_called()
        mock_write_remote_text.assert_not_called()

    @patch("daylily_ec.workflow.create_cluster.validate_headnode_readiness")
    @patch("daylily_ec.aws.ssm.write_remote_text")
    @patch("daylily_ec.aws.ssm.run_shell")
    def test_step_failure_is_fatal(
        self,
        mock_run_shell,
        mock_write_remote_text,
        mock_validate_headnode_readiness,
        tmp_path,
        monkeypatch,
    ):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DAYLILY_EC_REPO_ROOT", raising=False)

        mock_run_shell.side_effect = RuntimeError("boom")

        ok = configure_headnode(
            cluster_name="test-cluster",
            head_node_instance_id="i-abc123",
            region="us-west-2",
            profile="test",
        )
        assert ok is False
        mock_validate_headnode_readiness.assert_not_called()
        mock_write_remote_text.assert_not_called()

    @patch("daylily_ec.workflow.create_cluster.validate_headnode_readiness")
    @patch("daylily_ec.aws.ssm.write_remote_text")
    @patch("daylily_ec.aws.ssm.run_shell")
    def test_repo_override_deployment_uses_remote_write(
        self,
        mock_run_shell,
        mock_write_remote_text,
        mock_validate_headnode_readiness,
        tmp_path,
        monkeypatch,
    ):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DAYLILY_EC_REPO_ROOT", raising=False)

        mock_run_shell.return_value = SimpleNamespace(stdout="", stderr="")
        mock_validate_headnode_readiness.return_value = SimpleNamespace(command_id="cmd-ready")

        ok = configure_headnode(
            cluster_name="test-cluster",
            head_node_instance_id="i-abc123",
            region="us-west-2",
            profile="test",
            dyec_repo_url="https://github.com/Daylily-Informatics/daylily-ephemeral-cluster.git",
            dyec_repo_ref="16.1.85",
            repo_overrides={"daylily-omics-analysis": "24.0.0"},
        )
        assert ok is True
        assert mock_run_shell.call_count == 3
        mock_write_remote_text.assert_called_once()
        mock_validate_headnode_readiness.assert_called_once()

    @patch("daylily_ec.workflow.create_cluster.validate_headnode_readiness")
    @patch("daylily_ec.aws.ssm.write_remote_text", side_effect=RuntimeError("nope"))
    @patch("daylily_ec.aws.ssm.run_shell")
    def test_repo_override_write_failure_is_fatal(
        self,
        mock_run_shell,
        _mock_write_remote_text,
        mock_validate_headnode_readiness,
        tmp_path,
        monkeypatch,
    ):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DAYLILY_EC_REPO_ROOT", raising=False)

        mock_run_shell.return_value = SimpleNamespace(stdout="", stderr="")

        ok = configure_headnode(
            cluster_name="test-cluster",
            head_node_instance_id="i-abc123",
            region="us-west-2",
            profile="test",
            dyec_repo_url="https://github.com/Daylily-Informatics/daylily-ephemeral-cluster.git",
            dyec_repo_ref="16.1.85",
            repo_overrides={"daylily-omics-analysis": "24.0.0"},
        )
        assert ok is False
        mock_validate_headnode_readiness.assert_not_called()

    @patch("daylily_ec.workflow.create_cluster.validate_headnode_readiness")
    @patch("daylily_ec.aws.ssm.write_remote_text")
    @patch("daylily_ec.aws.ssm.run_shell")
    def test_repo_override_requires_available_repo_config(
        self,
        mock_run_shell,
        mock_write_remote_text,
        mock_validate_headnode_readiness,
        tmp_path,
        monkeypatch,
    ):
        import daylily_ec.resources as resources_module

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DAYLILY_EC_REPO_ROOT", raising=False)
        def missing_resource_path(_rel: str):
            raise FileNotFoundError("missing packaged catalog")

        monkeypatch.setattr(resources_module, "resource_path", missing_resource_path)

        mock_run_shell.return_value = SimpleNamespace(stdout="", stderr="")

        ok = configure_headnode(
            cluster_name="test-cluster",
            head_node_instance_id="i-abc123",
            region="us-west-2",
            profile="test",
            dyec_repo_url="https://github.com/Daylily-Informatics/daylily-ephemeral-cluster.git",
            dyec_repo_ref="16.1.85",
            repo_overrides={"daylily-omics-analysis": "24.0.0"},
        )
        assert ok is False
        mock_validate_headnode_readiness.assert_not_called()
        mock_write_remote_text.assert_not_called()

    @patch("daylily_ec.workflow.create_cluster.validate_headnode_readiness")
    @patch("daylily_ec.aws.ssm.write_remote_text")
    @patch("daylily_ec.aws.ssm.run_shell")
    def test_repo_override_rejects_unknown_repository_key(
        self,
        mock_run_shell,
        mock_write_remote_text,
        mock_validate_headnode_readiness,
        tmp_path,
        monkeypatch,
    ):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DAYLILY_EC_REPO_ROOT", raising=False)

        mock_run_shell.return_value = SimpleNamespace(stdout="", stderr="")

        ok = configure_headnode(
            cluster_name="test-cluster",
            head_node_instance_id="i-abc123",
            region="us-west-2",
            profile="test",
            repo_overrides={"unknown-repository": "feature/refactor"},
        )

        assert ok is False
        mock_write_remote_text.assert_not_called()
        mock_validate_headnode_readiness.assert_not_called()

    @patch("daylily_ec.workflow.create_cluster.validate_headnode_readiness")
    @patch("daylily_ec.aws.ssm.write_remote_text")
    @patch("daylily_ec.aws.ssm.run_shell")
    @patch("daylily_ec.workflow.create_cluster.subprocess.run")
    def test_repo_checkout_uses_running_release_not_checkout_branch(
        self,
        mock_subprocess_run,
        mock_run_shell,
        mock_write_remote_text,
        mock_validate_headnode_readiness,
        tmp_path,
        monkeypatch,
    ):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("DAYLILY_EC_REPO_ROOT", str(tmp_path / "feature-checkout"))
        mock_run_shell.return_value = SimpleNamespace(stdout="", stderr="")
        mock_validate_headnode_readiness.return_value = SimpleNamespace(command_id="cmd-ready")

        monkeypatch.setattr("daylily_ec.versioning.get_configurator_identity",
                            lambda: {"version": "16.1.85", "dirty": False})
        ok = configure_headnode(
            cluster_name="test-cluster",
            head_node_instance_id="i-abc123",
            region="us-west-2",
            profile="test",
        )

        assert ok is True
        clone_cmd = mock_run_shell.call_args_list[-2].args[2]
        assert (
            "git clone https://github.com/Daylily-Informatics/daylily-ephemeral-cluster.git "
            "daylily-ephemeral-cluster"
        ) in clone_cmd
        assert "git checkout --detach refs/tags/16.1.85" in clone_cmd
        assert "feature-checkout" not in clone_cmd
        assert mock_run_shell.call_count == 3
        mock_subprocess_run.assert_not_called()
        mock_validate_headnode_readiness.assert_called_once()
        mock_write_remote_text.assert_not_called()

    @patch("daylily_ec.workflow.create_cluster.validate_headnode_readiness")
    @patch("daylily_ec.aws.ssm.write_remote_text")
    @patch("daylily_ec.aws.ssm.run_shell")
    @pytest.mark.parametrize(
        "repo_url",
        [
            "git@github.com:Daylily-Informatics/daylily-ephemeral-cluster.git",
            "ssh://git@github.com/Daylily-Informatics/daylily-ephemeral-cluster.git",
        ],
    )
    def test_repo_checkout_normalizes_explicit_github_ssh_url(
        self,
        mock_run_shell,
        mock_write_remote_text,
        mock_validate_headnode_readiness,
        repo_url,
    ):
        mock_run_shell.return_value = SimpleNamespace(stdout="", stderr="")
        mock_validate_headnode_readiness.return_value = SimpleNamespace(command_id="cmd-ready")

        ok = configure_headnode(
            cluster_name="test-cluster",
            head_node_instance_id="i-abc123",
            region="us-west-2",
            profile="test",
            dyec_repo_url=repo_url,
            dyec_repo_ref="16.1.85",
        )

        assert ok is True
        clone_cmd = mock_run_shell.call_args_list[-2].args[2]
        assert (
            "git clone https://github.com/Daylily-Informatics/daylily-ephemeral-cluster.git "
            "daylily-ephemeral-cluster"
        ) in clone_cmd
        assert "git@github.com" not in clone_cmd
        assert "ssh://git@github.com" not in clone_cmd
        assert "git checkout --detach refs/tags/16.1.85" in clone_cmd
        mock_validate_headnode_readiness.assert_called_once()
        mock_write_remote_text.assert_not_called()

    @patch("daylily_ec.aws.ssm.write_remote_text")
    @patch("daylily_ec.aws.ssm.run_shell")
    def test_repo_checkout_rejects_unsupported_explicit_ssh_url(
        self,
        mock_run_shell,
        mock_write_remote_text,
    ):
        ok = configure_headnode(
            cluster_name="test-cluster",
            head_node_instance_id="i-abc123",
            region="us-west-2",
            profile="test",
            dyec_repo_url="git@gitlab.example.com:org/repo.git",
            dyec_repo_ref="16.1.85",
        )

        assert ok is False
        mock_run_shell.assert_not_called()
        mock_write_remote_text.assert_not_called()


# ── configure_headnode export ────────────────────────────────────────


class TestConfigureHeadnodeExport:
    def test_exported_from_workflow(self):
        import daylily_ec.workflow as wf

        assert hasattr(wf, "configure_headnode")


def _build_workflow_config(
    template_path: Path,
    *,
    config_overrides: dict[str, list[str]] | None = None,
) -> ConfigFile:
    config = {
        "cluster_name": ["USESETVALUE", "", "example-cluster"],
        "reference_s3_uri": ["USESETVALUE", "", "s3://dayoa-references"],
        "control_data_s3_uri": ["USESETVALUE", "", "s3://dayoa-control-data"],
        "sequencing_data_s3_uri": ["USESETVALUE", "", "s3://example-sequencing/basecalls/"],
        "stage_s3_uri": [
            "USESETVALUE",
            "",
            "s3://example-sequencing/staged_external_data/",
        ],
        "export_destination_s3_uri": [
            "USESETVALUE",
            "",
            "s3://example-sequencing/derived/",
        ],
        "max_count_8I": ["USESETVALUE", "", "1"],
        "max_count_96I_NVME": ["USESETVALUE", "", "1"],
        "max_count_128I": ["USESETVALUE", "", "1"],
        "max_count_192I": ["USESETVALUE", "", "1"],
        "max_count_384I": ["USESETVALUE", "", "1"],
        "cluster_template_yaml": ["USESETVALUE", "", str(template_path)],
        "fsx_deployment_type": ["USESETVALUE", "", "SCRATCH_2"],
        "fsx_fs_size": ["USESETVALUE", "", "2400"],
        "enable_detailed_monitoring": ["USESETVALUE", "", "false"],
        "delete_local_root": ["USESETVALUE", "", "false"],
        "enforce_budget": ["USESETVALUE", "", "true"],
        "spot_instance_allocation_strategy": [
            "USESETVALUE",
            "",
            "capacity-optimized",
        ],
        "headnode_instance_type": ["USESETVALUE", "", "r7i.2xlarge"],
        "budget_email": ["PROMPTUSER", "johnm@staff.example.invalid", ""],
        "budget_amount": ["PROMPTUSER", "200", ""],
        "global_budget_amount": ["PROMPTUSER", "200", ""],
        "allowed_budget_users": ["PROMPTUSER", "root", ""],
        "cost_center_name": ["USESETVALUE", "", "project-a"],
        "cost_center_monthly_cap_usd": ["USESETVALUE", "", "200"],
        "cost_center_allowed_users": ["USESETVALUE", "", "ubuntu"],
        "heartbeat_email": ["PROMPTUSER", "johnm@staff.example.invalid", ""],
        "heartbeat_schedule": ["PROMPTUSER", "rate(60 minutes)", ""],
        "heartbeat_scheduler_role_arn": ["PROMPTUSER", "", ""],
        "slurm_accounting_enabled": ["USESETVALUE", "", "false"],
        "slurm_accounting_create_db": ["USESETVALUE", "", "false"],
        "dyec_deploy_key_secret_arn": [
            "USESETVALUE",
            "",
            "arn:aws:secretsmanager:us-west-2:123456789012:secret:dayec/dyec-key",
        ],
        "dyec_deploy_key_policy_arn": [
            "USESETVALUE",
            "",
            "arn:aws:iam::123456789012:policy/DayECHeadnodeDYECClone",
        ],
        "dayoa_deploy_key_secret_arn": [
            "USESETVALUE",
            "",
            "arn:aws:secretsmanager:us-west-2:123456789012:secret:dayec/dayoa-key",
        ],
        "dayoa_deploy_key_policy_arn": [
            "USESETVALUE",
            "",
            "arn:aws:iam::123456789012:policy/DayECHeadnodeDayOAClone",
        ],
    }
    if config_overrides:
        config.update(config_overrides)
    return ConfigFile.model_validate(
        {
            "ephemeral_cluster": {
                "config": config,
                "template_defaults": {},
            }
        }
    )


STUB_FSX_ID = "fs-0123456789abcdef0"


def _run_stubbed_create_workflow(
    tmp_path: Path,
    monkeypatch,
    *,
    interactive: bool,
    head_node_ip: str | None,
    say_available: bool,
    config_overrides: dict[str, list[str]] | None = None,
    run_kwargs: dict[str, object] | None = None,
    regional_clusters: list[dict[str, str]] | None = None,
    regional_cluster_list_result: object | None = None,
    postcreate_result: object | None = None,
    policy_candidates: list[str] | None = None,
    template_headnode_extra: str = "",
    head_subnet_cidr: str = "10.0.0.0/24",
    after_fsx_network=None,
) -> dict[str, object]:
    if postcreate_result is None:
        from daylily_ec.workflow.postcreate_slurm_accounting import (
            ACCOUNTING_OUTCOME_ENABLED,
            PostCreateSlurmAccountingResult,
        )

        postcreate_result = PostCreateSlurmAccountingResult(
            requested_mode="on",
            outcome=ACCOUNTING_OUTCOME_ENABLED,
            create_approval_flag=False,
            cost_acknowledgement_flag=False,
            stage_reached="complete",
            terminal_cluster_state="UPDATE_COMPLETE",
            terminal_fleet_state="RUNNING",
            fleet_restored=True,
        )
    template_path = tmp_path / "template.yaml"
    template_path.write_text(
        """
Region: REGSUB_REGION
HeadNode:
  LocalStorage:
    RootVolume:
      Size: 421
      VolumeType: gp3
""".lstrip()
        + template_headnode_extra,
        encoding="utf-8",
    )

    records: dict[str, object] = {
        "events": [],
        "echoes": [],
        "prompt_labels": [],
        "subprocess_calls": [],
        "boot_config_publishes": [],
        "warnings": [],
        "details": [],
        "failures": [],
        "baseline_stack_calls": 0,
        "regional_cluster_list_calls": [],
    }
    config_dir = tmp_path / "daylily-config"
    config_dir.mkdir()
    records["config_dir"] = config_dir
    cfg = _build_workflow_config(template_path, config_overrides=config_overrides)

    class FakeAWSContext:
        profile = "daylily"
        region = "us-west-2"
        account_id = "123456789012"
        iam_username = "root"
        caller_arn = "arn:aws:iam::123456789012:root"

        def __init__(self) -> None:
            class FakeSharedClient:
                def describe_subnets(self, SubnetIds):
                    subnet_id = SubnetIds[0]
                    vpc_id = (
                        "vpc-explicit-priv" if subnet_id == "subnet-explicit-priv" else "vpc-123"
                    )
                    return {
                        "Subnets": [
                            {
                                "SubnetId": subnet_id,
                                "AvailabilityZone": "us-west-2d",
                                "State": "available",
                                "VpcId": vpc_id,
                                "CidrBlock": (
                                    head_subnet_cidr
                                    if subnet_id
                                    == records.get("render_substitutions", {}).get(
                                        "REGSUB_PUB_SUBNET"
                                    )
                                    else "10.0.1.0/24"
                                ),
                            }
                        ]
                    }

                # 24.x reads back the results DRA ParallelCluster created.
                def describe_data_repository_associations(self, **_kwargs):
                    from daylily_ec.results_binding import RESULTS_EVENTS, results_paths

                    path, uri = results_paths(records["render_cluster_name"])
                    events = {"Events": list(RESULTS_EVENTS)}
                    return {
                        "Associations": [
                            {
                                "AssociationId": "dra-0123456789abcdef0",
                                "FileSystemId": STUB_FSX_ID,
                                "Lifecycle": "AVAILABLE",
                                "FileSystemPath": path,
                                "DataRepositoryPath": uri,
                                "BatchImportMetaDataOnCreate": True,
                                "S3": {"AutoImportPolicy": events, "AutoExportPolicy": events},
                            }
                        ]
                    }

                # 24.x results admission inspects the exact results prefix.
                def get_bucket_location(self, Bucket):
                    _ = Bucket
                    return {"LocationConstraint": "us-west-2"}

                def list_objects_v2(self, Bucket, Prefix, MaxKeys=1000):
                    _ = (Bucket, Prefix, MaxKeys)
                    return {"KeyCount": 0, "IsTruncated": False}

                def describe_route_tables(self, Filters):
                    _ = Filters
                    return {
                        "RouteTables": [
                            {
                                "Associations": [{"Main": True}],
                                "Routes": [
                                    {
                                        "DestinationCidrBlock": "0.0.0.0/0",
                                        "GatewayId": "igw-123",
                                        "State": "active",
                                    }
                                ],
                            }
                        ]
                    }

            shared_client = FakeSharedClient()
            self._clients = {
                "ec2": shared_client,
                "iam": shared_client,
                "budgets": shared_client,
                "dynamodb": shared_client,
                "s3": shared_client,
                "secretsmanager": shared_client,
                "sns": shared_client,
                "scheduler": shared_client,
                "pricing": shared_client,
                "fsx": shared_client,
            }

        def client(self, service_name: str, **_kwargs):
            return self._clients[service_name]

    aws_ctx_instance = FakeAWSContext()

    def fake_build(_cls, region_az: str, profile: str | None = None):
        assert region_az == "us-west-2d"
        assert profile == "daylily"
        return aws_ctx_instance

    def fake_prompt(label: str, default=None):
        _ = default
        records["prompt_labels"].append(label)
        records["events"].append(("prompt", label))
        answers = {
            "Sequencing data input S3 URI": "s3://example-sequencing/basecalls/",
            "Max 8xlarge count": "8",
            "Max 96-vCPU local-NVMe count": "9",
            "Max 128xlarge count": "12",
            "Max 192xlarge count": "19",
            "Max 384xlarge count": "38",
            "Budget email": "johnm@staff.example.invalid",
            "Budget amount": "200",
            "Global budget amount": "200",
            "Allowed budget users": "root",
            "Cost center name": "bjuice",
            "Cost center monthly cap (USD)": "200",
            "Cost center allowed users (comma-separated)": "ubuntu",
            "DRAGEN PCluster AMI (leave blank to skip)": "",
            "Heartbeat email": "johnm@staff.example.invalid",
            "Heartbeat schedule": "rate(60 minutes)",
            "Heartbeat scheduler role ARN (leave blank to skip)": "",
            "Enable detailed monitoring": "false",
            "Delete local root": "true",
            "Spot allocation strategy": "price-capacity-optimized",
            "Enter selection number": "1",
        }
        return answers[label]

    def fake_run_preflight(report: PreflightReport, **kwargs):
        # The head node SSH step only reads a local file, so run it for real. A
        # create that left it out of the pipeline must not look protected.
        for step in kwargs.get("steps") or []:
            if getattr(step, "__name__", "") == "headnode_ssh_preflight":
                report = step(report)
        report.checks.append(
            CheckResult(
                id="s3.role_config",
                status=CheckStatus.PASS,
                details={
                    "roles": {
                        "reference": {
                            "uri": "s3://dayoa-references",
                            "bucket": "dayoa-references",
                            "prefix": "",
                        },
                        "control_data": {
                            "uri": "s3://dayoa-control-data",
                            "bucket": "dayoa-control-data",
                            "prefix": "",
                        },
                        "staging": {
                            "uri": "s3://example-sequencing/staged_external_data/",
                            "bucket": "example-sequencing",
                            "prefix": "staged_external_data",
                        },
                        "export_destination": {
                            "uri": "s3://example-sequencing/derived/",
                            "bucket": "example-sequencing",
                            "prefix": "derived",
                        },
                    }
                },
            )
        )
        return report

    def fake_phase(title: str):
        records["events"].append(("phase", title))

    def fake_success_panel(title: str, body: str):
        records["events"].append(("success_panel", title))
        records["success_panel"] = (title, body)

    def fake_error_panel(title: str, body: str):
        records["events"].append(("error_panel", title))
        records["error_panel"] = (title, body)

    def fake_echo(message: str):
        records["echoes"].append(message)

    def fake_create_cluster(*_args, **_kwargs):
        records["events"].append(("create_cluster", None))
        return SimpleNamespace(success=True, returncode=0, stderr="", message="", json_body={})

    def fake_resolve_scheduler_role(*_args, **kwargs):
        records["events"].append(("resolve_scheduler_role", None))
        records["resolve_scheduler_role_kwargs"] = kwargs
        return (
            "arn:aws:iam::123456789012:role/eventbridge-scheduler-to-sns",
            "existing_role:eventbridge-scheduler-to-sns",
        )

    def fake_ensure_global_budget(*_args, **kwargs):
        records["events"].append(("ensure_global_budget", None))
        records["global_budget_kwargs"] = kwargs
        return "daylily-global"

    def fake_ensure_cluster_budget(*_args, **kwargs):
        records["events"].append(("ensure_cluster_budget", None))
        records["cluster_budget_kwargs"] = kwargs
        return kwargs.get("cluster_name") or "example-cluster"

    def fake_ensure_heartbeat(*_args, **kwargs):
        records["events"].append(("ensure_heartbeat", None))
        records["heartbeat_kwargs"] = kwargs
        return SimpleNamespace(
            success=True,
            topic_arn="arn:aws:sns:us-west-2:123456789012:daylily",
            schedule_name="daylily-example-cluster-heartbeat",
            role_arn=kwargs["role_arn"],
        )

    def fake_write_next_run_template(_cfg, final_values, dest):
        records["next_run_values"] = dict(final_values)
        Path(dest).write_text("next-run\n", encoding="utf-8")
        return Path(dest)

    def fake_subprocess_run(cmd, **kwargs):
        _ = kwargs
        records["subprocess_calls"].append(list(cmd))
        if cmd == ["/bin/sh", "-lc", "command -v say >/dev/null 2>&1"]:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0 if say_available else 1,
                stdout="",
                stderr="",
            )
        if cmd == ["say", "Onward to daylily!"]:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout="",
                stderr="",
            )
        raise AssertionError(f"unexpected subprocess.run call: {cmd}")

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("DAY_CONTACT_EMAIL", "johnm@staff.example.invalid")
    monkeypatch.setattr("daylily_ec.resources.versioning.get_version", lambda: "16.1.85")
    monkeypatch.setattr(renderer, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(aws_context.AWSContext, "build", classmethod(fake_build))
    monkeypatch.setattr(triplets, "load_config", lambda _path: cfg)
    monkeypatch.setattr(create_cluster_module, "run_preflight", fake_run_preflight)
    monkeypatch.setattr(
        create_cluster_module,
        "should_abort",
        lambda report, **_kwargs: not report.passed,
    )

    def fake_ensure_pcluster_env_stack(*_args, **_kwargs):
        records["events"].append(("ensure_pcluster_env_stack", None))
        records["baseline_stack_calls"] += 1
        return SimpleNamespace(
            public_subnet_id="subnet-pub",
            private_subnet_id="subnet-priv",
            policy_arn="arn:policy:default",
            vpc_id="vpc-123",
        )

    monkeypatch.setattr(
        cloudformation,
        "ensure_pcluster_env_stack",
        fake_ensure_pcluster_env_stack,
    )
    monkeypatch.setattr(cloudformation, "derive_stack_name", lambda _region_az: "daylily-stack")
    monkeypatch.setattr(aws_ec2, "list_public_subnets", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(aws_ec2, "list_private_subnets", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        aws_ec2,
        "list_pcluster_tags_budget_policies",
        lambda *_args, **_kwargs: list(policy_candidates or []),
    )

    def fake_configure_headnode(**kwargs):
        records["events"].append(("configure_headnode", None))
        records["configure_headnode_kwargs"] = kwargs
        return True

    monkeypatch.setattr(
        create_cluster_module,
        "configure_headnode",
        fake_configure_headnode,
    )
    monkeypatch.setattr(
        create_cluster_module,
        "resolve_configured_headnode_repo_spec",
        lambda *, deploy_key_auth, source_ref: SimpleNamespace(
            url=(
                "git@github.com:Daylily-Informatics/daylily-ephemeral-cluster.git"
                if deploy_key_auth
                else "https://github.com/Daylily-Informatics/daylily-ephemeral-cluster.git"
            ),
            ref=source_ref if source_ref is not None else "16.1.85",
        ),
    )

    def fake_write_init_artifacts(
        cluster_name: str,
        run_id: str,
        template_yaml: str,
        substitutions: dict[str, str],
        *,
        post_substitution=None,
        **_kwargs,
    ):
        records["render_cluster_name"] = cluster_name
        records["render_run_id"] = run_id
        records["render_template_yaml"] = template_yaml
        records["render_substitutions"] = dict(substitutions)
        # Exercise the hook rather than bypassing it: IAM containment is applied
        # and verified there, so a stub that dropped it would hide a real create
        # failure behind a green test.
        rendered = "Region: us-west-2\n"
        if post_substitution is not None:
            rendered = post_substitution(rendered)
        records["render_document"] = rendered
        init_template = tmp_path / "init-template.yaml"
        init_template.write_text(rendered, encoding="utf-8")
        return (str(tmp_path / "cluster.yaml.init"), str(init_template))

    monkeypatch.setattr(renderer, "write_init_artifacts", fake_write_init_artifacts)

    def fake_apply_spot_prices(_init_template_path, cluster_yaml_path, *_args, **_kwargs):
        document = (
            """
Region: us-west-2
HeadNode:
  Networking:
    SubnetId: __HEAD_SUBNET__
  CustomActions:
    OnNodeStart:
      Script: s3://boot-config/install_slurm_job_submit_policy.sh
      Args:
        - us-west-2
        - s3://boot-config
  Iam:
    AdditionalIamPolicies:
      - Policy: arn:policy:default
Scheduling:
  Scheduler: slurm
  SlurmSettings:
    EnableMemoryBasedScheduling: false
    CustomSlurmSettings:
      - JobSubmitPlugins: lua
      - AccountingStoreFlags: job_comment
      - PrologFlags: Alloc
  SlurmQueues:
    - Name: i128
      JobExclusiveAllocation: false
      ComputeResources:
        - Name: price128
SharedStorage:
  - Name: fsx
    MountDir: /fsx
    StorageType: FsxLustre
    FsxLustreSettings:
      DataRepositoryAssociations:
        - Name: reference-data
          FileSystemPath: /references/
          DataRepositoryPath: s3://references/
        - Name: sequencing-run-data
          FileSystemPath: /sequencing_run_data/
          DataRepositoryPath: s3://example-sequencing/basecalls/
          BatchImportMetaDataOnCreate: true
          AutoImportPolicy: [NEW, CHANGED]
"""
        ).replace("__HEAD_SUBNET__", records["render_substitutions"]["REGSUB_PUB_SUBNET"])
        # 24.x startup contract: the results DRA and its cluster tags, built from
        # the same helpers create uses so this stub tracks that contract.
        from daylily_ec.results_binding import (
            RESULTS_DRA_NAME,
            RESULTS_EVENTS,
            RESULTS_STORAGE_MODE,
            RESULTS_STORAGE_TAG,
            results_paths,
        )

        parsed = yaml.safe_load(document)
        stub_cluster = records["render_cluster_name"]
        results_path, results_uri = results_paths(stub_cluster)
        parsed["SharedStorage"][0]["FsxLustreSettings"]["DataRepositoryAssociations"].insert(
            0,
            {
                "Name": RESULTS_DRA_NAME,
                "FileSystemPath": results_path,
                "DataRepositoryPath": results_uri,
                "BatchImportMetaDataOnCreate": True,
                "AutoExportPolicy": list(RESULTS_EVENTS),
                "AutoImportPolicy": list(RESULTS_EVENTS),
            },
        )
        parsed.setdefault("Tags", []).extend(
            [
                {"Key": "aws-parallelcluster-clustername", "Value": stub_cluster},
                {"Key": RESULTS_STORAGE_TAG, "Value": RESULTS_STORAGE_MODE},
            ]
        )
        document = yaml.safe_dump(parsed, sort_keys=False)
        # The real apply_spot_prices round-trips the init template through
        # ruamel, so a top-level Iam block survives into the cluster YAML.
        # Carry it across, or containment verification inspects a document this
        # stub invented rather than one derived from its input.
        init_path = Path(_init_template_path)
        if init_path.is_file():
            match = re.search(
                r"^Iam:\n(?:[ \t]+\S.*\n?)+",
                init_path.read_text(encoding="utf-8"),
                re.MULTILINE,
            )
            if match:
                document = document.rstrip("\n") + "\n" + match.group(0)
        Path(cluster_yaml_path).write_text(document, encoding="utf-8")
        return {
            "schema_version": "dyec.spot_price_summary.v1",
            "resources": [],
            "partitions": [
                {
                    "queue": "i128",
                    "min_instances": 0,
                    "max_instances": 1,
                    "raw_min_hourly_cost_without_limiter": 0.0,
                    "raw_max_hourly_cost_without_limiter": 0.0,
                    "max_reference_median_spot_price": 1.0,
                    "max_final_bid_usd_per_vcpu_hour": 0.0094,
                    "max_uncapped_pct_bid": 1.2,
                    "max_final_bid": 1.2,
                    "global_spot_max_cost": 7.5,
                    "write_spot_pricing_warn_threshold": 6.0,
                    "global_limiter_applied": False,
                    "warn_threshold_exceeded": False,
                    "reference_partitions": "i128",
                }
            ],
        }

    monkeypatch.setattr(spot_pricing, "apply_spot_prices", fake_apply_spot_prices)

    def fake_list_clusters(region: str, **kwargs):
        records["regional_cluster_list_calls"].append((region, kwargs))
        if regional_cluster_list_result is not None:
            return regional_cluster_list_result
        return SimpleNamespace(
            success=True,
            returncode=0,
            message="",
            json_body={"clusters": regional_clusters or []},
        )

    def fake_dry_run_create(_cluster_name, cluster_yaml_path, *_args, **_kwargs):
        records["dry_run_yaml"] = Path(cluster_yaml_path).read_text(encoding="utf-8")
        return SimpleNamespace(success=True, message="", stderr="")

    # The real FSx network functions call CloudFormation and EC2, and this
    # harness uses a profile name that exists on operator workstations. A create
    # test must never reach either of them.
    def fake_prepare_clients(cluster_yaml_path, **_kwargs):
        records["events"].append(("prepare_clients", None))
        if after_fsx_network is not None:
            after_fsx_network(cluster_yaml_path)
        return {"status": "PASS"}

    monkeypatch.setattr("daylily_ec.aws.fsx_network.prepare_clients", fake_prepare_clients)
    monkeypatch.setattr(
        "daylily_ec.aws.fsx_network.require_cluster",
        lambda **_kwargs: {"status": "PASS"},
    )
    monkeypatch.setattr(pcluster_runner, "list_clusters", fake_list_clusters)
    monkeypatch.setattr(pcluster_runner, "dry_run_create", fake_dry_run_create)
    monkeypatch.setattr(pcluster_runner, "should_break_after_dry_run", lambda: False)
    monkeypatch.setattr(pcluster_runner, "create_cluster", fake_create_cluster)

    def fake_wait_for_creation(*_args, **_kwargs):
        records["events"].append(("wait_for_creation", None))
        return SimpleNamespace(
            success=True,
            elapsed_seconds=125.0,
            final_status="CREATE_COMPLETE",
            error="",
            head_node_ip=head_node_ip,
            head_node_instance_id="i-abc123",
        )

    monkeypatch.setattr(pcluster_monitor, "wait_for_creation", fake_wait_for_creation)
    import daylily_ec.aws.ssm as aws_ssm

    monkeypatch.setattr(aws_ssm, "wait_for_ssm_online", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(aws_ssm, "resolve_remote_user", lambda *_args, **_kwargs: "ubuntu")
    monkeypatch.setattr(
        "daylily_ec.run_mounts.resolve_fsx_file_system_id", lambda *_a, **_k: STUB_FSX_ID
    )
    monkeypatch.setattr("daylily_ec.sequencing_data.wait_sequencing_association", lambda *_a, **_k: {"AssociationId": "dra-test", "Lifecycle": "AVAILABLE"})

    monkeypatch.setattr(aws_iam, "resolve_scheduler_role", fake_resolve_scheduler_role)
    monkeypatch.setattr(aws_heartbeat, "ensure_heartbeat", fake_ensure_heartbeat)
    monkeypatch.setattr(create_cluster_module.ui, "phase", fake_phase)
    monkeypatch.setattr(create_cluster_module.ui, "step", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(create_cluster_module.ui, "ok", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        create_cluster_module.ui,
        "warn",
        lambda message, *_args, **_kwargs: records["warnings"].append(message),
    )
    monkeypatch.setattr(
        create_cluster_module.ui,
        "info",
        lambda message, *_args, **_kwargs: records.setdefault("infos", []).append(message),
    )
    monkeypatch.setattr(
        create_cluster_module.ui,
        "detail",
        lambda key, value, *_args, **_kwargs: records["details"].append((key, value)),
    )
    monkeypatch.setattr(
        create_cluster_module.ui,
        "fail",
        lambda message, *_args, **_kwargs: records["failures"].append(message),
    )
    monkeypatch.setattr(create_cluster_module.ui, "success_panel", fake_success_panel)
    monkeypatch.setattr(create_cluster_module.ui, "error_panel", fake_error_panel)
    monkeypatch.setattr(create_cluster_module.typer, "prompt", fake_prompt)
    monkeypatch.setattr(create_cluster_module.typer, "echo", fake_echo)
    monkeypatch.setattr(create_cluster_module.subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(
        create_cluster_module,
        "estimate_idle_cluster_cost",
        lambda _client, **kwargs: (
            records.__setitem__("idle_cost_kwargs", kwargs)
            or IdleClusterCostEstimate(
                headnode_instance_type=kwargs["headnode_instance_type"],
                headnode_hourly_usd=Decimal("0.5292"),
                root_volume_type=kwargs["root_volume_type"],
                root_volume_gib=kwargs["root_volume_gib"],
                root_volume_hourly_usd=Decimal("0.0461"),
                fsx_deployment_type=kwargs["fsx_deployment_type"],
                fsx_capacity_gib=kwargs["fsx_capacity_gib"],
                fsx_throughput_mbps_per_tib=kwargs["fsx_throughput_mbps_per_tib"],
                fsx_hourly_usd=Decimal("1.3808"),
                public_ipv4_hourly_usd=Decimal("0.005"),
            )
        ),
    )
    monkeypatch.setattr(triplets, "write_next_run_template", fake_write_next_run_template)

    def fake_write_state_record(state):
        records.setdefault("state_records", []).append(state)
        outcome = getattr(state.slurm_accounting_outcome, "value", "")
        records["events"].append(("write_state_record", outcome))
        return tmp_path / f"{state.cluster_name}.json"

    monkeypatch.setattr(state_store, "write_state_record", fake_write_state_record)
    monkeypatch.setattr(create_cluster_module, "write_state_record", fake_write_state_record)
    monkeypatch.setattr(
        create_cluster_module,
        "_noop_heartbeat_result",
        lambda: SimpleNamespace(
            success=False,
            topic_arn="",
            schedule_name="",
            role_arn="",
            error="skipped",
        ),
    )
    monkeypatch.setattr(
        create_cluster_module,
        "publish_cluster_boot_config",
        lambda _s3_client, *, cluster_boot_s3_uri, source_dir: (
            records["boot_config_publishes"].append((cluster_boot_s3_uri, str(source_dir)))
            or [f"{cluster_boot_s3_uri}/post_install_ubuntu_combined.sh"]
        ),
    )

    import daylily_ec.aws.budgets as budgets
    import daylily_ec.aws.cost_centers as cost_centers

    monkeypatch.setattr(budgets, "ensure_global_budget", fake_ensure_global_budget)
    monkeypatch.setattr(budgets, "ensure_cluster_budget", fake_ensure_cluster_budget)

    def fake_ensure_active_cost_center(_dynamodb_client, name, **kwargs):
        records["cost_center_kwargs"] = {"name": name, **kwargs}
        records["events"].append(("ensure_active_cost_center", name))
        return SimpleNamespace(name=name), True

    monkeypatch.setattr(
        cost_centers,
        "ensure_active_cost_center",
        fake_ensure_active_cost_center,
    )

    if postcreate_result is not None:
        import daylily_ec.workflow.postcreate_slurm_accounting as postcreate_module

        def fake_run_postcreate(**kwargs):
            records["events"].append(("run_postcreate_slurm_accounting", None))
            records["postcreate_kwargs"] = kwargs
            return postcreate_result

        def fake_write_accounting_receipt(receipt, *, cluster_name, run_id):
            records["events"].append(("write_slurm_accounting_receipt", None))
            records["accounting_receipt"] = receipt
            return tmp_path / f"slurm_accounting_{cluster_name}_{run_id}.json"

        monkeypatch.setattr(
            postcreate_module,
            "run_postcreate_slurm_accounting",
            fake_run_postcreate,
        )
        monkeypatch.setattr(
            state_store,
            "write_slurm_accounting_receipt",
            fake_write_accounting_receipt,
        )

    records["rc"] = create_cluster_module.run_create_workflow(
        "us-west-2d",
        profile="daylily",
        config_path=str(tmp_path / "config.yaml"),
        non_interactive=not interactive,
        **(run_kwargs or {}),
    )
    return records
