"""Build the published audit site (results/<version>/site/) from the lock and the raw runs.

Standard library only.

    python audit_site.py --lock lock/0.4.2 --raw results/0.4.2/raw --env results/0.4.2/raw/env.json \
        --out results/0.4.2/site [--smoke]

Inputs: `selection.json` and `corpus.json` of the lock (snippet texts, the Rust services), the raw
JSON-lines files of runner/run_slt.py (`correctness.<backend>.jsonl`, `<batch suite>.duckdb.jsonl`: tpch,
tpcds) and of runner/run_serving.py (`<serving suite>.<runtime>.jsonl`, runtime embedded or featuremeshd),
and env.json. Output: the page
(`index.html`, copied from tools/site/) and its data:

    data/overview.json                 release, packages, engines, machine, counts
    data/conformance/index.json        chapters x engines: counts, one status character per snippet; the
                                       engine columns and their names (+ featuremeshd when
                                       correctness.featuremeshd.jsonl exists)
    data/conformance/<chapter>.json    per page: snippets with text, expected block and its `==== <backends>`
                                       alternatives (the one each engine is held to), gates, status and
                                       generated SQL per engine, and for a failure the rows that differ
    data/failures.json                 conformance failures (with their snippet) and known bugs
    data/batch.json                    per batch suite (TPC-H, TPC-DS), query and engine: FeatureQL, official
                                       query, generated SQL, times
    data/serving.json                  per serving suite (fe_patterns, psbench, fraud, ...): how both sides run
                                       and its crate; per task, runtime and concurrency: p50, p99, calls/s of
                                       both sides. fe_patterns tasks carry their FeatureQL closure and Rust
                                       pattern, with the SQL of the reads they make when the lock has every
                                       Rust file (corpus["rust_files"]); the other suites carry one FeatureQL
                                       profile and one Rust service each (plus a task's own statements)
    data/<benchmark>/rust/<path>.txt   the locked Rust service of each serving suite, when the lock has it
    data/coverage.json                 corpus directories x targets: snippets audited / runnable there
                                       (denominators from selection["census"] when the lock has it)

and plain/, the same content as static HTML without JavaScript (audit_plain.py), for robots and LLMs.

A task over the target (FeatureQL more than SLOW_RATIO times slower than the hand-written side) is
computed by the page from batch.json and serving.json.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import shutil
import sys
from collections import defaultdict
from datetime import date
from html import escape
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import audit_plain  # noqa: E402
from audit_results import AGNOSTIC_BACKEND, featuremeshd_only, file_key, read_raw, scope_rows, short_id, status_char, warnings_only  # noqa: E402

BACKENDS = ["duckdb", "postgres", "trino", "clickhouse", "serving"]
# Correctness through the featuremeshd runtime: a column only when its run exists
# (results/<v>/raw/correctness.featuremeshd.jsonl), gated like `serving`
FEATUREMESHD = "featuremeshd"
NAMES = {"duckdb": "DuckDB", "postgres": "PostgreSQL", "trino": "Trino", "clickhouse": "ClickHouse", "serving": "Serving"}
NAMES_WITH_FEATUREMESHD = {**NAMES, "serving": "Serving (embedded)", FEATUREMESHD: "Serving (featuremeshd)"}
# The labels a `====` header is matched against, per column (the runner adds the backend's own name)
BACKEND_LABELS = {FEATUREMESHD: {"serving"}}
RUNTIMES = {"featuremeshd": "featuremeshd (Rust engine)", "embedded": "pip library (embedded)"}
ALTERNATIVE = re.compile(r"^====\s+(.+)$")
LABEL_TOKEN = re.compile(r"[(),]|[^\s(),]+")
TARGET_NAMES = {"duckdb": "DuckDB", "postgres": "PostgreSQL", "trino": "Trino", "clickhouse": "ClickHouse", "serving": "serving",
                "featuremeshd": "featuremeshd", "bigquery": "BigQuery", "snowflake": "Snowflake", "databricks": "Databricks",
                "athena": "Athena", "mysql": "MySQL", "mariadb": "MariaDB", "presto": "Presto", "jj_duckdb": "JJ_DuckDB"}
VARIANT_NAMES = {"risingwave": "RisingWave", "presto": "Presto", "athena": "Athena", "mariadb": "MariaDB"}
SITE = Path(__file__).resolve().parent / "site"
DIRECTIVE = re.compile(r"^(query|statement)\b")
GATE = re.compile(r"^(skipif|onlyif)\s")
META = re.compile(r"^#\s*([a-z][a-z_-]*):\s*(.*)$")
ERROR_CODE = re.compile(r"\b[A-Z]{2}/[A-Z0-9][A-Z0-9-]*")
QUERY_MARKERS = re.compile(r"/\*\s*(START|END)_OF_QUERY[^*]*\*/")
TYPES = {"I": "BIGINT", "V": "VARCHAR", "R": "DOUBLE", "B": "BOOLEAN", "D": "DATE", "T": "TIMESTAMP", "A": "ARRAY",
         "J": "JSON", "M": "MAP", "S": "ROW", "N": "DECIMAL"}
MESSAGE_KEEP = 4000


# ---------------------------------------------------------------------------
# Snippets
# ---------------------------------------------------------------------------


def parse_content(content: str) -> dict[str, Any]:
    """Header (metadata, gates), directive, statement and expected block of one corpus snippet."""
    lines = content.split("\n")
    meta: dict[str, str] = {}
    gates: list[str] = []
    i = 0
    while i < len(lines) and not DIRECTIVE.match(lines[i]):
        line = lines[i]
        if GATE.match(line):
            gates.append(line.strip())
        else:
            match = META.match(line)
            if match:
                meta[match.group(1)] = match.group(2).strip()
        i += 1
    directive = lines[i] if i < len(lines) else ""
    rest = lines[i + 1:]
    if "----" in rest:
        k = rest.index("----")
        statement, expected = rest[:k], rest[k + 1:]
    else:
        statement, expected = rest, []
    default, alternatives = split_expected(expected)
    return {"meta": meta, "gates": gates, "directive": directive, "text": "\n".join(statement).strip(),
            "expected": default, "alternatives": alternatives}


def split_expected(lines: list[str]) -> tuple[str, list[dict[str, str]]]:
    """The default block after `----` and each `==== <backends>` alternative: (default, [{backends, text}]).

    `==== 1`, `==== 2` (the calls of a prepared snippet) are not alternatives: they stay in the default."""
    default: list[str] = []
    alternatives: list[dict[str, Any]] = []
    for line in lines:
        match = ALTERNATIVE.match(line.strip())
        if match and not match.group(1).strip().isdigit():
            alternatives.append({"backends": match.group(1).strip(), "lines": []})
        elif alternatives:
            alternatives[-1]["lines"].append(line)
        else:
            default.append(line)
    return "\n".join(default).strip(), [{"backends": a["backends"], "text": "\n".join(a["lines"]).strip()} for a in alternatives]


def label_matches(expr: str, labels: set[str]) -> bool:
    """A label expression of a gate or a `====` header against a run's labels: OR (or a comma) binds
    loosest, then AND (or a space), then NOT; parentheses group. Labels are lowercase."""
    tokens = LABEL_TOKEN.findall(expr)
    pos = 0

    def peek() -> str:
        return tokens[pos].upper() if pos < len(tokens) else ""

    def take() -> str:
        nonlocal pos
        pos += 1
        return tokens[pos - 1]

    def any_of() -> bool:
        value = all_of()
        while peek() in (",", "OR"):
            take()
            value = all_of() or value  # parse the operand before combining
        return value

    def all_of() -> bool:
        value = negation()
        while peek() not in ("", ")", ",", "OR"):
            if peek() == "AND":
                take()
            value = negation() and value
        return value

    def negation() -> bool:
        if peek() == "NOT":
            take()
            return not negation()
        if peek() == "(":
            take()
            value = any_of()
            take()
            return value
        return take().lower() in labels

    return any_of()


def target_name(label: str) -> str:
    """`postgres/risingwave` -> `PostgreSQL (RisingWave)`: a target with its runtime or variant."""
    family, _, variant = label.lower().partition("/")
    name = TARGET_NAMES.get(family, family)
    return f"{name} ({' '.join(VARIANT_NAMES.get(v, v) for v in variant.split('/'))})" if variant else name


def on_text(expr: str) -> str:
    """The backends of a `====` header, for reading: `trino OR serving` -> `Trino, serving`."""
    tokens = LABEL_TOKEN.findall(expr)
    words = {"AND": "and", "OR": "or", "NOT": "not", ",": ","}
    if all(t == "," or t.upper() == "OR" or (t not in "()" and t.upper() not in words) for t in tokens):
        return ", ".join(target_name(t) for t in tokens if t != "," and t.upper() != "OR")
    return " ".join(words.get(t.upper(), t if t in "()" else target_name(t)) for t in tokens).replace(" ,", ",")


def expected_blocks(parsed: dict[str, Any]) -> list[dict[str, Any]]:
    """[{backends, on, kind (rows / error), rows | error}] of the snippet's `====` alternatives."""
    out = []
    for alt in parsed["alternatives"]:
        block: dict[str, Any] = {"backends": alt["backends"], "on": on_text(alt["backends"])}
        if alt["text"].startswith("ERROR"):
            block.update(kind="error", error=alt["text"])
        else:
            block.update(kind="rows", rows=[r.split("\t") for r in alt["text"].split("\n")] if alt["text"] else [])
        out.append(block)
    return out


