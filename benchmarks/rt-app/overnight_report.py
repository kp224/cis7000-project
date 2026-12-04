#!/usr/bin/env python3
"""CSV summaries and PNG figures for an overnight dataset (reads progress.json metrics)."""
import argparse
import csv
import json
from pathlib import Path
import statistics
import sys

sys.dont_write_bytecode = True
COLORS = {'cfs': '#257de0', 'eevdf': '#f47230'}
RUN_FIELDS = ('experiment', 'series', 'variant', 'condition', 'slice_ns', 'task_slice_ns', 'workers', 'period_ms',
              'work_us', 'repeat', 'start_lat_p50_us', 'start_lat_p99_us', 'start_lat_max_us', 'start_lat_count',
              'p50_us', 'p99_us', 'max_us', 'sample_count', 'row_count', 'zero_wu_lat_excluded',
              'run_p50_us', 'run_min_us', 'task_slice_readback_ns', 'completion_p99_us',
              'missed_fraction', 'duration_s', 'attempts', 'path')
KEY = ('series', 'variant', 'condition', 'slice_ns', 'task_slice_ns', 'workers', 'period_ms', 'work_us')
METRICS = ('start_lat_p50_us', 'start_lat_p99_us', 'start_lat_max_us', 'p50_us', 'p99_us', 'max_us', 'run_p50_us')
EXPERIMENTS = ('exp1', 'exp2', 'exp3', 'mech', 'rq2', 'abl', 'rq2f', 'hrslice', 'tsabl')
LABELS = {'start_lat_p50_us': 'p50 start lateness', 'start_lat_p99_us': 'p99 start lateness',
          'p50_us': 'p50 wu_lat (zeros dropped)', 'p99_us': 'p99 wu_lat (zeros dropped)'}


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
        for metric in METRICS:
            values = [r[metric] for r in selected if r.get(metric) is not None]
            if not values:
                continue
            record.update({f'{metric}_median': statistics.median(values), f'{metric}_min': min(values),
                           f'{metric}_max': max(values)})
        result.append(record)
    return result


CASE_FIELDS = (*KEY, 'repeats', 'repeat_ids', *[f'{m}_{s}' for m in METRICS for s in ('median', 'min', 'max')])


def series(summary, x, **match):
    points = sorted((r for r in summary if all(r.get(k) == v for k, v in match.items())), key=lambda r: r[x])
    return points


