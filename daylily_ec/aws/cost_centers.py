"""Global cost-center registry backed by DynamoDB."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

DEFAULT_COST_CENTER_HOME_REGION = "us-west-2"
DEFAULT_COST_CENTER_TABLE = "dayec-cost-centers"
DEFAULT_COST_CENTER_USAGE_TABLE = "dayec-cost-center-usage"
REGIONAL_ADMISSION_RECORD_KIND = "regional_cluster_admission.v1"
REGIONAL_ADMISSION_KEY_PREFIX = "__dyec_regional_admission__:"
RESERVED_IDLE_COST_CENTER = "idle"
MAX_COST_CENTER_USAGE_AGE_HOURS = 24 * 90

VALID_STATUSES = {"active", "disabled", "system"}
COST_CENTER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@+-]{0,127}$")
MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
ACTIVE_UNTIL_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


class CostCenterError(RuntimeError):
    """Raised when cost-center registry operations cannot continue safely."""


@dataclass(frozen=True)
class CostCenter:
    name: str
    status: str
    monthly_cap_usd: Decimal
    allowed_users: tuple[str, ...]
    allowed_groups: tuple[str, ...]
    owner_emails: tuple[str, ...]
    notes: str
    created_at: str
    created_by_arn: str
    updated_at: str
    updated_by_arn: str
    disabled_at: str = ""
    disabled_reason: str = ""
    max_usage_age_hours: int | None = None
    active_until: str = ""

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "cost_center": self.name,
            "status": self.status,
            "monthly_cap_usd": str(self.monthly_cap_usd),
            "allowed_users": list(self.allowed_users),
            "allowed_groups": list(self.allowed_groups),
            "owner_emails": list(self.owner_emails),
            "notes": self.notes,
            "created_at": self.created_at,
            "created_by_arn": self.created_by_arn,
            "updated_at": self.updated_at,
            "updated_by_arn": self.updated_by_arn,
            "disabled_at": self.disabled_at,
            "disabled_reason": self.disabled_reason,
            "active_until": self.active_until,
        }
        if self.max_usage_age_hours is not None:
            payload["max_usage_age_hours"] = self.max_usage_age_hours
        return payload


@dataclass(frozen=True)
class CostCenterUsage:
    name: str
    month: str
    monthly_spend_usd: Decimal
    latest_processed_hour: str
    updated_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "cost_center": self.name,
            "month": self.month,
            "monthly_spend_usd": str(self.monthly_spend_usd),
            "latest_processed_hour": self.latest_processed_hour,
            "updated_at": self.updated_at,
        }


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def validate_cost_center_name(name: str, *, allow_idle: bool = False) -> str:
    value = str(name or "").strip()
    if not value:
        raise CostCenterError("Cost-center name must be non-empty.")
    if value.startswith("__dyec_"):
        raise CostCenterError("The reserved native control-record prefix cannot be used for ordinary cost centers.")
    if any(ch.isspace() for ch in value) or "|" in value:
        raise CostCenterError("Cost-center name must not contain whitespace or '|'.")
    if not COST_CENTER_NAME_RE.fullmatch(value):
        raise CostCenterError(
            "Cost-center name must start with a letter or number and contain only "
            "letters, numbers, '.', '_', ':', '@', '+', or '-'."
        )
    if value == RESERVED_IDLE_COST_CENTER and not allow_idle:
        raise CostCenterError("'idle' is a reserved system cost center.")
    return value


def validate_month(month: str) -> str:
    value = str(month or "").strip()
    if not MONTH_RE.fullmatch(value):
        raise CostCenterError("Usage month must be YYYY-MM.")
    return value


def validate_latest_processed_hour(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise CostCenterError("latest_processed_hour must be non-empty.")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CostCenterError("latest_processed_hour must be an ISO-8601 timestamp.") from exc
    if parsed.tzinfo is None:
        raise CostCenterError("latest_processed_hour must include a timezone.")
    utc = parsed.astimezone(timezone.utc).replace(microsecond=0)
    if utc.minute != 0 or utc.second != 0:
        raise CostCenterError("latest_processed_hour must be rounded to the UTC hour.")
    return utc.isoformat().replace("+00:00", "Z")


def validate_active_until(value: str | None) -> str:
    """Validate the optional exclusive UTC end of a cost center's active lifetime."""

    text = "" if value is None else str(value)
    if not text:
        return ""
    if not ACTIVE_UNTIL_RE.fullmatch(text):
        raise CostCenterError("active_until must be exactly YYYY-MM-DDTHH:MM:SSZ in UTC.")
    try:
        datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise CostCenterError("active_until must be a valid UTC datetime.") from exc
    return text