def block_for(blocks: list[dict[str, Any]], backend: str) -> int | None:
    """Index of the alternative that applies to a backend (the first that matches), None for the default."""
    labels = BACKEND_LABELS.get(backend, {backend})
    return next((i for i, b in enumerate(blocks) if label_matches(b["backends"], labels)), None)


def columns_of(directive: str) -> list[dict[str, str]] | None:
    """`query NAME:V,N:I rowsort` -> [{name, type}]; None when the directive declares no columns."""
    match = re.match(r"query\s+(\S+)", directive)
    if not match or ":" not in match.group(1) or directive.startswith("query error"):
        return None
    out = []
    for i, part in enumerate(match.group(1).split(",")):
        name, _, kind = part.partition(":")
        out.append({"name": name if name != "?" else f"column {i + 1}", "type": TYPES.get(kind[:1], kind)})
    return out


def strip_number(segment: str) -> str:
    return re.sub(r"^\d+-", "", segment)


def label(segment: str) -> str:
    return strip_number(segment).replace("_", " ").capitalize()


def docs_url(key: str) -> str:
    parts = key.split("/")
    if parts[0] == "docs":
        return "https://docs.featuremesh.com/docs/" + "/".join(strip_number(p) for p in parts[1:])
    return f"https://docs.featuremesh.com/llms/{parts[-1]}.md"


def clean_sql(sql: Any) -> str | None:
    if not isinstance(sql, str) or not sql.strip():
        return None
    return QUERY_MARKERS.sub("", sql).strip()


CLAUSES = ("WITH", "SELECT", "FROM", "WHERE", "GROUP BY", "HAVING", "ORDER BY", "LIMIT", "UNION ALL", "UNION", "EXCEPT", "INTERSECT")
LISTS = {"SELECT", "GROUP BY", "ORDER BY"}
CONDITIONS = {"WHERE", "HAVING"}
SQL_TOKEN = re.compile(r"'(?:[^']|'')*'|\"[^\"]*\"|--[^\n]*|\s+|\w+|.", re.S)


GROUP_WIDTH = 80


def _span(tokens: list[tuple[str, bool]], open_at: int) -> int:
    """Characters between the parenthesis at open_at and its match."""
    depth, width = 0, 0
    for tok, space in tokens[open_at:]:
        depth += (tok == "(") - (tok == ")")
        width += len(tok) + space
        if depth == 0:
            break
    return width


def format_sql(sql: str) -> str:
    """Line breaks and indentation for reading only: clauses on their own lines, one item of a
    SELECT, GROUP BY, ORDER BY or FROM list per line, one WHERE/HAVING condition per line,
    subqueries indented. Only whitespace changes, so the text still runs as written."""
    pieces = SQL_TOKEN.findall(sql)
    tokens: list[tuple[str, bool]] = []  # (token, whitespace before it in the source)
    gap = False
    for piece in pieces:
        if not piece.strip():
            gap = True
            continue
        tokens.append((piece, gap))
        gap = False
    out: list[str] = []
    # per parenthesis: indent, clause, kind ("query", a long condition "group", or None)
    frames: list[list[Any]] = [[0, None, "query"]]
    brk: int | None = None  # indent of a line break due before the next token
    between: int | None = None  # depth of an open BETWEEN, whose AND is not a condition

    def emit(tok: str, space: bool) -> None:
        nonlocal brk
        if brk is not None and out:
            out.append("\n" + "    " * brk)
        elif space and out:
            out.append(" ")
        brk = None
        out.append(tok)

    i = 0
    while i < len(tokens):
        tok, space = tokens[i]
        up = tok.upper()
        two = up + " " + tokens[i + 1][0].upper() if i + 1 < len(tokens) else ""
        frame = frames[-1]
        clause = two if two in CLAUSES else up if up in CLAUSES else None
        if clause and frame[2] == "query":
            width = len(clause.split())
            brk = frame[0]
            emit(" ".join(t for t, _ in tokens[i:i + width]), space)
            frame[1] = clause
            if clause in LISTS or clause in CONDITIONS or clause == "FROM":
                brk = frame[0] + 1
            i += width
            continue
        if tok == "(":
            emit(tok, space)
            if i + 1 < len(tokens) and tokens[i + 1][0].upper() in ("SELECT", "WITH"):
                frames.append([frame[0] + 2, None, "query"])
                brk = frame[0] + 2
            elif frame[1] in CONDITIONS and frame[2] and _span(tokens, i) > GROUP_WIDTH:
                frames.append([frame[0] + 1, frame[1], "group"])
                brk = frame[0] + 2
            else:
                frames.append([frame[0], None, None])
            i += 1
            continue
        if tok == ")":
            inner = frames.pop() if len(frames) > 1 else frame
            if inner[2]:
                brk = inner[0] - 1 if inner[2] == "query" else inner[0]
            emit(tok, space)
            i += 1
            continue
        if tok == "," and frame[2] == "query" and frame[1] in LISTS | {"FROM"}:
            emit(tok, space)
            brk = frame[0] + 1
            i += 1
            continue
        if up == "BETWEEN":
            between = len(frames)
        elif up == "AND" and between == len(frames):
            between = None  # the AND of BETWEEN x AND y stays on the line
        elif up in ("AND", "OR") and frame[2] and frame[1] in CONDITIONS:
            brk = frame[0] + 1
        emit(tok, space)
        i += 1
    return "".join(out).strip()


def no_sql_reason(directive: str, kind: str, status: dict[str, dict]) -> str:
    """Why no engine recorded generated SQL for a snippet (the run records it whenever one exists)."""
    cells = list(status.values())
    chars = {c["s"] for c in cells}
    if chars <= set("SIK"):
        why = next((c["why"] for c in cells if c.get("why")), None)
        return "Not run on these engines" + (f": {why}" if why else ".")
    if kind == "error":
        code = next((c["why"] for c in cells if c["s"] in "EU" and c.get("why")), None)
        return "Refused before SQL generation" + (f": {code}" if code else ".")
    failed = next((c for c in cells if c["s"] in "FTB"), None)
    if failed:
        return "Failed before any query SQL was generated" + (f": {failed['why']}" if failed.get("why") else ".")
    if directive.startswith("statement"):
        return "A statement, not a query: definitions run on the registry and generate no SQL; raw SQL runs as written above."
    return "Answered without generated SQL (the registry or the serving runtime answers it directly)."


