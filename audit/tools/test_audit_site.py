"""Display helpers of audit_site.py: the formatted official query and the no-SQL reason."""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audit_site import format_sql, no_sql_reason  # noqa: E402

Q = (
    "SELECT a, sum(b * (1 - c)) AS s FROM t1, t2 WHERE t1.k = t2.k AND d BETWEEN 1 AND 5 "
    "AND x = (SELECT min(y) FROM t3 WHERE t3.k = t1.k) AND s <> 'a, b' GROUP BY (a) ORDER BY a LIMIT 20;"
)


def test_format_sql_changes_whitespace_only() -> None:
    out = format_sql(Q)
    assert re.sub(r"\s+", "", out) == re.sub(r"\s+", "", Q)


def test_format_sql_layout() -> None:
    lines = format_sql(Q).splitlines()
    assert lines[:4] == ["SELECT", "    a,", "    sum(b * (1 - c)) AS s", "FROM"]
    assert "    AND d BETWEEN 1 AND 5" in lines  # the AND of BETWEEN stays inline
    assert "    AND x = (" in lines and "        SELECT" in lines and "    )" in lines
    assert "    AND s <> 'a, b'" in lines  # a comma inside a string is not a list separator
    assert lines[-1] == "LIMIT 20;"


def _status(chars: str, why: str | None = None) -> dict[str, dict]:
    backends = ["duckdb", "postgres", "trino", "clickhouse", "serving"]
    return {b: {"s": c, "why": why} for b, c in zip(backends, chars)}


def test_no_sql_reason() -> None:
    assert no_sql_reason("query I", "query", _status("SSSSS", "onlyif mysql: DDL")).startswith("Not run on these engines: onlyif")
    assert no_sql_reason("query error", "error", _status("EEEEE", "UE/X")) == "Refused before SQL generation: UE/X"
    assert no_sql_reason("statement ok", "query", _status("PPPPP")).startswith("A statement, not a query")
    assert no_sql_reason("query I", "query", _status("SSSSF", "boom")) == "Failed before any query SQL was generated: boom"
    assert no_sql_reason("query I", "query", _status("PPPPP")).startswith("Answered without generated SQL")
