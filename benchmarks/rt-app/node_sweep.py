#!/usr/bin/env python3
"""Run an rt-app sweep on the test node, resuming from disk after kernel boots."""
from kernel_series import SERIES, kernel_release, kernels, grub_entry

import argparse
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import subprocess
import sys
import time

sys.dont_write_bytecode = True
from artifacts import dataset_name, digest, read, require, save
from protocol import identity, job_plan, launch_fits, schedule_jobs, verify_planned_copy
from run_sweep_case import benchmark_lock, context
from sweep import cases, experiment_cases, code_hash, make_config, timeout_seconds, workloads

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SERVICE = 'cis7000-sweep.service'
KERNELS = set().union(*(kernels(series) for series in SERIES))
PAUSED = {'paused_before_expiration', 'paused_disk_space'}
TERMINAL = {'complete', 'failed'} | PAUSED


def output_path(name):
    dataset_name(name)
    results = ROOT / 'results'
    require(not results.is_symlink(), 'Node results must be a local directory, not a symlink')
    results.mkdir(exist_ok=True)
    output = results / name
    require(not output.is_symlink(), 'Dataset must not be a symlink')
    return output


def machine():
    try:
        product_uuid = subprocess.check_output(
            ['sudo', '-n', 'cat', '/sys/class/dmi/id/product_uuid'], text=True, timeout=10).strip().lower()
    except (OSError, subprocess.SubprocessError):
        product_uuid = None
    return dict(hostname=os.uname().nodename,
                machine_id=Path('/etc/machine-id').read_text().strip(),
                product_uuid=product_uuid,
                cpu_models=sorted({line.split(':', 1)[1].strip()
                    for line in Path('/proc/cpuinfo').read_text().splitlines()
                    if line.startswith('model name')}))


def boot_id():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def check_platform():
    require(sys.platform == 'linux' and os.uname().machine == 'x86_64',
            'Run this command on the x86-64 Linux test node')
    require(os.getuid() != 0, 'Run as the CloudLab user, not root; privileged actions use sudo -n')
    require(os.sched_getscheduler(0) == os.SCHED_OTHER and os.getpriority(os.PRIO_PROCESS, 0) == 0,
            'The controller requires SCHED_OTHER and nice 0')
    for program in ('sudo', 'taskset', 'systemctl', 'grub-reboot'):
        require(shutil.which(program), f'Missing program: {program}')
    subprocess.run(['sudo', '-n', 'true'], check=True)


