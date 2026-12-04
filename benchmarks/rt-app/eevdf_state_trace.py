#!/usr/bin/env python3
"""Record EEVDF's own numbers on CPU 2 (Linux 6.6 or 6.12) while one rt-app case runs.

This is for understanding the mechanism, not a latency measurement: reading
/sys/kernel/debug/sched/debug briefly takes CPU 2's runqueue lock.

  run NAME [--condition L ...] [--case ID ...] [--runs N]
                             on the node, as the CloudLab user (6.6 or 6.12 EEVDF kernel);
                             output NAME/<condition>/<case>/run-<k>
  sample FOLDER              root helper started by `run` through sudo
  analyze DIR                anywhere: writes snapshots.csv, events.csv, wakeups.csv

What is recorded per run folder:
  snapshots.txt     CPU 2's section of sched/debug, read in a loop; each copy starts
                    with "@@ <monotonic ns before read> <monotonic ns after read>"
  sched-events.txt  ftrace sched_switch/sched_wakeup on CPU 2 (clock: mono)
  rt-app-*.log      rt-app's own per-job log (start/end in monotonic µs)
  run.json          per-task slice evidence (6.12 task-slice conditions); jobs released
                    before the slice was applied are left out of the analysis

Caveat: the kernel only updates the running task's vruntime (and so V) at a tick
or a scheduling event, so the printed numbers are the kernel's last-updated view.
"""
import argparse
import csv
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import time

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
from artifacts import require, save  # noqa: E402

DEBUG = Path('/sys/kernel/debug/sched/debug')
TRACEFS = Path('/sys/kernel/tracing')
CPU = 2
DEFAULT_CASES = ('work-1000_period-10000_workers-4', 'work-1000_period-10000_workers-8')
# condition label -> (6.6 base_slice_ns or None for the default, feature toggles, per-task slice ns)
CONDITIONS = {
    '6.6': {'base': (None, (), None), 'slice-750us-HRTICK': (750000, ('HRTICK',), None),
            'NO_PLACE_LAG': (None, ('NO_PLACE_LAG',), None)},
    '6.12': {'default': (None, (), None), 'task-slice-100us': (None, (), 100000),
             'task-slice-100us-NO_DELAY_DEQUEUE': (None, ('NO_DELAY_DEQUEUE',), 100000)}}
DEFAULT_FEATURES = {'6.6': ('RUN_TO_PARITY', 'PLACE_LAG', 'WAKEUP_PREEMPTION', 'NO_HRTICK'),
                    '6.12': ('RUN_TO_PARITY', 'PLACE_LAG', 'WAKEUP_PREEMPTION', 'NO_HRTICK', 'DELAY_DEQUEUE',
                             'PREEMPT_SHORT')}
RT_APP_FIELDS = 'idx perf run period start end rel_st slack c_duration c_period wu_lat'.split()


# ---------------------------------------------------------------- node: run

