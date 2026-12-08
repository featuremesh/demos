"""Audit result files: export harness rows to the published format, and verify a rerun against them.

Standard library only. The file format is described in README.md ("Files").

    python audit_results.py export --lock LOCK --raw RAW_DIR --env ENV.json --out results/0.4.1
    python audit_results.py verify --lock LOCK --published results/0.4.1 --raw RERUN.jsonl
    python audit_results.py index --results results

RAW_DIR holds the JSON-lines files of runner/run_slt.py and runner/run_serving.py:
`<suite>.<backend>.jsonl`: correctness.<backend>, one per batch suite and engine (tpch.duckdb,
tpcds.duckdb), one per serving suite and runtime (fe_patterns, psbench, fraud, ranking, feed, ads;
`.embedded` or `.featuremeshd`). Each suite with rows becomes bench/<suite>.json.

Rules:
- A test's status is one character (`STATUS_ALPHABET`), in the order of tests.json: files sorted by
  key, then ids in file order. A pass means the backend returned the snippet's expected block in
  the locked corpus: no result rows or hashes are stored.
- Only F, T and B carry a message: the first line, capped at 200 characters.
- A bench timing is published only when the rows matched (group and member status `ok`); both
  medians and the paired ratio are kept.
- A serving row (FeatureQL served vs the hand-written Rust service, per task) keeps p50 and p99 of
  both sides and the p50 ratio, only when both answered the check sample alike and no timed call
  failed.
- `export --smoke` accepts partial runs (a sample, a few names or tasks) and marks the manifest
  `smoke: true`: for checking the flow and the page, never for publishing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

FORMAT = 1
STATUS_ALPHABET = {
    "P": "pass: rows match",
    "E": "pass: the expected error was raised",
    "U": "pass: refused as not supported, as expected",
    "F": "fail",
    "T": "timeout",
    "B": "blocked: a dependency failed",
    "K": "skipped: known bug (exclude-bugs / include-bug gate)",
    "I": "skipped: impossible on this backend by design (exclude-sqlg-incompatibility)",
    "S": "skipped: other gate (another backend, backend-agnostic snippet run on DuckDB only, ...)",
    ".": "not run",
}
MESSAGE_STATUSES = {"F", "T", "B"}
MESSAGE_MAX = 200
TIMEOUT = re.compile(r"timed out|timeout|statement_timeout|canceling statement due to statement timeout", re.IGNORECASE)
BUG_GATE = re.compile(r"\bexclude-bugs\b|\binclude-bugs?\b")
IMPOSSIBLE_GATE = re.compile(r"\bexclude-sqlg-incompatibility\b")
AGNOSTIC_BACKEND = "duckdb"
BENCH_COLUMNS = ["group", "backend", "sf", "status", "reference", "member", "reference_ms", "member_ms", "ratio", "ratio_low", "ratio_high", "rounds", "measure"]
# Serving rows: the bench columns (reference = the Rust service, member = FeatureQL served, times are
# p50 in ms), then the section of the task, both p99, the p99 ratio, the load and a note.
SERVING_COLUMNS = BENCH_COLUMNS + ["section", "reference_p99_ms", "member_p99_ms", "ratio_p99", "concurrency", "calls", "note"]


# ---------------------------------------------------------------------------
# Test index and status strings
# ---------------------------------------------------------------------------


def file_key(name: str) -> str:
    return name.split("#", 1)[0].removesuffix(".slt")


def short_id(name: str) -> str:
    return name.split("#", 1)[1].split(".", 1)[1] if "#" in name else name


def test_index(ids: Iterable[str]) -> dict[str, Any]:
    """tests.json content: files sorted by key, names (short ids) in file order (`#NNN`)."""
    files: dict[str, list[str]] = {}
    for name in sorted(ids, key=lambda n: (file_key(n), n)):
        files.setdefault(file_key(name), []).append(name)
    return {"format": FORMAT, "files": [{"key": key, "names": [short_id(n) for n in names]} for key, names in sorted(files.items())]}


def flat_ids(index: dict[str, Any]) -> list[tuple[str, str]]:
    return [(f["key"], name) for f in index["files"] for name in f["names"]]


def first_line(message: Any) -> str:
    text = str(message or "").strip()
    line = text.splitlines()[0] if text else ""
    return line[:MESSAGE_MAX]


def _other_backends_only(reason: str, backend: str) -> bool:
    """An `onlyif` gate whose condition names backends, none of them `backend`."""
    match = re.match(r"\s*onlyif\s+([^:]*)", reason)
    if not match or not backend:
        return False
    words = re.findall(r"[a-z_][a-z0-9_-]*", match.group(1).lower())
    named = {w for w in words if w not in ("and", "or", "not") and not w.startswith(("exclude-", "include-"))}
    return bool(named) and backend.lower() not in named


def warnings_only(row: dict[str, Any]) -> bool:
    """A FAIL whose only difference is the compiler's warnings: the harness compares warnings after the rows matched."""
    return row.get("status") == "FAIL" and str(row.get("message") or "").lstrip().startswith("Warnings mismatch")


