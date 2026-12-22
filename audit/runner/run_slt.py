"""Run the audit's locked SLT selection on one backend with the pinned featuremesh wheel.

The corpus ships inside the `featuremesh` package: the local engine translates (no registry, no
account), DuckDB runs in-process, serving runs in the embedded serving runtime, and postgres, trino
and clickhouse run on the public demos stack (`docker compose up` in the demos folder) through the
query helpers of the demos (`jupyter/libs/helpers/utils_db.py`). Connection settings: `../audit.env`
(the environment wins).

    python run_slt.py --lock ../lock/0.4.1/selection.json --backend duckdb --out raw/duckdb.jsonl
        [--suite correctness|tpch] [--names a,b,c | --sample 50 --seed 1] [--workers 8]
        [--sf 1] [--featuremeshd-host http://host.docker.internal:10090]

`--backend featuremeshd` serves the snippets through featuremeshd, the Rust serving runtime, instead
of the embedded one. featuremeshd loads its statements only from the managed registry, so this
backend translates and deploys there, with the project token in AUDIT_FEATUREMESHD_TOKEN (the one
featuremeshd was started with): the one part of the audit that needs a managed account. The managed
registry caps the queries in flight per project, so keep --workers low (3).

Output: one JSON line per result row of the harness (status, pass_kind, name, file, backend,
message, depends, bench, sql), the input of `tools/audit_results.py export|verify` and
`tools/audit_site.py`. The generated SQL is kept; result rows are not (the corpus in the wheel is the
oracle; a failure's message carries the rows that differ).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
AUDIT_ENV = HERE.parent / "audit.env"
DEMOS_JUPYTER = HERE.parents[1] / "jupyter"  # libs/helpers: the public demos' query helpers

# Same labels as FeatureMesh's pip conformance runs: known bugs and impossibilities are parked as
# skips (their gate names the reason), managed-only snippets need the managed registry.
LABELS = ["exclude-managed-only", "exclude-timeouts", "exclude-upstream-timeouts", "exclude-bugs", "exclude-sqlg-incompatibility"]
AGNOSTIC_BACKEND = "duckdb"
# Runner backend -> BatchClient target. The first audit's scope is duckdb, postgres, trino,
# clickhouse and serving; the others run the same way (a container profile of the demos compose, or
# cloud credentials: README.md, "Backends"). The SQL executor is `query_<backend>` of the demos helpers.
TARGETS = {
    "duckdb": "duckdb",
    "postgres": "postgres",
    "trino": "trino",
    "clickhouse": "clickhouse",
    "serving": "serving",
    "featuremeshd": "serving",
    "mysql": "mysql",
    "mariadb": "mysql/mariadb",
    "presto": "trino/presto",
    "presto_native": "trino/presto/native",
    "athena_local": "trino/athena/local",
    "athena": "trino/athena",
    "bigquery": "bigquery",
    "snowflake": "snowflake",
    "databricks": "databricks",
}
BACKENDS = tuple(TARGETS)
# `sql`: the SQL the pip library generated for this backend (the published page shows it per snippet).
ROW_FIELDS = ("status", "pass_kind", "name", "file", "backend", "message", "depends", "backend_agnostic", "bench", "sql")


def _quote(name: str) -> str:
    return "'" + name.replace("'", "''") + "'"


def wheel_fingerprint() -> dict:
    import featuremesh

    record = Path(featuremesh.__file__).resolve().parent.parent / f"featuremesh-{featuremesh.__version__}.dist-info" / "RECORD"
    return {
        "version": featuremesh.__version__,
        "record_sha256": hashlib.sha256(record.read_bytes()).hexdigest() if record.exists() else None,
    }


def setup_featuremesh() -> None:
    """The audit's settings (audit.env under the environment), the local registry on a fresh file."""
    import featuremesh

    for line in AUDIT_ENV.read_text().splitlines():
        name, sep, value = line.partition("=")
        if sep and not line.lstrip().startswith("#"):
            os.environ.setdefault(name.strip(), value.strip())
    featuremesh.set_default("registry", featuremesh.RegistryDeployment.LOCAL)
    featuremesh.set_default("local.db_path", os.path.join(tempfile.mkdtemp(), "project.db"))


def sql_executor(backend: str):
    """`query_postgres`, `query_trino` or `query_clickhouse` of the public demos helpers."""
    sys.path.insert(0, str(DEMOS_JUPYTER))
    from libs.helpers import utils_db

    return getattr(utils_db, f"query_{backend}")


