from __future__ import annotations

import pytest

from daylily_ec.cost_context import parse_cost_context, resolve_cost_context


def test_resolves_canonical_cluster_budget_and_default_cost_center() -> None:
    context = resolve_cost_context(
        cluster="pclu-19074",
        cluster_budget_name="pclu-19074",
    )

    assert context.to_dict() == {
        "schema_version": "dyec.cost_context.v1",
        "cluster": "pclu-19074",
        "cluster_budget": "pclu-19074",
        "cost_center": "pclu-19074-ccenter",
        "context_sha256": context.context_sha256,
    }
    assert len(context.context_sha256) == 64
    assert context.legacy_project_used is False


def test_accepts_the_explicitly_authorized_matching_project_alias() -> None:
    context = resolve_cost_context(
        cluster="pclu-19074",
        cluster_budget_name="pclu-19074",
        legacy_project="pclu-19074",
        cost_center="research-a",
    )

    assert context.cluster_budget == "pclu-19074"
    assert context.cost_center == "research-a"
    assert context.legacy_project_used is True


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"cluster": None}, "--cluster is required"),
        (
            {
                "cluster": "pclu-19074",
                "cluster_budget_name": "other-budget",
            },
            "must exactly equal --cluster",
        ),
        (
            {
                "cluster": "pclu-19074",
                "cluster_budget_name": "pclu-19074",
                "legacy_project": "other-budget",
            },
            "disagree",
        ),
    ],
)
def test_rejects_missing_or_conflicting_budget_identity(
    kwargs: dict[str, str | None], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        resolve_cost_context(**kwargs)


def test_context_hash_changes_with_cost_center() -> None:
    first = resolve_cost_context(cluster="pclu-19074", cost_center="research-a")
    second = resolve_cost_context(cluster="pclu-19074", cost_center="research-b")

    assert first.context_sha256 != second.context_sha256


def test_serialized_context_round_trips_with_exact_hash() -> None:
    expected = resolve_cost_context(
        cluster="pclu-19074",
        cluster_budget_name="pclu-19074",
        cost_center="research-a",
    )

    observed = parse_cost_context(expected.to_dict())

    assert observed.to_dict() == expected.to_dict()


@pytest.mark.parametrize(
    "mutation",
    [
        {"context_sha256": "0" * 64},
        {"cluster_budget": "other-budget"},
        {"unsupported": "value"},
    ],
)
def test_serialized_context_rejects_drift_and_unknown_fields(
    mutation: dict[str, str],
) -> None:
    payload = resolve_cost_context(cluster="pclu-19074").to_dict()
    payload.update(mutation)

    with pytest.raises(ValueError):
        parse_cost_context(payload)
