"""Render the audit results as one static HTML page (standard library only).

    python audit_page.py --results results --out results/index.html

Reads `results/index.json` and, per release, `manifest.json` and `bench/*.json` (README.md, "Files").
The page shows the newest release in full and, for every table, one ratio column per audited
release, oldest first: a new release adds a column, so progress (or a regression) reads along a row.

- Serving: per fe_patterns task, p50 and p99 of FeatureQL served and of the hand-written Rust
  service, the p50 ratio with its per-round interval, and whether it is within the 1.2x target.
- TPC-H: per query, the FeatureQL and official query times on DuckDB and their ratio.
- Correctness: per backend, the count of each status.

A row without a time says why (answers differed, the snippet is gated as a known bug, ...): a time
is published only when both sides returned the same values.
"""

from __future__ import annotations

import argparse
import html
import json
import re
from pathlib import Path
from typing import Any

TARGET = 1.2
STATUS_NAMES = {
    "P": "pass", "E": "expected error", "U": "refused as expected", "F": "fail", "T": "timeout",
    "B": "blocked", "K": "known bug", "I": "impossible by design", "S": "other gate", ".": "not run",
}
ROW_STATUS = {
    "gated": "known bug (gated)",
    "mismatch": "answers differ",
    "rows_differ": "rows differ",
    "errors": "calls failed",
    "fail": "setup failed",
    "not_run": "not run",
    "skipped": "not run",
    "untimed": "no time",
    "missing": "no result",
    "unreliable": "not timed: the machine was busy",
}

CSS = """
:root{--bg:#fbfbfa;--fg:#1d1d1b;--muted:#6b6a66;--line:#e3e2de;--head:#f1f0ec;--good:#1f7a4d;--good-bg:#e3f3ea;
--warn:#9a5b00;--warn-bg:#fbf0dc;--off:#8a8984;--accent:#3b5bdb}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#161615;--fg:#ecebe7;--muted:#9c9b96;
--line:#2e2d2b;--head:#201f1d;--good:#6fd3a0;--good-bg:#173527;--warn:#f0b45a;--warn-bg:#3a2a12;--off:#77766f;--accent:#8ea6ff}}
:root[data-theme="dark"]{--bg:#161615;--fg:#ecebe7;--muted:#9c9b96;--line:#2e2d2b;--head:#201f1d;--good:#6fd3a0;
--good-bg:#173527;--warn:#f0b45a;--warn-bg:#3a2a12;--off:#77766f;--accent:#8ea6ff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1180px;margin:0 auto;padding:32px 16px 64px}
h1{font-size:28px;margin:0 0 4px}h2{font-size:20px;margin:40px 0 6px}
p{margin:6px 0;max-width:820px}.muted{color:var(--muted)}
.banner{border:1px solid var(--warn);background:var(--warn-bg);color:var(--warn);padding:8px 12px;border-radius:6px;margin:16px 0;font-weight:600}
.facts{display:flex;flex-wrap:wrap;gap:8px 24px;margin:12px 0;color:var(--muted);font-size:14px}
.facts b{color:var(--fg);font-weight:600}
.scroll{overflow-x:auto;border:1px solid var(--line);border-radius:8px;margin-top:12px}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums;font-size:14px}
th,td{padding:6px 10px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
th{background:var(--head);font-weight:600}
thead tr:first-child th{border-bottom:0}
td.l,th.l{text-align:left}
tr.section td{background:var(--head);color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.04em;text-align:left}
.sep{border-left:1px solid var(--line)}
.ratio{font-weight:600}.iv{color:var(--muted);font-size:12px;margin-left:4px}
.met{color:var(--good);background:var(--good-bg);border-radius:4px;padding:1px 6px;font-size:12px;font-weight:600}
.above{color:var(--warn);background:var(--warn-bg);border-radius:4px;padding:1px 6px;font-size:12px;font-weight:600}
.off{color:var(--off)}
.cell-good{color:var(--good)}.cell-warn{color:var(--warn)}
.legend{font-size:13px;color:var(--muted);margin-top:8px}
code{font-size:13px}
"""


def version_key(version: str) -> tuple:
    return tuple(int(p) if p.isdigit() else p for p in re.split(r"[.\-]", version))


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def ms(value: Any) -> str:
    if value is None:
        return '<span class="off">-</span>'
    return f"{value:.3f}" if value < 1 else f"{value:.2f}" if value < 100 else f"{value:.0f}"


def ratio_cell(ratio: Any, low: Any = None, high: Any = None, target: float | None = None) -> str:
    if ratio is None:
        return '<span class="off">-</span>'
    tone = "" if target is None else (" cell-good" if ratio <= target else " cell-warn")
    interval = f'<span class="iv">{low:.2f}-{high:.2f}</span>' if low is not None and high is not None else ""
    return f'<span class="ratio{tone}">{ratio:.2f}x</span>{interval}'


