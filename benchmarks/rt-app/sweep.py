"""Experiment 1–3 definitions and strict validation of their rt-app logs."""
from kernel_series import SERIES, kernel_release, kernels, grub_entry

import argparse
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys

sys.dont_write_bytecode = True

FIELDS = 'idx perf run period start end rel_st slack c_duration c_period wu_lat'.split()
COUNTS = (0, 1, 2, 4, 8, 16)
BACKGROUND_US = 1000
DELAY_US = 500000
BACKGROUND_COVERAGE_FACTOR = 8


def check(condition, message):
    if not condition:
        raise ValueError(message)


def workloads():
    families = {
        'work': [(c, 10000) for c in (100, 250, 500, 1000, 2000, 4000, 6000, 8000)],
        'period': [(1000, p) for p in (2000, 5000, 10000, 20000, 50000, 100000)],
        'timescale': [(100, 1000), (200, 2000), (500, 5000), (1000, 10000),
                      (2000, 20000), (5000, 50000), (10000, 100000)],
    }
    pairs = {}
    for family, values in families.items():
        for c, p in values:
            pairs.setdefault((c, p), []).append(family)
    return [dict(id=f'work-{c}_period-{p}', work_us=c, period_us=p, families=names)
            for (c, p), names in pairs.items()]


def cases():
    return [dict(w, workers=n, id=f"{w['id']}_workers-{n}")
            for w in workloads() for n in COUNTS]


def experiment_cases(experiment=None):
    if experiment in (None, 'sweep'):
        return cases()
    if experiment == 'experiment1':
        from experiment1_spec import cases as experiment1_cases
        return experiment1_cases()
    raise ValueError('Unknown experiment protocol')


def make_config(case, calibration, *, warmup=False, min_seconds=30, min_jobs=1000, experiment=None,
                coverage_factor=BACKGROUND_COVERAGE_FACTOR):
    c, p, workers = (case[k] for k in ('work_us', 'period_us', 'workers'))
    if not (0 < c < p and workers in COUNTS and calibration > 0
            and min_seconds > 0 and min_jobs > 0):
        raise ValueError('Invalid workload, calibration, or measurement length')
    # Per-dataset hog sizing. The default keeps older datasets reproducible;
    # the per-run coverage check in analyze_run rejects any too-small value.
    check(type(coverage_factor) is int and 1 <= coverage_factor <= 64, 'Invalid background coverage factor')
    if experiment == 'experiment1':
        from experiment1_spec import validate_case
        check(validate_case(case) == case, 'Case is not in the Experiment 1 matrix')
    elif experiment not in (None, 'sweep'):
        raise ValueError('Unknown experiment protocol')
    # Separate warmups. Measured runs contain >=1,000 jobs and >=30 seconds
    # of nominal periods by default. Overloaded runs are allowed to drain.
    loops = max(100, math.ceil(1_000_000 / p)) if warmup else max(
        min_jobs, math.ceil(min_seconds * 1_000_000 / p))
    # Every competitor must outlast the periodic task, including overload.
    # Size finite work for both the period-limited and fair-share-limited case.
    # This is a sizing estimate: validate actual coverage rather than assuming it.
    # Fixed-work chunks can execute much faster once sustained contention raises
    # CPU frequency. A live m510 diagnostic exhausted the old 2x budget before
    # the foreground finished. Include the initial delay and a generous margin;
    # actual log coverage remains mandatory, never inferred from this estimate.
    background_loops = (math.ceil(coverage_factor *
                                  (DELAY_US + loops * max(p, c * (workers + 1))) /
                                  (max(1, workers) * BACKGROUND_US)) + 1000)
    max_rows = max(loops, background_loops if workers else 0)
    buffer_mb = max(8, math.ceil(max_rows * 512 / 1048576) + 1)
    config = {
        'global': dict(duration=-1, calibration=calibration, default_policy='SCHED_OTHER',
                       lock_pages=False, logdir='.', log_basename='rt-app',
                       log_size=buffer_mb, ftrace='none'),
        'tasks': {'periodic': {
            'policy': 'SCHED_OTHER', 'priority': 0, 'cpus': [2],
            'delay': DELAY_US, 'loop': loops,
            'phases': {'work': {'run': c, 'timer': {
                'ref': 'unique', 'period': p, 'mode': 'absolute'}}},
        }},
    }
    if workers:
        config['tasks']['background'] = {
            'instance': workers, 'policy': 'SCHED_OTHER', 'priority': 0,
            'cpus': [2], 'loop': background_loops,
            'phases': {'busy': {'run': BACKGROUND_US}},
        }
    return config