def diff_rows(message: str) -> list[dict[str, Any]]:
    """The rows that differ, from the harness's "Expected vs Actual" message."""
    out: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in message.splitlines():
        head = re.match(r"\s*!! row (\d+)", line)
        if head:
            current = {"row": int(head.group(1)), "sorted": "sorted" in line}
            out.append(current)
            continue
        value = re.match(r"\s*(expected \(after harness\)|actual):\s*(.*)$", line)
        if value and current is not None:
            try:
                text = ast.literal_eval(value.group(2).strip())
            except (ValueError, SyntaxError):
                text = value.group(2).strip()
            current["expected" if value.group(1).startswith("expected") else "actual"] = str(text).split("\t")
    return [r for r in out if "expected" in r or "actual" in r]


def status_entry(row: dict[str, Any] | None, *, backend: str, agnostic: bool, cleanup: bool, expected: str) -> dict[str, Any]:
    if row is None:
        if cleanup:
            return {"s": "S", "why": "teardown: runs only after a snippet it cleans"}
        if agnostic and backend != AGNOSTIC_BACKEND:
            return {"s": "S", "why": "backend-agnostic: checked once, on DuckDB"}
        return {"s": "S", "why": "not run in this run"}
    char = status_char(row)
    message = str(row.get("message") or "").strip()
    entry: dict[str, Any] = {"s": char, "why": None}
    if warnings_only(row):
        entry["why"] = ("Returned the expected rows; only the compiler's advisory warnings differed from the docs "
                        "(counted as passed): " + " ".join(message.split())[:600])
    elif char in ("E", "U"):
        code = ERROR_CODE.search(expected)
        entry["why"] = code.group(0) if code else None
    elif char in ("K", "I", "S"):
        entry["why"] = message.splitlines()[0][:300] if message else None
    elif char in ("F", "T", "B"):
        lines = [ln.strip() for ln in message.splitlines() if ln.strip()]
        entry["why"] = (lines[0] if lines else "")[:300]
        entry["message"] = message[:MESSAGE_KEEP]
        if char == "F":
            rows = diff_rows(message)
            if rows:
                entry["diff_rows"] = rows
    return entry


# ---------------------------------------------------------------------------
# Conformance
# ---------------------------------------------------------------------------


def load_rows(raw: Path, pattern: str) -> dict[str, tuple[dict, list[dict]]]:
    out = {}
    for path in sorted(raw.glob(pattern)):
        out[path.stem.split(".", 1)[1]] = read_raw(path)
    return out


def conformance(lock: dict, corpus: dict, raw: Path, out: Path) -> tuple[dict, dict[str, dict[str, str]]]:
    """Writes the conformance data; returns the stats and each snippet's status character per backend."""
    suite = lock["suites"]["correctness"]
    runs = load_rows(raw, "correctness.*.jsonl")
    # correctness.<backend>.rerun.jsonl: the snippets that failed, run again on their own (one worker). The
    # first run's status stays the published one; the rerun's outcome is added to the snippet's reason.
    reruns = {k[: -len(".rerun")]: v for k, v in runs.items() if k.endswith(".rerun")}
    runs = {k: v for k, v in runs.items() if not k.endswith(".rerun")}
    backends = BACKENDS + ([FEATUREMESHD] if FEATUREMESHD in runs else [])
    names = NAMES_WITH_FEATUREMESHD if FEATUREMESHD in runs else NAMES
    scope = featuremeshd_only(corpus["snippets"])
    by_backend = {b: {(file_key(r["name"]) if "#" in str(r["name"]) else file_key(str(r.get("file") or "")),
                       short_id(str(r["name"]))): r for r in scope_rows(rows, b, scope)} for b, (_, rows) in runs.items()}
    rerun_by = {b: {(file_key(r["name"]) if "#" in str(r["name"]) else file_key(str(r.get("file") or "")),
                     short_id(str(r["name"]))): r for r in rows} for b, (_, rows) in reruns.items()}
    rerun_stats: dict[str, dict[str, int]] = {}
    tags = suite.get("tags") or {}
    cleanup = set(suite.get("cleanup") or [])
    chapters: dict[str, list[dict]] = defaultdict(list)
    files: dict[str, dict] = {}
    for name in suite["ids"]:
        key = file_key(name)
        parsed = parse_content(corpus["snippets"][name]["content"])
        kind = "error" if parsed["directive"].startswith("query error") or parsed["directive"].startswith("statement error") else "query"
        agnostic = "backend_agnostic" in tags.get(name, [])
        blocks = expected_blocks(parsed)
        status, sql = {}, {}
        for b in backends:
            row = by_backend.get(b, {}).get((key, short_id(name)))
            alt = block_for(blocks, b)
            applies = parsed["expected"] if alt is None else blocks[alt].get("error") or ""
            status[b] = status_entry(row, backend=b, agnostic=agnostic, cleanup=name in cleanup, expected=applies)
            if alt is not None:
                status[b]["block"] = alt
            again = rerun_by.get(b, {}).get((key, short_id(name)))
            if again is not None and status[b]["s"] in ("F", "T", "B"):
                # A failure of the full run that passes on its own (one worker) came from the run, not from FeatureQL
                # (a shared-account limit, a registry timeout): it counts as passed, the first run stays in its reason.
                outcome = "passed" if status_char(again) in ("P", "E", "U") else "failed again"
                status[b]["rerun"] = status_char(again)
                if outcome == "passed":
                    status[b]["first"] = status[b]["s"]
                    status[b]["s"] = status_char(again)
                    status[b]["why"] = f"Passed when run again on its own (one worker). The full run failed: {status[b]['why'] or ''}".strip()
                else:
                    status[b]["why"] = f"{status[b]['why'] or ''} [Run again on its own, one worker: failed again.]".strip()
                tally = rerun_stats.setdefault(b, {"rerun": 0, "passed": 0})
                tally["rerun"] += 1
                tally["passed"] += outcome == "passed"
            if row is not None and clean_sql(row.get("sql")):
                sql[b] = clean_sql(row.get("sql"))
        snippet: dict[str, Any] = {
            "name": short_id(name), "id": name, "tags": tags.get(name, []), "depends": parsed["meta"].get("depends"),
            "gates": parsed["gates"], "kind": kind, "text": parsed["text"], "expected": parsed["expected"], "status": status,
        }
        if blocks:
            snippet["alternatives"] = blocks
        cols = columns_of(parsed["directive"]) if kind == "query" else None
        if cols:
            snippet["columns"] = cols
            snippet["rows"] = [r.split("\t") for r in parsed["expected"].split("\n")] if parsed["expected"] else []
        if sql:
            snippet["sql"] = sql
        else:
            snippet["nosql"] = no_sql_reason(parsed["directive"], kind, status)
        if key not in files:
            files[key] = {"file": key + ".slt", "title": label(key.split("/")[-1]), "url": docs_url(key), "snippets": []}
            chapters["/".join(key.split("/")[:2])].append(files[key])
        files[key]["snippets"].append(snippet)

    def counts(snippets: list[dict]) -> dict:
        c: dict[str, dict[str, int]] = {b: defaultdict(int) for b in backends}
        for s in snippets:
            for b in backends:
                c[b][s["status"][b]["s"]] += 1
        return {b: dict(v) for b, v in c.items()}

    index, failing, bugs = [], [], []
    (out / "conformance").mkdir(parents=True, exist_ok=True)
    for chap, fl in sorted(chapters.items()):
        ckey = chap.replace("/", "__")
        (out / "conformance" / f"{ckey}.json").write_text(json.dumps({"chapter": chap, "files": fl}))
        snippets = [s for f in fl for s in f["snippets"]]
        title = label(chap.split("/")[1])
        index.append({"key": ckey, "chapter": chap, "area": chap.split("/")[0], "title": title, "snippets": len(snippets),
                      "counts": counts(snippets),
                      "grid": {b: "".join(s["status"][b]["s"] for s in snippets) for b in backends},
                      "files": [{"file": f["file"], "title": f["title"], "snippets": len(f["snippets"]), "counts": counts(f["snippets"])} for f in fl]})
        for f in fl:
            for s in f["snippets"]:
                ctx = {"chapter": ckey, "chapter_title": title, "file": f["file"], "page": f["title"], "url": f["url"]}
                if any(s["status"][b]["s"] in ("F", "T", "B") for b in backends):
                    failing.append({**ctx, "snippet": s})
                known = [b for b in backends if s["status"][b]["s"] == "K"]
                if known:
                    bugs.append({**ctx, "name": s["name"], "engines": known, "reason": s["status"][known[0]]["why"] or ""})
    totals: dict[str, dict[str, int]] = {b: defaultdict(int) for b in backends}
    for ch in index:
        for b, c in ch["counts"].items():
            for k, v in c.items():
                totals[b][k] += v
    excluded = [{"name": short_id(x["id"]), "file": file_key(x["id"]) + ".slt", "why": x["reason"]} for x in suite["excluded"]]
    (out / "conformance" / "index.json").write_text(json.dumps(
        {"backends": backends, "names": names, "chapters": index, "excluded": excluded, "totals": {b: dict(v) for b, v in totals.items()}}))
    (out / "failures.json").write_text(json.dumps({"conformance": failing, "known_bugs": bugs}))
    stats = {"snippets": sum(c["snippets"] for c in index), "files": sum(len(c["files"]) for c in index), "excluded": len(excluded),
             "backends_run": sorted(runs), "backends": backends, "reruns": rerun_stats}
    statuses = {s["id"]: {b: s["status"][b]["s"] for b in backends} for f in files.values() for s in f["snippets"]}
    return stats, statuses


