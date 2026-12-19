from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from daylily_ec.headnode_receipts import (
    SCHEDULER_SNAPSHOT_SCHEMA,
    HeadnodeReceiptError,
    build_scheduler_snapshot_script,
    parse_scheduler_snapshot,
)


def test_default_scheduler_snapshot_has_no_implicit_row_limit() -> None:
    script = build_scheduler_snapshot_script()

    assert "MAX_JOBS = None" in script
    assert "MAX_NODES = None" in script
    assert "jobs_raw[:MAX_JOBS]" not in script
    assert "nodes_raw[:MAX_NODES]" not in script


def test_scheduler_snapshot_honors_only_explicit_limits() -> None:
    script = build_scheduler_snapshot_script(max_jobs=3, max_nodes=5)

    assert "MAX_JOBS = 3" in script
    assert "MAX_NODES = 5" in script


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"max_jobs": 0}, "max_jobs"),
        ({"max_nodes": True}, "max_nodes"),
    ],
)
def test_scheduler_snapshot_rejects_invalid_explicit_limits(
    kwargs: dict[str, object], match: str
) -> None:
    with pytest.raises(HeadnodeReceiptError, match=match):
        build_scheduler_snapshot_script(**kwargs)


def test_parse_complete_scheduler_snapshot_allows_absent_limits() -> None:
    payload = {
        "schema_version": SCHEDULER_SNAPSHOT_SCHEMA,
        "ok": True,
        "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "jobs": [
            {
                "job_id": "1",
                "state": "R",
                "user": "ubuntu",
                "name": "one",
                "nodes": "n1",
            }
        ],
        "nodes": [{"name": "n1", "state": "alloc", "cpu": "1/1/0/2"}],
        "job_count": 1,
        "node_count": 1,
        "jobs_truncated": False,
        "nodes_truncated": False,
        "max_jobs": None,
        "max_nodes": None,
    }

    parsed = parse_scheduler_snapshot(
        "__DYEC_SCHEDULER_SNAPSHOT__=" + json.dumps(payload, separators=(",", ":"))
    )

    assert parsed["complete"] is True
    assert parsed["max_jobs"] is None
    assert parsed["max_nodes"] is None
