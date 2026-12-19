"""Tests for daylily_ec.aws.s3 — S3 bucket discovery, selection, verification."""

from __future__ import annotations

import io
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from daylily_ec.aws.s3 import (
    BUCKET_NAME_FILTER,
    DEFAULT_REFERENCE_VERSION,
    ROLE_CONTROL_DATA,
    ROLE_EXPORT_DESTINATION,
    ROLE_REFERENCE,
    ROLE_SEQUENCING,
    ROLE_STAGING,
    _resolve_bucket_region,
    _standard_s3_config,
    bucket_url,
    list_candidate_buckets,
    list_role_candidate_uris,
    make_s3_bucket_preflight_step,
    normalize_role_s3_uri,
    role_prefix_key,
    verify_reference_bundle,
    verify_s3_roles,
)
from daylily_ec.aws.s3_presign import (
    MAX_PRESIGN_EXPIRATION_SECONDS,
    parse_s3_object_uri,
    presign_get_object,
)
from daylily_ec.state.models import CheckResult, CheckStatus, PreflightReport


def test_dyec_python_source_has_no_s3_object_delete_calls() -> None:
    """DYEC may export S3 objects, but it never deletes S3 objects."""

    repo_root = Path(__file__).resolve().parents[1]
    offenders = []
    forbidden_fragments = (
        ".delete_object(",
        ".delete_objects(",
        "aws s3 rm ",
        "aws s3api delete-object",
    )
    for source_root in (repo_root / "daylily_ec", repo_root / "bin"):
        for pattern in ("*.py", "*.sh"):
            for path in source_root.rglob(pattern):
                text = path.read_text(encoding="utf-8")
                if any(fragment in text for fragment in forbidden_fragments):
                    offenders.append(str(path.relative_to(repo_root)))
    assert offenders == []


def test_current_s3_policy_documents_never_grant_s3_deletion() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    policy_paths = []
    for root in (
        repo_root / "bin",
        repo_root / "config",
        repo_root / "daylily_ec" / "resources" / "payload",
    ):
        for path in root.rglob("*.json"):
            text = path.read_text(encoding="utf-8")
            if '"Statement"' not in text:
                continue
            payload = json.loads(text)
            if isinstance(payload, dict) and isinstance(payload.get("Statement"), list):
                policy_paths.append(path)

    assert policy_paths
    indirect_delete_actions = {
        "s3:ReplicateDelete",
        "s3:PutLifecycleConfiguration",
        "s3:CreateJob",
    }
    required_wildcard_denies = {"s3:Delete*", *indirect_delete_actions}
    for path in policy_paths:
        payload = json.loads(path.read_text(encoding="utf-8"))
        global_denies: set[str] = set()
        for statement in payload["Statement"]:
            actions = statement.get("Action", [])
            if isinstance(actions, str):
                actions = [actions]
            if statement.get("Effect") == "Deny" and statement.get("Resource") == "*":
                global_denies.update(actions)
        for statement in payload["Statement"]:
            if statement.get("Effect") != "Allow":
                continue
            actions = statement.get("Action", [])
            if isinstance(actions, str):
                actions = [actions]
            assert not any(action.startswith("s3:Delete") for action in actions), path
            assert indirect_delete_actions.isdisjoint(actions), path
            if "s3:*" in actions:
                assert required_wildcard_denies.issubset(global_denies), path

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_s3_client(
    buckets: list[str] | None = None,
    locations: dict[str, str | None] | None = None,
):
    """Build a mock S3 client.

    *buckets* is a list of bucket names returned by ``list_buckets``.
    *locations* maps bucket_name → LocationConstraint value (None means us-east-1).
    """
    locs = locations or {}
    client = MagicMock()
    client.list_buckets.return_value = {
        "Buckets": [{"Name": n} for n in (buckets or [])],
    }

    def fake_get_location(Bucket: str):
        if Bucket in locs:
            return {"LocationConstraint": locs[Bucket]}
        return {"LocationConstraint": None}

    client.get_bucket_location = MagicMock(side_effect=fake_get_location)
    return client


def _make_aws_ctx(
    buckets: list[str] | None = None,
    locations: dict[str, str | None] | None = None,
    region: str = "us-west-2",
):
    """Build a fake AWSContext with a mock S3 client."""
    s3_client = _make_s3_client(buckets, locations)
    ctx = MagicMock()
    ctx.region = region
    ctx.client = MagicMock(return_value=s3_client)
    return ctx


