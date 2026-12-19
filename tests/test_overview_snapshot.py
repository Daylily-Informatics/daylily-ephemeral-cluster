from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal

import pytest

import daylily_ec.overview as overview_module
from daylily_ec.overview import (
    DefaultOverviewProvider,
    OverviewSnapshotError,
    SectionObservation,
    build_overview_snapshot,
    merge_overview_snapshots,
    validate_overview_snapshot,
)

NOW = datetime(2026, 9, 4, 14, 0, tzinfo=timezone.utc)
OBSERVED = "2026-09-04T14:00:00Z"


class FakeProvider:
    def __init__(self, *, burn_complete: bool = True) -> None:
        self.burn_complete = burn_complete
        self.calls: list[object] = []

    def collect_clusters(self):
        self.calls.append("clusters")
        return SectionObservation(
            "dyec --json pcluster list-clusters --profile daylily --region us-west-2",
            OBSERVED,
            True,
            {
                "active_cluster_count": 1,
                "clusters": [{"name": "pclu-19074", "status": "CREATE_COMPLETE"}],
            },
        )

    def collect_compute(self, cluster_names):
        self.calls.append(("compute", cluster_names))
        return SectionObservation(
            "dyec --json overview snapshot --profile daylily --region us-west-2",
            OBSERVED,
            True,
            {"live_compute_nodes": 2, "instances": []},
        )

    def collect_burn(self, cluster_names, compute):
        self.calls.append(("burn", cluster_names, compute.complete))
        components = {
            "ec2_headnode": "0.50" if self.burn_complete else None,
            "ec2_compute": "1.50" if self.burn_complete else None,
            "ebs": "0.10" if self.burn_complete else None,
            "fsx": "0.40" if self.burn_complete else None,
            "public_ipv4": "0.01" if self.burn_complete else None,
        }
        return SectionObservation(
            "dyec --json overview snapshot --profile daylily --region us-west-2",
            OBSERVED,
            self.burn_complete,
            {
                "currency": "USD",
                "cluster_burn_hourly_usd": "2.51" if self.burn_complete else None,
                "components": components,
                "exclusions": ["s3", "data_transfer", "nat", "cur_delayed_costs"],
            },
            () if self.burn_complete else ("ec2_compute_pricing_unavailable",),
        )

    def collect_cost_controls(self, cluster_names):
        self.calls.append(("cost_controls", cluster_names))
        return SectionObservation(
            "dyec --json cost-controls status --cluster pclu-19074",
            OBSERVED,
            True,
            {
                "clusters": [
                    {
                        "alerts": [
                            {
                                "code": "cluster_budget_exhausted",
                                "severity": "critical",
                                "message": "Budget pclu-19074: 100%",
                                "source_command": "dyec --json cost-controls status --cluster pclu-19074",
                            }
                        ]
                    }
                ]
            },
        )

    def collect_controllers(self, cluster_names):
        self.calls.append(("controllers", cluster_names))
        return SectionObservation(
            "dyec --json overview snapshot --profile daylily --region us-west-2",
            OBSERVED,
            True,
            {
                "clusters": [
                    {
                        "cluster": "pclu-19074",
                        "source_command": "dyec --json headnode dayoa-controllers --cluster pclu-19074",
                        "complete": True,
                        "reason_codes": [],
                        "data": {"unreceipted_live_controller_count": 1},
                    }
                ]
            },
        )

    def collect_quota(self):
        self.calls.append("quota")
        return SectionObservation(
            "dyec --json aws capacity-snapshot --profile daylily --region us-west-2",
            OBSERVED,
            True,
            {"quotas": [{"capacity_type": "SPOT", "used_vcpus": 90, "limit_vcpus": 100}]},
        )


def test_snapshot_has_typed_provenance_and_deterministic_alerts():
    provider = FakeProvider()
    payload = build_overview_snapshot(
        profile="daylily",
        region="us-west-2",
        label="UW2",
        provider=provider,
        now=NOW,
    )

    assert payload["schema_version"] == "dyec.overview.snapshot.v1"
    assert payload["ok"] is True
    assert payload["status"] == "complete"
    assert payload["profile"] == "daylily"
    row = payload["regions"][0]
    assert row["metrics"] == {
        "active_clusters": 1,
        "live_compute_nodes": 2,
        "cluster_burn_hourly_usd": "2.51",
        "currency": "USD",
        "components": {
            "ec2_headnode": "0.50",
            "ec2_compute": "1.50",
            "ebs": "0.10",
            "fsx": "0.40",
            "public_ipv4": "0.01",
        },
        "exclusions": ["s3", "data_transfer", "nat", "cur_delayed_costs"],
    }
    assert [alert["code"] for alert in row["alerts"]] == [
        "cluster_budget_exhausted",
        "quota_warning",
        "unreceipted_live_controller",
    ]
    assert set(row["sections"]) == {
        "clusters",
        "compute",
        "burn",
        "cost_controls",
        "controllers",
        "quota",
    }
    assert all(section["source_command"] for section in row["sections"].values())
    assert provider.calls[1] == ("compute", ("pclu-19074",))


