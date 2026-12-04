#!/usr/bin/env python3
"""Unattended experiment chain (overnight round 1; --plan round2/round3/ablation/round4).

Round 1: Exp 1 -> Exp 2 -> Exp 3 -> optional Exp 1 bonus.
Round 2: Exp 1 (4 repeats) -> mechanism tests (scheduler feature toggles,
EEVDF slice + HRTICK) -> RQ2 per-task slice on 6.12 -> Exp 3 rerun. Round 2
pins CPU 2 frequency (performance governor, turbo off) at every boot.

One results directory per night. A systemd service restarts this controller
after each planned kernel reboot. Blocks (one experiment, repeat, kernel and
slice) start only if their estimated duration ends before the hard end time.
Failed jobs are retried once, then skipped and recorded.
"""
import argparse
from datetime import datetime, timezone, timedelta
import os
from pathlib import Path
import pwd
import random
import re
import shutil
import subprocess
import sys
import time
import traceback

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from artifacts import dataset_name, read, require, save
from kernel_series import kernel_release
from sweep import code_hash, make_config, nominal_seconds, timeout_seconds

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SERVICE = 'cis7000-overnight.service'
SLICE_PATH = Path('/sys/kernel/debug/sched/base_slice_ns')
DEFAULT_SLICE = 3000000
EXP2_SLICES = (750000, 1500000)
EXP2_WORKERS = (4, 8)
EXP2_PERIODS_MS = (10, 16, 25, 50)
FEATURES_PATH = Path('/sys/kernel/debug/sched/features')
TOGGLED_FEATURES = ('WAKEUP_PREEMPTION', 'GENTLE_FAIR_SLEEPERS', 'HRTICK', 'RUN_TO_PARITY', 'PLACE_LAG',
                    'DELAY_DEQUEUE', 'PREEMPT_SHORT')
CPUFREQ = Path('/sys/devices/system/cpu/cpu2/cpufreq')
NO_TURBO = Path('/sys/devices/system/cpu/intel_pstate/no_turbo')
MECH_CASES = ('work-1000_period-10000_workers-4', 'work-1000_period-10000_workers-8',
              'work-5000_period-50000_workers-4')
# condition label -> (base_slice_ns, feature toggles, per-task slice ns)
MECH_EEVDF = {'base': (3000000, (), None), 'slice3ms-HRTICK': (3000000, ('HRTICK',), None),
              'slice750us-HRTICK': (750000, ('HRTICK',), None)}
MECH_CFS = {'base': (None, (), None), 'NO_WAKEUP_PREEMPTION': (None, ('NO_WAKEUP_PREEMPTION',), None),
            'NO_GENTLE_FAIR_SLEEPERS': (None, ('NO_GENTLE_FAIR_SLEEPERS',), None)}
RQ2_EEVDF = {'default': (None, (), None), 'task-slice-100us': (None, (), 100000),
             'task-slice-500us': (None, (), 500000), 'task-slice-1000us': (None, (), 1000000)}
RQ2_CFS = {'base': (None, (), None)}
# Round 3: Exp 2 rerun (global slice, no HRTICK) with the default slice in the same boot.
EXP2_EEVDF = {'slice-3000us': (3000000, (), None), 'slice-1500us': (1500000, (), None),
              'slice-750us': (750000, (), None)}
# EEVDF 6.6 feature ablation: default 3 ms slice, no HRTICK; one feature off at a time, then both.
ABLATION_EEVDF = {'base': (3000000, (), None),
                  'NO_RUN_TO_PARITY': (3000000, ('NO_RUN_TO_PARITY',), None),
                  'NO_PLACE_LAG': (3000000, ('NO_PLACE_LAG',), None),
                  'NO_RUN_TO_PARITY-NO_PLACE_LAG': (3000000, ('NO_RUN_TO_PARITY', 'NO_PLACE_LAG'), None)}
# Round 4: why does RQ2's tail stay in ms? Per-task slice with HRTICK or without RUN_TO_PARITY (6.12).
RQ2_FOLLOWUP = {'default': (None, (), None), 'default-HRTICK': (None, ('HRTICK',), None),
                'task-slice-100us': (None, (), 100000),
                'task-slice-100us-HRTICK': (None, ('HRTICK',), 100000),
                'task-slice-100us-NO_RUN_TO_PARITY': (None, ('NO_RUN_TO_PARITY',), 100000)}
# Round 5, 6.6 EEVDF: Exp 2 again, now with HRTICK (the slice is enforced on time), plus the default control.
SLICE_HRTICK = {'base': (3000000, (), None), 'slice-3000us-HRTICK': (3000000, ('HRTICK',), None),
                'slice-1500us-HRTICK': (1500000, ('HRTICK',), None),
                'slice-750us-HRTICK': (750000, ('HRTICK',), None),
                'slice-375us-HRTICK': (375000, ('HRTICK',), None)}
# Round 5, 6.12 EEVDF: which 6.12 feature makes 100 us task-slice runs land in the slow mode?
TASK_SLICE_ABLATION = {'task-slice-100us': (None, (), 100000),
                       'task-slice-100us-NO_DELAY_DEQUEUE': (None, ('NO_DELAY_DEQUEUE',), 100000),
                       'task-slice-100us-NO_PLACE_LAG': (None, ('NO_PLACE_LAG',), 100000),
                       'task-slice-100us-NO_PREEMPT_SHORT': (None, ('NO_PREEMPT_SHORT',), 100000)}
MULTI_SERIES = ('round2', 'round3', 'ablation', 'round4', 'round5')
DEFAULT_REBOOT_S = 600
SAFETY_S = 300
EST = timezone(timedelta(hours=-5), 'EST')


def other(variant):
    return 'cfs' if variant == 'eevdf' else 'eevdf'


def _job(experiment, variant, repeat, case, slice_ns=None, *, series='6.6', condition=None, features=(),
         task_slice_ns=None):
    """slice_ns is the global EEVDF base slice; only 6.6 EEVDF jobs set and check it."""
    if variant == 'eevdf' and slice_ns is None and series == '6.6':
        slice_ns = DEFAULT_SLICE
    label = f'slice-{slice_ns}' if experiment == 'exp2' else variant
    if condition is None:
        path = f"{experiment}/{label}/{case['id']}/run-{repeat}"
    else:
        path = f"{experiment}/{series}-{variant}/{condition}/{case['id']}/run-{repeat}"
    return dict(experiment=experiment, series=series, variant=variant, repeat=repeat, case=case,
                slice_ns=slice_ns, condition=condition, features=list(features), task_slice_ns=task_slice_ns,
                path=path)


