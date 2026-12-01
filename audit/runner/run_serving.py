"""Serving latency of the audit: `featuremesh.bench_multi` on the locked fe_patterns tasks.

    python run_serving.py --lock ../lock/0.4.2/selection.json --out ../results/0.4.2/raw/fe_patterns.serving.jsonl
        [--tasks a_row_numeric,c13_last_k] [--sf 0.001]

A thin call to the pip library's serving bench, as is: it loads the suite's data at the locked scale
factor into the Postgres store the suite names (the public demos Postgres, port 25432), builds and
starts the hand-written Rust service (`code@rust`) and the Rust load driver from the code that ships
in the wheel (needs cargo), serves the FeatureQL solutions with the embedded runtime
(`serving@embedded`), checks that both sides answer a sample of requests with the same values, then
times p50 / p99 with the same requests, one side at a time. This script only writes the records.
"""

from __future__ import annotations

import argparse
import json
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
    args = ap.parse_args()

    lock = json.loads(Path(args.lock).read_text())
    serving = lock["suites"][args.suite]["serving"]
    import featuremesh

    if featuremesh.__version__ != lock["featuremesh"]["pip"]:
        print(f"featuremesh {featuremesh.__version__} installed, the lock pins {lock['featuremesh']['pip']}")
        return 2
    setup_featuremesh()
    featuremesh.set_default("serving", featuremesh.ServingDeployment.EMBEDDED)
    locked = [t for tasks in serving["tasks"].values() for t in tasks]
    names = [t for t in args.tasks.split(",") if t]
    if any(t not in locked for t in names):
        print(f"not in the locked selection: {[t for t in names if t not in locked]}")
        return 2
    sf = str(args.sf or serving["sf"])
    started = time.time()
    result = featuremesh.bench_multi(
        serving["benchmark"],
        serving_clients=[featuremesh.ServingClient()],
        fetch_client=featuremesh.BatchClient(backend="duckdb"),
        where="TASK IN (" + ", ".join(f"'{t}'" for t in names or locked) + ")",
        contenders=serving["contenders"],
        params={"sf": sf},
        quiet=False,
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w") as fh:
        fh.write(json.dumps({"kind": "header", "backend": "serving", "suite": args.suite, "featuremesh": wheel_fingerprint(),
                             "selection_sha256": lock["selection_sha256"], "names": names or None, "sample": None,
                             "sf": sf, "wall_seconds": round(time.time() - started, 1), "env": result.env}) + "\n")
        for record in result.records:
            if record.get("measure") == "serving":
                fh.write(json.dumps({"serving": record}, default=str) + "\n")
    print(result.summary().to_string())
    return 0


if __name__ == "__main__":
    sys.exit(main())
