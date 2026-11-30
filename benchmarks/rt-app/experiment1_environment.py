"""Experiment 1 timer-slack control and read-only scheduler/idle snapshots.

Linux timer slack is per thread, inherited by fork/exec and newly created
threads. Set it on the launching thread before Popen, then restore it. The
pinned rt-app does not expose or override timer slack itself.
"""
from contextlib import contextmanager
import ctypes
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

PR_SET_TIMERSLACK = 29
PR_GET_TIMERSLACK = 30
CPU_ROOT = Path('/sys/devices/system/cpu')
SCHED_ROOT = Path('/sys/kernel/debug/sched')
PROC_ROOT = Path('/proc')
IDLE_FIELDS = ('name', 'desc', 'disable', 'latency', 'residency', 'time', 'usage')
IDLE_CONFIGURATION = ('name', 'desc', 'disable', 'latency', 'residency')
COMMON_SCHEDULER = ('features', 'tunable_scaling', 'migration_cost_ns', 'nr_migrate')
VARIANT_SCHEDULER = {
    'cfs': ('latency_ns', 'min_granularity_ns', 'wakeup_granularity_ns'),
    'eevdf': ('base_slice_ns',),
}


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def _prctl(operation, value=0):
    _require(sys.platform == 'linux', 'Timer slack control requires Linux')
    function = ctypes.CDLL(None, use_errno=True).prctl
    function.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
                         ctypes.c_ulong, ctypes.c_ulong]
    function.restype = ctypes.c_int
    result = function(operation, value, 0, 0, 0)
    if result == -1:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return result


def get_timer_slack():
    value = _prctl(PR_GET_TIMERSLACK)
    _require(value >= 0, 'Timer slack exceeds the supported prctl integer range')
    return value


def set_timer_slack(nanoseconds):
    _require(type(nanoseconds) is int and 0 <= nanoseconds <= 2 ** 31 - 1,
             'Timer slack must be an integer in the supported nanosecond range')
    _prctl(PR_SET_TIMERSLACK, nanoseconds)


@contextmanager
def timer_slack(nanoseconds=1):
    """Yield mutable evidence; save it after this context exits to include restore.

    The caller must launch rt-app within this context. This changes only the
    calling thread; it does not rewrite defaults or another process's settings.
    """
    _require(type(nanoseconds) is int and nanoseconds > 0, 'Requested timer slack must be positive')
    original = get_timer_slack()
    evidence = dict(requested_ns=nanoseconds, original_ns=original, restored=False)
    try:
        set_timer_slack(nanoseconds)
        evidence['applied_ns'] = get_timer_slack()
        _require(evidence['applied_ns'] == nanoseconds, 'Requested timer slack was not applied')
        yield evidence
    except BaseException as error:
        evidence['error'] = str(error)
        raise
    finally:
        try:
            set_timer_slack(original)
            evidence['restored_ns'] = get_timer_slack()
            evidence['restored'] = evidence['restored_ns'] == original
            _require(evidence['restored'], 'Original timer slack could not be restored')
        except BaseException as error:
            evidence['restore_error'] = str(error)
            raise


def _read_attribute(path, *, sudo=True):
    path = Path(path)
    try:
        return dict(available=True, value=path.read_text().strip(), access='direct')
    except FileNotFoundError:
        return dict(available=False, reason='missing')
    except PermissionError as error:
        if sudo:
            try:
                response = subprocess.run(['sudo', '-n', 'cat', '--', str(path)],
                    capture_output=True, text=True, timeout=10)
                if response.returncode == 0:
                    return dict(available=True, value=response.stdout.strip(), access='sudo')
                return dict(available=False, reason='permission', error=response.stderr.strip(),
                            returncode=response.returncode)
            except (OSError, subprocess.SubprocessError) as fallback:
                return dict(available=False, reason='permission', error=str(fallback))
        return dict(available=False, reason='permission', error=str(error))
    except OSError as error:
        return dict(available=False, reason='read_error', errno=error.errno, error=str(error))