def _make_reference_s3_client(
    *,
    bucket_exists: bool = True,
    version: str | None = "0.7.131c",
    missing_prefixes: set[str] | None = None,
):
    client = MagicMock()
    client.get_bucket_location.return_value = {"LocationConstraint": "us-west-2"}
    if bucket_exists:
        client.head_bucket.return_value = {}
    else:
        client.head_bucket.side_effect = Exception("missing bucket")

    if version is None:
        client.get_object.side_effect = Exception("missing version marker")
    else:
        client.get_object.return_value = {"Body": io.BytesIO(version.encode("utf-8"))}

    missing = missing_prefixes or set()

    def fake_list_objects_v2(*, Bucket: str, Prefix: str, MaxKeys: int):
        if Prefix in missing:
            return {}
        return {"Contents": [{"Key": f"{Prefix}example"}]}

    client.list_objects_v2.side_effect = fake_list_objects_v2
    return client


def _make_role_discovery_s3_client(
    *,
    buckets: list[str],
    locations: dict[str, str | None],
    existing_prefixes: set[tuple[str, str]],
    version_by_bucket_key: dict[tuple[str, str], str] | None = None,
):
    client = _make_s3_client(buckets=buckets, locations=locations)
    versions = version_by_bucket_key or {}
    client.head_bucket.return_value = {}

    def fake_get_object(*, Bucket: str, Key: str):
        key = (Bucket, Key)
        if key not in versions:
            raise Exception("missing object")
        return {"Body": io.BytesIO(versions[key].encode("utf-8"))}

    def fake_list_objects_v2(*, Bucket: str, Prefix: str, MaxKeys: int):
        _ = MaxKeys
        if (Bucket, Prefix) in existing_prefixes:
            return {"Contents": [{"Key": f"{Prefix}example"}]}
        return {}

    client.get_object.side_effect = fake_get_object
    client.list_objects_v2.side_effect = fake_list_objects_v2
    return client


def _role_values() -> dict[str, str]:
    return {
        ROLE_SEQUENCING: "s3://example-sequencing-data/basecalls/",
        ROLE_REFERENCE: "s3://dayoa-reference/references/",
        ROLE_CONTROL_DATA: "s3://dayoa-control/control/",
        ROLE_STAGING: "s3://example-sequencing-data/staged_external_data/",
        ROLE_EXPORT_DESTINATION: "s3://example-sequencing-data/derived/",
    }


class TestS3ObjectPresign:
    def test_parse_requires_one_exact_object(self):
        assert parse_s3_object_uri("s3://bucket/reports/final.html") == (
            "bucket",
            "reports/final.html",
            "s3://bucket/reports/final.html",
        )

        for invalid in (
            "",
            "https://bucket/reports/final.html",
            "s3://bucket/",
            "s3://bucket/reports/",
            "s3://bucket/reports/final.html?versionId=one",
            "s3://bucket/reports/final.html#fragment",
        ):
            with pytest.raises(ValueError):
                parse_s3_object_uri(invalid)

    def test_presign_verifies_object_and_caps_lifetime(self):
        client = MagicMock()
        client.head_object.return_value = {
            "ContentLength": 1234,
            "ContentType": "text/html",
            "ETag": '"abc"',
            "LastModified": datetime(2026, 8, 24, 5, 0, tzinfo=timezone.utc),
        }
        client.generate_presigned_url.return_value = "https://signed.example/report"

        payload = presign_get_object(
            s3_client=client,
            s3_uri="s3://bucket/reports/final.html",
            expires_in_seconds=MAX_PRESIGN_EXPIRATION_SECONDS,
            generated_at=datetime(2026, 8, 24, 6, 0, tzinfo=timezone.utc),
        )

        client.head_object.assert_called_once_with(
            Bucket="bucket",
            Key="reports/final.html",
        )
        client.generate_presigned_url.assert_called_once_with(
            "get_object",
            Params={"Bucket": "bucket", "Key": "reports/final.html"},
            ExpiresIn=604800,
            HttpMethod="GET",
        )
        assert payload["schema_version"] == "dyec.aws_s3_presign.v1"
        assert payload["expires_at"] == "2026-08-31T06:00:00Z"
        assert payload["object"]["content_length"] == 1234
        assert payload["url"] == "https://signed.example/report"

    @pytest.mark.parametrize("expires_in_seconds", [0, 604801])
    def test_presign_rejects_out_of_range_lifetime(self, expires_in_seconds):
        with pytest.raises(ValueError):
            presign_get_object(
                s3_client=MagicMock(),
                s3_uri="s3://bucket/reports/final.html",
                expires_in_seconds=expires_in_seconds,
            )

    @pytest.mark.parametrize("expires_in_seconds", [True, 1.5])
    def test_presign_rejects_non_integer_lifetime(self, expires_in_seconds):
        with pytest.raises(TypeError):
            presign_get_object(
                s3_client=MagicMock(),
                s3_uri="s3://bucket/reports/final.html",
                expires_in_seconds=expires_in_seconds,
            )