def draw(ax, points, x, metric, label, color, style='-'):
    points = [p for p in points if p.get(f'{metric}_median') is not None]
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
        has_start = any(r.get('start_lat_p99_us_median') is not None for r in exp1)
        rows = ('start_lat_p50_us', 'start_lat_p99_us', 'p99_us') if has_start else ('p50_us', 'p99_us')
        fig, axes = plt.subplots(len(rows), len(hogs), figsize=(4.2 * len(hogs), 3.5 * len(rows)), squeeze=False)
        for row, metric in enumerate(rows):
            for col, workers in enumerate(hogs):
                ax = axes[row][col]
                for variant in ('cfs', 'eevdf'):
                    pts = series(exp1, 'period_ms', variant=variant, workers=workers)
                    reps = '/'.join(sorted({str(p['repeats']) for p in pts}))
                    draw(ax, pts, 'period_ms', metric, f'{variant.upper()} (n={reps})', COLORS[variant])
                ax.set_xscale('log')
                ax.set_xticks([2, 5, 10, 25, 50, 100])
                ax.set_xticklabels(['2', '5', '10', '25', '50', '100'])
                ax.set_title(f'{workers} hogs — {LABELS[metric]}', fontsize=9)
                ax.set_xlabel('period (ms)')
                ax.set_ylabel('µs')
                ax.grid(alpha=0.3)
                ax.legend(fontsize=8)
        kernels = ', '.join(sorted({str(r.get('series') or '6.6') for r in exp1}))
        fig.suptitle(f'Exp 1: wake-up latency vs period, Linux {kernels}, 1 ms work\n{note}', fontsize=10)
        fig.tight_layout()
        fig.savefig(root / 'exp1-wu_lat-vs-period.png', dpi=150)
        plt.close(fig)
    exp2 = by_exp.get('exp2', [])
    if exp2:
        hogs = sorted({r['workers'] for r in exp2})
        periods = sorted({r['period_ms'] for r in exp2})
        has_start = any(r.get('start_lat_p99_us_median') is not None for r in exp2)
        rows = ('start_lat_p50_us', 'start_lat_p99_us') if has_start else ('p99_us',)
        fig, axes = plt.subplots(len(rows), len(hogs), figsize=(5 * len(hogs), 4.2 * len(rows)), squeeze=False)
        shades = {750000: '#fdae6b', 1500000: '#e6550d', 3000000: '#a63603'}
        for row, metric in enumerate(rows):
            for col, workers in enumerate(hogs):
                ax = axes[row][col]
                for slice_ns in sorted({r['slice_ns'] for r in exp2}):
                    pts = series(exp2, 'period_ms', slice_ns=slice_ns, workers=workers)
                    reps = '/'.join(sorted({str(p['repeats']) for p in pts}))
                    draw(ax, pts, 'period_ms', metric, f'EEVDF slice {slice_ns / 1e6:g} ms (n={reps})',
                         shades.get(slice_ns, '#7f2704'))
                for variant, style in (('eevdf', '--'), ('cfs', ':')):
                    ref = [p for p in series(exp1, 'period_ms', variant=variant, workers=workers)
                           if p['period_ms'] in periods]
                    draw(ax, ref, 'period_ms', metric, f'{variant.upper()} default (Exp 1)', COLORS[variant], style)
                ax.set_title(f'{workers} hogs — {LABELS.get(metric, metric)}', fontsize=9)
                ax.set_xlabel('period (ms)')
                ax.set_ylabel('µs')
                ax.grid(alpha=0.3)
                ax.legend(fontsize=8)
        fig.suptitle(f'Exp 2: global EEVDF base slice (no HRTICK), Linux 6.6, 1 ms work\n{note}', fontsize=10)
        fig.tight_layout()
        fig.savefig(root / 'exp2-p99-vs-period-by-slice.png', dpi=150)
        plt.close(fig)
    exp3 = by_exp.get('exp3', [])
    if exp3:
        hogs = sorted({r['workers'] for r in exp3})
        fig, axes = plt.subplots(1, len(hogs), figsize=(5 * len(hogs), 4.2), squeeze=False)
        for col, workers in enumerate(hogs):
            ax = axes[0][col]
            metric = 'start_lat_p99_us' if any(r.get('start_lat_p99_us_median') is not None for r in exp3) else 'p99_us'
            for variant in ('cfs', 'eevdf'):
                draw(ax, series(exp3, 'work_us', variant=variant, workers=workers), 'work_us', metric,
                     variant.upper(), COLORS[variant])
            ax.set_title(f'{workers} hogs — {LABELS[metric]}, period 50 ms', fontsize=9)
            ax.set_xlabel('burst (work per period, µs)')
            ax.set_ylabel('µs')
            ax.grid(alpha=0.3)
            ax.legend(fontsize=8)
        fig.suptitle(f'Exp 3: burst size\n{note}', fontsize=10)
        fig.tight_layout()
        fig.savefig(root / 'exp3-p99-vs-burst.png', dpi=150)
        plt.close(fig)
    for experiment, title, order in (
            ('mech', 'Mechanism tests (Linux 6.6): scheduler feature toggles and EEVDF slice + HRTICK',
             ('cfs base', 'cfs NO_WAKEUP_PREEMPTION', 'cfs NO_GENTLE_FAIR_SLEEPERS', 'eevdf base',
              'eevdf slice3ms-HRTICK', 'eevdf slice750us-HRTICK')),
            ('rq2', 'RQ2 pilot (Linux 6.12): per-task slice for the periodic thread on EEVDF',
             ('cfs base', 'eevdf default', 'eevdf task-slice-1000us', 'eevdf task-slice-500us',
              'eevdf task-slice-100us')),
            ('abl', 'EEVDF feature ablation (Linux 6.6, 3 ms slice, no HRTICK)',
             ('eevdf base', 'eevdf NO_RUN_TO_PARITY', 'eevdf NO_PLACE_LAG', 'eevdf NO_RUN_TO_PARITY-NO_PLACE_LAG')),
            ('rq2f', 'RQ2 follow-up (Linux 6.12 EEVDF): per-task slice with HRTICK or without RUN_TO_PARITY',
             ('eevdf default', 'eevdf default-HRTICK', 'eevdf task-slice-100us', 'eevdf task-slice-100us-HRTICK',
              'eevdf task-slice-100us-NO_RUN_TO_PARITY')),
            ('hrslice', 'EEVDF global slice with HRTICK (Linux 6.6)',
             ('eevdf base', 'eevdf slice-3000us-HRTICK', 'eevdf slice-1500us-HRTICK', 'eevdf slice-750us-HRTICK',
              'eevdf slice-375us-HRTICK')),
            ('tsabl', '100 us task slice with one 6.12 feature off (Linux 6.12 EEVDF)',
             ('eevdf task-slice-100us', 'eevdf task-slice-100us-NO_DELAY_DEQUEUE',
              'eevdf task-slice-100us-NO_PLACE_LAG', 'eevdf task-slice-100us-NO_PREEMPT_SHORT'))):
        rows = by_exp.get(experiment, [])
        if rows:
            condition_figure(plt, root / f'{experiment}-start-lateness.png', rows, title, order, note)