def load(results: Path) -> list[dict[str, Any]]:
    """Releases oldest first: {version, manifest, bench: {suite: [row dicts]}}."""
    index = json.loads((results / "index.json").read_text())
    releases = []
    for entry in index.get("releases", []):
        folder = results / entry["path"]
        manifest = json.loads((folder / "manifest.json").read_text())
        bench = {}
        for path in sorted((folder / "bench").glob("*.json")):
            data = json.loads(path.read_text())
            bench[data["suite"]] = [dict(zip(data["columns"], row)) for row in data["rows"]]
        releases.append({"version": entry["version"], "manifest": manifest, "bench": bench})
    return sorted(releases, key=lambda r: version_key(r["version"]))


def by_key(rows: list[dict[str, Any]], key: str = "group") -> dict[Any, dict[str, Any]]:
    return {row[key]: row for row in rows}


def serving_table(releases: list[dict[str, Any]], suite: str = "fe_patterns") -> str:
    latest = releases[-1]
    rows = latest["bench"].get(suite)
    if not rows:
        return ""
    history = [(r["version"], by_key(r["bench"].get(suite, []))) for r in releases]
    sf = next((r["sf"] for r in rows if r.get("sf") is not None), None)
    head = (
        '<thead><tr><th class="l" rowspan="2">Pattern</th>'
        f'<th colspan="2" class="sep">FeatureQL served (ms)</th><th colspan="2" class="sep">Hand-written Rust (ms)</th>'
        f'<th colspan="2" class="sep">FeatureQL / Rust, p50</th>'
        f'<th colspan="{len(history)}" class="sep">p50 ratio by release</th></tr>'
        '<tr><th class="sep">p50</th><th>p99</th><th class="sep">p50</th><th>p99</th><th class="sep">ratio</th><th>1.2x target</th>'
        + "".join(f'<th class="{"sep" if i == 0 else ""}">{esc(v)}</th>' for i, (v, _) in enumerate(history))
        + "</tr></thead>"
    )
    body = []
    section = None
    for row in rows:
        if row.get("section") != section:
            section = row.get("section")
            body.append(f'<tr class="section"><td colspan="{7 + len(history)}">{esc(section)}</td></tr>')
        timed = row["ratio"] is not None
        if timed:
            mark = '<span class="met">met</span>' if row["ratio"] <= TARGET else '<span class="above">above</span>'
            cells = (
                f'<td class="sep">{ms(row["member_ms"])}</td><td>{ms(row["member_p99_ms"])}</td>'
                f'<td class="sep">{ms(row["reference_ms"])}</td><td>{ms(row["reference_p99_ms"])}</td>'
                f'<td class="sep">{ratio_cell(row["ratio"], row["ratio_low"], row["ratio_high"], TARGET)}</td><td>{mark}</td>'
            )
        else:
            why = ROW_STATUS.get(row["status"], row["status"])
            title = f' title="{esc(row.get("note"))}"' if row.get("note") else ""
            cells = f'<td class="sep l off" colspan="6"{title}>{esc(why)}{": " + esc(row["note"]) if row.get("note") else ""}</td>'
        trend = "".join(
            f'<td class="{"sep" if i == 0 else ""}">'
            + (ratio_cell(old[row["group"]]["ratio"], target=TARGET) if row["group"] in old else '<span class="off">-</span>')
            + "</td>"
            for i, (_, old) in enumerate(history)
        )
        body.append(f'<tr><td class="l"><code>{esc(row["group"])}</code></td>{cells}{trend}</tr>')
    summary = latest["manifest"].get("summary", {}).get("bench", {}).get(suite, {}).get("serving", {})
    line = ""
    if summary:
        median = summary.get("median_ratio")
        line = (
            f'<p class="legend">{summary.get("within_target", 0)} of {summary.get("timed", 0)} timed patterns within '
            f'{TARGET}x (of {summary.get("tasks", 0)} in the selection); median ratio '
            f'{f"{median:.2f}x" if median is not None else "-"}. The interval is the spread of the per-round p50 ratios.</p>'
        )
    return (
        '<h2 id="serving">Serving latency: FeatureQL vs hand-written Rust</h2>'
        f"<p>24 feature-engineering patterns (the fe_patterns benchmark), chosen to cover its groups, not by ratio. "
        f"Both sides run on the same machine, read the same data (scale factor {esc(sf)}, one Postgres store) "
        "and answer the same requests, one request per call, through the same load driver, one side at a time. "
        "Before any timing, both answer a sample of requests and must return the same values; a pattern whose "
        f"answers differ has no time. The target is FeatureQL within {TARGET}x of the hand-written service.</p>"
        f'<div class="scroll"><table>{head}<tbody>{"".join(body)}</tbody></table></div>{line}'
    )


