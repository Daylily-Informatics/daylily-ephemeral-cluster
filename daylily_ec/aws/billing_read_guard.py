"""Durable, account-wide Cost Explorer cache and paid-attempt admission.

Opted into through the public DYEC --billing-read-policy contract. Initialization
is explicit; normal readers never recreate missing state or reset its counters.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

POLICY_ENV = "DYEC_BILLING_READ_POLICY"
POLICY_SCHEMA = "dyec.billing-read-policy/v1"
STATUS_SCHEMA = "dyec.billing-read-status/v1"
RECEIPT_KEY = "DyecBillingRead"
READ_OPERATIONS = frozenset({
    "get_cost_and_usage", "get_cost_and_usage_with_resources", "get_cost_forecast",
    "get_usage_forecast", "get_dimension_values", "get_tags", "get_cost_categories",
})


class BillingReadError(RuntimeError):
    """No unguarded provider call is permitted after a guard failure."""


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _stamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


@dataclass(frozen=True)
class BillingReadPolicy:
    account_id: str
    cache_path: Path
    billing_region: str
    ttl_seconds: int
    daily_call_limit: int
    failure_backoff_seconds: int

    @classmethod
    def load(cls, path: str | Path) -> "BillingReadPolicy":
        source = Path(path)
        if not source.is_absolute():
            raise BillingReadError("Billing policy path must be absolute")
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise BillingReadError("Duplicate billing policy key")
                result[key] = value
            return result
        value = json.loads(source.read_text(), object_pairs_hook=unique)
        fields = {"schema", "account_id", "cache_path", "billing_region",
                  "ttl_seconds", "daily_call_limit", "failure_backoff_seconds"}
        if not isinstance(value, dict) or set(value) != fields or value["schema"] != POLICY_SCHEMA:
            raise BillingReadError("Invalid billing policy schema or fields")
        if not isinstance(value["account_id"], str) or not re.fullmatch(r"\d{12}", value["account_id"]):
            raise BillingReadError("Billing policy requires an exact AWS account id")
        for key, minimum in (("ttl_seconds", 86400), ("daily_call_limit", 0),
                             ("failure_backoff_seconds", 300)):
            if type(value[key]) is not int or value[key] < minimum:
                raise BillingReadError(f"Invalid billing policy {key}")
        if value["billing_region"] != "us-east-1":
            raise BillingReadError("This billing contract requires the us-east-1 Cost Explorer endpoint")
        if not isinstance(value["cache_path"], str) or not Path(value["cache_path"]).is_absolute():
            raise BillingReadError("Billing cache path must be absolute")
        return cls(**{key: Path(value[key]) if key == "cache_path" else value[key]
                      for key in fields - {"schema"}})

    def identity(self) -> str:
        return _json({"schema": POLICY_SCHEMA, "account_id": self.account_id,
                      "billing_region": self.billing_region, "ttl_seconds": self.ttl_seconds,
                      "daily_call_limit": self.daily_call_limit,
                      "failure_backoff_seconds": self.failure_backoff_seconds})


class BillingReadGuard:
    def __init__(self, policy: BillingReadPolicy, *, clock: Callable[[], float] = time.time):
        self.policy = policy
        self.clock = clock

    def initialize(self) -> None:
        """Create new state once. Existing state is never reset or overwritten."""
        path = self.policy.cache_path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.executescript("""
                CREATE TABLE policy (id INTEGER PRIMARY KEY CHECK(id=1), identity TEXT NOT NULL,
                                     last_seen REAL NOT NULL);
                CREATE TABLE daily (day TEXT PRIMARY KEY, attempts INTEGER NOT NULL CHECK(attempts >= 0));
                CREATE TABLE reads (key TEXT PRIMARY KEY, attempted_at REAL NOT NULL,
                                    state TEXT NOT NULL CHECK(state IN ('running','failed','succeeded')),
                                    observed_at REAL, response TEXT);
            """)
            db.execute("INSERT INTO policy VALUES (1, ?, ?)", (self.policy.identity(), self.clock()))
            db.commit()

    @contextmanager
    def _transaction(self):
        # mode=rw is essential: a lost volume must not mint a fresh daily budget.
        db = sqlite3.connect(self.policy.cache_path.as_uri() + "?mode=rw", uri=True,
                             timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT identity, last_seen FROM policy WHERE id=1").fetchone()
            if row is None or row["identity"] != self.policy.identity():
                raise BillingReadError("Billing policy/state mismatch; explicit operator review required")
            now = self.clock()
            if now < row["last_seen"]:
                raise BillingReadError("Billing guard clock moved backwards")
            db.execute("UPDATE policy SET last_seen=? WHERE id=1", (now,))
            yield db, now
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def _usage(self, db, now):
        day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
        row = db.execute("SELECT attempts FROM daily WHERE day=?", (day,)).fetchone()
        used = 0 if row is None else row["attempts"]
        if type(used) is not int or used < 0:
            raise BillingReadError("Invalid shared billing counter")
        return day, used

    def status(self) -> dict[str, Any]:
        with self._transaction() as (db, now):
            day, used = self._usage(db, now)
            return {"schema": STATUS_SCHEMA, "account_id": self.policy.account_id,
                    "utc_day": day, "paid_attempts": used,
                    "daily_call_limit": self.policy.daily_call_limit,
                    "remaining": max(0, self.policy.daily_call_limit - used),
                    "ttl_seconds": self.policy.ttl_seconds, "observed_at": _stamp(now)}

    def read(self, operation: str, parameters: dict, provider: Callable[[], dict]) -> dict:
        if operation not in READ_OPERATIONS:
            raise BillingReadError(f"Cost Explorer operation is not approved: {operation}")
        # Explicit billing views have a per-source price. This request ceiling
        # counts calls, never claims to be a universal dollar ceiling.
        key = hashlib.sha256(_json({"account": self.policy.account_id, "operation": operation,
                                   "parameters": parameters}).encode()).hexdigest()
        lock_path = self.policy.cache_path.with_name(self.policy.cache_path.name + "." + key + ".lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise BillingReadError("Matching billing read is already in progress") from None
            with self._transaction() as (db, now):
                row = db.execute("SELECT * FROM reads WHERE key=?", (key,)).fetchone()
                day, used = self._usage(db, now)
                if row is not None and row["state"] == "succeeded" and 0 <= now - row["observed_at"] < self.policy.ttl_seconds:
                    return self._receipt(json.loads(row["response"]), row["observed_at"], True, used, day)
                if row is not None and row["state"] != "succeeded" and now - row["attempted_at"] < self.policy.failure_backoff_seconds:
                    raise BillingReadError("Billing read failed or was interrupted; cooldown is active")
                if used >= self.policy.daily_call_limit:
                    raise BillingReadError("Shared daily paid Cost Explorer request limit reached")
                # Reserve and commit before dispatch. Failed/interrupted attempts
                # are charged conservatively and never refunded automatically.
                db.execute("INSERT INTO daily VALUES (?,1) ON CONFLICT(day) DO UPDATE SET attempts=attempts+1", (day,))
                db.execute("INSERT INTO reads VALUES (?,?,'running',NULL,NULL) ON CONFLICT(key) DO UPDATE SET attempted_at=excluded.attempted_at,state='running'", (key, now))
            try:
                response = provider()
                if not isinstance(response, dict) or RECEIPT_KEY in response:
                    raise BillingReadError("Unexpected Cost Explorer response")
                encoded = _json(response)
            except BaseException:
                with self._transaction() as (db, _):
                    db.execute("UPDATE reads SET state='failed' WHERE key=?", (key,))
                raise
            with self._transaction() as (db, observed):
                db.execute("UPDATE reads SET state='succeeded', observed_at=?, response=? WHERE key=?", (observed, encoded, key))
                current_day, current_used = self._usage(db, observed)
            return self._receipt(response, observed, False, current_used, current_day)
        finally:
            os.close(fd)

    def _receipt(self, response, observed, cached, used, day):
        return {**response, RECEIPT_KEY: {
            "schema": "dyec.billing-read/v1", "cached": cached,
            "provider_observed_at": _stamp(observed),
            "expires_at": _stamp(observed + self.policy.ttl_seconds),
            "utc_day": day, "paid_attempts": used,
            "daily_call_limit": self.policy.daily_call_limit,
        }}


def policy_from_environment() -> BillingReadPolicy | None:
    if POLICY_ENV not in os.environ:
        return None  # Standalone DYEC callers must explicitly opt into this contract.
    return BillingReadPolicy.load(os.environ[POLICY_ENV])


def cost_explorer_client(session, *, account_id: str, **kwargs):
    """One factory for every DYEC-owned Cost Explorer client."""
    from botocore.config import Config

    policy = policy_from_environment()
    if policy is None:
        return session.client("ce", **kwargs)
    if account_id != policy.account_id:
        raise BillingReadError("AWS identity does not match the billing policy account")
    guard = BillingReadGuard(policy)
    guard.status()  # Missing/corrupt state fails before even constructing the SDK client.
    config = kwargs.pop("config", Config())
    kwargs["config"] = config.merge(Config(
        retries={"mode": "standard", "total_max_attempts": 1},
        connect_timeout=10, read_timeout=60,
    ))
    kwargs["region_name"] = policy.billing_region
    return GuardedCostExplorer(session.client("ce", **kwargs), guard)


class GuardedCostExplorer:
    def __init__(self, client, guard: BillingReadGuard):
        self._client = client
        self._guard = guard

    def __getattr__(self, operation):
        if operation not in READ_OPERATIONS:
            raise BillingReadError(f"Unguarded Cost Explorer access denied: {operation}")
        def call(**parameters):
            return self._guard.read(operation, parameters,
                                    lambda: getattr(self._client, operation)(**parameters))
        return call
