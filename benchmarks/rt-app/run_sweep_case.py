#!/usr/bin/env python3
"""Run one warmup and measured case on the node; preserve failures for inspection."""
from kernel_series import SERIES, kernel_release, kernels, grub_entry

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

sys.dont_write_bytecode = True
from process_utils import command, threads
from experiment_hooks import stage_environment, verify_stage_threads
from sweep import (analyze_run, experiment_cases, code_hash, file_hashes, make_config,
                   timeout_seconds)

ROOT = Path(__file__).resolve().parents[2]
SLICE_PATH = '/sys/kernel/debug/sched/base_slice_ns'
# The only kernel-log changes tolerated during a case: the perf sample-rate
# notice (pilot false failure) and systemd's memfd notice caused by SSH logins.
ALLOWED_DMESG = (
    re.compile(r'^\[\s*\d+\.\d+\] perf: interrupt took too long \(\d+ > \d+\), '
               r'lowering kernel\.perf_event_max_sample_rate to \d+$'),
    re.compile(r'^\[\s*\d+\.\d+\] systemd\[\d+\]: memfd_create\(\) called without MFD_EXEC '
               r'or MFD_NOEXEC_SEAL set$'),
)
CPUFREQ = Path('/sys/devices/system/cpu/cpu2/cpufreq')
NO_TURBO = Path('/sys/devices/system/cpu/intel_pstate/no_turbo')


def frequency_state():
    def value(path):
        return path.read_text().strip() if path.exists() else None
    return dict(governor=value(CPUFREQ / 'scaling_governor'), no_turbo=value(NO_TURBO),
                min_khz=value(CPUFREQ / 'scaling_min_freq'), max_khz=value(CPUFREQ / 'scaling_max_freq'))


def check_frequency(expected, label):
    """expected='performance': governor performance on CPU 2 and turbo off."""
    state = frequency_state()
    if expected == 'performance' and (state['governor'] != 'performance' or state['no_turbo'] != '1'):
        raise RuntimeError(f'{label}: CPU 2 frequency not pinned: {state}')
    return state


def dmesg_changes(before, after):
    """Return the ignored new lines; raise on any other kernel-log change."""
    if after == before:
        return []
    if not after.startswith(before):
        raise RuntimeError('Kernel log was rewritten or rotated during case; inspect before continuing')
    added = [line for line in after[len(before):].split('\n') if line.strip()]
    unexpected = [line for line in added if not any(p.match(line.strip()) for p in ALLOWED_DMESG)]
    if unexpected:
        raise RuntimeError(f'Kernel logs changed during case: {unexpected[:3]}')
    return added


def find_case(experiment, case_id):
    if experiment == 'experiment1':
        from experiment1_spec import all_cases
        return [case for case in all_cases() if case['id'] == case_id]
    return [case for case in experiment_cases(experiment) if case['id'] == case_id]


def read_slice():
    return int(subprocess.check_output(['sudo', '-n', 'cat', SLICE_PATH], text=True, timeout=10).strip())


def check_stage_slice(stage, expected):
    """The recorded environment must show the slice the controller set."""
    for name in ('environment-before.json', 'environment-after.json'):
        record = json.loads((stage / name).read_text())['scheduler']['files']['base_slice_ns']
        if not record['available'] or int(record['value']) != expected:
            raise RuntimeError(f'{stage.name}/{name}: base_slice_ns is {record.get("value")}, expected {expected}')


