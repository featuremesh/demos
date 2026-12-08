"""The plain version of the audit site: static HTML, no JavaScript, for robots, LLMs and text browsers.

Standard library only. Reads the data files audit_site.py writes (site/data/*.json) and writes
site/plain/:

    index.html                    overview, conformance per engine and per chapter, links to every page
    conformance/<file>.html       one page per corpus file: each snippet's text, expected block, status
                                  and reason per engine, the SQL each engine ran, failure details
    failures.html                 conformance failures, performance failures, known bugs
    tpch.html                     per query: ratios, FeatureQL, official query, generated SQL
    serving.html                  per pattern, runtime and concurrency: latencies, FeatureQL and Rust
    environment.html              packages, engines, machine, rerun commands, excluded snippets

Every text the interactive page shows is in the HTML itself; nothing is collapsed behind a script.

    python audit_plain.py --site results/0.4.2/site
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from html import escape
from pathlib import Path
from typing import Any

BACKENDS = ["duckdb", "postgres", "trino", "clickhouse", "serving"]
BNAME = {"duckdb": "DuckDB", "postgres": "PostgreSQL", "trino": "Trino", "clickhouse": "ClickHouse", "serving": "Serving"}
SLOW = 5  # same threshold as the interactive page: FeatureQL over 5x the hand-written side is a failure
STATUS = {
    "P": "pass", "E": "expected error", "U": "refused as expected", "K": "known bug", "I": "impossible by design",
    "T": "timeout", "F": "fail", "B": "blocked", "S": "not run here",
}
STATUS_LONG = {
    "P": "Returned the expected rows", "E": "Raised the error the snippet expects",
    "U": "Refused with the expected not-supported error", "K": "Gated as a known bug, with its reason",
    "I": "This engine cannot run it; the reason is in the snippet", "T": "Over the statement timeout",
    "F": "Did not return the expected block", "B": "A snippet it depends on failed",
    "S": "Gated to other engines, or checked once on DuckDB",
}
ORDER = ["P", "E", "U", "K", "I", "T", "F", "B", "S"]
BAD = "FTB"
CSS = """
body{font:15px/1.5 system-ui,sans-serif;color:#1f2937;max-width:1100px;margin:0 auto;padding:16px}
nav{border-bottom:1px solid #e2e8f0;padding-bottom:8px;margin-bottom:16px}nav a{margin-right:14px}
pre{background:#f6f8fa;padding:10px;overflow-x:auto;font:13px/1.45 ui-monospace,monospace;white-space:pre}
table{border-collapse:collapse;margin:8px 0}th,td{border:1px solid #e2e8f0;padding:3px 8px;text-align:left;vertical-align:top}
td.n{text-align:right;font-variant-numeric:tabular-nums}.bad{color:#b91c1c;font-weight:600}.muted{color:#64748b}
section.snippet{border-top:1px solid #e2e8f0;margin-top:24px}code{font-family:ui-monospace,monospace}
"""


def e(value: Any) -> str:
    return escape("" if value is None else str(value))


def page(title: str, body: str, *, depth: int = 0, release: str = "") -> str:
    up = "../" * depth
    nav = (f'<nav><a href="{up}index.html">Overview</a><a href="{up}failures.html">Failures</a>'
           f'<a href="{up}tpch.html">Batch performance</a><a href="{up}serving.html">Serving performance</a>'
           f'<a href="{up}environment.html">Environment</a><a href="{up}../index.html">Interactive version</a></nav>')
    return (f'<!doctype html>\n<html lang="en">\n<meta charset="utf-8">\n'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            f"<title>{e(title)}{' · FeatureMesh audit ' + e(release) if release else ''}</title>\n"
            f"<style>{CSS}</style>\n<body>\n{nav}\n{body}\n</body>\n</html>\n")


def pre(text: Any) -> str:
    return f"<pre>{e(text)}</pre>"


def ran(c: dict) -> int:
    return sum(v for k, v in c.items() if k != "S")


def good(c: dict) -> int:
    return c.get("P", 0) + c.get("E", 0) + c.get("U", 0)


def pct(c: dict) -> str:
    n = ran(c)
    if not n:
        return "n/a"
    p = good(c) / n
    return "100%" if p == 1 else f"{int(p * 1000) / 10:.1f}%"


def median(values: list[float]) -> float | None:
    s = sorted(values)
    return s[len(s) // 2] if s else None


def counts_text(c: dict) -> str:
    return ", ".join(f"{c[k]} {STATUS[k]}" for k in ORDER if c.get(k))


def file_slug(file: str) -> str:
    return file.removesuffix(".slt").replace("/", "__") + ".html"


def short_tpch(q: dict) -> str:
    return re.sub(r"^tpch_dbgen_q\d+_", "", q["name"] or "").replace("_", " ")


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


def legend() -> str:
    rows = "".join(f"<tr><td><code>{k}</code></td><td>{STATUS[k]}</td><td>{STATUS_LONG[k]}</td></tr>" for k in ORDER)
    return f"<table><tr><th>Code</th><th>Status</th><th>Meaning</th></tr>{rows}</table>"


def index_page(o: dict, ix: dict, tp: dict, sv: dict, fail_counts: tuple[int, int]) -> str:
    totals = ix["totals"]
    engines = "".join(
        f"<tr><td>{BNAME[b]}</td><td>{e(o['backends'].get(b))}</td><td class=n>{pct(totals[b])}</td>"
        f"<td class=n>{good(totals[b])}</td><td class=n>{ran(totals[b])}</td><td>{counts_text(totals[b])}</td></tr>"
        for b in BACKENDS)
    chapters = []
    for ch in ix["chapters"]:
        area = "documentation" if ch["area"] == "docs" else "LLM pages"
        files = "".join(
            f'<tr><td><a href="conformance/{file_slug(f["file"])}">{e(f["title"])}</a><br><code class=muted>{e(f["file"])}</code></td>'
            f'<td class=n>{f["snippets"]}</td>' + "".join(f"<td class=n>{pct(f['counts'][b])}</td>" for b in BACKENDS) + "</tr>"
            for f in ch["files"])
        head = "".join(f"<th>{BNAME[b]}</th>" for b in BACKENDS)
        chapters.append(
            f"<h3>{e(ch['title'])} <span class=muted>({area}, <code>{e(ch['chapter'])}</code>, {ch['snippets']} snippets)</span></h3>"
            f"<p>Match rate: " + "; ".join(f"{BNAME[b]} {pct(ch['counts'][b])}" for b in BACKENDS) + "</p>"
            f"<table><tr><th>Page</th><th>Snippets</th>{head}</tr>{files}</table>")
    checks = sum(ran(totals[b]) for b in BACKENDS)
    smoke = "<p class=bad>Smoke run: partial selections to check the flow, not a published audit.</p>" if o.get("smoke") else ""
    return f"""{smoke}
<h1>FeatureMesh audit {e(o['release'])}: every snippet in the FeatureQL docs, run on five engines</h1>
<p>Release {e(o['release'])}, run on {e(o['date'])}. The {o['snippets']} statements a reader can copy from the documentation
and the LLM pages ({o['files']} pages), each checked against the result printed next to it on DuckDB, PostgreSQL, Trino,
ClickHouse and the serving runtime: {checks} checks in all. Then FeatureQL races hand-written SQL and Rust.
Translation: {e(o['translation'])}.</p>
<p>This is the plain version of the audit (static HTML, no JavaScript). The <a href="../index.html">interactive version</a>
shows the same data; the raw files are under <a href="../data/overview.json">data/</a>.</p>
<ul>
<li><a href="failures.html#conformance">Conformance failures: {fail_counts[0]}</a> (snippet × engine)</li>
<li><a href="failures.html#performance">Performance failures: {fail_counts[1]}</a> (FeatureQL over {SLOW}x slower than the hand-written version)</li>
<li><a href="#performance">Performance at a glance</a>: <a href="tpch.html">batch (TPC-H)</a> and <a href="serving.html">serving</a></li>
<li><a href="environment.html">Environment and how to rerun it</a></li>
</ul>
<h2>Conformance per engine</h2>
<p>Match rate: share of the snippets run on an engine that returned the expected rows or the expected error.</p>
<table><tr><th>Engine</th><th>Version</th><th>Match rate</th><th>Matched</th><th>Run</th><th>Statuses</th></tr>{engines}</table>
{performance_section(tp, sv)}
{method_section(o)}
<h2>Status codes</h2>
{legend()}
<h2>Conformance per chapter and page</h2>
{''.join(chapters)}
"""


def performance_section(tp: dict, sv: dict) -> str:
    """The interactive overview's "Performance at a glance", as tables."""
    batch = []
    for b in tp["backends"]:
        xs = [(q, q["backends"][b]) for q in tp["queries"] if q["backends"].get(b, {}).get("ratio") is not None]
        ratios = [x["ratio"] for _, x in xs]
        if not ratios:
            continue
        lo_q, lo_x = min(xs, key=lambda qx: qx[1]["ratio"])
        hi_q, hi_x = max(xs, key=lambda qx: qx[1]["ratio"])
        not_timed = len(tp["queries"]) - len(ratios)
        batch.append(
            f"<tr><td>{BNAME.get(b, b)}</td><td class=n>{len(ratios)}{f' (+{not_timed} not timed)' if not_timed else ''}</td>"
            f"<td class=n><b>{median(ratios):.2f}x</b></td><td class=n>{sum(r <= 1 for r in ratios)}</td>"
            f"<td class='n{' bad' if any(r > SLOW for r in ratios) else ''}'>{sum(r > SLOW for r in ratios)}</td>"
            f'<td><a href="tpch.html#{lo_q["query"]}">{lo_q["query"]}</a> {lo_x["ratio"]:.2f}x</td>'
            f'<td><a href="tpch.html#{hi_q["query"]}">{hi_q["query"]}</a> {hi_x["ratio"]:.2f}x</td></tr>')
    serving = []
    for rt, rt_name in sv["runtimes"].items():
        for c in sv["levels"]:
            runs = [r for t in sv["tasks"] for lv in t["levels"] if lv["concurrency"] == c
                    for r in [lv["runs"].get(rt)] if r and r.get("fql") and r.get("rust")]
            if not runs:
                continue
            p50 = [r["fql"]["p50"] / r["rust"]["p50"] for r in runs]
            p99 = [r["fql"]["p99"] / r["rust"]["p99"] for r in runs if r["fql"].get("p99") and r["rust"].get("p99")]
            slow = sum(x > SLOW for x in p50)
            serving.append(
                f"<tr><td>{e(rt_name)}</td><td class=n>{c}</td><td class=n>{len(runs)}</td><td class=n><b>{median(p50):.2f}x</b></td>"
                f"<td class=n>{f'{median(p99):.2f}x' if p99 else 'n/a'}</td>"
                f"<td class=n>{round(median([r['fql'].get('qps') or 0 for r in runs]))}</td>"
                f"<td class=n>{round(median([r['rust'].get('qps') or 0 for r in runs]))}</td>"
                f"<td class='n{' bad' if slow else ''}'>{slow}</td></tr>")
    return f"""<h2 id=performance>Performance at a glance</h2>
<p>Same machine, same data, same engine on both sides. Ratios are FeatureQL over the hand-written side: below 1x, FeatureQL is
faster; over {SLOW}x is a performance failure.</p>
<h3>Batch: FeatureQL against the official TPC-H queries, scale factor {e(tp['sf'])}</h3>
<p>Each ratio is FeatureQL time over official query time, median of 5 runs, published only when both returned the same rows.
Derived from TPC-H; not an audited TPC result. <a href="tpch.html">Every query, with its FeatureQL, official query and generated SQL</a>.</p>
<table><tr><th>Engine</th><th>Queries timed</th><th>Median ratio</th><th>FeatureQL faster</th><th>Over {SLOW}x</th><th>Best</th><th>Worst</th></tr>
{''.join(batch) or '<tr><td colspan=7>Not measured in this release.</td></tr>'}</table>
<h3>Serving: {len(sv['tasks'])} request-time patterns, FeatureQL served against hand-written Rust</h3>
<p>Both sides answer the same requests from the same Postgres store (scale factor {e(sv['sf'])}) and must return the same values
before any timing. Callers run in a closed loop; calls/s is the median over the patterns.
<a href="serving.html">Every pattern, with its latencies, FeatureQL and Rust</a>.</p>
<table><tr><th>FeatureQL served by</th><th>Callers</th><th>Patterns</th><th>Median p50 ratio</th><th>Median p99 ratio</th>
<th>FeatureQL calls/s</th><th>Rust calls/s</th><th>Over {SLOW}x</th></tr>
{''.join(serving) or '<tr><td colspan=8>Not measured in this release.</td></tr>'}</table>
"""


def method_section(o: dict) -> str:
    fmd = o["packages"].get("featuremeshd (Rust serving engine)")
    return f"""<h2>How it is checked</h2>
<ol>
<li><b>The pip library translates.</b> featuremesh {e(o['release'])} from PyPI turns every FeatureQL statement into SQL for
each engine, in process and offline. Engines come from public images; serving uses the embedded runtime{f' and featuremeshd {e(fmd)}' if fmd else ''}.</li>
<li><b>The printed result is the test.</b> Each snippet carries the rows or the error shown in the docs. It passes only when the
engine returns exactly that. Gated snippets show their reason.</li>
<li><b>Rerun any part.</b> Everything here follows from what the pip package ships. One command reruns a sample, another a whole
engine: see <a href="environment.html">Environment</a>.</li>
</ol>
"""


def snippet_html(s: dict) -> str:
    rows = "".join(
        f"<tr><td>{BNAME[b]}</td><td{' class=bad' if s['status'][b]['s'] in BAD else ''}>{STATUS[s['status'][b]['s']]}</td>"
        f"<td>{e(s['status'][b].get('why') or '')}</td></tr>" for b in BACKENDS)
    parts = [f'<section class=snippet id="{e(s["name"])}"><h2>{e(s["name"])}</h2>',
             f"<p class=muted>Id <code>{e(s['id'])}</code>"
             + (f"; tags: {e(', '.join(s['tags']))}" if s.get("tags") else "")
             + (f"; depends on {e(s['depends'])}" if s.get("depends") else "") + "</p>"]
    if s.get("gates"):
        parts.append("<p>Gates:</p>" + pre("\n".join(s["gates"])))
    parts.append(f"<h3>{'FeatureQL' if s['kind'] == 'query' else 'Statement'}</h3>" + pre(s["text"]))
    if s.get("columns"):
        head = "".join(f"<th>{e(c['name'])} <span class=muted>{e(c['type'])}</span></th>" for c in s["columns"])
        body = "".join("<tr>" + "".join(f"<td>{e(v)}</td>" for v in r) + "</tr>" for r in s.get("rows") or [])
        parts.append(f"<h3>Expected result</h3><table><tr>{head}</tr>{body}</table>")
    elif s.get("expected"):
        parts.append(f"<h3>Expected {'error' if s['kind'] == 'error' else 'result'}</h3>" + pre(s["expected"]))
    parts.append(f"<h3>Status per engine</h3><table><tr><th>Engine</th><th>Status</th><th>Reason</th></tr>{rows}</table>")
    for b in BACKENDS:
        x = s["status"][b]
        if x.get("message"):
            parts.append(f"<h3>{BNAME[b]}: {STATUS[x['s']]}</h3>" + pre(x["message"]))
        for d in x.get("diff_rows") or []:
            parts.append(f"<p>{BNAME[b]}, row {d['row']}{' (sorted)' if d.get('sorted') else ''}: expected "
                         f"<code>{e(' | '.join(d.get('expected') or []))}</code>, actual <code>{e(' | '.join(d.get('actual') or []))}</code></p>")
    sql = s.get("sql") or {}
    if sql:
        parts.append("<h3>SQL generated from FeatureQL</h3>")
        seen: dict[str, str] = {}
        for b in BACKENDS:
            if b not in sql:
                continue
            if sql[b] in seen:
                parts.append(f"<p>{BNAME[b]}: same SQL as {seen[sql[b]]}.</p>")
            else:
                seen[sql[b]] = BNAME[b]
                parts.append(f"<p>{BNAME[b]}:</p>" + pre(sql[b]))
    elif s.get("nosql"):
        parts.append(f"<h3>SQL generated from FeatureQL</h3><p>None. {e(s['nosql'])}</p>")
    parts.append("</section>")
    return "\n".join(parts)


def file_page(chapter: dict, f: dict) -> str:
    toc = "".join(
        f'<li><a href="#{e(s["name"])}">{e(s["name"])}</a>: '
        + ", ".join(f"{BNAME[b]} {STATUS[s['status'][b]['s']]}" for b in BACKENDS) + "</li>" for s in f["snippets"])
    return (f"<p class=muted>{e(chapter['title'])} · <code>{e(f['file'])}</code></p><h1>{e(f['title'])}</h1>"
            f'<p>Documentation page: <a href="{e(f["url"])}">{e(f["url"])}</a>. {len(f["snippets"])} snippets.</p>'
            f"<ul>{toc}</ul>" + "\n".join(snippet_html(s) for s in f["snippets"]))


def perf_failures(tp: dict, sv: dict) -> list[dict]:
    out = []
    for q in tp["queries"]:
        for b, x in q["backends"].items():
            if x.get("ratio") is not None and x["ratio"] > SLOW:
                out.append({"title": f"{q['query']} {short_tpch(q)}", "where": f"batch, {BNAME.get(b, b)}", "ratio": x["ratio"],
                            "link": f"tpch.html#{q['query']}"})
    for t in sv["tasks"]:
        for lv in t["levels"]:
            for rt, r in lv["runs"].items():
                if r.get("fql") and r.get("rust") and r["fql"]["p50"] / r["rust"]["p50"] > SLOW:
                    out.append({"title": t["task"], "where": f"serving, {sv['runtimes'].get(rt, rt)}, {lv['concurrency']} callers",
                                "ratio": r["fql"]["p50"] / r["rust"]["p50"], "link": f"serving.html#{t['task']}"})
    return out


def failures_page(fl: dict, perf: list[dict]) -> str:
    conf = []
    for f in fl["conformance"]:
        s = f["snippet"]
        bad = [BNAME[b] for b in BACKENDS if s["status"][b]["s"] in BAD]
        conf.append(f'<li><a href="conformance/{file_slug(f["file"])}#{e(s["name"])}">{e(s["name"])}</a> '
                    f"({e(f['chapter_title'])} › {e(f['page'])}): fails on {', '.join(bad)}. "
                    + "; ".join(f"{BNAME[b]}: {e(s['status'][b].get('why') or '')}" for b in BACKENDS if s["status"][b]["s"] in BAD)
                    + "</li>")
    perf_items = "".join(f'<li><a href="{e(p["link"])}">{e(p["title"])}</a> ({e(p["where"])}): FeatureQL {p["ratio"]:.1f}x slower</li>'
                         for p in perf)
    bugs = "".join(f'<li><a href="conformance/{file_slug(b["file"])}#{e(b["name"])}">{e(b["name"])}</a> '
                   f"({e(b['chapter_title'])} › {e(b['page'])}), on {', '.join(BNAME.get(x, x) for x in b['engines'])}: {e(b['reason'])}</li>"
                   for b in fl["known_bugs"])
    return (f"<h1>Failures</h1><h2 id=conformance>Conformance failures ({len(fl['conformance'])} snippets)</h2>"
            f"<ul>{''.join(conf) or '<li>None.</li>'}</ul>"
            f"<h2 id=performance>Performance failures ({len(perf)})</h2><p>FeatureQL more than {SLOW}x slower than the hand-written version.</p>"
            f"<ul>{perf_items or '<li>None.</li>'}</ul>"
            f"<h2 id=known-bugs>Known bugs ({len(fl['known_bugs'])})</h2><p>Snippets gated before the run because of a bug we know about; "
            f"they are not run on those engines, and the reason ships with the snippet.</p><ul>{bugs or '<li>None.</li>'}</ul>")


def tpch_page(tp: dict, release: str) -> str:
    tb = tp["backends"]
    head = "".join(f"<th>{BNAME.get(b, b)}</th>" for b in tb)
    rows, details = [], []
    for q in tp["queries"]:
        cells = []
        for b in tb:
            x = q["backends"].get(b)
            if not x:
                cells.append("<td>not run</td>")
            elif x.get("ratio") is None:
                cells.append(f"<td>{e(x.get('status') or 'failed')}</td>")
            else:
                cells.append(f"<td class='n{' bad' if x['ratio'] > SLOW else ''}'>{x['ratio']:.2f}x</td>")
        rows.append(f'<tr><td><a href="#{q["query"]}">{q["query"]}</a></td><td>{e(short_tpch(q))}</td>{"".join(cells)}</tr>')
        d = [f'<section class=snippet id="{q["query"]}"><h2>{q["query"]}: {e(short_tpch(q))}</h2>',
             "<h3>FeatureQL (same text on every engine)</h3>" + pre(q["fql"])]
        for b in tb:
            x = q["backends"].get(b) or {}
            if x.get("ratio") is not None:
                d.append(f"<p>{BNAME.get(b, b)}: FeatureQL {x['fql_ms']} ms, official {x['official_ms']} ms, "
                         f"ratio {x['ratio']:.2f}x (from {x.get('ratio_low')}x to {x.get('ratio_high')}x over 5 runs).</p>")
            elif x:
                d.append(f"<p>{BNAME.get(b, b)}: {e(x.get('note') or x.get('status'))}</p>")
            if x.get("official_exact"):
                d.append(f"<h3>Official TPC-H query, {BNAME.get(b, b)} (formatted for reading; whitespace only)</h3>" + pre(x.get("official") or x["official_exact"]))
            if x.get("sql"):
                d.append(f"<h3>SQL generated from FeatureQL, {BNAME.get(b, b)}</h3>" + pre(x["sql"]))
        d.append("</section>")
        details.append("\n".join(d))
    return (f"<h1>Batch performance: FeatureQL against the official TPC-H queries</h1>"
            f"<p>Each of the {len(tp['queries'])} FeatureQL solutions is translated by the featuremesh {e(release)} pip library and runs next "
            f"to the official query on the same engine and data, scale factor {e(tp['sf'])}. A time is published only when both returned "
            f"the same rows. Each cell is FeatureQL time over official time, median of 5 runs: below 1x, FeatureQL is faster; over {SLOW}x "
            f"is a failure. Derived from TPC-H; not an audited TPC result.</p>"
            f"<table><tr><th>Query</th><th>Name</th>{head}</tr>{''.join(rows)}</table>" + "\n".join(details))


def serving_page(sv: dict) -> str:
    rts = sv["runtimes"]
    tables = []
    for rt, rt_name in rts.items():
        for c in sv["levels"]:
            rows, section = [], None
            for t in sv["tasks"]:
                if t["section"] != section:
                    section = t["section"]
                    rows.append(f"<tr><th colspan=8>{e(section)}</th></tr>")
                lv = next((x for x in t["levels"] if x["concurrency"] == c), None)
                r = (lv or {}).get("runs", {}).get(rt)
                link = f'<a href="#{e(t["task"])}"><code>{e(t["task"])}</code></a>'
                if r and r.get("fql") and r.get("rust"):
                    f, h = r["fql"], r["rust"]
                    ratio = f["p50"] / h["p50"]
                    rows.append(f"<tr><td>{link}</td><td class=n>{f['p50']:.3f}</td><td class=n>{(f.get('p99') or 0):.3f}</td>"
                                f"<td class=n>{round(f.get('qps') or 0)}</td><td class=n>{h['p50']:.3f}</td><td class=n>{(h.get('p99') or 0):.3f}</td>"
                                f"<td class=n>{round(h.get('qps') or 0)}</td><td class='n{' bad' if ratio > SLOW else ''}'>{ratio:.2f}x</td></tr>")
                else:
                    rows.append(f"<tr><td>{link}</td><td colspan=7>{e((r or {}).get('note') or 'not measured in this release')}</td></tr>")
            tables.append(f"<h2>{e(rt_name)}, {c} concurrent caller{'s' if c > 1 else ''}</h2><table><tr><th>Pattern</th>"
                          f"<th>FeatureQL p50 ms</th><th>FeatureQL p99 ms</th><th>FeatureQL calls/s</th><th>Rust p50 ms</th>"
                          f"<th>Rust p99 ms</th><th>Rust calls/s</th><th>p50 ratio</th></tr>{''.join(rows)}</table>")
    code = "\n".join(f'<section class=snippet id="{e(t["task"])}"><h2>{e(t["task"])} <span class=muted>({e(t["section"])})</span></h2>'
                     f"<h3>FeatureQL</h3>{pre(t['fql'])}<h3>Hand-written Rust</h3>{pre(t['rust'])}</section>" for t in sv["tasks"])
    return (f"<h1>Serving performance: {len(sv['tasks'])} request-time patterns, FeatureQL against hand-written Rust</h1>"
            f"<p>The same requests, the same data (scale factor {e(sv['sf'])}) and the same Postgres store, on one machine. Before any timing, "
            f"both sides answer a sample of requests and must return the same values. Latency is per call in milliseconds; throughput is "
            f"completed calls per second with that many callers in a closed loop. Over {SLOW}x the Rust p50 is a failure.</p>"
            + "".join(tables) + "<h2>Code of each pattern</h2>" + code)


def environment_page(o: dict, ix: dict) -> str:
    packages = "".join(f"<tr><td>{e(k)}</td><td><code>{e(v)}</code></td></tr>" for k, v in o["packages"].items())
    notes = "".join(f"<p><b>{label}:</b> {e(o[k])}</p>" for k, label in (("serving_scope_note", "Serving column"), ("featuremeshd_note", "featuremeshd")) if o.get(k))
    engines = "".join(f"<tr><td>{BNAME[b]}</td><td>{e(o['backends'].get(b))}</td></tr>" for b in BACKENDS)
    excluded = "".join(f"<tr><td><code>{e(x['name'])}</code></td><td><code>{e(x['file'])}</code></td><td>{e(x['why'])}</td></tr>" for x in ix["excluded"])
    v = e(o["release"])
    return f"""<h1>Environment: what ran, where, and how to rerun it</h1>
<h2>Packages</h2><table>{packages}<tr><td>Translation</td><td>{e(o['translation'])}</td></tr></table>{notes}
<h2>Engines and machine</h2><table>{engines}<tr><td>Machine</td><td>{e(o['machine']['label'])}: {e(o['machine']['spec'])}</td></tr></table>
<p>Selection hash (sha256): <code>{e(o['selection_sha256'])}</code></p>
<h2>Rerun it</h2><p>From <code>github.com/featuremesh/demos</code>, folder <code>audit/</code>:</p>
<pre>just audit-image {v}     # Linux, Python 3.12, featuremesh[serving,server]=={v} hash-checked, Rust
(cd .. &amp;&amp; cp .env.example .env &amp;&amp; docker compose up -d postgres redis trino clickhouse)
just audit-in {v} audit-verify {v} duckdb 50 1     # 50 random snippets, compared with this audit
just audit-in {v} audit-run {v} trino              # a whole engine</pre>
<h2>Left out of this audit ({len(ix['excluded'])} snippets)</h2>
<p>They need the managed registry or are marked illustrative; the cloud warehouses and TPC-DS are not covered yet.</p>
<table><tr><th>Snippet</th><th>File</th><th>Why</th></tr>{excluded}</table>
"""


def build(site: Path) -> dict:
    data = site / "data"
    load = lambda name: json.loads((data / name).read_text())  # noqa: E731
    o, ix, fl, tp, sv = (load(n) for n in ("overview.json", "conformance/index.json", "failures.json", "tpch.json", "serving.json"))
    out = site / "plain"
    if out.exists():
        shutil.rmtree(out)
    (out / "conformance").mkdir(parents=True)
    release = o["release"]
    files = 0
    for ch in ix["chapters"]:
        chapter = json.loads((data / "conformance" / f"{ch['key']}.json").read_text())
        for f in chapter["files"]:
            (out / "conformance" / file_slug(f["file"])).write_text(
                page(f"{f['title']} ({f['file']})", file_page(ch, f), depth=1, release=release))
            files += 1
    perf = perf_failures(tp, sv)
    conf = sum(1 for f in fl["conformance"] for b in BACKENDS if f["snippet"]["status"][b]["s"] in BAD)
    (out / "index.html").write_text(page(f"FeatureMesh audit {release}", index_page(o, ix, tp, sv, (conf, len(perf))), release=""))
    (out / "failures.html").write_text(page("Failures", failures_page(fl, perf), release=release))
    (out / "tpch.html").write_text(page("Batch performance (TPC-H)", tpch_page(tp, release), release=release))
    (out / "serving.html").write_text(page("Serving performance", serving_page(sv), release=release))
    (out / "environment.html").write_text(page("Environment", environment_page(o, ix), release=release))
    size = sum(p.stat().st_size for p in out.rglob("*.html"))
    return {"plain_pages": files + 5, "plain_mb": round(size / 2**20, 1)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", required=True, type=Path, help="results/<version>/site (with data/ from audit_site.py)")
    args = ap.parse_args()
    print(json.dumps(build(args.site)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