def test_missing_required_cost_is_null_and_never_fabricated_zero():
    payload = build_overview_snapshot(
        profile="daylily",
        region="us-west-2",
        label="UW2",
        provider=FakeProvider(burn_complete=False),
        now=NOW,
    )

    row = payload["regions"][0]
    assert payload["ok"] is False
    assert row["complete"] is False
    assert row["metrics"]["cluster_burn_hourly_usd"] is None
    assert all(value is None for value in row["metrics"]["components"].values())
    assert "burn_rate_unavailable" in [alert["code"] for alert in row["alerts"]]


def test_default_burn_aggregation_requires_every_component(monkeypatch):
    provider = object.__new__(DefaultOverviewProvider)
    provider.profile = "daylily"
    provider.region = "us-west-2"
    provider.observed_at = OBSERVED
    provider.context = type(
        "Context",
        (),
        {"session": type("Session", (), {"client": lambda *_a, **_k: object()})()},
    )()
    provider.ec2 = object()
    provider._raw_instances = [
        {
            "InstanceId": "i-head",
            "Tags": [{"Key": "parallelcluster:node-type", "Value": "HeadNode"}],
            "PublicIpAddress": "203.0.113.10",
        },
        {
            "InstanceId": "i-compute-1",
            "Tags": [{"Key": "parallelcluster:node-type", "Value": "Compute"}],
            "PublicIpAddress": "203.0.113.11",
        },
        {
            "InstanceId": "i-compute-2",
            "Tags": [{"Key": "parallelcluster:node-type", "Value": "Compute"}],
        },
    ]
    monkeypatch.setattr(
        provider,
        "_volumes",
        lambda: [{"VolumeId": "vol-1"}, {"VolumeId": "vol-2"}],
    )
    monkeypatch.setattr(
        provider,
        "_filesystems",
        lambda _clusters: [{"FileSystemId": "fs-1"}],
    )

    class Prices:
        def __init__(self, **_kwargs):
            pass

        def instance(self, row):
            node_type = row["Tags"][0]["Value"]
            return Decimal(1) if node_type == "HeadNode" else Decimal(2)

        def ebs(self, _row):
            return Decimal("0.1")

        def fsx(self, _row):
            return Decimal("0.4")

        def public_ipv4(self):
            return Decimal("0.01")

    monkeypatch.setattr(overview_module, "_AwsPriceResolver", Prices)
    compute = SectionObservation("source", OBSERVED, True, {"live_compute_nodes": 2})

    result = provider.collect_burn(("pclu-19074",), compute)

    assert result.complete is True
    assert result.data["cluster_burn_hourly_usd"] == "5.62"
    assert result.data["components"] == {
        "ec2_headnode": "1",
        "ec2_compute": "4",
        "ebs": "0.2",
        "fsx": "0.4",
        "public_ipv4": "0.02",
    }

    def unknown_fsx(_row):
        raise ValueError("price unavailable")

    Prices.fsx = staticmethod(unknown_fsx)
    unknown = provider.collect_burn(("pclu-19074",), compute)
    assert unknown.complete is False
    assert unknown.data["cluster_burn_hourly_usd"] is None
    assert unknown.data["components"]["fsx"] is None
    assert "fsx_pricing_unavailable" in unknown.reason_codes


def test_merge_preserves_explicit_order_and_validator_rejects_reused_identity():
    west = build_overview_snapshot(
        profile="daylily",
        region="us-west-2",
        label="UW2",
        provider=FakeProvider(),
        now=NOW,
    )
    east = deepcopy(west)
    east["regions"][0]["label"] = "UE1"
    east["regions"][0]["region"] = "us-east-1"
    east["regions"][0][
        "source_command"
    ] = "dyec --json overview snapshot --profile daylily --region us-east-1"
    merged = merge_overview_snapshots([west, east], observed_at=NOW)
    assert [row["label"] for row in merged["regions"]] == ["UW2", "UE1"]

    bad = deepcopy(merged)
    bad["regions"][1]["label"] = "UW2"
    with pytest.raises(OverviewSnapshotError, match="must each be unique"):
        validate_overview_snapshot(bad)
