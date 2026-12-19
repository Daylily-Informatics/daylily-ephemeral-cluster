"""Keep head node SSH off public internet

ParallelCluster writes ``HeadNode.Ssh.AllowedIps`` into the port 22 rule of the
head node security group it creates, and uses ``0.0.0.0/0`` when the setting is
absent. Dayec sets it to the head node's own subnet on every cluster it builds,
whichever template was chosen.

Supported head node access goes through SSM, which does not use port 22.
Head-to-worker traffic uses separate rules that reference the cluster's security
groups, so this setting does not affect it.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable

import yaml

from daylily_ec.state.models import CheckResult, CheckStatus, PreflightReport

PRIVATE_IPV4_RANGES = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)


def _is_private_ipv4_cidr(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        network = ipaddress.IPv4Network(value.strip(), strict=False)
    except ValueError:
        return False
    return any(network.subnet_of(private) for private in PRIVATE_IPV4_RANGES)


def _section(parent: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = parent.get(key)
    return value if isinstance(value, Mapping) else {}


def _load_cluster_document(path: Path) -> dict[str, Any]:
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"Could not read cluster YAML {path}: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"Cluster YAML {path} must be a mapping")
    return document


def _subnet_cidr(ec2_client: Any, subnet_id: str) -> str:
    try:
        response = ec2_client.describe_subnets(SubnetIds=[subnet_id])
    except Exception as exc:
        raise ValueError(f"Unable to look up head node subnet {subnet_id}: {exc}") from exc
    subnets = response.get("Subnets", [])
    if len(subnets) != 1:
        raise ValueError(f"Expected one head node subnet {subnet_id}, found {len(subnets)}")
    cidr = str(subnets[0].get("CidrBlock") or "").strip()
    if not cidr:
        raise ValueError(f"Head node subnet {subnet_id} has no CidrBlock")
    return cidr


def authored_ssh_violations(document: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    head_node = _section(document, "HeadNode")

    allowed = _section(head_node, "Ssh").get("AllowedIps")
    if allowed is not None and not _is_private_ipv4_cidr(allowed):
        problems.append(
            f"HeadNode.Ssh.AllowedIps is {allowed!r}, which is not inside a private IPv4 range."
        )

    if _section(head_node, "Networking").get("SecurityGroups"):
        problems.append(
            "HeadNode.Networking.SecurityGroups replaces the head node security group, "
            "so AllowedIps would be ignored."
        )

    pools = _section(document, "LoginNodes").get("Pools")
    for pool in pools if isinstance(pools, list) else []:
        if not isinstance(pool, Mapping):
            continue
        pool_allowed = _section(pool, "Ssh").get("AllowedIps")
        if pool_allowed is not None and not _is_private_ipv4_cidr(pool_allowed):
            problems.append(
                f"LoginNodes pool {pool.get('Name')!r} sets Ssh.AllowedIps to "
                f"{pool_allowed!r}, which is not inside a private IPv4 range."
            )
    return problems


def restrict_headnode_ssh(cluster_yaml_path: str | Path, ec2_client: Any) -> str:
    path = Path(cluster_yaml_path)
    document = _load_cluster_document(path)
    head_node = document.get("HeadNode")
    if not isinstance(head_node, dict):
        raise ValueError("Rendered cluster YAML is missing HeadNode")
    ssh = head_node.setdefault("Ssh", {})
    if not isinstance(ssh, dict):
        raise ValueError("Rendered cluster YAML has a malformed HeadNode.Ssh.")

    existing = ssh.get("AllowedIps")
    if existing is not None:
        return str(existing)

    subnet_id = str(_section(head_node, "Networking").get("SubnetId") or "").strip()
    if not subnet_id:
        raise ValueError("Rendered cluster YAML is missing HeadNode.Networking.SubnetId.")

    cidr = _subnet_cidr(ec2_client, subnet_id)
    ssh["AllowedIps"] = cidr
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return cidr


def validate_headnode_ssh_contract(cluster_yaml_path: str | Path) -> None:
    document = _load_cluster_document(Path(cluster_yaml_path))
    problems = authored_ssh_violations(document)
    if _section(_section(document, "HeadNode"), "Ssh").get("AllowedIps") is None:
        problems.insert(
            0, "HeadNode.Ssh.AllowedIps is not set, so ParallelCluster would use 0.0.0.0/0."
        )
    if problems:
        raise ValueError("Refusing to expose head node SSH: " + " ".join(problems))


def make_headnode_ssh_preflight_step(
    template_yaml: str | Path,
) -> Callable[[PreflightReport], PreflightReport]:

    def headnode_ssh_preflight(report: PreflightReport) -> PreflightReport:
        path = Path(template_yaml)
        try:
            problems = authored_ssh_violations(_load_cluster_document(path))
        except ValueError as exc:
            problems = [str(exc)]
        if problems:
            report.checks.append(
                CheckResult(
                    id="network.headnode_ssh",
                    status=CheckStatus.FAIL,
                    details={"template": str(path), "problems": problems},
                    remediation=(
                        f"Fix head node SSH in {path}: {' '.join(problems)} "
                        "Leave HeadNode.Ssh.AllowedIps unset so DYEC limits it to the "
                        "head node's subnet."
                    ),
                )
            )
            return report
        report.checks.append(
            CheckResult(
                id="network.headnode_ssh",
                status=CheckStatus.PASS,
                details={"template": str(path)},
            )
        )
        return report

    return headnode_ssh_preflight
