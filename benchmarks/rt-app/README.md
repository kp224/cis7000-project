# Basic rt-app workload

For unattended collection and kernel switching on the m510, use the
[autonomous node runner](NODE-RUNNER.md). The node saves measurements locally;
the laptop only downloads completed runs when connected.

[Scheduler tracing](TRACING.md) is installed with rt-app on each node. Select
separate diagnostic traces in the saved plan and view downloaded `.pftrace`
files in Perfetto on the Mac.

[Experiment 1](EXPERIMENT1.md) implements the fixed period/wakeup-delay matrix,
1 ns timer slack, CPU idle/scheduler snapshots, and nonzero `wu_lat` reports.

The active code is organized as follows:

- `node_sweep.py`: node-local orchestration and the boot-enabled service.
- `run_sweep_case.py`: one warmup and measured trial.
- `sweep.py`: workload matrix, log format, raw-data analysis, and checksums.
- `protocol.py`: ordering, comparison identity, and plan validation.
- `process_utils.py`: Linux command and thread inspection helpers.
- `artifacts.py`: dataset naming and durable JSON/checksum helpers.
- `fetch_results.py` and `verify_download.py`: incremental downloads and
  isolated validation with the saved harness.

See the [measurement protocol](CONTENTION.md) for workload and metric details.

Save all experiment outputs under `results/` at the repository root. On this
computer, this is a local directory inside the checkout, not a symlink to the
SanDisk. The entire directory is Git-ignored, including raw data, metadata,
summaries, and plots. Use a fresh subdirectory for each dataset; previous
measurements are untrusted and must not be reused in the new results.

One normal-priority thread on CPU 2 runs calibrated work of about 1 ms every
10 ms, for 1,000 periods (about 10 seconds after calibration). No background
workers. The absolute timer keeps the schedule fixed when work runs late.

From the project root on the Ubuntu test node:

```sh
sudo apt-get update
sudo apt-get install -y build-essential autoconf automake libtool pkg-config libjson-c-dev libnuma-dev
bash scripts/setup-rt-app.sh
project_root=$PWD
mkdir -p results
run_dir=$(mktemp -d "$project_root/results/rt-app-basic.XXXXXX")
cp benchmarks/rt-app/periodic.json "$run_dir/workload.json"
uname -a > "$run_dir/kernel.txt"
cd "$run_dir"
timeout --kill-after=5s 60s "$project_root/work/build-rt-app/src/rt-app" workload.json > console.log 2>&1
```

Run as your normal user with CPU 2 available. Expect exit status 0 and
1,000 data rows in the thread log.
Logs are buffered in memory, then saved in the new results directory.

This is a setup check. It calibrates on CPU 2 each time; for comparisons,
save the numeric `pLoad` from `console.log` and reuse it as `calibration`
under both kernels. Analysis and competing workloads come later.

[Upstream configuration guide](https://github.com/scheduler-tools/rt-app/blob/d6f8be41107642fd6ab41bc1ab3bb01a486fd00e/doc/tutorial.txt).

Dataset initialization accepts `--series 6.6|6.12` (default `6.6`). Boot a kernel
from that series first; the saved plan pins both kernels and reboot entries to
that series. Plans without this field retain the original 6.6 behavior.