def cost_center_is_expired(
    item: CostCenter,
    *,
    now: datetime | str | None = None,
) -> bool:
    """Return whether an active-until boundary has been reached."""

    active_until = validate_active_until(item.active_until)
    if not active_until:
        return False
    current: datetime
    if isinstance(now, str):
        try:
            current = datetime.fromisoformat(now.replace("Z", "+00:00"))
        except ValueError as exc:
            raise CostCenterError(
                "Cost-center lifecycle comparison time must be an ISO-8601 timestamp."
            ) from exc
    else:
        current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise CostCenterError("Cost-center lifecycle comparison time must include a timezone.")
    expires = datetime.strptime(active_until, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc) >= expires


def validate_max_usage_age_hours(value: int | str | None) -> int | None:
    """Validate an optional per-cost-center freshness limit in hours."""

    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if not re.fullmatch(r"[1-9][0-9]*", text):
        raise CostCenterError("max_usage_age_hours must be a positive integer number of hours.")
    hours = int(text)
    if hours > MAX_COST_CENTER_USAGE_AGE_HOURS:
        raise CostCenterError(
            "max_usage_age_hours must not exceed "
            f"{MAX_COST_CENTER_USAGE_AGE_HOURS} hours (90 days)."
        )
    return hours


def ensure_cost_center_registry(
    dynamodb_client: Any,
    *,
    table_name: str = DEFAULT_COST_CENTER_TABLE,
    usage_table_name: str = DEFAULT_COST_CENTER_USAGE_TABLE,
    actor_arn: str = "",
    now: str | None = None,
) -> dict[str, str]:
    """Ensure registry and usage tables exist and reserve system `idle`."""
    _ensure_registry_table(dynamodb_client, table_name)
    _ensure_usage_table(dynamodb_client, usage_table_name)
    timestamp = now or utc_now_iso()
    idle = get_cost_center(
        dynamodb_client,
        RESERVED_IDLE_COST_CENTER,
        table_name=table_name,
        allow_missing=True,
        allow_idle=True,
    )
    if idle is None:
        _put_cost_center(
            dynamodb_client,
            table_name,
            CostCenter(
                name=RESERVED_IDLE_COST_CENTER,
                status="system",
                monthly_cap_usd=Decimal("0"),
                allowed_users=(),
                allowed_groups=(),
                owner_emails=(),
                notes="System-owned idle allocation bucket.",
                created_at=timestamp,
                created_by_arn=actor_arn,
                updated_at=timestamp,
                updated_by_arn=actor_arn,
            ),
            condition="attribute_not_exists(cost_center)",
        )
    elif idle.status != "system":
        raise CostCenterError("Reserved 'idle' cost center exists but is not system-owned.")

    return {"registry_table": table_name, "usage_table": usage_table_name, "idle": "system"}


def create_cost_center(
    dynamodb_client: Any,
    name: str,
    *,
    monthly_cap_usd: str | Decimal,
    allowed_users: Sequence[str] = (),
    allowed_groups: Sequence[str] = (),
    owner_emails: Sequence[str] = (),
    notes: str = "",
    max_usage_age_hours: int | str | None = None,
    active_until: str | None = None,
    actor_arn: str = "",
    table_name: str = DEFAULT_COST_CENTER_TABLE,
    now: str | None = None,
) -> CostCenter:
    resolved_name = validate_cost_center_name(name)
    cap = _validate_decimal(monthly_cap_usd, field="monthly_cap_usd")
    if cap <= 0:
        raise CostCenterError(
            "monthly_cap_usd must be greater than zero for an active cost center."
        )
    users = _normalize_list(allowed_users, field="allowed_users")
    groups = _normalize_list(allowed_groups, field="allowed_groups")
    if not users and not groups:
        raise CostCenterError("At least one allowed user or allowed group is required.")
    max_age_hours = validate_max_usage_age_hours(max_usage_age_hours)
    timestamp = now or utc_now_iso()
    item = CostCenter(
        name=resolved_name,
        status="active",
        monthly_cap_usd=cap,
        allowed_users=users,
        allowed_groups=groups,
        owner_emails=_normalize_list(owner_emails, field="owner_emails"),
        notes=str(notes or ""),
        created_at=timestamp,
        created_by_arn=actor_arn,
        updated_at=timestamp,
        updated_by_arn=actor_arn,
        max_usage_age_hours=max_age_hours,
        active_until=validate_active_until(active_until),
    )
    _put_cost_center(
        dynamodb_client, table_name, item, condition="attribute_not_exists(cost_center)"
    )
    return item