def make_run(backend: str, workers: int, labels: list[str], featuremeshd_host: str) -> dict:
    import featuremesh

    if backend == "featuremeshd":
        featuremesh.set_default("registry", featuremesh.RegistryDeployment.MANAGED)
        featuremesh.set_default("serving", featuremesh.ServingDeployment.ONPREM)
        featuremesh.set_default("serving.host", featuremeshd_host)
        if os.environ.get("AUDIT_REGISTRY_URL"):  # a test registry instead of api.featuremesh.com
            featuremesh.set_default("managed.host", os.environ["AUDIT_REGISTRY_URL"])
        client = featuremesh.ServingClient(os.environ["AUDIT_FEATUREMESHD_TOKEN"])
    elif backend == "serving":
        featuremesh.set_default("serving", featuremesh.ServingDeployment.EMBEDDED)
        client = featuremesh.ServingClient()
    elif backend == "duckdb":
        client = featuremesh.BatchClient(backend="duckdb")
    else:
        client = featuremesh.BatchClient(backend=TARGETS[backend], sql_executor=sql_executor(backend))
    run = {"client": client, "max_workers": workers, "labels": labels}
    if backend != AGNOSTIC_BACKEND:
        run["exclude_tags"] = ["backend_agnostic"]
    return run


def serving_executors() -> dict:
    """Fixture executors of `using postgres|redis|sqlite` serving snippets (FM_SLT_POSTGRES_URL, FM_SLT_REDIS_URL)."""
    sys.path.insert(0, str(DEMOS_JUPYTER))
    from libs.helpers.serving_executors import make_serving_executors

    return make_serving_executors(
        postgres=os.environ.get("FM_SLT_POSTGRES_URL") or None,
        redis=os.environ.get("FM_SLT_REDIS_URL") or None,
        sqlite=":memory:",
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lock", required=True, help="selection.json written by lock_selection.py")
    ap.add_argument("--backend", required=True, choices=BACKENDS)
    ap.add_argument("--suite", default="correctness", help="an SLT suite of the lock: correctness, tpch (fe_patterns: run_serving.py)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--names", default="", help="comma-separated snippet names (a rerun)")
    ap.add_argument("--sample", type=int, default=0, help="random sample of N tests of the suite")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--workers", type=int, default=int(1.5 * (os.cpu_count() or 8)))
    ap.add_argument("--sf", default=None, help="bench suites: scale factor (jinja var sf)")
    ap.add_argument("--featuremeshd-host", default="http://host.docker.internal:10090", help="--backend featuremeshd: its HTTP serving address")
    args = ap.parse_args()
    if args.backend == "featuremeshd" and not os.environ.get("AUDIT_FEATUREMESHD_TOKEN"):
        print("--backend featuremeshd needs AUDIT_FEATUREMESHD_TOKEN: the managed registry token featuremeshd syncs from")
        return 2

    lock = json.loads(Path(args.lock).read_text())
    suite = lock["suites"][args.suite]
    if suite.get("serving") is not None:
        print(f"{args.suite} is a serving suite: run it with run_serving.py")
        return 2
    import featuremesh
    from featuremesh import sltest_multi

    fingerprint = wheel_fingerprint()
    if fingerprint["version"] != lock["featuremesh"]["pip"]:
        print(f"featuremesh {fingerprint['version']} installed, the lock pins {lock['featuremesh']['pip']}")
        return 2
    setup_featuremesh()

    names = [n for n in args.names.split(",") if n]
    if args.sample:
        names = sorted(random.Random(args.seed).sample(suite["ids"], min(args.sample, len(suite["ids"]))))
    where = f"NAME IN ({', '.join(_quote(n) for n in names)})" if names else suite["where"]

    labels = list(LABELS)
    if args.backend == "serving":
        # Snippets that drive featuremeshd (hook events, TEST SERVING, RECOMPUTE MATERIALIZED VIEW)
        # skip on embedded serving. featuremesh 0.4.3 adds this label itself; older locks need it here.
        labels.append("exclude-featuremeshd-only")
    bench = None
    jinja_vars = None
    if suite.get("bench") is not None:
        bench = dict(suite["bench"])
        if args.sf is not None:
            jinja_vars = {"sf": str(args.sf)}
            # Expected blocks hold the rows of the smallest scale: compare members to the reference instead.
            bench["skip_expected_rows"] = str(args.sf) != suite.get("expected_sf", "")
    fetch_client = featuremesh.BatchClient(backend="duckdb")  # the corpus of the installed wheel, before any managed default
    run = make_run(args.backend, args.workers, labels, args.featuremeshd_host)
    started = time.time()
    results = sltest_multi(
        [run],
        where=where,
        order_by="ASC",
        limit=100000,
        halt_on_fail=False,
        retries=[],
        max_workers=args.workers,
        serving_executors=serving_executors(),
        fetch_client=fetch_client,
        jinja_vars=jinja_vars,
        bench=bench,
    ).records
    elapsed = time.time() - started
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w") as fh:
        fh.write(json.dumps({"kind": "header", "backend": args.backend, "suite": args.suite, "featuremesh": fingerprint,
                             "selection_sha256": lock["selection_sha256"], "names": names or None,
                             "sample": args.sample or None, "seed": args.seed if args.sample else None,
                             "sf": args.sf, "wall_seconds": round(elapsed, 1)}) + "\n")
        for row in results:
            fh.write(json.dumps({k: row.get(k) for k in ROW_FIELDS}, default=str) + "\n")
    counts: dict[str, int] = {}
    for row in results:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    print(f"{args.backend} {args.suite}: {len(results)} rows in {elapsed:.0f} s {counts} -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