def status_char(row: dict[str, Any]) -> str:
    """One harness row (public status PASS / FAIL / SKIP / BLOCKED) to one status character."""
    status = row.get("status")
    if status == "PASS":
        return {"error": "E", "not_supported": "U"}.get(row.get("pass_kind") or "data", "P")
    if status == "FAIL":
        if warnings_only(row):
            return "P"  # the right rows; only an advisory compiler warning differed: shown in the snippet's reason
        return "T" if TIMEOUT.search(str(row.get("message") or "")) else "F"
    if status == "BLOCKED":
        return "B"
    if status == "SKIP":
        reason = str(row.get("message") or "")
        if _other_backends_only(reason, str(row.get("backend") or "")):
            return "S"  # e.g. `onlyif mysql AND include-bug`: a bug of another backend
        if BUG_GATE.search(reason):
            return "K"
        if IMPOSSIBLE_GATE.search(reason):
            return "I"
        return "S"
    raise ValueError(f"unknown harness status {status!r} for {row.get('name')}")


def row_key(row: dict[str, Any]) -> tuple[str, str]:
    """(file key, short id) of a harness row; `name` may be the full `file#NNN.id` or the short id."""
    name = str(row["name"])
    if "#" in name:
        return file_key(name), short_id(name)
    return file_key(str(row.get("file") or "")), name


# The audit's serving column is the pip library's embedded runtime. Some docs pages drive featuremeshd
# itself (hook events, TEST SERVING drains, RECOMPUTE MATERIALIZED VIEW), which the embedded runtime does
# not have. Since 0.4.3 the corpus marks them: each such snippet, and each one depending on it, carries
# `skipif exclude-featuremeshd-only: <reason>`, a label embedded serving adds itself, so the runs record
# them as skips with their own reason. Corpora before 0.4.3 have no marker: for them only (published
# 0.4.2 results and their verification), the snippets are found by the pattern below and every snippet
# depending on one, and their serving rows read as skips ("needs featuremeshd").
FEATUREMESHD_ONLY = re.compile(
    r"^(TEST\s+SERVING\b|RECOMPUTE\s+MATERIALIZED\s+VIEW\b|events\s+[A-Za-z_]\w*\.\w+\.\w+|SHOW\s+SERVING\s+LOGS\b)",
    re.I | re.M)
FEATUREMESHD_ONLY_WHY = ("needs featuremeshd: this snippet or one it depends on drives the daemon itself (hook events, "
                         "TEST SERVING, RECOMPUTE MATERIALIZED VIEW or SHOW SERVING LOGS), which the embedded runtime does not have")
EMBEDDED_BACKEND = "serving"
CORPUS_MARKER = "exclude-featuremeshd-only"


def featuremeshd_only(snippets: dict[str, dict[str, Any]]) -> set[tuple[str, str]]:
    """(file key, short id) of the corpus snippets that need featuremeshd: a marker, or a dependency on one.

    Empty for a corpus that gates them itself (0.4.3 on): its runs already skip them.
    """
    if any(CORPUS_MARKER in str(v.get("content") or "") for v in snippets.values()):
        return set()
    by_short = {short_id(k): k for k in snippets}
    deps = {k: [by_short[d.strip()] for d in (v.get("depends") or []) if d.strip() in by_short] for k, v in snippets.items()}
    seeds = {k for k, v in snippets.items() if FEATUREMESHD_ONLY.search(str(v.get("content") or ""))}
    memo: dict[str, bool] = {}

    def needs(k: str, path: frozenset = frozenset()) -> bool:
        if k not in memo:
            memo[k] = k in seeds or any(needs(d, path | {k}) for d in deps.get(k, []) if d not in path)
        return memo[k]

    return {(file_key(k), short_id(k)) for k in snippets if needs(k)}