def verify_thread_timer_slack(pid, threads, expected_ns=1):
    """Verify every readable workload thread and label unavailable observations.

    Linux exposes timerslack_ns through /proc/TID, but many versions omit it
    from /proc/PID/task/TID. Confirm Tgid membership before using that fallback.
    A readable mismatch is always an error. Unreadable/exited threads are not
    claimed as verified merely because inheritance was configured correctly.
    """
    _require(type(pid) is int and pid > 0, 'Invalid rt-app PID')
    tids = [item['tid'] for item in threads]
    _require(tids and len(set(tids)) == len(tids)
             and all(type(tid) is int and tid > 0 for tid in tids), 'Invalid workload TIDs')
    observed = []
    for thread in threads:
        tid = thread['tid']
        task = PROC_ROOT / str(pid) / 'task' / str(tid)
        status = _read_attribute(task / 'status')
        item = dict(tid=tid, name=thread['name'], expected_ns=expected_ns)
        if not status['available']:
            item.update(available=False, reason='thread_status_unavailable', status=status)
            observed.append(item)
            continue
        match = re.search(r'^Tgid:\s*(\d+)\s*$', status['value'], re.MULTILINE)
        _require(match is not None and int(match.group(1)) == pid, 'Timer-slack probe found a different process')
        candidates = (task / 'timerslack_ns', PROC_ROOT / str(tid) / 'timerslack_ns')
        attempts = []
        for path in candidates:
            record = _read_attribute(path)
            attempts.append(dict(path=str(path), **record))
            if record['available']:
                _require(re.fullmatch(r'\d+', record['value']), f'Invalid timer slack for TID {tid}')
                value = int(record['value'])
                _require(value == expected_ns, f'TID {tid} timer slack is {value} ns, expected {expected_ns} ns')
                item.update(available=True, value_ns=value, path=str(path), access=record['access'])
                break
        else:
            item.update(available=False, reason='timerslack_unavailable', attempts=attempts)
        observed.append(item)
    return dict(pid=pid, expected_ns=expected_ns, threads=observed,
                verified_tids=[r['tid'] for r in observed if r['available']],
                unavailable_tids=[r['tid'] for r in observed if not r['available']],
                all_readable=all(r['available'] for r in observed))


def capture_environment(cpu=2, *, variant=None):
    """Read environment without changing scheduler tunables or idle states."""
    kernel = os.uname().release
    variant = variant or kernel.rsplit('-', 1)[-1]
    _require(variant in VARIANT_SCHEDULER, 'Expected a CFS or EEVDF test kernel')
    _require(type(cpu) is int and cpu >= 0, 'CPU must be a nonnegative integer')
    idle_path = CPU_ROOT / f'cpu{cpu}' / 'cpuidle'
    idle = dict(path=str(idle_path), available=False, states=[])
    try:
        states = sorted((p for p in idle_path.iterdir() if re.fullmatch(r'state\d+', p.name)),
                        key=lambda p: int(p.name[5:]))
        idle['available'] = True
        idle['states'] = [dict(state=p.name, attributes={name: _read_attribute(p / name)
                          for name in IDLE_FIELDS}) for p in states]
    except FileNotFoundError:
        idle['reason'] = 'missing'
    except OSError as error:
        idle.update(reason='read_error', error=str(error), errno=error.errno)
    idle['driver'] = _read_attribute(CPU_ROOT / 'cpuidle/current_driver')
    idle['governor'] = _read_attribute(CPU_ROOT / 'cpuidle/current_governor_ro')
    if not idle['governor']['available']:
        idle['governor'] = _read_attribute(CPU_ROOT / 'cpuidle/current_governor')
    files = {name: _read_attribute(SCHED_ROOT / name)
             for name in (*COMMON_SCHEDULER, *VARIANT_SCHEDULER[variant])}
    return dict(schema_version=1, kernel=kernel, variant=variant, cpu=cpu,
                captured_unix=time.time(), cpu_online=_read_attribute(CPU_ROOT / 'online'),
                cpu_idle=idle, scheduler=dict(path=str(SCHED_ROOT),
                    available=any(record['available'] for record in files.values()), files=files))


def _same_attribute(before, after, label, *, features=False):
    _require(before['available'] == after['available'], f'{label} availability changed')
    if before['available']:
        a, b = before['value'], after['value']
        if features:
            a, b = sorted(a.split()), sorted(b.split())
        _require(a == b, f'{label} changed during the run')