def ensure_active_cost_center(
    dynamodb_client: Any,
    name: str,
    *,
    monthly_cap_usd: str | Decimal,
    allowed_users: Sequence[str] = (),
    allowed_groups: Sequence[str] = (),
    owner_emails: Sequence[str] = (),
    notes: str = "",
    actor_arn: str = "",
    table_name: str = DEFAULT_COST_CENTER_TABLE,
    usage_table_name: str = DEFAULT_COST_CENTER_USAGE_TABLE,
    now: str | None = None,
) -> tuple[CostCenter, bool]:
    """Ensure one explicit active cost center is ready for immediate Slurm use.

    Existing rows are accepted only when their active authorization and cap
    exactly match the requested operational contract.  This prevents a retry
    from silently changing ownership or a spending cap.
    """

    resolved_name = validate_cost_center_name(name)
    cap = _validate_decimal(monthly_cap_usd, field="monthly_cap_usd")
    if cap <= 0:
        raise CostCenterError(
            "monthly_cap_usd must be greater than zero for an active cost center."
        )
    users = _normalize_list(allowed_users, field="allowed_users")
    groups = _normalize_list(allowed_groups, field="allowed_groups")
    owners = _normalize_list(owner_emails, field="owner_emails")
    if not users and not groups:
        raise CostCenterError("At least one allowed user or allowed group is required.")
    if len(owners) != 1:
        raise CostCenterError("Exactly one canonical owner email is required.")
    controlled_notes = str(notes or "")

    _require_existing_active_cost_center_tables(
        dynamodb_client,
        table_name=table_name,
        usage_table_name=usage_table_name,
    )
    existing = get_cost_center(
        dynamodb_client,
        resolved_name,
        table_name=table_name,
        allow_missing=True,
    )
    was_created = False
    if existing is None:
        try:
            create_cost_center(
                dynamodb_client,
                resolved_name,
                monthly_cap_usd=cap,
                allowed_users=users,
                allowed_groups=groups,
                owner_emails=owners,
                notes=controlled_notes,
                actor_arn=actor_arn,
                table_name=table_name,
                now=now,
            )
            was_created = True
        except CostCenterError:
            # A concurrent exact conditional put is safe.  No other create
            # error is treated as success: the strong reread below must find
            # and exactly verify the authoritative row.
            pass
        existing = get_cost_center(
            dynamodb_client,
            resolved_name,
            table_name=table_name,
            allow_missing=True,
        )
        if existing is None:
            raise CostCenterError(
                f"Cost center '{resolved_name}' was not created and no authoritative row exists."
            )

    mismatch: list[str] = []
    if existing.status != "active":
        mismatch.append("status")
    if existing.monthly_cap_usd != cap:
        mismatch.append("monthly_cap_usd")
    if existing.allowed_users != users:
        mismatch.append("allowed_users")
    if existing.allowed_groups != groups:
        mismatch.append("allowed_groups")
    if existing.owner_emails != owners:
        mismatch.append("owner_emails")
    if existing.notes != controlled_notes:
        mismatch.append("notes")
    if existing.max_usage_age_hours is not None:
        mismatch.append("max_usage_age_hours")
    if existing.active_until:
        mismatch.append("active_until")
    if cost_center_is_expired(existing, now=now):
        mismatch.append("expired")
    if mismatch:
        raise CostCenterError(
            f"Cost center '{resolved_name}' already exists but does not match the explicit "
            "DYEC create inputs (mismatched fields only): "
            + ", ".join(mismatch)
            + ". Edit it explicitly with `dyec cost-centers edit` or choose another name."
        )

    return existing, was_created