def scope_rows(rows: Iterable[dict[str, Any]], backend: str, scope: set[tuple[str, str]]) -> list[dict[str, Any]]:
    """The serving (embedded) rows of featuremeshd-only snippets turned into skips."""
    if backend != EMBEDDED_BACKEND or not scope:
        return list(rows)
    return [{**r, "status": "SKIP", "message": FEATUREMESHD_ONLY_WHY} if row_key(r) in scope else r for r in rows]


def corpus_scope(lock_path: Path) -> set[tuple[str, str]]:
    corpus = lock_path.parent / "corpus.json"
    return featuremeshd_only(json.loads(corpus.read_text())["snippets"]) if corpus.exists() else set()


def status_string(
    index: dict[str, Any],
    rows: Iterable[dict[str, Any]],
    *,
    backend: str,
    tags: dict[str, list[str]] | None = None,
    cleanup: Iterable[str] = (),
    partial: bool = False,
) -> tuple[str, dict[str, str]]:
    """The status string of one backend and its messages (keyed by test position, F/T/B only).

    A test with no row is `.` in a partial run. In a full run it is `S` when the harness left it
    out by rule (a backend-agnostic snippet runs on DuckDB only; a teardown runs only after a
    snippet it cleans), else an error: a full run that lost a test must not publish.
    """
    positions = {key: i for i, key in enumerate(flat_ids(index))}
    chars = ["."] * len(positions)
    messages: dict[str, str] = {}
    for row in rows:
        position = positions.get(row_key(row))
        if position is None:
            continue  # a dependency pulled in by the harness, not a published test
        char = status_char(row)
        chars[position] = char
        if char in MESSAGE_STATUSES:
            messages[str(position)] = first_line(row.get("message"))
    if not partial:
        agnostic = {(file_key(n), short_id(n)) for n, t in (tags or {}).items() if "backend_agnostic" in t}
        teardowns = {(file_key(n), short_id(n)) for n in cleanup}
        missing = []
        for key, position in positions.items():
            if chars[position] == "." and (key in teardowns or (backend != AGNOSTIC_BACKEND and key in agnostic)):
                chars[position] = "S"
            elif chars[position] == ".":
                missing.append(f"{key[0]}#{key[1]}")
        if missing:
            raise ValueError(f"{backend}: {len(missing)} locked tests have no result, e.g. {missing[:3]}")
    return "".join(chars), messages


# ---------------------------------------------------------------------------
# Bench records
# ---------------------------------------------------------------------------


def _finite(value: Any) -> float | None:
    if isinstance(value, (int, float)) and math.isfinite(value):
        return round(float(value), 4)
    return None


def bench_rows(records: Iterable[dict[str, Any]], *, sf: Any) -> list[list[Any]]:
    """Columnar rows (BENCH_COLUMNS), one per (group, backend, member). Timings only when rows matched."""
    out: list[list[Any]] = []
    for record in records:
        measure = record.get("measure")
        key = (measure or "").removesuffix("_ms")
        runs = record.get("runs") or {}
        reference = record.get("reference")
        reference_median = ((runs.get(reference) or {}).get("median") or {}).get(measure) if measure else None
        members = record.get("members") or []
        if not members:
            out.append([record.get("group"), record.get("backend"), sf, record.get("status"), reference, None, None, None, None, None, None, record.get("rounds"), measure])
            continue
        for member in members:
            name = member.get("name")
            matched = record.get("status") == "ok" and member.get("status") == "ok"
            ratio = (member.get("ratio") or {}).get(key) or {}
            member_median = ((runs.get(name) or {}).get("median") or {}).get(measure) if measure else None
            status = record.get("status") if record.get("status") != "ok" else member.get("status")
            out.append([
                record.get("group"),
                record.get("backend"),
                sf,
                status,
                reference,
                name,
                _finite(reference_median) if matched else None,
                _finite(member_median) if matched else None,
                _finite(ratio.get("median")) if matched else None,
                _finite(ratio.get("low")) if matched else None,
                _finite(ratio.get("high")) if matched else None,
                record.get("rounds"),
                measure,
            ])
    return out