@contextmanager
def controller_lock():
    with (ROOT / 'results/.node-controller.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def live_context():
    """Controller uses CPU 0; workers and smoke checks may use CPUs 0 and 2."""
    original = os.sched_getaffinity(0)
    try:
        os.sched_setaffinity(0, {0, 2})
        return context()
    finally:
        os.sched_setaffinity(0, original)


def deadline_values(value, margin):
    date = datetime.fromisoformat(value)
    require(date.tzinfo is not None, 'Allocation expiration must include a timezone offset')
    require(margin >= 0, 'Download margin must be nonnegative')
    cutoff = date.timestamp() - margin * 60
    require(cutoff > time.time() + 900, 'Not enough allocation time remains after the download margin')
    return date.timestamp(), cutoff


def initialize(args, output):
    require(not output.exists(), 'Dataset already exists; use a new name for a fresh run')
    require(os.uname().release in kernels(getattr(args, 'series', '6.6')), 'Boot either installed test kernel before initializing')
    require(min(args.calibration, args.repeats, args.min_seconds, args.min_jobs, args.min_free_gib) > 0,
            'Calibration, repeats, run lengths, and free-space reserve must be positive')
    expires, cutoff = deadline_values(args.deadline, args.download_margin_minutes)
    if args.case_ids:
        require(len(set(args.case_ids)) == len(args.case_ids), 'Case IDs must be distinct')
    experiment = getattr(args, 'experiment', 'sweep')
    catalog = experiment_cases(experiment)
    require(not args.case_ids or set(args.case_ids) <= {c['id'] for c in catalog},
            'Requested case is not in the selected experiment matrix')
    selected_workers = getattr(args, 'workers', None)
    require(not selected_workers or set(selected_workers) <= {c['workers'] for c in catalog},
            'Worker count is not supported by this experiment')
    selected = [c for c in catalog if (args.case_ids is None or c['id'] in args.case_ids)
                and (selected_workers is None or c['workers'] in selected_workers)]
    require(selected, 'Selected matrix is empty')
    trace_ids = getattr(args, 'trace_cases', None)
    trace_only = getattr(args, 'trace_only', False)
    no_traces = getattr(args, 'no_traces', False)
    require(not no_traces or not (trace_ids or trace_only), '--no-traces conflicts with trace selection')
    if experiment == 'experiment1' and trace_ids is None and not no_traces:
        trace_ids = [case['id'] for case in selected]
    tracing = None
    require(not trace_only or trace_ids, '--trace-only requires explicit --trace-cases')
    if trace_ids:
        require(len(set(trace_ids)) == len(trace_ids), 'Trace case IDs must be distinct')
        require(set(trace_ids) <= {case['id'] for case in selected}, 'Trace cases must be in the selected matrix')
        seconds = getattr(args, 'trace_seconds', 8)
        require(0 < seconds <= 60, 'Trace workload duration must be between 0 and 60 seconds')
        for case in selected:
            if case['id'] in trace_ids:
                watchdog = timeout_seconds(make_config(case, args.calibration, min_seconds=seconds, min_jobs=1,
                                                      experiment=experiment)) + 45
                require(watchdog <= 3600, 'Diagnostic exceeds the one-hour recorder watchdog; shorten --trace-seconds')
        from trace_tools import load_tools, portable_tools
        tracing = dict(case_ids=sorted(trace_ids), seconds=seconds, only=trace_only,
                       tools=portable_tools(load_tools(ROOT)),
                       pin_sha256=digest(ROOT / 'configs/perfetto-source.json'))
        if trace_only:
            selected = [case for case in selected if case['id'] in trace_ids]
    ctx = live_context()
    plan = dict(series=getattr(args, 'series', '6.6'), schema_version=2 if tracing else 1, controller='node_sweep', dataset=output.name,
                root=str(ROOT), output=str(output), created_unix=time.time(),
                machine=machine(), hostname=ctx['hostname'], identity=identity(ctx),
                initial_context=ctx, harness_sha256=code_hash(HERE),
                smoke_sha256=digest(ROOT / 'tests/smoke_scheduler.py'),
                calibration=args.calibration, repeats=args.repeats, seed=args.seed,
                min_seconds=args.min_seconds, min_jobs=args.min_jobs,
                allocation_expiration=args.deadline, allocation_deadline=expires,
                deadline=cutoff, download_margin_minutes=args.download_margin_minutes,
                min_free_bytes=int(args.min_free_gib * 1024 ** 3),
                coverage_factor=getattr(args, 'coverage_factor', None),
                cases=selected, workloads=workloads(),
                protocol='Paired kernel batches, order reversed each repeat; same seeded case order. '
                         'Separate warmup and smoke checks per boot; node-local storage. '
                         'CPU 2 SMT sibling offline; frequency controls recorded, not forced.')
    if tracing:
        plan['tracing'] = tracing
        plan['trace_preflight_required'] = True
        if trace_only:
            plan['protocol'] = ('Diagnostic-only EEVDF then CFS; one separate untraced warmup and '
                                'traced workload per selected case/kernel. CPU 2 SMT sibling offline; '
                                'frequency controls recorded, not forced.')
        else:
            plan['protocol'] += ' One separate diagnostic per selected case/kernel after its final performance block.'
    if experiment == 'experiment1':
        from experiment1_spec import workloads as exp1_workloads, METRIC_NOTES
        plan.update(experiment='experiment1', workloads=exp1_workloads(),
                    primary_metric='wu_lat', timer_slack_ns=1, metric_notes=METRIC_NOTES)
    output.mkdir()
    snapshot = output / 'harness'
    snapshot.mkdir()
    for source in [*HERE.glob('*.py'), HERE / 'periodic.json']:
        if not source.name.startswith('._'):
            shutil.copyfile(source, snapshot / source.name)
    if (HERE / 'tracing').exists():
        shutil.copytree(HERE / 'tracing', snapshot / 'tracing')
    if tracing:
        (snapshot / 'tool-pins').mkdir()
        shutil.copyfile(ROOT / 'configs/perfetto-source.json', snapshot / 'tool-pins/perfetto-source.json')
    (snapshot / 'tests').mkdir()
    shutil.copyfile(ROOT / 'tests/smoke_scheduler.py', snapshot / 'tests/smoke_scheduler.py')
    save(output / 'plan.json', plan)
    save(output / 'completed.json', {})
    save(output / 'boots.json', {})
    jobs = list(schedule_jobs(plan))
    save(output / 'progress.json', dict(status='ready', completed=0, expected=len(jobs),
         expected_performance=sum(j['kind'] == 'performance' for j in jobs),
         expected_diagnostics=sum(j['kind'] == 'diagnostic' for j in jobs), updated_unix=time.time()))
    return plan


def validate_plan(plan, output):
    require(plan['controller'] == 'node_sweep' and plan['schema_version'] in (1, 2),
            'Not a supported node-controlled dataset')
    require(plan['root'] == str(ROOT) and plan['output'] == str(output), 'Dataset location changed')
    observed_machine = machine()
    require(plan['machine'] == observed_machine,
            f"Allocated machine identity changed: expected {plan['machine']}, observed {observed_machine}")
    require(plan['harness_sha256'] == code_hash(HERE) == code_hash(output / 'harness'),
            'Benchmark/controller source changed; restore the saved source before continuing')
    require(plan['smoke_sha256'] == digest(ROOT / 'tests/smoke_scheduler.py'), 'Smoke source changed')
    if plan.get('tracing'):
        from trace_tools import load_tools, portable_tools
        require(plan['tracing']['pin_sha256'] == digest(ROOT / 'configs/perfetto-source.json')
                == digest(output / 'harness/tool-pins/perfetto-source.json'), 'Perfetto pins changed')
        require(portable_tools(load_tools(ROOT)) == plan['tracing']['tools'], 'Installed trace tools changed')


def reconcile_boot(progress, current_boot, current_kernel):
    pending = progress.get('pending_reboot')
    if pending:
        require(current_boot != pending['from_boot'],
                'Requested reboot did not complete; inspect the node before retrying')
        require(current_kernel == pending['kernel'],
                f"Booted {current_kernel}, expected {pending['kernel']}; refusing a reboot loop")
        progress.pop('pending_reboot')
    require(current_kernel in KERNELS, f'Unexpected recovery kernel {current_kernel}; inspect the node')
    progress['boot_id'] = current_boot


def wait_for_boot_identity(plan, progress, timeout=180):
    """CloudLab's transient DHCP hostname can settle after testbed.service exits."""
    pending = progress.get('pending_reboot')
    if not pending or boot_id() == pending['from_boot']:
        return
    require(os.uname().release == pending['kernel'], 'Booted an unexpected kernel after reboot')
    expected = plan['machine']
    limit = time.monotonic() + timeout
    announced = False
    while True:
        observed = machine()
        require(all(observed.get(key) == value for key, value in expected.items() if key != 'hostname'),
                f'Allocated machine identity changed after boot: {observed}')
        # The image's static hostname is localhost; DHCP sometimes supplies the
        # allocation hostname only on renewal. Restore only this known fallback,
        # on a planned boot and the same hardware UUID, never a foreign hostname.
        if observed['hostname'] in ('localhost', 'localhost.localdomain') and expected.get('product_uuid'):
            require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', expected['hostname']), 'Invalid planned hostname')
            progress['hostname_restore'] = dict(from_hostname=observed['hostname'],
                                               to_hostname=expected['hostname'], boot_id=boot_id())
            subprocess.run(['sudo', '-n', 'hostname', expected['hostname']], check=True, timeout=10)
            observed = machine()
            require(observed == expected, 'Allocation hostname restoration did not preserve machine identity')
        try:
            synchronized = subprocess.check_output(
                ['timedatectl', 'show', '--property=NTPSynchronized', '--value'],
                text=True, timeout=5).strip() == 'yes'
        except (OSError, subprocess.SubprocessError):
            synchronized = False
        clock_forward = time.time() >= pending.get('requested_unix', 0) - 5
        progress['boot_clock'] = dict(ntp_synchronized=synchronized, past_reboot_request=clock_forward)
        # CloudLab may set the clock outside systemd's NTP service. Its sync
        # flag can remain false with a correct UTC clock; the saved pre-reboot
        # timestamp is the hard guard against a backward RTC reset.
        if observed['hostname'] == expected['hostname'] and clock_forward:
            return
        if not announced:
            print(f"Waiting for CloudLab hostname/clock readiness: expected {expected['hostname']}, "
                  f"observed {observed['hostname']}, clock synchronized={synchronized}, "
                  f"past reboot request={clock_forward}", flush=True)
            announced = True
        require(time.monotonic() < limit, f'CloudLab hostname/clock did not settle: {observed}, synchronized={synchronized}')
        time.sleep(2)


def request_reboot(output, progress, variant, series='6.6'):
    progress.update(status='rebooting', pending_reboot=dict(
        from_boot=boot_id(), kernel=kernel_release(series, variant), requested_unix=time.time()))
    save(output / 'progress.json', progress)
    subprocess.run(['sudo', '-n', 'grub-reboot', grub_entry(series, variant)], check=True)
    os.sync()
    subprocess.run(['sudo', '-n', 'systemctl', 'reboot'], check=True)


def check_context(plan):
    ctx = live_context()
    require(ctx['kernel'] in kernels(plan.get('series', '6.6')), 'Wrong kernel series')
    require(identity(ctx) == plan['identity'],
            'Machine, binary, normalized kernel config, or CPU settings changed')
    return ctx


def boot_identity(ctx):
    # Git HEAD is provenance, not measurement identity. Unrelated commits are OK;
    # source hashes still protect the runner, analyzer, and workload definitions.
    return dict(identity(ctx), **{key: ctx[key] for key in ('boot_id', 'kernel', 'cmdline')})


def boot_checks(plan, output):
    ctx = check_context(plan)
    directory = output / 'boots' / ctx['boot_id']
    marker = directory / 'complete.json'
    if marker.exists():
        saved = read(marker)
        require(boot_identity(saved['context']) == boot_identity(ctx)
                and saved['smoke_sha256'] == digest(directory / 'smoke.json'),
                'Boot checks changed')
        if plan.get('trace_preflight_required'):
            from trace_preflight import validate_preflight
            validate_preflight(directory / 'trace-preflight', saved['trace_preflight'], plan['tracing']['tools'], ctx['boot_id'])
    else:
        require(not directory.exists(), 'Interrupted boot checks preserved; inspect before restarting')
        directory.mkdir(parents=True)
        preflight = None
        if plan.get('trace_preflight_required'):
            from trace_preflight import capture_preflight
            preflight = capture_preflight(directory / 'trace-preflight', ROOT / 'work/perfetto/tools.json',
                                          plan['tracing']['tools'], ctx['boot_id'])
        with (directory / 'smoke.json').open('w') as report, (directory / 'smoke.stderr').open('w') as errors:
            subprocess.run(['taskset', '-c', '0,2', sys.executable, '-B',
                            str(ROOT / 'tests/smoke_scheduler.py'), '--cpu', '2'],
                           stdout=report, stderr=errors, check=True, timeout=180)
        require(read(directory / 'smoke.json')['pass'], 'Scheduler smoke checks failed')
        require(identity(check_context(plan)) == identity(ctx), 'Settings changed during smoke checks')
        # Discovery of an already-offline sibling may differ; use the current context.
        record = dict(context=live_context(), smoke_sha256=digest(directory / 'smoke.json'))
        if preflight is not None:
            record['trace_preflight'] = preflight
        save(marker, record)
    published = read(output / 'boots.json')
    checksum = digest(marker)
    require(ctx['boot_id'] not in published or published[ctx['boot_id']] == checksum,
            'Published boot checks changed')
    if ctx['boot_id'] not in published:
        os.sync()
        published[ctx['boot_id']] = checksum
        save(output / 'boots.json', published)


def required_space(plan, case):
    buffers = 0
    for warmup in (True, False):
        config = make_config(case, plan['calibration'], warmup=warmup,
                             min_seconds=plan['min_seconds'], min_jobs=plan['min_jobs'],
                             experiment=plan.get('experiment'))
        buffers += config['global']['log_size'] * 1024 ** 2 * (case['workers'] + 1)
    return plan['min_free_bytes'] + buffers + (128 * 1024 ** 2 if plan.get('diagnostic') else 0)


@contextmanager
def measurement_window(output, plan, case):
    """Serialize measurement/reboot with optional rsync; no downloader is required."""
    with (output / '.transfer.lock').open('a') as lock:
        while True:
            if not launch_fits(plan, case):
                yield False
                return
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(2)
        try:
            yield True
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def verify_case(plan, output, relative, variant, repeat, case):
    folder = output / relative
    result = verify_planned_copy(folder, plan, variant, repeat, case)
    require(identity(read(folder / 'context.json')) == plan['identity'], 'Run identity differs from plan')
    state = read(folder / 'state.json')
    require(state['status'] == 'complete', 'Worker did not finish successfully')
    if plan.get('experiment') == 'experiment1':
        from experiment1_spec import analyze_wakeup_run
        result = dict(result, wu_lat=analyze_wakeup_run(folder / 'measured'))
    return dict(result, path=relative)


def run_case(plan, output, relative, variant, repeat, case, lock_fd):
    folder = output / relative
    require(not folder.exists(), f'Interrupted/failed attempt preserved at {relative}; inspect it')
    folder.mkdir(parents=True)
    args = ['taskset', '-c', '0,2', sys.executable, '-B', '-u', str(HERE / 'run_sweep_case.py'),
            str(folder), '--case', case['id'], '--variant', variant, '--repeat', str(repeat),
            '--calibration', str(plan['calibration']), '--code-hash', plan['harness_sha256'],
            '--hostname', plan['hostname'], '--deadline', str(plan['deadline']),
            '--min-seconds', str(plan['min_seconds']), '--min-jobs', str(plan['min_jobs']),
            '--lock-fd', str(lock_fd)]
    args += ['--series', plan.get('series', '6.6')]
    if plan.get('experiment'):
        args += ['--experiment', plan['experiment']]
    if plan.get('coverage_factor') is not None:
        args += ['--coverage-factor', str(plan['coverage_factor'])]
    budget = sum(timeout_seconds(make_config(case, plan['calibration'], warmup=w,
                     min_seconds=plan['min_seconds'], min_jobs=plan['min_jobs'],
                     experiment=plan.get('experiment')))
                 for w in (True, False)) + 120
    with (folder / 'job.log').open('w') as log:
        subprocess.run(args, stdout=log, stderr=subprocess.STDOUT, check=True,
                       timeout=min(budget, plan['deadline'] - time.time()), pass_fds=(lock_fd,))


def run_diagnostic(plan, output, job, lock_fd):
    folder = output / job['path']
    require(not folder.exists(), f"Interrupted diagnostic preserved at {job['path']}; inspect it")
    folder.mkdir(parents=True)
    args = ['taskset', '-c', '0,2', sys.executable, '-B', '-u', str(HERE / 'run_trace_case.py'),
            str(folder), '--case', job['case']['id'], '--variant', job['variant'],
            '--calibration', str(plan['calibration']), '--code-hash', plan['harness_sha256'],
            '--hostname', plan['hostname'], '--deadline', str(plan['deadline']),
            '--trace-seconds', str(plan['tracing']['seconds']), '--lock-fd', str(lock_fd),
            '--tool-manifest', str(ROOT / 'work/perfetto/tools.json')]
    args += ['--series', plan.get('series', '6.6')]
    if plan.get('experiment'):
        args += ['--experiment', plan['experiment']]
    effective = job_plan(plan, job)
    budget = sum(timeout_seconds(make_config(job['case'], plan['calibration'], warmup=w,
                 min_seconds=effective['min_seconds'], min_jobs=1,
                 experiment=plan.get('experiment'))) for w in (True, False)) + 360
    with (folder / 'job.log').open('w') as log:
        subprocess.run(args, stdout=log, stderr=subprocess.STDOUT, check=True,
                       timeout=min(budget, plan['deadline'] - time.time()), pass_fds=(lock_fd,))


def verify_job(plan, output, job):
    if job['kind'] == 'performance':
        return verify_case(plan, output, job['path'], job['variant'], job['repeat'], job['case'])
    from trace_analysis import verify_trace
    result = verify_trace(output / job['path'], plan, job['variant'], job['case'])
    require(identity(read(output / job['path'] / 'context.json')) == plan['identity'],
            'Diagnostic identity differs from plan')
    require(read(output / job['path'] / 'state.json')['status'] == 'complete', 'Diagnostic is unfinished')
    return dict(result, kind='diagnostic', path=job['path'])


def write_summaries(plan, output, jobs, metrics, complete):
    performance = [r for r in metrics if r.get('kind', 'performance') == 'performance']
    diagnostics = [r for r in metrics if r.get('kind') == 'diagnostic']
    suffix = '.json' if complete else '.partial.json'
    save(output / ('summary' + suffix), dict(complete=complete,
         expected=sum(j['kind'] == 'performance' for j in jobs), runs=performance, identity=plan['identity']))
    if plan.get('tracing'):
        save(output / ('traces' + suffix), dict(complete=complete, diagnostic=True,
             expected=sum(j['kind'] == 'diagnostic' for j in jobs), traces=diagnostics, identity=plan['identity']))
    if plan.get('experiment') == 'experiment1' and any(j['kind'] == 'performance' for j in jobs):
        from experiment1_spec import report_from_rows, write_report
        rows = [dict(r['wu_lat'], path=r['path']) for r in performance]
        write_report(output, report_from_rows(plan, rows))


def run(plan, output, lock_fd):
    progress = read(output / 'progress.json')
    if progress['status'] in TERMINAL:
        print(json.dumps(progress), flush=True)
        return 2 if progress['status'] == 'failed' else 0
    try:
        wait_for_boot_identity(plan, progress)
        validate_plan(plan, output)
        plan = effective_plan(plan, output)
        require(os.uname().release in kernels(plan.get('series', '6.6')), 'Wrong kernel series')
        reconcile_boot(progress, boot_id(), os.uname().release)
        published = read(output / 'completed.json')
        jobs = list(schedule_jobs(plan))
        require(set(published) <= {j['path'] for j in jobs}, 'Unexpected published jobs')
        metrics = []
        progress.update(status='running', pid=os.getpid(), updated_unix=time.time())
        save(output / 'progress.json', progress)
        for job in jobs:
            variant, repeat, case, relative = (job[key] for key in ('variant', 'repeat', 'case', 'path'))
            effective = job_plan(plan, job)
            folder = output / relative
            if (folder / 'complete.json').exists():
                result = verify_job(plan, output, job)
                checksum = digest(folder / 'complete.json')
                require(relative not in published or published[relative] == checksum,
                        'Published run changed on disk')
            else:
                require(relative not in published, 'Published run is missing')
                require(not folder.exists(), f'Interrupted/failed attempt preserved at {relative}; inspect it')
                if not launch_fits(effective, case):
                    progress.update(status='paused_before_expiration', next_case=relative)
                    break
                if shutil.disk_usage(output).free < required_space(effective, case):
                    progress.update(status='paused_disk_space', next_case=relative)
                    break
                progress.update(current=relative, updated_unix=time.time())
                save(output / 'progress.json', progress)
                with measurement_window(output, effective, case) as admitted:
                    if not admitted:
                        progress.update(status='paused_before_expiration', next_case=relative)
                        break
                    if os.uname().release != kernel_release(plan.get('series', '6.6'), variant):
                        request_reboot(output, progress, variant, plan.get('series', '6.6'))
                        return 0
                    boot_checks(plan, output)
                    # Recheck admission after smoke checks and disk work.
                    if not launch_fits(effective, case):
                        progress.update(status='paused_before_expiration', next_case=relative)
                        break
                    if job['kind'] == 'diagnostic':
                        run_diagnostic(plan, output, job, lock_fd)
                    else:
                        run_case(plan, output, relative, variant, repeat, case, lock_fd)
                result = verify_job(plan, output, job)
                checksum = digest(folder / 'complete.json')
            # Raw files and completion record are stable before publishing to downloaders.
            if relative not in published:
                os.sync()
                published[relative] = checksum
                save(output / 'completed.json', published)
            metrics.append(result)
            progress.update(completed=len(metrics), last_completed=relative, updated_unix=time.time())
            write_summaries(plan, output, jobs, metrics, complete=False)
            save(output / 'progress.json', progress)
            print(f"Verified {len(metrics)}/{progress['expected']}: {relative}", flush=True)
        else:
            require(set(published) == {r['path'] for r in metrics}, 'Unexpected published runs')
            write_summaries(plan, output, jobs, metrics, complete=True)
            progress.update(status='complete', finished_unix=time.time())
        save(output / 'progress.json', progress)
        return 0
    except Exception as error:
        progress.update(status='failed', error=str(error), updated_unix=time.time())
        save(output / 'progress.json', progress)
        print(str(error), file=sys.stderr, flush=True)
        return 2


def effective_plan(plan, output):
    """Allocation extensions change admission timing, never the immutable experiment plan."""
    path = output / 'allocation.json'
    if not path.exists():
        return plan
    allocation = read(path)
    require(allocation['plan_sha256'] == digest(output / 'plan.json'), 'Allocation record belongs to another plan')
    current = allocation['history'][-1]
    date = datetime.fromisoformat(current['allocation_expiration'])
    require(date.tzinfo is not None and date.timestamp() == current['allocation_deadline']
            and current['deadline'] == date.timestamp() - plan['download_margin_minutes'] * 60,
            'Invalid allocation timing record')
    return dict(plan, **{key: current[key] for key in ('allocation_expiration', 'allocation_deadline', 'deadline')})


def resume(args, output):
    plan = read(output / 'plan.json')
    validate_plan(plan, output)
    progress = read(output / 'progress.json')
    require(progress['status'] in PAUSED, 'Only disk-space or expiration pauses can be resumed')
    effective = effective_plan(plan, output)
    if args.deadline:
        expires, cutoff = deadline_values(args.deadline, plan['download_margin_minutes'])
        require(expires > effective['allocation_deadline'], 'New expiration must extend the recorded allocation')
        effective = dict(effective, allocation_expiration=args.deadline,
                         allocation_deadline=expires, deadline=cutoff)
    upcoming = [job for job in schedule_jobs(plan) if job['path'] == progress['next_case']]
    require(len(upcoming) == 1, 'Paused case does not match the plan')
    job = upcoming[0]
    case = job['case']
    require(not (output / progress['next_case']).exists(), 'Paused attempt already exists; inspect it')
    admission = job_plan(effective, job)
    require(launch_fits(admission, case), 'Insufficient allocation time; supply the actual extended --deadline')
    require(shutil.disk_usage(output).free >= required_space(admission, case), 'Insufficient disk space to resume')
    if args.deadline:
        path = output / 'allocation.json'
        allocation = read(path) if path.exists() else dict(plan_sha256=digest(output / 'plan.json'), history=[])
        allocation['history'].append(dict(
            **{key: effective[key] for key in ('allocation_expiration', 'allocation_deadline', 'deadline')},
            updated_unix=time.time()))
        save(path, allocation)
    progress.update(status='ready', resumed_unix=time.time(),
                    allocation_expiration=effective['allocation_expiration'], deadline=effective['deadline'],
                    resume_count=progress.get('resume_count', 0) + 1)
    save(output / 'progress.json', progress)
    print(f'Resume checks passed. Continue with: sudo systemctl start {SERVICE}')


def unit_text(output, username, *, tracing=False):
    # Restrict unit values to unambiguous paths; no systemd specifiers or expansion.
    for value in (str(ROOT), str(output), username):
        require(re.fullmatch(r'[A-Za-z0-9_./-]+', value), 'Service paths/user must not contain special characters')
    return f'''[Unit]
Description=CIS7000 autonomous rt-app sweep
Requires=testbed.service sys-kernel-tracing.mount
Wants=network-online.target
After=local-fs.target testbed.service sys-kernel-tracing.mount network-online.target
RequiresMountsFor={ROOT} {output}
StartLimitIntervalSec=300
StartLimitBurst=3

[Service]
Type=simple
User={username}
WorkingDirectory={ROOT}
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/python3 -B -u {HERE / 'node_sweep.py'} run {output.name}
CPUAffinity=0 2
Nice=0
Restart=on-failure
RestartPreventExitStatus=2
RestartSec=15
KillMode=control-group
TimeoutStopSec={90 if tracing else 30}
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
'''


def install_service(output):
    plan = read(output / 'plan.json')
    validate_plan(plan, output)
    require(read(output / 'progress.json')['status'] == 'ready', 'Install only a freshly initialized dataset')
    target = Path('/etc/systemd/system') / SERVICE
    require(not target.exists() and not target.is_symlink(),
            'A sweep service already exists; stop/disable and remove its unit before installing another dataset')
    source = output / SERVICE
    source.write_text(unit_text(output, pwd.getpwuid(os.getuid()).pw_name, tracing=bool(plan.get('tracing'))))
    subprocess.run(['sudo', '-n', 'systemd-analyze', 'verify', str(source)], check=True)
    subprocess.run(['sudo', '-n', 'install', '-m', '0644', str(source), str(target)], check=True)
    subprocess.run(['sudo', '-n', 'systemctl', 'daemon-reload'], check=True)
    subprocess.run(['sudo', '-n', 'systemctl', 'enable', SERVICE], check=True)
    print(f'Installed and enabled {SERVICE}. Start with: sudo systemctl start {SERVICE}')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init', help='Create a fresh plan on the test node')
    init.add_argument('dataset', type=dataset_name)
    init.add_argument('--series', choices=SERIES, default='6.6')
    init.add_argument('--experiment', choices=('sweep', 'experiment1'), default='sweep')
    init.add_argument('--deadline', required=True, help='Actual allocation expiration with timezone offset')
    init.add_argument('--calibration', type=int, required=True, help='Fresh numeric calibration on this node')
    init.add_argument('--download-margin-minutes', type=float, default=60)
    init.add_argument('--min-free-gib', type=float, default=2)
    init.add_argument('--repeats', type=int, default=5, help='Performance repeats; unused with --trace-only')
    init.add_argument('--min-seconds', type=float, default=30)
    init.add_argument('--min-jobs', type=int, default=1000)
    init.add_argument('--seed', type=int, default=7000)
    init.add_argument('--coverage-factor', type=int, default=None,
                      help='Hog loop sizing factor saved in the plan (default: historical 8)')
    all_case_ids = sorted({c['id'] for kind in ('sweep', 'experiment1') for c in experiment_cases(kind)})
    init.add_argument('--case-ids', nargs='+', metavar='CASE', choices=all_case_ids)
    init.add_argument('--workers', type=int, nargs='+', choices=(0, 1, 2, 4, 8, 16),
                      help='Limit the selected matrix to these competitor counts')
    init.add_argument('--trace-cases', nargs='+', metavar='CASE', choices=all_case_ids,
                      help='One separate diagnostic trace per selected case and kernel')
    init.add_argument('--trace-seconds', type=float, default=8,
                      help='Nominal diagnostic workload duration; recording covers its full execution')
    init.add_argument('--trace-only', action='store_true', help='Collect diagnostics without performance trials')
    init.add_argument('--no-traces', action='store_true', help='Explicitly omit Experiment 1 companion traces')
    for name in ('run', 'status', 'install-service'):
        sub = commands.add_parser(name)
        sub.add_argument('dataset', type=dataset_name)
    continuation = commands.add_parser('resume', help='Recheck and clear a disk-space or expiration pause')
    continuation.add_argument('dataset', type=dataset_name)
    continuation.add_argument('--deadline', help='Actual expiration after a CloudLab allocation extension')
    args = parser.parse_args(argv)
    if args.command == 'status':
        print(json.dumps(read(output_path(args.dataset) / 'progress.json'), indent=2))
        return 0
    check_platform()
    output = output_path(args.dataset)
    with controller_lock(), benchmark_lock() as lock_fd:
        os.sched_setaffinity(0, {0})
        if args.command == 'init':
            initialize(args, output)
            print(output / 'plan.json')
        elif args.command == 'install-service':
            install_service(output)
        elif args.command == 'resume':
            resume(args, output)
        else:
            return run(read(output / 'plan.json'), output, lock_fd)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