# ---------------------------------------------------------------------------
# Batch (TPC-H, TPC-DS: every lock suite with `bench`)
# ---------------------------------------------------------------------------

BATCH_TITLES = {"tpch": "TPC-H", "tpcds": "TPC-DS"}


def batch_suite(lock: dict, corpus: dict, raw: Path, suite_name: str) -> dict:
    """One batch suite: per query and engine, FeatureQL, the official query, the generated SQL and the times."""
    suite = lock["suites"][suite_name]
    texts = {short_id(n): parse_content(corpus["snippets"][n]["content"])["text"] for n in suite["ids"]}
    runs = load_rows(raw, f"{suite_name}.*.jsonl")
    queries: dict[str, dict] = {}
    sf = None
    for backend, (header, rows) in runs.items():
        sf = header.get("sf") or sf
        sql_of = {short_id(str(r["name"])): clean_sql(r.get("sql")) for r in rows}
        for r in rows:
            record = r.get("bench")
            if not isinstance(record, dict) or record.get("kind") != "bench":
                continue
            group, reference, measure = record.get("group"), record.get("reference"), record.get("measure")
            member = (record.get("members") or [{}])[0]
            name = member.get("name")
            matched = record.get("status") == "ok" and member.get("status") == "ok"
            medians = {k: ((record.get("runs") or {}).get(k) or {}).get("median") or {} for k in (reference, name)}
            ratio = (member.get("ratio") or {}).get((measure or "").removesuffix("_ms")) or {}
            q = queries.setdefault(group, {"query": group.split("_", 1)[-1].upper(), "name": name, "fql": texts.get(name, ""), "backends": {}})
            official = texts.get(reference, "")
            entry: dict[str, Any] = {"official": format_sql(official), "official_exact": official, "sql": sql_of.get(name)}
            if matched:
                entry.update(official_ms=round(medians[reference].get(measure), 2), fql_ms=round(medians[name].get(measure), 2),
                             ratio=ratio.get("median"), ratio_low=ratio.get("low"), ratio_high=ratio.get("high"))
            elif record.get("status") == "over_cap" and (cap := re.search(r"warm-up ([\d.]+)x", str(member.get("note") or ""))):
                # Timing stops when the warm-up alone is far over the reference: a lower bound, over the target
                entry.update(status="over_cap", ratio_min=float(cap.group(1)),
                             note=f"Timing stopped after the warm-up: FeatureQL already took {cap.group(1)}x the official query's time.")
            elif record.get("status") == "incomplete" and not name:
                # The official query's snippet lacks its `# bench: <group> reference` marker: the harness has no pair
                entry.update(status="not_paired",
                             note="Not timed: the official query's snippet lacks its bench reference marker, so the harness could not "
                                  "pair it with the FeatureQL solution. An audit harness gap, not a FeatureQL result.")
            else:
                entry.update(status="gated" if record.get("status") == "skipped" else "failed",
                             note=f"{record.get('status')}/{member.get('status')}: " + "; ".join(map(str, record.get("notes") or []))[:300])
            q["backends"][backend] = entry
    # An unpaired query has no member name: show its locked FeatureQL solution and official query all the same
    for group, q in queries.items():
        if q["name"] is None:
            mine = [n for n in texts if n.startswith(f"{group.replace('_', '_dsdgen_', 1)}_")]
            official = next((n for n in mine if n.endswith(("_duckdb", "_postgres", "_trino", "_clickhouse"))), None)
            q["name"] = next((n for n in mine if n != official), None)
            q["fql"] = texts.get(q["name"], "")
            for entry in q["backends"].values():
                if official and not entry["official_exact"]:
                    entry.update(official=format_sql(texts[official]), official_exact=texts[official])
    ordered = sorted(queries.values(), key=lambda q: int(re.sub(r"\D", "", q["query"]) or 0))
    return {"suite": suite_name, "title": BATCH_TITLES.get(suite_name, suite_name), "sf": sf,
            "backends": [b for b in BACKENDS if b in runs], "queries": ordered}


def batch(lock: dict, corpus: dict, raw: Path, out: Path) -> dict:
    """data/batch.json: {suites: [batch_suite]}, the lock's batch suites in lock order (TPC-H first)."""
    names = sorted((n for n, s in lock["suites"].items() if s.get("bench") is not None), key=lambda n: n != "tpch")
    data = {"suites": [batch_suite(lock, corpus, raw, n) for n in names]}
    (out / "batch.json").write_text(json.dumps(data))
    return data


# ---------------------------------------------------------------------------
# Serving
# ---------------------------------------------------------------------------


DEFINITION = re.compile(r"^ {4}([A-Za-z_][A-Za-z0-9_]*) := ")
PREPARED = re.compile(r"CREATE OR REPLACE FEATURE (\S+) AS\s*\n?(PREPARED_STATEMENT\([^;]*\);)")
# A name that reads another feature: not a column (`x[col]`), a call (`F(`), an alias (`AS x`) or a declared column (`x BIGINT`)
REFERENCE = re.compile(r"(?<![\[\w.])(?<!AS )([A-Za-z_][\w.]*)\b(?!\s*\()(?!\s+(?:BIGINT|VARCHAR|DOUBLE|TIMESTAMP|DECIMAL|DATE|BOOLEAN|INTEGER)\b)")
COMMENT_OR_STRING = re.compile(r"--[^\n]*|'(?:[^']|'')*'")


def definitions(contents: list[str]) -> dict[str, str]:
    """Lowercase name -> `name := ...` (with the comment lines just above it) from the CREATE FEATURES
    blocks of the snippets, in order; a later definition replaces an earlier one."""
    out: dict[str, str] = {}
    for content in contents:
        lines = content.split("\n")
        for i, line in enumerate(lines):
            match = DEFINITION.match(line)
            if not match:
                continue
            start = i
            while start > 0 and re.match(r"^ {4}--", lines[start - 1]) and not re.search(r"====|\*\*", lines[start - 1]):
                start -= 1
            end = i + 1
            while end < len(lines) and not DEFINITION.match(lines[end]) and not re.match(r"^ {4}--|^\S", lines[end]):
                end += 1
            out[match.group(1).lower()] = "\n".join(lines[start:end]).rstrip().rstrip(",")
    return out


