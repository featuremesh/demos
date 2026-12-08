"""Record the audit environment: package versions and hashes, backend versions, image digests, machine.

    python environment.py --requirements ../lock/0.4.1/requirements.txt --images images.json --out env.json

Asks each backend of the public demos stack for its version (through the demos helpers). `--images`
is the `docker inspect` digest list that `just audit-env` writes; `--machine-label` names the
machine in the manifest.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import sys
from datetime import date
from importlib import metadata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_slt import setup_featuremesh, sql_executor  # noqa: E402

PINNED = ("featuremesh", "featuremesh-serving-runtime", "duckdb", "psycopg2-binary", "trino", "clickhouse-connect")


def requirement_hashes(path: Path) -> dict[str, dict]:
    """`name==version` and its sha256 hashes from a `uv pip compile --generate-hashes` file."""
    out: dict[str, dict] = {}
    current = None
    for line in path.read_text().splitlines():
        match = re.match(r"^([A-Za-z0-9_.\-\[\]]+)==([^\s\\]+)", line)
        if match:
            current = match.group(1).split("[")[0].lower()
            out[current] = {"version": match.group(2), "sha256": []}
        for digest in re.findall(r"--hash=sha256:([0-9a-f]{64})", line):
            if current:
                out[current]["sha256"].append(digest)
    return out


def backend_versions() -> dict[str, str]:
    import duckdb

    versions = {"duckdb": duckdb.__version__}
    probes = {
        "postgres": "SELECT version() AS v",
        "trino": "SELECT node_version AS v FROM system.runtime.nodes LIMIT 1",
        "clickhouse": "SELECT version() AS v",
    }
    for name, sql in probes.items():
        try:
            versions[name] = str(sql_executor(name)(sql).iloc[0, 0])
        except Exception as exc:  # noqa: BLE001
            versions[name] = f"unavailable: {str(exc).splitlines()[0][:120]}"
    try:
        versions["serving"] = "featuremesh-serving-runtime " + metadata.version("featuremesh-serving-runtime") + " (embedded)"
    except metadata.PackageNotFoundError:
        versions["serving"] = "unavailable: featuremesh-serving-runtime not installed"
    return versions


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--requirements", required=True, type=Path)
    ap.add_argument("--images", type=Path, default=None)
    ap.add_argument("--machine-label", default=os.environ.get("AUDIT_MACHINE", "local"))
    ap.add_argument("--machine-spec", default=os.environ.get("AUDIT_MACHINE_SPEC", ""))
    ap.add_argument("--note", action="append", default=[])
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()
    setup_featuremesh()  # audit.env: where the demos backends listen
    hashes = requirement_hashes(args.requirements)
    installed = {name: metadata.version(name) for name in PINNED if _installed(name)}
    images = json.loads(args.images.read_text()) if args.images and args.images.exists() else {}
    machine = args.machine_label
    env = {
        "featuremesh": {
            "pip": installed.get("featuremesh"),
            "serving_runtime": installed.get("featuremesh-serving-runtime"),
            "wheels_sha256": {k: hashes.get(k, {}).get("sha256", []) for k in ("featuremesh", "featuremesh-serving-runtime")},
            "requirements_lock": str(args.requirements),
            "featuremeshd_image": images.get("featuremeshd"),
        },
        "machines": {
            machine: {
                "label": machine,
                "spec": args.machine_spec,
                "cpus": os.cpu_count(),
                "platform": platform.platform(),
                "python": platform.python_version(),
            }
        },
        "backends": {
            name: {"version": version, "machine": machine, "image": images.get(name)}
            for name, version in backend_versions().items()
        },
        "packages": installed,
        "notes": args.note,
        "date": date.today().isoformat(),  # the run date: the site shows it, whenever it is rebuilt
    }
    args.out.write_text(json.dumps(env, indent=1, sort_keys=True) + "\n")
    print(json.dumps(env["backends"], indent=1))
    return 0


def _installed(name: str) -> bool:
    try:
        metadata.version(name)
        return True
    except metadata.PackageNotFoundError:
        return False


if __name__ == "__main__":
    sys.exit(main())
