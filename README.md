# CFS and EEVDF on shared CPUs

CIS 7000 project comparing stock Linux 6.6 EEVDF with a CFS restoration on the
same kernel base. New measurements use one CloudLab m510.

The [autonomous runner guide](benchmarks/rt-app/NODE-RUNNER.md) covers node
setup, kernel switching, unattended collection, resuming paused runs, and
incremental downloads. The laptop is only needed for setup, inspection,
downloads, and analysis.

[Scheduler tracing](benchmarks/rt-app/TRACING.md) adds pinned Perfetto tools,
separate diagnostic jobs, automated trace validation, and browser viewing.

[Experiment 1](benchmarks/rt-app/EXPERIMENT1.md) compares nonzero rt-app wake-up
lateness across 33 period/competitor combinations with separate scheduler traces.

- `profile.py`: the single-node m510 CloudLab profile.
- `configs/`, `patches/`, `scripts/`: pinned sources, CFS restoration, and builds.
- `benchmarks/rt-app/`: the active runner, workload definitions, validation,
  downloader, shared helpers, and regression tests.
- `tests/`: scheduler smoke checks.
- `results/`: local outputs and frozen harnesses; entirely Git-ignored.
- `work/`: recreatable source/build scratch space; Git-ignored.
- `archive/`: historical source retained for reference, outside the active code.

Run the local regression tests with:

```sh
python3 -B -m unittest discover -s benchmarks/rt-app -p 'test_*.py'
python3 -B -m unittest discover -s tests -p 'test_*.py'
```

The November 7 commissioning run verified autonomous kernel-reboot recovery.
It is not the final performance dataset. Earlier performance measurements and
conclusions are excluded from the fresh baseline.