def run(args):
    import node_sweep
    import overnight
    from experiment1_spec import all_cases
    from kernel_series import kernel_release
    from process_utils import threads
    from run_sweep_case import benchmark_lock, context
    from sweep import make_config, timeout_seconds
    from task_slice import apply_after_start
    node_sweep.check_platform()
    series = next((s for s in CONDITIONS if os.uname().release == kernel_release(s, 'eevdf')), None)
    require(series is not None, 'Boot the 6.6 or 6.12 EEVDF test kernel first')
    conditions = args.condition or [next(iter(CONDITIONS[series]))]
    require(all(c in CONDITIONS[series] for c in conditions), f'Conditions for {series}: {sorted(CONDITIONS[series])}')
    known = {c['id']: c for c in all_cases()}
    require(all(c in known for c in args.case), 'Unknown case')
    output = node_sweep.output_path(args.name)
    require(not output.exists(), 'Output already exists')
    with node_sweep.controller_lock(), benchmark_lock():
        os.sched_setaffinity(0, {0, CPU})
        ctx = context()
        os.sched_setaffinity(0, {0})
        slice_ns = overnight.read_slice()
        baseline = overnight.features()
        if series == '6.6':
            require(slice_ns == overnight.DEFAULT_SLICE, f'base_slice_ns is {slice_ns}, expected the default')
        for name in DEFAULT_FEATURES[series]:
            require(name in baseline, f'Expected default feature {name}')
        frequency = overnight.pin_frequency()
        output.mkdir(parents=True)
        meta = dict(kernel=os.uname().release, series=series, commit=overnight.git_head(), base_slice_ns=slice_ns,
                    features=sorted(baseline), frequency=frequency, calibration=args.calibration,
                    seconds=args.seconds, interval_s=args.interval, cases=args.case, conditions=conditions,
                    runs=args.runs, context=ctx, started_unix=time.time())
        save(output / 'meta.json', meta)
        try:
            for label in conditions:
                global_slice, toggles, task_slice_ns = CONDITIONS[series][label]
                if global_slice is not None:
                    overnight.set_slice(global_slice)
                applied = overnight.apply_features(baseline, list(toggles))
                for run_index in range(1, args.runs + 1):
                    for case_id in args.case:
                        folder = output / label / case_id / f'run-{run_index}'
                        folder.mkdir(parents=True)
                        info = dict(condition=label, case=case_id, run=run_index, features=applied,
                                    base_slice_ns=overnight.read_slice(), task_slice_ns=task_slice_ns)
                        one_run(args, known[case_id], folder, info, make_config, timeout_seconds, threads,
                                apply_after_start)
                        print(f'{label}/{case_id}/run-{run_index}: done', flush=True)
                overnight.apply_features(baseline, [])
                if series == '6.6':
                    overnight.set_slice(overnight.DEFAULT_SLICE)
        finally:
            try:
                overnight.apply_features(baseline, [])
                if series == '6.6':
                    overnight.set_slice(overnight.DEFAULT_SLICE)
            finally:
                for path, value in ((overnight.CPUFREQ / 'scaling_governor', 'schedutil'), (overnight.NO_TURBO, '0')):
                    subprocess.run(['sudo', '-n', 'tee', str(path)], input=value + '\n', text=True,
                                   stdout=subprocess.DEVNULL, check=False, timeout=10)
                meta['finished_unix'] = time.time()
                save(output / 'meta.json', meta)
    print(output)