# ---------------------------------------------------------------------------
# _resolve_bucket_region
# ---------------------------------------------------------------------------


class TestResolveBucketRegion:
    def test_none_means_us_east_1(self):
        client = MagicMock()
        client.get_bucket_location.return_value = {"LocationConstraint": None}
        assert _resolve_bucket_region(client, "b") == "us-east-1"

    def test_explicit_region(self):
        client = MagicMock()
        client.get_bucket_location.return_value = {"LocationConstraint": "eu-west-1"}
        assert _resolve_bucket_region(client, "b") == "eu-west-1"

    def test_api_error_returns_none(self):
        client = MagicMock()
        client.get_bucket_location.side_effect = Exception("denied")
        assert _resolve_bucket_region(client, "b") is None


# ---------------------------------------------------------------------------
# list_candidate_buckets
# ---------------------------------------------------------------------------


class TestListCandidateBuckets:
    def test_filters_by_name_and_region(self):
        ctx = _make_aws_ctx(
            buckets=[
                "my-omics-analysis-us-west-2",
                "other-bucket",
                "dev-omics-analysis-us-east-1",
            ],
            locations={
                "my-omics-analysis-us-west-2": "us-west-2",
                "other-bucket": "us-west-2",
                "dev-omics-analysis-us-east-1": "us-east-1",
            },
            region="us-west-2",
        )
        result = list_candidate_buckets(ctx)
        assert result == ["my-omics-analysis-us-west-2"]

    def test_discovery_disables_s3_accelerate(self):
        ctx = _make_aws_ctx(
            buckets=["my-omics-analysis-us-west-2"],
            locations={"my-omics-analysis-us-west-2": "us-west-2"},
            region="us-west-2",
        )

        list_candidate_buckets(ctx)

        assert ctx.client.call_args.kwargs["config"].s3["use_accelerate_endpoint"] is False

    def test_none_location_maps_to_us_east_1(self):
        ctx = _make_aws_ctx(
            buckets=["prod-omics-analysis-global"],
            locations={"prod-omics-analysis-global": None},
            region="us-east-1",
        )
        result = list_candidate_buckets(ctx)
        assert result == ["prod-omics-analysis-global"]

    def test_no_matching_buckets(self):
        ctx = _make_aws_ctx(buckets=["unrelated-bucket"], region="us-west-2")
        assert list_candidate_buckets(ctx) == []

    def test_empty_bucket_list(self):
        ctx = _make_aws_ctx(buckets=[], region="us-west-2")
        assert list_candidate_buckets(ctx) == []

    def test_api_error_returns_empty(self):
        ctx = MagicMock()
        ctx.region = "us-west-2"
        s3_client = MagicMock()
        s3_client.list_buckets.side_effect = Exception("access denied")
        ctx.client.return_value = s3_client
        assert list_candidate_buckets(ctx) == []

    def test_target_region_override(self):
        ctx = _make_aws_ctx(
            buckets=["omics-analysis-eu"],
            locations={"omics-analysis-eu": "eu-west-1"},
            region="us-west-2",
        )
        result = list_candidate_buckets(ctx, target_region="eu-west-1")
        assert result == ["omics-analysis-eu"]

    def test_results_sorted(self):
        ctx = _make_aws_ctx(
            buckets=["z-omics-analysis", "a-omics-analysis"],
            locations={
                "z-omics-analysis": "us-west-2",
                "a-omics-analysis": "us-west-2",
            },
            region="us-west-2",
        )
        assert list_candidate_buckets(ctx) == [
            "a-omics-analysis",
            "z-omics-analysis",
        ]

    def test_bucket_name_filter_constant(self):
        assert BUCKET_NAME_FILTER == "omics-analysis"


