"""Typed, read-only regional overview snapshots for prompts and cockpits."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol

from daylily_ec import versioning
from daylily_ec.aws.cost_centers import DEFAULT_COST_CENTER_HOME_REGION
from daylily_ec.cost_controls import build_cost_control_status, sort_alerts

OVERVIEW_SNAPSHOT_SCHEMA = "dyec.overview.snapshot.v1"
OVERVIEW_FRESH_SECONDS = 900
OVERVIEW_EXCLUDED_COSTS = ("s3", "data_transfer", "nat", "cur_delayed_costs")


class OverviewSnapshotError(ValueError):
    """Raised when an overview request or payload violates the public contract."""


@dataclass(frozen=True)
class SectionObservation:
    """One provenance-carrying section of an overview snapshot."""

    source_command: str
    observed_at: str
    complete: bool
    data: Any
    reason_codes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_command": self.source_command,
            "observed_at": self.observed_at,
            "freshness": {
                "status": "fresh",
                "age_seconds": 0,
                "maximum_age_seconds": OVERVIEW_FRESH_SECONDS,
            },
            "complete": self.complete,
            "reason_codes": sorted(set(self.reason_codes)),
            "data": self.data,
        }


class OverviewProvider(Protocol):
    """Injectable read-only collector boundary used by tests and refresh."""

    def collect_clusters(self) -> SectionObservation: ...

    def collect_compute(self, cluster_names: tuple[str, ...]) -> SectionObservation: ...

    def collect_burn(
        self,
        cluster_names: tuple[str, ...],
        compute: SectionObservation,
    ) -> SectionObservation: ...

    def collect_cost_controls(self, cluster_names: tuple[str, ...]) -> SectionObservation: ...

    def collect_controllers(self, cluster_names: tuple[str, ...]) -> SectionObservation: ...

    def collect_quota(self) -> SectionObservation: ...


def _utc(value: datetime | None = None) -> datetime:
    resolved = value or datetime.now(timezone.utc)
    if resolved.tzinfo is None:
        raise OverviewSnapshotError("Overview observation time must include a timezone.")
    return resolved.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _validate_observed_at(value: Any, *, label: str) -> None:
    if not isinstance(value, str) or not value:
        raise OverviewSnapshotError(f"{label} must be a non-empty ISO-8601 timestamp.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise OverviewSnapshotError(
            f"{label} must be a timezone-qualified ISO-8601 timestamp."
        ) from exc
    if parsed.tzinfo is None:
        raise OverviewSnapshotError(f"{label} must be a timezone-qualified ISO-8601 timestamp.")


def _validate_identity(value: str, *, label: str) -> str:
    resolved = str(value or "").strip()
    if not resolved or len(resolved) > 128 or any(char in resolved for char in "\r\n\x00"):
        raise OverviewSnapshotError(f"Exact non-empty {label} is required.")
    return resolved


def _validate_label(value: str) -> str:
    resolved = _validate_identity(value, label="region label")
    if "::" in resolved or len(resolved) > 24:
        raise OverviewSnapshotError("Region label must be at most 24 characters and omit '::'.")
    return resolved


def _command(*parts: str) -> str:
    return shlex.join(parts)


def _overview_command(profile: str, region: str) -> str:
    return _command(
        "dyec", "--json", "overview", "snapshot", "--profile", profile, "--region", region
    )


def _pages(client: Any, operation: str, **kwargs: Any) -> Iterable[dict[str, Any]]:
    try:
        paginator = client.get_paginator(operation)
    except Exception:  # noqa: BLE001 - capability probe
        paginator = None
    if paginator is not None:
        yield from paginator.paginate(**kwargs)
        return
    yield getattr(client, operation)(**kwargs)


def _tags(raw: Any) -> dict[str, str]:
    result: dict[str, str] = {}
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            key = str(item.get("Key") or item.get("key") or "").strip()
            value = str(item.get("Value") or item.get("value") or "").strip()
            if key and value:
                result[key] = value
    return result


def _decimal_text(value: Decimal) -> str:
    rendered = format(value.quantize(Decimal("0.0001")), "f")
    return rendered.rstrip("0").rstrip(".") or "0"


def _valid_decimal_text(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = Decimal(value)
    except (InvalidOperation, ValueError):
        return False
    return parsed.is_finite() and parsed >= 0


class _AwsPriceResolver:
    def __init__(self, *, ec2_client: Any, pricing_client: Any, region: str) -> None:
        self.ec2_client = ec2_client
        self.pricing_client = pricing_client
        self.region = region
        self._cache: dict[tuple[Any, ...], Decimal] = {}

    def _price(
        self,
        service_code: str,
        filters: dict[str, str],
        unit: str,
        label: str,
    ) -> Decimal:
        from daylily_ec.aws.idle_cost import _get_single_price

        key = (service_code, tuple(sorted(filters.items())), unit)
        if key not in self._cache:
            self._cache[key] = _get_single_price(
                self.pricing_client,
                service_code=service_code,
                filters=filters,
                unit=unit,
                label=label,
            )
        return self._cache[key]

    def instance(self, instance: Mapping[str, Any]) -> Decimal:
        instance_type = str(instance.get("InstanceType") or "").strip()
        availability_zone = str((instance.get("Placement") or {}).get("AvailabilityZone") or "")
        if not instance_type or not availability_zone:
            raise ValueError("instance pricing identity is incomplete")
        if instance.get("InstanceLifecycle") == "spot":
            key = ("spot", instance_type, availability_zone)
            if key not in self._cache:
                response = self.ec2_client.describe_spot_price_history(
                    InstanceTypes=[instance_type],
                    AvailabilityZone=availability_zone,
                    ProductDescriptions=["Linux/UNIX"],
                    MaxResults=1,
                )
                rows = response.get("SpotPriceHistory") or []
                if len(rows) != 1:
                    raise ValueError("spot price is unavailable")
                try:
                    price = Decimal(str(rows[0]["SpotPrice"]))
                except Exception as exc:
                    raise ValueError("spot price is invalid") from exc
                if not price.is_finite() or price < 0:
                    raise ValueError("spot price is invalid")
                self._cache[key] = price
            return self._cache[key]
        return self._price(
            "AmazonEC2",
            {
                "regionCode": self.region,
                "instanceType": instance_type,
                "operatingSystem": "Linux",
                "tenancy": "Shared",
                "preInstalledSw": "NA",
                "capacitystatus": "Used",
            },
            "Hrs",
            f"Linux on-demand {instance_type}",
        )

    def ebs(self, volume: Mapping[str, Any]) -> Decimal:
        volume_type = str(volume.get("VolumeType") or "").strip().lower()
        size = volume.get("Size")
        if not volume_type or isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise ValueError("EBS volume pricing identity is incomplete")
        if volume_type in {"io1", "io2"}:
            raise ValueError("provisioned IOPS pricing is not represented")
        if volume_type == "gp3" and (
            int(volume.get("Iops") or 3000) > 3000 or int(volume.get("Throughput") or 125) > 125
        ):
            raise ValueError("additional gp3 performance pricing is not represented")
        monthly = self._price(
            "AmazonEC2",
            {
                "regionCode": self.region,
                "volumeApiName": volume_type,
                "productFamily": "Storage",
            },
            "GB-Mo",
            f"EBS {volume_type} storage",
        )
        return monthly * Decimal(size) / Decimal(730)

    def fsx(self, filesystem: Mapping[str, Any]) -> Decimal:
        capacity = filesystem.get("StorageCapacity")
        lustre = filesystem.get("LustreConfiguration") or {}
        deployment = str(lustre.get("DeploymentType") or "").strip().upper()
        if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity <= 0:
            raise ValueError("FSx storage capacity is invalid")
        if deployment not in {"SCRATCH_2", "PERSISTENT_2"}:
            raise ValueError("FSx deployment type is unsupported")
        throughput = (
            str(lustre.get("PerUnitStorageThroughput") or "").strip()
            if deployment == "PERSISTENT_2"
            else "N/A"
        )
        if deployment == "PERSISTENT_2" and not throughput:
            raise ValueError("FSx throughput tier is unavailable")
        monthly = self._price(
            "AmazonFSx",
            {
                "regionCode": self.region,
                "fileSystemType": "Lustre",
                "storageType": str(filesystem.get("StorageType") or "SSD"),
                "throughputCapacity": throughput,
            },
            "GB-Mo",
            f"FSx for Lustre {deployment} storage",
        )
        return monthly * Decimal(capacity) / Decimal(730)

    def public_ipv4(self) -> Decimal:
        return self._price(
            "AmazonVPC",
            {
                "regionCode": self.region,
                "group": "VPCPublicIPv4Address",
                "groupDescription": "Hourly charge for In-use Public IPv4 Addresses",
            },
            "Hrs",
            "in-use public IPv4 address",
        )


class DefaultOverviewProvider:
    """Default provider composed only from bounded, read-only DYEC/AWS primitives."""

    def __init__(
        self,
        *,
        profile: str,
        region: str,
        now: datetime,
        dyec_executable: str | None = None,
    ) -> None:
        from daylily_ec.aws.context import AWSContext

        self.profile = profile
        self.region = region
        self.now = now
        self.observed_at = _iso(now)
        self.context = AWSContext.build_region(region, profile=profile)
        self.ec2 = self.context.client("ec2")
        self._raw_instances: list[dict[str, Any]] = []
        executable = Path(dyec_executable or sys.argv[0]).resolve()
        self._dyec_executable = (
            str(executable) if executable.name == "dyec" and executable.is_file() else None
        )

    def collect_clusters(self) -> SectionObservation:
        from daylily_ec.pcluster.monitor import get_cluster_details
        from daylily_ec.pcluster.runner import list_clusters

        command = _command(
            "dyec",
            "--json",
            "cluster",
            "list",
            "--profile",
            self.profile,
            "--region",
            self.region,
            "--details",
        )
        result = list_clusters(self.region, profile=self.profile)
        if not result.success:
            return SectionObservation(
                command,
                self.observed_at,
                False,
                {"active_cluster_count": None, "clusters": []},
                ("cluster_inventory_unavailable",),
            )
        rows: list[dict[str, Any]] = []
        reasons: set[str] = set()
        for summary in result.json_body.get("clusters", []):
            name = str(summary.get("clusterName") or "")
            status = str(summary.get("clusterStatus") or "")
            if not name:
                reasons.add("cluster_identity_unavailable")
                continue
            details = get_cluster_details(name, self.region, profile=self.profile)
            if not details:
                reasons.add("cluster_details_unavailable")
            rows.append(
                {
                    "name": name,
                    "status": status,
                    "compute_fleet_status": (str(details.get("computeFleetStatus") or "") or None),
                    "headnode_instance_id": (
                        str((details.get("headNode") or {}).get("instanceId") or "") or None
                    ),
                }
            )
        rows.sort(key=lambda row: row["name"])
        return SectionObservation(
            command,
            self.observed_at,
            not reasons,
            {"active_cluster_count": len(rows), "clusters": rows},
            tuple(reasons),
        )

    def collect_compute(self, cluster_names: tuple[str, ...]) -> SectionObservation:
        command = _overview_command(self.profile, self.region)
        if not cluster_names:
            self._raw_instances = []
            return SectionObservation(
                command,
                self.observed_at,
                True,
                {"live_compute_nodes": 0, "instances": []},
            )
        try:
            instances: list[dict[str, Any]] = []
            for page in _pages(
                self.ec2,
                "describe_instances",
                Filters=[
                    {
                        "Name": "tag:parallelcluster:cluster-name",
                        "Values": list(cluster_names),
                    },
                    {"Name": "instance-state-name", "Values": ["running"]},
                ],
            ):
                for reservation in page.get("Reservations", []):
                    instances.extend(reservation.get("Instances", []))
        except Exception:  # noqa: BLE001
            return SectionObservation(
                command,
                self.observed_at,
                False,
                {"live_compute_nodes": None, "instances": []},
                ("compute_inventory_unavailable",),
            )
        safe_rows: list[dict[str, Any]] = []
        reasons: set[str] = set()
        for row in instances:
            tags = _tags(row.get("Tags"))
            cluster = tags.get("parallelcluster:cluster-name", "")
            node_type = tags.get("parallelcluster:node-type", "")
            if cluster not in cluster_names:
                reasons.add("instance_cluster_identity_invalid")
                continue
            if node_type not in {"HeadNode", "Compute", "ComputeFleet"}:
                reasons.add("instance_node_type_unavailable")
            volume_ids = sorted(
                {
                    str((mapping.get("Ebs") or {}).get("VolumeId") or "")
                    for mapping in row.get("BlockDeviceMappings", [])
                    if isinstance(mapping, Mapping)
                    and str((mapping.get("Ebs") or {}).get("VolumeId") or "")
                }
            )
            safe_rows.append(
                {
                    "instance_id": str(row.get("InstanceId") or "") or None,
                    "cluster": cluster,
                    "node_type": node_type or None,
                    "instance_type": str(row.get("InstanceType") or "") or None,
                    "availability_zone": str(
                        (row.get("Placement") or {}).get("AvailabilityZone") or ""
                    )
                    or None,
                    "purchase_model": (
                        "spot" if row.get("InstanceLifecycle") == "spot" else "on_demand"
                    ),
                    "public_ipv4": str(row.get("PublicIpAddress") or "") or None,
                    "volume_ids": volume_ids,
                }
            )
        # Cost collection must operate only on the same cluster-validated
        # inventory exposed above.  A provider row with an unexpected cluster
        # tag makes the section incomplete and is never allowed into pricing.
        valid_instance_ids = {
            row["instance_id"] for row in safe_rows if row.get("instance_id") is not None
        }
        self._raw_instances = [
            row for row in instances if str(row.get("InstanceId") or "") in valid_instance_ids
        ]
        safe_rows.sort(key=lambda row: str(row["instance_id"]))
        compute_count = sum(
            1 for row in safe_rows if row["node_type"] in {"Compute", "ComputeFleet"}
        )
        return SectionObservation(
            command,
            self.observed_at,
            not reasons,
            {"live_compute_nodes": compute_count if not reasons else None, "instances": safe_rows},
            tuple(reasons),
        )

    def _volumes(self) -> list[dict[str, Any]]:
        volume_ids = sorted(
            {
                str((mapping.get("Ebs") or {}).get("VolumeId") or "")
                for instance in self._raw_instances
                for mapping in instance.get("BlockDeviceMappings", [])
                if isinstance(mapping, Mapping)
                and str((mapping.get("Ebs") or {}).get("VolumeId") or "")
            }
        )
        if not volume_ids:
            return []
        volumes: list[dict[str, Any]] = []
        for offset in range(0, len(volume_ids), 500):
            volumes.extend(
                self.ec2.describe_volumes(VolumeIds=volume_ids[offset : offset + 500]).get(
                    "Volumes", []
                )
            )
        if {str(row.get("VolumeId") or "") for row in volumes} != set(volume_ids):
            raise ValueError("EBS volume inventory was incomplete")
        return volumes

    def _filesystems(self, cluster_names: tuple[str, ...]) -> list[dict[str, Any]]:
        fsx = self.context.client("fsx")
        filesystems: list[dict[str, Any]] = []
        for page in _pages(fsx, "describe_file_systems"):
            for filesystem in page.get("FileSystems", []):
                arn = str(filesystem.get("ResourceARN") or "")
                tags = _tags(filesystem.get("Tags"))
                if not tags and arn:
                    tags = _tags(fsx.list_tags_for_resource(ResourceARN=arn).get("Tags"))
                if tags.get("parallelcluster:cluster-name") in cluster_names:
                    filesystems.append(filesystem)
        return filesystems

    def collect_burn(
        self,
        cluster_names: tuple[str, ...],
        compute: SectionObservation,
    ) -> SectionObservation:
        command = _overview_command(self.profile, self.region)
        component_names = ("ec2_headnode", "ec2_compute", "ebs", "fsx", "public_ipv4")
        if not compute.complete:
            return SectionObservation(
                command,
                self.observed_at,
                False,
                {
                    "currency": "USD",
                    "cluster_burn_hourly_usd": None,
                    "components": {name: None for name in component_names},
                    "exclusions": list(OVERVIEW_EXCLUDED_COSTS),
                },
                ("burn_instance_inventory_incomplete",),
            )
        if not cluster_names:
            return SectionObservation(
                command,
                self.observed_at,
                True,
                {
                    "currency": "USD",
                    "cluster_burn_hourly_usd": "0",
                    "components": {name: "0" for name in component_names},
                    "exclusions": list(OVERVIEW_EXCLUDED_COSTS),
                },
            )
        pricing = self.context.session.client("pricing", region_name="us-east-1")
        resolver = _AwsPriceResolver(
            ec2_client=self.ec2, pricing_client=pricing, region=self.region
        )
        totals: dict[str, Decimal | None] = {name: Decimal(0) for name in component_names}
        reasons: set[str] = set()
        for instance in self._raw_instances:
            node_type = _tags(instance.get("Tags")).get("parallelcluster:node-type")
            component = (
                "ec2_headnode"
                if node_type == "HeadNode"
                else "ec2_compute" if node_type in {"Compute", "ComputeFleet"} else None
            )
            if component is None:
                totals["ec2_headnode"] = None
                totals["ec2_compute"] = None
                reasons.add("ec2_node_type_pricing_unavailable")
                continue
            try:
                price = resolver.instance(instance)
            except Exception:  # noqa: BLE001
                totals[component] = None
                reasons.add(f"{component}_pricing_unavailable")
            else:
                current_total = totals[component]
                if current_total is not None:
                    totals[component] = current_total + price
        try:
            volumes = self._volumes()
        except Exception:  # noqa: BLE001
            totals["ebs"] = None
            reasons.add("ebs_inventory_unavailable")
        else:
            for volume in volumes:
                try:
                    price = resolver.ebs(volume)
                except Exception:  # noqa: BLE001
                    totals["ebs"] = None
                    reasons.add("ebs_pricing_unavailable")
                    break
                if totals["ebs"] is not None:
                    totals["ebs"] += price
        try:
            filesystems = self._filesystems(cluster_names)
        except Exception:  # noqa: BLE001
            totals["fsx"] = None
            reasons.add("fsx_inventory_unavailable")
        else:
            for filesystem in filesystems:
                try:
                    price = resolver.fsx(filesystem)
                except Exception:  # noqa: BLE001
                    totals["fsx"] = None
                    reasons.add("fsx_pricing_unavailable")
                    break
                if totals["fsx"] is not None:
                    totals["fsx"] += price
        public_ips = {
            str(instance.get("PublicIpAddress"))
            for instance in self._raw_instances
            if instance.get("PublicIpAddress")
        }
        try:
            ipv4_price = resolver.public_ipv4()
        except Exception:  # noqa: BLE001
            totals["public_ipv4"] = None
            reasons.add("public_ipv4_pricing_unavailable")
        else:
            totals["public_ipv4"] = ipv4_price * len(public_ips)
        complete = all(value is not None for value in totals.values())
        total = sum((value for value in totals.values() if value is not None), Decimal(0))
        return SectionObservation(
            command,
            self.observed_at,
            complete,
            {
                "currency": "USD",
                "cluster_burn_hourly_usd": _decimal_text(total) if complete else None,
                "components": {
                    name: _decimal_text(value) if value is not None else None
                    for name, value in totals.items()
                },
                "exclusions": list(OVERVIEW_EXCLUDED_COSTS),
            },
            tuple(reasons),
        )

    def collect_cost_controls(self, cluster_names: tuple[str, ...]) -> SectionObservation:
        command = _overview_command(self.profile, self.region)
        dynamodb = self.context.session.client(
            "dynamodb", region_name=DEFAULT_COST_CENTER_HOME_REGION
        )
        rows: list[dict[str, Any]] = []
        for cluster in cluster_names:
            rows.append(
                build_cost_control_status(
                    budgets_client=self.context.client("budgets"),
                    dynamodb_client=dynamodb,
                    account_id=self.context.account_id,
                    profile=self.profile,
                    region=self.region,
                    cluster=cluster,
                    cluster_budget_name=cluster,
                    cost_center_name=f"{cluster}-ccenter",
                    now=self.now,
                )
            )
        return SectionObservation(
            command,
            self.observed_at,
            all(row.get("complete") is True for row in rows),
            {"clusters": rows},
            tuple(
                sorted(
                    {
                        "cost_control_status_incomplete"
                        for row in rows
                        if row.get("complete") is not True
                    }
                )
            ),
        )

    def _controller_row(self, cluster: str) -> dict[str, Any]:
        source_command = _command(
            "dyec",
            "--json",
            "headnode",
            "dayoa-controllers",
            "--profile",
            self.profile,
            "--region",
            self.region,
            "--cluster",
            cluster,
        )
        executable = self._dyec_executable
        if executable is None:
            return {
                "cluster": cluster,
                "source_command": source_command,
                "complete": False,
                "reason_codes": ["controller_command_unavailable"],
                "data": None,
            }
        env = dict(os.environ)
        env["AWS_PROFILE"] = self.profile
        env["AWS_REGION"] = self.region
        env["AWS_DEFAULT_REGION"] = self.region
        try:
            completed = subprocess.run(
                [
                    executable,
                    "--json",
                    "headnode",
                    "dayoa-controllers",
                    "--profile",
                    self.profile,
                    "--region",
                    self.region,
                    "--cluster",
                    cluster,
                ],
                capture_output=True,
                text=True,
                timeout=240,
                check=False,
                env=env,
            )
            payload = json.loads(completed.stdout) if completed.returncode == 0 else None
            if not isinstance(payload, dict) or payload.get("ok") is not True:
                raise ValueError("controller inventory command failed")
        except Exception:  # noqa: BLE001
            return {
                "cluster": cluster,
                "source_command": source_command,
                "complete": False,
                "reason_codes": ["controller_inventory_unavailable"],
                "data": None,
            }
        complete = bool(payload.get("controller_count_authoritative") is True)
        return {
            "cluster": cluster,
            "source_command": source_command,
            "complete": complete,
            "reason_codes": [] if complete else ["controller_inventory_incomplete"],
            "data": {
                "active_controller_count": payload.get("controller_count"),
                "unreceipted_live_controller_count": payload.get(
                    "unreceipted_live_controller_count"
                ),
                "slurm_job_count": payload.get("slurm_job_count"),
            },
        }

    def collect_controllers(self, cluster_names: tuple[str, ...]) -> SectionObservation:
        command = _overview_command(self.profile, self.region)
        with ThreadPoolExecutor(max_workers=min(8, max(1, len(cluster_names)))) as executor:
            rows = list(executor.map(self._controller_row, cluster_names))
        rows.sort(key=lambda row: row["cluster"])
        return SectionObservation(
            command,
            self.observed_at,
            all(row["complete"] for row in rows),
            {"clusters": rows},
            tuple(sorted({code for row in rows for code in row["reason_codes"]})),
        )

    def collect_quota(self) -> SectionObservation:
        from daylily_ec.aws.capacity_snapshot import build_capacity_snapshot

        command = _command(
            "dyec",
            "--json",
            "aws",
            "capacity-snapshot",
            "--profile",
            self.profile,
            "--region",
            self.region,
            "--quota-family",
            "standard",
        )
        try:
            payload = build_capacity_snapshot(
                ec2_client=self.ec2,
                autoscaling_client=self.context.client("autoscaling"),
                service_quotas_client=self.context.client("service-quotas"),
                cloudwatch_client=self.context.client("cloudwatch"),
                profile=self.profile,
                account_id=self.context.account_id,
                region=self.region,
                quota_families=("standard",),
                now=self.now,
            )
        except Exception:  # noqa: BLE001
            return SectionObservation(
                command,
                self.observed_at,
                False,
                None,
                ("quota_inventory_unavailable",),
            )
        return SectionObservation(
            command,
            self.observed_at,
            payload.get("complete") is True,
            payload,
            tuple(payload.get("reason_codes") or ()),
        )


def _safe_collect(
    callback: Any,
    *,
    source_command: str,
    observed_at: str,
    reason_code: str,
) -> SectionObservation:
    try:
        observation = callback()
    except Exception:  # noqa: BLE001 - no raw provider errors in snapshot
        return SectionObservation(
            source_command,
            observed_at,
            False,
            None,
            (reason_code,),
        )
    if not isinstance(observation, SectionObservation):
        raise OverviewSnapshotError("Overview provider returned an invalid section type.")
    return observation


def _quota_alerts(section: SectionObservation) -> list[dict[str, str]]:
    if not section.complete or not isinstance(section.data, Mapping):
        return [
            {
                "code": "quota_status_unavailable",
                "severity": "warning",
                "message": "Quota: unavailable",
                "source_command": section.source_command,
            }
        ]
    alerts: list[dict[str, str]] = []
    for row in section.data.get("quotas", []):
        if not isinstance(row, Mapping) or row.get("capacity_type") != "SPOT":
            continue
        used = row.get("used_vcpus")
        limit = row.get("limit_vcpus")
        if not isinstance(used, (int, float)) or not isinstance(limit, (int, float)) or limit <= 0:
            continue
        percent = used / limit * 100
        if percent >= 100:
            severity, code = "critical", "quota_exhausted"
        elif percent >= 80:
            severity, code = "warning", "quota_warning"
        else:
            continue
        alerts.append(
            {
                "code": code,
                "severity": severity,
                "message": f"Quota {used:g}/{limit:g}",
                "source_command": section.source_command,
            }
        )
    return alerts


def _controller_alerts(section: SectionObservation) -> list[dict[str, str]]:
    if not section.complete:
        return [
            {
                "code": "controller_status_unavailable",
                "severity": "warning",
                "message": "Controller: unavailable",
                "source_command": section.source_command,
            }
        ]
    alerts: list[dict[str, str]] = []
    data = section.data if isinstance(section.data, Mapping) else {}
    for row in data.get("clusters", []):
        if not isinstance(row, Mapping) or not isinstance(row.get("data"), Mapping):
            continue
        count = row["data"].get("unreceipted_live_controller_count")
        if isinstance(count, int) and count > 0:
            alerts.append(
                {
                    "code": "unreceipted_live_controller",
                    "severity": "warning",
                    "message": f"Controller {row.get('cluster')}: {count} unreceipted",
                    "source_command": str(row.get("source_command") or section.source_command),
                }
            )
    return alerts


def build_overview_snapshot(
    *,
    profile: str,
    region: str,
    label: str | None = None,
    provider: OverviewProvider | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Collect one explicit region without discovering additional regions."""

    resolved_profile = _validate_identity(profile, label="AWS profile")
    resolved_region = _validate_identity(region, label="AWS region")
    resolved_label = _validate_label(label or resolved_region)
    captured = _utc(now)
    observed_at = _iso(captured)
    source_command = _overview_command(resolved_profile, resolved_region)
    collector = provider or DefaultOverviewProvider(
        profile=resolved_profile,
        region=resolved_region,
        now=captured,
    )
    clusters = _safe_collect(
        collector.collect_clusters,
        source_command=source_command,
        observed_at=observed_at,
        reason_code="cluster_inventory_unavailable",
    )
    cluster_data = clusters.data if isinstance(clusters.data, Mapping) else {}
    cluster_names = tuple(
        sorted(
            str(row.get("name"))
            for row in cluster_data.get("clusters", [])
            if isinstance(row, Mapping) and row.get("name")
        )
    )
    compute = _safe_collect(
        lambda: collector.collect_compute(cluster_names),
        source_command=source_command,
        observed_at=observed_at,
        reason_code="compute_inventory_unavailable",
    )
    burn = _safe_collect(
        lambda: collector.collect_burn(cluster_names, compute),
        source_command=source_command,
        observed_at=observed_at,
        reason_code="burn_rate_unavailable",
    )
    cost_controls = _safe_collect(
        lambda: collector.collect_cost_controls(cluster_names),
        source_command=source_command,
        observed_at=observed_at,
        reason_code="cost_control_status_unavailable",
    )
    controllers = _safe_collect(
        lambda: collector.collect_controllers(cluster_names),
        source_command=source_command,
        observed_at=observed_at,
        reason_code="controller_status_unavailable",
    )
    quota = _safe_collect(
        collector.collect_quota,
        source_command=source_command,
        observed_at=observed_at,
        reason_code="quota_status_unavailable",
    )
    sections = {
        "clusters": clusters.to_dict(),
        "compute": compute.to_dict(),
        "burn": burn.to_dict(),
        "cost_controls": cost_controls.to_dict(),
        "controllers": controllers.to_dict(),
        "quota": quota.to_dict(),
    }
    alerts: list[dict[str, str]] = []
    if not burn.complete:
        alerts.append(
            {
                "code": "burn_rate_unavailable",
                "severity": "warning",
                "message": "Burn: unavailable",
                "source_command": burn.source_command,
            }
        )
    if isinstance(cost_controls.data, Mapping):
        for row in cost_controls.data.get("clusters", []):
            if isinstance(row, Mapping):
                alerts.extend(alert for alert in row.get("alerts", []) if isinstance(alert, dict))
    elif not cost_controls.complete:
        alerts.append(
            {
                "code": "cost_control_status_unavailable",
                "severity": "critical",
                "message": "Budget/CCenter: unavailable",
                "source_command": cost_controls.source_command,
            }
        )
    alerts.extend(_quota_alerts(quota))
    alerts.extend(_controller_alerts(controllers))
    complete = all(section["complete"] is True for section in sections.values())
    reason_codes = sorted(
        {code for section in sections.values() for code in section.get("reason_codes", [])}
    )
    cluster_count = cluster_data.get("active_cluster_count")
    compute_data = compute.data if isinstance(compute.data, Mapping) else {}
    burn_data = burn.data if isinstance(burn.data, Mapping) else {}
    region_payload = {
        "label": resolved_label,
        "region": resolved_region,
        "source_command": source_command,
        "observed_at": observed_at,
        "freshness": {
            "status": "fresh",
            "age_seconds": 0,
            "maximum_age_seconds": OVERVIEW_FRESH_SECONDS,
        },
        "complete": complete,
        "reason_codes": reason_codes,
        "metrics": {
            "active_clusters": cluster_count if clusters.complete else None,
            "live_compute_nodes": compute_data.get("live_compute_nodes"),
            "cluster_burn_hourly_usd": burn_data.get("cluster_burn_hourly_usd"),
            "currency": "USD",
            "components": burn_data.get(
                "components",
                {
                    "ec2_headnode": None,
                    "ec2_compute": None,
                    "ebs": None,
                    "fsx": None,
                    "public_ipv4": None,
                },
            ),
            "exclusions": list(OVERVIEW_EXCLUDED_COSTS),
        },
        "alerts": sort_alerts(alerts),
        "sections": sections,
    }
    payload = {
        "schema_version": OVERVIEW_SNAPSHOT_SCHEMA,
        "ok": complete,
        "status": "complete" if complete else "incomplete",
        "observed_at": observed_at,
        "dyec_version": versioning.get_version(),
        "profile": resolved_profile,
        "regions": [region_payload],
    }
    return validate_overview_snapshot(payload)