def one_run(args, case, folder, info, make_config, timeout_seconds, threads, apply_after_start):
    config = make_config(case, args.calibration, min_seconds=args.seconds, min_jobs=1,
                         experiment='experiment1', coverage_factor=4)
    save(folder / 'workload.json', config)
    sampler = subprocess.Popen(
        ['sudo', '-n', 'taskset', '-c', '0', '/usr/bin/python3', '-I', '-B', str(Path(__file__)),
         'sample', str(folder), '--uid', str(os.getuid()), '--gid', str(os.getgid()),
         '--interval', str(args.interval), '--max-seconds', str(args.seconds + 120)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    require(sampler.stdout.readline().strip() == 'ready', 'Sampler did not start')
    with (folder / 'console.log').open('w') as log:
        rt_app = subprocess.Popen(['taskset', '-c', f'0,{CPU}', str(ROOT / 'work/build-rt-app/src/rt-app'),
                                   'workload.json'], cwd=folder, stdout=log, stderr=subprocess.STDOUT,
                                  start_new_session=True)
        try:
            if info['task_slice_ns'] is not None:
                found = threads(rt_app.pid, case['workers'] + 1)
                periodic = [t['tid'] for t in found if t['name'] == 'periodic-0']
                info['task_slice'] = apply_after_start(rt_app.pid, periodic[0], info['task_slice_ns'])
            code = rt_app.wait(timeout=timeout_seconds(config) + 60)
        finally:
            if rt_app.poll() is None:
                rt_app.kill()
                rt_app.wait()
            save(folder / 'run.json', info)
    sampler.communicate('stop\n', timeout=300)
    require(code == 0, f'rt-app failed in {folder}')
    require(sampler.returncode == 0, f'Sampler failed in {folder}')


# ---------------------------------------------------------------- node: root sampler

def cpu_section(text, cpu=CPU):
    """The part of sched/debug from 'cpu#<cpu>' up to the next 'cpu#'."""
    start = re.search(rf'^cpu#{cpu}[,\n]', text, re.M)
    require(start is not None, f'cpu#{cpu} not found in sched/debug')
    end = re.compile(r'^cpu#\d+', re.M).search(text, start.end())
    return text[start.start():end.start() if end else len(text)]


def sample(args):
    folder = Path(args.folder)
    instance = TRACEFS / 'instances' / f'eevdf-state-{os.getpid()}'
    instance.mkdir()
    written = [folder / 'snapshots.txt', folder / 'sched-events.txt']
    try:
        (instance / 'trace_clock').write_text('mono')
        (instance / 'tracing_cpumask').write_text(f'{1 << CPU:x}')
        (instance / 'buffer_size_kb').write_text('65536')
        for event in ('sched_switch', 'sched_wakeup'):
            (instance / 'events/sched' / event / 'enable').write_text('1')
        (instance / 'tracing_on').write_text('1')
        limit = time.monotonic() + args.max_seconds
        count = 0
        with written[0].open('w') as out:
            print('ready', flush=True)
            while time.monotonic() < limit:
                if select.select([sys.stdin], [], [], 0)[0]:
                    break
                before = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
                text = DEBUG.read_text()
                after = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
                out.write(f'@@ {before} {after}\n{cpu_section(text)}')
                count += 1
                time.sleep(args.interval)
        (instance / 'tracing_on').write_text('0')
        written[1].write_text((instance / 'trace').read_text())
        require(count > 0, 'No snapshots taken')
    finally:
        for event in ('sched_switch', 'sched_wakeup'):
            try:
                (instance / 'events/sched' / event / 'enable').write_text('0')
            except OSError:
                pass
        instance.rmdir()
        for path in written:
            if path.exists():
                os.chown(path, args.uid, args.gid)


# ---------------------------------------------------------------- analysis

def ns(whole, frac):
    """sched/debug prints ns as '<ms>.<6 digits>'."""
    value = abs(int(whole)) * 1_000_000 + int(frac)
    return -value if whole.startswith('-') else value


# 6.12 prints 'S' (custom slice) or a space between deadline and slice; 6.6 prints nothing there.
TASK = re.compile(r'^(>R| \S)\s*(\S.*?)\s+(\d+)\s+(-?\d+)\.(\d{6})\s+([EN])\s+(-?\d+)\.(\d{6})\s+(S\s+)?'
                  r'(-?\d+)\.(\d{6})\s+(-?\d+)\.(\d{6})\s+(\d+)\s+(\d+)\s.*?(\s/\S*)?$')
CFS = re.compile(r'^cfs_rq\[\d+\]:(\S*)$')
FIELD = re.compile(r'^\s+\.(\w+)\s+:\s+(-?\d+)(?:\.(\d{6}))?$')


def parse_snapshot(block):
    """One CPU section -> dict(cfs_rq={path: fields}, tasks=[...])."""
    cfs, tasks, current, in_tasks = {}, [], None, False
    for line in block.splitlines():
        match = CFS.match(line)
        if match:
            current = cfs.setdefault(match.group(1) or '/', {})
            continue
        if line.startswith(('rt_rq[', 'dl_rq[')):
            current = None
        if line.startswith('runnable tasks:'):
            in_tasks, current = True, None
            continue
        if current is not None:
            field = FIELD.match(line)
            if field:
                whole, frac = field.group(2), field.group(3)
                current[field.group(1)] = ns(whole, frac) if frac is not None else int(whole)
        elif in_tasks:
            task = TASK.match(line)
            if task:
                g = task.groups()
                tasks.append(dict(state=g[0].strip(), running=g[0] == '>R', comm=g[1], pid=int(g[2]),
                                  vruntime=ns(g[3], g[4]), eligible=g[5] == 'E', deadline=ns(g[6], g[7]),
                                  custom_slice=g[8] is not None, slice=ns(g[9], g[10]),
                                  sum_exec=ns(g[11], g[12]), switches=int(g[13]), prio=int(g[14]),
                                  group=(g[15] or ' /').strip()))
    return dict(cfs_rq=cfs, tasks=tasks)


def read_snapshots(path):
    snapshots, header, lines = [], None, []
    for line in path.read_text().splitlines():
        if line.startswith('@@ '):
            if header:
                snapshots.append(dict(before=header[0], after=header[1], **parse_snapshot('\n'.join(lines))))
            header, lines = [int(x) for x in line.split()[1:]], []
        else:
            lines.append(line)
    if header:
        snapshots.append(dict(before=header[0], after=header[1], **parse_snapshot('\n'.join(lines))))
    return snapshots


EVENT = re.compile(r'^\s*(.+?)-(\d+)\s+\[(\d+)\]\s+\S+\s+(\d+)\.(\d+):\s+(sched_switch|sched_wakeup):\s+(.*)$')


def read_events(path):
    events = []
    for line in path.read_text().splitlines():
        match = EVENT.match(line)
        if not match:
            continue
        seconds, frac, kind, body = match.group(4), match.group(5), match.group(6), match.group(7)
        t_ns = int(seconds) * 1_000_000_000 + int(frac.ljust(9, '0')[:9])
        if kind == 'sched_switch':
            fields = dict(re.findall(r'(\w+)=(\S+)', body.replace(' ==> ', ' ')))
            prev = re.search(r'prev_comm=(.+?) prev_pid=', body).group(1)
            nxt = re.search(r'next_comm=(.+?) next_pid=', body).group(1)
            events.append(dict(t_ns=t_ns, event='switch', prev=prev, prev_state=fields.get('prev_state', ''),
                               next=nxt, woken=''))
        else:
            woken = re.search(r'comm=(.+?) pid=', body).group(1)
            events.append(dict(t_ns=t_ns, event='wakeup', prev='', prev_state='', next='', woken=woken))
    return events


def read_periodic(folder):
    log = next(folder.glob('rt-app-periodic*.log'))
    with log.open() as stream:
        require(stream.readline().lstrip('#').split() == RT_APP_FIELDS, f'{log}: unexpected header')
        return [dict(zip(RT_APP_FIELDS, map(int, line.split()))) for line in stream if line.strip()]


def is_rt_app(comm):
    return comm.startswith(('periodic-', 'background-'))


def analyze_case(folder):
    workload = json.loads((folder / 'workload.json').read_text())
    period_us = workload['tasks']['periodic']['phases']['work']['timer']['period']
    rows = read_periodic(folder)
    estimates = sorted(r['start'] + r['run'] + r['slack'] - (k + 1) * period_us for k, r in enumerate(rows))
    t_first_us = estimates[len(estimates) // 2]
    zero = t_first_us * 1000  # all times below: ms since the first release

    def ms(t_ns):
        return round((t_ns - zero) / 1e6, 4)

    snapshots = read_snapshots(folder / 'snapshots.txt')
    events = read_events(folder / 'sched-events.txt')
    snap_rows, by_time = [], []
    for snap in snapshots:
        ours = [t for t in snap['tasks'] if is_rt_app(t['comm'])]
        groups = {t['group'] for t in ours}
        if len(groups) != 1 or next(iter(groups)) not in snap['cfs_rq']:
            continue
        group = next(iter(groups))
        rq = snap['cfs_rq'][group]
        V = rq['avg_vruntime']
        # Entities queued on this cfs_rq that are not runnable tasks: on 6.12, sleeping tasks kept queued by
        # DELAY_DEQUEUE (a child group entity would also count; the rt-app group has none).
        runnable = sum(1 for t in snap['tasks'] if t['group'] == group and t['state'] in ('R', '>R'))
        entry = dict(t_ms=ms(snap['before']), read_ms=round((snap['after'] - snap['before']) / 1e6, 3), V=V,
                     nr_running=rq.get('nr_running'), queued_sleepers=(rq.get('nr_running') or 0) - runnable,
                     tasks={})
        for t in ours:
            entry['tasks'][t['comm']] = t
            snap_rows.append(dict(t_ms=entry['t_ms'], read_ms=entry['read_ms'], V_ms=round(V / 1e6, 6),
                                  nr_running=entry['nr_running'], queued_sleepers=entry['queued_sleepers'],
                                  task=t['comm'],
                                  state='running' if t['running'] else t['state'],
                                  lag_ms=round((V - t['vruntime']) / 1e6, 6),
                                  eligible=int(t['eligible']),
                                  deadline_minus_V_ms=round((t['deadline'] - V) / 1e6, 6),
                                  slice_ms=round(t['slice'] / 1e6, 3), vruntime_ms=round(t['vruntime'] / 1e6, 6),
                                  deadline_ms=round(t['deadline'] / 1e6, 6),
                                  sum_exec_ms=round(t['sum_exec'] / 1e6, 6)))
        by_time.append(entry)
    event_rows = [dict(t_ms=ms(e['t_ns']), **{k: v for k, v in e.items() if k != 't_ns'}) for e in events
                  if is_rt_app(e['prev']) or is_rt_app(e['next']) or is_rt_app(e['woken'])]

    wake_rows = []
    wakeups = [e for e in events if e['event'] == 'wakeup' and e['woken'].startswith('periodic-')]
    switches_in = [e for e in events if e['event'] == 'switch' and e['next'].startswith('periodic-')]
    run_info = json.loads((folder / 'run.json').read_text()) if (folder / 'run.json').exists() else {}
    applied_us = (run_info.get('task_slice') or {}).get('applied_monotonic_us')
    for k, r in enumerate(rows[1:], start=1):
        release, start = (t_first_us + k * period_us) * 1000, r['start'] * 1000
        if applied_us is not None and release < applied_us * 1000:
            continue
        wake = next((e['t_ns'] for e in wakeups if release - 500_000 <= e['t_ns'] <= start + 200_000), None)
        ran = next((e['t_ns'] for e in switches_in if e['t_ns'] >= (wake or release)), None)
        if wake is None or ran is None:
            continue
        waiting = [s for s in by_time if ms(wake) <= s['t_ms'] < ms(ran)
                   and 'periodic-0' in s['tasks'] and not s['tasks']['periodic-0']['running']]
        hogs_in_between = [e for e in events if e['event'] == 'switch' and wake <= e['t_ns'] < ran]
        row = dict(job=k, release_ms=ms(release), wakeup_ms=ms(wake), ran_ms=ms(ran),
                   lateness_ms=round((start - release) / 1e6, 4), wait_after_wakeup_ms=round((ran - wake) / 1e6, 4),
                   switches_while_waiting=len(hogs_in_between),
                   hogs_run_while_waiting=' '.join(e['next'] for e in hogs_in_between))
        before = [s for s in by_time if s['t_ms'] < ms(wake) and 'periodic-0' in s['tasks']]
        if before:
            b = before[-1]
            bp = b['tasks']['periodic-0']
            row.update(before_wakeup_snapshot_ms=b['t_ms'], before_wakeup_state=bp['state'],
                       before_wakeup_lag_ms=round((b['V'] - bp['vruntime']) / 1e6, 4),
                       before_wakeup_queued_sleepers=b['queued_sleepers'])
        if waiting:
            s = waiting[0]
            p = s['tasks']['periodic-0']
            curr = next((t for t in s['tasks'].values() if t['running']), None)
            hogs = [t for name, t in s['tasks'].items() if name != 'periodic-0' and t['state'] in ('R', '>R')]
            earlier = [t for t in hogs if t['eligible'] and t['deadline'] < p['deadline']]
            row.update(snapshot_ms=s['t_ms'], V_ms=round(s['V'] / 1e6, 6),
                       periodic_lag_ms=round((s['V'] - p['vruntime']) / 1e6, 4), periodic_eligible=int(p['eligible']),
                       periodic_deadline_minus_V_ms=round((p['deadline'] - s['V']) / 1e6, 4),
                       running=curr['comm'] if curr else '',
                       running_lag_ms=round((s['V'] - curr['vruntime']) / 1e6, 4) if curr else '',
                       running_deadline_minus_V_ms=round((curr['deadline'] - s['V']) / 1e6, 4) if curr else '',
                       running_eligible=int(curr['eligible']) if curr else '',
                       hogs_eligible_with_earlier_deadline=len(earlier),
                       hog_deadlines_minus_V_ms=' '.join(
                           f"{t['comm']}:{(t['deadline'] - s['V']) / 1e6:.3f}{'E' if t['eligible'] else 'N'}"
                           for t in sorted(hogs, key=lambda t: t['deadline'])))
        wake_rows.append(row)
    return snap_rows, event_rows, wake_rows


def write_csv(path, rows):
    fields = []
    for row in rows:
        fields += [k for k in row if k not in fields]
    with path.open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def run_summary(folder, wakes):
    """One line per run: how late the periodic thread started (all logged jobs after the slice applied)."""
    late = sorted(w['lateness_ms'] for w in wakes)
    pick = lambda q: late[min(len(late) - 1, int(q * len(late)))] if late else ''
    return dict(run=str(folder), jobs=len(late), late_over_1ms=sum(x > 1 for x in late),
                lateness_p50_ms=pick(.5), lateness_p99_ms=pick(.99), lateness_max_ms=late[-1] if late else '',
                delayed_at_wakeup=sum(1 for w in wakes if w.get('before_wakeup_queued_sleepers', 0) > 0
                                      and w.get('before_wakeup_state') not in ('R', '>R')))


def analyze(args):
    root = Path(args.dir)
    summaries = []
    for folder in sorted(p.parent for p in root.rglob('snapshots.txt')):
        snaps, events, wakes = analyze_case(folder)
        write_csv(folder / 'snapshots.csv', snaps)
        write_csv(folder / 'events.csv', events)
        write_csv(folder / 'wakeups.csv', wakes)
        summary = run_summary(folder.relative_to(root), wakes)
        summaries.append(summary)
        print(f'{folder.relative_to(root)}: {len({r["t_ms"] for r in snaps})} snapshots, {len(events)} events, '
              f'{len(wakes)} jobs matched, {summary["late_over_1ms"]} late > 1 ms')
    write_csv(root / 'runs.csv', summaries)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    p = commands.add_parser('run')
    p.add_argument('name')
    p.add_argument('--case', nargs='+', default=list(DEFAULT_CASES))
    p.add_argument('--condition', nargs='+', help='Labels from CONDITIONS for the booted series (default: first)')
    p.add_argument('--runs', type=int, default=1, help='Fresh rt-app runs per condition and case')
    p.add_argument('--seconds', type=float, default=4)
    p.add_argument('--interval', type=float, default=0.0005, help='Sleep between snapshots (s)')
    p.add_argument('--calibration', type=int, default=34)
    p = commands.add_parser('sample')
    p.add_argument('folder')
    p.add_argument('--uid', type=int, required=True)
    p.add_argument('--gid', type=int, required=True)
    p.add_argument('--interval', type=float, default=0.0005)
    p.add_argument('--max-seconds', type=float, required=True)
    p = commands.add_parser('analyze')
    p.add_argument('dir')
    args = parser.parse_args(argv)
    {'run': run, 'sample': sample, 'analyze': analyze}[args.command](args)


if __name__ == '__main__':
    main()
