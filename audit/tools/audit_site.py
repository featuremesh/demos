"""Build the published audit site (results/<version>/site/) from the lock and the raw runs.

Standard library only.

    python audit_site.py --lock lock/0.4.2 --raw results/0.4.2/raw --env results/0.4.2/raw/env.json \
        --out results/0.4.2/site [--smoke]

Inputs: `selection.json` and `corpus.json` of the lock (snippet texts, the Rust services), the raw
JSON-lines files of runner/run_slt.py (`correctness.<backend>.jsonl`, `tpch.duckdb.jsonl`) and of
runner/run_serving.py (`fe_patterns.<runtime>.jsonl`), and env.json. Output: the page
(`index.html`, copied from tools/site/) and its data:

    data/overview.json                 release, packages, engines, machine, counts
    data/conformance/index.json        chapters x engines: counts, one status character per snippet
    data/conformance/<chapter>.json    per page: snippets with text, expected block, gates, status and
                                       generated SQL per engine, and for a failure the rows that differ
    data/failures.json                 conformance failures (with their snippet) and known bugs
    data/tpch.json                     per query and engine: FeatureQL, official query, generated SQL, times
    data/serving.json                  per task, runtime and concurrency: p50, p99, calls/s of both sides

and plain/, the same content as static HTML without JavaScript (audit_plain.py), for robots and LLMs.

A performance failure (FeatureQL more than SLOW_RATIO times slower than the hand-written side) is
computed by the page from tpch.json and serving.json.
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
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import audit_plain  # noqa: E402
from audit_results import AGNOSTIC_BACKEND, featuremeshd_only, file_key, read_raw, scope_rows, short_id, status_char  # noqa: E402

BACKENDS = ["duckdb", "postgres", "trino", "clickhouse", "serving"]
RUNTIMES = {"featuremeshd": "featuremeshd (Rust engine)", "embedded": "pip library (embedded)"}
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
    return {"meta": meta, "gates": gates, "directive": directive, "text": "\n".join(statement).strip(),
            "expected": "\n".join(expected).strip()}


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
    cells = [status[b] for b in BACKENDS]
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
    if char in ("E", "U"):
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


def conformance(lock: dict, corpus: dict, raw: Path, out: Path) -> tuple[dict, dict]:
    suite = lock["suites"]["correctness"]
    runs = load_rows(raw, "correctness.*.jsonl")
    scope = featuremeshd_only(corpus["snippets"])
    by_backend = {b: {(file_key(r["name"]) if "#" in str(r["name"]) else file_key(str(r.get("file") or "")),
                       short_id(str(r["name"]))): r for r in scope_rows(rows, b, scope)} for b, (_, rows) in runs.items()}
    tags = suite.get("tags") or {}
    cleanup = set(suite.get("cleanup") or [])
    chapters: dict[str, list[dict]] = defaultdict(list)
    files: dict[str, dict] = {}
    for name in suite["ids"]:
        key = file_key(name)
        parsed = parse_content(corpus["snippets"][name]["content"])
        kind = "error" if parsed["directive"].startswith("query error") or parsed["directive"].startswith("statement error") else "query"
        agnostic = "backend_agnostic" in tags.get(name, [])
        status, sql = {}, {}
        for b in BACKENDS:
            row = by_backend.get(b, {}).get((key, short_id(name)))
            status[b] = status_entry(row, backend=b, agnostic=agnostic, cleanup=name in cleanup, expected=parsed["expected"])
            if row is not None and clean_sql(row.get("sql")):
                sql[b] = clean_sql(row.get("sql"))
        snippet: dict[str, Any] = {
            "name": short_id(name), "id": name, "tags": tags.get(name, []), "depends": parsed["meta"].get("depends"),
            "gates": parsed["gates"], "kind": kind, "text": parsed["text"], "expected": parsed["expected"], "status": status,
        }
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
        c: dict[str, dict[str, int]] = {b: defaultdict(int) for b in BACKENDS}
        for s in snippets:
            for b in BACKENDS:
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
                      "grid": {b: "".join(s["status"][b]["s"] for s in snippets) for b in BACKENDS},
                      "files": [{"file": f["file"], "title": f["title"], "snippets": len(f["snippets"]), "counts": counts(f["snippets"])} for f in fl]})
        for f in fl:
            for s in f["snippets"]:
                ctx = {"chapter": ckey, "chapter_title": title, "file": f["file"], "page": f["title"], "url": f["url"]}
                if any(s["status"][b]["s"] in ("F", "T", "B") for b in BACKENDS):
                    failing.append({**ctx, "snippet": s})
                known = [b for b in BACKENDS if s["status"][b]["s"] == "K"]
                if known:
                    bugs.append({**ctx, "name": s["name"], "engines": known, "reason": s["status"][known[0]]["why"] or ""})
    totals: dict[str, dict[str, int]] = {b: defaultdict(int) for b in BACKENDS}
    for ch in index:
        for b, c in ch["counts"].items():
            for k, v in c.items():
                totals[b][k] += v
    excluded = [{"name": short_id(x["id"]), "file": file_key(x["id"]) + ".slt", "why": x["reason"]} for x in suite["excluded"]]
    (out / "conformance" / "index.json").write_text(json.dumps(
        {"chapters": index, "excluded": excluded, "totals": {b: dict(v) for b, v in totals.items()}}))
    (out / "failures.json").write_text(json.dumps({"conformance": failing, "known_bugs": bugs}))
    stats = {"snippets": sum(c["snippets"] for c in index), "files": sum(len(c["files"]) for c in index), "excluded": len(excluded),
             "backends_run": sorted(runs)}
    return stats, {b: h for b, (h, _) in runs.items()}


# ---------------------------------------------------------------------------
# Batch (TPC-H)
# ---------------------------------------------------------------------------


def tpch(lock: dict, corpus: dict, raw: Path, out: Path) -> dict:
    suite = lock["suites"]["tpch"]
    texts = {short_id(n): parse_content(corpus["snippets"][n]["content"])["text"] for n in suite["ids"]}
    runs = load_rows(raw, "tpch.*.jsonl")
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
            q = queries.setdefault(group, {"query": group.replace("tpch_", "").upper(), "name": name, "fql": texts.get(name, ""), "backends": {}})
            official = texts.get(reference, "")
            entry: dict[str, Any] = {"official": format_sql(official), "official_exact": official, "sql": sql_of.get(name)}
            if matched:
                entry.update(official_ms=round(medians[reference].get(measure), 2), fql_ms=round(medians[name].get(measure), 2),
                             ratio=ratio.get("median"), ratio_low=ratio.get("low"), ratio_high=ratio.get("high"))
            else:
                entry.update(status="gated" if record.get("status") == "skipped" else "failed",
                             note=f"{record.get('status')}/{member.get('status')}: " + "; ".join(map(str, record.get("notes") or []))[:300])
            q["backends"][backend] = entry
    ordered = sorted(queries.values(), key=lambda q: int(re.sub(r"\D", "", q["query"]) or 0))
    data = {"sf": sf, "backends": [b for b in BACKENDS if b in runs], "queries": ordered}
    (out / "tpch.json").write_text(json.dumps(data))
    return data


# ---------------------------------------------------------------------------
# Serving
# ---------------------------------------------------------------------------


def feature_definition(lines: list[str], feature: str) -> str | None:
    """`    FE_X := ROW(...)` and the comment lines just above it, from a CREATE FEATURES block."""
    for i, line in enumerate(lines):
        if re.match(rf"^\s{{4}}{feature} := ", line):
            start = i
            while start > 0 and lines[start - 1].strip().startswith("--") and "====" not in lines[start - 1]:
                start -= 1
            end = i + 1
            while end < len(lines) and not re.match(r"^\s{4}([A-Z_0-9]+ :=|--)", lines[end]) and not re.match(r"^\S", lines[end]) \
                    and lines[end].strip() != ");":
                end += 1
            return "\n".join(x[4:] if x.startswith("    ") else x for x in lines[start:end]).rstrip().rstrip(",")
    return None


def serving_fql(lock: dict, corpus: dict, task: str) -> str:
    suite = lock["suites"]["fe_patterns"]
    contents = [corpus["snippets"][n]["content"] for n in suite["ids"] + suite["dependencies"]]
    lines = "\n".join(contents).split("\n")
    upper = "FE_" + task.upper()
    prepared = next((m for c in contents if (m := re.search(rf"CREATE OR REPLACE FEATURE \S+\.{upper}_PS AS\n(PREPARED_STATEMENT\([^;]*\);)", c))), None)
    target = re.search(r"PREPARED_STATEMENT\(\S+?\.([A-Z0-9_]+)", prepared.group(1)).group(1) if prepared else upper
    parts = [d for d in [feature_definition(lines, target), feature_definition(lines, upper) if target != upper else None] if d]
    if prepared:
        parts.append(f"-- Deployed on the serving runtime as a prepared statement\n{prepared.group(0)}")
    return "\n\n".join(parts)


def serving(lock: dict, corpus: dict, raw: Path, out: Path) -> dict:
    spec = lock["suites"]["fe_patterns"]["serving"]
    runs = load_rows(raw, "fe_patterns.*.jsonl")
    cells: dict[tuple[str, int], dict[str, Any]] = defaultdict(dict)
    sf, levels = spec["sf"], set()
    for runtime, (header, rows) in runs.items():
        sf = header.get("sf") or sf
        records = [r["serving"] for r in rows if isinstance(r.get("serving"), dict)]
        by_key = defaultdict(dict)
        for rec in records:
            by_key[(rec["task"], int(rec.get("concurrency") or 1))]["rust" if rec.get("is_reference") else "fql"] = rec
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
                entry["note"] = f"{(bad or {}).get('status', 'not measured')}: " + "; ".join(map(str, (bad or {}).get("notes") or []))[:300]
            cells[(task, c)][runtime] = entry
    tasks = []
    for section, names in spec["tasks"].items():
        for task in names:
            levels_out = []
            for c in sorted(levels):
                rt = cells.get((task, c))
                if rt:
                    levels_out.append({"concurrency": c, "runs": rt})
            tasks.append({"task": task, "section": section, "fql": serving_fql(lock, corpus, task),
                          "rust": corpus["rust"].get(task) or "// This task composes every other pattern: the Rust service answers it with all their code.",
                          "levels": levels_out})
    data = {"sf": sf, "levels": sorted(levels), "runtimes": {k: v for k, v in RUNTIMES.items() if k in runs}, "tasks": tasks}
    (out / "serving.json").write_text(json.dumps(data))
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
    return {"duckdb": f"DuckDB {v}", "trino": f"Trino {v}", "clickhouse": f"ClickHouse {v}"}.get(name, v)


def overview(lock: dict, env: dict, stats: dict, out: Path, *, smoke: bool, runtimes: dict) -> dict:
    machine = next(iter(env.get("machines", {}).values()), {})
    fm = env.get("featuremesh", {})
    image = fm.get("featuremeshd_image") or {}
    digests = image.get("repo_digests") or []
    featuremeshd = env.get("featuremeshd_version") or (digests[0].split("@")[0] if digests else None)
    data = {
        "release": lock["featuremesh"]["pip"],
        "date": env.get("date") or date.today().isoformat(),
        "smoke": smoke,
        "packages": {"featuremesh (pip, translation and embedded serving)": fm.get("pip"),
                     **({"featuremeshd (Rust serving engine)": featuremeshd or "public image"} if "featuremeshd" in runtimes else {})},
        "translation": f"featuremesh {fm.get('pip')} from PyPI, in process: no managed registry, no network call",
        "serving_scope_note": "The serving column runs on the pip library's embedded serving runtime. Docs snippets that drive featuremeshd itself (hook events, TEST SERVING drains, RECOMPUTE MATERIALIZED VIEW), and the snippets that depend on them, are skipped there: the embedded runtime has none of these controls. Each such snippet carries its own skip and reason (exclude-featuremeshd-only, a label embedded serving adds itself).",
        "featuremeshd_note": "featuremeshd needs a FeatureMesh managed account: it loads its statements only from the managed registry (api.featuremesh.com), which translates and deploys them. Rerunning the featuremeshd timings needs a managed project token; everything else in the audit runs from public artefacts only." if "featuremeshd" in runtimes else None,
        "machine": {"label": machine.get("label", "local"), "spec": machine.get("spec") or f"{machine.get('cpus')} CPUs, {machine.get('platform')}"},
        "backends": {b: short_version(b, (env.get("backends", {}).get(b) or {}).get("version")) for b in BACKENDS},
        "selection_sha256": lock["selection_sha256"],
        **{k: v for k, v in stats.items() if k != "backends_run"},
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
        if (header.get("names") or header.get("sample")) and not smoke:
            raise SystemExit(f"{path}: a partial run (names or sample): only with --smoke")
    data = out / "data"
    if data.exists():
        shutil.rmtree(data)
    data.mkdir(parents=True)
    stats, _ = conformance(lock, corpus, raw, data)
    tp = tpch(lock, corpus, raw, data)
    sv = serving(lock, corpus, raw, data)
    ov = overview(lock, env, stats, data, smoke=smoke, runtimes=sv["runtimes"])
    shutil.copy(SITE / "index.html", out / "index.html")
    plain = audit_plain.build(out)
    size = sum(p.stat().st_size for p in data.rglob("*.json"))
    return {"release": ov["release"], "snippets": ov["snippets"], "backends": stats["backends_run"],
            "tpch_queries": len(tp["queries"]), **plain, "serving_runtimes": list(sv["runtimes"]), "data_mb": round(size / 2**20, 1),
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
