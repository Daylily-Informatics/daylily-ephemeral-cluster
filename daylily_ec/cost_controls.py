"""Read-only, bounded cluster budget and cost-center status receipts."""

from __future__ import annotations

import shlex
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from daylily_ec.aws.budgets import describe_budget
from daylily_ec.aws.cost_centers import (
    DEFAULT_COST_CENTER_HOME_REGION,
    DEFAULT_COST_CENTER_TABLE,
    DEFAULT_COST_CENTER_USAGE_TABLE,
    CostCenter,
    CostCenterUsage,
    cost_center_is_expired,
    get_cost_center,
    get_cost_center_usage,
    validate_cost_center_name,
)

COST_CONTROL_STATUS_SCHEMA = "dyec.cost_controls.status.v1"
BUDGET_WARNING_PERCENT = Decimal(80)
BUDGET_FAILURE_PERCENT = Decimal(100)
DEFAULT_COST_CENTER_MAX_USAGE_AGE_HOURS = 64

_SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}


class CostControlStatusError(ValueError):
    """Raised when an explicit cost-control identity is invalid."""


def _utc(value: datetime | None = None) -> datetime:
    resolved = value or datetime.now(timezone.utc)
    if resolved.tzinfo is None:
        raise CostControlStatusError("Cost-control observation time must include a timezone.")
    return resolved.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _decimal(value: Any, *, positive: bool = False) -> Decimal | None:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not parsed.is_finite() or parsed < 0 or (positive and parsed <= 0):
        return None
    return parsed