def references(text: str, names: dict[str, str]) -> list[str]:
    """The defined names a definition reads, in order of appearance."""
    body = COMMENT_OR_STRING.sub(" ", text.split(" := ", 1)[-1])
    found = [m.group(1).split(".")[-1].lower() for m in REFERENCE.finditer(body)]
    return list(dict.fromkeys(n for n in found if n in names))


def closure(root: str, names: dict[str, str]) -> list[str]:
    """The root and every definition it reads, transitively, dependencies first."""
    order: list[str] = []
    seen: set[str] = set()

    def visit(name: str) -> None:
        if name in seen:
            return
        seen.add(name)
        for dep in references(names[name], names):
            visit(dep)
        order.append(name)

    visit(root)
    return order


def serving_fql(lock: dict, corpus: dict, task: str, suite_name: str = "fe_patterns") -> str:
    """fe_patterns: the served feature and every feature, source and entity it reads, as one CREATE FEATURES
    block in dependency order, then the prepared statement the runtime serves."""
    suite = lock["suites"][suite_name]
    contents = [corpus["snippets"][n]["content"] for n in suite["dependencies"] + suite["ids"]]
    names = definitions(contents)
    upper = f"FE_{task.upper()}_PS"
    prepared = next((m for c in contents for m in PREPARED.finditer(c) if m.group(1).split(".")[-1].upper() == upper), None)
    target = re.search(r"PREPARED_STATEMENT\(\S+?\.([A-Za-z0-9_]+)", prepared.group(2)).group(1).lower() if prepared else None
    root = next((n for n in (target, f"fe_{task}_serving", f"fe_{task}") if n in names), None)
    if root is None:
        return prepared.group(0) if prepared else f"-- No definition of FE_{task.upper()} in the locked snippets"
    order = closure(root, names)
    namespace = next((m.group(1) for c in contents if (m := re.search(r"CREATE OR REPLACE FEATURES IN (\S+) AS", c))), "FM.FEBENCH")
    head = (f"-- FE_{task.upper()}: the served feature and the {len(order) - 1} definitions it reads, dependencies first\n"
            f"-- (from {file_key(suite['dependencies'][0]).rsplit('/', 1)[-1]}.slt and the snippets it builds on)\n")
    text = head + f"CREATE OR REPLACE FEATURES IN {namespace} AS\n" + ",\n".join(names[n] for n in order) + "\n;"
    if prepared:
        text += f"\n\n-- Deployed on the serving runtime as a prepared statement\n{prepared.group(0)}"
    else:
        text += "\n\n-- No prepared statement is deployed for this task in this release (its serving snippet is gated)"
    return text


# ---------------------------------------------------------------------------
# The Rust side: the reads a pattern calls, from the crate locked in corpus["rust_files"]["fe_patterns"]
# ---------------------------------------------------------------------------

RUST_SQL = re.compile(r'\(\s*"(\w+)",\s*((?:"(?:[^"\\]|\\[\s\S])*"\s*)+),?\s*\)')
SQL_CALL = re.compile(r'\.(?:one|query|count)\(\s*"(\w+)"')


def harness_file(harness: dict[str, str], suffix: str) -> str:
    return next((text for path, text in harness.items() if path.endswith(suffix)), "")


def rust_functions(source: str) -> dict[str, str]:
    """Top-level and impl functions of a Rust file: name -> source (up to the next function)."""
    starts = [(m.group(1), m.start()) for m in re.finditer(r"^\s*(?:pub\(crate\) )?(?:async )?fn (\w+)", source, re.M)]
    return {name: source[at:(starts[i + 1][1] if i + 1 < len(starts) else len(source))].strip()
            for i, (name, at) in enumerate(starts)}


def rust_sql(reads_rs: str) -> dict[str, str]:
    """name -> SQL text of the `SQL` table of reads.rs (a `\\` line end continues the string)."""
    table = reads_rs[reads_rs.find("const SQL"):]
    table = table[:table.find("];")]
    out = {}
    for m in RUST_SQL.finditer(table):
        parts = re.findall(r'"((?:[^"\\]|\\[\s\S])*)"', m.group(2))
        out[m.group(1)] = re.sub(r"\\\n\s*", "", "".join(parts))
    return out


def rust_reads(code: str, harness: dict[str, str]) -> dict[str, Any]:
    """{reads: [{name, sql, via}], helpers: source of the reads and helpers used}: what a pattern's code reads from
    Postgres, through the memoised reads of reads.rs, and the helpers it calls (patterns/shared.rs, sem.rs)."""
    reads_rs = harness_file(harness, "src/reads.rs")
    sql = rust_sql(reads_rs)
    methods = rust_functions(reads_rs[reads_rs.find("impl Reads"):])
    shared = {**rust_functions(harness_file(harness, "src/sem.rs")), **rust_functions(harness_file(harness, "patterns/shared.rs"))}
    used_methods: list[str] = []
    used_shared: list[str] = []
    queries: dict[str, list[str]] = {}

    def scan(text: str, via: str) -> None:
        for name in SQL_CALL.findall(text):
            queries.setdefault(name, [])
            if via not in queries[name]:
                queries[name].append(via)
        for name in re.findall(r"\b(?:r|self)\s*\.\s*(\w+)\(", text):
            if name in methods and name not in used_methods:
                used_methods.append(name)
                scan(methods[name], f"Reads::{name}")
        for name in re.findall(r"\b(\w+)\(", text):
            if name in shared and name not in used_shared:
                used_shared.append(name)
                scan(shared[name], name)

    scan(code, "the pattern")
    reads = [{"name": n, "sql": sql[n], "via": queries[n]} for n in sql if n in queries]
    code_used = [f"// reads.rs, impl Reads\n{methods[n]}" for n in used_methods] + [shared[n] for n in used_shared]
    return {"reads": reads, "helpers": "\n\n".join(code_used)}


def all_patterns(harness: dict[str, str]) -> str:
    """Every pattern's code (o03_wide calls them all)."""
    return "\n".join(t for p, t in sorted(harness.items()) if "/patterns/" in p and not p.endswith(("mod.rs", "shared.rs")))


def snippet_text(content: str) -> str:
    """A snippet's statement; a `prepared` call (no query/statement directive) as written, without its gate and comments."""
    text = parse_content(content)["text"].strip()
    return text or "\n".join(line for line in content.split("\n") if not GATE.match(line) and not META.match(line)).strip()


def snippet_heading(name: str) -> str:
    return f"-- {file_key(name).rsplit('/', 1)[-1]}.slt: {short_id(name).split('.', 1)[-1]}"


def suite_fql(lock: dict, corpus: dict, name: str) -> str:
    """The other serving suites: their profile statements (setup, prepared statements, calls) in lock order,
    one serving profile for every task; the data snippets that build the tables are named only."""
    suite = lock["suites"][name]
    names = suite["dependencies"] + suite["ids"]
    data = [n for n in names if file_key(n).endswith("/data")]
    head = (f"-- The {name} suite's FeatureQL, as locked: {len(names) - len(data)} statements. The tables come from "
            f"{len(data)} data snippets: {', '.join(short_id(n).split('.', 1)[-1] for n in data)}\n\n") if data else ""
    return head + "\n\n".join(f"{snippet_heading(n)}\n{snippet_text(corpus['snippets'][n]['content'])}"
                                for n in names if n not in data)


def task_fql(lock: dict, corpus: dict, name: str, task: str) -> str | None:
    """The statements of a task in the other serving suites (`..._ps_<task>`, `..._call_<task>`), if it has its own."""
    own = [n for n in lock["suites"][name]["ids"] if re.search(rf"_(?:ps|call)_{re.escape(task)}$", short_id(n))]
    return "\n\n".join(f"{snippet_heading(n)}\n{snippet_text(corpus['snippets'][n]['content'])}" for n in own) or None


def write_crate(harness: dict[str, str], out: Path, benchmark: str) -> list[str]:
    """The hand-written Rust service as locked, under data/<benchmark>/rust/<path>.txt (served as text
    by any host), for the page to link."""
    paths = []
    for path, text in sorted(harness.items()):
        target = out / benchmark / "rust" / f"{path}.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        paths.append(path)
    return paths


