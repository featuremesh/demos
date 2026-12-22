# FeatureMesh public audit

Every number here comes from published artefacts only: the `featuremesh` wheel from PyPI (its
translator, the test corpus, the benchmark suites and their hand-written Rust services ship inside
it), the embedded serving runtime wheel, and the public demos stack (`../docker-compose.yml`, public
images). Nothing else is needed: this folder holds the selection, thin scripts that call the
library's own test and bench functions (`featuremesh.sltest_multi`, `featuremesh.bench_multi`), and
the exporter. Anyone can rerun all of it or a sample and diff the result against what we published.

One exception, by design: the featuremeshd serving runtime needs a FeatureMesh managed account.
featuremeshd (the Rust daemon) loads its statements only from the managed registry, so its serving
timings need a managed project token (`AUDIT_FEATUREMESHD_TOKEN`). Without one, everything else runs, and
the featuremeshd numbers are the one part you cannot rerun.

The featuremeshd stack differs from the public demos one in three ways, all needed by the docs snippets
(0.4.3): its configuration turns on the docs' test controls and hooks and polls the registry every 5 s
(`results/<version>/featuremeshd.config.yaml`); a Redpanda broker serves the hook snippets on port 29093;
and the demos Postgres allows 400 connections (featuremeshd keeps pools for every loaded suite).