def _decimal_text(value: Decimal) -> str:
    rendered = format(value, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered or "0"


def _command(*parts: str) -> str:
    return shlex.join(parts)


def _alert(
    code: str,
    severity: str,
    message: str,
    *,
    source_command: str,
) -> dict[str, str]:
    return {
        "code": code,
        "severity": severity,
        "message": message,
        "source_command": source_command,
    }


def sort_alerts(alerts: list[dict[str, str]]) -> list[dict[str, str]]:
    """Return a deterministic severity/code/message ordering."""

    return sorted(
        alerts,
        key=lambda row: (
            _SEVERITY_ORDER.get(str(row.get("severity")), 99),
            str(row.get("code")),
            str(row.get("message")),
            str(row.get("source_command")),
        ),
    )


def _budget_section(
    *,
    budgets_client: Any,
    account_id: str,
    budget_name: str,
    observed_at: str,
    source_command: str,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    alerts: list[dict[str, str]] = []
    try:
        budget = describe_budget(budgets_client, account_id, budget_name)
    except Exception:  # noqa: BLE001 - provider diagnostics must stay bounded
        reason_codes = ["cluster_budget_provider_unavailable"]
        alerts.append(
            _alert(
                reason_codes[0],
                "critical",
                f"Budget {budget_name}: unavailable",
                source_command=source_command,
            )
        )
        return (
            {
                "source_command": source_command,
                "observed_at": observed_at,
                "freshness": {"status": "fresh", "age_seconds": 0},
                "complete": False,
                "reason_codes": reason_codes,
                "data": None,
            },
            alerts,
        )

    if budget is None:
        alerts.append(
            _alert(
                "cluster_budget_missing",
                "critical",
                f"Budget {budget_name}: missing",
                source_command=source_command,
            )
        )
        return (
            {
                "source_command": source_command,
                "observed_at": observed_at,
                "freshness": {"status": "fresh", "age_seconds": 0},
                "complete": True,
                "reason_codes": [],
                "data": {
                    "name": budget_name,
                    "exists": False,
                    "monthly_cap_usd": None,
                    "actual_spend_usd": None,
                    "forecast_spend_usd": None,
                    "percent_used": None,
                    "thresholds_percent": {
                        "warning": int(BUDGET_WARNING_PERCENT),
                        "failure": int(BUDGET_FAILURE_PERCENT),
                    },
                },
            },
            alerts,
        )

    limit = budget.get("BudgetLimit") if isinstance(budget, dict) else None
    calculated = budget.get("CalculatedSpend") if isinstance(budget, dict) else None
    actual = calculated.get("ActualSpend") if isinstance(calculated, dict) else None
    forecast = calculated.get("ForecastedSpend") if isinstance(calculated, dict) else None
    cap = _decimal(limit.get("Amount") if isinstance(limit, dict) else None, positive=True)
    spent = _decimal(actual.get("Amount") if isinstance(actual, dict) else None)
    forecasted = _decimal(forecast.get("Amount") if isinstance(forecast, dict) else None)
    units_valid = bool(
        isinstance(limit, dict)
        and isinstance(actual, dict)
        and limit.get("Unit") == "USD"
        and actual.get("Unit") == "USD"
        and (not isinstance(forecast, dict) or forecast.get("Unit") in {None, "", "USD"})
    )
    if cap is None or spent is None or not units_valid:
        reason_codes = ["cluster_budget_values_invalid"]
        alerts.append(
            _alert(
                reason_codes[0],
                "critical",
                f"Budget {budget_name}: invalid status values",
                source_command=source_command,
            )
        )
        return (
            {
                "source_command": source_command,
                "observed_at": observed_at,
                "freshness": {"status": "fresh", "age_seconds": 0},
                "complete": False,
                "reason_codes": reason_codes,
                "data": None,
            },
            alerts,
        )

    percent_used = (spent / cap) * Decimal(100)
    if percent_used >= BUDGET_FAILURE_PERCENT:
        alerts.append(
            _alert(
                "cluster_budget_exhausted",
                "critical",
                f"Budget {budget_name}: {_decimal_text(percent_used.quantize(Decimal('0.01')))}%",
                source_command=source_command,
            )
        )
    elif percent_used >= BUDGET_WARNING_PERCENT:
        alerts.append(
            _alert(
                "cluster_budget_warning",
                "warning",
                f"Budget {budget_name}: {_decimal_text(percent_used.quantize(Decimal('0.01')))}%",
                source_command=source_command,
            )
        )

    return (
        {
            "source_command": source_command,
            "observed_at": observed_at,
            "freshness": {"status": "fresh", "age_seconds": 0},
            "complete": True,
            "reason_codes": [],
            "data": {
                "name": budget_name,
                "exists": True,
                "monthly_cap_usd": _decimal_text(cap),
                "actual_spend_usd": _decimal_text(spent),
                "forecast_spend_usd": (
                    _decimal_text(forecasted) if forecasted is not None else None
                ),
                "percent_used": float(percent_used.quantize(Decimal("0.01"))),
                "thresholds_percent": {
                    "warning": int(BUDGET_WARNING_PERCENT),
                    "failure": int(BUDGET_FAILURE_PERCENT),
                },
            },
        },
        alerts,
    )


def _usage_data(
    usage: CostCenterUsage | None,
    center: CostCenter,
    *,
    now: datetime,
) -> tuple[dict[str, Any], list[str]]:
    if usage is None:
        return (
            {
                "available": False,
                "month": now.strftime("%Y-%m"),
                "monthly_spend_usd": None,
                "latest_processed_hour": None,
                "age_hours": None,
                "max_age_hours": center.max_usage_age_hours
                or DEFAULT_COST_CENTER_MAX_USAGE_AGE_HOURS,
                "cap_exhausted": None,
                "telemetry_only": True,
            },
            ["cost_center_usage_missing"],
        )
    max_age = center.max_usage_age_hours or DEFAULT_COST_CENTER_MAX_USAGE_AGE_HOURS
    reason_codes: list[str] = []
    try:
        processed = datetime.fromisoformat(usage.latest_processed_hour.replace("Z", "+00:00"))
        if processed.tzinfo is None:
            raise ValueError("usage timestamp has no timezone")
        processed = processed.astimezone(timezone.utc)
        age_hours = max(Decimal(0), Decimal(str((now - processed).total_seconds())) / 3600)
    except (ValueError, TypeError):
        age_hours = None
        reason_codes.append("cost_center_usage_timestamp_invalid")
    if age_hours is not None and age_hours > max_age:
        reason_codes.append("cost_center_usage_stale")
    exhausted = usage.monthly_spend_usd >= center.monthly_cap_usd
    if exhausted:
        reason_codes.append("cost_center_usage_cap_reached")
    return (
        {
            "available": True,
            "month": usage.month,
            "monthly_spend_usd": _decimal_text(usage.monthly_spend_usd),
            "latest_processed_hour": usage.latest_processed_hour,
            "age_hours": (
                float(age_hours.quantize(Decimal("0.01"))) if age_hours is not None else None
            ),
            "max_age_hours": max_age,
            "cap_exhausted": exhausted,
            "telemetry_only": True,
        },
        reason_codes,
    )


def _cost_center_section(
    *,
    dynamodb_client: Any,
    cost_center_name: str,
    now: datetime,
    observed_at: str,
    source_command: str,
    table_name: str,
    usage_table_name: str,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    alerts: list[dict[str, str]] = []
    try:
        center = get_cost_center(
            dynamodb_client,
            cost_center_name,
            table_name=table_name,
            allow_missing=True,
        )
    except Exception:  # noqa: BLE001 - provider diagnostics must stay bounded
        reason_codes = ["cost_center_provider_unavailable"]
        alerts.append(
            _alert(
                reason_codes[0],
                "critical",
                f"CCenter {cost_center_name}: unavailable",
                source_command=source_command,
            )
        )
        return (
            {
                "source_command": source_command,
                "observed_at": observed_at,
                "freshness": {"status": "fresh", "age_seconds": 0},
                "complete": False,
                "reason_codes": reason_codes,
                "data": None,
            },
            alerts,
        )

    if center is None:
        alerts.append(
            _alert(
                "cost_center_missing",
                "critical",
                f"CCenter {cost_center_name}: missing",
                source_command=source_command,
            )
        )
        return (
            {
                "source_command": source_command,
                "observed_at": observed_at,
                "freshness": {"status": "fresh", "age_seconds": 0},
                "complete": True,
                "reason_codes": [],
                "data": {
                    "name": cost_center_name,
                    "exists": False,
                    "admission_ready": False,
                    "usage": None,
                },
            },
            alerts,
        )

    expired = cost_center_is_expired(center, now=now)
    admission_ready = center.status == "active" and not expired
    if center.status != "active":
        alerts.append(
            _alert(
                "cost_center_inactive",
                "critical",
                f"CCenter {cost_center_name}: {center.status}",
                source_command=source_command,
            )
        )
    elif expired:
        alerts.append(
            _alert(
                "cost_center_expired",
                "critical",
                f"CCenter {cost_center_name}: expired",
                source_command=source_command,
            )
        )

    try:
        usage = get_cost_center_usage(
            dynamodb_client,
            cost_center_name,
            month=now.strftime("%Y-%m"),
            usage_table_name=usage_table_name,
            allow_missing=True,
        )
        usage_payload, usage_reasons = _usage_data(usage, center, now=now)
    except Exception:  # noqa: BLE001 - telemetry failure is bounded and non-admission
        usage_payload = {
            "available": False,
            "month": now.strftime("%Y-%m"),
            "monthly_spend_usd": None,
            "latest_processed_hour": None,
            "age_hours": None,
            "max_age_hours": center.max_usage_age_hours or DEFAULT_COST_CENTER_MAX_USAGE_AGE_HOURS,
            "cap_exhausted": None,
            "telemetry_only": True,
        }
        usage_reasons = ["cost_center_usage_provider_unavailable"]

    for reason in usage_reasons:
        messages = {
            "cost_center_usage_missing": f"CCenter {cost_center_name}: usage telemetry missing",
            "cost_center_usage_timestamp_invalid": (
                f"CCenter {cost_center_name}: usage telemetry timestamp invalid"
            ),
            "cost_center_usage_stale": f"CCenter {cost_center_name}: usage telemetry stale",
            "cost_center_usage_cap_reached": (f"CCenter {cost_center_name}: telemetry cap reached"),
            "cost_center_usage_provider_unavailable": (
                f"CCenter {cost_center_name}: usage telemetry unavailable"
            ),
        }
        alerts.append(_alert(reason, "warning", messages[reason], source_command=source_command))

    data = center.to_dict()
    data.update(
        {
            "exists": True,
            "expired": expired,
            "admission_ready": admission_ready,
            "admission_scope": "registry_status_and_lifecycle",
            "principal_authorization_evaluated": False,
            "usage": usage_payload,
        }
    )
    return (
        {
            "source_command": source_command,
            "observed_at": observed_at,
            "freshness": {"status": "fresh", "age_seconds": 0},
            "complete": True,
            "reason_codes": [],
            "data": data,
        },
        alerts,
    )


def build_cost_control_status(
    *,
    budgets_client: Any,
    dynamodb_client: Any,
    account_id: str,
    profile: str,
    region: str,
    cluster: str,
    cluster_budget_name: str,
    cost_center_name: str,
    now: datetime | None = None,
    home_region: str = DEFAULT_COST_CENTER_HOME_REGION,
    table_name: str = DEFAULT_COST_CENTER_TABLE,
    usage_table_name: str = DEFAULT_COST_CENTER_USAGE_TABLE,
) -> dict[str, Any]:
    """Build a read-only status receipt from already-created provider clients."""

    resolved_profile = str(profile or "").strip()
    resolved_region = str(region or "").strip()
    resolved_cluster = str(cluster or "").strip()
    resolved_budget = str(cluster_budget_name or "").strip()
    if not all((resolved_profile, resolved_region, resolved_cluster, resolved_budget)):
        raise CostControlStatusError(
            "Exact profile, region, cluster, and cluster budget name are required."
        )
    if resolved_budget != resolved_cluster:
        raise CostControlStatusError(
            "--cluster-budget-name must exactly equal --cluster for a DYEC cluster."
        )
    try:
        resolved_cost_center = validate_cost_center_name(cost_center_name)
    except Exception as exc:
        raise CostControlStatusError(str(exc)) from exc
    if not str(account_id or "").strip():
        raise CostControlStatusError("Exact AWS account identity is required.")

    captured = _utc(now)
    observed_at = _iso(captured)
    source_command = _command(
        "dyec",
        "--json",
        "cost-controls",
        "status",
        "--profile",
        resolved_profile,
        "--region",
        resolved_region,
        "--cluster",
        resolved_cluster,
        "--cluster-budget-name",
        resolved_budget,
        "--cost-center",
        resolved_cost_center,
    )
    budget, budget_alerts = _budget_section(
        budgets_client=budgets_client,
        account_id=str(account_id).strip(),
        budget_name=resolved_budget,
        observed_at=observed_at,
        source_command=source_command,
    )
    center, center_alerts = _cost_center_section(
        dynamodb_client=dynamodb_client,
        cost_center_name=resolved_cost_center,
        now=captured,
        observed_at=observed_at,
        source_command=source_command,
        table_name=table_name,
        usage_table_name=usage_table_name,
    )
    alerts = sort_alerts([*budget_alerts, *center_alerts])
    complete = budget["complete"] is True and center["complete"] is True
    admission_ready = bool(
        complete
        and budget.get("data")
        and budget["data"].get("exists") is True
        and (budget["data"].get("percent_used") or 0) < float(BUDGET_FAILURE_PERCENT)
        and center.get("data")
        and center["data"].get("admission_ready") is True
    )
    status = "incomplete"
    if complete:
        status = (
            "critical"
            if any(row["severity"] == "critical" for row in alerts)
            else ("warning" if alerts else "ok")
        )
    return {
        "schema_version": COST_CONTROL_STATUS_SCHEMA,
        "ok": complete,
        "status": status,
        "complete": complete,
        "observed_at": observed_at,
        "profile": resolved_profile,
        "region": resolved_region,
        "cluster": resolved_cluster,
        "cluster_budget": budget,
        "cost_center": center,
        "cost_center_home_region": home_region,
        "admission_ready": admission_ready,
        "alerts": alerts,
    }


def collect_cost_control_status(
    *,
    profile: str,
    region: str,
    cluster: str,
    cluster_budget_name: str,
    cost_center_name: str,
    now: datetime | None = None,
    home_region: str = DEFAULT_COST_CENTER_HOME_REGION,
) -> dict[str, Any]:
    """Collect one status using only read-only AWS Budget/DynamoDB calls."""

    from daylily_ec.aws.context import AWSContext

    context = AWSContext.build_region(region, profile=profile)
    dynamodb = context.session.client("dynamodb", region_name=home_region)
    return build_cost_control_status(
        budgets_client=context.client("budgets"),
        dynamodb_client=dynamodb,
        account_id=context.account_id,
        profile=context.profile,
        region=context.region,
        cluster=cluster,
        cluster_budget_name=cluster_budget_name,
        cost_center_name=cost_center_name,
        now=now,
        home_region=home_region,
    )


__all__ = [
    "BUDGET_FAILURE_PERCENT",
    "BUDGET_WARNING_PERCENT",
    "COST_CONTROL_STATUS_SCHEMA",
    "CostControlStatusError",
    "build_cost_control_status",
    "collect_cost_control_status",
    "sort_alerts",
]
