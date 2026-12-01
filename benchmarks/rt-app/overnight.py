#!/usr/bin/env python3
"""Unattended overnight chain: Exp 1 -> Exp 2 -> Exp 3 -> optional Exp 1 bonus.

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
DEFAULT_REBOOT_S = 600
SAFETY_S = 300
EST = timezone(timedelta(hours=-5), 'EST')


def other(variant):
    return 'cfs' if variant == 'eevdf' else 'eevdf'


def _job(experiment, variant, repeat, case, slice_ns=None):
    if variant == 'eevdf' and slice_ns is None:
        slice_ns = DEFAULT_SLICE
    label = f'slice-{slice_ns}' if experiment == 'exp2' else variant
    return dict(experiment=experiment, variant=variant, repeat=repeat, case=case, slice_ns=slice_ns,
                path=f"{experiment}/{label}/{case['id']}/run-{repeat}")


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
    same = [j['duration_s'] for j in done if j['case_id'] == job['case']['id'] and j['variant'] == job['variant']]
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
    require(os.uname().release in (kernel_release('6.6', 'cfs'), kernel_release('6.6', 'eevdf')),
            'Boot a 6.6 test kernel first')
    status = subprocess.check_output(['git', '-C', str(ROOT), 'status', '--porcelain'], text=True)
    require(not status.strip(), 'Run only from a clean committed checkout')
    end = datetime.fromisoformat(args.end)
    require(end.tzinfo is not None and end.timestamp() > time.time() + 600, 'End must be a future time with offset')
    start = os.uname().release.rsplit('-', 1)[1]
    if args.smoke:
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
    plan = dict(controller='overnight', experiment='experiment1', series='6.6', dataset=output.name,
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
                                        jobs={}, failures=[], events=[], reboot_durations_s=[]))
    write_status(plan, read(output / 'progress.json'), output)
    return plan


# ---------------------------------------------------------------- one job

def run_job(plan, output, job, lock_fd, folder):
    args = ['taskset', '-c', '0,2', sys.executable, '-B', '-u', str(HERE / 'run_sweep_case.py'),
            str(folder), '--case', job['case']['id'], '--variant', job['variant'], '--repeat', str(job['repeat']),
            '--calibration', str(plan['calibration']), '--code-hash', plan['harness_sha256'],
            '--hostname', plan['hostname'], '--deadline', str(plan['end_unix'] + 7200),
            '--min-seconds', str(plan['min_seconds']), '--min-jobs', str(plan['min_jobs']),
            '--lock-fd', str(lock_fd), '--series', '6.6', '--experiment', 'experiment1',
            '--coverage-factor', str(plan['coverage_factor'])]
    if job['variant'] == 'eevdf':
        args += ['--expect-base-slice-ns', str(job['slice_ns'])]
    folder.mkdir(parents=True)
    with (folder / 'job.log').open('w') as log:
        subprocess.run(args, stdout=log, stderr=subprocess.STDOUT, check=True,
                       timeout=job_timeout(plan, job), pass_fds=(lock_fd,))


def verify_job(plan, folder, job):
    from experiment1_spec import _wakeup_metrics
    from protocol import identity, verify_planned_copy
    from run_sweep_case import check_stage_slice
    validated = verify_planned_copy(folder, plan, job['variant'], job['repeat'], job['case'])
    require(identity(read(folder / 'context.json')) == plan['identity'], 'Run identity differs from plan')
    require(read(folder / 'state.json')['status'] == 'complete', 'Worker did not finish successfully')
    for stage in ('warmup', 'measured'):
        meta = read(folder / stage / 'metadata.json')
        require(meta.get('coverage_factor') == plan['coverage_factor'], 'Coverage factor differs from plan')
        if job['variant'] == 'eevdf':
            require(meta.get('base_slice_ns_expected') == job['slice_ns'], 'Slice metadata differs')
            check_stage_slice(folder / stage, job['slice_ns'])
    metrics = _wakeup_metrics(folder / 'measured', validated)
    ignored = (folder / 'dmesg-ignored.txt').read_text().splitlines()
    return dict(p50_us=metrics['p50_us'], p99_us=metrics['p99_us'], max_us=metrics['max_us'],
                sample_count=metrics['sample_count'], row_count=metrics['row_count'],
                zero_wu_lat_excluded=metrics['zero_wu_lat_excluded'], status_metric=metrics['status'],
                completion_p99_us=validated['p99_us'], missed_fraction=validated['missed_fraction'],
                dmesg_ignored=ignored)


def attempt_job(plan, output, progress, job, lock_fd):
    record = progress['jobs'].setdefault(job['path'], dict(
        experiment=job['experiment'], variant=job['variant'], repeat=job['repeat'], case_id=job['case']['id'],
        workers=job['case']['workers'], period_ms=job['case']['period_us'] // 1000,
        work_us=job['case']['work_us'], slice_ns=job['slice_ns'], attempts=0, status='pending',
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
            if job['variant'] == 'eevdf':
                set_slice(job['slice_ns'])
            run_job(plan, output, job, lock_fd, folder)
            record.update(verify_job(plan, folder, job))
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
            # Recover a sane slice state before any retry.
            if job['variant'] == 'eevdf':
                try:
                    set_slice(DEFAULT_SLICE)
                except Exception:
                    pass
    record.update(status='skipped', reason='failed twice', finished_unix=time.time())
    save(output / 'progress.json', progress)


# ---------------------------------------------------------------- status and report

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
    lines += ['| Block | Kernel | Slice | Done | Failed/skipped | Start | End | Note |', '|---|---|---|---|---|---|---|---|']
    for block in plan['blocks']:
        state = progress['blocks'][block['id']]
        records = [progress['jobs'].get(j['path'], {}) for j in block['jobs']]
        done = sum(r.get('status') == 'done' for r in records)
        skipped = sum(r.get('status') == 'skipped' for r in records)
        lines.append(f"| {block['id']} ({block['group']}) | {block['variant']} | {block.get('slice_ns') or ''} | "
                     f"{done}/{len(block['jobs'])} | {skipped} | "
                     f"{now_text(state['started_unix']) if state.get('started_unix') else ''} | "
                     f"{now_text(state['finished_unix']) if state.get('finished_unix') else ''} | "
                     f"{state['status']}{': ' + state['reason'] if state.get('reason') else ''} |")
    estimate = time.time()
    for block in plan['blocks']:
        if progress['blocks'][block['id']]['status'] in ('pending', 'running') and block['group'] == 'main':
            estimate += block_remaining(plan, progress, block)
    lines += ['', f"Rough estimated finish of main blocks: {now_text(estimate)}", '']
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
        require(os.uname().release in (kernel_release('6.6', 'cfs'), kernel_release('6.6', 'eevdf')),
                'Not on a 6.6 test kernel')
        require(git_head() == plan['commit'] and code_hash(HERE) == plan['harness_sha256'],
                'Checkout differs from the planned commit/harness')
        node_sweep.boot_checks(plan, output)
        current = os.uname().release.rsplit('-', 1)[1]
        if current == 'eevdf':
            set_slice(DEFAULT_SLICE)
        progress.update(status='running', pid=os.getpid())
        save(output / 'progress.json', progress)
        for index, block in enumerate(plan['blocks']):
            state = progress['blocks'][block['id']]
            if state['status'] in ('done', 'skipped'):
                continue
            if state['status'] == 'pending':
                remaining = block_remaining(plan, progress, block)
                need = remaining + (reboot_estimate(progress) if block['variant'] != current else 0)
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
                if block['variant'] != current:
                    if current == 'eevdf':
                        set_slice(DEFAULT_SLICE)
                    event(output, progress, f"Rebooting into {block['variant']} for {block['id']}")
                    write_status(plan, progress, output)
                    node_sweep.request_reboot(output, progress, block['variant'], '6.6')
                    return 0
                state.update(status='running', started_unix=time.time(),
                             estimate_s=remaining)
                event(output, progress, f"Started {block['id']} (estimate {remaining / 60:.0f} min)")
            require(block['variant'] == current, f"Block {block['id']} is running on the wrong kernel")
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
                attempt_job(plan, output, progress, job, lock_fd)
                make_report(output, figures=False)
                write_status(plan, progress, output)
            if current == 'eevdf':
                set_slice(DEFAULT_SLICE)
            state.update(status='done', finished_unix=time.time())
            event(output, progress, f"Finished {block['id']}")
            make_report(output, figures=True)
        if current == 'eevdf':
            set_slice(DEFAULT_SLICE)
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
            if os.uname().release.endswith('eevdf'):
                set_slice(DEFAULT_SLICE)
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