def validate_environment(before, after):
    """Check stable controls; return idle counter deltas without treating them as configuration."""
    _require(before['schema_version'] == after['schema_version'] == 1, 'Unknown environment schema')
    for key in ('kernel', 'variant', 'cpu'):
        _require(before[key] == after[key], f'Environment {key} changed')
    _same_attribute(before['cpu_online'], after['cpu_online'], 'Online CPUs')
    variant = before['variant']
    required = ('features', 'tunable_scaling', *VARIANT_SCHEDULER[variant])
    for name in required:
        _require(before['scheduler']['files'][name]['available'] and after['scheduler']['files'][name]['available'],
                 f'Required scheduler setting {name} could not be recorded')
    _require(set(before['scheduler']['files']) == set(after['scheduler']['files']), 'Scheduler setting set changed')
    for name in before['scheduler']['files']:
        _same_attribute(before['scheduler']['files'][name], after['scheduler']['files'][name],
                        'Scheduler ' + name, features=name == 'features')
    a, b = before['cpu_idle'], after['cpu_idle']
    _require(a['available'] == b['available'], 'CPU idle interface availability changed')
    for name in ('driver', 'governor'):
        _same_attribute(a[name], b[name], 'Idle ' + name)
    old = {item['state']: item['attributes'] for item in a['states']}
    new = {item['state']: item['attributes'] for item in b['states']}
    _require(len(old) == len(a['states']) and len(new) == len(b['states']) and set(old) == set(new),
             'CPU idle state set changed')
    deltas = []
    for state in old:
        for field in IDLE_CONFIGURATION:
            _same_attribute(old[state][field], new[state][field], f'{state} {field}')
        delta = dict(state=state, name=old[state]['name'].get('value'), time_us=None, usage_count=None)
        for field, target in (('time', 'time_us'), ('usage', 'usage_count')):
            first, last = old[state][field], new[state][field]
            _require(first['available'] == last['available'], f'{state} {field} availability changed')
            if first['available']:
                _require(re.fullmatch(r'\d+', first['value']) and re.fullmatch(r'\d+', last['value']),
                         f'Invalid idle counter {state}/{field}')
                delta[target] = int(last['value']) - int(first['value'])
                _require(delta[target] >= 0, f'Idle counter {state}/{field} reset during the run')
        deltas.append(delta)
    return dict(stable=True, cpu_idle_available=a['available'], idle_deltas=deltas,
                idle_note='Idle counters describe the observed run interval; unavailable states are not inferred.')


def validate_run_environment(stage_directory):
    """Offline validation used by Experiment 1 analysis and frozen downloads."""
    directory = Path(stage_directory)
    metadata = json.loads((directory / 'metadata.json').read_text())
    _require(metadata.get('experiment') == 'experiment1', 'Not Experiment 1 environment evidence')
    before = json.loads((directory / 'environment-before.json').read_text())
    after = json.loads((directory / 'environment-after.json').read_text())
    _require(before['kernel'] == after['kernel'] == metadata['kernel'], 'Environment belongs to another kernel')
    _require(before['cpu'] == after['cpu'] == 2, 'Experiment 1 requires CPU 2 environment records')
    result = validate_environment(before, after)
    slack = metadata['timer_slack']
    _require(slack.get('requested_ns') == slack.get('applied_ns') == 1,
             'Experiment 1 launcher timer slack was not 1 ns')
    _require(type(slack.get('original_ns')) is int and slack['original_ns'] >= 0
             and slack.get('restored') is True and slack.get('restored_ns') == slack['original_ns'],
             'Launcher timer slack restoration was not verified')
    probe = metadata['timer_slack_threads']
    _require(probe['expected_ns'] == 1 and type(probe.get('pid')) is int and probe['pid'] > 0,
             'Invalid thread timer-slack verification')
    _require(metadata.get('pid', probe['pid']) == probe['pid'], 'Timer slack belongs to another process')
    expected = {thread['tid']: thread['name'] for thread in metadata['threads']}
    observations = {thread['tid']: thread for thread in probe['threads']}
    _require(expected and len(expected) == len(metadata['threads'])
             and len(observations) == len(probe['threads']) and set(observations) == set(expected),
             'Timer-slack observations do not match workload threads')
    verified, unavailable = [], []
    for tid, observation in observations.items():
        _require(observation['name'] == expected[tid] and observation['expected_ns'] == 1,
                 'Timer-slack thread identity differs')
        _require(type(observation['available']) is bool, 'Invalid timer-slack availability flag')
        if observation['available']:
            _require(observation.get('value_ns') == 1, 'Workload thread timer slack differs from 1 ns')
            verified.append(tid)
        else:
            _require(bool(observation.get('reason')) and 'value_ns' not in observation,
                     'Unavailable timer slack must not be reported as a measured value')
            unavailable.append(tid)
    _require(sorted(probe['verified_tids']) == sorted(verified)
             and sorted(probe['unavailable_tids']) == sorted(unavailable)
             and probe['all_readable'] is (not unavailable), 'Timer-slack verification summary differs')
    result.update(timer_slack_ns=1, verified_timer_slack_threads=len(verified),
                  unavailable_timer_slack_threads=len(unavailable),
                  timer_slack_note='Unreadable thread slack remains explicitly unverified; launcher inheritance was checked.')
    return result
