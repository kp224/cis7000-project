#!/usr/bin/env python3
"""Add start lateness (every job kept) to finished datasets, offline.

overnight dataset: writes <root>/reanalysis-start-lateness/ with the same CSVs
and figures as overnight_report.py plus start-lateness columns.
ablation dataset (results.json): writes ablation-start-lateness-{runs,cases}.csv.
"""
import argparse
import json
from pathlib import Path
import statistics
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from experiment1_spec import start_lateness
from sweep import FIELDS
import overnight_report


def stage_lateness(stage):
    meta = json.loads((stage / 'metadata.json').read_text())
    with (stage / 'rt-app-periodic-0.log').open() as stream:
        stream.readline()
        rows = [dict(zip(FIELDS, map(int, line.split()))) for line in stream if line.strip()]
    applied = (meta.get('task_slice') or {}).get('applied_monotonic_us')
    return start_lateness(rows, meta['case']['period_us'], applied)


def overnight(root):
    rows = overnight_report.load(root)
    for row in rows:
        row.update(stage_lateness(root / row['path'] / 'measured'))
    overnight_report.write_report(root / 'reanalysis-start-lateness', rows)
    return len(rows)


def ablation(root):
    runs = [r for r in json.loads((root / 'results.json').read_text()) if not r.get('failed')]
    for run in runs:
        run.update(stage_lateness(root / run['path'] / 'measured'))
        run.pop('features', None)
    fields = ('condition', 'case', 'repeat', 'start_lat_p50_us', 'start_lat_p99_us', 'start_lat_max_us',
              'start_lat_count', 'p50_us', 'p99_us', 'max_us', 'samples', 'zero_excluded', 'run_p50_us', 'path')
    overnight_report.write_csv(root / 'ablation-start-lateness-runs.csv', runs, fields)
    groups = {}
    for run in runs:
        groups.setdefault((run['case'], run['condition']), []).append(run)
    summary = []
    for (case, condition), selected in sorted(groups.items()):
        record = dict(case=case, condition=condition, repeats=len(selected))
        for metric in ('start_lat_p50_us', 'start_lat_p99_us', 'p50_us', 'p99_us', 'zero_excluded'):
            values = [r[metric] for r in selected if r.get(metric) is not None]
            record.update({f'{metric}_median': statistics.median(values), f'{metric}_min': min(values),
                           f'{metric}_max': max(values)} if values else {})
        summary.append(record)
    overnight_report.write_csv(root / 'ablation-start-lateness-cases.csv', summary, list(summary[0]))
    return len(runs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    args = parser.parse_args()
    count = ablation(args.root) if (args.root / 'results.json').exists() else overnight(args.root)
    print(f'Re-analysed {count} runs in {args.root}')


if __name__ == '__main__':
    main()
