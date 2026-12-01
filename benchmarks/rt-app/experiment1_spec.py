"""Experiment 1 matrix and untraced rt-app timer-return lateness analysis.

No observations are pooled across repeated runs. Zero-valued wu_lat rows are
excluded as requested, but are not asserted to be definite no-sleep events.
"""
from collections import defaultdict
import csv
import hashlib
import json
import math
from pathlib import Path
import statistics

from artifacts import digest, read, save

HERE = Path(__file__).resolve().parent
PERIODS_MS = (2, 3, 4, 5, 8, 10, 13, 16, 25, 50, 100)
WORKERS = (0, 2, 4, 8)
WORK_US = 1000
METRIC_NOTES = [
    'wu_lat is rt-app timer-return lateness in integer microseconds, not pure scheduler wakeup-to-dispatch delay.',
    'The timer event follows the work event. Its wu_lat is logged in that row and normally precedes the next iteration.',
    'All wu_lat == 0 rows are excluded. They include no-sleep paths and may include positive delays truncated below one microsecond.',
    'p50 and p99 use nearest-rank percentiles within each run; repeat summaries summarize those run-level values without pooling jobs.',
    'The strict period_ms > workers + 1 admission rule is a nominal fair-share rule; calibrated fixed work is not guaranteed elapsed CPU time.',
    'Only untraced measured performance runs contribute to this analysis; warmups and diagnostic traces are excluded.',
    'Scheduler controls must match across all measured runs of the same kernel; CFS and EEVDF are compared separately.',
]


def check(condition, message):
    if not condition:
        raise ValueError(message)


def cases():
    return [dict(id=f'work-{WORK_US}_period-{period * 1000}_workers-{workers}',
                 work_us=WORK_US, period_us=period * 1000, workers=workers,
                 families=['experiment1'])
            for workers in WORKERS for period in PERIODS_MS if period > workers + 1]


# Overnight Experiment 3: burst-size sweep at one period, same admission rule.
BURST_PERIOD_MS = 50
BURST_WORK_US = (100, 500, 1000, 2000, 3000, 5000)
BURST_WORKERS = (0, 4)


def admissible(work_us, period_us, workers):
    """Nominal fair-share rule; for 1000 us work it is period_ms > workers + 1."""
    return period_us > (workers + 1) * work_us


def burst_cases():
    result = [dict(id=f'work-{work}_period-{BURST_PERIOD_MS * 1000}_workers-{workers}',
                   work_us=work, period_us=BURST_PERIOD_MS * 1000, workers=workers,
                   families=['experiment1'])
              for workers in BURST_WORKERS for work in BURST_WORK_US]
    check(all(admissible(c['work_us'], c['period_us'], c['workers']) for c in result),
          'Burst case violates the admission rule')
    return result


def all_cases():
    """Experiment 1 matrix plus the burst cases (same protocol, other work sizes)."""
    known = {case['id']: case for case in cases()}
    for case in burst_cases():
        known.setdefault(case['id'], case)
    return list(known.values())


def workloads():
    return [dict(id=f'work-{WORK_US}_period-{period * 1000}', work_us=WORK_US,
                 period_us=period * 1000, families=['experiment1']) for period in PERIODS_MS]


def validate_case(case):
    canonical = {row['id']: row for row in all_cases()}.get(case.get('id'))
    check(canonical is not None and all(case.get(key) == canonical[key]
          for key in ('work_us', 'period_us', 'workers')), 'Case is outside the admitted Experiment 1 matrix')
    return canonical


def _validate_environment(path):
    from experiment1_environment import validate_run_environment
    return validate_run_environment(path)


def _harness_hash():
    from sweep import code_hash
    return code_hash(HERE)


def scheduler_settings(snapshot):
    """Normalize only measured scheduler controls, not timestamps or idle counters."""
    result = {}
    for name, attribute in sorted(snapshot['scheduler']['files'].items()):
        check(type(attribute.get('available')) is bool, 'Invalid scheduler availability flag')
        value = attribute.get('value') if attribute['available'] else None
        check(not attribute['available'] or isinstance(value, str), 'Invalid scheduler setting value')
        if name == 'features' and attribute['available']:
            value = sorted(value.split())
        result[name] = dict(available=attribute['available'], value=value)
    check(result, 'No scheduler settings were recorded')
    return result