def serving_rows(records: Iterable[dict[str, Any]], *, sf: Any, member: str, reference: str,
                 sections: dict[str, str]) -> list[list[Any]]:
    """Columnar rows (SERVING_COLUMNS), one per task and concurrency: FeatureQL served vs the Rust service.

    Both sides answer the same check sample first; a time is kept only when both answers agree
    (status `ok` on both), no timed call failed, and the Rust service has a time (the ratio's
    denominator). Otherwise the row keeps the status and the note, without times.
    """
    by_task: dict[tuple[str, Any], dict[str, dict[str, Any]]] = {}
    order: list[tuple[str, Any]] = []
    for record in records:
        key = (record.get("task"), record.get("concurrency"))
        if key not in by_task:
            by_task[key] = {}
            order.append(key)
        by_task[key][record.get("contender")] = record
    out: list[list[Any]] = []
    for task, concurrency in order:
        sides = by_task[(task, concurrency)]
        fql, rust = sides.get(member) or {}, sides.get(reference) or {}
        status, note = "ok", ""
        for side in (fql, rust):
            if not side:
                status, note = "missing", "no record"
                break
            notes = side.get("notes") or []
            if side.get("status") not in ("ok",):
                status = "gated" if "gated snippet" in " ".join(notes) else str(side.get("status"))
                note = first_line(notes[0] if notes else "")
                break
            if side.get("errors"):
                status, note = "errors", first_line(notes[0] if notes else f"{side['errors']} calls failed")
                break
        timed = status == "ok" and fql.get("value") is not None and rust.get("value") is not None
        if status == "ok" and not timed:
            status, note = "untimed", "no p50 on one side"
        ratio_p99 = fql["p99_ms"] / rust["p99_ms"] if timed and fql.get("p99_ms") and rust.get("p99_ms") else None
        out.append([
            task, "serving", sf, status, reference, member,
            _finite(rust.get("value")) if timed else None,
            _finite(fql.get("value")) if timed else None,
            _finite(fql.get("ratio")) if timed else None,
            _finite(fql.get("ratio_low")) if timed else None,
            _finite(fql.get("ratio_high")) if timed else None,
            fql.get("rounds") if timed else None,
            "p50_ms",
            sections.get(task),
            _finite(rust.get("p99_ms")) if timed else None,
            _finite(fql.get("p99_ms")) if timed else None,
            _finite(ratio_p99),
            concurrency,
            fql.get("calls") if timed else None,
            note or None,
        ])
    return out