def _require_existing_active_cost_center_tables(
    dynamodb_client: Any,
    *,
    table_name: str,
    usage_table_name: str,
) -> None:
    expected_schemas = {
        "registry": [{"AttributeName": "cost_center", "KeyType": "HASH"}],
        "usage": [
            {"AttributeName": "cost_center", "KeyType": "HASH"},
            {"AttributeName": "month", "KeyType": "RANGE"},
        ],
    }
    for label, name in (("registry", table_name), ("usage", usage_table_name)):
        try:
            table = dynamodb_client.describe_table(TableName=name).get("Table") or {}
        except Exception as exc:
            raise CostCenterError(
                f"Required cost-center {label} table is unavailable; bootstrap is not implicit."
            ) from exc
        if table.get("TableStatus") != "ACTIVE":
            raise CostCenterError(f"Required cost-center {label} table is not ACTIVE.")
        if table.get("KeySchema") != expected_schemas[label]:
            raise CostCenterError(f"Required cost-center {label} table schema does not match.")


def edit_cost_center(
    dynamodb_client: Any,
    name: str,
    *,
    monthly_cap_usd: str | Decimal | None = None,
    allowed_users: Sequence[str] | None = None,
    allowed_groups: Sequence[str] | None = None,
    owner_emails: Sequence[str] | None = None,
    notes: str | None = None,
    status: str | None = None,
    max_usage_age_hours: int | str | None = None,
    active_until: str | None = None,
    clear_active_until: bool = False,
    actor_arn: str = "",
    table_name: str = DEFAULT_COST_CENTER_TABLE,
    now: str | None = None,
    expected_updated_at: str | None = None,
) -> CostCenter:
    resolved_name = validate_cost_center_name(name)
    current = get_cost_center(dynamodb_client, resolved_name, table_name=table_name)
    if expected_updated_at is not None and current.updated_at != expected_updated_at:
        raise CostCenterError("Cost center changed since review")
    changes = [
        monthly_cap_usd is not None,
        allowed_users is not None,
        allowed_groups is not None,
        owner_emails is not None,
        notes is not None,
        status is not None,
        max_usage_age_hours is not None,
        active_until is not None,
        clear_active_until,
    ]
    if not any(changes):
        raise CostCenterError("No edit fields were provided.")
    if status is not None and status not in {"active", "disabled"}:
        raise CostCenterError("Cost-center status must be active or disabled.")
    if active_until is not None and clear_active_until:
        raise CostCenterError("active_until and clear_active_until are mutually exclusive.")
    users = (
        current.allowed_users
        if allowed_users is None
        else _normalize_list(allowed_users, field="allowed_users")
    )
    groups = (
        current.allowed_groups
        if allowed_groups is None
        else _normalize_list(allowed_groups, field="allowed_groups")
    )
    if not users and not groups:
        raise CostCenterError("At least one allowed user or allowed group is required.")
    if clear_active_until:
        resolved_active_until = ""
    elif active_until is None:
        resolved_active_until = current.active_until
    else:
        resolved_active_until = validate_active_until(active_until)
    timestamp = now or utc_now_iso()
    updated = CostCenter(
        name=current.name,
        status=current.status if status is None else status,
        monthly_cap_usd=current.monthly_cap_usd
        if monthly_cap_usd is None
        else _validate_decimal(monthly_cap_usd, field="monthly_cap_usd"),
        allowed_users=users,
        allowed_groups=groups,
        owner_emails=current.owner_emails
        if owner_emails is None
        else _normalize_list(owner_emails, field="owner_emails"),
        notes=current.notes if notes is None else str(notes),
        created_at=current.created_at,
        created_by_arn=current.created_by_arn,
        updated_at=timestamp,
        updated_by_arn=actor_arn,
        disabled_at=current.disabled_at,
        disabled_reason=current.disabled_reason,
        max_usage_age_hours=current.max_usage_age_hours
        if max_usage_age_hours is None
        else validate_max_usage_age_hours(max_usage_age_hours),
        active_until=resolved_active_until,
    )
    if expected_updated_at is not None:
        dynamodb_client.put_item(TableName=table_name, Item=_cost_center_to_item(updated),
            ConditionExpression="attribute_exists(cost_center) AND updated_at = :expected",
            ExpressionAttributeValues={":expected": {"S": expected_updated_at}})
    else:
        _put_cost_center(dynamodb_client, table_name, updated, condition="attribute_exists(cost_center)")
    return updated


