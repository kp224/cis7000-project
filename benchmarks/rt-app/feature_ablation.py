#!/usr/bin/env python3
"""EEVDF-6.6 mechanism ablation: which scheduler feature causes the wake-up delay?

Runs Experiment 1 cases on the booted EEVDF kernel while toggling one runtime
feature in /sys/kernel/debug/sched/features per condition:
  base              stock 6.6 EEVDF (PLACE_LAG, RUN_TO_PARITY, NO_HRTICK)
  NO_PLACE_LAG      waking task is placed at lag 0 instead of keeping its lag
  NO_RUN_TO_PARITY  a running task can be preempted before its slice is used up
  HRTICK            slices end on time instead of at the next 4 ms tick
Conditions are interleaved within each repeat. Features are restored at exit.
"""
import argparse
import json
from pathlib import Path
import random
import subprocess
import sys
import time

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from sweep import code_hash

FEATURES = Path('/sys/kernel/debug/sched/features')
CONDITIONS = {'base': [], 'NO_PLACE_LAG': ['NO_PLACE_LAG'], 'NO_RUN_TO_PARITY': ['NO_RUN_TO_PARITY'],
              'HRTICK': ['HRTICK']}
CASES = ('work-1000_period-10000_workers-4', 'work-1000_period-10000_workers-8',
         'work-5000_period-50000_workers-4')
BASELINE = {'PLACE_LAG', 'RUN_TO_PARITY', 'NO_HRTICK'}


def features():
    return set(subprocess.check_output(['sudo', '-n', 'cat', str(FEATURES)], text=True).split())


def write_feature(name):
    subprocess.run(['sudo', '-n', 'tee', str(FEATURES)], input=name + '\n', text=True,
                   stdout=subprocess.DEVNULL, check=True)


def apply(condition):
    for name in ('PLACE_LAG', 'RUN_TO_PARITY', 'NO_HRTICK'):
        write_feature(name)
    for name in CONDITIONS[condition]:
        write_feature(name)
    expected = (BASELINE - {n[3:] if n.startswith('NO_') else 'NO_' + n for n in CONDITIONS[condition]}) \
        | set(CONDITIONS[condition])
    observed = features()
    if not expected <= observed:
        raise RuntimeError(f'{condition}: features not applied: {sorted(expected - observed)}')
    return sorted(observed)


def run_one(output, case, condition, repeat, args):
    folder = output / condition / case / f'run-{repeat}'
    for attempt in (1, 2):
        target = folder if attempt == 1 else folder.with_name(folder.name + '-retry')
        observed = apply(condition)
        command = ['taskset', '-c', '0,2', sys.executable, '-B', '-u', str(HERE / 'run_sweep_case.py'), str(target),
                   '--case', case, '--variant', 'eevdf', '--repeat', str(repeat), '--calibration', str(args.calibration),
                   '--code-hash', code_hash(HERE), '--hostname', subprocess.check_output(['hostname'], text=True).strip(), '--deadline', str(time.time() + 7200),
                   '--min-seconds', '10', '--min-jobs', '300', '--series', '6.6', '--experiment', 'experiment1',
                   '--coverage-factor', '4', '--expect-base-slice-ns', '3000000']
        target.parent.mkdir(parents=True, exist_ok=True)
        with (target.parent / f'{target.name}.log').open('w') as log:
            result = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT)
        if result.returncode == 0:
            from experiment1_spec import analyze_wakeup_run
            metrics = analyze_wakeup_run(target / 'measured')
            recorded = sorted(json.loads((target / 'measured/environment-before.json').read_text())
                              ['scheduler']['files']['features']['value'].split())
            if recorded != observed:
                raise RuntimeError(f'{target}: recorded features differ from the applied condition')
            return dict(condition=condition, case=case, repeat=repeat, attempt=attempt, path=str(target.relative_to(output)),
                        p50_us=metrics['p50_us'], p99_us=metrics['p99_us'], max_us=metrics['max_us'],
                        samples=metrics['sample_count'], zero_excluded=metrics['zero_wu_lat_excluded'],
                        features=observed)
    return dict(condition=condition, case=case, repeat=repeat, failed=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dataset')
    parser.add_argument('--calibration', type=int, default=34)
    parser.add_argument('--repeats', type=int, default=2)
    args = parser.parse_args()
    import os
    if not os.uname().release.endswith('-eevdf') or not os.uname().release.startswith('6.6'):
        raise SystemExit('Boot 6.6.0-cis7000-eevdf first')
    output = HERE.parents[1] / 'results' / args.dataset
    output.mkdir(parents=True)
    commit = subprocess.check_output(['git', '-C', str(HERE.parents[1]), 'rev-parse', 'HEAD'], text=True).strip()
    original = sorted(features())
    (output / 'plan.json').write_text(json.dumps(dict(commit=commit, harness_sha256=code_hash(HERE), cases=CASES,
                                                      conditions=CONDITIONS, repeats=args.repeats,
                                                      original_features=original, calibration=args.calibration), indent=2))
    rows = []
    try:
        for repeat in range(1, args.repeats + 1):
            for case in CASES:
                conditions = list(CONDITIONS)
                random.Random(7000 + repeat * 31 + CASES.index(case)).shuffle(conditions)
                for condition in conditions:
                    rows.append(run_one(output, case, condition, repeat, args))
                    (output / 'results.json').write_text(json.dumps(rows, indent=2))
                    print(json.dumps(rows[-1]), flush=True)
    finally:
        apply('base')
        (output / 'restored-features.txt').write_text(' '.join(sorted(features())) + '\n')
    (output / 'DONE').write_text('ok\n')


if __name__ == '__main__':
    main()