class TestListRoleCandidateUris:
    def test_reference_candidates_require_role_contract(self):
        buckets = [
            "example-reference",
            "legacy-omics-analysis-us-west-2",
            "other-region-references",
        ]
        reference_prefixes = {
            ("example-reference", "genomic_data/organism_references/H_sapiens/hg38/"),
            ("example-reference", "genomic_data/organism_annotations/H_sapiens/hg38/"),
            ("example-reference", "runtime_assets/cluster_boot_config/"),
            ("example-reference", "runtime_assets/cached_envs/"),
            ("example-reference", "runtime_assets/tool_specific_resources/"),
            ("example-reference", "runtime_assets/budget_tags/"),
        }
        client = _make_role_discovery_s3_client(
            buckets=buckets,
            locations={
                "example-reference": "us-west-2",
                "legacy-omics-analysis-us-west-2": "us-west-2",
                "other-region-references": "us-east-1",
            },
            existing_prefixes=reference_prefixes,
            version_by_bucket_key={
                ("example-reference", "s3_reference_data_version.info"): (
                    DEFAULT_REFERENCE_VERSION
                ),
                ("legacy-omics-analysis-us-west-2", "s3_reference_data_version.info"): "old",
                ("other-region-references", "s3_reference_data_version.info"): (
                    DEFAULT_REFERENCE_VERSION
                ),
            },
        )
        ctx = MagicMock(region="us-west-2")
        ctx.client.return_value = client

        result = list_role_candidate_uris(ctx, role=ROLE_REFERENCE)

        assert result == ["s3://example-reference/"]

    def test_control_data_candidates_require_control_prefix(self):
        client = _make_role_discovery_s3_client(
            buckets=["example-control", "empty-control-data-usw2"],
            locations={
                "example-control": "us-west-2",
                "empty-control-data-usw2": "us-west-2",
            },
            existing_prefixes={
                ("example-control", "genomic_data/organism_reads/"),
            },
        )
        ctx = MagicMock(region="us-west-2")
        ctx.client.return_value = client

        result = list_role_candidate_uris(ctx, role=ROLE_CONTROL_DATA)

        assert result == ["s3://example-control/"]

    def test_staging_candidates_require_sequencing_data_staged_external_data(self):
        client = _make_role_discovery_s3_client(
            buckets=[
                "example-staging",
                "example-sequencing-data",
                "unrelated-bucket",
            ],
            locations={
                "example-staging": "us-west-2",
                "example-sequencing-data": "us-west-2",
                "unrelated-bucket": "us-west-2",
            },
            existing_prefixes={
                ("example-staging", "staged_external_data/"),
                ("example-sequencing-data", "data/staged_sample_data/"),
                ("example-sequencing-data", "staged_external_data/"),
            },
        )
        ctx = MagicMock(region="us-west-2")
        ctx.client.return_value = client

        result = list_role_candidate_uris(ctx, role=ROLE_STAGING)

        assert result == [
            "s3://example-sequencing-data/staged_external_data/",
        ]

    def test_export_destination_candidates_require_sequencing_data_derived(self):
        client = _make_role_discovery_s3_client(
            buckets=[
                "daylily-dayoa-analysis-results-usw2",
                "example-sequencing-data",
                "other-sequencing-data",
            ],
            locations={
                "daylily-dayoa-analysis-results-usw2": "us-west-2",
                "example-sequencing-data": "us-west-2",
                "other-sequencing-data": "us-west-2",
            },
            existing_prefixes={
                ("daylily-dayoa-analysis-results-usw2", "derived/"),
                ("example-sequencing-data", "derived/"),
            },
        )
        ctx = MagicMock(region="us-west-2")
        ctx.client.return_value = client

        result = list_role_candidate_uris(ctx, role=ROLE_EXPORT_DESTINATION)

        assert result == ["s3://example-sequencing-data/derived/"]

    def test_unsupported_role_fails(self):
        ctx = MagicMock(region="us-west-2")

        try:
            list_role_candidate_uris(ctx, role="runtime_assets")
        except ValueError as exc:
            assert "Unsupported S3 role" in str(exc)
        else:
            raise AssertionError("expected unsupported role to fail")


