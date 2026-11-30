# rt-app workload and measurement protocol

Use the [autonomous node runner](NODE-RUNNER.md) to collect new datasets on one
m510. `sweep.py` defines workloads and validates raw logs; `protocol.py` defines
repeat ordering, comparison identity, plan validation, and admission timing.

## Matrix

All measured threads use CPU 2, `SCHED_OTHER`, and nice 0. The periodic thread
starts after 500 ms to allow busy competitors to start. Competitors run finite
amounts of fixed work without sleeping.

| Family | Work / period, in microseconds |
| --- | --- |
| Work sweep | Work = 100, 250, 500, 1000, 2000, 4000, 6000, 8000; period = 10000 |
| Period sweep | Work = 1000; period = 2000, 5000, 10000, 20000, 50000, 100000 |
| Timescale sweep | 100/1000, 200/2000, 500/5000, 1000/10000, 2000/20000, 5000/50000, 10000/100000 |

Overlaps are deduplicated into 19 work/period pairs. Each is tested with 0, 1,
2, 4, 8, and 16 competitors. Five repeats on both kernels produce 1,140
measured runs. Use a fresh calibration from the selected node, fixed across
both kernels. Work durations represent calibrated computation, not guaranteed
elapsed CPU time.

Preview the matrix and its estimated duration:

```sh
python3 benchmarks/rt-app/sweep.py --repeats 5 \
  --calibration "${CALIBRATION:?Set the fresh numeric calibration}"
```

Each measured run has at least 30 seconds of nominal periods and at least
1,000 activations. A separate warmup has at least one second and 100
activations. Absolute timers preserve scheduled releases when jobs become
late. Finite background work is sized to outlast the foreground, including
under overload; validation must establish actual coverage from the logs.
The finite budget includes the initial delay and an eightfold margin because
fixed work can finish faster after frequency rises under sustained load. Extra
background work after the foreground ends is excluded from throughput metrics;
its time still counts toward admission and watchdog budgets.

## Ordering and environment

Kernel order reverses each repeat: EEVDF/CFS, then CFS/EEVDF, and so on. The
same seeded case order is used within each pair. The runner controls reboots
on the node, saves progress to disk, and resumes after CloudLab startup.

The controller runs on CPU 0. CPU 2's SMT sibling is offlined after each boot.
The node identity, benchmark source, rt-app binary, normalized kernel config,
calibration, and recorded CPU settings must match. Frequency settings are
recorded and compared; constant clock frequency is not guaranteed by this
runner. Avoid unrelated work during measurements. Downloads through the
provided helper wait for gaps between measurements.

## Metrics and validation

- Completion latency per job is `c_period - slack`; negative slack is a missed
  deadline. Late jobs finish and remain in the dataset.
- Summaries include per-run latency percentiles, maximum latency, deadline
  misses, and time-binned latency. Preserve per-run variation when comparing
  schedulers; individual jobs within a run are not independent repeats.
- Background throughput counts complete work chunks wholly inside the
  foreground's actual observed interval. Exclude the background-only tail and
  partly overlapping chunks. Every competitor must cover the whole interval.
- Reject missing, truncated, reordered, or wrong-configuration logs, incorrect
  scheduling groups or affinity, changed kernel logs, and kernel taint.
- Run scheduler smoke checks after every boot. Diagnostic tracing is separate
  from performance collection.

Raw logs, metadata, boot checks, checksums, and frozen source stay under the
node's `results/DATASET/`. Download completed runs with `fetch_results.py` into
the laptop's Git-ignored `results/`. The saved harness validates downloaded
runs in isolated Python, independently of changes to the local source.

The [historical source archive](../../archive/README.md) holds the retired
controllers, pilot analysis, hypothesis plans, and ablations. Their old
performance conclusions are excluded from the fresh baseline.
