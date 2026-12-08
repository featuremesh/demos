# Checking the FeatureMesh audit (for coding agents)

Goal: in about ten minutes, tell the user whether the published correctness results for a release
hold on their machine. Work from this directory. Do not edit the lock or the published results.

1. Check the prerequisites: `just --version`, `docker version`. DuckDB needs no
   container. Other backends use the public demos stack one folder up (`docker compose up -d`
   there, ports 25432, 26379, 28080, 28123, 18010): if something already listens there, ask the
   user before starting or stopping anything.
2. `just audit-image <version>`: the runner image, Linux (the `featuremesh` wheels are Linux only)
   with the locked packages, hash-checked; a mismatch fails the build, which is itself a finding
   to report.
3. `just audit-in <version> audit-verify <version> duckdb 50 1`.
4. Read the output:
   - `N tests compared, 0 differ`: report the bound it prints (below about 3/N at 95 %) and that
     the sample was random with the seed you used. Suggest a second seed or another backend.
   - `differ` lines: each names a test (`file#id`), the published status and message, and yours.
     Open the snippet in the corpus (`lock/<version>/selection.json` has its text hash; the text is
     in the installed wheel: `SHOW TESTS WHERE NAME LIKE '%<id>'` through
     `featuremesh.BatchClient(backend="duckdb")`) and say whether the difference is the backend
     version (`results/<version>/manifest.json` lists ours), the environment, or the result.
   - `timing` lines: a pass became a timeout or the reverse. Report them apart; they say nothing
     about correctness.
5. Stop only what you started (`docker compose down` in the demos folder, if you started it).

What the results do not claim: anything outside the selection in `manifest.json` (corpus.suites),
the cloud warehouses, and performance across backends. Batch performance rows compare two queries
on the same backend, serving rows FeatureQL served against the hand-written Rust service on the
same machine, data and requests, and only when both returned the same values.
