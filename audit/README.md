# FeatureMesh public audit

Every number here comes from published artefacts only: the `featuremesh` wheel from PyPI (its
translator, the test corpus, the benchmark suites and their hand-written Rust services ship inside
it), the embedded serving runtime wheel, and the public demos stack (`../docker-compose.yml`, public
images). Nothing else is needed: this folder holds the selection, thin scripts that call the
library's own test and bench functions (`featuremesh.sltest_multi`, `featuremesh.bench_multi`), and
the exporter. Anyone can rerun all of it or a sample and diff the result against what we published.

## What the audit covers

| Part | Selection | Backends |
|---|---|---|
| Correctness | The snippets of the public docs and the LLM pages (`docs/`, `llms/` in the corpus): about 1,500 statements, the ones a reader copies. Managed-only snippets (they need the managed registry) and snippets tagged `no-audit` (illustrative, not a claim) are listed as exclusions. | DuckDB, Postgres, Trino, ClickHouse, serving (embedded runtime) |
| Performance, batch | TPC-H (derived from TPC-H): each FeatureQL solution against the official query, same backend, same data | DuckDB |
| Performance, serving | 24 fe_patterns tasks, chosen to cover the benchmark's groups (S1 to S7), not by ratio: FeatureQL served by the embedded runtime against the hand-written Rust service | serving |

Serving runs the same correctness snippets as the batch backends and is checked against the same
expected blocks: a serving pass returns what the batch run returns.

TPC-H runs on DuckDB only: the corpus generates the TPC-H data with the DuckDB tpch extension and
holds the official queries in DuckDB's dialect; a Postgres run would need the data copied into
Postgres and the official queries in Postgres' dialect, neither of which the wheel ships today.

Not covered: TPC-DS, the cloud warehouses (BigQuery, Snowflake, Databricks, Athena need your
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
  FeatureQL / Rust (with the spread of the per-round ratios) are kept. The target is 1.2x; a task
  above it is published as it is, and each release adds a column so progress shows.
  `k_decision` (S6) and `o03_wide` (S7) are gated as known bugs in 0.4.2 (their serving
  translation times out): they stay in the table without a time.

## Rerun

Requirements: Python 3.12+, Docker, `just`, and for the serving part a Rust toolchain (`cargo`,
<https://rustup.rs>): the library builds the hand-written Rust service and the load driver from the
code in the wheel. On Linux, add `127.0.0.1 host.docker.internal` to `/etc/hosts` (the docs
snippets and the serving benchmark name the demos Postgres that way).

```bash
# 1. The library, pinned and hash-checked: featuremesh[serving]==<version> and the drivers
python -m venv .venv && . .venv/bin/activate
just audit-install 0.4.2

# 2. The backends: the public demos stack, one folder up
(cd .. && cp .env.example .env && docker compose up -d postgres redis trino clickhouse fastapi)

# 3. Rerun and compare
just audit-verify 0.4.2 duckdb 50 1        # 50 random tests (seed 1) on DuckDB, diffed against the published run
just audit-verify 0.4.2 postgres 200 42    # another backend, sample and seed
just audit-run 0.4.2 trino                 # a whole backend: results/0.4.2/raw/correctness.trino.jsonl
just audit-serving 0.4.2 a_row_numeric,c13_last_k   # a few serving tasks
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
      "labels": ["exclude-managed-only", "exclude-timeout", "exclude-bugs", "exclude-sqlg-incompatibility"]}],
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
just audit-lock 0.4.2 && just audit-install 0.4.2 && just audit-select 0.4.2   # once per release, committed
just audit-env 0.4.2 <machine> "<spec>"
just audit-run-all 0.4.2
just audit-export 0.4.2                                                          # results/ and results/index.html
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
                                  the 24 serving task ids and the scale factor
lock/<version>/hand/<suite>/      the hand-written reference queries, one file per bench group
results/<version>/manifest.json   environment (packages, images, machine), corpus, summary
results/<version>/tests.json      the test index: files sorted by key, snippets in file order
results/<version>/slt/<backend>.json    status string and failure messages
results/<version>/bench/<suite>.json    one row per (group, backend, member); fe_patterns: one row per
                                        task with p50 and p99 of both sides
results/index.json, index.html    the audited releases and the rendered page
audit.env                         where the demos backends listen
runner/                           lock_selection.py, run_slt.py, run_serving.py, environment.py
tools/                            audit_results.py (export, verify), audit_page.py (the page); standard library only
```