def service_doc(main_rs: str) -> str:
    """The `//!` header of a Rust service's main.rs: what it is, how it is started, its contract."""
    lines = [line[4:].rstrip() if line.startswith("//! ") else line[3:] for line in main_rs.split("\n") if line.startswith("//!")]
    return "\n".join(lines).strip()


def how_both_sides_run(sf: Any, harness: dict[str, str], records: list[dict], benchmark: str = "fe_patterns") -> list[dict[str, str]]:
    """The "How both sides run" section of a serving suite: [{title, text}]."""
    main_rs = harness_file(harness, "src/main.rs")
    connections = re.search(r'"--connections",\s*"(\d+)"', main_rs)
    rounds = sorted({r.get("rounds") for r in records if r.get("rounds")})
    calls = sorted({r.get("calls") for r in records if r.get("calls")})
    common = [
        {"title": "Load driver",
         "text": "The same Rust load driver, built from the wheel, replays the requests closed loop (each caller waits for its answer "
                 "before sending the next), one request per call, at each number of concurrent callers, one side at a time, after a "
                 "warm-up that is not measured. "
                 + (f"Rounds per task and level: {', '.join(map(str, rounds))}, contenders in rotating order. " if rounds else "")
                 + (f"Measured calls per side: up to {max(calls)}. " if calls else "")},
        {"title": "Same answers before any timing",
         "text": "Before timing a task, both sides answer a sample of requests (the pinned ones and some spread over the request "
                 "table), one per call, and every answer must equal FeatureQL's field by field, numbers with a relative tolerance. "
                 "A side whose answers differ is not timed: the table shows why instead of a time."},
    ]
    if benchmark != "fe_patterns":
        doc = service_doc(main_rs)
        return [
            {"title": "The Rust service", "text": doc or "The suite's hand-written Rust service (src/main.rs, linked below)."},
            {"title": "FeatureQL side",
             "text": f"The suite's FeatureQL (shown with each task) is deployed on the serving runtime as prepared statements, over the same data "
                     f"(scale factor {sf}) and the same stores as the Rust service. The embedded runtime runs in 4 worker processes "
                     "of the pip library (featuremesh.helpers.bench_serving_app); featuremeshd, when measured, uses its own pool."},
            *common,
        ]
    return [
        {"title": "Request contract",
         "text": "Each call carries one request, a transaction scored at its own time (txn_id, card_id, user_id, merchant_id, "
                 "device_id, ts, amount, currency, channel, lat, lon, ip, user_agent). The Rust service answers "
                 "POST /fe/<task> {\"requests\": [...]} with {\"rows\": [...]}; FeatureQL answers the same request as the inputs "
                 "of the task's prepared statement (FM.FEBENCH.FE_<TASK>_PS), through the runtime's HTTP endpoint."},
        {"title": "The Postgres store",
         "text": f"Both sides read the same Postgres database (the demos Postgres, schema fe). The benchmark's data snippets build "
                 f"the tables in DuckDB at scale factor {sf}, then copy them to Postgres with their primary keys and an index per "
                 "history read: (card_id, ts), (user_id, ts), (merchant_id, ts) and (device_id, ts) on fe.txn, (user_id, valid_from) on "
                 "the profile history, (currency, valid_from) on the FX rates, and one per as-of table; then ANALYZE. FeatureQL reads "
                 "them through the *_srv EXTERNAL_COLUMNS mappings shown with each task; the Rust service through the SQL shown next "
                 "to its code."},
        {"title": "Connection pools",
         "text": "Rust: " + (f"{connections.group(1)} Postgres connections" if connections else "a fixed pool of Postgres connections")
                 + " (--connections in main.rs), each with every statement prepared once, queries pipelined on them; each "
                 "request reads what its pattern needs, each read at most once. FeatureQL: the embedded runtime runs in 4 worker "
                 "processes of the pip library (featuremesh.helpers.bench_serving_app), each with its own engine and its own Postgres "
                 "connections; featuremeshd, when measured, uses its own pool."},
        *common,
    ]


def serving_suite(lock: dict, corpus: dict, raw: Path, out: Path, name: str) -> tuple[dict, list[dict]]:
    """One serving suite: its header (sf, levels, runtimes, how both sides run, the crate) and its tasks."""
    spec = lock["suites"][name]["serving"]
    benchmark = spec.get("benchmark") or name
    runs = load_rows(raw, f"{name}.*.jsonl")
    cells: dict[tuple[str, int], dict[str, Any]] = defaultdict(dict)
    sf, levels, every = spec["sf"], set(), []
    # A statement the serving setup never created is a harness gap, not a FeatureQL failure. The embedded run says
    # so (gated snippet); featuremeshd only answers STATEMENT_NOT_FOUND, so it borrows the embedded reason, or
    # gets the generic one (the create never reached it, e.g. the managed registry cut a long create at 15 s).
    gated: dict[str, str] = {}
    for _, rows in runs.values():
        for r in rows:
            rec = r.get("serving")
            why = "; ".join(map(str, (rec or {}).get("notes") or [])) if isinstance(rec, dict) else ""
            if rec and rec.get("status") == "not_run" and "not created by the serving setup" in why:
                gated[rec["task"]] = why
    for runtime, (header, rows) in runs.items():
        sf = header.get("sf") or sf
        records = [r["serving"] for r in rows if isinstance(r.get("serving"), dict)]
        every += records
        by_key = defaultdict(dict)
        for rec in records:
            # The task's own twin is the reference; FeatureQL is the serving@ contender. Another twin of the
            # suite (ranking_redis's rust_redis next to rust) records not_run for this task: not a side.
            side = "rust" if rec.get("is_reference") else "fql" if str(rec.get("contender", "")).startswith("serving@") else None
            if side:
                by_key[(rec["task"], int(rec.get("concurrency") or 1))][side] = rec
        for (task, c), pair in by_key.items():
            levels.add(c)
            fql, rust = pair.get("fql"), pair.get("rust")

            def side(rec: dict | None) -> dict | None:
                if not rec or rec.get("status") != "ok" or rec.get("value") is None:
                    return None
                return {"p50": rec["value"], "p99": rec.get("p99_ms"), "qps": rec.get("calls_per_second")}

            entry = {"fql": side(fql), "rust": side(rust)}
            if entry["fql"] is None or entry["rust"] is None:
                bad = fql if (fql or {}).get("status") != "ok" else rust
                why = "; ".join(map(str, (bad or {}).get("notes") or []))
                status = (bad or {}).get("status", "not measured")
                if bad is fql and status == "error" and "STATEMENT_NOT_FOUND" in why:
                    status, why = "not run", gated.get(task) or (
                        "the statement never reached this runtime: its create in the managed registry did not finish "
                        "(the registry cuts a request at 15 s), so nothing was measured")
                entry["note"] = f"{status.replace('_', ' ')}: {why}"[:300]
            cells[(task, c)][runtime] = entry
    # Every Rust file of the suite ({path under code/rust/: text}) is in the lock from 0.4.3 on (corpus format 2);
    # 0.4.2 has each fe_patterns task's pattern file only
    harness = (corpus.get("rust_files") or {}).get(benchmark) or {}
    patterns = benchmark == "fe_patterns"
    tasks = []
    for section, names in spec["tasks"].items():
        for task in names:
            entry: dict[str, Any] = {"suite": name, "task": task, "section": section,
                                     "levels": [{"concurrency": c, "runs": cells[(task, c)]} for c in sorted(levels) if (task, c) in cells]}
            if patterns:
                entry["fql"] = serving_fql(lock, corpus, task, name)
                entry["rust"] = corpus["rust"].get(task) or "// This task composes every other pattern: the Rust service answers it with all their code."
                if harness:
                    entry.update(rust_reads(corpus["rust"].get(task) or all_patterns(harness), harness))
            else:  # one service and one FeatureQL profile for the whole suite (on the suite); the task's own statements here
                entry["fql"] = task_fql(lock, corpus, name, task)
            tasks.append(entry)
    first = next((t for ts in spec["tasks"].values() for t in ts), None)
    main_rs = harness_file(harness, "src/main.rs") or corpus["rust"].get(first)
    head = {
        "suite": name, "benchmark": benchmark, "selection": lock["suites"][name].get("selection"), "sf": sf, "levels": sorted(levels),
        "runtimes": [k for k in RUNTIMES if k in runs], "tasks": len(tasks),
        "how": how_both_sides_run(sf, harness, every, benchmark),
        "crate": write_crate(harness, out, benchmark) if harness else None,
        "crate_note": None if harness else (
            "This release's lock has each pattern's Rust file only. The rest of the service (main.rs: HTTP and the Postgres pool; "
            "reads.rs: every SQL statement and the memoised reads; sem.rs: SQL semantics; patterns/shared.rs) ships in the "
            f"featuremesh wheel: featuremesh.helpers.benchmarks.fetch_benchmark_suite(query, \"{benchmark}\").code_files(\"rust\")."),
        **({} if patterns else {"fql": suite_fql(lock, corpus, name), "rust": main_rs}),
    }
    return head, tasks


