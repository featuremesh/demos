"""Unit tests of the audit exporter and verifier: `python -m pytest public/audit/tools`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import audit_results as ar

IDS = [
    "docs/b.slt#002.b_two",
    "docs/a.slt#001.a_one",
    "docs/b.slt#001.b_one",
    "llms/c.slt#001.c_one",
]
LOCK = {
    "format": 1,
    "featuremesh": {"pip": "0.4.1"},
    "selection_sha256": "sel",
    "suites": {
        "correctness": {
            "where": "TRUE",
            "selection": "test",
            "ids": IDS,
            "dependencies": [],
            "excluded": [],
            "tags": {"llms/c.slt#001.c_one": ["backend_agnostic"]},
        },
        "tpch": {"where": "TRUE", "selection": "tpch", "ids": [], "dependencies": [], "excluded": [], "bench": {}},
    },
}


def row(name, file, status, pass_kind=None, message=None, bench=None):
    return {"status": status, "pass_kind": pass_kind, "name": name, "file": file, "message": message, "bench": bench}


def test_index_orders_files_by_key_then_names_in_file_order():
    index = ar.test_index(IDS)
    assert index["files"] == [
        {"key": "docs/a", "names": ["a_one"]},
        {"key": "docs/b", "names": ["b_one", "b_two"]},
        {"key": "llms/c", "names": ["c_one"]},
    ]
    assert ar.flat_ids(index) == [("docs/a", "a_one"), ("docs/b", "b_one"), ("docs/b", "b_two"), ("llms/c", "c_one")]


@pytest.mark.parametrize(
    ("harness", "char"),
    [
        (row("x", "f.slt", "PASS", "data"), "P"),
        (row("x", "f.slt", "PASS"), "P"),
        (row("x", "f.slt", "PASS", "error"), "E"),
        (row("x", "f.slt", "PASS", "not_supported"), "U"),
        (row("x", "f.slt", "FAIL", message="rows differ"), "F"),
        (row("x", "f.slt", "FAIL", message="Query timed out after 10 s"), "T"),
        (row("x", "f.slt", "FAIL", message="ERROR: canceling statement due to statement timeout"), "T"),
        (row("x", "f.slt", "BLOCKED", message="dependency failed"), "B"),
        (row("x", "f.slt", "SKIP", message="skipif postgres AND exclude-bugs: B12"), "K"),
        (row("x", "f.slt", "SKIP", message="onlyif include-bug: wrong rows"), "K"),
        (row("x", "f.slt", "SKIP", message="skipif trino AND exclude-sqlg-incompatibility: no ARRAY_SORT by key"), "I"),
        (row("x", "f.slt", "SKIP", message="onlyif duckdb"), "S"),
    ],
)
def test_status_char(harness, char):
    assert ar.status_char(harness) == char


def test_status_string_positions_and_failure_messages_only():
    index = ar.test_index(IDS)
    rows = [
        row("b_two", "docs/b.slt", "FAIL", message="UE/TYPE-MISMATCH: expected BIGINT\nsecond line"),
        row("a_one", "docs/a.slt", "PASS", "data"),
        row("b_one", "docs/b.slt", "SKIP", message="onlyif duckdb: a reason"),
        row("c_one", "llms/c.slt", "PASS", "error"),
        row("setup_elsewhere", "tests/0-fixtures/x.slt", "PASS", "data"),  # a dependency: not a test
    ]
    status, messages = ar.status_string(index, rows, backend="duckdb", tags=LOCK["suites"]["correctness"]["tags"])
    assert status == "PSFE"
    assert messages == {"2": "UE/TYPE-MISMATCH: expected BIGINT"}


def test_full_name_rows_are_keyed_like_short_ones():
    index = ar.test_index(IDS)
    rows = [row(n, None, "PASS", "data") for n in IDS]
    status, _ = ar.status_string(index, rows, backend="duckdb")
    assert status == "PPPP"


def test_message_is_capped():
    index = ar.test_index(IDS)
    rows = [row(short, f"{ar.file_key(n)}.slt", "FAIL", message="x" * 500) for n in IDS for short in [ar.short_id(n)]]
    _, messages = ar.status_string(index, rows, backend="duckdb")
    assert {len(m) for m in messages.values()} == {ar.MESSAGE_MAX}


def test_agnostic_test_missing_on_another_backend_is_a_skip():
    index = ar.test_index(IDS)
    rows = [row(ar.short_id(n), f"{ar.file_key(n)}.slt", "PASS", "data") for n in IDS if "c_one" not in n]
    status, _ = ar.status_string(index, rows, backend="postgres", tags=LOCK["suites"]["correctness"]["tags"])
    assert status == "PPPS"


def test_teardown_without_a_row_is_a_skip():
    index = ar.test_index(IDS)
    rows = [row(ar.short_id(n), f"{ar.file_key(n)}.slt", "PASS", "data") for n in IDS if "b_one" not in n]
    status, _ = ar.status_string(index, rows, backend="duckdb", cleanup=["docs/b.slt#001.b_one"])
    assert status == "PSPP"


def test_full_run_with_a_lost_test_refuses_to_publish():
    index = ar.test_index(IDS)
    rows = [row("a_one", "docs/a.slt", "PASS", "data")]
    with pytest.raises(ValueError, match="no result"):
        ar.status_string(index, rows, backend="duckdb", tags={})
    status, _ = ar.status_string(index, rows, backend="duckdb", partial=True)
    assert status == "P..."


def _bench_record(status="ok", member_status="ok"):
    return {
        "kind": "bench",
        "group": "tpch_q6",
        "backend": "duckdb",
        "reference": "q6_hand",
        "status": status,
        "rounds": 7,
        "measure": "execute_ms",
        "members": [{"name": "q6_fql", "status": member_status, "ratio": {"execute": {"median": 0.91, "low": 0.88, "high": 0.95}}}],
        "runs": {
            "q6_hand": {"median": {"execute_ms": 12.5}},
            "q6_fql": {"median": {"execute_ms": 11.4}},
        },
    }


def test_bench_rows_keep_both_times_and_the_ratio_when_rows_match():
    (r,) = ar.bench_rows([_bench_record()], sf=1)
    record = dict(zip(ar.BENCH_COLUMNS, r))
    assert record == {
        "group": "tpch_q6", "backend": "duckdb", "sf": 1, "status": "ok", "reference": "q6_hand", "member": "q6_fql",
        "reference_ms": 12.5, "member_ms": 11.4, "ratio": 0.91, "ratio_low": 0.88, "ratio_high": 0.95,
        "rounds": 7, "measure": "execute_ms",
    }


@pytest.mark.parametrize(("status", "member_status"), [("rows_differ", "ok"), ("ok", "rows_differ"), ("ok", "timeout")])
def test_bench_timings_are_gated_on_matching_rows(status, member_status):
    (r,) = ar.bench_rows([_bench_record(status, member_status)], sf=1)
    record = dict(zip(ar.BENCH_COLUMNS, r))
    assert record["status"] != "ok"
    assert record["reference_ms"] is record["member_ms"] is record["ratio"] is None


def test_bench_summary_counts_slower_members():
    rows = ar.bench_rows([_bench_record()], sf=1) + [["g2", "duckdb", 1, "ok", "h", "m", 1.0, 2.0, 2.0, 1.9, 2.1, 5, "execute_ms"]]
    assert ar.bench_summary(rows) == {"duckdb": {"groups": 2, "timed": 2, "median_ratio": 1.455, "slower_than_reference": 1}}


def _write_raw(path: Path, backend: str, rows: list[dict], **header) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    head = {"kind": "header", "backend": backend, "selection_sha256": "sel", "names": None, "sample": None, "sf": None, "wall_seconds": 3.0, **header}
    path.write_text("\n".join(json.dumps(x) for x in [head, *rows]) + "\n")


@pytest.fixture
def published(tmp_path: Path) -> tuple[Path, Path]:
    lock = tmp_path / "selection.json"
    lock.write_text(json.dumps(LOCK))
    env = tmp_path / "env.json"
    env.write_text(json.dumps({"featuremesh": {"pip": "0.4.1", "featuremeshd_image": "ghcr.io/x@sha256:abc"}, "machines": {"bench-1": {}}, "backends": {"duckdb": {"version": "1.5.6"}}}))
    raw = tmp_path / "raw"
    rows = [row(ar.short_id(n), f"{ar.file_key(n)}.slt", "PASS", "data") for n in IDS if "b_two" not in n]
    rows.append(row("b_two", "docs/b.slt", "FAIL", message="rows differ"))
    _write_raw(raw / "correctness.duckdb.jsonl", "duckdb", rows)
    _write_raw(raw / "tpch.duckdb.jsonl", "duckdb", [row("q6_fql", "s.slt", "PASS", "data", bench=_bench_record())], sf=1)
    out = tmp_path / "results" / "0.4.1"
    manifest = ar.export(lock, raw, env, out)
    return lock, out, manifest  # type: ignore[return-value]


def test_export_writes_the_au_files(published):
    lock, out, manifest = published
    assert sorted(p.relative_to(out).as_posix() for p in out.rglob("*.json")) == [
        "bench/tpch.json", "manifest.json", "slt/duckdb.json", "tests.json",
    ]
    slt = json.loads((out / "slt" / "duckdb.json").read_text())
    assert slt["status"] == "PPFP"
    assert slt["messages"] == {"2": "rows differ"}
    assert manifest["summary"]["slt"] == {"duckdb": {"F": 1, "P": 3}}
    assert manifest["corpus"]["selection_sha256"] == "sel"
    assert manifest["corpus"]["lock_sha256"] == ar.sha256_file(lock)
    assert manifest["summary"]["bench"]["tpch"]["duckdb"]["median_ratio"] == 0.91


def test_export_refuses_a_partial_or_foreign_run(tmp_path: Path, published):
    lock, _, _ = published
    raw = tmp_path / "raw2"
    _write_raw(raw / "correctness.duckdb.jsonl", "duckdb", [], sample=50)
    with pytest.raises(ValueError, match="partial"):
        ar.export(lock, raw, tmp_path / "env.json", tmp_path / "out2")
    _write_raw(raw / "correctness.duckdb.jsonl", "duckdb", [], selection_sha256="other")
    with pytest.raises(ValueError, match="selection"):
        ar.export(lock, raw, tmp_path / "env.json", tmp_path / "out2")


def test_verify_zero_diff_and_bound(tmp_path: Path, published):
    lock, out, _ = published
    rerun = tmp_path / "rerun.jsonl"
    _write_raw(rerun, "duckdb", [row("a_one", "docs/a.slt", "PASS", "data"), row("b_two", "docs/b.slt", "FAIL", message="rows differ")], sample=2)
    code, lines = ar.verify(lock, out, rerun)
    assert code == 0
    assert lines[0] == "duckdb: 2 tests compared, 0 differ, 0 differ by timing only (a slower machine)"
    assert "below about 150.0%" in lines[1]


def test_verify_reports_a_difference_and_timing_apart(tmp_path: Path, published):
    lock, out, _ = published
    rerun = tmp_path / "rerun.jsonl"
    _write_raw(rerun, "duckdb", [
        row("a_one", "docs/a.slt", "FAIL", message="wrong rows"),
        row("b_one", "docs/b.slt", "FAIL", message="Query timed out"),
    ], sample=2)
    code, lines = ar.verify(lock, out, rerun)
    assert code == 1
    assert lines[0] == "duckdb: 2 tests compared, 1 differ, 1 differ by timing only (a slower machine)"
    assert any(line.startswith("  differ  docs/a#a_one") for line in lines)
    assert any(line.startswith("  timing  docs/b#b_one") for line in lines)


def test_sample_names_match_the_runner():
    lock = json.loads(json.dumps(LOCK))
    assert ar.sample_names(lock, 2, 1) == ar.sample_names(lock, 2, 1)
    assert len(ar.sample_names(lock, 50, 1)) == len(IDS)


# ---------------------------------------------------------------------------
# Serving rows (FeatureQL served vs the hand-written Rust service) and the page
# ---------------------------------------------------------------------------

SECTIONS = {"a_row_numeric": "S1. Row and request only", "k_decision": "S6. Decision layer", "c13_last_k": "S3. One card's history"}


def _serving(task, contender, status="ok", p50=0.3, p99=0.9, ratio=None, notes=(), errors=0):
    return {"task": task, "contender": contender, "concurrency": 1, "status": status, "value": p50, "p99_ms": p99,
            "ratio": ratio, "ratio_low": None if ratio is None else ratio * 0.9, "ratio_high": None if ratio is None else ratio * 1.1,
            "rounds": 3, "calls": 1500, "notes": list(notes), "errors": errors}


def _serving_records():
    return [
        _serving("a_row_numeric", "serving@embedded", p50=0.3, p99=0.9, ratio=3.0),
        _serving("a_row_numeric", "code@rust", p50=0.1, p99=0.3, ratio=1.0),
        _serving("c13_last_k", "serving@embedded", p50=0.7, p99=2.0, ratio=1.1),
        _serving("c13_last_k", "code@rust", status="mismatch", notes=["request 7: n differs"]),
        _serving("k_decision", "serving@embedded", status="not_run", p50=None, notes=["FM.X is not created by the serving setup (gated snippet)"]),
        _serving("k_decision", "code@rust", status="unchecked", notes=["no FeatureMesh answer to check against"]),
    ]


def test_serving_rows_keep_p50_p99_and_ratio_only_when_both_sides_agree():
    rows = ar.serving_rows(_serving_records(), sf="0.001", member="serving@embedded", reference="code@rust", sections=SECTIONS)
    records = {r["group"]: r for r in (dict(zip(ar.SERVING_COLUMNS, row)) for row in rows)}
    ok = records["a_row_numeric"]
    assert (ok["status"], ok["member_ms"], ok["member_p99_ms"], ok["reference_ms"], ok["reference_p99_ms"], ok["ratio"]) == ("ok", 0.3, 0.9, 0.1, 0.3, 3.0)
    assert ok["ratio_p99"] == 3.0 and ok["section"] == "S1. Row and request only" and ok["sf"] == "0.001"
    differ = records["c13_last_k"]
    assert differ["status"] == "mismatch" and differ["note"] == "request 7: n differs"
    assert differ["member_ms"] is differ["reference_ms"] is differ["ratio"] is None
    assert records["k_decision"]["status"] == "gated"


def test_serving_summary():
    rows = ar.serving_rows(_serving_records(), sf="0.001", member="serving@embedded", reference="code@rust", sections=SECTIONS)
    assert ar.serving_summary(rows) == {"embedded": {"tasks": 3, "timed": 1, "median_ratio": 3.0}}


def _serving_lock(lock_path: Path) -> dict:
    lock = json.loads(lock_path.read_text())
    lock["suites"]["fe_patterns"] = {"where": "TRUE", "selection": "fe", "ids": [], "dependencies": [], "excluded": [],
                                     "serving": {"tasks": {"S1. Row and request only": ["a_row_numeric"], "S3. One card's history": ["c13_last_k"],
                                                           "S6. Decision layer": ["k_decision"]},
                                                 "member": "serving@embedded", "reference": "code@rust", "sf": "0.001"}}
    lock_path.write_text(json.dumps(lock))
    return lock


def test_export_writes_serving_rows_and_smoke_accepts_a_partial_run(tmp_path: Path, published):
    lock_path, _, _ = published
    _serving_lock(lock_path)
    raw = tmp_path / "raw_s"
    _write_raw(raw / "fe_patterns.serving.jsonl", "serving", [{"serving": r} for r in _serving_records()], sf="0.001", names=["a_row_numeric"])
    with pytest.raises(ValueError, match="partial"):
        ar.export(lock_path, raw, tmp_path / "env.json", tmp_path / "o1")
    manifest = ar.export(lock_path, raw, tmp_path / "env.json", tmp_path / "o2", smoke=True)
    data = json.loads((tmp_path / "o2" / "bench" / "fe_patterns.json").read_text())
    assert data["columns"] == ar.SERVING_COLUMNS and len(data["rows"]) == 3
    assert manifest["smoke"] is True
    assert manifest["summary"]["bench"]["fe_patterns"]["embedded"]["timed"] == 1



def test_bug_gate_of_another_backend_is_a_skip():
    row = {"status": "SKIP", "backend": "duckdb", "message": "onlyif mysql AND include-bug: TYPEOF is missing"}
    assert ar.status_char(row) == "S"
    assert ar.status_char({**row, "backend": "mysql"}) == "K"
    assert ar.status_char({"status": "SKIP", "backend": "trino",
                           "message": "skipif (serving OR trino) AND exclude-bugs: tie row"}) == "K"
    assert ar.status_char({"status": "SKIP", "backend": "duckdb",
                           "message": "onlyif (duckdb OR serving) AND include-bug: x"}) == "K"


def test_featuremeshd_only_scope_skips_markers_and_their_dependents_on_serving():
    snippets = {
        "docs/t.slt#001.hook_setup": {"content": "statement ok\nCREATE FEATURES ...", "depends": []},
        "docs/t.slt#002.hook_events": {"content": "onlyif serving: x\nevents FM.T.HOOK.PAYMENTS\n{\"key\": \"7\"}", "depends": ["hook_setup"]},
        "docs/t.slt#003.hook_read": {"content": "prepared FM.T.PS X:I\n{}", "depends": ["hook_events"]},
        "docs/t.slt#004.drain": {"content": "statement ok\nTEST SERVING DRAIN 'FM.T.HOOK'", "depends": []},
        "docs/u.slt#001.entities": {"content": "query x\nCREATE FEATURES AS\n    events := ENTITY(),", "depends": []},
    }
    scope = ar.featuremeshd_only(snippets)
    assert scope == {("docs/t", "hook_events"), ("docs/t", "hook_read"), ("docs/t", "drain")}
    rows = [{"name": "docs/t.slt#003.hook_read", "status": "PASS"}, {"name": "docs/t.slt#001.hook_setup", "status": "FAIL"}]
    assert [r["status"] for r in ar.scope_rows(rows, "serving", scope)] == ["SKIP", "FAIL"]
    assert ar.status_char(ar.scope_rows(rows, "serving", scope)[0]) == "S"
    assert ar.scope_rows(rows, "duckdb", scope) == rows


def test_a_corpus_that_gates_featuremeshd_only_snippets_needs_no_scope():
    snippets = {
        "docs/t.slt#002.hook_events": {"content": "skipif exclude-featuremeshd-only: hooks\nevents FM.T.HOOK.PAYMENTS\n{}", "depends": []},
        "docs/t.slt#003.hook_read": {"content": "skipif exclude-featuremeshd-only: reads hook_events\nprepared FM.T.PS X:I\n{}", "depends": ["hook_events"]},
    }
    assert ar.featuremeshd_only(snippets) == set()


def test_a_failure_that_passes_on_its_own_counts_as_passed(tmp_path: Path):
    """A rerun of the failing snippets (one worker): a pass replaces F, the first run stays in first_run; a second
    failure, a snippet that passed in the full run, and a missing rerun file change nothing."""
    index = ar.test_index(["docs/a.slt#001.a_one", "docs/a.slt#002.a_two", "docs/a.slt#003.a_three"])
    rerun = tmp_path / "correctness.featuremeshd.rerun.jsonl"
    _write_raw(rerun, "featuremeshd", [row("a_one", "docs/a.slt", "PASS", "data"), row("a_two", "docs/a.slt", "FAIL", message="again"),
                                       row("a_three", "docs/a.slt", "FAIL", message="flaky")], sample=3)
    status, messages, first = ar.apply_reruns(index, "FFP", {"0": "504", "1": "wrong rows"}, rerun)
    assert (status, messages, first) == ("PFP", {"1": "wrong rows"}, {"0": "F: 504"})
    assert ar.apply_reruns(index, "FFP", {"0": "504"}, tmp_path / "none.jsonl") == ("FFP", {"0": "504"}, {})


def test_a_warnings_only_mismatch_counts_as_passed():
    """The harness compares warnings only once the rows matched: a warnings-only FAIL is a pass with a note."""
    assert ar.status_char(row("a", "docs/a.slt", "FAIL", message="  Warnings mismatch (sorted by code, message):\n  Expected: X")) == "P"
    assert ar.status_char(row("a", "docs/a.slt", "FAIL", message="Expected 1 row, got 2")) == "F"