Reruns: a snippet that fails in the full run is run again on its own, one worker
(`raw/correctness.<backend>.rerun.jsonl`). If it passes there, the failure came from the run (parallel
workers sharing one registry; 0.4.3: the managed registry's 15 s cut and its limit of 3 concurrent
queries, and on DuckDB another snippet's features in the same namespace), so it counts as passed; the
published `slt/<backend>.json` keeps the full run's status and message under `first_run`, and the
site shows them in the snippet's reason. A snippet that returns the expected rows but different
compiler warnings also counts as passed, with the warning difference in its reason.

## What the audit covers

| Part | Selection | Backends |
|---|---|---|
| Correctness | The snippets of the public docs and the LLM pages (`docs/`, `llms/` in the corpus): about 1,500 statements, the ones a reader copies. Managed-only snippets (they need the managed registry) and snippets tagged `no-audit` (illustrative, not a claim) are listed as exclusions. | DuckDB, Postgres, Trino, ClickHouse, serving (embedded runtime); featuremeshd as a sixth column when its run exists (it needs a managed account) |
| Performance, batch | TPC-H and, from 0.4.3, TPC-DS (derived from TPC-H, TPC-DS): each FeatureQL solution against the official query, same backend, same data | DuckDB |
| Performance, serving | The serving suites with a hand-written Rust twin (0.4.2: 24 fe_patterns tasks; 0.4.3: 66 tasks in six suites, fe_patterns, psbench, fraud, ranking, feed and ads), chosen to cover each benchmark's groups, not by ratio: FeatureQL served against the hand-written Rust service, at 1, 8 and 32 concurrent callers, by two runtimes: the pip library's embedded runtime, and featuremeshd (the Rust daemon; it needs a managed account, its statements are translated and deployed through the managed registry) | serving |

Serving runs the same correctness snippets as the batch backends and is checked against the same
expected blocks: a serving pass returns what the batch run returns.

TPC-H and TPC-DS run on DuckDB only: the corpus generates their data with the DuckDB tpch and tpcds
extensions and holds the official queries in DuckDB's dialect; a Postgres run would need the data copied into
Postgres and the official queries in Postgres' dialect, neither of which the wheel ships today.

Not covered: TPC-DS before 0.4.3, the cloud warehouses (BigQuery, Snowflake, Databricks, Athena need your
accounts; they can be run, see Backends), the rest of the corpus, fuzzing, and statistical claims
beyond the sample bound below.

How to read a result:

- Each backend has one status character per test, in the order of `tests.json`.
  `P` rows match, `E` the expected error, `U` refused as not supported as expected, `F` fail,
  `T` timeout, `B` blocked by a failed dependency, `K` skipped as a known bug, `I` impossible on
  this backend by design, `S` skipped by another gate (another backend, a backend-agnostic snippet
  run on DuckDB only). The reason of every gate is in the snippet, in the corpus.
- A pass means the backend returned the snippet's expected block. No result rows are stored: the
  corpus in the wheel is the oracle.
- A batch timing is published only when the two queries returned the same rows. Both median times
  and the paired ratio (with its interval) are kept. Ratios compare queries on the same backend,
  never backends with each other.
- Serving: both sides run on the same machine, read the same data (the scale factor is in the
  results; the lock sets it, 0.001 by default) from the same Postgres store, and answer the same
  requests, one request per call, through the same Rust load driver, one side at a time, rounds in
  rotating order. Before any timing, both answer a sample of requests and must return the same
  values; a task whose answers differ has no time. p50 and p99 of both sides and the p50 ratio
  FeatureQL / Rust (with the spread of the per-round ratios) are kept, per runtime and per number
  of concurrent callers. A ratio is published as it is, whatever its value.
  `k_decision` (S6) and `o03_wide` (S7) are gated as known bugs in 0.4.2 (their serving
  translation times out): they stay in the table without a time.

## Rerun

Requirements: Docker and `just`. The `featuremesh` wheels are Linux only, so the scripts run in
the runner image (`runner/Dockerfile`: Python 3.12, the locked packages, hash-checked, and the Rust
toolchain the library uses to build the hand-written Rust service and the load driver from the code
in the wheel). `just audit-in <version> <recipe>` runs a recipe inside it, next to the demos stack.
On a Linux host with Python 3.12 and `cargo`, `just audit-install <version>` installs the same
packages in a virtual environment instead; add `127.0.0.1 host.docker.internal` to `/etc/hosts`
(the docs snippets and the serving benchmark name the demos Postgres that way).

```bash
# 1. The runner image: featuremesh[serving,server]==<version> and the drivers, pinned and hash-checked
just audit-image 0.4.2

# 2. The backends: the public demos stack, one folder up
(cd .. && cp .env.example .env && docker compose up -d postgres redis trino clickhouse fastapi)

# 3. Rerun and compare
just audit-in 0.4.2 audit-verify 0.4.2 duckdb 50 1        # 50 random tests (seed 1) on DuckDB, diffed against the published run
just audit-in 0.4.2 audit-verify 0.4.2 postgres 200 42    # another backend, sample and seed
just audit-in 0.4.2 audit-run 0.4.2 trino                 # a whole backend: results/0.4.2/raw/correctness.trino.jsonl
just audit-in 0.4.2 audit-serving 0.4.2 embedded a_row_numeric,c13_last_k   # a few serving tasks
```

The same as Python calls, without `just` (from `runner/`):

```python
import json
import featuremesh
from run_slt import setup_featuremesh, sql_executor   # audit.env, local registry, the demos helpers

setup_featuremesh()
lock = json.load(open("../lock/0.4.2/selection.json"))

pg = featuremesh.BatchClient(backend="postgres", sql_executor=sql_executor("postgres"))
featuremesh.sltest_multi(
    [{"client": pg, "exclude_tags": ["backend_agnostic"],
      "labels": ["exclude-managed-only", "exclude-timeouts", "exclude-upstream-timeouts", "exclude-bugs", "exclude-sqlg-incompatibility"]}],
    where=lock["suites"]["correctness"]["where"],
).summary()

featuremesh.set_default("serving", featuremesh.ServingDeployment.EMBEDDED)
featuremesh.bench_multi(
    "fe_patterns",
    serving_clients=[featuremesh.ServingClient()],
    fetch_client=featuremesh.BatchClient(backend="duckdb"),
    contenders=["serving", "code@rust"],
    where="TASK IN ('a_row_numeric', 'c13_last_k')",
    params={"sf": "0.001"},
).summary()
```

`audit-verify` prints the tests that differ, timeouts apart (a slower machine can turn a pass into
a timeout). When every compared test matches, it prints the bound of a random sample: the share
of misreported tests is below about 3/n at 95 % confidence (n = 200: under 1.5 %).

To change a hand query, edit `lock/<version>/hand/...` and compare by hand: the published ratios
use the queries as locked. To publish a full audit (FeatureMesh does this per release):

```bash
just audit-lock 0.4.2 && just audit-image 0.4.2 && just audit-in 0.4.2 audit-select 0.4.2   # once per release, committed
just audit-env 0.4.2 <machine> "<spec>"
AUDIT_FEATUREMESHD_TOKEN=... just audit-in 0.4.2 audit-run-all 0.4.2   # the managed account token adds the featuremeshd runtime
just audit-in 0.4.2 audit-export 0.4.2                                 # results/<version>/ and the site, results/<version>/site
```

## Backends

Connection settings are in `audit.env` (the defaults of the demos compose; a variable set in the
environment wins). Each backend runs through `query_<backend>` of the demos query helpers
(`../jupyter/libs/helpers/utils_db.py`), the executors of FeatureMesh's own test campaigns.

| `--backend` | What you need | In the published scope |
|---|---|---|
| `duckdb`, `serving` | nothing (in-process, embedded runtime) | yes |
| `postgres`, `trino`, `clickhouse` | the default demos stack: `docker compose up -d` | yes |
| `mysql`, `mariadb`, `presto`, `presto_native`, `athena_local` | a profile of the demos compose: `docker compose --profile <mysql\|mariadb\|presto\|presto-native\|athena-local> up -d` | no |
| `bigquery` | `BIGQUERY_PROJECT` and Google application default credentials | no |
| `snowflake` | `SNOWFLAKE_ACCOUNT`, `SNOWFLAKE_USER` and one of `SNOWFLAKE_PASSWORD`, `SNOWFLAKE_TOKEN`, `SNOWFLAKE_PRIVATE_KEY_PATH` (or `SNOWFLAKE_CONNECTION_NAME`); optional `SNOWFLAKE_WAREHOUSE`, `SNOWFLAKE_DATABASE`, `SNOWFLAKE_SCHEMA`, `SNOWFLAKE_ROLE`; `pip install snowflake-connector-python` | no |
| `databricks` | `DATABRICKS_SERVER_HOSTNAME`, `DATABRICKS_HTTP_PATH` and `DATABRICKS_TOKEN` (or `DATABRICKS_CLIENT_ID` and `DATABRICKS_CLIENT_SECRET`); `pip install databricks-sql-connector` | no |
| `athena` | `ATHENA_S3_STAGING_DIR`, AWS credentials (the boto3 chain), optional `ATHENA_REGION`, `ATHENA_WORKGROUP`; `pip install pyathena` | no |

The demos compose also has a `risingwave` profile and a `query_risingwave` helper; the library does
not accept RisingWave as a batch backend, so it is not an audit backend.

## Files

```
lock/<version>/requirements.txt   hash-locked packages (featuremesh[serving], drivers)
lock/<version>/selection.json     locked snippet ids per suite, their dependencies, exclusions, text hashes;
                                  each serving suite's task ids and scale factor; from 0.4.3 `census`:
                                  per corpus file, snippets and how many each target can run (the
                                  denominators of the site's coverage grid)
lock/<version>/hand/<suite>/      the hand-written reference queries, one file per bench group
results/<version>/manifest.json   environment (packages, images, machine), corpus, summary
results/<version>/tests.json      the test index: files sorted by key, snippets in file order
results/<version>/slt/<backend>.json    status string and failure messages
results/<version>/bench/<suite>.json    one row per (group, backend, member) for a batch suite (tpch,
                                        tpcds); for a serving suite one row per task, runtime and
                                        callers with p50 and p99 of both sides
results/index.json                the audited releases
results/<version>/site/           the published site: index.html and data/*.json (conformance per chapter,
                                  with a featuremeshd column when raw/correctness.featuremeshd.jsonl
                                  exists; failures; batch.json: TPC-H, TPC-DS; serving.json: per
                                  suite, task, runtime and number of callers; coverage.json: corpus
                                  directories x targets, snippets audited / runnable), the Rust
                                  services as locked (data/<benchmark>/rust/<path>.txt, from 0.4.3),
                                  and plain/: the same results as static HTML without JavaScript, for
                                  robots, LLMs and text browsers (one page per corpus file)
audit.env                         where the demos backends listen
runner/                           lock_selection.py, run_slt.py, run_serving.py, environment.py
lock/<version>/corpus.json        the locked snippets' text and the Rust sources, as read from the wheel:
                                  `rust` (each task's own file) and, from 0.4.3 (format 2), `rust_files`
                                  (every file of each serving suite's Rust service)
tools/                            audit_results.py (export, verify), audit_site.py (the site),
                                  audit_plain.py (its no-JavaScript pages); standard library only
```