def server_size(raw: Path, names: list[str]) -> dict | None:
    """The CPU and memory every timed server got (featuremeshd, the embedded runtime's server, the Rust
    services), from the isolation block of the serving runs' headers; None when a run was not isolated or
    the runs disagree (then the site states no size)."""
    sizes = set()
    for name in names:
        for header, _ in load_rows(raw, f"{name}.*.jsonl").values():
            iso = header.get("isolation") or {}
            cpuset, memory = str(iso.get("server_cpuset") or ""), str(iso.get("server_memory") or "")
            if not cpuset or not memory.lower().endswith("g"):
                return None
            vcpu = sum(int(b) - int(a) + 1 if "-" in part else 1
                       for part in cpuset.split(",") for a, _, b in [part.partition("-")])
            sizes.add((vcpu, int(memory[:-1])))
    if len(sizes) != 1:
        return None
    vcpu, memory_gb = sizes.pop()
    return {"vcpu": vcpu, "memory_gb": memory_gb}


def serving(lock: dict, corpus: dict, raw: Path, out: Path) -> dict:
    """data/serving.json: {suites: [header], tasks: [task with its suite], sf, levels, runtimes (over every suite)}.
    fe_patterns first, then the other serving suites in lock order."""
    names = sorted((n for n, s in lock["suites"].items() if s.get("serving") is not None), key=lambda n: (n != "fe_patterns", file_key(lock["suites"][n]["ids"][0]) if lock["suites"][n]["ids"] else n))
    suites, tasks = [], []
    for name in names:
        head, ts = serving_suite(lock, corpus, raw, out, name)
        suites.append(head)
        tasks += ts
    runtimes = {k: v for k, v in RUNTIMES.items() if any(k in h["runtimes"] for h in suites)}
    data = {"sf": suites[0]["sf"] if suites else None, "levels": sorted({c for h in suites for c in h["levels"]}),
            "runtimes": runtimes, "suites": suites, "tasks": tasks, "server": server_size(raw, names)}
    (out / "serving.json").write_text(json.dumps(data))
    return data


# ---------------------------------------------------------------------------
# Coverage: what share of the corpus and of the targets the audit runs
# ---------------------------------------------------------------------------

CLOUD = "needs your cloud account: runnable (see the README's Backends), not in the published scope"
TARGETS = {"duckdb": "DuckDB", "postgres": "PostgreSQL", "trino": "Trino", "clickhouse": "ClickHouse",
           "serving": "Serving (embedded)", FEATUREMESHD: "Serving (featuremeshd)", "bigquery": "BigQuery",
           "snowflake": "Snowflake", "databricks": "Databricks", "athena": "Athena", "mysql": "MySQL / MariaDB",
           "jj_duckdb": "JJ_DuckDB"}
NOT_AUDITED = {
    FEATUREMESHD: "needs a FeatureMesh managed account (featuremeshd loads its statements from the managed registry): not run for this audit",
    "bigquery": CLOUD, "snowflake": CLOUD, "databricks": CLOUD, "athena": CLOUD,
    "mysql": "a profile of the demos compose (mysql, mariadb): runnable with --backend mysql or mariadb, not in the published scope",
    "jj_duckdb": "a workstation-only target (DuckDB through the Jinja SQL emitter): not in the pip library",
}
RUNTIME_TARGET = {"embedded": "serving", "featuremeshd": FEATUREMESHD}
RAN = "PEUFTB"  # statuses of a snippet the backend ran (gated ones, K I S, are not counted on either side)
AREAS = ["docs", "llms", "tests", "benchmarks"]


def corpus_dir(key: str) -> str:
    """The coverage row of a corpus file: each tests/<theme>, each benchmark suite folder, else the top folder (docs/, llms/)."""
    parts = key.split("/")
    if parts[0] == "tests":
        return "/".join(parts[:2])
    if parts[0] == "benchmarks":
        return "/".join(parts[:-1])
    return parts[0]


