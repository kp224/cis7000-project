#!/usr/bin/env python3
"""CSV summaries and PNG figures for an overnight dataset (reads progress.json metrics)."""
import argparse
import csv
import json
from pathlib import Path
import statistics
import sys

sys.dont_write_bytecode = True
COLORS = {'cfs': '#1f77b4', 'eevdf': '#d95f02'}
RUN_FIELDS = ('experiment', 'variant', 'slice_ns', 'workers', 'period_ms', 'work_us', 'repeat', 'p50_us', 'p99_us',
              'max_us', 'sample_count', 'row_count', 'zero_wu_lat_excluded', 'completion_p99_us',
              'missed_fraction', 'duration_s', 'attempts', 'path')
KEY = ('variant', 'slice_ns', 'workers', 'period_ms', 'work_us')


def load(root):
    progress = json.loads((root / 'progress.json').read_text())
    rows = [dict(record, path=path) for path, record in progress['jobs'].items()
            if record.get('status') == 'done' and record.get('p99_us') is not None]
    return rows


def write_csv(path, rows, fields):
    temporary = path.with_suffix('.tmp')
    with temporary.open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(path)


def summarize(rows):
    groups = {}
    for row in rows:
        groups.setdefault(tuple(row.get(k) for k in KEY), []).append(row)
    result = []
    for key, selected in sorted(groups.items(), key=lambda item: tuple(str(v) for v in item[0])):
        record = dict(zip(KEY, key), repeats=len(selected),
                      repeat_ids=' '.join(str(r['repeat']) for r in sorted(selected, key=lambda r: r['repeat'])))
        for metric in ('p50_us', 'p99_us', 'max_us'):
            values = [r[metric] for r in selected]
            record.update({f'{metric}_median': statistics.median(values), f'{metric}_min': min(values),
                           f'{metric}_max': max(values)})
        result.append(record)
    return result


CASE_FIELDS = (*KEY, 'repeats', 'repeat_ids', *[f'{m}_{s}' for m in ('p50_us', 'p99_us', 'max_us')
                                                 for s in ('median', 'min', 'max')])


def series(summary, x, **match):
    points = sorted((r for r in summary if all(r.get(k) == v for k, v in match.items())), key=lambda r: r[x])
    return points


def draw(ax, points, x, metric, label, color, style='-'):
    if not points:
        return
    xs = [p[x] for p in points]
    ax.plot(xs, [p[f'{metric}_median'] for p in points], style, marker='o', ms=3.5, color=color, label=label, lw=1.6)
    ax.fill_between(xs, [p[f'{metric}_min'] for p in points], [p[f'{metric}_max'] for p in points],
                    color=color, alpha=0.18, lw=0)
    ax.set_yscale('log')


def figures(root, by_exp):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    note = 'line: median of per-run values; band: min–max across repeats; log y'
    exp1 = by_exp.get('exp1', [])
    if exp1:
        hogs = sorted({r['workers'] for r in exp1})
        fig, axes = plt.subplots(2, len(hogs), figsize=(4.2 * len(hogs), 7), squeeze=False)
        for row, metric in enumerate(('p50_us', 'p99_us')):
            for col, workers in enumerate(hogs):
                ax = axes[row][col]
                for variant in ('cfs', 'eevdf'):
                    pts = series(exp1, 'period_ms', variant=variant, workers=workers)
                    reps = '/'.join(sorted({str(p['repeats']) for p in pts}))
                    draw(ax, pts, 'period_ms', metric, f'{variant.upper()} (n={reps})', COLORS[variant])
                ax.set_xscale('log')
                ax.set_xticks([2, 5, 10, 25, 50, 100])
                ax.set_xticklabels(['2', '5', '10', '25', '50', '100'])
                ax.set_title(f'{workers} hogs — {metric[:3]} wu_lat')
                ax.set_xlabel('period (ms)')
                ax.set_ylabel('wu_lat (µs)')
                ax.grid(alpha=0.3)
                ax.legend(fontsize=8)
        fig.suptitle(f'Exp 1: wake-up latency vs period, Linux 6.6, 1 ms work\n{note}', fontsize=10)
        fig.tight_layout()
        fig.savefig(root / 'exp1-wu_lat-vs-period.png', dpi=150)
        plt.close(fig)
    exp2 = by_exp.get('exp2', [])
    if exp2:
        hogs = sorted({r['workers'] for r in exp2})
        periods = sorted({r['period_ms'] for r in exp2})
        fig, axes = plt.subplots(1, len(hogs), figsize=(5 * len(hogs), 4.2), squeeze=False)
        shades = {750000: '#fdae6b', 1500000: '#e6550d'}
        for col, workers in enumerate(hogs):
            ax = axes[0][col]
            for slice_ns in sorted({r['slice_ns'] for r in exp2}):
                draw(ax, series(exp2, 'period_ms', slice_ns=slice_ns, workers=workers), 'period_ms', 'p99_us',
                     f'EEVDF slice {slice_ns / 1e6:g} ms', shades.get(slice_ns, '#a63603'))
            for variant, style in (('eevdf', '--'), ('cfs', ':')):
                ref = [p for p in series(exp1, 'period_ms', variant=variant, workers=workers) if p['period_ms'] in periods]
                draw(ax, ref, 'period_ms', 'p99_us', f'{variant.upper()} default (Exp 1)', COLORS[variant], style)
            ax.set_title(f'{workers} hogs — p99 wu_lat')
            ax.set_xlabel('period (ms)')
            ax.set_ylabel('p99 wu_lat (µs)')
            ax.grid(alpha=0.3)
            ax.legend(fontsize=8)
        fig.suptitle(f'Exp 2: shorter global EEVDF base slice\n{note}', fontsize=10)
        fig.tight_layout()
        fig.savefig(root / 'exp2-p99-vs-period-by-slice.png', dpi=150)
        plt.close(fig)
    exp3 = by_exp.get('exp3', [])
    if exp3:
        hogs = sorted({r['workers'] for r in exp3})
        fig, axes = plt.subplots(1, len(hogs), figsize=(5 * len(hogs), 4.2), squeeze=False)
        for col, workers in enumerate(hogs):
            ax = axes[0][col]
            for variant in ('cfs', 'eevdf'):
                draw(ax, series(exp3, 'work_us', variant=variant, workers=workers), 'work_us', 'p99_us',
                     variant.upper(), COLORS[variant])
            ax.set_title(f'{workers} hogs — p99 wu_lat, period 50 ms')
            ax.set_xlabel('burst (work per period, µs)')
            ax.set_ylabel('p99 wu_lat (µs)')
            ax.grid(alpha=0.3)
            ax.legend(fontsize=8)
        fig.suptitle(f'Exp 3: burst size\n{note}', fontsize=10)
        fig.tight_layout()
        fig.savefig(root / 'exp3-p99-vs-burst.png', dpi=150)
        plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--no-figures', action='store_true')
    args = parser.parse_args()
    rows = load(args.root)
    by_exp = {}
    for experiment in ('exp1', 'exp2', 'exp3'):
        selected = sorted((r for r in rows if r['experiment'] == experiment),
                          key=lambda r: tuple(str(r.get(k)) for k in (*KEY, 'repeat')))
        write_csv(args.root / f'{experiment}-runs.csv', selected, RUN_FIELDS)
        summary = summarize(selected)
        write_csv(args.root / f'{experiment}-cases.csv', summary, CASE_FIELDS)
        by_exp[experiment] = summary
    if not args.no_figures:
        figures(args.root, by_exp)
    print(f'Report: {len(rows)} runs')


if __name__ == '__main__':
    main()