def disable_cost_center(
    dynamodb_client: Any,
    name: str,
    *,
    reason: str,
    actor_arn: str = "",
    table_name: str = DEFAULT_COST_CENTER_TABLE,
    now: str | None = None,
) -> CostCenter:
    resolved_name = validate_cost_center_name(name)
    if not str(reason or "").strip():
        raise CostCenterError("A disable reason is required.")
    current = get_cost_center(dynamodb_client, resolved_name, table_name=table_name)
    timestamp = now or utc_now_iso()
    updated = CostCenter(
        name=current.name,
        status="disabled",
        monthly_cap_usd=current.monthly_cap_usd,
        allowed_users=current.allowed_users,
        allowed_groups=current.allowed_groups,
        owner_emails=current.owner_emails,
        notes=current.notes,
        created_at=current.created_at,
        created_by_arn=current.created_by_arn,
        updated_at=timestamp,
        updated_by_arn=actor_arn,
        disabled_at=timestamp,
        disabled_reason=str(reason).strip(),
        max_usage_age_hours=current.max_usage_age_hours,
        active_until=current.active_until,
    )
    _put_cost_center(
        dynamodb_client, table_name, updated, condition="attribute_exists(cost_center)"
    )
    return updated


def get_cost_center(
    dynamodb_client: Any,
    name: str,
    *,
    table_name: str = DEFAULT_COST_CENTER_TABLE,
    allow_missing: bool = False,
    allow_idle: bool = False,
) -> CostCenter | None:
    resolved_name = validate_cost_center_name(name, allow_idle=allow_idle)
    response = dynamodb_client.get_item(
        TableName=table_name,
        Key={"cost_center": {"S": resolved_name}},
        ConsistentRead=True,
    )
    raw = response.get("Item")
    if not raw:
        if allow_missing:
            return None
        raise CostCenterError(f"Cost center '{resolved_name}' does not exist.")
    if raw.get("record_kind") and raw["record_kind"] != {"S": "cost_center"}:
        raise CostCenterError("The exact registry key is a typed control record, not a cost center.")
    return _cost_center_from_item(raw)


def list_cost_centers(
    dynamodb_client: Any,
    *,
    table_name: str = DEFAULT_COST_CENTER_TABLE,
    status: str = "all",
) -> list[CostCenter]:
    if status not in VALID_STATUSES | {"all"}:
        raise CostCenterError("status must be active, disabled, system, or all.")
    items: list[CostCenter] = []
    kwargs: dict[str, Any] = {"TableName": table_name}
    while True:
        response = dynamodb_client.scan(**kwargs)
        for raw in response.get("Items", []):
            kind = raw.get("record_kind")
            if kind is not None:
                key = (raw.get("cost_center") or {}).get("S", "")
                if kind == {"S": REGIONAL_ADMISSION_RECORD_KIND} and key.startswith(REGIONAL_ADMISSION_KEY_PREFIX):
                    continue
                if kind != {"S": "cost_center"}:
                    raise CostCenterError("Registry row has an unknown or malformed record kind/key; no business row was hidden.")
            item = _cost_center_from_item(raw)
            if status == "all" or item.status == status:
                items.append(item)
        token = response.get("LastEvaluatedKey")
        if not token:
            break
        kwargs["ExclusiveStartKey"] = token
    return sorted(items, key=lambda item: item.name)


def get_cost_center_usage(
    dynamodb_client: Any,
    name: str,
    *,
    month: str,
    usage_table_name: str = DEFAULT_COST_CENTER_USAGE_TABLE,
    allow_missing: bool = False,
    allow_idle: bool = True,
) -> CostCenterUsage | None:
    resolved_name = validate_cost_center_name(name, allow_idle=allow_idle)
    resolved_month = validate_month(month)
    response = dynamodb_client.get_item(
        TableName=usage_table_name,
        Key={
            "cost_center": {"S": resolved_name},
            "month": {"S": resolved_month},
        },
        ConsistentRead=True,
    )
    raw = response.get("Item")
    if not raw:
        if allow_missing:
            return None
        raise CostCenterError(
            f"No usage snapshot for cost center '{resolved_name}' month '{resolved_month}'."
        )
    return _usage_from_item(raw)


def list_cost_center_usage(
    dynamodb_client: Any,
    *,
    month: str,
    usage_table_name: str = DEFAULT_COST_CENTER_USAGE_TABLE,
) -> list[CostCenterUsage]:
    resolved_month = validate_month(month)
    items: list[CostCenterUsage] = []
    kwargs: dict[str, Any] = {"TableName": usage_table_name}
    while True:
        response = dynamodb_client.scan(**kwargs)
        for raw in response.get("Items", []):
            usage = _usage_from_item(raw)
            if usage.month == resolved_month:
                items.append(usage)
        token = response.get("LastEvaluatedKey")
        if not token:
            break
        kwargs["ExclusiveStartKey"] = token
    return sorted(items, key=lambda item: item.name)


