# Autonomous experiments on one m510

The m510 runs the sweep and keeps all measurements on its own disk. A system
service restarts the controller after each planned kernel reboot. The laptop
is only used to set up the run, inspect it, and download completed measurements.
It can be disconnected or asleep during collection.

This workflow covers the rt-app sweep and scheduler smoke checks. Historical
controllers, hypotheses, and ablations are in the [source archive](../../archive/README.md).
schbench and hackbench are not yet implemented in this repository's sweep.
Optional [scheduler traces](TRACING.md) run as separate diagnostic tasks on
both kernels, using the same autonomous controller and download workflow.

## Prepare and start on the m510

Use one allocation with both test kernels installed. Before initialization,
boot either `6.6.0-cis7000-eevdf` or `6.6.0-cis7000-cfs`. The controller uses
the existing one-boot GRUB entries and leaves the Ubuntu recovery default
unchanged. Rebooting preserves the disk; reimaging or ending the allocation
does not. See [CloudLab storage](https://docs.cloudlab.us/advanced-storage.html).

Deploy the current repository into a fresh checkout for a new dataset, then
install/build the kernels and pinned rt-app,
then obtain a **fresh numeric rt-app calibration on CPU 2** using the same
CPU/frequency settings intended for the sweep. Do not reuse the historical
value of 19. Leave CPU 2's SMT sibling offline when calibrating, as it will be
during collection. Keep benchmark source and settings unchanged after
initialization. Unrelated Git commits are allowed; the harness hash, rather
than the repository commit ID, protects measurement identity.

The repository cleanup changed the harness hash. Existing datasets retain
their original frozen harnesses, and the previously commissioned CloudLab
deployment remains intact. Use the cleaned source for a fresh dataset; do not
overwrite source in an existing run's checkout or its saved `harness/`.

From the repository root **on the m510**, set `ALLOCATION_EXPIRATION` to the
actual CloudLab expiration (including its timezone offset) and `CALIBRATION`
to the freshly measured integer. Initialize a new, unused dataset:

```sh
python3 -B benchmarks/rt-app/node_sweep.py init rt-app-m510-fresh-01 \
  --deadline "${ALLOCATION_EXPIRATION:?Set the actual expiration with timezone}" \
  --calibration "${CALIBRATION:?Set the fresh numeric calibration}" \
  --repeats 5

python3 -B benchmarks/rt-app/node_sweep.py install-service rt-app-m510-fresh-01
sudo systemctl start cis7000-sweep.service
```

Run these commands as the normal CloudLab user, with working passwordless
`sudo -n`. The service runs as that same user. It needs Python 3, systemd,
`taskset`, `flock`, rsync, and the installed GRUB entries. The service waits for
CloudLab's `testbed.service` to finish configuring the hostname, mounts, and
node before validating machine identity or starting measurements. The runner checks
the hostname and clock after a planned reboot as well: CloudLab's transient
DHCP hostname can settle after its startup service exits. The runner waits up
to three minutes while requiring the stable machine ID/CPU/hardware identity to match.
If the image falls back to `localhost`, the runner restores the recorded
allocation hostname only after matching the hardware UUID; other unexpected
hostnames remain failures. Wall-clock time must be past the saved reboot
request before measurements continue. The reported NTP synchronization flag is
recorded separately because CloudLab may set time outside systemd's NTP service.
The installer checks
the unit with `systemd-analyze verify`, enables it for subsequent boots, and
does not start it until the final command above.

For the first live commissioning run, use a separate dataset name and add
`--case-ids work-1000_period-10000_workers-0 --repeats 1` to initialization.
That small sweep must verify both kernels and the reboot transition before
starting the full matrix. The full default is 1,140 measured runs, plus
warmups; it may need a long allocation. A short allocation produces a clearly
labeled partial dataset, never a completed summary.

## What the controller does

- Saves its plan, frozen source, raw logs, checksums, per-boot smoke results,
  and progress under the node's `results/DATASET/` directory.
- Runs both schedulers on the same machine; reverses kernel order each repeat
  and keeps the same seeded case order within each pair.
- Holds the benchmark lock across the suite. Uses CPU 0 for the controller
  and CPU 2 for measured threads, with CPU 2's SMT sibling offline.
- Runs smoke checks after each boot and checks machine identity, kernel,
  source, rt-app binary, normalized kernel configuration, and CPU settings.
- Flushes completed results to disk before publishing them for download.
- Records the intended kernel and old boot ID before a reboot. On startup,
  verifies both the new boot ID and expected kernel before continuing.
- Stops on a failed boot, invalid data, interrupted attempt, or changed
  settings. Keeps partial logs and never silently reruns or overwrites them.
- Checks available disk space before starting another case. The default free
  reserve is 2 GiB, plus estimated log buffers for the upcoming case.
- Keeps diagnostic traces out of performance summaries; `traces.json` records
  their separately validated scheduler measurements.
- Stops admitting work before the allocation expires. By default the cutoff
  is **60 minutes before expiration**, with additional conservative time for
  the next case/reboot. Override with `--download-margin-minutes` at init.

The cutoff is time to download, not a backup or an allocation extension.
Retrieve results before CloudLab reclaims the node. The runner does not extend
or terminate allocations and never deletes old measurements to free space.
Frequency interfaces are recorded and compared; this runner does not itself
guarantee fixed clock frequency or a scientifically validated new baseline.

`systemd` keeps the process independent of SSH and starts it after boot.
See the upstream [service documentation](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html).
Completed, failed, and paused datasets stay stopped on later service starts.
After a failure, inspect the saved evidence before creating a replacement run.
An interrupted run requires attention rather than automatic retries.

Disk-space and expiration pauses have an explicit recovery path. After freeing
space, recheck the pending case and continue with:

```sh
python3 -B benchmarks/rt-app/node_sweep.py resume rt-app-m510-fresh-01
sudo systemctl start cis7000-sweep.service
```

If CloudLab has extended the allocation, pass its actual new expiration to
`resume --deadline "OFFSET_QUALIFIED_EXPIRATION"`. This command does not request
an extension itself. It checks time and disk space before clearing the pause.
Updated allocation windows are recorded separately in `allocation.json`, so
the original plan and already downloaded results remain unchanged. Failed or
interrupted attempts cannot be resumed with this command.

## Inspect or stop

On the node:

```sh
python3 -B benchmarks/rt-app/node_sweep.py status rt-app-m510-fresh-01
systemctl status cis7000-sweep.service
journalctl -u cis7000-sweep.service -n 60 --no-pager
```

To stop collection and prevent startup on subsequent boots:

```sh
sudo systemctl disable --now cis7000-sweep.service
```

Stopping during a measurement preserves an incomplete attempt, which will be
rejected if restarted. To install a different initialized dataset, first stop
and disable the previous service, remove only its unit file, and reload systemd:

```sh
sudo rm /etc/systemd/system/cis7000-sweep.service
sudo systemctl daemon-reload
```

Then run `install-service NEW_DATASET` and start the service. Keep the old
dataset directory for analysis; nothing in this procedure deletes it.

## Download whenever the laptop reconnects

From the repository root **on the laptop**, use the hostname from the current
allocation (replace `msXXXX`):

```sh
python3 -B benchmarks/rt-app/fetch_results.py \
  kp224@msXXXX.utah.cloudlab.us rt-app-m510-fresh-01
```

The default remote checkout is `/users/kp224/cis7000-project`; use
`--remote-root` if it differs. The default local destination is this checkout's
`results/rt-app-m510-fresh-01/`, which is Git-ignored. No SanDisk is needed.
Establish the node's SSH host key through the usual trusted connection first;
the downloader never disables host-key verification.

The command snapshots the node's index of completed runs, downloads only
missing completed runs and their boot checks, and verifies raw-data checksums,
plan identity, and recomputed metrics. Validation runs from the hash-verified
frozen harness in an isolated Python process, so later edits to the laptop's
analysis code do not change the checks. It copies that harness for later
analysis. Unfinished trials stay on the node. Interrupted downloads remain in
staging and are verified before appearing at their final paths.

Transfers take a lock shared with the controller and run on CPU 0, so bulk
copying waits until between measurements. The controller does not require a
downloader to be connected. A transfer may time out if a long measurement or
reboot is in progress; rerun the same download command later. Disconnecting
during a transfer leaves completed node results intact.

Run the download command again to retrieve newer results. It writes
`summary.partial.json` until all planned runs are verified locally, then
`summary.json`. `remote-progress.json` records the node's latest reported
status and may be ahead of the downloaded snapshot. Put new analysis outputs
at the dataset root or in a separate analysis directory; keep checksummed run
directories unchanged.

All measurements from before the fresh restart remain untrusted and are not
imported or resumed by this workflow.

## Overnight chain (`overnight.py`)

`overnight.py` runs Exp 1 (period sweep, default 3 repeats), Exp 2 (EEVDF
`base_slice_ns` 0.75/1.5 ms), Exp 3 (burst sizes at 50 ms), then optional extra
Exp 1 repeats, all on the 6.6 kernels in one `results/NAME/` directory. It uses
`run_sweep_case.py` for each job and `node_sweep`'s reboot and boot-check
helpers, under its own `cis7000-overnight.service` (leave `cis7000-sweep.service`
disabled). It starts from the booted kernel and orders blocks to minimize reboots.

- A block (experiment, repeat, kernel, slice) starts only if its estimate
  (observed durations, else 3x nominal) plus any reboot ends before `--end`.
  A bonus repeat starts only if all its blocks fit.
- A failed job is retried once, then skipped; failed attempts are kept as
  `run-N.failed-K` and listed in `STATUS.md`.
- For EEVDF jobs the controller sets `base_slice_ns` (3000000 except Exp 2), the
  worker requires it in metadata and both environment snapshots, and the
  default is restored after each block and at the end.
- The kernel-log check tolerates only `perf: interrupt took too long ... lowering
  kernel.perf_event_max_sample_rate ...`; each ignored line is saved in
  `dmesg-ignored.txt` and listed in `STATUS.md`.
- `--coverage-factor` (default 4 here; 8 elsewhere) sizes hog loops. Every run
  still fails unless every hog covers the periodic task's whole interval.
- After each job: `exp{1,2,3}-runs.csv` / `-cases.csv` and `STATUS.md`; after each
  block: PNG figures (system `python3-matplotlib`). At the end the service
  disables itself; the GRUB default is never changed.

```sh
python3 -B benchmarks/rt-app/overnight.py init NAME --end 2026-12-01T11:30:00+00:00 \
  --calibration "$CALIBRATION" --calibration-note "how it was measured"
python3 -B benchmarks/rt-app/overnight.py install-service NAME
sudo systemctl start cis7000-overnight.service
cat results/NAME/STATUS.md
```

`--smoke` builds a tiny plan (one job per new code path on both kernels, one
reboot). Remove its unit (`sudo systemctl disable cis7000-overnight.service`,
`sudo rm /etc/systemd/system/cis7000-overnight.service`, `daemon-reload`)
before installing the real dataset.

### Round 2 (`--plan round2`)

`overnight.py init NAME --plan round2` builds: Exp 1 (24 cases, 4 repeats,
kernel order alternating), mechanism tests on 6.6 (`mech/`: CFS `base`,
`NO_WAKEUP_PREEMPTION`, `NO_GENTLE_FAIR_SLEEPERS`; EEVDF `base`, 3 ms + `HRTICK`,
0.75 ms + `HRTICK`), the RQ2 pilot on 6.12 (`rq2/`: CFS `base`; EEVDF default and
per-task slices 100/500/1000 µs), then Exp 3 again. Mechanism and RQ2 blocks hold
all conditions of one kernel in one boot, interleaved per case and repeat. The
RQ2 pair and each Exp 3 repeat pair start only if both blocks fit.

- **Frequency:** at init and at every boot the controller sets CPU 2's governor
  to `performance` and `intel_pstate/no_turbo` to 1; each stage checks both
  before and after, and both are part of the run identity.
- **Features:** the first time it sees a boot, the controller saves the kernel's
  default `sched/features`. Before each job it restores that baseline for
  `WAKEUP_PREEMPTION`, `GENTLE_FAIR_SLEEPERS` and `HRTICK`, applies the job's
  toggles, and checks the full set. The recorded set must match the condition.
  Defaults are restored after each job failure, each block, and at the end.
- **Per-task slice (6.12 EEVDF):** `run_sweep_case.py --task-slice-ns` waits
  until the periodic thread has run 100 µs (rt-app resets attributes at its first
  loop), calls `sched_setattr(sched_runtime)` (`task_slice.py`), then reads it back
  immediately and 0.3 s later. Jobs released before it was applied are not
  counted in start lateness.
- **dmesg:** besides the perf line, `systemd[N]: memfd_create() called without
  MFD_EXEC or MFD_NOEXEC_SEAL set` (caused by SSH logins) is ignored and recorded.
- **Start lateness** (`start_lat_*`): job start minus intended release, for every
  job, including jobs that overran and never slept. Releases come from
  rt-app's absolute timer grid, `t_first + k*period`, with `t_first` estimated
  from `start + run + slack`. `wu_lat` (zero rows dropped) is kept beside it.
  `reanalyze_lateness.py ROOT` adds this metric to finished datasets offline.
- **Calibration caveat:** at a fixed 2.0 GHz, rt-app's `ldexp` loop takes
  81–85 ns per loop when the periodic thread runs alone, but 34 ns when it
  shares CPU 2 with rt-app hog threads. Check `run_p50_us`.


### Round 3 (`--plan round3`)

`overnight.py init NAME --plan round3 --exp2-repeats 4 --rq2-repeats 8` builds:
the Exp 2 rerun on 6.6 EEVDF (`exp2/6.6-eevdf/slice-{3000,1500,750}us/`: global
base slice, no `HRTICK`, 4 and 8 hogs, periods 10/16/25/50 ms, the default 3 ms
slice as a same-boot baseline), then the RQ2 cases again on 6.12 (EEVDF default
and per-task slices 100/500/1000 µs; CFS `base`) with more repeats. The RQ2 pair
starts only if both blocks fit. Frequency pinning, feature checks, dmesg rules
and start lateness are the same as round 2. `--smoke` runs one Exp 2 job per
slice on the booted 6.6 EEVDF kernel, without a reboot.

### EEVDF feature ablation (`--plan ablation`)

`overnight.py init NAME --plan ablation --ablation-repeats 6` runs, on 6.6 EEVDF
with the default 3 ms slice and no `HRTICK`, four conditions interleaved per case
and repeat in one boot: `base`, `NO_RUN_TO_PARITY`, `NO_PLACE_LAG`, and both off
(`NO_RUN_TO_PARITY-NO_PLACE_LAG`). Cases are the mechanism cases (1 ms/10 ms with
4 and 8 hogs, 5 ms/50 ms with 4 hogs). Feature handling, frequency pinning and
verification are the same as round 2; the recorded feature set of every stage
must match the condition. `--smoke` runs one job per condition without a reboot.

### EEVDF state trace (`eevdf_state_trace.py`)

For understanding the mechanism, not for latency numbers. On the 6.6 EEVDF
kernel with default settings, `eevdf_state_trace.py run NAME` runs short
rt-app cases (default: 1 ms work every 10 ms, 4 and 8 hogs, 4 s each). A root
helper reads CPU 2's section of `/sys/kernel/debug/sched/debug` in a loop
(V = `avg_vruntime`, each task's vruntime, eligibility and deadline) and records
ftrace `sched_switch`/`sched_wakeup` on CPU 2. `eevdf_state_trace.py analyze DIR`
writes `snapshots.csv` (lag and deadline − V per task), `events.csv` and
`wakeups.csv` (one row per job: when it woke, what the kernel showed while it
waited, and which hogs ran first). It takes the same locks as the chain, so it
cannot overlap a running dataset; it restores CPU 2's governor at the end.

It also runs on the 6.12 EEVDF kernel. `--condition` picks settings from
`CONDITIONS` (6.6: `base`, `slice-750us-HRTICK`, `NO_PLACE_LAG`; 6.12: `default`,
`task-slice-100us`, `task-slice-100us-NO_DELAY_DEQUEUE`) and `--runs N` repeats
each case with a fresh rt-app; output is `NAME/<condition>/<case>/run-<k>`. A
per-task slice is applied after the periodic thread starts, and earlier jobs are
left out. `analyze` also writes `runs.csv` (per run: jobs, how many started more
than 1 ms late, lateness p50/p99/max) and, per wake-up, the periodic thread's
state and lag in the last snapshot before it woke. `queued_sleepers` is the
cfs_rq's `nr_running` minus its runnable tasks: on 6.12 a positive value is a
sleeping task kept queued by DELAY_DEQUEUE; ±1 also appears now and then because
the task list and the cfs_rq fields are read at slightly different moments.
Settings are put back to the defaults at the end.

### Round 5 (`--plan round5`)

Two blocks, the booted kernel's block first. `hrslice-6.6-eevdf`: Exp 2 again
with HRTICK on (base 3 ms without HRTICK, then 3, 1.5, 0.75 and 0.375 ms with
HRTICK), 3 mechanism cases, `--mech-repeats` (6). `tsabl-6.12-eevdf`: the 100 us
per-task slice with one 6.12 feature off (none, `NO_DELAY_DEQUEUE`,
`NO_PLACE_LAG`, `NO_PREEMPT_SHORT`), 3 cases, `--ablation-repeats` (10), to find
what decides whether a 100 us run is fast or slow. No smoke mode: the feature
toggles, HRTICK and the task slice were all smoke-tested in earlier rounds.