def build_unavailable_overview_snapshot(
    *,
    profile: str,
    region: str,
    label: str,
    reason_code: str = "overview_collection_unavailable",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return a bounded one-region failure receipt without inventing zeroes."""

    resolved_profile = _validate_identity(profile, label="AWS profile")
    resolved_region = _validate_identity(region, label="AWS region")
    resolved_label = _validate_label(label)
    resolved_reason = _validate_identity(reason_code, label="overview reason code")
    captured = _utc(now)
    observed_at = _iso(captured)
    source_command = _overview_command(resolved_profile, resolved_region)
    empty_section = SectionObservation(
        source_command,
        observed_at,
        False,
        None,
        (resolved_reason,),
    ).to_dict()
    return validate_overview_snapshot(
        {
            "schema_version": OVERVIEW_SNAPSHOT_SCHEMA,
            "ok": False,
            "status": "incomplete",
            "observed_at": observed_at,
            "dyec_version": versioning.get_version(),
            "profile": resolved_profile,
            "regions": [
                {
                    "label": resolved_label,
                    "region": resolved_region,
                    "source_command": source_command,
                    "observed_at": observed_at,
                    "freshness": {
                        "status": "fresh",
                        "age_seconds": 0,
                        "maximum_age_seconds": OVERVIEW_FRESH_SECONDS,
                    },
                    "complete": False,
                    "reason_codes": [resolved_reason],
                    "metrics": {
                        "active_clusters": None,
                        "live_compute_nodes": None,
                        "cluster_burn_hourly_usd": None,
                        "currency": "USD",
                        "components": {
                            "ec2_headnode": None,
                            "ec2_compute": None,
                            "ebs": None,
                            "fsx": None,
                            "public_ipv4": None,
                        },
                        "exclusions": list(OVERVIEW_EXCLUDED_COSTS),
                    },
                    "alerts": [
                        {
                            "code": resolved_reason,
                            "severity": "critical",
                            "message": "Overview: unavailable",
                            "source_command": source_command,
                        }
                    ],
                    "sections": {
                        name: dict(empty_section)
                        for name in (
                            "clusters",
                            "compute",
                            "burn",
                            "cost_controls",
                            "controllers",
                            "quota",
                        )
                    },
                }
            ],
        }
    )


def merge_overview_snapshots(
    snapshots: Iterable[Mapping[str, Any]],
    *,
    observed_at: datetime | None = None,
) -> dict[str, Any]:
    """Merge one-region receipts in caller-supplied order without discovery."""

    regions: list[dict[str, Any]] = []
    profiles: set[str] = set()
    for raw in snapshots:
        validated = validate_overview_snapshot(dict(raw))
        if len(validated["regions"]) != 1:
            raise OverviewSnapshotError("Prompt refresh inputs must contain exactly one region.")
        profiles.add(validated["profile"])
        regions.append(validated["regions"][0])
    if not regions:
        raise OverviewSnapshotError("At least one explicitly configured region is required.")
    captured = _utc(observed_at)
    complete = all(row["complete"] is True for row in regions)
    payload = {
        "schema_version": OVERVIEW_SNAPSHOT_SCHEMA,
        "ok": complete,
        "status": "complete" if complete else "incomplete",
        "observed_at": _iso(captured),
        "dyec_version": versioning.get_version(),
        "profile": next(iter(profiles)) if len(profiles) == 1 else "multiple",
        "regions": regions,
    }
    return validate_overview_snapshot(payload)


def validate_overview_snapshot(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and return the stable public subset while tolerating extensions."""

    if not isinstance(payload, Mapping):
        raise OverviewSnapshotError("Overview snapshot must be a JSON object.")
    result = dict(payload)
    if result.get("schema_version") != OVERVIEW_SNAPSHOT_SCHEMA:
        raise OverviewSnapshotError(
            f"Overview schema_version must be {OVERVIEW_SNAPSHOT_SCHEMA!r}."
        )
    if not isinstance(result.get("ok"), bool):
        raise OverviewSnapshotError("Overview ok must be boolean.")
    if result.get("status") not in {"complete", "incomplete"}:
        raise OverviewSnapshotError("Overview status must be complete or incomplete.")
    _validate_observed_at(result.get("observed_at"), label="Overview observed_at")
    if not isinstance(result.get("profile"), str) or not result["profile"]:
        raise OverviewSnapshotError("Overview profile must be non-empty.")
    regions = result.get("regions")
    if not isinstance(regions, list) or not regions:
        raise OverviewSnapshotError("Overview regions must be a non-empty ordered list.")
    labels: set[str] = set()
    region_names: set[str] = set()
    for index, row in enumerate(regions):
        if not isinstance(row, dict):
            raise OverviewSnapshotError(f"Overview regions[{index}] must be an object.")
        label = row.get("label")
        region = row.get("region")
        if not isinstance(label, str) or not label or not isinstance(region, str) or not region:
            raise OverviewSnapshotError(f"Overview regions[{index}] identity is invalid.")
        if label in labels or region in region_names:
            raise OverviewSnapshotError("Overview region and label values must each be unique.")
        labels.add(label)
        region_names.add(region)
        if not isinstance(row.get("complete"), bool):
            raise OverviewSnapshotError(f"Overview regions[{index}].complete must be boolean.")
        reason_codes = row.get("reason_codes")
        if not isinstance(reason_codes, list) or not all(
            isinstance(code, str) and code for code in reason_codes
        ):
            raise OverviewSnapshotError(
                f"Overview regions[{index}].reason_codes must be a string list."
            )
        if not isinstance(row.get("source_command"), str) or not row["source_command"]:
            raise OverviewSnapshotError(
                f"Overview regions[{index}].source_command must be non-empty."
            )
        _validate_observed_at(
            row.get("observed_at"), label=f"Overview regions[{index}].observed_at"
        )
        freshness = row.get("freshness")
        if not isinstance(freshness, dict) or freshness.get("status") not in {
            "fresh",
            "stale",
            "unknown",
        }:
            raise OverviewSnapshotError(f"Overview regions[{index}].freshness is invalid.")
        freshness_age = freshness.get("age_seconds")
        freshness_maximum = freshness.get("maximum_age_seconds")
        if freshness_age is not None and (
            isinstance(freshness_age, bool)
            or not isinstance(freshness_age, int)
            or freshness_age < 0
        ):
            raise OverviewSnapshotError(
                f"Overview regions[{index}].freshness.age_seconds is invalid."
            )
        if (
            isinstance(freshness_maximum, bool)
            or not isinstance(freshness_maximum, int)
            or freshness_maximum <= 0
        ):
            raise OverviewSnapshotError(
                f"Overview regions[{index}].freshness.maximum_age_seconds is invalid."
            )
        metrics = row.get("metrics")
        if not isinstance(metrics, dict):
            raise OverviewSnapshotError(f"Overview regions[{index}].metrics must be an object.")
        required_metrics = {
            "active_clusters",
            "live_compute_nodes",
            "cluster_burn_hourly_usd",
            "currency",
            "components",
            "exclusions",
        }
        if not required_metrics.issubset(metrics):
            raise OverviewSnapshotError(
                f"Overview regions[{index}].metrics is missing required fields."
            )
        for key in ("active_clusters", "live_compute_nodes"):
            value = metrics.get(key)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                raise OverviewSnapshotError(
                    f"Overview regions[{index}].metrics.{key} must be null or nonnegative integer."
                )
        burn = metrics.get("cluster_burn_hourly_usd")
        if burn is not None and not _valid_decimal_text(burn):
            raise OverviewSnapshotError(
                f"Overview regions[{index}].metrics.cluster_burn_hourly_usd "
                "must be null or nonnegative decimal string."
            )
        if metrics.get("currency") != "USD":
            raise OverviewSnapshotError(f"Overview regions[{index}] currency must be USD.")
        components = metrics.get("components")
        required_components = {
            "ec2_headnode",
            "ec2_compute",
            "ebs",
            "fsx",
            "public_ipv4",
        }
        if not isinstance(components, dict) or not required_components.issubset(components):
            raise OverviewSnapshotError(f"Overview regions[{index}] cost components are invalid.")
        for component in required_components:
            value = components.get(component)
            if value is not None and not _valid_decimal_text(value):
                raise OverviewSnapshotError(
                    f"Overview regions[{index}].metrics.components.{component} "
                    "must be null or nonnegative decimal string."
                )
        if metrics.get("exclusions") != list(OVERVIEW_EXCLUDED_COSTS):
            raise OverviewSnapshotError(f"Overview regions[{index}].metrics.exclusions is invalid.")
        alerts = row.get("alerts")
        if not isinstance(alerts, list):
            raise OverviewSnapshotError(f"Overview regions[{index}].alerts must be a list.")
        for alert in alerts:
            if (
                not isinstance(alert, dict)
                or alert.get("severity") not in {"info", "warning", "critical"}
                or not all(
                    isinstance(alert.get(key), str) and alert.get(key)
                    for key in ("code", "message", "source_command")
                )
            ):
                raise OverviewSnapshotError(f"Overview regions[{index}] alert is invalid.")
        if alerts != sort_alerts(alerts):
            raise OverviewSnapshotError(
                f"Overview regions[{index}].alerts must use deterministic order."
            )
        sections = row.get("sections")
        required_sections = {
            "clusters",
            "compute",
            "burn",
            "cost_controls",
            "controllers",
            "quota",
        }
        if not isinstance(sections, dict) or not required_sections.issubset(sections):
            raise OverviewSnapshotError(
                f"Overview regions[{index}].sections must contain every required section."
            )
        for name, section in sections.items():
            section_freshness = section.get("freshness") if isinstance(section, dict) else None
            if (
                not isinstance(name, str)
                or not name
                or not isinstance(section, dict)
                or not isinstance(section.get("source_command"), str)
                or not section.get("source_command")
                or not isinstance(section.get("observed_at"), str)
                or not section.get("observed_at")
                or not isinstance(section.get("complete"), bool)
                or not isinstance(section.get("reason_codes"), list)
                or "data" not in section
                or not isinstance(section_freshness, dict)
                or section_freshness.get("status") not in {"fresh", "stale", "unknown"}
            ):
                raise OverviewSnapshotError(
                    f"Overview regions[{index}].sections contains an invalid section."
                )
            _validate_observed_at(
                section["observed_at"],
                label=f"Overview regions[{index}].sections.{name}.observed_at",
            )
            if not all(isinstance(code, str) and code for code in section["reason_codes"]):
                raise OverviewSnapshotError(
                    f"Overview regions[{index}].sections.{name}.reason_codes is invalid."
                )
            section_age = section_freshness.get("age_seconds")
            section_maximum = section_freshness.get("maximum_age_seconds")
            if section_age is not None and (
                isinstance(section_age, bool) or not isinstance(section_age, int) or section_age < 0
            ):
                raise OverviewSnapshotError(
                    f"Overview regions[{index}].sections.{name}.freshness age is invalid."
                )
            if (
                isinstance(section_maximum, bool)
                or not isinstance(section_maximum, int)
                or section_maximum <= 0
            ):
                raise OverviewSnapshotError(
                    f"Overview regions[{index}].sections.{name}.freshness maximum is invalid."
                )
    complete = all(row["complete"] is True for row in regions)
    if result["ok"] is not complete or result["status"] != (
        "complete" if complete else "incomplete"
    ):
        raise OverviewSnapshotError(
            "Overview top-level status must agree with regional completeness."
        )
    return result


__all__ = [
    "OVERVIEW_EXCLUDED_COSTS",
    "OVERVIEW_FRESH_SECONDS",
    "OVERVIEW_SNAPSHOT_SCHEMA",
    "DefaultOverviewProvider",
    "OverviewProvider",
    "OverviewSnapshotError",
    "SectionObservation",
    "build_overview_snapshot",
    "build_unavailable_overview_snapshot",
    "merge_overview_snapshots",
    "validate_overview_snapshot",
]