def put_cost_center_usage(
    dynamodb_client: Any,
    usage: CostCenterUsage,
    *,
    usage_table_name: str = DEFAULT_COST_CENTER_USAGE_TABLE,
) -> CostCenterUsage:
    normalized = CostCenterUsage(
        name=validate_cost_center_name(usage.name, allow_idle=True),
        month=validate_month(usage.month),
        monthly_spend_usd=_validate_decimal(usage.monthly_spend_usd, field="monthly_spend_usd"),
        latest_processed_hour=validate_latest_processed_hour(usage.latest_processed_hour),
        updated_at=str(usage.updated_at or utc_now_iso()).strip(),
    )
    dynamodb_client.put_item(TableName=usage_table_name, Item=_usage_to_item(normalized))
    return normalized


def initialize_cost_center_usage(
    dynamodb_client: Any,
    name: str,
    *,
    usage_table_name: str = DEFAULT_COST_CENTER_USAGE_TABLE,
    now: str | None = None,
) -> CostCenterUsage:
    """Explicitly create a current-month zero snapshot without replacing allocator data."""
    timestamp = now or utc_now_iso()
    parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(timezone.utc)
    processed_hour = parsed.replace(minute=0, second=0, microsecond=0)
    usage = CostCenterUsage(
        name=validate_cost_center_name(name),
        month=processed_hour.strftime("%Y-%m"),
        monthly_spend_usd=Decimal("0"),
        latest_processed_hour=processed_hour.isoformat().replace("+00:00", "Z"),
        updated_at=timestamp,
    )
    existing = get_cost_center_usage(
        dynamodb_client,
        usage.name,
        month=usage.month,
        usage_table_name=usage_table_name,
        allow_missing=True,
    )
    if existing is not None:
        return existing
    try:
        dynamodb_client.put_item(
            TableName=usage_table_name,
            Item=_usage_to_item(usage),
            ConditionExpression="attribute_not_exists(cost_center)",
        )
    except Exception as exc:
        if exc.__class__.__name__ != "ConditionalCheckFailedException" and (
            "ConditionalCheckFailed" not in str(exc)
        ):
            raise
        raced = get_cost_center_usage(
            dynamodb_client,
            usage.name,
            month=usage.month,
            usage_table_name=usage_table_name,
            allow_missing=True,
        )
        if raced is None:
            raise
        return raced
    return usage


def authorize_cost_center(
    item: CostCenter,
    *,
    user: str,
    groups: Iterable[str] = (),
    now: datetime | None = None,
) -> None:
    if item.name == RESERVED_IDLE_COST_CENTER:
        raise CostCenterError("'idle' cannot be used for Slurm submissions.")
    if item.status != "active":
        raise CostCenterError(f"Cost center '{item.name}' is not active.")
    if cost_center_is_expired(item, now=now):
        raise CostCenterError(
            f"Cost center '{item.name}' expired at active_until={item.active_until}."
        )
    current_user = str(user or "").strip()
    current_groups = {str(group).strip() for group in groups if str(group).strip()}
    if current_user in item.allowed_users or "*" in item.allowed_users:
        return
    if current_groups.intersection(item.allowed_groups):
        return
    raise CostCenterError(f"User '{current_user}' is not authorized for cost center '{item.name}'.")


def _ensure_registry_table(dynamodb_client: Any, table_name: str) -> None:
    _ensure_table(
        dynamodb_client,
        table_name=table_name,
        key_schema=[{"AttributeName": "cost_center", "KeyType": "HASH"}],
        attribute_definitions=[{"AttributeName": "cost_center", "AttributeType": "S"}],
    )


def _ensure_usage_table(dynamodb_client: Any, table_name: str) -> None:
    _ensure_table(
        dynamodb_client,
        table_name=table_name,
        key_schema=[
            {"AttributeName": "cost_center", "KeyType": "HASH"},
            {"AttributeName": "month", "KeyType": "RANGE"},
        ],
        attribute_definitions=[
            {"AttributeName": "cost_center", "AttributeType": "S"},
            {"AttributeName": "month", "AttributeType": "S"},
        ],
    )