SHORT = {'base': 'base', 'default': 'default', 'NO_WAKEUP_PREEMPTION': 'no wakeup\npreemption',
         'NO_GENTLE_FAIR_SLEEPERS': 'no gentle\nsleepers', 'slice3ms-HRTICK': '3 ms\n+ HRTICK',
         'slice750us-HRTICK': '0.75 ms\n+ HRTICK', 'task-slice-1000us': 'task slice\n1 ms',
         'task-slice-500us': 'task slice\n0.5 ms', 'task-slice-100us': 'task slice\n0.1 ms',
         'NO_RUN_TO_PARITY': 'no run\nto parity', 'NO_PLACE_LAG': 'no place\nlag',
         'NO_RUN_TO_PARITY-NO_PLACE_LAG': 'neither', 'default-HRTICK': 'default\n+ HRTICK',
         'task-slice-100us-HRTICK': 'task 0.1 ms\n+ HRTICK', 'task-slice-100us-NO_RUN_TO_PARITY': 'task 0.1 ms\nno parity',
         'slice-3000us-HRTICK': '3 ms\n+ HRTICK', 'slice-1500us-HRTICK': '1.5 ms\n+ HRTICK',
         'slice-750us-HRTICK': '0.75 ms\n+ HRTICK', 'slice-375us-HRTICK': '0.375 ms\n+ HRTICK',
         'task-slice-100us-NO_DELAY_DEQUEUE': 'task 0.1 ms\nno delay deq.',
         'task-slice-100us-NO_PLACE_LAG': 'task 0.1 ms\nno place lag',
         'task-slice-100us-NO_PREEMPT_SHORT': 'task 0.1 ms\nno preempt short'}


def short_label(label):
    variant, condition = label.split(' ', 1)
    return f"{variant.upper()}\n{SHORT.get(condition, condition)}"


def condition_figure(plt, path, rows, title, order, note):
    """One panel per case and metric; one bar per kernel+condition (median, whisker min–max)."""
    cases = sorted({(r['workers'], r['period_ms'], r['work_us']) for r in rows}, key=lambda c: (c[1], c[0]))
    metrics = ('start_lat_p50_us', 'start_lat_p99_us')
    fig, axes = plt.subplots(len(metrics), len(cases), figsize=(4.4 * len(cases), 7.6), squeeze=False)
    for col, (workers, period, work) in enumerate(cases):
        selected = {f"{r['variant']} {r['condition']}": r for r in rows
                    if (r['workers'], r['period_ms'], r['work_us']) == (workers, period, work)}
        labels = [label for label in order if label in selected]
        for row, metric in enumerate(metrics):
            ax = axes[row][col]
            for i, label in enumerate(labels):
                r = selected[label]
                mid, lo, hi = (r.get(f'{metric}_{k}') for k in ('median', 'min', 'max'))
                if mid is None:
                    continue
                ax.bar(i, mid, width=0.7, color=COLORS[r['variant']], edgecolor='white', linewidth=2)
                ax.errorbar(i, mid, yerr=[[mid - lo], [hi - mid]], fmt='none', ecolor='#333333', capsize=3, lw=1)
                ax.text(i, hi * 1.25, f'{mid / 1000:.2f} ms' if mid >= 1000 else f'{mid:g} µs',
                        ha='center', va='bottom', fontsize=7)
            ax.set_yscale('log')
            ax.set_ylim(1, 2e5)
            ax.set_xticks(range(len(labels)))
            ax.set_xticklabels([short_label(label) for label in labels], fontsize=7)
            ax.set_title(f'{workers} hogs, {period} ms period, {work / 1000:g} ms burst — {LABELS[metric]}', fontsize=8)
            ax.set_ylabel('µs (log)')
            ax.grid(axis='y', alpha=0.3)
    from matplotlib.patches import Patch
    fig.legend(handles=[Patch(color=COLORS['cfs'], label='CFS'), Patch(color=COLORS['eevdf'], label='EEVDF')],
               loc='upper right', fontsize=8)
    fig.suptitle(f'{title}\nbar: median of per-run values; whisker: min–max across repeats; log y', fontsize=10)
    fig.tight_layout(rect=(0, 0, 1, 0.95))
    fig.savefig(path, dpi=150)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--no-figures', action='store_true')
    args = parser.parse_args()
    rows = load(args.root)
    write_report(args.root, rows, figures=not args.no_figures)
    print(f'Report: {len(rows)} runs')


def write_report(out, rows, figures=True):
    out.mkdir(parents=True, exist_ok=True)
    by_exp = {}
    for experiment in EXPERIMENTS:
        selected = sorted((r for r in rows if r['experiment'] == experiment),
                          key=lambda r: tuple(str(r.get(k)) for k in (*KEY, 'repeat')))
        if not selected:
            continue
        write_csv(out / f'{experiment}-runs.csv', selected, RUN_FIELDS)
        summary = summarize(selected)
        write_csv(out / f'{experiment}-cases.csv', summary, CASE_FIELDS)
        by_exp[experiment] = summary
    if figures:
        globals()['figures'](out, by_exp)


if __name__ == '__main__':
    main()
