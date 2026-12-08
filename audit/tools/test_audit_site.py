"""audit_site.py and audit_plain.py: display helpers, expected blocks, the serving code, coverage, the featuremeshd column."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import audit_plain  # noqa: E402
import audit_site as site  # noqa: E402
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


# ---------------------------------------------------------------------------
# Expected blocks: the default and each `==== <backends>` alternative
# ---------------------------------------------------------------------------

BITSTRING = """# schema: VARCHAR
query ?:V
RETURN
    (BITSTRING '1010')::VARCHAR
;
----
1010
==== trino OR serving OR snowflake OR databricks OR bigquery OR clickhouse
ERROR UE/BITSTRING-NOT-SUPPORTED-DIALECT
==== mysql
ERROR UE/BITSTRING-NOT-SUPPORTED-MYSQL"""


def test_alternatives_are_split_from_the_default_block() -> None:
    parsed = site.parse_content(BITSTRING)
    assert parsed["expected"] == "1010"
    blocks = site.expected_blocks(parsed)
    assert [(b["on"], b["kind"], b["error"]) for b in blocks] == [
        ("Trino, serving, Snowflake, Databricks, BigQuery, ClickHouse", "error", "ERROR UE/BITSTRING-NOT-SUPPORTED-DIALECT"),
        ("MySQL", "error", "ERROR UE/BITSTRING-NOT-SUPPORTED-MYSQL"),
    ]
    assert [site.block_for(blocks, b) for b in ("duckdb", "postgres", "trino", "clickhouse", "serving", "featuremeshd")] == \
        [None, None, 0, 0, 0, 0]


def test_numbered_calls_of_a_prepared_snippet_stay_in_the_default() -> None:
    parsed = site.parse_content("query A:I\nRETURN 1\n----\n==== 1\n1\n==== 2\n2")
    assert parsed["expected"] == "==== 1\n1\n==== 2\n2" and parsed["alternatives"] == []


def test_rows_alternative() -> None:
    blocks = site.expected_blocks(site.parse_content("query A:I,B:V\nRETURN 1\n----\n1\tx\n==== postgres/risingwave\n2\ty\n3\tz"))
    assert blocks == [{"backends": "postgres/risingwave", "on": "PostgreSQL (RisingWave)", "kind": "rows", "rows": [["2", "y"], ["3", "z"]]}]
    assert site.block_for(blocks, "postgres") is None  # a variant label is not the plain backend


def test_label_expressions() -> None:
    m = site.label_matches
    assert m("trino OR serving", {"serving"}) and not m("trino OR serving", {"duckdb"})
    assert m("trino, mysql", {"mysql"})
    assert m("trino AND NOT trino/presto", {"trino"}) and not m("trino AND NOT trino/presto", {"trino", "trino/presto"})
    assert m("(duckdb OR serving) AND include-slow", {"serving", "include-slow"}) and not m("(duckdb OR serving) AND include-slow", {"serving"})
    assert m("duckdb include-slow, trino", {"trino"}) and not m("duckdb include-slow", {"duckdb"})  # a space is AND
    assert site.on_text("trino AND NOT trino/presto") == "Trino and not Trino (Presto)"


# ---------------------------------------------------------------------------
# Serving: the FeatureQL closure and the Rust reads
# ---------------------------------------------------------------------------

SETUP = """query feature_name:V
CREATE OR REPLACE FEATURES IN FM.FEBENCH AS
PERSIST
    -- ** Entities **
    users := ENTITY(),
    merchants := ENTITY(),
    user_id := INPUT(BIGINT#users),
    req_amount := INPUT(DECIMAL(12,2)),
    usr := EXTERNAL_COLUMNS(
        user_id BIGINT#users BIND TO user_id,
        credit_limit DECIMAL(12,2)
        FROM TABLE(fe.users)
    ),
    -- ======== S2 ========
    -- the share of the limit a request uses
    fe_e01 := ROW(
        req_amount / NULLIF(usr[credit_limit], 0.0) AS amount_to_limit
    ),
    fe_other := ROW(merchants AS m)
;
----"""
SERVING = """query feature_name:V
CREATE OR REPLACE FEATURES IN FM.FEBENCH AS
PERSIST
    usr_srv := EXTERNAL_COLUMNS(
        user_id BIGINT#users BIND TO user_id,
        credit_limit DECIMAL(12,2)
        FROM TABLE(fm.febench.pg[fe.users])
    ),
    pg := SOURCE_DB('postgresql://x' WITH (TIMEOUT = '2s')),
    fe_e01_serving := VARIANT(fe_e01 REPLACING usr WITH usr_srv)
;
----"""
PS = """query feature_name:V
CREATE OR REPLACE FEATURE FM.FEBENCH.FE_E01_PS AS
PREPARED_STATEMENT(FM.FEBENCH.FE_E01_SERVING USING (FM.FEBENCH.USER_ID, FM.FEBENCH.REQ_AMOUNT));
----"""
FE_LOCK = {"suites": {"fe_patterns": {"ids": [], "dependencies": ["b/s/fe/setup.slt#001.a", "b/s/fe/setup.slt#002.b", "b/s/fe/setup.slt#003.c"]}}}
FE_CORPUS = {"snippets": {"b/s/fe/setup.slt#001.a": {"content": SETUP}, "b/s/fe/setup.slt#002.b": {"content": SERVING},
                          "b/s/fe/setup.slt#003.c": {"content": PS}}}


def test_serving_fql_is_the_closure_in_dependency_order() -> None:
    text = site.serving_fql(FE_LOCK, FE_CORPUS, "e01")
    names = [ln.split(" := ")[0].strip() for ln in text.splitlines() if " := " in ln]
    assert names == ["req_amount", "users", "user_id", "usr", "fe_e01", "pg", "usr_srv", "fe_e01_serving"]
    assert "fe_other" not in text and "merchants" not in text  # not read by the served feature
    assert "-- the share of the limit a request uses" in text and "S2 ====" not in text  # its comment, not the section's
    assert text.rstrip().endswith("USING (FM.FEBENCH.USER_ID, FM.FEBENCH.REQ_AMOUNT));")


READS_RS = r'''pub(crate) const SQL: &[(&str, &str)] = &[
    (
        "user",
        "SELECT credit_limit FROM fe.users WHERE user_id = $1",
    ),
    (
        "card",
        "SELECT ts FROM fe.txn \
         WHERE card_id = $1 ORDER BY ts",
    ),
    ("unused", "SELECT 1"),
];

impl Reads {
    pub(crate) async fn user(&self) -> Option<User> {
        self.pg.one("user", &[&self.req.raw.user_id]).await
    }

    pub(crate) async fn card(&self) -> &Vec<Tx> {
        self.pg.query("card", &[&self.req.raw.card_id]).await
    }

    pub(crate) async fn card_window(&self, start: Duration) -> Vec<&Tx> {
        self.card().await.iter().filter(|t| t.ts >= start).collect()
    }
}
'''
HARNESS = {"src/reads.rs": READS_RS, "src/sem.rs": "pub(crate) fn div(a: f64, b: f64) -> f64 {\n    a / b\n}\n",
           "src/patterns/shared.rs": "pub(crate) async fn baseline(r: &Reads) -> f64 {\n    r.card_window(days(30)).await.len() as f64\n}\n",
           "src/main.rs": 'arg("--connections", "8")'}


def test_rust_reads_follow_methods_and_helpers() -> None:
    code = "pub(crate) async fn p(r: &Reads) -> Value {\n    let b = baseline(r).await;\n    let u = r\n        .user()\n        .await;\n    div(b, 2.0)\n}"
    out = site.rust_reads(code, HARNESS)
    assert out["reads"] == [
        {"name": "user", "sql": "SELECT credit_limit FROM fe.users WHERE user_id = $1", "via": ["Reads::user"]},
        {"name": "card", "sql": "SELECT ts FROM fe.txn WHERE card_id = $1 ORDER BY ts", "via": ["Reads::card"]},
    ]
    assert "fn baseline" in out["helpers"] and "fn div" in out["helpers"] and "fn card_window" in out["helpers"]
    assert site.rust_reads("fn p(r: &Reads) -> Value { json!({}) }", HARNESS) == {"reads": [], "helpers": ""}
    assert "8 Postgres connections" in site.how_both_sides_run("0.001", HARNESS, [])[2]["text"]


# ---------------------------------------------------------------------------
# Coverage grid and the featuremeshd column, end to end
# ---------------------------------------------------------------------------


def test_corpus_dir() -> None:
    assert site.corpus_dir("docs/3-featureql/1-foundations/3-literals") == "docs"
    assert site.corpus_dir("tests/9-persistence/2-views") == "tests/9-persistence"
    assert site.corpus_dir("function_reference/array/x") == "function_reference"
    assert site.corpus_dir("benchmarks/2-performance/1-batch/1-tpc_h/data") == "benchmarks/2-performance/1-batch/1-tpc_h"
    assert sorted(["tests/10-a", "tests/2-b", "benchmarks/x", "docs", "llms"], key=site.dir_order) == \
        ["docs", "llms", "tests/2-b", "tests/10-a", "benchmarks/x"]


LIT = "docs/3-featureql/1-foundations/3-literals.slt#009.literals_bitstring_accepts_binary_digits"
PLAIN = "docs/3-featureql/1-foundations/3-literals.slt#010.plain_one"


def _write_audit(tmp, *, featuremeshd: bool, census: bool, harness: bool):
    lock_dir, raw = tmp / "lock", tmp / "raw"
    lock_dir.mkdir()
    raw.mkdir()
    lock = {"featuremesh": {"pip": "9.9.9"}, "selection_sha256": "sel", "corpus_tests": 40, "suites": {
        "correctness": {"ids": [LIT, PLAIN], "dependencies": [], "excluded": [], "tags": {}, "cleanup": []},
        "tpch": {"ids": [], "dependencies": [], "excluded": []},
        "fe_patterns": {**FE_LOCK["suites"]["fe_patterns"], "serving": {"sf": "0.001", "tasks": {"S2": ["e01"]}}}}}
    if census:
        lock["census"] = {"files": {"docs/3-featureql/1-foundations/3-literals": {"snippets": 4, "runnable": {"duckdb": 4, "trino": 3}},
                                    "tests/1-syntax/1-a": {"snippets": 30, "runnable": {"duckdb": 30}}}}
    corpus = {"selection_sha256": "sel", "rust": {"e01": "fn e01(r: &Reads) -> Value { r.user() }"},
              "snippets": {LIT: {"content": BITSTRING}, PLAIN: {"content": "query I\nRETURN 1\n----\n1"}, **FE_CORPUS["snippets"]}}
    if harness:
        corpus["rust_files"] = {"fe_patterns": HARNESS}
    (lock_dir / "selection.json").write_text(json.dumps(lock))
    (lock_dir / "corpus.json").write_text(json.dumps(corpus))
    head = {"kind": "header", "selection_sha256": "sel"}
    statuses = {"duckdb": ("PASS", None), "postgres": ("PASS", None), "trino": ("PASS", "not_supported"),
                "clickhouse": ("PASS", "not_supported"), "serving": ("PASS", "not_supported")}
    if featuremeshd:
        statuses["featuremeshd"] = ("FAIL", None)
    for b, (status, kind) in statuses.items():
        rows = [head, {"name": LIT, "status": status, "pass_kind": kind, "message": "rows differ" if status == "FAIL" else None},
                {"name": PLAIN, "status": "PASS"}]
        (raw / f"correctness.{b}.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    return lock_dir, raw


def _build(tmp_path, **kw):
    lock_dir, raw = _write_audit(tmp_path, **kw)
    out = tmp_path / "site"
    site.build(lock_dir, raw, tmp_path / "env.json", out)
    data = lambda name: json.loads((out / "data" / name).read_text())  # noqa: E731
    return out, data


def test_featuremeshd_column_and_blocks_end_to_end(tmp_path) -> None:
    out, data = _build(tmp_path, featuremeshd=True, census=True, harness=True)
    ix = data("conformance/index.json")
    assert ix["backends"] == ["duckdb", "postgres", "trino", "clickhouse", "serving", "featuremeshd"]
    assert ix["names"]["serving"] == "Serving (embedded)" and ix["names"]["featuremeshd"] == "Serving (featuremeshd)"
    snippet = data("conformance/docs__3-featureql.json")["files"][0]["snippets"][0]
    assert snippet["rows"] == [["1010"]] and len(snippet["alternatives"]) == 2
    assert snippet["status"]["trino"] == {"s": "U", "why": "UE/BITSTRING-NOT-SUPPORTED-DIALECT", "block": 0}
    assert "block" not in snippet["status"]["duckdb"] and snippet["status"]["featuremeshd"]["s"] == "F"
    assert data("overview.json")["backends"]["featuremeshd"].startswith("featuremeshd")
    plain = (out / "plain/conformance/docs__3-featureql__1-foundations__3-literals.html").read_text()
    assert "<h4>Alternative 1: on Trino, serving, Snowflake" in plain and "Serving (featuremeshd)" in plain and "<th>Expected block</th>" in plain
    assert "six engines" in (out / "plain/index.html").read_text()
    cov = data("coverage.json")
    assert cov["census"] and [r["dir"] for r in cov["rows"]] == ["docs/", "tests/1-syntax/"]
    docs = cov["rows"][0]["cells"]
    assert docs["duckdb"] == {"a": 2, "n": 4} and docs["trino"] == {"a": 2, "n": 3} and docs["featuremeshd"]["a"] == 2
    assert cov["rows"][1]["why"] == "not in the audit selection" and cov["totals"]["tests_corpus"] == 34
    targets = {t["key"]: t for t in cov["targets"]}
    assert "why" not in targets["featuremeshd"] and "cloud account" in targets["bigquery"]["why"]
    sv = data("serving.json")
    assert sv["suites"][0]["crate"] == sorted(HARNESS) and (out / "data/fe_patterns/rust/src/reads.rs.txt").exists()
    assert sv["tasks"][0]["reads"][0]["name"] == "user" and "fe_e01_serving := VARIANT" in sv["tasks"][0]["fql"]
    serving_plain = (out / "plain/serving.html").read_text()
    assert "How both sides run" in serving_plain and "SELECT credit_limit FROM fe.users" in serving_plain
    assert "What the audit covers" in (out / "plain/environment.html").read_text()


def test_without_featuremeshd_census_or_harness(tmp_path) -> None:
    out, data = _build(tmp_path, featuremeshd=False, census=False, harness=False)
    ix = data("conformance/index.json")
    assert ix["backends"] == site.BACKENDS and ix["names"]["serving"] == "Serving"
    assert audit_plain.BACKENDS == site.BACKENDS  # the plain build follows the site's columns
    assert "five engines" in (out / "plain/index.html").read_text()
    cov = data("coverage.json")
    assert not cov["census"] and cov["totals"]["tests_corpus"] == 40 and cov["rows"][0]["cells"]["duckdb"] == {"a": 2}
    assert "featuremeshd" in {t["key"] for t in cov["targets"] if "why" in t}
    sv = data("serving.json")
    assert sv["suites"][0]["crate"] is None and "code_files" in sv["suites"][0]["crate_note"] and "reads" not in sv["tasks"][0]
    assert data("batch.json") == {"suites": []} and not (out / "plain/tpcds.html").exists()


FRAUD = "benchmarks/2-performance/2-serving/1-fraud/setup.slt#003.serving_loadtest_prepared_statement"
FRAUD_DATA = "benchmarks/2-performance/2-serving/1-fraud/data.slt#001.serving_loadtest_users"
DS = "benchmarks/2-performance/1-batch/3-tpc_ds/solutions_scratch.slt#001.tpcds_dsdgen_q1_returns_fql"
DS_HAND = "benchmarks/2-performance/1-batch/3-tpc_ds/solutions_duckdb.slt#001.tpcds_dsdgen_q1_returns_duckdb"


def _serving_raw(path: Path, task: str, fql_p50: float, rust_p50: float) -> None:
    rec = lambda contender, ref, p50: {"task": task, "concurrency": 1, "contender": contender, "is_reference": ref,  # noqa: E731
                                       "status": "ok", "value": p50, "p99_ms": p50 * 3, "calls_per_second": 1000 / p50}
    # Another twin of the suite records not_run for this task (ranking_redis next to rust): never a side
    other = {"task": task, "concurrency": 1, "contender": "code@rust_other", "is_reference": False, "status": "not_run", "value": None}
    rows = [{"kind": "header", "selection_sha256": "sel", "sf": "0.001"}, {"serving": rec("serving@embedded", False, fql_p50)},
            {"serving": other}, {"serving": rec("code@rust", True, rust_p50)}]
    path.write_text("\n".join(json.dumps(r) for r in rows))


def test_tpcds_and_every_serving_suite(tmp_path) -> None:
    """A second batch suite (TPC-DS) gets its own page; a second serving suite (fraud) shows its FeatureQL profile and
    its Rust service once, its crate under data/fraud/rust/, both runtimes, and counts in the coverage grid."""
    lock_dir, raw = _write_audit(tmp_path, featuremeshd=False, census=False, harness=True)
    lock = json.loads((lock_dir / "selection.json").read_text())
    corpus = json.loads((lock_dir / "corpus.json").read_text())
    lock["suites"]["tpcds"] = {"ids": [DS, DS_HAND], "dependencies": [], "excluded": [], "bench": {}, "expected_sf": "1"}
    lock["suites"]["fraud"] = {"ids": [FRAUD_DATA, FRAUD], "dependencies": [], "excluded": [], "selection": "1 fraud task",
                               "serving": {"benchmark": "fraud", "sf": "0.001", "tasks": {"Fraud scoring": ["fraud_features"]}}}
    corpus["snippets"][DS] = {"content": "query I\nSELECT 1 AS q1\n----\n1"}
    corpus["snippets"][DS_HAND] = {"content": "query I\nSELECT 1\n----\n1"}
    corpus["snippets"][FRAUD_DATA] = {"content": "statement ok\nCREATE TABLE users AS SELECT 1"}
    corpus["snippets"][FRAUD] = {"content": "statement ok\nCREATE OR REPLACE FEATURE FM.FRAUD_PS AS PREPARED_STATEMENT(FM.FRAUD BINDING INPUTS(U BIGINT));"}
    corpus["rust"]["fraud_features"] = "//! R-custom: the fraud features\nfn main() {}"
    corpus["rust_files"]["fraud"] = {"src/main.rs": "//! R-custom: the fraud features\n//!\n//!     cargo run --release\nfn main() {}",
                                     "Cargo.toml": "[package]"}
    (lock_dir / "selection.json").write_text(json.dumps(lock))
    (lock_dir / "corpus.json").write_text(json.dumps(corpus))
    bench = {"kind": "bench", "group": "tpcds_q1", "backend": "duckdb", "reference": short_id_(DS_HAND), "status": "ok", "measure": "execute_ms",
             "members": [{"name": short_id_(DS), "status": "ok", "ratio": {"execute": {"median": 6.0, "low": 5.9, "high": 6.1}}}],
             "runs": {short_id_(DS_HAND): {"median": {"execute_ms": 10.0}}, short_id_(DS): {"median": {"execute_ms": 60.0}}}}
    (raw / "tpcds.duckdb.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"kind": "header", "selection_sha256": "sel", "sf": "1"}, {"name": DS, "status": "PASS", "bench": bench}]))
    _serving_raw(raw / "fraud.embedded.jsonl", "fraud_features", 2.0, 1.0)
    _serving_raw(raw / "fraud.featuremeshd.jsonl", "fraud_features", 1.0, 1.0)
    out = tmp_path / "site"
    site.build(lock_dir, raw, tmp_path / "env.json", out)
    data = lambda name: json.loads((out / "data" / name).read_text())  # noqa: E731
    (ds,) = data("batch.json")["suites"]
    assert (ds["suite"], ds["title"], ds["sf"], ds["backends"]) == ("tpcds", "TPC-DS", "1", ["duckdb"])
    assert ds["queries"][0]["query"] == "Q1" and ds["queries"][0]["backends"]["duckdb"]["ratio"] == 6.0
    tpcds_plain = (out / "plain/tpcds.html").read_text()
    assert "official TPC-DS queries" in tpcds_plain and "6.00x" in tpcds_plain
    assert 'href="tpcds.html#Q1"' in (out / "plain/failures.html").read_text()  # over 5x: a performance failure
    sv = data("serving.json")
    assert [h["suite"] for h in sv["suites"]] == ["fe_patterns", "fraud"] and sv["runtimes"] == {k: site.RUNTIMES[k] for k in ("featuremeshd", "embedded")}
    fraud = sv["suites"][1]
    assert fraud["runtimes"] == ["featuremeshd", "embedded"] and fraud["crate"] == ["Cargo.toml", "src/main.rs"]
    assert "serving_loadtest_users" in fraud["fql"] and "FM.FRAUD_PS" in fraud["fql"] and "CREATE TABLE" not in fraud["fql"]
    assert fraud["how"][0]["text"].startswith("R-custom: the fraud features") and (out / "data/fraud/rust/src/main.rs.txt").exists()
    task = sv["tasks"][-1]
    assert (task["suite"], task["task"], task["fql"]) == ("fraud", "fraud_features", None) and "rust" not in task
    assert task["levels"][0]["runs"]["embedded"]["fql"]["p50"] == 2.0
    cov = {r["dir"]: r["cells"] for r in data("coverage.json")["rows"]}
    fraud_cells = cov["benchmarks/2-performance/2-serving/1-fraud/"]  # the data snippet on DuckDB, the statement on both runtimes
    assert (fraud_cells["duckdb"], fraud_cells["serving"], fraud_cells["featuremeshd"]) == ({"a": 1}, {"a": 1}, {"a": 1})
    assert cov["benchmarks/2-performance/1-batch/3-tpc_ds/"]["duckdb"] == {"a": 2}
    serving_plain = (out / "plain/serving.html").read_text()
    assert 'id="suite-fraud"' in serving_plain and 'href="../data/fraud/rust/src/main.rs.txt"' in serving_plain


def short_id_(name: str) -> str:
    return site.short_id(name)