def scheduler_signature(settings):
    return hashlib.sha256(json.dumps(settings, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _settings_by_kernel(rows):
    settings_by_kernel, signatures = {}, {}
    for row in rows:
        settings = row['scheduler_settings']
        signature = scheduler_signature(settings)
        check(signature == row['scheduler_settings_sha256'], 'Scheduler signature differs from recorded values')
        variant = row['variant']
        check(variant not in signatures or signatures[variant] == signature,
              f'Scheduler settings changed across {variant} measured runs')
        settings_by_kernel[variant] = settings
        signatures[variant] = signature
    return settings_by_kernel, signatures


def start_lateness(rows, period_us, from_monotonic_us=None):
    """Job start minus intended release, for every job (no rows dropped).

    rt-app's absolute timer releases job k at t_first + k*period. Each row
    gives t_next = start + run + slack (timer target after that job), so
    t_first is estimated per row and the median taken; the spread is kept as
    a check. Job 0 has no timer before it and is not counted. With
    from_monotonic_us, only jobs released at or after that time count.
    """
    estimates = sorted(r['start'] + r['run'] + r['slack'] - (k + 1) * period_us for k, r in enumerate(rows))
    t_first = estimates[len(estimates) // 2]
    check(estimates[len(estimates) // 100] - t_first >= -20 and estimates[-len(estimates) // 100 - 1] - t_first <= 20,
          'rt-app rows do not fit an absolute release grid')
    late = [r['start'] - (t_first + k * period_us) for k, r in enumerate(rows)
            if k >= 1 and (from_monotonic_us is None or t_first + k * period_us >= from_monotonic_us)]
    check(late and min(late) >= -20, 'Job started before its release')
    ordered = sorted(late)

    def percentile(q):
        return ordered[math.ceil(q * len(ordered)) - 1]

    runs = sorted(r['run'] for r in rows)
    return dict(start_lat_count=len(late), start_lat_p50_us=percentile(.5), start_lat_p99_us=percentile(.99),
                start_lat_max_us=ordered[-1], start_lat_jobs_excluded_before_slice=len(rows) - 1 - len(late),
                release_grid_spread_us=[estimates[0] - t_first, estimates[-1] - t_first],
                run_p50_us=runs[len(runs) // 2], run_min_us=runs[0])


def _wakeup_metrics(path, validated_metrics):
    from sweep import read_rows

    path = Path(path)
    metadata = read(path / 'metadata.json')
    check(metadata.get('experiment') == 'experiment1', 'Expected Experiment 1 metadata')
    check(metadata.get('warmup') is False and metadata.get('kind', 'performance') == 'performance'
          and metadata.get('instrumented', False) is False and 'diagnostic' not in path.parts,
          'Only untraced measured performance rows may enter Experiment 1 statistics')
    case = validate_case(metadata['case'])
    environment = _validate_environment(path)
    settings = scheduler_settings(read(path / 'environment-before.json'))
    rows = read_rows(path / 'rt-app-periodic-0.log', validated_metrics['completed'],
                     case['work_us'], case['period_us'], metadata['calibration'])
    values = [row['wu_lat'] for row in rows]
    check(all(value >= 0 for value in values), 'Negative wu_lat is invalid')
    included = sorted(value for value in values if value > 0)
    applied = metadata.get('task_slice', {}).get('applied_monotonic_us')
    lateness = start_lateness(rows, case['period_us'], applied)

    def percentile(q):
        return included[math.ceil(q * len(included)) - 1] if included else None

    excluded = len(values) - len(included)
    return dict(experiment='experiment1', metric='wu_lat', variant=metadata['variant'],
                case=case, repeat=metadata['repeat'], row_count=len(values),
                sample_count=len(included), zero_wu_lat_excluded=excluded,
                zero_wu_lat_fraction=excluded / len(values),
                p50_us=percentile(.50), p99_us=percentile(.99),
                max_us=max(included) if included else None,
                status='ok' if included else 'no_positive_wu_lat',
                boot_id=metadata.get('boot_id'), scheduler_settings=settings,
                scheduler_settings_sha256=scheduler_signature(settings),
                environment_validation=environment, **lateness)


def analyze_wakeup_run(path):
    """Validate a measured stage and summarize its nonzero wu_lat observations."""
    from sweep import analyze_run
    return _wakeup_metrics(Path(path), analyze_run(path))


def summarize_runs(rows, expected_repeats=None):
    """Summarize distributions of per-run percentiles, never concatenate jobs."""
    rows = list(rows)
    _settings_by_kernel(rows)
    grouped = defaultdict(list)
    seen = set()
    for row in rows:
        case = validate_case(row['case'])
        check(row['variant'] in ('cfs', 'eevdf') and type(row['repeat']) is int and row['repeat'] > 0,
              'Invalid kernel/repeat identity')
        key = (row['variant'], case['id'], row['repeat'])
        check(key not in seen, 'Duplicate Experiment 1 repeat')
        seen.add(key)
        check(row['row_count'] == row['sample_count'] + row['zero_wu_lat_excluded'], 'Inconsistent row accounting')
        grouped[(row['variant'], case['workers'], case['period_us'])].append(row)
    groups = []
    for (variant, _, _), selected in sorted(grouped.items()):
        selected.sort(key=lambda row: row['repeat'])
        metrics = {}
        for name in ('p50_us', 'p99_us', 'max_us'):
            values = [row[name] for row in selected if row[name] is not None]
            metrics[name] = dict(median=statistics.median(values) if values else None,
                                 min=min(values) if values else None,
                                 max=max(values) if values else None)
        groups.append(dict(variant=variant, case=selected[0]['case'], repeats=len(selected),
                           expected_repeats=expected_repeats,
                           repeats_with_samples=sum(row['sample_count'] > 0 for row in selected),
                           row_count_total=sum(row['row_count'] for row in selected),
                           sample_count_total=sum(row['sample_count'] for row in selected),
                           zero_wu_lat_excluded_total=sum(row['zero_wu_lat_excluded'] for row in selected),
                           scheduler_settings=selected[0]['scheduler_settings'],
                           scheduler_settings_sha256=selected[0]['scheduler_settings_sha256'],
                           metrics=metrics, per_repeat=[{key: row[key] for key in (
                               'repeat', 'row_count', 'sample_count', 'zero_wu_lat_excluded',
                               'p50_us', 'p99_us', 'max_us', 'status')} for row in selected]))
    return groups


def _write_csv(path, rows, fieldnames):
    temporary = path.with_suffix(path.suffix + '.tmp')
    with temporary.open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(path)


def write_report(root, report):
    root = Path(root)
    suffix = '' if report['complete'] else '.partial'
    save(root / f'experiment1-summary{suffix}.json', report)
    row_fields = ('variant', 'case_id', 'period_ms', 'workers', 'repeat', 'row_count',
                  'sample_count', 'zero_wu_lat_excluded', 'zero_wu_lat_fraction',
                  'p50_us', 'p99_us', 'max_us', 'status', 'boot_id', 'scheduler_settings_sha256', 'path')
    csv_rows = []
    for row in report['rows']:
        record = {key: row.get(key) for key in row_fields if key not in ('case_id', 'period_ms', 'workers')}
        record.update(case_id=row['case']['id'], period_ms=row['case']['period_us'] // 1000,
                      workers=row['case']['workers'])
        csv_rows.append(record)
    _write_csv(root / f'experiment1-runs{suffix}.csv', csv_rows, row_fields)
    group_fields = ['variant', 'case_id', 'period_ms', 'workers', 'repeats', 'expected_repeats',
                    'repeats_with_samples', 'row_count_total', 'sample_count_total', 'zero_wu_lat_excluded_total']
    group_fields += [f'{metric}_{stat}_of_runs' for metric in ('p50_us', 'p99_us', 'max_us')
                     for stat in ('median', 'min', 'max')]
    csv_groups = []
    for group in report['groups']:
        record = {key: group[key] for key in group_fields[:10] if key not in ('case_id', 'period_ms', 'workers')}
        record.update(case_id=group['case']['id'], period_ms=group['case']['period_us'] // 1000,
                      workers=group['case']['workers'])
        for metric, values in group['metrics'].items():
            record.update({f'{metric}_{stat}_of_runs': value for stat, value in values.items()})
        csv_groups.append(record)
    _write_csv(root / f'experiment1-cases{suffix}.csv', csv_groups, group_fields)


def _planned_jobs(plan):
    from protocol import schedule_jobs

    check(plan.get('experiment') == 'experiment1', 'Expected an Experiment 1 plan')
    check(plan['cases'] and len({case['id'] for case in plan['cases']}) == len(plan['cases']),
          'Experiment 1 cases must be nonempty and distinct')
    for case in plan['cases']:
        validate_case(case)
    check(type(plan['repeats']) is int and plan['repeats'] > 0, 'Invalid repeat count')
    jobs = list(schedule_jobs(plan))
    performance = [job for job in jobs if job['kind'] == 'performance']
    check(performance, 'This plan has no untraced performance runs to analyze')
    return jobs, performance


def report_from_rows(plan, rows, *, missing_runs=None, invalid_runs=None):
    """Build an incremental report from already validated run metrics, without I/O.

    Completeness comes from the performance schedule, not the number of rows or
    a caller-supplied flag. Invalid and missing diagnostics never enter this
    report, whose completeness scope is exclusively untraced measurements.
    """
    jobs, performance = _planned_jobs(plan)
    expected = {job['path']: job for job in performance}
    indexed = {}
    for row in rows:
        relative = row.get('path')
        check(relative in expected, 'Unexpected or diagnostic path in Experiment 1 metrics')
        check(relative not in indexed, 'Duplicate Experiment 1 run path')
        job = expected[relative]
        check(row.get('experiment') == 'experiment1' and row.get('metric') == 'wu_lat',
              'Expected validated Experiment 1 wake-up metrics')
        check(row['variant'] == job['variant'] and row['repeat'] == job['repeat']
              and validate_case(row['case']) == validate_case(job['case']),
              'Wake-up metrics differ from the planned run')
        indexed[relative] = row
    invalid = []
    invalid_paths = set()
    for problem in invalid_runs or ():
        relative = problem.get('path')
        check(relative in expected and relative not in indexed and relative not in invalid_paths,
              'Invalid-run report has an unexpected, duplicate, or already analyzed path')
        invalid_paths.add(relative)
        invalid.append(dict(problem, error=str(problem.get('error', 'Invalid run'))))
    absent = set(expected) - set(indexed) - invalid_paths
    supplied_missing = list(missing_runs or ())
    check(len(supplied_missing) == len(set(supplied_missing)) and set(supplied_missing) <= absent,
          'Missing-run report has an unexpected, duplicate, or already accounted path')
    missing = [relative for relative in expected if relative in absent]
    ordered = [indexed[relative] for relative in expected if relative in indexed]
    settings_by_kernel, signatures = _settings_by_kernel(ordered)
    return dict(experiment='experiment1', metric='wu_lat', units='microseconds',
                complete=not missing and not invalid,
                completeness_scope='planned untraced performance runs only',
                expected_runs=len(performance), analyzed_runs=len(ordered),
                missing_runs=missing, invalid_runs=invalid,
                excluded_diagnostic_jobs=sum(job['kind'] == 'diagnostic' for job in jobs),
                repeats=plan['repeats'], harness_sha256=plan['harness_sha256'],
                scheduler_settings_by_kernel=settings_by_kernel,
                scheduler_signatures_by_kernel=signatures,
                identity=plan['identity'], metric_notes=METRIC_NOTES,
                rows=ordered, groups=summarize_runs(ordered, expected_repeats=plan['repeats']))


def analyze_dataset(root, allow_partial=False, write=True):
    """Analyze only published untraced runs with the dataset's frozen harness."""
    from protocol import identity, verify_planned_copy

    root = Path(root)
    plan = read(root / 'plan.json')
    jobs, performance = _planned_jobs(plan)
    check(plan['harness_sha256'] == _harness_hash(), 'Analysis source differs; use the dataset frozen harness')
    published = read(root / 'completed.json')
    check(set(published) <= {job['path'] for job in jobs}, 'Unexpected published run')
    rows, missing, invalid = [], [], []
    for job in performance:
        relative = job['path']
        if relative not in published:
            missing.append(relative)
            continue
        directory = root / relative
        try:
            check(digest(directory / 'complete.json') == published[relative], 'Published completion checksum differs')
            check(read(directory / 'state.json')['status'] == 'complete', 'Worker did not finish successfully')
            validated = verify_planned_copy(directory, plan, job['variant'], job['repeat'], job['case'])
            check(identity(read(directory / 'context.json')) == plan['identity'], 'Run identity differs from plan')
            _validate_environment(directory / 'warmup')
            row = _wakeup_metrics(directory / 'measured', validated)
            check(row['case']['id'] == job['case']['id'] and row['repeat'] == job['repeat'], 'Run differs from schedule')
            rows.append(dict(row, path=relative))
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            invalid.append(dict(path=relative, error=str(error)))
    report = report_from_rows(plan, rows, missing_runs=missing, invalid_runs=invalid)
    check(report['complete'] or allow_partial,
          f'Experiment 1 incomplete: {len(missing)} missing, {len(invalid)} invalid runs; use allow_partial to inspect')
    if write:
        write_report(root, report)
    return report
