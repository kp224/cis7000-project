#!/usr/bin/env python3
"""Run one separate, traced rt-app diagnostic and preserve all failure evidence."""
from kernel_series import SERIES, kernel_release, kernels, grub_entry

import argparse
from contextlib import contextmanager
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

sys.dont_write_bytecode = True
from artifacts import digest, require, save
from process_utils import command, threads
from experiment_hooks import stage_environment, verify_stage_threads
from run_sweep_case import benchmark_lock, context
from sweep import analyze_run, experiment_cases, file_hashes, make_config, timeout_seconds
from trace_capture import TraceRecorder, boottime_ns

ROOT = Path(__file__).resolve().parents[2]


def clock_pair(prefix):
    # Keep adjacent readings: raw rt-app logs use CLOCK_MONOTONIC; ftrace uses boot.
    boot = boottime_ns()
    mono = time.monotonic_ns()
    return {prefix + '_boottime_ns': boot, prefix + '_monotonic_ns': mono}


@contextmanager
def interruption_handler():
    def interrupted(signum, _frame):
        raise InterruptedError(f'Diagnostic interrupted by signal {signum}')
    old = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def terminate_workload(process):
    if process.poll() is not None:
        return
    os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)


def run_stage(path, config, meta, deadline, recorder=None):
    path.mkdir()
    save(path / 'workload.json', config)
    meta['config_sha256'] = digest(path / 'workload.json')
    timeout = min(timeout_seconds(config), deadline - time.time() - 60)
    require(timeout >= 1, 'Allocation cutoff reached before diagnostic workload')
    meta.update(started_unix=time.time(), **clock_pair('started'))
    end = time.monotonic() + timeout
    with stage_environment(path, meta), (path / 'console.log').open('w') as log:
        process = subprocess.Popen([str(ROOT / 'work/build-rt-app/src/rt-app'), 'workload.json'],
                                   cwd=path, stdout=log, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        meta['pid'] = process.pid
        try:
            meta['threads'] = threads(process.pid, meta['case']['workers'] + 1)
            verify_stage_threads(process.pid, meta)
            meta.update(clock_pair('threads_verified'))
            while process.poll() is None:
                if recorder is not None:
                    recorder.assert_running()
                remaining = end - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('Diagnostic workload timed out')
                try:
                    process.wait(timeout=min(.25, remaining))
                except subprocess.TimeoutExpired:
                    pass
        finally:
            terminate_workload(process)
            meta.update(returncode=process.returncode, finished_unix=time.time(), **clock_pair('finished'))
            save(path / 'metadata.json', meta)
    require(process.returncode == 0, f'rt-app failed in {path}')
    return analyze_run(path)


def run(args, out):
    from trace_analysis import analyze_trace
    from trace_tools import load_tools, portable_tools

    require(sys.platform == 'linux' and os.getuid() != 0, 'Run diagnostics as the normal Linux benchmark user')
    require(math.isfinite(args.trace_seconds) and args.trace_seconds > 0, 'Trace duration must be positive and finite')
    require(args.calibration > 0, 'Calibration must be a positive integer')
    out.mkdir(parents=True, exist_ok=True)
    require(not (out / 'state.json').exists(), 'Existing diagnostic attempt is preserved')
    state = dict(status='running', kind='diagnostic', pid=os.getpid(), started_unix=time.time())
    save(out / 'state.json', state)
    recorder = None
    original_affinity = None
    before = None
    try:
        common = context()
        common['series'] = getattr(args, 'series', '6.6')
        if getattr(args, 'experiment', 'sweep') != 'sweep':
            common['experiment'] = args.experiment
        require(common['kernel'] == kernel_release(getattr(args, 'series', '6.6'), args.variant) and common['hostname'] == args.hostname,
                'Wrong kernel or allocated node')
        require(common['harness_sha256'] == args.code_hash, 'Harness changed since plan creation')
        tools = load_tools(ROOT, args.tool_manifest)
        common.update(kind='diagnostic', tools=portable_tools(tools), trace_seconds=args.trace_seconds)
        save(out / 'context.json', common)
        save(out / 'trace-tools.json', portable_tools(tools))
        case = next(case for case in experiment_cases(getattr(args, 'experiment', 'sweep')) if case['id'] == args.case)
        before = command('sudo', '-n', 'dmesg')
        (out / 'dmesg-before.txt').write_text(before + '\n')
        require(Path('/proc/sys/kernel/tainted').read_text().strip() == '0', 'Kernel is already tainted')
        original_affinity = os.sched_getaffinity(0)
        os.sched_setaffinity(0, {0})
        results = dict(kind='diagnostic')
        for warmup, name in ((True, 'warmup'), (False, 'measured')):
            config = make_config(case, args.calibration, warmup=warmup,
                                 min_seconds=args.trace_seconds, min_jobs=1,
                                 experiment=getattr(args, 'experiment', 'sweep'))
            meta = dict(common, case=case, repeat=1, warmup=warmup, calibration=args.calibration,
                        min_seconds=args.trace_seconds, min_jobs=1,
                        instrumented=not warmup, uid=os.getuid())
            if not warmup:
                watchdog = min(timeout_seconds(config) + 45, args.deadline - time.time() - 60)
                require(watchdog >= timeout_seconds(config), 'Insufficient allocation time for trace capture')
                recorder = TraceRecorder(out, args.tool_manifest, watchdog)
                recorder.start()
            results[name] = run_stage(out / name, config, meta, args.deadline, recorder if not warmup else None)
            if not warmup:
                recorder.finish()
        after = command('sudo', '-n', 'dmesg')
        (out / 'dmesg-after.txt').write_text(after + '\n')
        taint = Path('/proc/sys/kernel/tainted').read_text().strip()
        (out / 'taint.txt').write_text(taint + '\n')
        require(before == after and taint == '0', 'Kernel logs/taint changed during diagnostic')
        try:
            health = analyze_trace(out, tools)
        except Exception as error:
            save(out / 'trace-health.json', dict(valid=False, errors=[str(error)]))
            raise
        save(out / 'trace-health.json', health)
        require(health.get('valid', False), 'Trace validation rejected the diagnostic')
        results['trace_health'] = health
        results['sha256'] = file_hashes(out)
        save(out / 'complete.json', results)
        state.update(status='complete', finished_unix=time.time())
    except BaseException as error:
        state.update(status='failed', error=str(error), finished_unix=time.time())
        raise
    finally:
        if recorder is not None:
            try:
                recorder.abort()
            except Exception as error:
                state.update(status='failed', cleanup_error=str(error))
        if original_affinity is not None:
            os.sched_setaffinity(0, original_affinity)
        if before is not None and not (out / 'dmesg-after.txt').exists():
            try:
                (out / 'dmesg-after.txt').write_text(command('sudo', '-n', 'dmesg') + '\n')
                (out / 'taint.txt').write_text(Path('/proc/sys/kernel/tainted').read_text())
            except Exception as error:
                state.update(status='failed', kernel_log_error=str(error))
        save(out / 'state.json', state)
    require(state['status'] == 'complete', 'Diagnostic cleanup failed; inspect saved state')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--case', required=True)
    parser.add_argument('--experiment', choices=('sweep', 'experiment1'), default='sweep')
    parser.add_argument('--series', choices=SERIES, default='6.6')
    parser.add_argument('--variant', required=True, choices=('cfs', 'eevdf'))
    parser.add_argument('--calibration', type=int, required=True)
    parser.add_argument('--code-hash', required=True)
    parser.add_argument('--hostname', required=True)
    parser.add_argument('--deadline', type=float, required=True)
    parser.add_argument('--trace-seconds', type=float, required=True)
    parser.add_argument('--lock-fd', type=int, help=argparse.SUPPRESS)
    parser.add_argument('--tool-manifest', type=Path, default=ROOT / 'work/perfetto/tools.json')
    args = parser.parse_args()
    if args.case not in {case['id'] for case in experiment_cases(args.experiment)}:
        parser.error('Case does not belong to the selected experiment')
    with benchmark_lock(args.lock_fd), interruption_handler():
        run(args, args.output.resolve())


if __name__ == '__main__':
    main()
