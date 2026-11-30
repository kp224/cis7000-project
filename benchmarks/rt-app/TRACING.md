# Scheduler traces on every test node

Tracing is part of the repository's normal setup. `scripts/setup-rt-app.sh`
installs the pinned rt-app and then the pinned Perfetto tools. No hostnames,
allocation IDs, or expiration dates are built into this tracing workflow.

## Install and verify

Run the ordinary rt-app setup on each new Linux x86-64 node. To install or
verify only the tracing tools:

```sh
bash scripts/setup-tracing.sh
```

`configs/perfetto-source.json` pins the release URLs and SHA-256 checksums for
`tracebox` and `trace_processor_shell`. The installer verifies downloads before
executing them and writes `work/perfetto/tools.json` only after both tools pass
checksum and version checks. Re-running it verifies the cache. `--offline`
requires the pinned binaries to already be cached.

Kernel builds check that tracing support is enabled. At collection time the
worker verifies the actual tracefs mount and required scheduler events on the
running kernel. Use the same installed tools and rt-app binary on both kernels.
Normal rt-app setup starts the standard systemd tracefs mount, and the generated
runner service requires that mount after every boot. Both traced and untraced
jobs refuse configured tracing left behind by another or failed session.

Trace-enabled plans perform a recorded Perfetto preflight once per boot,
before scheduler smoke checks and all workload measurements. Linux 6.6 can emit
a one-time `memfd_create` compatibility notice on the first recording; this
notice is retained in the preflight evidence. Only that exact startup notice
is permitted there. Other new kernel messages fail preflight, and ordinary
trial kernel-log equality checks remain strict. Preflight traces are setup
artifacts and never contribute to performance or diagnostic statistics.

## Collect with the autonomous runner

To add a traced companion to a small performance sweep:

```sh
python3 -B benchmarks/rt-app/node_sweep.py init scheduler-comparison-01 \
  --deadline "${ALLOCATION_EXPIRATION:?Set actual expiration with timezone}" \
  --calibration "${CALIBRATION:?Set fresh numeric calibration}" \
  --case-ids work-1000_period-10000_workers-0 work-1000_period-10000_workers-2 \
  --trace-cases work-1000_period-10000_workers-2 \
  --trace-seconds 8 --repeats 5
```

Each selected diagnostic runs once per kernel, after that kernel's last
performance block. Traces have their own task kind and cannot be included in
the untraced performance summary. For a paired trace-only investigation:

```sh
python3 -B benchmarks/rt-app/node_sweep.py init scheduler-traces-01 \
  --deadline "${ALLOCATION_EXPIRATION:?Set actual expiration with timezone}" \
  --calibration "${CALIBRATION:?Set fresh numeric calibration}" \
  --trace-only --trace-cases work-1000_period-10000_workers-2 \
  --trace-seconds 8
```

Install and start the generated service using the [node runner guide](NODE-RUNNER.md).
The m510 owns recording, kernel reboots, validation, and progress. The laptop
can be disconnected. Disk-space and allocation-time admission checks also cover
diagnostics, and `resume` rechecks the pending diagnostic's actual budget.

`--trace-seconds` is the nominal workload duration, positive and at most 60 seconds.
Overload can extend actual execution. The recorder covers the whole measured
workload and has a watchdog derived from its bounded runtime. A trace cut short
by a watchdog, interruption, or failed flush is retained as a failed attempt.
Each diagnostic has a separate untraced warmup.

Finite competitors have a conservative work reserve and may run beyond the
periodic thread's last job. That tail is captured for lifetime validation and
excluded from foreground throughput metrics. Admission accounts for the tail;
plans whose derived recorder watchdog exceeds one hour require a shorter
`--trace-seconds` setting.

## Recording and isolation

The benchmark remains the normal user at `SCHED_OTHER`, nice 0, on CPU 2 with
its SMT sibling offline. The controller and recording helpers run on CPU 0.
Only the helper that accesses tracefs runs with sudo. A private tracefs instance
and private Perfetto sockets keep each capture separate. The worker refuses
pre-existing active tracing rather than resetting it.

The helper starts its own Perfetto services, waits for documented readiness
notifications, and uses a stop trigger to flush recording after the workload.
It cleans up its own services and instance and verifies the global tracing
settings before allowing another benchmark. The service's longer shutdown
timeout allows bounded cleanup after interruption. Failed attempts are never
silently retried or overwritten.

The versioned `tracing/scheduler.pbtxt` records scheduler switches, waking and
wakeup events, task creation/renaming, and task exit/free, plus process metadata.
It captures all CPUs so cross-CPU wakeups are retained; analysis focuses on the
identified workload TIDs and CPU 2. Kernel buffers and the central 64 MiB buffer
are both checked for data loss. rt-app user-space loop markers are disabled:
they are not computation-completion boundaries and do not automatically form
Perfetto duration tracks.

## Validation and saved artifacts

Each diagnostic is saved under
`results/DATASET/diagnostic/KERNEL/CASE/run-1/` with:

- `trace.pftrace` and the exact `trace-config.pbtxt`;
- warmup and measured rt-app configs, raw logs, scheduling metadata, and TIDs;
- recorder lifecycle/cleanup records and logs;
- pinned tool versions/checksums and kernel/boot identity;
- the rendered `trace-query.sql`, raw CSV observations, and `trace-health.json`;
- completion state and file checksums.

The node's pinned trace processor checks parse errors, kernel overruns,
shared-memory losses, central-buffer loss, end-of-trace statistics, workload
thread lifetimes, clock alignment, and CPU placement. Failed health checks stop
publication. The frozen Python validator re-evaluates these saved observations
and checksums on download; the Mac does not need a native trace processor.

New trace plans use schema 2. Config templates and SQL are covered by the
harness hash, and the tool pin manifest is separately frozen and bound into
the plan. Existing schema-1 datasets continue to use their original frozen
validators. Editing current analysis code does not reinterpret old captures.

`summary.json` contains performance trials only. `traces.json` contains
diagnostics, including per-thread on-CPU time and runnable/preempted-runnable
intervals. These scheduler intervals are not rt-app scheduled-release-to-
completion latency. Trace-only plans have an empty performance summary.

## Download and view on a Mac

Use the usual downloader when connected:

```sh
python3 -B benchmarks/rt-app/fetch_results.py USER@NODE scheduler-traces-01
```

It copies only completed artifacts, including traces, into the repository's
Git-ignored `results/`. Transfers wait for gaps between measurements. Retrieve
them before the CloudLab allocation expires.

Open [Perfetto UI](https://ui.perfetto.dev) and drag in `trace.pftrace`. Find CPU
2's scheduling row and expand the recorded rt-app process/thread tracks. Local
files are processed in the browser; ordinary viewing does not upload the trace.
The two kernels have separate recordings and boot clocks, so compare their
intervals rather than treating them as one continuous timeline.

Standard scheduler events show when threads wake, wait, run, and block. They
do not expose internal CFS/EEVDF selection variables such as virtual deadlines
or eligibility; those would require a separately identified instrumentation
experiment.

References: [Perfetto scheduler tracing](https://perfetto.dev/docs/data-sources/cpu-scheduling),
[CLI readiness](https://perfetto.dev/docs/reference/perfetto-cli),
[buffer loss](https://perfetto.dev/docs/concepts/buffers),
[trace configuration](https://perfetto.dev/docs/reference/trace-config-proto).
