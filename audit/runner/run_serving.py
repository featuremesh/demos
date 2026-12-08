"""Serving latency of the audit: `featuremesh.bench_multi` on the locked fe_patterns tasks.

    python run_serving.py --lock ../lock/0.4.2/selection.json --out ../results/0.4.2/raw/fe_patterns.embedded.jsonl
        [--runtime embedded|featuremeshd] [--concurrency 1,8,32] [--tasks a_row_numeric,c13_last_k] [--sf 0.001]

A thin call to the pip library's serving bench, as is: it loads the suite's data at the locked scale
factor into the Postgres store the suite names (the public demos Postgres, port 25432), builds and
starts the hand-written Rust service (`code@rust`) and the Rust load driver from the code that ships
in the wheel (needs cargo), serves the FeatureQL solutions with the embedded runtime
(`serving@embedded`) or by featuremeshd (`serving@featuremeshd`), checks that both sides answer a
sample of requests with the same values, then times p50 / p99 and calls per second at each
concurrency level with the same requests, one side at a time. This script only writes the records.

featuremeshd needs a FeatureMesh managed account, by design: it loads its statements only from the
managed registry (https://api.featuremesh.com), so this runtime deploys the suite there with the
project token in AUDIT_FEATUREMESHD_TOKEN, the one featuremeshd itself was started with. The embedded
runtime needs nothing but the pip library.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from run_slt import setup_featuremesh, wheel_fingerprint


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lock", required=True, help="selection.json written by lock_selection.py")
    ap.add_argument("--suite", default="fe_patterns")
    ap.add_argument("--out", required=True)
    ap.add_argument("--tasks", default="", help="comma-separated task ids (a partial run, not publishable)")
    ap.add_argument("--sf", default=None, help="scale factor of the data (default: the lock's)")
    ap.add_argument("--runtime", choices=["embedded", "featuremeshd"], default="embedded")
    ap.add_argument("--concurrency", default="1,8,32", help="callers in flight, comma list")
    ap.add_argument("--featuremeshd-host", default="http://host.docker.internal:10090", help="featuremeshd's HTTP serving address")
    args = ap.parse_args()

    lock = json.loads(Path(args.lock).read_text())
    serving = lock["suites"][args.suite]["serving"]
    import featuremesh

    if featuremesh.__version__ != lock["featuremesh"]["pip"]:
        print(f"featuremesh {featuremesh.__version__} installed, the lock pins {lock['featuremesh']['pip']}")
        return 2
    setup_featuremesh()
    if args.runtime == "embedded":
        featuremesh.set_default("serving", featuremesh.ServingDeployment.EMBEDDED)
        serving_client = featuremesh.ServingClient()
        fetch_client = featuremesh.BatchClient(backend="duckdb")
    else:
        token = os.environ.get("AUDIT_FEATUREMESHD_TOKEN")
        if not token:
            print("--runtime featuremeshd needs AUDIT_FEATUREMESHD_TOKEN: the managed registry token featuremeshd syncs from")
            return 2
        featuremesh.set_default("registry", featuremesh.RegistryDeployment.MANAGED)
        featuremesh.set_default("serving", featuremesh.ServingDeployment.ONPREM)
        featuremesh.set_default("serving.host", args.featuremeshd_host)
        serving_client = featuremesh.ServingClient(token)
        # The serving client keeps the managed registry it deploys to (host and token, read at
        # construction). Everything else reads the wheel's local registry: the suite, its tests and
        # the data snippets (the locked corpus, and no managed reads, whose gateway can time out).
        featuremesh.set_default("registry", featuremesh.RegistryDeployment.LOCAL)
        fetch_client = featuremesh.BatchClient(backend="duckdb")
    locked = [t for tasks in serving["tasks"].values() for t in tasks]
    names = [t for t in args.tasks.split(",") if t]
    if any(t not in locked for t in names):
        print(f"not in the locked selection: {[t for t in names if t not in locked]}")
        return 2
    sf = str(args.sf or serving["sf"])
    started = time.time()
    result = featuremesh.bench_multi(
        serving["benchmark"],
        serving_clients=[serving_client],
        fetch_client=fetch_client,
        allow_managed=args.runtime == "featuremeshd",
        where="TASK IN (" + ", ".join(f"'{t}'" for t in names or locked) + ")",
        contenders=serving["contenders"],
        params={"sf": sf},
        serving_options={"concurrency": [int(c) for c in args.concurrency.split(",")]},
        quiet=False,
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w") as fh:
        fh.write(json.dumps({"kind": "header", "backend": "serving", "suite": args.suite, "featuremesh": wheel_fingerprint(),
                             "selection_sha256": lock["selection_sha256"], "names": names or None, "sample": None,
                             "sf": sf, "runtime": args.runtime, "concurrency": args.concurrency,
                             "featuremeshd_host": args.featuremeshd_host if args.runtime == "featuremeshd" else None, "wall_seconds": round(time.time() - started, 1), "env": result.env}) + "\n")
        for record in result.records:
            if record.get("measure") == "serving":
                fh.write(json.dumps({"serving": record}, default=str) + "\n")
    print(result.summary().to_string())
    return 0


if __name__ == "__main__":
    sys.exit(main())