def _ensure_table(
    dynamodb_client: Any,
    *,
    table_name: str,
    key_schema: list[dict[str, str]],
    attribute_definitions: list[dict[str, str]],
) -> None:
    try:
        dynamodb_client.describe_table(TableName=table_name)
        return
    except Exception as exc:
        if not _is_not_found(exc):
            raise
    dynamodb_client.create_table(
        TableName=table_name,
        BillingMode="PAY_PER_REQUEST",
        KeySchema=key_schema,
        AttributeDefinitions=attribute_definitions,
    )
    try:
        waiter = dynamodb_client.get_waiter("table_exists")
    except Exception:
        waiter = None
    if waiter is not None:
        waiter.wait(TableName=table_name)


def _is_not_found(exc: Exception) -> bool:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = str((response.get("Error") or {}).get("Code") or "")
        if code in {"ResourceNotFoundException", "TableNotFoundException"}:
            return True
    text = str(exc).lower()
    return "resource not found" in text or "notfound" in text or "not found" in text


def _validate_decimal(value: str | Decimal, *, field: str) -> Decimal:
    try:
        decimal = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise CostCenterError(f"{field} must be a number.") from exc
    if not decimal.is_finite():
        raise CostCenterError(f"{field} must be a finite number.")
    if decimal < 0:
        raise CostCenterError(f"{field} must be >= 0.")
    if decimal.is_zero():
        return Decimal("0")
    canonical = format(decimal, "f")
    if "." in canonical:
        canonical = canonical.rstrip("0").rstrip(".")
    return Decimal(canonical)


def _normalize_list(values: Sequence[str], *, field: str) -> tuple[str, ...]:
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in values:
        value = str(raw or "").strip()
        if not value:
            continue
        if any(ch.isspace() for ch in value):
            raise CostCenterError(f"{field} entries must not contain whitespace.")
        if value in seen:
            continue
        normalized.append(value)
        seen.add(value)
    return tuple(sorted(normalized))


def _put_cost_center(
    dynamodb_client: Any,
    table_name: str,
    item: CostCenter,
    *,
    condition: str,
) -> None:
    try:
        dynamodb_client.put_item(
            TableName=table_name,
            Item=_cost_center_to_item(item),
            ConditionExpression=condition,
        )
    except Exception as exc:
        if (
            exc.__class__.__name__ == "ConditionalCheckFailedException"
            or "ConditionalCheckFailed" in str(exc)
        ):
            raise CostCenterError(
                f"Cost center '{item.name}' already exists or is missing."
            ) from exc
        raise


def _cost_center_to_item(item: CostCenter) -> dict[str, Any]:
    raw = {
        "cost_center": {"S": item.name},
        "status": {"S": item.status},
        "monthly_cap_usd": {"N": str(item.monthly_cap_usd)},
        "notes": {"S": item.notes},
        "created_at": {"S": item.created_at},
        "created_by_arn": {"S": item.created_by_arn},
        "updated_at": {"S": item.updated_at},
        "updated_by_arn": {"S": item.updated_by_arn},
    }
    if item.allowed_users:
        raw["allowed_users"] = {"SS": list(item.allowed_users)}
    if item.allowed_groups:
        raw["allowed_groups"] = {"SS": list(item.allowed_groups)}
    if item.owner_emails:
        raw["owner_emails"] = {"SS": list(item.owner_emails)}
    if item.disabled_at:
        raw["disabled_at"] = {"S": item.disabled_at}
    if item.disabled_reason:
        raw["disabled_reason"] = {"S": item.disabled_reason}
    if item.max_usage_age_hours is not None:
        raw["max_usage_age_hours"] = {"N": str(item.max_usage_age_hours)}
    if item.active_until:
        raw["active_until"] = {"S": validate_active_until(item.active_until)}
    return raw


def _cost_center_from_item(raw: dict[str, Any]) -> CostCenter:
    status = _s(raw, "status")
    if status not in VALID_STATUSES:
        raise CostCenterError(f"Cost center has unknown status '{status}'.")
    return CostCenter(
        name=_s(raw, "cost_center"),
        status=status,
        monthly_cap_usd=_validate_decimal(
            _n(raw, "monthly_cap_usd", "0"),
            field="monthly_cap_usd",
        ),
        allowed_users=_ss(raw, "allowed_users"),
        allowed_groups=_ss(raw, "allowed_groups"),
        owner_emails=_ss(raw, "owner_emails"),
        notes=_s(raw, "notes", ""),
        created_at=_s(raw, "created_at", ""),
        created_by_arn=_s(raw, "created_by_arn", ""),
        updated_at=_s(raw, "updated_at", ""),
        updated_by_arn=_s(raw, "updated_by_arn", ""),
        disabled_at=_s(raw, "disabled_at", ""),
        disabled_reason=_s(raw, "disabled_reason", ""),
        max_usage_age_hours=validate_max_usage_age_hours(
            (raw.get("max_usage_age_hours") or {}).get("N")
        ),
        active_until=validate_active_until((raw.get("active_until") or {}).get("S")),
    )


