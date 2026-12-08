"""Lock the audit's selection from the corpus inside the pinned featuremesh wheel.

(Not `select.py`: that name would shadow the standard library module `select` in the runner directory.)

    python lock_selection.py --out ../lock/0.4.1/selection.json [--hand-dir ../lock/0.4.1/hand]
        [--corpus ../lock/0.4.1/corpus.json]

Writes, per suite: the predicate, the locked snippet ids (file order), the exclusions with their
reason, and the dependency closure (snippets outside the suite that its `# depends:` pull in), each
id with the SHA-256 of its text. `selection_sha256` hashes all of it: every audit file names it, and
`run_slt.py` refuses a wheel whose corpus gives other ids. Snippets tagged `no-audit` are listed as
exclusions ("illustrative, not a claim"). The serving suite (fe_patterns) locks its 24 task ids
and their serving snippets; the hand-written Rust service and the load driver ship in the same wheel.
With --hand-dir, the hand-written
reference queries of the bench suites are written out as files (the `# bench: <group> reference`
snippets), so a reader can edit and rerun them. With --corpus, the text of every locked snippet and
dependency (what the published page shows: FeatureQL, expected block, gates) and the hand-written
Rust service of each serving task are written out too, so the page is built from the lock and the
raw runs only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

# Scope settled 2026-11-30: what a reader copies from the docs and the LLM pages, minus managed-only
# snippets and the ones tagged `no-audit` (illustrative, not a claim); TPC-H (FeatureQL vs the
# official queries, same backend) for batch performance; 24 fe_patterns tasks for serving latency
# (FeatureQL served by the embedded runtime vs the hand-written Rust service).
NO_AUDIT = "no-audit"
FE_PATTERNS = "benchmarks/2-performance/2-serving/4-fe_patterns/"
# Chosen for coverage of the groups (S1-S7), not by ratio: the list stays from release to release so
# each release adds a column to the same table. k_decision and o03_wide are gated as known bugs in
# 0.4.2 (their serving translation times out): they stay, as the only tasks of S6 and S7, shown
# without a time until they serve.
FE_PATTERNS_TASKS = {
    "S1. Row and request only": ["a_row_numeric", "a10_string_parse"],
    "S2. Lookups and as-of reads": ["e01_current_profile", "e02_profile_as_of", "a14_fx_as_of", "k05_blocklist_as_of", "d08_distance_home"],
    "S3. One card's history": ["c01_count_1h_semantics", "c02_window_family", "c03_lifetime", "c11_distinct", "c13_last_k", "c14_top_k",
           "c18_decayed", "c23_session", "d05_previous_event"],
    "S4. Relational and graph": ["e03_two_level", "e05_multi_hop", "e07_pair", "f01_two_hop"],
    "S5. The loop: predictions, decisions, labels": ["j04_past_scores", "l01_past_decisions"],
    "S6. Decision layer": ["k_decision"],
    "S7. Wide: every pattern in one call": ["o03_wide"],
}
SERVING_TASKS = [t for tasks in FE_PATTERNS_TASKS.values() for t in tasks]
SUITES = {
    "correctness": {
        "where": "(NAME LIKE 'docs/%' OR NAME LIKE 'llms/%') AND NOT COALESCE(ARRAY_CONTAINS(TAGS, 'triage'), FALSE)",
        "selection": "public docs and llms snippets (docs/, llms/), minus triage, managed-only and no-audit snippets",
    },
    "tpch": {
        "where": (
            "NAME LIKE 'benchmarks/2-performance/1-batch/1-tpc_h/data.slt#%' "
            "OR NAME LIKE 'benchmarks/2-performance/1-batch/1-tpc_h/setup.slt#%' "
            "OR NAME LIKE 'benchmarks/2-performance/1-batch/1-tpc_h/solutions_scratch.slt#%' "
            "OR NAME LIKE 'benchmarks/2-performance/1-batch/1-tpc_h/solutions_duckdb.slt#%'"
        ),
        "selection": "TPC-H (derived from TPC-H): FeatureQL solutions vs the official queries on the same backend",
        "bench": {},
        "expected_sf": "0.01",
    },
    "fe_patterns": {
        "where": f"NAME LIKE '{FE_PATTERNS}solutions_serving.slt#%' AND ("
        + " OR ".join(f"NAME LIKE '%.fe_{t}_serving'" for t in SERVING_TASKS)
        + ")",
        "selection": "24 fe_patterns tasks: FeatureQL served by the embedded runtime vs the hand-written Rust service, same requests, same data",
        "serving": {
            "benchmark": "fe_patterns",
            "tasks": FE_PATTERNS_TASKS,
            "contenders": ["serving", "code@rust"],
            "member": "serving@embedded",
            "reference": "code@rust",
            "sf": "0.001",
        },
    },
}
MANAGED_ONLY = re.compile(r"exclude-managed-only")
BENCH_REFERENCE = re.compile(r"^#\s*bench:\s*(\S+)\s+reference\s*$", re.MULTILINE)
CLEANS = re.compile(r"^#\s*cleans:", re.MULTILINE)
DIRECTIVE = re.compile(r"^(query|statement)\b")


def snippet_body(content: str) -> str:
    """The SQL or FeatureQL of a snippet: the lines between its directive and `----`."""
    lines = content.splitlines()
    start = next((i + 1 for i, line in enumerate(lines) if DIRECTIVE.match(line)), 0)
    end = next((i for i in range(start, len(lines)) if lines[i].strip() == "----"), len(lines))
    return "\n".join(lines[start:end]).strip() + "\n"


def short_id(name: str) -> str:
    """`docs/x.slt#003.my_id` -> `my_id` (what `# depends:` names)."""
    return name.split("#", 1)[1].split(".", 1)[1] if "#" in name else name


def file_key(name: str) -> str:
    return name.split("#", 1)[0].removesuffix(".slt")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def closure(seeds: list[str], depends: dict[str, list[str]], by_short: dict[str, str]) -> list[str]:
    seen: set[str] = set()
    stack = [d for s in seeds for d in depends.get(s, [])]
    while stack:
        dep = by_short.get(stack.pop())
        if dep is None or dep in seen:
            continue
        seen.add(dep)
        stack.extend(depends.get(dep, []))
    return sorted(seen - set(seeds))


def fetch(where: str):
    import featuremesh

    client = featuremesh.BatchClient(backend="duckdb")
    return client.query(f"SHOW TESTS WHERE {where} LIMIT 1000000").dataframe


def corpus_file(lock: dict) -> dict:
    """{snippets: {id: {content, tags, depends}}, rust: {task: source}} for the page (tools/audit_site.py)."""
    import featuremesh
    from featuremesh.helpers.benchmarks import fetch_benchmark_suite

    corpus = fetch("TRUE")
    rows = {r["NAME"]: r for r in corpus.to_dict("records")}
    wanted = sorted({n for suite in lock["suites"].values() for n in suite["ids"] + suite["dependencies"]})
    snippets = {n: {"content": rows[n]["CONTENT"] or "", "tags": list(rows[n]["TAGS"] or []),
                    "depends": list(rows[n]["DEPENDS"] or [])} for n in wanted}
    client = featuremesh.BatchClient(backend="duckdb")

    def query(sql: str) -> list[dict]:
        frame = client.query(sql).dataframe
        return [] if frame is None else frame.to_dict("records")

    rust: dict[str, str] = {}
    for suite in lock["suites"].values():
        serving = suite.get("serving")
        if serving is None:
            continue
        files = fetch_benchmark_suite(query, serving["benchmark"]).code_files("rust")
        for tasks in serving["tasks"].values():
            for task in tasks:
                rust[task] = next((c for path, c in files.items() if path.endswith(f"patterns/{task}.rs")), "")
    return {"format": 1, "featuremesh": lock["featuremesh"], "selection_sha256": lock["selection_sha256"],
            "snippets": snippets, "rust": rust}


def build(hand_dir: Path | None) -> dict:
    import featuremesh

    featuremesh.set_default("registry", featuremesh.RegistryDeployment.LOCAL)
    featuremesh.set_default("local.db_path", os.path.join(tempfile.mkdtemp(), "project.db"))
    corpus = fetch("TRUE")
    rows = {r["NAME"]: r for r in corpus.to_dict("records")}
    by_short = {short_id(n): n for n in rows}
    depends = {n: list(r["DEPENDS"] or []) for n, r in rows.items()}
    lock: dict = {"format": 1, "featuremesh": {"pip": featuremesh.__version__}, "corpus_tests": len(rows), "suites": {}}
    for suite, spec in SUITES.items():
        frame = fetch(spec["where"])
        ids: list[str] = []
        excluded: list[dict] = []
        for record in frame.to_dict("records"):
            gates = " ".join(str(g) for g in (record["SKIPIF"] or []))
            if NO_AUDIT in list(record["TAGS"] or []):
                excluded.append({"id": record["NAME"], "reason": "illustrative, not a claim"})
            elif MANAGED_ONLY.search(gates):
                excluded.append({"id": record["NAME"], "reason": "managed-only (needs the managed registry)"})
            else:
                ids.append(record["NAME"])
        ids.sort(key=lambda n: (file_key(n), n))
        deps = closure(ids, depends, by_short)
        entry = {
            **spec,
            # What the runner runs: the selection minus the opted-out snippets (a dependency still
            # runs when a locked snippet needs it)
            "where": f"({spec['where']}) AND NOT COALESCE(ARRAY_CONTAINS(TAGS, '{NO_AUDIT}'), FALSE)",
            "ids": ids,
            "sha256": {n: sha256_text(rows[n]["CONTENT"] or "") for n in ids + deps},
            "tags": {n: list(rows[n]["TAGS"] or []) for n in ids},
            "dependencies": deps,
            "excluded": excluded,
            # Teardowns (`# cleans:`) run only after a snippet they clean: no row otherwise.
            "cleanup": [n for n in ids if CLEANS.search(rows[n]["CONTENT"] or "")],
        }
        if hand_dir is not None and spec.get("bench") is not None:
            hand = []
            for n in ids:
                match = BENCH_REFERENCE.search(rows[n]["CONTENT"] or "")
                if match:
                    path = hand_dir / suite / f"{match.group(1)}.sql"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(f"-- {n}\n" + snippet_body(rows[n]["CONTENT"]))
                    hand.append({"group": match.group(1), "id": n, "path": str(path.relative_to(hand_dir.parent))})
            entry["hand"] = hand
        if spec.get("serving") is not None:
            # The table keeps the same rows release after release: a task without its serving
            # snippet is a decision (a swap in FE_PATTERNS_TASKS), not a silent gap.
            served = {short_id(n).removeprefix("fe_").removesuffix("_serving") for n in ids}
            missing = [t for t in SERVING_TASKS if t not in served]
            if missing:
                raise SystemExit(f"{suite}: no serving snippet in the wheel for {missing}")
        lock["suites"][suite] = entry
    lock["selection_sha256"] = sha256_text(json.dumps(lock["suites"], sort_keys=True))
    return lock


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--hand-dir", default=None)
    ap.add_argument("--corpus", default=None, help="also write the snippet texts and the Rust services here")
    args = ap.parse_args()
    lock = build(Path(args.hand_dir) if args.hand_dir else None)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(lock, indent=1, sort_keys=True) + "\n")
    if args.corpus:
        corpus = corpus_file(lock)
        Path(args.corpus).write_text(json.dumps(corpus, sort_keys=True) + "\n")
        print(f"corpus: {len(corpus['snippets'])} snippets, {sum(1 for c in corpus['rust'].values() if c)} Rust services -> {args.corpus}")
    for suite, entry in lock["suites"].items():
        print(f"{suite}: {len(entry['ids'])} ids, {len(entry['dependencies'])} dependencies, {len(entry['excluded'])} excluded")
    print(f"selection_sha256 {lock['selection_sha256']} -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
