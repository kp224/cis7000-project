# Historical source archive

`legacy-2026-11-07.tar.gz` preserves the source immediately before the cleanup:

- the retired laptop-controlled sweep and original contention workflow;
- hypothesis and ablation scripts, their tests, and historical documentation;
- the former AMD profile and build-script variant;
- small setup, review, and source-bundle artifacts from previous nodes.

It includes shared dependencies and the pre-cleanup runner source as context.
This is reference material, not an active experiment workflow. Its performance
claims and old measurements are untrusted. Start new work with the current
[node runner](../benchmarks/rt-app/NODE-RUNNER.md).

Each archived file is covered by the embedded `MANIFEST.json`. The archive's
SHA-256 is `1b98012c2aae91f54c4762362d9b22a52adb84fd9a3d74a1410cac5af0c9aa75`.
Do not extract it over the active checkout; inspect it in a separate directory.

The obsolete raw data under `work/results-before-external-2026-10-26/`, clean
kernel checkouts, analysis virtual environment, and plotting caches were
removed. They are not in this source archive. Current commissioning data and
their frozen harnesses remain unchanged under the Git-ignored `results/`.