def kernel_key(job):
    return job.get('series', '6.6'), job['variant']


def booted_key():
    release = os.uname().release
    return release.split('.0-', 1)[0], release.rsplit('-', 1)[1]


def _shuffled(items, seed):
    items = list(items)
    random.Random(seed).shuffle(items)
    return items


def build_blocks(start, *, exp1_repeats=3, bonus_repeats=(4,), exp2_repeats=2, exp3_repeats=2, seed=7000,
                 exp1_cases=None, exp2_cases=None, exp3_cases=None):
    """Ordered blocks that minimize reboots from the currently booted kernel."""
    from experiment1_spec import burst_cases, cases
    exp1 = exp1_cases if exp1_cases is not None else [c for c in cases() if c['workers'] in (0, 4, 8)]
    exp2 = exp2_cases if exp2_cases is not None else [
        c for c in cases() if c['workers'] in EXP2_WORKERS and c['period_us'] // 1000 in EXP2_PERIODS_MS]
    exp3 = exp3_cases if exp3_cases is not None else burst_cases()
    blocks = []

    def add(experiment, repeat, variant, selected, group, slice_ns=None):
        ordered = _shuffled(selected, seed * 7 + repeat * 13 + len(experiment))
        jobs = [_job(experiment, variant, repeat, case, slice_ns) for case in ordered]
        label = f'slice-{slice_ns}' if experiment == 'exp2' else variant
        blocks.append(dict(id=f'{experiment}-r{repeat}-{label}', experiment=experiment, repeat=repeat,
                           variant=variant, slice_ns=jobs[0]['slice_ns'], group=group, jobs=jobs))

    # Exp 1: kernel order alternates by repeat, starting with the booted kernel.
    for repeat in range(1, exp1_repeats + 1):
        first = start if repeat % 2 else other(start)
        for variant in (first, other(first)):
            add('exp1', repeat, variant, exp1, 'main')
    # Exp 2 on EEVDF only; slice order alternates by repeat.
    for repeat in range(1, exp2_repeats + 1):
        for slice_ns in (EXP2_SLICES if repeat % 2 else EXP2_SLICES[::-1]):
            add('exp2', repeat, 'eevdf', exp2, 'main', slice_ns)
    # Exp 3 starts on EEVDF (already booted after Exp 2) and alternates.
    for repeat in range(1, exp3_repeats + 1):
        first = 'eevdf' if repeat % 2 else 'cfs'
        for variant in (first, other(first)):
            add('exp3', repeat, variant, exp3, 'main')
    # Optional extra Exp 1 repeats, continuing the alternation; start on the booted kernel.
    last = blocks[-1]['variant'] if blocks else start
    for repeat in bonus_repeats:
        for variant in (last, other(last)):
            add('exp1', repeat, variant, exp1, f'bonus-r{repeat}')
        last = other(last)
    return blocks


def condition_block(block_id, experiment, series, variant, conditions, cases, repeats, group, seed):
    """All conditions of one kernel in one boot; conditions interleaved per case and repeat."""
    jobs = []
    for repeat in range(1, repeats + 1):
        for case in _shuffled(cases, seed + repeat):
            for label in _shuffled(conditions, seed * 3 + repeat * 17 + case['period_us'] + case['workers']):
                slice_ns, features, task_slice = conditions[label]
                jobs.append(_job(experiment, variant, repeat, case, slice_ns, series=series, condition=label,
                                 features=features, task_slice_ns=task_slice))
    return dict(id=block_id, experiment=experiment, repeat=0, series=series, variant=variant, slice_ns=None,
                group=group, jobs=jobs)


def build_round2_blocks(start, *, exp1_repeats=4, mech_repeats=2, rq2_repeats=2, exp3_repeats=2, seed=8000):
    """Priority order: Exp 1, mechanism tests, RQ2 on 6.12, Exp 3 (pairs admitted only together)."""
    from experiment1_spec import all_cases, burst_cases, cases
    known = {c['id']: c for c in all_cases()}
    mech = [known[i] for i in MECH_CASES]
    blocks = build_blocks(start, exp1_repeats=exp1_repeats, bonus_repeats=(), exp2_repeats=0, exp3_repeats=0,
                          seed=seed)
    for block in blocks:
        block['series'] = '6.6'
    last = blocks[-1]['variant']
    mech_blocks = {'eevdf': condition_block('mech-6.6-eevdf', 'mech', '6.6', 'eevdf', MECH_EEVDF, mech,
                                            mech_repeats, 'main', seed + 1),
                   'cfs': condition_block('mech-6.6-cfs', 'mech', '6.6', 'cfs', MECH_CFS, mech,
                                          mech_repeats, 'main', seed + 2)}
    blocks += [mech_blocks[last], mech_blocks[other(last)]]
    blocks += [condition_block('rq2-6.12-cfs', 'rq2', '6.12', 'cfs', RQ2_CFS, mech, rq2_repeats, 'rq2', seed + 3),
               condition_block('rq2-6.12-eevdf', 'rq2', '6.12', 'eevdf', RQ2_EEVDF, mech, rq2_repeats, 'rq2',
                               seed + 4)]
    for repeat in range(1, exp3_repeats + 1):
        first = 'eevdf' if repeat % 2 else 'cfs'
        for variant in (first, other(first)):
            ordered = _shuffled(burst_cases(), seed * 7 + repeat * 13 + 4)
            blocks.append(dict(id=f'exp3-r{repeat}-{variant}', experiment='exp3', repeat=repeat, series='6.6',
                               variant=variant, slice_ns=DEFAULT_SLICE if variant == 'eevdf' else None,
                               group=f'exp3-r{repeat}', jobs=[_job('exp3', variant, repeat, c) for c in ordered]))
    return blocks


def build_round3_blocks(start, *, exp2_repeats=4, rq2_repeats=8, seed=9000):
    """Exp 2 rerun on 6.6 EEVDF, then a longer RQ2 on 6.12 (pair admitted only together)."""
    from experiment1_spec import all_cases, cases
    known = {c['id']: c for c in all_cases()}
    rq2 = [known[i] for i in MECH_CASES]
    exp2 = [c for c in cases() if c['workers'] in EXP2_WORKERS and c['period_us'] // 1000 in EXP2_PERIODS_MS]
    exp2_block = condition_block('exp2-6.6-eevdf', 'exp2', '6.6', 'eevdf', EXP2_EEVDF, exp2, exp2_repeats,
                                 'main', seed + 1)
    rq2_blocks = [condition_block('rq2-6.12-eevdf', 'rq2', '6.12', 'eevdf', RQ2_EEVDF, rq2, rq2_repeats, 'rq2',
                                  seed + 2),
                  condition_block('rq2-6.12-cfs', 'rq2', '6.12', 'cfs', RQ2_CFS, rq2, rq2_repeats, 'rq2', seed + 3)]
    if start == 'cfs':
        rq2_blocks.reverse()
    return [exp2_block] + rq2_blocks


def build_ablation_blocks(start, *, repeats=6, seed=10000):
    """All ablation conditions in one 6.6 EEVDF boot, interleaved per case and repeat."""
    from experiment1_spec import all_cases
    known = {c['id']: c for c in all_cases()}
    return [condition_block('abl-6.6-eevdf', 'abl', '6.6', 'eevdf', ABLATION_EEVDF,
                            [known[i] for i in MECH_CASES], repeats, 'main', seed)]


def build_round4_blocks(start, *, followup_repeats=6, mech_repeats=6, exp1_repeats=4, seed=11000):
    """RQ2 follow-up on 6.12 EEVDF, mechanism tests again on 6.6, then Exp 1 on 6.12 (kernel order alternating)."""
    from experiment1_spec import all_cases, cases
    known = {c['id']: c for c in all_cases()}
    mech = [known[i] for i in MECH_CASES]
    blocks = [condition_block('rq2f-6.12-eevdf', 'rq2f', '6.12', 'eevdf', RQ2_FOLLOWUP, mech, followup_repeats,
                              'main', seed + 1),
              condition_block('mech-6.6-eevdf', 'mech', '6.6', 'eevdf', MECH_EEVDF, mech, mech_repeats, 'main',
                              seed + 2),
              condition_block('mech-6.6-cfs', 'mech', '6.6', 'cfs', MECH_CFS, mech, mech_repeats, 'main', seed + 3)]
    exp1 = [c for c in cases() if c['workers'] in (0, 4, 8)]
    for repeat in range(1, exp1_repeats + 1):
        first = 'eevdf' if repeat % 2 else 'cfs'
        for variant in (first, other(first)):
            jobs = [_job('exp1', variant, repeat, c, series='6.12', condition='default')
                    for c in _shuffled(exp1, seed * 7 + repeat * 13)]
            blocks.append(dict(id=f'exp1-6.12-r{repeat}-{variant}', experiment='exp1', repeat=repeat, series='6.12',
                               variant=variant, slice_ns=None, group='main', jobs=jobs))
    return blocks


def build_round5_blocks(booted, *, slice_repeats=6, ablation_repeats=10, seed=12000):
    """6.6 EEVDF slice sweep with HRTICK and the 6.12 EEVDF task-slice feature ablation (one boot each).

    The block for the booted kernel (series, variant) goes first, saving a reboot."""
    from experiment1_spec import all_cases
    known = {c['id']: c for c in all_cases()}
    mech = [known[i] for i in MECH_CASES]
    blocks = [condition_block('hrslice-6.6-eevdf', 'hrslice', '6.6', 'eevdf', SLICE_HRTICK, mech, slice_repeats,
                              'main', seed + 1),
              condition_block('tsabl-6.12-eevdf', 'tsabl', '6.12', 'eevdf', TASK_SLICE_ABLATION, mech,
                              ablation_repeats, 'main', seed + 2)]
    if booted == ('6.12', 'eevdf'):
        blocks.reverse()
    return blocks


def smoke_ablation_blocks(start):
    """One job per ablation condition on the booted 6.6 EEVDF kernel; no reboot."""
    from experiment1_spec import all_cases
    require(start == 'eevdf', 'Ablation smoke runs on the booted 6.6 EEVDF kernel')
    case = {c['id']: c for c in all_cases()}['work-1000_period-10000_workers-4']
    return [condition_block('smoke-abl-6.6-eevdf', 'abl', '6.6', 'eevdf', ABLATION_EEVDF, [case], 1, 'main', 1)]


def smoke_round3_blocks(start):
    """One Exp 2 job per slice on 6.6 EEVDF; no reboot."""
    from experiment1_spec import all_cases
    require(start == 'eevdf', 'Round-3 smoke runs on the booted 6.6 EEVDF kernel')
    case = {c['id']: c for c in all_cases()}['work-1000_period-10000_workers-4']
    return [condition_block('smoke-6.6-eevdf', 'exp2', '6.6', 'eevdf', EXP2_EEVDF, [case], 1, 'main', 1)]


def smoke_round2_blocks(start):
    """One short job per new code path; two planned reboots (6.6 other kernel, then 6.12 EEVDF)."""
    from experiment1_spec import all_cases
    known = {c['id']: c for c in all_cases()}
    four = known['work-1000_period-10000_workers-4']
    by_variant = {
        'eevdf': [_job('exp1', 'eevdf', 1, known['work-1000_period-10000_workers-0']),
                  _job('exp1', 'eevdf', 1, known['work-1000_period-10000_workers-8']),
                  _job('mech', 'eevdf', 1, four, 750000, condition='slice750us-HRTICK', features=('HRTICK',))],
        'cfs': [_job('exp1', 'cfs', 1, known['work-1000_period-10000_workers-4']),
                _job('mech', 'cfs', 1, four, condition='NO_WAKEUP_PREEMPTION', features=('NO_WAKEUP_PREEMPTION',)),
                _job('mech', 'cfs', 1, four, condition='NO_GENTLE_FAIR_SLEEPERS',
                     features=('NO_GENTLE_FAIR_SLEEPERS',))]}
    blocks = [dict(id=f'smoke-6.6-{v}', experiment='smoke', repeat=1, series='6.6', variant=v, slice_ns=None,
                   group='main', jobs=by_variant[v]) for v in (start, other(start))]
    blocks.append(dict(id='smoke-6.12-eevdf', experiment='smoke', repeat=1, series='6.12', variant='eevdf',
                       slice_ns=None, group='main', jobs=[
                           _job('rq2', 'eevdf', 1, four, series='6.12', condition='task-slice-100us',
                                task_slice_ns=100000),
                           _job('rq2', 'eevdf', 1, four, series='6.12', condition='default')]))
    return blocks


# ---------------------------------------------------------------- estimates

def job_nominal(plan, job):
    return sum(nominal_seconds(make_config(job['case'], plan['calibration'], warmup=w,
                                           min_seconds=plan['min_seconds'], min_jobs=plan['min_jobs'],
                                           experiment='experiment1', coverage_factor=plan['coverage_factor']))
               for w in (True, False))


def job_timeout(plan, job):
    return sum(timeout_seconds(make_config(job['case'], plan['calibration'], warmup=w,
                                           min_seconds=plan['min_seconds'], min_jobs=plan['min_jobs'],
                                           experiment='experiment1', coverage_factor=plan['coverage_factor']))
               for w in (True, False)) + 120


def estimate_job(plan, progress, job):
    """Max observed duration of this case/kernel, else the observed ratio to nominal, else 3x."""
    done = [j for j in progress['jobs'].values() if j.get('status') == 'done' and j.get('duration_s')]
    same = [j['duration_s'] for j in done if j['case_id'] == job['case']['id'] and j['variant'] == job['variant']
            and j.get('task_slice_ns') == job.get('task_slice_ns')]
    if same:
        return max(same) * 1.1 + 5
    nominal = job_nominal(plan, job)
    ratios = [j['duration_s'] / j['nominal_s'] for j in done
              if j['workers'] == job['case']['workers'] and j.get('nominal_s')]
    if ratios:
        return nominal * max(ratios) * 1.15 + 10
    return nominal * 3 + 60


def reboot_estimate(progress):
    observed = progress.get('reboot_durations_s', [])
    return max(observed) * 1.2 + 30 if observed else DEFAULT_REBOOT_S


def block_remaining(plan, progress, block):
    return sum(estimate_job(plan, progress, job) for job in block['jobs']
               if progress['jobs'].get(job['path'], {}).get('status') not in ('done', 'skipped'))


# ---------------------------------------------------------------- node actions

def read_slice():
    return int(subprocess.check_output(['sudo', '-n', 'cat', str(SLICE_PATH)], text=True, timeout=10).strip())


def set_slice(value):
    subprocess.run(['sudo', '-n', 'tee', str(SLICE_PATH)], input=f'{value}\n', text=True,
                   stdout=subprocess.DEVNULL, check=True, timeout=10)
    require(read_slice() == value, f'Could not set base_slice_ns to {value}')


def features():
    return set(subprocess.check_output(['sudo', '-n', 'cat', str(FEATURES_PATH)], text=True, timeout=10).split())


def write_feature(name):
    subprocess.run(['sudo', '-n', 'tee', str(FEATURES_PATH)], input=name + '\n', text=True,
                   stdout=subprocess.DEVNULL, check=True, timeout=10)


def expected_features(baseline, toggles):
    result = set(baseline)
    for token in toggles:
        name = token[3:] if token.startswith('NO_') else token
        result -= {name, 'NO_' + name}
        result.add(token)
    return result


def apply_features(baseline, toggles):
    """Return to the boot baseline for every toggled feature, then apply toggles; verify all."""
    for name in TOGGLED_FEATURES:
        for token in (name, 'NO_' + name):
            if token in baseline:
                write_feature(token)
    for token in toggles:
        require((token[3:] if token.startswith('NO_') else token) in TOGGLED_FEATURES, f'Unknown toggle {token}')
        require(token in baseline or (token[3:] if token.startswith('NO_') else 'NO_' + token) in baseline,
                f'Feature {token} does not exist on {os.uname().release}')
        write_feature(token)
    expected = expected_features(baseline, toggles)
    observed = features()
    require(observed == expected, f'Features not applied: missing {sorted(expected - observed)}, '
                                  f'extra {sorted(observed - expected)}')
    return sorted(expected)


def pin_frequency():
    """CPU 2: performance governor; turbo off (intel_pstate). Returns the verified state."""
    subprocess.run(['sudo', '-n', 'tee', str(CPUFREQ / 'scaling_governor')], input='performance\n', text=True,
                   stdout=subprocess.DEVNULL, check=True, timeout=10)
    subprocess.run(['sudo', '-n', 'tee', str(NO_TURBO)], input='1\n', text=True,
                   stdout=subprocess.DEVNULL, check=True, timeout=10)
    from run_sweep_case import check_frequency
    return check_frequency('performance', 'pin_frequency')


def normalized_config_sha256(kernel):
    import hashlib
    config = Path('/boot/config-' + kernel).read_text()
    config = '\n'.join(line for line in config.splitlines() if not line.startswith('CONFIG_LOCALVERSION='))
    return hashlib.sha256(config.encode()).hexdigest()


def series_plan(plan, series):
    """Plan view for one kernel series (identity differs only by kernel config)."""
    view = dict(plan, series=series)
    if plan.get('identities'):
        view['identity'] = plan['identities'][series]
    return view


def git_head():
    return subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip()


def disable_service():
    subprocess.run(['sudo', '-n', 'systemctl', 'disable', SERVICE], check=False, timeout=60)


def now_text(ts=None):
    ts = time.time() if ts is None else ts
    return (datetime.fromtimestamp(ts, timezone.utc).strftime('%H:%M UTC') + ' / '
            + datetime.fromtimestamp(ts, EST).strftime('%H:%M EST'))


# ---------------------------------------------------------------- init

def initialize(args, output):
    import node_sweep
    from protocol import identity
    require(not output.exists(), 'Dataset already exists')
    round2 = args.plan in MULTI_SERIES
    series_allowed = ('6.6', '6.12') if round2 else ('6.6',)
    require(os.uname().release in [kernel_release(s, v) for s in series_allowed for v in ('cfs', 'eevdf')],
            'Boot a 6.6 test kernel first (round 2: any test kernel)')
    frequency = pin_frequency() if round2 else None
    status = subprocess.check_output(['git', '-C', str(ROOT), 'status', '--porcelain'], text=True)
    require(not status.strip(), 'Run only from a clean committed checkout')
    end = datetime.fromisoformat(args.end)
    require(end.tzinfo is not None and end.timestamp() > time.time() + 600, 'End must be a future time with offset')
    start = os.uname().release.rsplit('-', 1)[1]
    if args.plan == 'round5':
        require(not args.smoke, 'Round 5 reuses smoke-tested code paths (feature toggles, HRTICK, task slice)')
        blocks = build_round5_blocks(booted_key(), slice_repeats=args.mech_repeats, ablation_repeats=args.ablation_repeats,
                                     seed=args.seed)
    elif args.plan == 'round4':
        require(not args.smoke, 'Round 4 reuses code paths already smoke-tested in rounds 2-3 and the ablation')
        blocks = build_round4_blocks(start, followup_repeats=args.rq2_repeats, mech_repeats=args.mech_repeats,
                                     exp1_repeats=args.exp1_repeats, seed=args.seed)
    elif args.plan == 'ablation':
        blocks = smoke_ablation_blocks(start) if args.smoke else build_ablation_blocks(
            start, repeats=args.ablation_repeats, seed=args.seed)
    elif args.plan == 'round3':
        blocks = smoke_round3_blocks(start) if args.smoke else build_round3_blocks(
            start, exp2_repeats=args.exp2_repeats, rq2_repeats=args.rq2_repeats, seed=args.seed)
    elif round2:
        blocks = smoke_round2_blocks(start) if args.smoke else build_round2_blocks(
            start, exp1_repeats=args.exp1_repeats, exp3_repeats=args.exp3_repeats, seed=args.seed)
    elif args.smoke:
        from experiment1_spec import all_cases
        known = {c['id']: c for c in all_cases()}
        pick = lambda *ids: [known[i] for i in ids]
        blocks = []
        e1 = pick('work-1000_period-10000_workers-0', 'work-1000_period-10000_workers-8')
        e2 = pick('work-1000_period-10000_workers-4')
        e3 = pick('work-5000_period-50000_workers-4')
        for variant in (start, other(start)):
            jobs = [_job('exp1', variant, 1, c) for c in e1] + [_job('exp3', variant, 1, c) for c in e3]
            if variant == 'eevdf':
                jobs += [_job('exp2', variant, 1, c, 750000) for c in e2]
            blocks.append(dict(id=f'smoke-{variant}', experiment='smoke', repeat=1, variant=variant,
                               slice_ns=None, group='main', jobs=jobs))
    else:
        blocks = build_blocks(start, exp1_repeats=args.exp1_repeats, bonus_repeats=tuple(args.bonus_repeats),
                              exp2_repeats=args.exp2_repeats, exp3_repeats=args.exp3_repeats, seed=args.seed)
    paths = [job['path'] for block in blocks for job in block['jobs']]
    require(len(paths) == len(set(paths)), 'Duplicate job paths')
    ctx = node_sweep.live_context()
    identities = None
    if round2:
        identities = {}
        for series in ('6.6', '6.12'):
            hashes = {normalized_config_sha256(kernel_release(series, v)) for v in ('cfs', 'eevdf')}
            require(len(hashes) == 1, f'{series} CFS and EEVDF kernel configs differ')
            identities[series] = dict(identity(ctx), normalized_kernel_config_sha256=hashes.pop())
    plan = dict(controller='overnight', round=args.plan, frequency='performance' if round2 else None,
                frequency_state_at_init=frequency, identities=identities, experiment='experiment1', series='6.6', dataset=output.name,
                root=str(ROOT), output=str(output), created_unix=time.time(), commit=git_head(),
                harness_sha256=code_hash(HERE), machine=node_sweep.machine(), hostname=ctx['hostname'],
                identity=identity(ctx), initial_context=ctx, calibration=args.calibration,
                calibration_note=args.calibration_note, coverage_factor=args.coverage_factor,
                min_seconds=args.min_seconds, min_jobs=args.min_jobs, seed=args.seed,
                end=args.end, end_unix=end.timestamp(), smoke=args.smoke, start_variant=start,
                default_slice_ns=DEFAULT_SLICE, timer_slack_ns=1, cpu=2, policy='SCHED_OTHER', nice=0,
                blocks=blocks)
    output.mkdir(parents=True)
    save(output / 'plan.json', plan)
    save(output / 'boots.json', {})
    save(output / 'progress.json', dict(status='ready', blocks={b['id']: dict(status='pending') for b in blocks},
                                        jobs={}, failures=[], events=[], reboot_durations_s=[],
                                        baseline_features={}, frequency_by_boot={}))
    write_status(plan, read(output / 'progress.json'), output)
    return plan


# ---------------------------------------------------------------- one job

def run_job(plan, output, job, lock_fd, folder):
    args = ['taskset', '-c', '0,2', sys.executable, '-B', '-u', str(HERE / 'run_sweep_case.py'),
            str(folder), '--case', job['case']['id'], '--variant', job['variant'], '--repeat', str(job['repeat']),
            '--calibration', str(plan['calibration']), '--code-hash', plan['harness_sha256'],
            '--hostname', plan['hostname'], '--deadline', str(plan['end_unix'] + 7200),
            '--min-seconds', str(plan['min_seconds']), '--min-jobs', str(plan['min_jobs']),
            '--lock-fd', str(lock_fd), '--series', job.get('series', '6.6'), '--experiment', 'experiment1',
            '--coverage-factor', str(plan['coverage_factor'])]
    if job['variant'] == 'eevdf' and job['slice_ns'] is not None:
        args += ['--expect-base-slice-ns', str(job['slice_ns'])]
    if plan.get('frequency'):
        args += ['--expect-frequency', plan['frequency']]
    if job.get('task_slice_ns') is not None:
        args += ['--task-slice-ns', str(job['task_slice_ns'])]
    folder.mkdir(parents=True)
    with (folder / 'job.log').open('w') as log:
        subprocess.run(args, stdout=log, stderr=subprocess.STDOUT, check=True,
                       timeout=job_timeout(plan, job), pass_fds=(lock_fd,))


def verify_job(plan, folder, job, expected_features=None):
    from experiment1_spec import _wakeup_metrics
    from protocol import identity, verify_planned_copy
    from run_sweep_case import check_stage_slice
    view = series_plan(plan, job.get('series', '6.6'))
    validated = verify_planned_copy(folder, view, job['variant'], job['repeat'], job['case'])
    require(identity(read(folder / 'context.json')) == view['identity'], 'Run identity differs from plan')
    require(read(folder / 'state.json')['status'] == 'complete', 'Worker did not finish successfully')
    for stage in ('warmup', 'measured'):
        meta = read(folder / stage / 'metadata.json')
        require(meta.get('coverage_factor') == plan['coverage_factor'], 'Coverage factor differs from plan')
        if job['variant'] == 'eevdf' and job['slice_ns'] is not None:
            require(meta.get('base_slice_ns_expected') == job['slice_ns'], 'Slice metadata differs')
            check_stage_slice(folder / stage, job['slice_ns'])
        if plan.get('frequency'):
            for key in ('frequency_before', 'frequency_after'):
                require(meta.get(key, {}).get('governor') == 'performance' and meta[key].get('no_turbo') == '1',
                        f'{stage}: frequency not pinned ({key})')
        if job.get('task_slice_ns') is not None:
            evidence = meta.get('task_slice') or {}
            require(evidence.get('readback', {}).get('runtime_ns') == job['task_slice_ns']
                    and evidence.get('later', {}).get('runtime_ns') == job['task_slice_ns'],
                    f'{stage}: per-task slice not verified')
        else:
            require('task_slice' not in meta, f'{stage}: unexpected per-task slice')
        if expected_features is not None:
            recorded = sorted(read(folder / stage / 'environment-before.json')['scheduler']['files']
                              ['features']['value'].split())
            require(recorded == expected_features, f'{stage}: recorded features differ from the condition')
    metrics = _wakeup_metrics(folder / 'measured', validated)
    ignored = (folder / 'dmesg-ignored.txt').read_text().splitlines()
    measured = read(folder / 'measured' / 'metadata.json')
    return dict(p50_us=metrics['p50_us'], p99_us=metrics['p99_us'], max_us=metrics['max_us'],
                **{key: metrics[key] for key in ('start_lat_p50_us', 'start_lat_p99_us', 'start_lat_max_us',
                                                 'start_lat_count', 'start_lat_jobs_excluded_before_slice',
                                                 'run_p50_us', 'run_min_us')},
                task_slice_readback_ns=(measured.get('task_slice') or {}).get('readback', {}).get('runtime_ns'),
                features=expected_features,
                sample_count=metrics['sample_count'], row_count=metrics['row_count'],
                zero_wu_lat_excluded=metrics['zero_wu_lat_excluded'], status_metric=metrics['status'],
                completion_p99_us=validated['p99_us'], missed_fraction=validated['missed_fraction'],
                dmesg_ignored=ignored)


def attempt_job(plan, output, progress, job, lock_fd, baseline=None):
    record = progress['jobs'].setdefault(job['path'], dict(
        experiment=job['experiment'], variant=job['variant'], repeat=job['repeat'], case_id=job['case']['id'],
        workers=job['case']['workers'], period_ms=job['case']['period_us'] // 1000,
        work_us=job['case']['work_us'], slice_ns=job['slice_ns'], attempts=0, status='pending',
        series=job.get('series', '6.6'), condition=job.get('condition'), task_slice_ns=job.get('task_slice_ns'),
        nominal_s=job_nominal(plan, job)))
    folder = output / job['path']
    if folder.exists():  # interrupted by a crash or unplanned reboot: counts as a failed attempt
        moved = folder.with_name(folder.name + f'.failed-{record["attempts"]}')
        folder.rename(moved)
        progress['failures'].append(dict(path=job['path'], attempt=record['attempts'], at=time.time(),
                                         error='Interrupted attempt found on restart', kept=str(moved.relative_to(output))))
    while record['attempts'] < 2:
        record['attempts'] += 1
        record.update(status='running', started_unix=time.time())
        save(output / 'progress.json', progress)
        try:
            expected = None
            if job['variant'] == 'eevdf' and job['slice_ns'] is not None:
                set_slice(job['slice_ns'])
            if baseline is not None:
                expected = apply_features(baseline, job.get('features', []))
            run_job(plan, output, job, lock_fd, folder)
            record.update(verify_job(plan, folder, job, expected))
            record.update(status='done', finished_unix=time.time(),
                          duration_s=time.time() - record['started_unix'])
            save(output / 'progress.json', progress)
            return
        except Exception as error:
            text = str(error)
            if isinstance(error, subprocess.CalledProcessError) and (folder / 'job.log').exists():
                tail = (folder / 'job.log').read_text(errors='replace').strip().splitlines()[-3:]
                text += ' | ' + ' / '.join(tail)
            moved = None
            if folder.exists():
                moved = folder.with_name(folder.name + f'.failed-{record["attempts"]}')
                folder.rename(moved)
            progress['failures'].append(dict(path=job['path'], attempt=record['attempts'], at=time.time(),
                                             error=text[:600], kept=str(moved.relative_to(output)) if moved else None))
            print(f'FAILED attempt {record["attempts"]} {job["path"]}: {text[:300]}', flush=True)
            # Recover a sane slice and feature state before any retry.
            try:
                restore_defaults(baseline)
            except Exception:
                pass
    record.update(status='skipped', reason='failed twice', finished_unix=time.time())
    save(output / 'progress.json', progress)


# ---------------------------------------------------------------- status and report

def restore_defaults(baseline):
    if booted_key() == ('6.6', 'eevdf'):
        set_slice(DEFAULT_SLICE)
    if baseline is not None:
        apply_features(baseline, [])


def write_status(plan, progress, output):
    lines = [f"# Overnight run `{plan['dataset']}`", '',
             f"Updated {now_text()} — status **{progress['status']}**"
             + (f" — current: `{progress.get('current')}`" if progress.get('current') and progress['status'] == 'running' else ''),
             '', f"- Commit `{plan['commit']}`, harness `{plan['harness_sha256'][:12]}`",
             f"- Calibration {plan['calibration']} ns ({plan.get('calibration_note') or 'n/a'}); coverage factor {plan['coverage_factor']}",
             f"- Runs: --min-seconds {plan['min_seconds']} --min-jobs {plan['min_jobs']}; CPU 2, SCHED_OTHER, nice 0, timer slack 1 ns",
             f"- Hard end {now_text(plan['end_unix'])}; kernel now `{os.uname().release}`", '']
    if progress.get('error'):
        lines += [f"**Controller error:** {progress['error']}", '']
    if plan.get('frequency'):
        lines.insert(-1, f"- CPU 2 frequency: governor {plan['frequency']}, turbo off (applied and checked every boot and stage)")
    lines += ['| Block | Kernel | Slice | Done | Failed/skipped | Start | End | Note |', '|---|---|---|---|---|---|---|---|']
    for block in plan['blocks']:
        state = progress['blocks'][block['id']]
        records = [progress['jobs'].get(j['path'], {}) for j in block['jobs']]
        done = sum(r.get('status') == 'done' for r in records)
        skipped = sum(r.get('status') == 'skipped' for r in records)
        lines.append(f"| {block['id']} ({block['group']}) | {block.get('series', '6.6')}-{block['variant']} | {block.get('slice_ns') or ''} | "
                     f"{done}/{len(block['jobs'])} | {skipped} | "
                     f"{now_text(state['started_unix']) if state.get('started_unix') else ''} | "
                     f"{now_text(state['finished_unix']) if state.get('finished_unix') else ''} | "
                     f"{state['status']}{': ' + state['reason'] if state.get('reason') else ''} |")
    estimate = time.time()
    for block in plan['blocks']:
        if progress['blocks'][block['id']]['status'] in ('pending', 'running') and (
                block['group'] == 'main' or plan.get('round') in MULTI_SERIES):
            estimate += block_remaining(plan, progress, block)
    lines += ['', f"Rough estimated finish ({'all blocks, excluding reboots' if plan.get('round') in MULTI_SERIES else 'main blocks'}): {now_text(estimate)}", '']
    if progress.get('reboot_durations_s'):
        lines.append(f"Reboots: {len(progress['reboot_durations_s'])}, durations (s): "
                     + ', '.join(str(round(x)) for x in progress['reboot_durations_s']))
    lines += ['', f"## Failures ({len(progress['failures'])})", '']
    lines += [f"- {now_text(f['at'])} `{f['path']}` attempt {f['attempt']}: {f['error']}" for f in progress['failures']] or ['None.']
    ignored = [(path, line) for path, r in progress['jobs'].items() for line in r.get('dmesg_ignored', [])]
    lines += ['', f'## Ignored dmesg lines ({len(ignored)})', '']
    lines += [f'- `{path}`: {line}' for path, line in ignored] or ['None.']
    lines += ['', '## Events', ''] + [f"- {now_text(e['at'])} {e['text']}" for e in progress['events'][-60:]]
    text = '\n'.join(lines) + '\n'
    temporary = output / 'STATUS.md.tmp'
    temporary.write_text(text)
    temporary.replace(output / 'STATUS.md')


def event(output, progress, text):
    progress['events'].append(dict(at=time.time(), text=text))
    print(text, flush=True)
    save(output / 'progress.json', progress)


def make_report(output, figures):
    command = ['taskset', '-c', '0', '/usr/bin/python3', '-B', str(HERE / 'overnight_report.py'), str(output)]
    if not figures:
        command.append('--no-figures')
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=300)
        (output / 'report.log').write_text(result.stdout + result.stderr)
    except Exception as error:
        (output / 'report.log').write_text(f'Report failed: {error}\n')


# ---------------------------------------------------------------- controller

def run(output, lock_fd):
    import node_sweep
    plan = read(output / 'plan.json')
    progress = read(output / 'progress.json')
    if progress['status'] in ('complete', 'failed'):
        disable_service()
        return 0
    try:
        pending = progress.get('pending_reboot')
        node_sweep.wait_for_boot_identity(plan, progress)
        node_sweep.reconcile_boot(progress, node_sweep.boot_id(), os.uname().release)
        if pending:
            progress['reboot_durations_s'].append(time.time() - pending['requested_unix'])
            event(output, progress, f"Booted {os.uname().release} after planned reboot")
        round2 = plan.get('round') in MULTI_SERIES
        allowed = [kernel_release(s, v) for s in (('6.6', '6.12') if round2 else ('6.6',)) for v in ('cfs', 'eevdf')]
        require(os.uname().release in allowed, f'Not on a planned test kernel: {os.uname().release}')
        require(git_head() == plan['commit'] and code_hash(HERE) == plan['harness_sha256'],
                'Checkout differs from the planned commit/harness')
        key = booted_key()
        baseline = None
        if round2:
            # First sight of this boot: record the kernel's default features before any toggle.
            boot = node_sweep.boot_id()
            if boot not in progress['baseline_features']:
                progress['baseline_features'][boot] = sorted(features())
                save(output / 'progress.json', progress)
            baseline = set(progress['baseline_features'][boot])
            progress['frequency_by_boot'][boot] = pin_frequency()
            save(output / 'progress.json', progress)
        node_sweep.boot_checks(series_plan(plan, key[0]), output)
        current = key[1]
        restore_defaults(baseline)
        progress.update(status='running', pid=os.getpid())
        save(output / 'progress.json', progress)
        for index, block in enumerate(plan['blocks']):
            state = progress['blocks'][block['id']]
            if state['status'] in ('done', 'skipped'):
                continue
            block_key = (block.get('series', '6.6'), block['variant'])
            if state['status'] == 'pending':
                remaining = block_remaining(plan, progress, block)
                need = remaining + (reboot_estimate(progress) if block_key != key else 0)
                if block['group'] != 'main':
                    # A bonus repeat runs only if all its blocks fit, including the next switch.
                    rest = [b for b in plan['blocks'][index + 1:] if b['group'] == block['group']]
                    need += sum(block_remaining(plan, progress, b) + reboot_estimate(progress) for b in rest)
                if time.time() + need + SAFETY_S > plan['end_unix']:
                    for b in [block] + ([b for b in plan['blocks'][index + 1:] if b['group'] == block['group']]
                                        if block['group'] != 'main' else []):
                        progress['blocks'][b['id']].update(
                            status='skipped', reason=f'would not finish by end (needs ~{need / 60:.0f} min)')
                    event(output, progress, f"Skipped {block['id']}: needs ~{need / 60:.0f} min")
                    write_status(plan, progress, output)
                    continue
                if block_key != key:
                    restore_defaults(baseline)
                    event(output, progress, f"Rebooting into {block_key[0]}-{block_key[1]} for {block['id']}")
                    write_status(plan, progress, output)
                    node_sweep.request_reboot(output, progress, block['variant'], block_key[0])
                    return 0
                state.update(status='running', started_unix=time.time(),
                             estimate_s=remaining)
                event(output, progress, f"Started {block['id']} (estimate {remaining / 60:.0f} min)")
            require(block_key == key, f"Block {block['id']} is running on the wrong kernel")
            for job in block['jobs']:
                record = progress['jobs'].get(job['path'], {})
                if record.get('status') in ('done', 'skipped'):
                    continue
                if time.time() + estimate_job(plan, progress, job) > plan['end_unix']:
                    progress['jobs'][job['path']] = dict(record, status='skipped', reason='end time',
                                                         case_id=job['case']['id'], variant=job['variant'])
                    event(output, progress, f"Skipped job {job['path']}: end time")
                    continue
                progress['current'] = job['path']
                write_status(plan, progress, output)
                attempt_job(plan, output, progress, job, lock_fd, baseline)
                make_report(output, figures=False)
                write_status(plan, progress, output)
            restore_defaults(baseline)
            state.update(status='done', finished_unix=time.time())
            event(output, progress, f"Finished {block['id']}")
            make_report(output, figures=True)
        restore_defaults(baseline)
        progress.update(status='complete', finished_unix=time.time(), current=None)
        event(output, progress, f"Chain complete on {os.uname().release}; service disabled")
        make_report(output, figures=True)
        write_status(plan, progress, output)
        disable_service()
        return 0
    except Exception as error:
        progress.update(status='failed', error=f'{error}', traceback=traceback.format_exc()[-3000:])
        save(output / 'progress.json', progress)
        try:
            boot = progress.get('baseline_features', {}).get(open('/proc/sys/kernel/random/boot_id').read().strip())
            restore_defaults(set(boot) if boot else None)
        except Exception:
            pass
        write_status(plan, progress, output)
        make_report(output, figures=True)
        disable_service()
        print(traceback.format_exc(), file=sys.stderr, flush=True)
        return 2


def unit_text(output, username):
    for value in (str(ROOT), str(output), username):
        require(re.fullmatch(r'[A-Za-z0-9_./-]+', value), 'Service paths/user must not contain special characters')
    return f'''[Unit]
Description=CIS7000 overnight experiment chain
Requires=testbed.service sys-kernel-tracing.mount
Wants=network-online.target
After=local-fs.target testbed.service sys-kernel-tracing.mount network-online.target
RequiresMountsFor={ROOT} {output}
StartLimitIntervalSec=600
StartLimitBurst=3

[Service]
Type=simple
User={username}
WorkingDirectory={ROOT}
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/python3 -B -u {HERE / 'overnight.py'} run {output.name}
CPUAffinity=0 2
Nice=0
Restart=on-failure
RestartPreventExitStatus=2
RestartSec=20
KillMode=control-group
TimeoutStopSec=30
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
'''


def install_service(output):
    read(output / 'plan.json')
    require(read(output / 'progress.json')['status'] == 'ready', 'Install only a fresh dataset')
    require(subprocess.run(['systemctl', 'is-active', '--quiet', SERVICE]).returncode != 0, 'Service is active')
    require(subprocess.run(['systemctl', 'is-enabled', '--quiet', 'cis7000-sweep.service']).returncode != 0,
            'cis7000-sweep.service is enabled; it must stay disabled')
    source = output / SERVICE
    source.write_text(unit_text(output, pwd.getpwuid(os.getuid()).pw_name))
    subprocess.run(['sudo', '-n', 'systemd-analyze', 'verify', str(source)], check=True)
    subprocess.run(['sudo', '-n', 'install', '-m', '0644', str(source), f'/etc/systemd/system/{SERVICE}'], check=True)
    subprocess.run(['sudo', '-n', 'systemctl', 'daemon-reload'], check=True)
    subprocess.run(['sudo', '-n', 'systemctl', 'enable', SERVICE], check=True)
    print(f'Installed and enabled {SERVICE}. Start with: sudo systemctl start {SERVICE}')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init')
    init.add_argument('dataset', type=dataset_name)
    init.add_argument('--end', required=True, help='Hard end time with offset, e.g. 2026-12-01T11:30:00+00:00')
    init.add_argument('--calibration', type=int, required=True)
    init.add_argument('--calibration-note', default='')
    init.add_argument('--coverage-factor', type=int, default=4)
    init.add_argument('--min-seconds', type=float, default=10)
    init.add_argument('--min-jobs', type=int, default=300)
    init.add_argument('--seed', type=int, default=7000)
    init.add_argument('--exp1-repeats', type=int, default=3)
    init.add_argument('--bonus-repeats', type=int, nargs='*', default=[4])
    init.add_argument('--exp2-repeats', type=int, default=2)
    init.add_argument('--exp3-repeats', type=int, default=2)
    init.add_argument('--smoke', action='store_true', help='Tiny plan covering every code path and one reboot')
    init.add_argument('--rq2-repeats', type=int, default=8)
    init.add_argument('--ablation-repeats', type=int, default=6)
    init.add_argument('--mech-repeats', type=int, default=6)
    init.add_argument('--plan', choices=('round1',) + MULTI_SERIES, default='round1')
    for name in ('run', 'install-service', 'status'):
        commands.add_parser(name).add_argument('dataset', type=dataset_name)
    args = parser.parse_args(argv)
    import node_sweep
    output = node_sweep.output_path(args.dataset)
    if args.command == 'status':
        print((output / 'STATUS.md').read_text())
        return 0
    node_sweep.check_platform()
    from run_sweep_case import benchmark_lock
    with node_sweep.controller_lock(), benchmark_lock() as lock_fd:
        os.sched_setaffinity(0, {0})
        if args.command == 'init':
            initialize(args, output)
            print(output / 'STATUS.md')
        elif args.command == 'install-service':
            install_service(output)
        else:
            return run(output, lock_fd)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