@contextmanager
def benchmark_lock(inherited_fd=None):
    """Allow the node controller to retain the benchmark lock between cases."""
    path = ROOT / 'results/.sweep.lock'
    if inherited_fd is not None:
        actual, expected = os.fstat(inherited_fd), path.stat()
        if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
            raise RuntimeError('Inherited descriptor is not the benchmark lock')
        # flock locks the shared open-file description. Do not unlock it here:
        # the parent retains it until all work (including a reboot request) ends.
        fcntl.flock(inherited_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield inherited_fd
    else:
        with path.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield lock.fileno()


def save(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n')
    temporary.replace(path)


def cpu_list(value):
    result = set()
    for part in value.strip().split(','):
        lo, _, hi = part.partition('-')
        result.update(range(int(lo), int(hi or lo) + 1))
    return result


def context():
    kernel = os.uname().release
    if kernel not in set().union(*(kernels(series) for series in SERIES)):
        raise RuntimeError('Boot a test kernel before running the sweep')
    if not {0, 2}.issubset(os.sched_getaffinity(0)) or os.getpriority(os.PRIO_PROCESS, 0) != 0:
        raise RuntimeError('CPUs 0 and 2 and nice 0 are required')
    if os.sched_getscheduler(0) != os.SCHED_OTHER:
        raise RuntimeError('SCHED_OTHER is required')
    # A failed recorder from an earlier dataset must not contaminate a new
    # performance run. This helper only inspects tracefs; it never resets it.
    subprocess.run(['sudo', '-n', 'taskset', '-c', '0', '/usr/bin/python3', '-I', '-B',
                    str(Path(__file__).with_name('trace_capture.py')), '--check-idle'],
                   stdout=subprocess.DEVNULL, check=True, timeout=15)
    # Prevent other workloads on the sibling from changing CPU 2's compute capacity.
    siblings = cpu_list(Path('/sys/devices/system/cpu/cpu2/topology/thread_siblings_list').read_text()) - {2}
    for cpu in siblings:
        online = Path(f'/sys/devices/system/cpu/cpu{cpu}/online')
        if online.read_text().strip() != '0':
            subprocess.run(['sudo', '-n', 'tee', str(online)], input='0\n', text=True,
                           stdout=subprocess.DEVNULL, check=True)
        if online.read_text().strip() != '0':
            raise RuntimeError('Could not offline the test CPU sibling')
    settings = {'allowed_cpus': sorted(os.sched_getaffinity(0)),
                'offline_siblings': sorted(siblings)}
    paths = [Path('/sys/devices/system/cpu/cpu2/cpufreq') / key for key in
             ('scaling_driver', 'scaling_governor', 'scaling_min_freq', 'scaling_max_freq')]
    paths += [Path('/sys/devices/system/cpu/online'), Path('/sys/devices/system/cpu/smt/control'), NO_TURBO]
    settings.update({str(p): p.read_text().strip() if p.exists() else None for p in paths})
    pins = dict(line.split('=', 1) for line in (ROOT / 'configs/rt-app-source.env').read_text().splitlines())
    tree = ROOT / 'work/rt-app'
    if command('git', '-C', str(tree), 'rev-parse', 'HEAD') != pins['RT_APP_COMMIT']:
        raise RuntimeError('Unexpected rt-app source revision')
    if command('git', '-C', str(tree), 'status', '--porcelain'):
        raise RuntimeError('rt-app source has local changes')
    config = Path('/boot/config-' + kernel).read_text()
    config = '\n'.join(line for line in config.splitlines() if not line.startswith('CONFIG_LOCALVERSION='))
    return dict(kernel=kernel, variant=kernel.rsplit('-', 1)[1], hostname=command('hostname'),
                boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                cmdline=Path('/proc/cmdline').read_text().strip(), settings=settings,
                project_commit=command('git', '-C', str(ROOT), 'rev-parse', 'HEAD'),
                harness_sha256=code_hash(Path(__file__).parent),
                rt_app_commit=pins['RT_APP_COMMIT'],
                binary_sha256=hashlib.sha256((ROOT / 'work/build-rt-app/src/rt-app').read_bytes()).hexdigest(),
                normalized_kernel_config_sha256=hashlib.sha256(config.encode()).hexdigest())


def run_stage(path, config, meta, deadline, *, task_slice_ns=None, frequency=None):
    path.mkdir()
    save(path / 'workload.json', config)
    meta['config_sha256'] = hashlib.sha256((path / 'workload.json').read_bytes()).hexdigest()
    timeout = min(timeout_seconds(config), deadline - time.time() - 60)
    if timeout < 1:
        raise RuntimeError('Allocation deadline reached')
    meta['started_unix'] = time.time()
    with stage_environment(path, meta), (path / 'console.log').open('w') as log:
        process = subprocess.Popen([str(ROOT / 'work/build-rt-app/src/rt-app'), 'workload.json'],
                                   cwd=path, stdout=log, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        meta['pid'] = process.pid
        try:
            if frequency:
                meta['frequency_before'] = check_frequency(frequency, path.name + ' before')
            meta['threads'] = threads(process.pid, meta['case']['workers'] + 1)
            verify_stage_threads(process.pid, meta)
            if task_slice_ns is not None:
                from task_slice import apply_after_start
                periodic = [t['tid'] for t in meta['threads'] if t['name'] == 'periodic-0']
                meta['task_slice'] = apply_after_start(process.pid, periodic[0], task_slice_ns)
            process.wait(timeout=timeout)
            if frequency:
                meta['frequency_after'] = check_frequency(frequency, path.name + ' after')
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            meta.update(returncode=process.returncode, finished_unix=time.time())
            save(path / 'metadata.json', meta)
    if process.returncode:
        raise RuntimeError(f'rt-app failed: {path}')
    return analyze_run(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--case', required=True)
    parser.add_argument('--experiment', choices=('sweep', 'experiment1'), default='sweep')
    parser.add_argument('--series', choices=SERIES, default='6.6')
    parser.add_argument('--variant', choices=('cfs', 'eevdf'), required=True)
    parser.add_argument('--repeat', type=int, required=True)
    parser.add_argument('--calibration', type=int, required=True)
    parser.add_argument('--code-hash', required=True)
    parser.add_argument('--hostname', required=True)
    parser.add_argument('--deadline', type=float, required=True)
    parser.add_argument('--min-seconds', type=float, default=30)
    parser.add_argument('--min-jobs', type=int, default=1000)
    parser.add_argument('--lock-fd', type=int, help=argparse.SUPPRESS)
    parser.add_argument('--coverage-factor', type=int, default=None,
                        help='Hog loop sizing factor; omitted keeps the historical default')
    parser.add_argument('--expect-base-slice-ns', type=int, default=None,
                        help='EEVDF only: require and record this base_slice_ns')
    parser.add_argument('--expect-frequency', choices=('performance',), default=None,
                        help='Require CPU 2 governor performance and turbo off before and after each stage')
    parser.add_argument('--task-slice-ns', type=int, default=None,
                        help='EEVDF >= 6.12: set the periodic thread slice with sched_setattr(sched_runtime)')
    args = parser.parse_args()
    selected = find_case(args.experiment, args.case)
    if len(selected) != 1:
        parser.error('Case does not belong to the selected experiment')
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    # One active benchmark on this user's node, even if a controller reconnects.
    with benchmark_lock(args.lock_fd):
        if (out / 'state.json').exists():
            raise RuntimeError('Existing attempt is preserved; inspect or resume from its state')
        state = dict(status='running', pid=os.getpid(), started_unix=time.time())
        save(out / 'state.json', state)
        try:
            common = context()
            common['series'] = args.series
            if args.experiment != 'sweep':
                common['experiment'] = args.experiment
            if common['kernel'] != kernel_release(args.series, args.variant) or common['hostname'] != args.hostname:
                raise RuntimeError('Wrong kernel or allocated node')
            if common['harness_sha256'] != args.code_hash:
                raise RuntimeError('Harness changed since plan creation')
            if args.expect_base_slice_ns is not None:
                if args.variant != 'eevdf' or read_slice() != args.expect_base_slice_ns:
                    raise RuntimeError('base_slice_ns differs from the value the controller set')
                common['base_slice_ns_expected'] = args.expect_base_slice_ns
            if args.task_slice_ns is not None:
                if args.variant != 'eevdf' or args.series == '6.6':
                    raise RuntimeError('A per-task slice needs EEVDF on Linux >= 6.12')
                common['task_slice_ns_requested'] = args.task_slice_ns
            if args.expect_frequency:
                common['frequency_expected'] = args.expect_frequency
            save(out / 'context.json', common)
            before = command('sudo', '-n', 'dmesg')
            (out / 'dmesg-before.txt').write_text(before + '\n')
            if Path('/proc/sys/kernel/tainted').read_text().strip() != '0':
                raise RuntimeError('Kernel already tainted')
            original_affinity = os.sched_getaffinity(0)
            os.sched_setaffinity(0, {0})
            case = selected[0]
            results = {}
            try:
                for warmup, name in ((True, 'warmup'), (False, 'measured')):
                    extra = {} if args.coverage_factor is None else dict(coverage_factor=args.coverage_factor)
                    config = make_config(case, args.calibration, warmup=warmup,
                                         min_seconds=args.min_seconds, min_jobs=args.min_jobs,
                                         experiment=args.experiment, **extra)
                    meta = dict(common, case=case, repeat=args.repeat, warmup=warmup,
                                calibration=args.calibration, min_seconds=args.min_seconds,
                                min_jobs=args.min_jobs, **extra)
                    results[name] = run_stage(out / name, config, meta, args.deadline,
                                              task_slice_ns=args.task_slice_ns, frequency=args.expect_frequency)
                    if args.expect_base_slice_ns is not None:
                        check_stage_slice(out / name, args.expect_base_slice_ns)
            finally:
                os.sched_setaffinity(0, original_affinity)
                after = command('sudo', '-n', 'dmesg')
                (out / 'dmesg-after.txt').write_text(after + '\n')
                (out / 'taint.txt').write_text(Path('/proc/sys/kernel/tainted').read_text())
            if (out / 'taint.txt').read_text().strip() != '0':
                raise RuntimeError('Kernel taint changed during case; inspect before continuing')
            ignored = dmesg_changes(before, after)
            (out / 'dmesg-ignored.txt').write_text(''.join(line + '\n' for line in ignored))
            results['sha256'] = file_hashes(out)
            save(out / 'complete.json', results)
            state.update(status='complete', finished_unix=time.time())
        except Exception as error:
            state.update(status='failed', finished_unix=time.time(), error=str(error))
            save(out / 'state.json', state)
            raise
        save(out / 'state.json', state)


if __name__ == '__main__':
    main()