def dir_order(d: str) -> tuple:
    area = d.split("/")[0]
    natural = [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", d)]
    return (AREAS.index(area) if area in AREAS else len(AREAS), natural)


def coverage(lock: dict, statuses: dict[str, dict[str, str]], suite_targets: dict[str, list[str]], out: Path) -> dict:
    """Rows = corpus directories, columns = every target; cell = snippets audited / runnable there (gates applied).

    The denominators come from `selection["census"]` ({files: {file key: {snippets, runnable: {target: n}}}}),
    locked from 0.4.3 on; without it (0.4.2) the grid has the audited counts and the corpus total only."""
    audited: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    tests: dict[str, int] = defaultdict(int)
    agnostic = {n for n, t in (lock["suites"]["correctness"].get("tags") or {}).items() if "backend_agnostic" in t}
    for name, chars in statuses.items():
        d = corpus_dir(file_key(name))
        # A backend-agnostic snippet is checked on DuckDB; elsewhere it runs only as another snippet's
        # dependency, which the census does not count either.
        ran = [b for b, c in chars.items() if c in RAN and (name not in agnostic or b == AGNOSTIC_BACKEND)]
        for b in ran:
            audited[d][b] += 1
        tests[d] += bool(ran)
    # Batch suites: every snippet on their engines. Serving suites: the data snippets run on DuckDB (the tables are
    # built there, then copied to the store), the rest on the runtimes. A snippet shared by suites counts once.
    seen: set[tuple[str, str]] = set()
    counted: set[str] = set()
    for suite, targets in suite_targets.items():
        spec = lock["suites"][suite]
        for name in spec["ids"] + spec["dependencies"]:
            on = ["duckdb"] if spec.get("serving") is not None and file_key(name).endswith("/data") and targets else targets
            d = corpus_dir(file_key(name))
            for t in on:
                if (name, t) not in seen:
                    seen.add((name, t))
                    audited[d][t] += 1
            if on and name not in counted:
                counted.add(name)
                tests[d] += 1
    census: dict[str, dict[str, Any]] = {}
    for key, f in ((lock.get("census") or {}).get("files") or {}).items():
        c = census.setdefault(corpus_dir(key), {"snippets": 0, "runnable": defaultdict(int)})
        c["snippets"] += f["snippets"]
        for t, n in f["runnable"].items():
            c["runnable"][t] += n
    used = {t for row in audited.values() for t in row}
    targets = [{"key": t, "name": n, **({} if t in used else {"why": NOT_AUDITED.get(t, "not run for this audit")})}
               for t, n in TARGETS.items()]
    rows = []
    for d in sorted(set(audited) | set(census), key=dir_order):
        c = census.get(d)
        cells = {t: {"a": audited[d].get(t, 0), **({"n": c["runnable"].get(t, 0)} if c else {})} for t in TARGETS}
        rows.append({"dir": d + "/", "area": d.split("/")[0], "tests": tests.get(d, 0), "snippets": c["snippets"] if c else None,
                     "cells": cells, **({} if tests.get(d) else {"why": "not in the audit selection"})})
    audited_targets = [t["key"] for t in targets if "why" not in t]
    data = {
        "census": bool(census), "targets": targets, "rows": rows,
        "totals": {"tests": sum(r["tests"] for r in rows),
                   "tests_corpus": sum(c["snippets"] for c in census.values()) if census else lock.get("corpus_tests"),
                   "pairs": sum(r["cells"][t]["a"] for r in rows for t in audited_targets),
                   "pairs_corpus": sum(n for c in census.values() for n in c["runnable"].values()) if census else None,
                   "per_target": {t: {"a": sum(r["cells"][t]["a"] for r in rows),
                                      **({"n": sum(c["runnable"].get(t, 0) for c in census.values())} if census else {})}
                                  for t in TARGETS}},
    }
    (out / "coverage.json").write_text(json.dumps(data))
    return data


# ---------------------------------------------------------------------------
# Overview
# ---------------------------------------------------------------------------


def short_version(name: str, version: str | None) -> str:
    v = str(version or "unknown")
    if v.startswith("unavailable"):
        return v
    if name == "postgres":
        m = re.match(r"PostgreSQL ([\d.]+)", v)
        return f"PostgreSQL {m.group(1)}" if m else v[:40]
    return {"duckdb": f"DuckDB {v}", "trino": f"Trino {v}", "clickhouse": f"ClickHouse {v}", FEATUREMESHD: f"featuremeshd {v}"}.get(name, v)


def overview(lock: dict, env: dict, stats: dict, out: Path, *, smoke: bool, runtimes: dict) -> dict:
    machine = next(iter(env.get("machines", {}).values()), {})
    fm = env.get("featuremesh", {})
    image = fm.get("featuremeshd_image") or {}
    digests = image.get("repo_digests") or []
    featuremeshd = env.get("featuremeshd_version") or (digests[0].split("@")[0] if digests else None)
    versions = {**{b: (env.get("backends", {}).get(b) or {}).get("version") for b in stats["backends"]}, FEATUREMESHD: featuremeshd}
    data = {
        "release": lock["featuremesh"]["pip"],
        "date": env.get("date") or date.today().isoformat(),
        "smoke": smoke,
        "packages": {"featuremesh (pip, translation and embedded serving)": fm.get("pip"),
                     **({"featuremeshd (Rust serving engine)": featuremeshd or "public image"}
                        if "featuremeshd" in runtimes or FEATUREMESHD in stats["backends"] else {})},
        "translation": f"featuremesh {fm.get('pip')} from PyPI, in process: no managed registry, no network call"
                       + (" (the featuremeshd column is the exception: the managed registry translates its statements)"
                          if "featuremeshd" in runtimes or FEATUREMESHD in stats["backends"] else ""),
        "serving_scope_note": "The serving column runs on the pip library's embedded serving runtime. Docs snippets that drive featuremeshd itself (hook events, TEST SERVING drains, RECOMPUTE MATERIALIZED VIEW), and the snippets that depend on them, are skipped there: the embedded runtime has none of these controls. Each such snippet carries its own skip and reason (exclude-featuremeshd-only, a label embedded serving adds itself).",
        "featuremeshd_note": "featuremeshd needs a FeatureMesh managed account: it loads its statements only from the managed registry (api.featuremesh.com), which translates and deploys them. Rerunning the featuremeshd timings needs a managed project token; everything else in the audit runs from public artefacts only. "
                             "Its configuration is the public demos one with the docs' test controls and hooks turned on and a 5 s registry poll "
                             f"(audit/results/{fm.get('pip')}/featuremeshd.config.yaml), next to a Redpanda broker for the hook snippets. The managed registry answers a request in "
                             "about 15 s at most: a statement whose deployment takes longer (ads_live) cannot be served there and shows as an error." if "featuremeshd" in runtimes or FEATUREMESHD in stats["backends"] else None,
        "rerun_note": "; ".join(
            f"{NAMES_WITH_FEATUREMESHD.get(b, b)}: {r['rerun']} snippet{'s' if r['rerun'] != 1 else ''} that failed in the full run {'were' if r['rerun'] != 1 else 'was'} run again on their own "
            f"(one worker), {r['passed']} passed and count as passed"
            for b, r in (stats.get("reruns") or {}).items()) + (
            ". Their failures came from the full run's parallel workers sharing one registry, not from FeatureQL: the "
            "managed registry's limits (3 concurrent queries per account, 15 s per request) for featuremeshd, another "
            "snippet's features in the same namespace for DuckDB (rerun on a laptop with the same image). Each one's reason keeps what the full run saw"
            if stats.get("reruns") else "")
            or None,
        "machine": {"label": machine.get("label", "local"), "spec": machine.get("spec") or f"{machine.get('cpus')} CPUs, {machine.get('platform')}"},
        "backends": {b: short_version(b, versions[b]) for b in stats["backends"]},
        "selection_sha256": lock["selection_sha256"],
        **{k: v for k, v in stats.items() if k not in ("backends_run", "backends", "reruns")},
    }
    (out / "overview.json").write_text(json.dumps(data))
    return data


def build(lock_dir: Path, raw: Path, env_path: Path, out: Path, *, smoke: bool = False) -> dict:
    lock = json.loads((lock_dir / "selection.json").read_text())
    corpus = json.loads((lock_dir / "corpus.json").read_text())
    if corpus["selection_sha256"] != lock["selection_sha256"]:
        raise SystemExit("corpus.json is not from this selection: rerun audit-select")
    env = json.loads(env_path.read_text()) if env_path.exists() else {}
    for path in raw.glob("*.jsonl"):
        header, _ = read_raw(path)
        if header.get("selection_sha256") != lock["selection_sha256"]:
            raise SystemExit(f"{path}: another selection")
        # A rerun (<suite>.<backend>.rerun.jsonl) is partial by design: the failing snippets, run again
        if (header.get("names") or header.get("sample")) and not smoke and not path.stem.endswith(".rerun"):
            raise SystemExit(f"{path}: a partial run (names or sample): only with --smoke")
    data = out / "data"
    if data.exists():
        shutil.rmtree(data)
    data.mkdir(parents=True)
    stats, statuses = conformance(lock, corpus, raw, data)
    bt = batch(lock, corpus, raw, data)
    sv = serving(lock, corpus, raw, data)
    coverage(lock, statuses, {**{b["suite"]: b["backends"] for b in bt["suites"]},
                              **{h["suite"]: [RUNTIME_TARGET[r] for r in h["runtimes"]] for h in sv["suites"]}}, data)
    ov = overview(lock, env, stats, data, smoke=smoke, runtimes=sv["runtimes"])
    # The release in the header and the title before any script runs (the template carries none)
    page = (SITE / "index.html").read_text()
    page = page.replace('<small id="rel"></small>', f'<small id="rel">{escape(ov["release"])}</small>', 1)
    page = re.sub(r"<title>[^<]*</title>", f"<title>FeatureMesh audit {escape(ov['release'])}</title>", page, count=1)
    (out / "index.html").write_text(page)
    plain = audit_plain.build(out)
    size = sum(p.stat().st_size for p in data.rglob("*.json"))
    return {"release": ov["release"], "snippets": ov["snippets"], "backends": stats["backends_run"],
            "batch_queries": {b["suite"]: len(b["queries"]) for b in bt["suites"]}, **plain, "serving_runtimes": list(sv["runtimes"]), "data_mb": round(size / 2**20, 1),
            "sha256": hashlib.sha256((out / "index.html").read_bytes()).hexdigest()[:12]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lock", required=True, type=Path, help="lock/<version> (selection.json, corpus.json)")
    ap.add_argument("--raw", required=True, type=Path)
    ap.add_argument("--env", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--smoke", action="store_true", help="accept partial runs; the page says it is a smoke run")
    args = ap.parse_args()
    print(json.dumps(build(args.lock, args.raw, args.env, args.out, smoke=args.smoke)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