# ---------------------------------------------------------------------------
# explicit role URI validation
# ---------------------------------------------------------------------------


class TestExplicitRoleUris:
    def test_normalize_bucket_and_prefix(self):
        spec = normalize_role_s3_uri("s3://bucket-a/references", role=ROLE_REFERENCE)

        assert spec.role == ROLE_REFERENCE
        assert spec.uri == "s3://bucket-a/references/"
        assert spec.bucket == "bucket-a"
        assert spec.prefix == "references"

    def test_normalize_bare_bucket_value(self):
        spec = normalize_role_s3_uri("bucket-a/references", role=ROLE_REFERENCE)

        assert spec.uri == "s3://bucket-a/references/"
        assert role_prefix_key(spec, "runtime_assets/cached_envs/") == (
            "references/runtime_assets/cached_envs/"
        )

    def test_rejects_missing_and_non_s3_values(self):
        for value in ("", "https://bucket/key"):
            try:
                normalize_role_s3_uri(value, role=ROLE_REFERENCE)
            except ValueError as exc:
                assert ROLE_REFERENCE in str(exc)
            else:
                raise AssertionError(f"expected ValueError for {value!r}")

    @patch("daylily_ec.aws.s3._reference_role_s3_client")
    def test_verify_s3_roles_checks_required_role_prefixes(self, mock_client_factory):
        client = _make_reference_s3_client()
        mock_client_factory.return_value = client

        ok, details = verify_s3_roles(_role_values(), profile="prof", region="us-west-2")

        assert ok is True, details
        assert details["roles"][ROLE_REFERENCE]["uri"] == "s3://dayoa-reference/references/"
        assert details["buckets"] == [
            "dayoa-control",
            "dayoa-reference",
            "example-sequencing-data",
        ]
        assert client.get_object.call_args_list[0].kwargs == {
            "Bucket": "dayoa-reference",
            "Key": "references/s3_reference_data_version.info",
        }
        checked_prefixes = [call.kwargs["Prefix"] for call in client.list_objects_v2.call_args_list]
        assert "references/genomic_data/organism_references/H_sapiens/hg38/" in checked_prefixes
        assert "references/runtime_assets/cached_envs/" in checked_prefixes
        assert "control/genomic_data/organism_reads/" in checked_prefixes
        assert "staged_external_data/" in checked_prefixes
        assert "basecalls/" in checked_prefixes
        assert "derived/" in checked_prefixes
        assert client.put_object.call_count == 0
        assert client.delete_object.call_count == 0
        assert details["capability_boundary"] == {
            "preflight_is_read_only": True,
            "s3_put_capability_proven_by": "successful FSx export task and receipt",
            "s3_delete_actions_supported": False,
        }

    @patch("daylily_ec.aws.s3._reference_role_s3_client")
    def test_verify_s3_roles_rejects_bad_explicit_staging_prefix(self, mock_client_factory):
        client = _make_reference_s3_client()
        mock_client_factory.return_value = client
        values = _role_values()
        values[ROLE_STAGING] = "s3://example-sequencing-data/staging/"

        ok, details = verify_s3_roles(values, profile="prof", region="us-west-2")

        assert ok is False
        assert any("staging: URI prefix must be exactly" in issue for issue in details["issues"])

    @patch("daylily_ec.aws.s3._reference_role_s3_client")
    def test_verify_s3_roles_rejects_bad_explicit_export_bucket(self, mock_client_factory):
        client = _make_reference_s3_client()
        mock_client_factory.return_value = client
        values = _role_values()
        values[ROLE_EXPORT_DESTINATION] = "s3://dayoa-results/derived/"

        ok, details = verify_s3_roles(values, profile="prof", region="us-west-2")

        assert ok is False
        assert any(
            "export_destination: bucket name must contain" in issue for issue in details["issues"]
        )

    @patch("daylily_ec.aws.s3._reference_role_s3_client")
    def test_verify_s3_roles_does_not_mutate_to_probe_export_write_access(
        self, mock_client_factory
    ):
        client = _make_reference_s3_client()
        client.put_object.side_effect = Exception("AccessDenied")
        mock_client_factory.return_value = client

        ok, details = verify_s3_roles(_role_values(), profile="prof", region="us-west-2")

        assert ok is True, details
        assert details["issues"] == []
        client.put_object.assert_not_called()
        client.delete_object.assert_not_called()

    def test_verify_s3_roles_rejects_overlapping_role_prefixes(self):
        values = _role_values()
        values[ROLE_REFERENCE] = "s3://same-bucket/data/"
        values[ROLE_CONTROL_DATA] = "s3://same-bucket/data/reads/"

        ok, details = verify_s3_roles(values)

        assert ok is False
        assert "must not overlap" in details["issues"][0]