def tpch_table(releases: list[dict[str, Any]], suite: str = "tpch") -> str:
    latest = releases[-1]
    rows = latest["bench"].get(suite)
    if not rows:
        return ""
    history = [(r["version"], by_key(r["bench"].get(suite, []))) for r in releases]
    head = (
        '<thead><tr><th class="l">Query</th><th>Backend</th><th>SF</th><th class="sep">FeatureQL (ms)</th>'
        '<th>Official query (ms)</th><th class="sep">ratio</th>'
        + "".join(f'<th class="{"sep" if i == 0 else ""}">{esc(v)}</th>' for i, (v, _) in enumerate(history))
        + "</tr></thead>"
    )
    body = []
    for row in rows:
        trend = "".join(
            f'<td class="{"sep" if i == 0 else ""}">'
            + (ratio_cell(old[row["group"]]["ratio"]) if row["group"] in old else '<span class="off">-</span>')
            + "</td>"
            for i, (_, old) in enumerate(history)
        )
        main = (
            f'<td class="sep">{ms(row["member_ms"])}</td><td>{ms(row["reference_ms"])}</td>'
            f'<td class="sep">{ratio_cell(row["ratio"], row["ratio_low"], row["ratio_high"])}</td>'
            if row["ratio"] is not None
            else f'<td class="sep l off" colspan="3">{esc(ROW_STATUS.get(row["status"], row["status"]))}</td>'
        )
        body.append(
            f'<tr><td class="l"><code>{esc(row["group"])}</code></td><td>{esc(row["backend"])}</td><td>{esc(row["sf"])}</td>{main}{trend}</tr>'
        )
    return (
        '<h2 id="tpch">Batch: FeatureQL vs the official TPC-H queries</h2>'
        "<p>Derived from TPC-H. Each FeatureQL solution against the official query, on the same backend and data; "
        "a time is published only when both returned the same rows. Ratios never compare backends.</p>"
        f'<div class="scroll"><table>{head}<tbody>{"".join(body)}</tbody></table></div>'
    )


def correctness_table(release: dict[str, Any]) -> str:
    slt = release["manifest"].get("summary", {}).get("slt", {})
    if not slt:
        return ""
    order = [c for c in "PEUFTBKIS." if any(c in counts for counts in slt.values())]
    head = '<thead><tr><th class="l">Backend</th>' + "".join(f"<th>{esc(STATUS_NAMES[c])}</th>" for c in order) + "</tr></thead>"
    body = "".join(
        f'<tr><td class="l">{esc(backend)}</td>' + "".join(f"<td>{counts.get(c, 0)}</td>" for c in order) + "</tr>"
        for backend, counts in sorted(slt.items())
    )
    tests = release["manifest"].get("corpus", {}).get("suites", {}).get("correctness", {}).get("tests")
    return (
        '<h2 id="correctness">Correctness: the docs and LLM snippets</h2>'
        f"<p>{esc(tests)} snippets a reader copies, each with its expected result in the corpus that ships in the "
        "wheel. Serving runs the same snippets and is checked against the same expected blocks: a serving pass "
        "returns what the batch run returns. Known bugs and impossibilities stay visible as their own statuses.</p>"
        f'<div class="scroll"><table>{head}<tbody>{body}</tbody></table></div>'
    )


def render(results: Path) -> str:
    releases = load(results)
    if not releases:
        raise SystemExit(f"{results}/index.json lists no release")
    latest = releases[-1]
    manifest = latest["manifest"]
    machines = "; ".join(
        f'{m.get("label")}{" (" + m["spec"] + ")" if m.get("spec") else ""}, {m.get("cpus")} CPUs, {m.get("platform")}'
        for m in manifest.get("machines", {}).values()
    )
    fm = manifest.get("featuremesh", {})
    facts = (
        f'<div class="facts"><span>featuremesh <b>{esc(fm.get("pip"))}</b></span>'
        f'<span>serving runtime <b>{esc(fm.get("serving_runtime"))}</b></span>'
        f"<span>machine <b>{esc(machines)}</b></span>"
        f'<span>selection <code>{esc(str(manifest.get("corpus", {}).get("selection_sha256", ""))[:12])}</code></span></div>'
    )
    banner = (
        '<div class="banner">Smoke run: partial selections, to check the flow and this page. Not a published audit.</div>'
        if manifest.get("smoke")
        else ""
    )
    others = ", ".join(esc(r["version"]) for r in releases[:-1]) or "none yet"
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>FeatureMesh audit</title><style>{CSS}</style></head><body><main>"
        f'<h1>FeatureMesh audit {esc(latest["version"])}</h1>'
        '<p class="muted">Every number comes from published artefacts (the featuremesh wheel, the serving runtime wheel, '
        "public images, the hand-written code built from source) and can be rerun with <code>public/audit</code>. "
        f"Earlier audits: {others}.</p>{banner}{facts}"
        + serving_table(releases)
        + tpch_table(releases)
        + correctness_table(latest)
        + "</main></body></html>\n"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(render(args.results))
    print(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