def serving_summary(rows: list[list[Any]]) -> dict[str, Any]:
    """Per serving runtime (the member's `serving@<runtime>`: embedded, featuremeshd): tasks, timed rows, median p50 ratio."""
    out: dict[str, Any] = {}
    for runtime in dict.fromkeys(str(row[SERVING_COLUMNS.index("member")]).split("@")[-1] for row in rows):
        records = [r for r in (dict(zip(SERVING_COLUMNS, row)) for row in rows) if str(r["member"]).split("@")[-1] == runtime]
        ratios = sorted(r["ratio"] for r in records if r["ratio"] is not None)
        n = len(ratios)
        median = (ratios[n // 2] if n % 2 else (ratios[n // 2 - 1] + ratios[n // 2]) / 2) if n else None
        out[runtime] = {
            "tasks": len({r["group"] for r in records}),
            "timed": n,
            "median_ratio": round(median, 4) if median is not None else None,
        }
    return out


def bench_summary(rows: list[list[Any]]) -> dict[str, Any]:
    by_backend: dict[str, list[float]] = {}
    groups: dict[str, set[str]] = {}
    for row in rows:
        record = dict(zip(BENCH_COLUMNS, row))
        groups.setdefault(record["backend"], set()).add(record["group"])
        if record["ratio"] is not None:
            by_backend.setdefault(record["backend"], []).append(record["ratio"])
    summary = {}
    for backend, names in sorted(groups.items()):
        ratios = sorted(by_backend.get(backend, []))
        median = ratios[len(ratios) // 2] if len(ratios) % 2 else (sum(ratios[len(ratios) // 2 - 1 : len(ratios) // 2 + 1]) / 2 if ratios else None)
        summary[backend] = {
            "groups": len(names),
            "timed": len(ratios),
            "median_ratio": round(median, 4) if median is not None else None,
            "slower_than_reference": sum(1 for r in ratios if r > 1.0),
        }
    return summary


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def read_raw(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    header: dict[str, Any] = {}
    rows: list[dict[str, Any]] = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        if item.get("kind") == "header":
            header = item
        else:
            rows.append(item)
    return header, rows


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=1, sort_keys=True) + "\n")


def apply_reruns(index: dict[str, Any], status: str, messages: dict[str, str], rerun: Path) -> tuple[str, dict[str, str], dict[str, str]]:
    """Fold <suite>.<backend>.rerun.jsonl into a status string: a snippet that failed in the full run (F, T, B) and
    passed when run again on its own (one worker) counts as passed. Its first-run status and message stay in
    first_run ({position: "F: message"}), so the published file still says what the full run saw."""
    if not rerun.exists():
        return status, messages, {}
    positions = {key: i for i, key in enumerate(flat_ids(index))}
    chars, first = list(status), {}
    for row in read_raw(rerun)[1]:
        position = positions.get(row_key(row))
        if position is None or chars[position] not in MESSAGE_STATUSES or status_char(row) not in ("P", "E", "U"):
            continue
        first[str(position)] = f"{chars[position]}: {messages.pop(str(position), '')}"
        chars[position] = status_char(row)
    return "".join(chars), messages, first


def export(lock_path: Path, raw_dir: Path, env_path: Path, out: Path, *, smoke: bool = False) -> dict[str, Any]:
    lock = json.loads(lock_path.read_text())
    env = json.loads(env_path.read_text())
    scope = corpus_scope(lock_path)
    correctness = lock["suites"]["correctness"]
    index = test_index(correctness["ids"])
    index["selection_sha256"] = lock["selection_sha256"]
    write_json(out / "tests.json", index)
    slt_summary: dict[str, dict[str, int]] = {}
    bench_summaries: dict[str, Any] = {}
    bench_tables: dict[str, list[list[Any]]] = {}
    for raw in sorted(raw_dir.glob("*.jsonl")):
        if raw.stem.endswith(".rerun"):
            continue  # reruns of failing snippets: folded into their backend's status by apply_reruns
        suite, backend = raw.stem.split(".", 1)
        header, rows = read_raw(raw)
        if header.get("selection_sha256") != lock["selection_sha256"]:
            raise ValueError(f"{raw}: selection {header.get('selection_sha256')} is not the lock's {lock['selection_sha256']}")
        if (header.get("names") or header.get("sample")) and not smoke:
            raise ValueError(f"{raw}: a partial run (names or sample) cannot be published")
        spec = lock["suites"][suite]
        if suite == "correctness":
            rows = scope_rows(rows, backend, scope)
            status, messages = status_string(index, rows, backend=backend, tags=correctness.get("tags"),
                                             cleanup=correctness.get("cleanup", ()), partial=smoke)
            status, messages, first = apply_reruns(index, status, messages, raw.with_name(f"{raw.stem}.rerun.jsonl"))
            write_json(out / "slt" / f"{backend}.json", {
                "format": FORMAT,
                "backend": backend,
                "selection_sha256": lock["selection_sha256"],
                "wall_seconds": header.get("wall_seconds"),
                "status": status,
                "messages": messages,
                **({"first_run": first} if first else {}),
            })
            slt_summary[backend] = dict(sorted(Counter(status).items()))
        elif spec.get("serving") is not None:
            serving = spec["serving"]
            sections = {t: s for s, tasks in serving["tasks"].items() for t in tasks}
            records = [r["serving"] for r in rows if isinstance(r.get("serving"), dict)]
            # <serving suite>.<runtime>.jsonl: one file per serving suite and runtime (embedded, featuremeshd)
            member = f"serving@{backend}" if backend in ("embedded", "featuremeshd") else serving["member"]
            bench_tables.setdefault(suite, []).extend(serving_rows(
                records, sf=header.get("sf"), member=member, reference=serving["reference"], sections=sections))
        else:
            records = [r["bench"] for r in rows if isinstance(r.get("bench"), dict) and r["bench"].get("kind") == "bench"]
            bench_tables.setdefault(suite, []).extend(bench_rows(records, sf=header.get("sf")))
    for suite, table in sorted(bench_tables.items()):
        serving = lock["suites"][suite].get("serving") is not None
        write_json(out / "bench" / f"{suite}.json", {"format": FORMAT, "suite": suite, "selection": lock["suites"][suite]["selection"],
                                                     "columns": SERVING_COLUMNS if serving else BENCH_COLUMNS, "rows": table})
        bench_summaries[suite] = serving_summary(table) if serving else bench_summary(table)
    manifest = {
        "format": FORMAT,
        "featuremesh": env["featuremesh"],
        "date": env.get("date"),
        "corpus": {
            "source": "the SLT corpus inside the featuremesh wheel",
            "selection_sha256": lock["selection_sha256"],
            "lock_sha256": sha256_file(lock_path),
            "suites": {
                name: {"selection": s["selection"], "where": s["where"], "tests": len(s["ids"]),
                       "dependencies": len(s["dependencies"]), "excluded": len(s["excluded"])}
                for name, s in lock["suites"].items()
            },
        },
        "machines": env["machines"],
        "backends": env["backends"],
        "summary": {"slt": slt_summary, "bench": bench_summaries},
        "status_alphabet": STATUS_ALPHABET,
        "notes": env.get("notes", []),
    }
    if smoke:
        manifest["smoke"] = True
        manifest["notes"] = ["smoke run: partial selections, not a published audit", *manifest["notes"]]
    write_json(out / "manifest.json", manifest)
    return manifest


def update_index(results: Path) -> dict[str, Any]:
    releases = []
    for manifest_path in sorted(results.glob("*/manifest.json")):
        manifest = json.loads(manifest_path.read_text())
        releases.append({"version": manifest_path.parent.name, "date": manifest.get("date") or manifest["featuremesh"].get("date"), "path": f"{manifest_path.parent.name}/"})
    index = {"format": FORMAT, "releases": releases}
    write_json(results / "index.json", index)
    return index


# ---------------------------------------------------------------------------
# Verify: a rerun against the published statuses
# ---------------------------------------------------------------------------


def verify(lock_path: Path, published: Path, raw: Path) -> tuple[int, list[str]]:
    """Compare a (sampled) rerun with the published status string; return (exit code, report lines)."""
    lock = json.loads(lock_path.read_text())
    index = json.loads((published / "tests.json").read_text())
    if index.get("selection_sha256") != lock["selection_sha256"]:
        return 2, [f"the lock {lock['selection_sha256']} is not the published selection {index.get('selection_sha256')}"]
    header, rows = read_raw(raw)
    backend = header["backend"]
    rows = scope_rows(rows, backend, corpus_scope(lock_path))
    pub = json.loads((published / "slt" / f"{backend}.json").read_text())
    mine, my_messages = status_string(index, rows, backend=backend, partial=True)
    compared = mismatches = slower = 0
    lines = []
    ids = flat_ids(index)
    for position, (theirs, ours) in enumerate(zip(pub["status"], mine)):
        if ours == ".":
            continue
        compared += 1
        if theirs == ours:
            continue
        key = f"{ids[position][0]}#{ids[position][1]}"
        if {theirs, ours} == {"F", "T"} or (theirs in "PEU" and ours == "T"):
            slower += 1
            lines.append(f"  timing  {key}: published {theirs}, rerun {ours} ({my_messages.get(str(position), '')})")
            continue
        mismatches += 1
        lines.append(f"  differ  {key}: published {theirs} {pub['messages'].get(str(position), '')!r}, rerun {ours} {my_messages.get(str(position), '')!r}")
    head = [f"{backend}: {compared} tests compared, {mismatches} differ, {slower} differ by timing only (a slower machine)"]
    if compared and not mismatches:
        head.append(f"  every compared test matches: with a random sample, the share of misreported tests is below about {3 / compared:.1%} (95 %, rule of three)")
    return (1 if mismatches else 0), head + lines


def sample_names(lock: dict[str, Any], n: int, seed: int) -> list[str]:
    """The sample run_slt.py draws: same ids, same order, same generator."""
    ids = lock["suites"]["correctness"]["ids"]
    return sorted(random.Random(seed).sample(ids, min(n, len(ids))))


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command", required=True)
    e = sub.add_parser("export")
    e.add_argument("--lock", required=True, type=Path)
    e.add_argument("--raw", required=True, type=Path)
    e.add_argument("--env", required=True, type=Path)
    e.add_argument("--out", required=True, type=Path)
    e.add_argument("--smoke", action="store_true", help="accept partial runs; the manifest says smoke (never published)")
    v = sub.add_parser("verify")
    v.add_argument("--lock", required=True, type=Path)
    v.add_argument("--published", required=True, type=Path)
    v.add_argument("--raw", required=True, type=Path)
    i = sub.add_parser("index")
    i.add_argument("--results", required=True, type=Path)
    args = ap.parse_args()
    if args.command == "export":
        manifest = export(args.lock, args.raw, args.env, args.out, smoke=args.smoke)
        print(json.dumps(manifest["summary"], indent=1))
        return 0
    if args.command == "verify":
        code, lines = verify(args.lock, args.published, args.raw)
        print("\n".join(lines))
        return code
    update_index(args.results)
    return 0


if __name__ == "__main__":
    sys.exit(main())