# ---------------------------------------------------------------------------
# verify_reference_bundle
# ---------------------------------------------------------------------------


class TestVerifyReferenceBundle:
    @patch("daylily_ec.aws.s3._reference_role_s3_client")
    def test_success(self, mock_client_factory):
        mock_client_factory.return_value = _make_reference_s3_client()

        assert verify_reference_bundle("my-bucket", profile="prof", region="us-west-2")
        mock_client_factory.assert_called_once_with(profile="prof", region="us-west-2")

    @patch("daylily_ec.aws.s3._reference_role_s3_client")
    def test_failure_when_required_prefix_missing(self, mock_client_factory):
        mock_client_factory.return_value = _make_reference_s3_client(
            missing_prefixes={"runtime_assets/cluster_boot_config/"},
        )

        assert not verify_reference_bundle("bad-bucket")

    @patch("daylily_ec.aws.s3._reference_role_s3_client")
    def test_failure_when_version_marker_missing(self, mock_client_factory):
        mock_client_factory.return_value = _make_reference_s3_client(version=None)

        assert not verify_reference_bundle("any-bucket")

    @patch("daylily_ec.aws.s3._reference_role_s3_client")
    def test_failure_when_bucket_missing(self, mock_client_factory):
        mock_client_factory.return_value = _make_reference_s3_client(bucket_exists=False)

        assert not verify_reference_bundle("bucket")

    @patch("daylily_ec.aws.s3._reference_role_s3_client")
    def test_no_profile_no_region(self, mock_client_factory):
        mock_client_factory.return_value = _make_reference_s3_client()

        verify_reference_bundle("bucket")
        mock_client_factory.assert_called_once_with(profile="", region="")


class TestStandardS3Config:
    def test_disables_accelerate_endpoint(self):
        assert _standard_s3_config().s3["use_accelerate_endpoint"] is False


# ---------------------------------------------------------------------------
# bucket_url
# ---------------------------------------------------------------------------


class TestBucketUrl:
    def test_format(self):
        assert bucket_url("my-bucket") == "s3://my-bucket"

    def test_empty(self):
        assert bucket_url("") == "s3://"


# ---------------------------------------------------------------------------
# make_s3_bucket_preflight_step
# ---------------------------------------------------------------------------