def nominal_seconds(config):
    task = config['tasks']['periodic']
    phase = task['phases']['work']
    foreground = task['loop'] * phase['run']
    background = config['tasks'].get('background')
    work = foreground + (background['instance'] * background['loop'] * BACKGROUND_US
                         if background else 0)
    return (DELAY_US + max(task['loop'] * phase['timer']['period'], work)) / 1e6


def timeout_seconds(config):
    return math.ceil(nominal_seconds(config) * 3 + 30)


def code_hash(directory):
    digest = hashlib.sha256()
    for path in sorted(Path(directory).glob('*.py')):
        if path.name.startswith('._'):
            continue
        digest.update(path.name.encode() + b'\0' + path.read_bytes())
    digest.update((Path(directory) / 'periodic.json').read_bytes())
    # Older frozen harnesses have no tracing/ directory and keep their original
    # digest. New trace configs and SQL are part of the measurement identity.
    assets = Path(directory) / 'tracing'
    for path in sorted(assets.rglob('*')):
        if path.is_file() and not path.name.startswith('._') and path.name != '.DS_Store':
            digest.update(str(path.relative_to(directory)).encode() + b'\0' + path.read_bytes())
    return digest.hexdigest()


def read_rows(path, count, work, period, calibration):
    with path.open() as stream:
        check(stream.readline().lstrip('#').split() == FIELDS, f'{path}: header')
        rows = []
        for line in stream:
            values = [int(x) for x in line.split()]
            check(len(values) == len(FIELDS), f'{path}: malformed row')
            rows.append(dict(zip(FIELDS, values)))
    check(len(rows) == count, f'{path}: expected {count} rows, got {len(rows)}')
    check(all(r['c_duration'] == work and r['c_period'] == period
              and r['perf'] == work // calibration and r['end'] >= r['start']
              for r in rows), f'{path}: work or timing mismatch')
    check(all(b['start'] >= a['end'] for a, b in zip(rows, rows[1:])),
          f'{path}: unordered rows')
    return rows


def percentile(values, q):
    return sorted(values)[math.ceil(q * len(values)) - 1]


