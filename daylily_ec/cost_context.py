"""Canonical DYEC cluster-budget and cost-center identity contract."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass

from daylily_ec.aws.cost_centers import validate_cost_center_name

COST_CONTEXT_SCHEMA_VERSION = "dyec.cost_context.v1"


def _required_text(value: str | None, *, field: str) -> str:
    resolved = str(value or "").strip()
    if not resolved:
        raise ValueError(f"{field} is required")
    if resolved != str(value or ""):
        raise ValueError(f"{field} must not contain surrounding whitespace")
    return resolved


@dataclass(frozen=True)
class CostContext:
    """Resolved identities carried from DYEC into one DayOA controller."""

    cluster: str
    cluster_budget: str
    cost_center: str
    context_sha256: str
    legacy_project_used: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": COST_CONTEXT_SCHEMA_VERSION,
            "cluster": self.cluster,
            "cluster_budget": self.cluster_budget,
            "cost_center": self.cost_center,
            "context_sha256": self.context_sha256,
        }


def resolve_cost_context(
    *,
    cluster: str | None,
    cluster_budget_name: str | None = None,
    cost_center: str | None = None,
    legacy_project: str | None = None,
) -> CostContext:
    """Resolve and bind the explicit controller cost identities.

    A cluster's AWS Budget is always named exactly for the cluster.  The only
    default is the established DYEC-generated cost center
    ``<cluster>-ccenter``.  ``legacy_project`` is the explicitly authorized
    deprecated ``--project`` alias for the cluster budget name; callers are
    responsible for emitting its deprecation warning.
    """

    resolved_cluster = _required_text(cluster, field="--cluster")
    canonical_budget = (
        _required_text(cluster_budget_name, field="--cluster-budget-name")
        if cluster_budget_name is not None
        else None
    )
    deprecated_budget = (
        _required_text(legacy_project, field="--project") if legacy_project is not None else None
    )
    if canonical_budget and deprecated_budget and canonical_budget != deprecated_budget:
        raise ValueError(
            "--cluster-budget-name and deprecated --project disagree; "
            "provide one exact cluster budget identity"
        )
    resolved_budget = canonical_budget or deprecated_budget or resolved_cluster
    if resolved_budget != resolved_cluster:
        raise ValueError("cluster budget name must exactly equal --cluster")

    resolved_cost_center = validate_cost_center_name(
        cost_center if cost_center is not None else f"{resolved_cluster}-ccenter"
    )
    identity = {
        "schema_version": COST_CONTEXT_SCHEMA_VERSION,
        "cluster": resolved_cluster,
        "cluster_budget": resolved_budget,
        "cost_center": resolved_cost_center,
    }
    digest = hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return CostContext(
        cluster=resolved_cluster,
        cluster_budget=resolved_budget,
        cost_center=resolved_cost_center,
        context_sha256=digest,
        legacy_project_used=deprecated_budget is not None,
    )


def parse_cost_context(payload: Mapping[str, object]) -> CostContext:
    """Validate an exact serialized cost-context receipt and its digest."""

    required = {
        "schema_version",
        "cluster",
        "cluster_budget",
        "cost_center",
        "context_sha256",
    }
    if set(payload) != required:
        raise ValueError("cost-context receipt fields are invalid")
    if payload.get("schema_version") != COST_CONTEXT_SCHEMA_VERSION:
        raise ValueError(f"cost-context receipt schema must be {COST_CONTEXT_SCHEMA_VERSION}")
    for field in ("cluster", "cluster_budget", "cost_center", "context_sha256"):
        if not isinstance(payload.get(field), str):
            raise TypeError(f"cost-context receipt {field} must be text")
    resolved = resolve_cost_context(
        cluster=str(payload["cluster"]),
        cluster_budget_name=str(payload["cluster_budget"]),
        cost_center=str(payload["cost_center"]),
    )
    if payload["context_sha256"] != resolved.context_sha256:
        raise ValueError("cost-context receipt hash does not match its identities")
    return resolved


__all__ = [
    "COST_CONTEXT_SCHEMA_VERSION",
    "CostContext",
    "parse_cost_context",
    "resolve_cost_context",
]