class TestMakeS3BucketPreflightStep:
    @patch("daylily_ec.aws.s3.verify_s3_roles")
    def test_full_success(self, mock_verify):
        mock_verify.return_value = (
            True,
            {
                "roles": {
                    role: {
                        "uri": value if value.endswith("/") else f"{value}/",
                        "bucket": value.split("/")[2],
                        "prefix": "",
                    }
                    for role, value in _role_values().items()
                },
                "buckets": [
                    "dayoa-control",
                    "dayoa-reference",
                    "example-sequencing-data",
                ],
                "issues": [],
            },
        )
        ctx = _make_aws_ctx(region="us-west-2")
        step = make_s3_bucket_preflight_step(
            ctx,
            profile="myprof",
            sequencing_data_s3_uri=_role_values()[ROLE_SEQUENCING],
            reference_s3_uri=_role_values()[ROLE_REFERENCE],
            control_data_s3_uri=_role_values()[ROLE_CONTROL_DATA],
            stage_s3_uri=_role_values()[ROLE_STAGING],
            export_destination_s3_uri=_role_values()[ROLE_EXPORT_DESTINATION],
        )
        report = PreflightReport(region="us-west-2")
        report = step(report)

        assert len(report.checks) == 2
        assert report.checks[0].id == "s3.role_config"
        assert report.checks[0].status == CheckStatus.PASS
        assert report.checks[1].id == "s3.role_verify"
        assert report.checks[1].status == CheckStatus.PASS
        mock_verify.assert_called_once_with(_role_values(), profile="myprof", region="us-west-2")

    def test_missing_role_config_fails(self):
        ctx = _make_aws_ctx(region="us-west-2")
        step = make_s3_bucket_preflight_step(ctx)
        report = PreflightReport(region="us-west-2")
        report = step(report)

        assert len(report.checks) == 1
        assert report.checks[0].id == "s3.role_config"
        assert report.checks[0].status == CheckStatus.FAIL
        assert "explicit reference_s3_uri" in report.checks[0].remediation

    @patch("daylily_ec.aws.s3.verify_s3_roles")
    def test_verification_failure_hard_gate(self, mock_verify):
        mock_verify.return_value = (
            False,
            {
                "roles": {
                    role: {
                        "uri": value if value.endswith("/") else f"{value}/",
                        "bucket": value.split("/")[2],
                        "prefix": "",
                    }
                    for role, value in _role_values().items()
                },
                "buckets": ["dayoa-reference"],
                "issues": ["reference: missing version marker"],
            },
        )
        ctx = _make_aws_ctx(region="us-west-2")
        step = make_s3_bucket_preflight_step(
            ctx,
            sequencing_data_s3_uri=_role_values()[ROLE_SEQUENCING],
            reference_s3_uri=_role_values()[ROLE_REFERENCE],
            control_data_s3_uri=_role_values()[ROLE_CONTROL_DATA],
            stage_s3_uri=_role_values()[ROLE_STAGING],
            export_destination_s3_uri=_role_values()[ROLE_EXPORT_DESTINATION],
        )
        report = PreflightReport(region="us-west-2")
        report = step(report)

        assert len(report.checks) == 2
        assert report.checks[0].status == CheckStatus.PASS
        assert report.checks[1].id == "s3.role_verify"
        assert report.checks[1].status == CheckStatus.FAIL
        assert not report.passed

    @patch("daylily_ec.aws.s3.verify_s3_roles")
    def test_preserves_existing_checks(self, mock_verify):
        mock_verify.return_value = (
            True,
            {
                "roles": {
                    role: {"uri": value, "bucket": value.split("/")[2], "prefix": ""}
                    for role, value in _role_values().items()
                },
                "buckets": [],
                "issues": [],
            },
        )
        ctx = _make_aws_ctx(region="us-west-2")
        step = make_s3_bucket_preflight_step(
            ctx,
            sequencing_data_s3_uri=_role_values()[ROLE_SEQUENCING],
            reference_s3_uri=_role_values()[ROLE_REFERENCE],
            control_data_s3_uri=_role_values()[ROLE_CONTROL_DATA],
            stage_s3_uri=_role_values()[ROLE_STAGING],
            export_destination_s3_uri=_role_values()[ROLE_EXPORT_DESTINATION],
        )
        report = PreflightReport(region="us-west-2")
        report.checks.append(CheckResult(id="prior.check", status=CheckStatus.PASS))
        report = step(report)

        assert len(report.checks) == 3
        assert report.checks[0].id == "prior.check"

    @patch("daylily_ec.aws.s3.verify_s3_roles")
    def test_uses_report_region(self, mock_verify):
        mock_verify.return_value = (
            True,
            {
                "roles": {
                    role: {"uri": value, "bucket": value.split("/")[2], "prefix": ""}
                    for role, value in _role_values().items()
                },
                "buckets": [],
                "issues": [],
            },
        )
        ctx = _make_aws_ctx(region="us-west-2")
        step = make_s3_bucket_preflight_step(
            ctx,
            sequencing_data_s3_uri=_role_values()[ROLE_SEQUENCING],
            reference_s3_uri=_role_values()[ROLE_REFERENCE],
            control_data_s3_uri=_role_values()[ROLE_CONTROL_DATA],
            stage_s3_uri=_role_values()[ROLE_STAGING],
            export_destination_s3_uri=_role_values()[ROLE_EXPORT_DESTINATION],
        )
        report = PreflightReport(region="eu-west-1")
        report = step(report)

        assert report.checks[0].status == CheckStatus.PASS
        mock_verify.assert_called_once_with(_role_values(), profile="", region="eu-west-1")

    def test_returns_callable(self):
        ctx = _make_aws_ctx()
        step = make_s3_bucket_preflight_step(ctx)
        assert callable(step)