def analyze_run(path):
    path = Path(path)
    raw = (path / 'workload.json').read_bytes()
    config = json.loads(raw)
    meta = json.loads((path / 'metadata.json').read_text())
    check(meta['returncode'] == 0, 'rt-app failed')
    check(meta['kernel'] == kernel_release(meta.get('series', '6.6'), meta['variant']), 'Wrong kernel')
    check(hashlib.sha256(raw).hexdigest() == meta['config_sha256'], 'Config checksum')
    expected = make_config(meta['case'], meta['calibration'], warmup=meta['warmup'],
                           min_seconds=meta['min_seconds'], min_jobs=meta['min_jobs'],
                           experiment=meta.get('experiment'),
                           coverage_factor=meta.get('coverage_factor', BACKGROUND_COVERAGE_FACTOR))
    check(config == expected, 'Config differs from declared case')
    phase = config['tasks']['periodic']['phases']['work']
    check(list(phase) == ['run', 'timer'], 'Periodic events must be run then timer')
    console = (path / 'console.log').read_text()
    check(f"pLoad = {meta['calibration']}ns" in console and
          'Calibrate ns per loop' not in console, 'Calibration changed')
    workers = meta['case']['workers']
    names = {'periodic-0'} | {f'background-{n}' for n in range(1, workers + 1)}
    observed = meta['threads']
    check(len(observed) == len(names) and {t['name'] for t in observed} == names,
          'Unexpected threads')
    for thread in observed:
        check(thread['affinity'] == [2] and thread['policy'] == 0 and thread['nice'] == 0,
              'Wrong thread scheduling')
        check(all(thread[k] == observed[0][k] for k in ('cgroup', 'autogroup')),
              'Different scheduling groups')
    if meta.get('experiment') == 'experiment1':
        from experiment1_environment import validate_run_environment
        validate_run_environment(path)
    check({f.name for f in path.glob('rt-app-*.log')} ==
          {f'rt-app-{name}.log' for name in names}, 'Missing or extra logs')
    n = config['tasks']['periodic']['loop']
    c, p = meta['case']['work_us'], meta['case']['period_us']
    rows = read_rows(path / 'rt-app-periodic-0.log', n, c, p, meta['calibration'])
    start, end = rows[0]['start'], rows[-1]['end']
    interval = (end - start) / 1e6
    check(interval > 0, 'Empty measurement interval')
    per_worker = {}
    for name in sorted(names - {'periodic-0'}):
        busy = read_rows(path / f'rt-app-{name}.log',
                         config['tasks']['background']['loop'], BACKGROUND_US, 0,
                         meta['calibration'])
        check(busy[0]['start'] <= start and busy[-1]['end'] >= end,
              f'{name}: hog coverage failed; competition did not cover entire foreground interval '
              f'(hog {busy[0]["start"]}..{busy[-1]["end"]}, periodic {start}..{end})')
        per_worker[name] = sum(r['start'] >= start and r['end'] <= end for r in busy) / interval
    latency = [p - r['slack'] for r in rows]
    check(min(latency) >= 0, 'Negative completion latency')
    # Time-binned latency distinguishes sustained latency from accumulating delay.
    bins = []
    for i in range(10):
        segment = latency[i * n // 10:(i + 1) * n // 10]
        if segment:
            bins.append(dict(decile=i + 1, p50_us=statistics.median(segment),
                             p99_us=percentile(segment, .99)))
    return dict(variant=meta['variant'], case=meta['case'], repeat=meta['repeat'],
                warmup=meta['warmup'], completed=n, unfinished=0,
                p50_us=statistics.median(latency), p95_us=percentile(latency, .95),
                p99_us=percentile(latency, .99), max_us=max(latency),
                missed_deadlines=sum(r['slack'] < 0 for r in rows),
                missed_fraction=sum(r['slack'] < 0 for r in rows) / n,
                periodic_interval_s=interval,
                background_chunks_per_s=sum(per_worker.values()),
                background_per_worker=per_worker, latency_deciles=bins)


def file_hashes(directory):
    return {str(p.relative_to(directory)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(Path(directory).rglob('*')) if p.is_file()
            and p.name not in ('complete.json', 'state.json', 'job.log', '.lock', '.DS_Store')
            and not p.name.startswith('._')}


def verify_copy(directory):
    directory = Path(directory)
    complete = json.loads((directory / 'complete.json').read_text())
    check(file_hashes(directory) == complete['sha256'], 'Backup file checksum mismatch')
    for name in ('warmup', 'measured'):
        result = analyze_run(directory / name)
        check(result == complete[name], f'{name}: local analysis differs')
    return complete['measured']


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--calibration', type=int, required=True)
    parser.add_argument('--repeats', type=int, default=5)
    args = parser.parse_args()
    nominal = sum(nominal_seconds(make_config(c, args.calibration, warmup=w))
                  for c in cases() for w in (False, True)) * 2 * args.repeats
    print(json.dumps(dict(workloads=workloads(), cases=cases(), repeats=args.repeats,
                         measured_runs=len(cases()) * 2 * args.repeats,
                         nominal_hours_including_warmups=nominal / 3600), indent=2))
