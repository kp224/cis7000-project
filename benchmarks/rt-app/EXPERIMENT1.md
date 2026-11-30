# Experiment 1: period versus wake-up delay

`experiment1.py` implements the protocol in `notes/exp1.md` using the existing
autonomous node controller. It is part of the repository and can be deployed
on each new m510. The ignored notes file is not required on the node.

## Fixed matrix

One periodic thread runs 1000 microseconds of calibrated fixed work. All
workload threads use CPU 2, `SCHED_OTHER`, and nice 0. The competitor counts are
0, 2, 4, and 8. Admission is strictly `period_ms > workers + 1`:

| Busy threads | Periods in milliseconds |
| --- | --- |
| 0 | 2, 3, 4, 5, 8, 10, 13, 16, 25, 50, 100 |
| 2 | 4, 5, 8, 10, 13, 16, 25, 50, 100 |
| 4 | 8, 10, 13, 16, 25, 50, 100 |
| 8 | 10, 13, 16, 25, 50, 100 |

This gives 33 cases. The default is five untraced repeats on each kernel
(330 performance runs), plus one separate trace per case/kernel (66
diagnostics). Kernel order reverses each repeat, with the same seeded case
order inside each pair. The last performance block for each kernel is followed
by its diagnostics. Warmups are separate and excluded from statistics.

The admission rule is a nominal fair-share filter. It does not prove that
every admitted job sleeps. Likewise, rt-app's calibrated work is not a promise
of exactly 1 ms of elapsed CPU time when frequency changes. Use one fresh
calibration across both kernels and retain the recorded environment.

## Environment and measurement

The launcher sets its timer slack to **1 ns** before starting rt-app. Linux
passes that value through fork/exec and new threads. The worker records the
applied value, checks each readable thread's `/proc/TID/timerslack_ns`, and
restores and verifies the launcher's original value afterward. Readable
mismatches fail the run; unavailable observations are labeled explicitly.

Each warmup and measured stage saves `environment-before.json` and
`environment-after.json`, including CPU 2's idle-state names, descriptions,
enabled/disabled flags, latency/residency, time/usage counters, idle driver and
governor, online CPU mask, and per-kernel scheduler features and tunables from
`/sys/kernel/debug/sched/`. Controls must stay stable during the run; counter
deltas are recorded separately. Idle counters cover the observed launch/run
interval and are not a per-job attribution of idle-state residency.

The primary metric is the raw periodic thread's **`wu_lat`**, in integer
microseconds. The script excludes all zero-valued rows and reports their count
and fraction. It reports p50, p99, and maximum over the remaining rows; p50 and
p99 use nearest-rank percentiles. An all-zero run has null percentile values
and `no_positive_wu_lat` status, rather than a fabricated zero-latency result.

In the pinned rt-app, `wu_lat` is timer-return lateness. The timer follows the
work event, so the value is logged in the current row and normally precedes
the next job. It includes timer expiry/return and scheduling delay, unlike the
trace's kernel wakeup-to-dispatch interval. Zero includes the no-sleep path,
but can also include delays truncated below one microsecond. The reported
field is therefore `zero_wu_lat_excluded`, not a definitive no-sleep count.

Repeated runs are never pooled into one percentile. Case-level reports show
the median/min/max of the individual run percentiles and retain every repeat.
The 0-worker cases provide the timer/idle baseline. Scheduler settings are
recorded as observed rather than assuming the illustrative 3/4/12 ms values.

## Preview and collect

Preview before allocating a long campaign:

```sh
python3 -B benchmarks/rt-app/experiment1.py preview \
  --calibration "${CALIBRATION:?Set fresh numeric calibration}"
```

Defaults retain at least 30 nominal seconds and 1000 activations per measured
run. The preview includes finite background tails and warmups; it is not a
guaranteed wall-clock estimate. A full matrix can outlast a single allocation.
`--repeats`, `--min-seconds`, and `--min-jobs` can define a smaller explicitly
recorded pilot. `--case-ids` can select a commissioning subset.

For a short pilot with one pass and only 0, 4, and 8 busy threads, use
`--repeats 1 --workers 0 4 8 --min-seconds 10 --min-jobs 300 --trace-seconds 2`.
This retains all admissible periods for those worker counts: 24 cases,
48 untraced runs, and 48 separate diagnostic traces across the two kernels.
There are no statistical repeat ranges in a one-pass pilot.

On the prepared m510, create a fresh dataset:

```sh
python3 -B benchmarks/rt-app/experiment1.py init exp1-periods-01 \
  --deadline "${ALLOCATION_EXPIRATION:?Set actual expiration with timezone}" \
  --calibration "${CALIBRATION:?Set fresh numeric calibration}"
python3 -B benchmarks/rt-app/experiment1.py install-service exp1-periods-01
sudo systemctl start cis7000-sweep.service
```

The [node runner guide](NODE-RUNNER.md) covers replacing an old completed
service, inspecting status, and resuming disk/time pauses. This wrapper rejects
datasets from a different experiment. Use the actual CloudLab expiration;
extending an allocation does not automatically edit an existing plan's window.

Traces default to all selected cases. `--trace-cases CASE...` narrows the
diagnostic subset; `--no-traces` explicitly creates an untraced-only plan.
`--trace-only` creates a diagnostic investigation with no primary `wu_lat`
statistics. Both traced and untraced Experiment 1 stages use the timer-slack
and environment protocol. See [tracing details](TRACING.md).

## Download and analyze

From the laptop:

```sh
python3 -B benchmarks/rt-app/fetch_results.py USER@NODE exp1-periods-01
python3 -B benchmarks/rt-app/experiment1.py analyze results/exp1-periods-01
```

The downloader automatically produces Experiment 1 reports for downloaded
performance runs. The explicit analysis command uses the saved, hash-verified
harness in isolated Python. Add `--allow-partial` to inspect an incomplete
dataset. A native Perfetto installation is not required on the laptop.

Primary outputs are `experiment1-summary.json`, `experiment1-runs.csv`, and
`experiment1-cases.csv`; incomplete versions include `.partial` in their names.
They contain the nonzero `wu_lat` metrics and exclusion counts. Generic
`summary.json` retains completion-latency quality-control metrics, which are
not the primary Experiment 1 metric. `traces.json` contains diagnostics only.
Neither warmups nor traced runs enter the primary report. All data, including
raw logs, environment records, and traces, remain Git-ignored under `results/`.