def _usage_to_item(usage: CostCenterUsage) -> dict[str, Any]:
    return {
        "cost_center": {"S": usage.name},
        "month": {"S": usage.month},
        "monthly_spend_usd": {"N": str(usage.monthly_spend_usd)},
        "latest_processed_hour": {"S": usage.latest_processed_hour},
        "updated_at": {"S": usage.updated_at},
    }


def _usage_from_item(raw: dict[str, Any]) -> CostCenterUsage:
    return CostCenterUsage(
        name=_s(raw, "cost_center"),
        month=validate_month(_s(raw, "month")),
        monthly_spend_usd=Decimal(_n(raw, "monthly_spend_usd", "0")),
        latest_processed_hour=_s(raw, "latest_processed_hour"),
        updated_at=_s(raw, "updated_at", ""),
    )


def _s(raw: dict[str, Any], key: str, default: str | None = None) -> str:
    value = raw.get(key)
    if value is None:
        if default is not None:
            return default
        raise CostCenterError(f"DynamoDB item is missing required string field '{key}'.")
    return str(value.get("S", default or ""))


def _n(raw: dict[str, Any], key: str, default: str | None = None) -> str:
    value = raw.get(key)
    if value is None:
        if default is not None:
            return default
        raise CostCenterError(f"DynamoDB item is missing required number field '{key}'.")
    return str(value.get("N", default or "0"))


def _ss(raw: dict[str, Any], key: str) -> tuple[str, ...]:
    value = raw.get(key) or {}
    values = value.get("SS") or []
    return tuple(sorted(str(item) for item in values if str(item)))


def existing_cost_center_digest(item: CostCenter) -> str:
    """Fence every authorization, lifecycle and cap field without exposing notes/owners."""
    import hashlib
    import json
    fields = {key: item.to_dict().get(key) for key in (
        'cost_center', 'status', 'monthly_cap_usd', 'allowed_users', 'allowed_groups',
        'owner_emails', 'notes', 'max_usage_age_hours', 'active_until')}
    return hashlib.sha256(json.dumps(fields, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def inspect_existing_active_cost_center(dynamodb_client: Any, name: str, *,
        table_name: str = DEFAULT_COST_CENTER_TABLE,
        usage_table_name: str = DEFAULT_COST_CENTER_USAGE_TABLE,
        expected_sha256: str | None = None,
        monthly_cap_usd: str | Decimal | None = None,
        allowed_users: Sequence[str] | None = None,
        now: str | None = None) -> CostCenter:
    """Strongly read/verify an explicitly selected existing row; never create or edit it."""
    resolved = validate_cost_center_name(name)
    _require_existing_active_cost_center_tables(dynamodb_client,
        table_name=table_name, usage_table_name=usage_table_name)
    item = get_cost_center(dynamodb_client, resolved, table_name=table_name)
    if (item.status != 'active' or item.monthly_cap_usd <= 0
            or not (item.allowed_users or item.allowed_groups)
            or cost_center_is_expired(item, now=now)):
        raise CostCenterError('Selected existing cost center is not active and authorized.')
    if expected_sha256 is not None:
        import hmac
        if not re.fullmatch(r'[0-9a-f]{64}', expected_sha256) or not hmac.compare_digest(existing_cost_center_digest(item), expected_sha256):
            raise CostCenterError('Existing cost-center controlled fields changed since explicit inspection.')
    if monthly_cap_usd is not None and item.monthly_cap_usd != _validate_decimal(monthly_cap_usd, field='monthly_cap_usd'):
        raise CostCenterError('Create cap differs from the existing cost-center cap.')
    if allowed_users is not None and item.allowed_users != _normalize_list(allowed_users, field='allowed_users'):
        raise CostCenterError('Create users differ from the existing cost-center membership.')
    return item
