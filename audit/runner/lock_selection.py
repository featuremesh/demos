"""Lock the audit's selection from the corpus inside the pinned featuremesh wheel.

(Not `select.py`: that name would shadow the standard library module `select` in the runner directory.)

    python lock_selection.py --out ../lock/0.4.1/selection.json [--hand-dir ../lock/0.4.1/hand]
        [--corpus ../lock/0.4.1/corpus.json]

Writes, per suite: the predicate, the locked snippet ids (file order), the exclusions with their
reason, and the dependency closure (snippets outside the suite that its `# depends:` pull in), each
id with the SHA-256 of its text. `selection_sha256` hashes all of it: every audit file names it, and
`run_slt.py` refuses a wheel whose corpus gives other ids. Snippets tagged `no-audit` are listed as
exclusions ("illustrative, not a claim"). The serving suites (fe_patterns, psbench, fraud, ranking,
feed, ads) lock their tasks that have a hand-written Rust twin and the FeatureQL they serve; the Rust
services and the load driver ship in the same wheel.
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

# Scope settled 2026-11-30, extended 2026-12-08 (0.4.3): what a reader copies from the docs and the
# LLM pages, minus managed-only snippets and the ones tagged `no-audit` (illustrative, not a claim);
# TPC-H and TPC-DS on DuckDB (FeatureQL vs the official queries, same backend; the 0.4.3 corpus runs
# the FeatureQL solutions on DuckDB only) for batch performance; for serving latency, every task of
# the serving suites that has a hand-written Rust twin (the FeatureQL side served by the embedded
# runtime and by featuremeshd).
NO_AUDIT = "no-audit"
FE_PATTERNS = "benchmarks/2-performance/2-serving/4-fe_patterns/"
SERVING_SUITES = ("fe_patterns", "psbench", "fraud", "ranking", "feed", "ads")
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
    "tpcds": {
        "where": " OR ".join(
            f"NAME LIKE 'benchmarks/2-performance/1-batch/3-tpc_ds/{f}.slt#%'" for f in ("data", "setup", "solutions_scratch", "solutions_duckdb")
        ),
        "selection": "TPC-DS (derived from TPC-DS): FeatureQL solutions vs the official queries on the same backend",
        "bench": {},
        "expected_sf": "1",
    },
}


def serving_suites(query) -> dict[str, dict]:
    """One lock suite per serving benchmark: its tasks with a hand-written Rust twin, by section, and
    the snippets of the FeatureQL side (fe_patterns: one serving snippet per task; the other suites
    serve their profile's statements, so their whole folder is locked)."""
    from featuremesh.helpers.bench_serving import ServingSpec
    from featuremesh.helpers.benchmarks import fetch_benchmark_suite

    out = {}
    for name in SERVING_SUITES:
        bench = fetch_benchmark_suite(query, name)
        spec = ServingSpec.of(bench)
        tasks: dict[str, list[str]] = {}
        references: dict[str, str] = {}
        for task in bench.tasks:
            if any(x.kind == "code" and x.target == "rust" for x in task.all_solutions):
                tasks.setdefault(task.section or name, []).append(task.id)
                # The twin the task is timed against: its own (ranking_redis: rust_redis), else the suite's
                references[task.id] = "code@" + (spec.tasks.get(task.id, {}).get("reference") or spec.reference)
        ids = [t for names in tasks.values() for t in names]
        if name == "fe_patterns":
            where = f"NAME LIKE '{FE_PATTERNS}solutions_serving.slt#%' AND (" + " OR ".join(f"NAME LIKE '%.fe_{t}_serving'" for t in ids) + ")"
        else:
            where = f"NAME LIKE '{bench.path}/%'"
        out[name] = {
            "where": where,
            "selection": f"{len(ids)} {name} tasks with a hand-written Rust twin: FeatureQL served (embedded runtime, featuremeshd) vs the Rust service, same requests, same data",
            "serving": {
                "benchmark": name,
                "tasks": tasks,
                "contenders": ["serving", *sorted(set(references.values()))],
                "member": "serving@embedded",
                "reference": "code@" + spec.reference,
                "references": references,
                "sf": str((bench.params.get("sf") or {}).get("default") or "0.001"),
            },
        }
    return out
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
    rust_files: dict[str, dict[str, str]] = {}
    for suite in lock["suites"].values():
        serving = suite.get("serving")
        if serving is None:
            continue
        bench = fetch_benchmark_suite(query, serving["benchmark"])
        files = bench.code_files("rust")
        rust_files[serving["benchmark"]] = files
        by_task = {t.id: t for t in bench.tasks}
        for tasks in serving["tasks"].values():
            for task in tasks:
                code = next((x.name for x in by_task[task].all_solutions if x.kind == "code" and x.target == "rust"), "")
                rust[task] = next((c for path, c in files.items() if code and (path.endswith(code) or code.endswith(path))), "")
    # rust: the task's own source (fe_patterns: its pattern file; the other suites: their service);
    # rust_files: every Rust file of each serving suite (harness, reads, Cargo), for the page.
    return {"format": 2, "featuremesh": lock["featuremesh"], "selection_sha256": lock["selection_sha256"],
            "snippets": snippets, "rust": rust, "rust_files": rust_files}


# Coverage census targets: target name, extra labels of the run (embedded serving adds its own).
CENSUS_TARGETS = {
    "duckdb": ("duckdb", []), "postgres": ("postgres", []), "trino": ("trino", []), "clickhouse": ("clickhouse", []),
    "serving": ("serving", ["exclude-featuremeshd-only"]), "featuremeshd": ("serving", []),
    "bigquery": ("bigquery", []), "snowflake": ("snowflake", []), "databricks": ("databricks", []),
    "athena": ("trino/athena", []), "mysql": ("mysql", []), "jj_duckdb": ("jj_duckdb", []),
}


def target_labels(name: str) -> set[str]:
    """The labels a client of this target brings (family, variant, its parents, the resolved version
    range), as the runs get them; the bare target labels when the client cannot be built here."""
    import featuremesh
    from featuremesh.targets import parse_target

    try:
        return set(featuremesh.BatchClient(backend=name, sql_executor=lambda *_a, **_k: None).target.slt_labels)
    except Exception:  # noqa: BLE001 - a workstation-only target: its parsed labels
        return set(parse_target(name).slt_labels)


def census(rows: dict[str, dict]) -> dict:
    """Per corpus file: its tests, and how many of them each target runs (gates applied with the
    audit's labels; backend-agnostic snippets count for DuckDB only, as the runs do). The page's
    coverage grid divides the audited snippets by these. Not part of selection_sha256."""
    from featuremesh.helpers.sltest import effective_slt_labels, parse_slt_snippet, should_skip
    from run_slt import LABELS

    labels = {t: effective_slt_labels(LABELS + extra + sorted(target_labels(name)), name.split("/")[0])
              for t, (name, extra) in CENSUS_TARGETS.items()}
    files: dict[str, dict] = {}
    for order, (name, row) in enumerate(sorted(rows.items())):
        entry = files.setdefault(file_key(name), {"snippets": 0, "runnable": {t: 0 for t in CENSUS_TARGETS}})
        entry["snippets"] += 1
        snippet = parse_slt_snippet(name, file_key(name), order, row["CONTENT"] or "")
        agnostic = "backend_agnostic" in list(row["TAGS"] or [])
        for target, effective in labels.items():
            if agnostic and target != "duckdb":
                continue
            if not should_skip(snippet, effective)[0]:
                entry["runnable"][target] += 1
    return {"files": files}


def build(hand_dir: Path | None) -> dict:
    import featuremesh

    featuremesh.set_default("registry", featuremesh.RegistryDeployment.LOCAL)
    featuremesh.set_default("local.db_path", os.path.join(tempfile.mkdtemp(), "project.db"))
    corpus = fetch("TRUE")
    rows = {r["NAME"]: r for r in corpus.to_dict("records")}
    by_short = {short_id(n): n for n in rows}
    depends = {n: list(r["DEPENDS"] or []) for n, r in rows.items()}
    lock: dict = {"format": 1, "featuremesh": {"pip": featuremesh.__version__}, "corpus_tests": len(rows), "suites": {}}
    client = featuremesh.BatchClient(backend="duckdb")

    def query(sql: str) -> list[dict]:
        frame = client.query(sql).dataframe
        return [] if frame is None else frame.to_dict("records")

    for suite, spec in {**SUITES, **serving_suites(query)}.items():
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
        if suite == "fe_patterns":
            # Every task with a Rust twin needs its serving snippet: a missing one is a gap, not a skip.
            served = {short_id(n).removeprefix("fe_").removesuffix("_serving") for n in ids}
            missing = [t for names in spec["serving"]["tasks"].values() for t in names if t not in served]
            if missing:
                raise SystemExit(f"{suite}: no serving snippet in the wheel for {missing}")
        lock["suites"][suite] = entry
    lock["selection_sha256"] = sha256_text(json.dumps(lock["suites"], sort_keys=True))
    lock["census"] = census(rows)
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
