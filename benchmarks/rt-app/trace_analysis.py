"""Pinned Perfetto query execution and offline validation of diagnostic traces.

The Mac downloader rechecks the saved observations and checksums with this
frozen Python module. Native trace parsing takes place on the Linux node.
"""
from kernel_series import SERIES, kernel_release, kernels, grub_entry

import csv
import io
import math
from pathlib import Path
import re
import subprocess

from artifacts import digest, read, require
from protocol import identity
from sweep import FIELDS, analyze_run, file_hashes
from trace_tools import portable_tools

ASSETS = Path(__file__).resolve().parent / 'tracing'
FTRACE_EVENTS = (
    'sched/sched_switch', 'sched/sched_waking', 'sched/sched_wakeup',
    'sched/sched_wakeup_new', 'sched/sched_process_exit', 'sched/sched_process_free',
    'task/task_newtask', 'task/task_rename',
)
CSV_COLUMNS = ('record_type', 'name', 'idx', 'severity', 'value', 'tid', 'pid',
               'utid', 'upid', 'ts', 'dur', 'cpu', 'state', 'start_ts', 'end_ts')
INTEGER_COLUMNS = {'idx', 'value', 'tid', 'pid', 'utid', 'upid', 'ts', 'dur',
                   'cpu', 'start_ts', 'end_ts'}
LOSS_STATS = {
    'traced_buf_bytes_overwritten', 'traced_buf_chunks_overwritten',
    'traced_buf_chunks_discarded', 'traced_buf_trace_writer_packet_loss',
    'ftrace_setup_errors', 'compact_sched_switch_skipped', 'compact_sched_waking_skipped',
}
CPU_LOSS = re.compile(r'^ftrace_cpu_(overrun|commit_overrun|dropped_events)_(begin|end|delta)$')
CPU_FOOTER = ('read_events', 'overrun', 'commit_overrun', 'dropped_events')
CLOCK_TOLERANCE_NS = 1_000_000


def build_trace_config(instance_name, watchdog_ms):
    require(re.fullmatch(r'[A-Za-z0-9_-]{1,64}', instance_name)
            and instance_name not in ('hyp', 'hypervisor'), 'Invalid private tracefs instance name')
    require(type(watchdog_ms) is int and 1000 <= watchdog_ms <= 86_400_000,
            'Trace watchdog must be between one second and one day')
    return (ASSETS / 'scheduler.pbtxt').read_text().replace(
        '@INSTANCE_NAME@', instance_name).replace('@DURATION_MS@', str(watchdog_ms))


def query_text(metadata):
    pid = metadata['pid']
    tids = [thread['tid'] for thread in metadata['threads']]
    require(type(pid) is int and pid > 0 and tids and len(set(tids)) == len(tids)
            and all(type(tid) is int and tid > 0 for tid in tids), 'Invalid workload PID/TIDs')
    return (ASSETS / 'scheduler.sql').read_text().replace('@PID@', str(pid)).replace(
        '@TIDS@', ','.join(str(tid) for tid in sorted(tids)))


def parse_query(text):
    reader = csv.DictReader(io.StringIO(text))
    require(tuple(reader.fieldnames or ()) == CSV_COLUMNS, 'Unexpected trace-processor CSV columns')
    observations = {name: [] for name in ('bounds', 'stat', 'thread', 'sched', 'runnable', 'exit')}
    for row in reader:
        require(None not in row and all(value is not None for value in row.values()), 'Malformed query CSV row')
        kind = row.pop('record_type')
        require(kind in observations, 'Unknown query record type')
        parsed = {}
        for key, value in row.items():
            if value in ('[NULL]', ''):
                parsed[key] = None
            elif key in INTEGER_COLUMNS:
                require(re.fullmatch(r'-?\d+', value), f'Invalid integer column {key}')
                parsed[key] = int(value)
            else:
                parsed[key] = value
        observations[kind].append(parsed)
    return observations


def cpu_list(text):
    cpus = set()
    for item in text.split(','):
        low, separator, high = item.partition('-')
        cpus.update(range(int(low), int(high if separator else low) + 1))
    return cpus


def log_intervals(directory, metadata):
    """Return each thread's CLOCK_MONOTONIC interval in nanoseconds."""
    result = {}
    for thread in metadata['threads']:
        path = directory / 'measured' / f"rt-app-{thread['name']}.log"
        with path.open() as source:
            require(source.readline().lstrip('#').split() == FIELDS, 'Unexpected rt-app log header')
            first = last = None
            for line in source:
                values = line.split()
                require(len(values) == len(FIELDS), 'Malformed rt-app log')
                row = dict(zip(FIELDS, map(int, values)))
                if first is None:
                    first = row['start']
                last = row['end']
        require(first is not None and last > first, 'Empty rt-app diagnostic interval')
        result[thread['tid']] = (first * 1000, last * 1000)
    return result


def distribution(values):
    values = sorted(values)
    if not values:
        return dict(count=0, total_ns=0, p50_ns=None, p99_ns=None, max_ns=None)
    return dict(count=len(values), total_ns=sum(values),
                p50_ns=values[(len(values) - 1) // 2],
                p99_ns=values[(99 * len(values) + 99) // 100 - 1], max_ns=values[-1])


def assess(directory, observations):
    """Recompute acceptance and scheduler metrics from saved query observations."""
    directory = Path(directory)
    metadata = read(directory / 'measured/metadata.json')
    recorder = read(directory / 'recorder-state.json')
    context = read(directory / 'context.json')
    errors = []

    def check(condition, message):
        if not condition:
            errors.append(message)

    check(recorder.get('status') == 'complete' and recorder.get('readiness') == 'notify-fd'
          and recorder.get('returncode') == 0 and recorder.get('cleanup_ok') is True
          and recorder.get('instance_removed') is True, 'Recorder exit/tracefs cleanup failed')
    check(recorder.get('global_before') is not None
          and recorder.get('global_before') == recorder.get('global_after'), 'Global tracefs state changed')
    check(recorder.get('stop_method') == 'trigger'
          and recorder.get('stop_trigger') == recorder.get('instance_name', '') + '-stop',
          'Recorder did not use the configured stop trigger')
    check(recorder.get('owned_processes_reaped') is True
          and recorder.get('socket_directory_removed') is True, 'Recorder services or sockets were not cleaned up')
    services = recorder.get('services', [])
    check(len(services) == 3 and {service.get('name') for service in services}
          == {'traced', 'traced_probes', 'perfetto'}
          and len({service.get('pid') for service in services}) == 3
          and all(service.get('group_clean') is True and type(service.get('pid')) is int
                  and service['pid'] > 0 and type(service.get('returncode')) is int
                  for service in services), 'Recorder service cleanup evidence is incomplete')
    check(any(service.get('name') == 'perfetto' and service.get('returncode') == 0
              for service in services), 'Perfetto consumer did not exit successfully')
    check(recorder.get('trace_clock') == 'boot', 'Recorder did not use the boot clock')
    ready, stop, finished = (recorder[key] for key in
                            ('ready_boottime_ns', 'stop_requested_boottime_ns', 'finished_boottime_ns'))
    start, end, verified = (metadata[key] for key in
                           ('started_boottime_ns', 'finished_boottime_ns', 'threads_verified_boottime_ns'))
    check(0 < ready <= start <= verified <= end <= stop <= finished,
          'Recorder did not bracket the complete workload')
    start_offset = start - metadata['started_monotonic_ns']
    end_offset = end - metadata['finished_monotonic_ns']
    verified_offset = verified - metadata['threads_verified_monotonic_ns']
    check(max(start_offset, end_offset, verified_offset) - min(start_offset, end_offset, verified_offset)
          <= CLOCK_TOLERANCE_NS, 'Clock offsets changed during the diagnostic')
    offset = (start_offset + end_offset) // 2

    bounds = observations['bounds']
    check(len(bounds) == 1, 'Missing or duplicate trace bounds')
    trace_start = bounds[0]['ts'] if len(bounds) == 1 else 0
    trace_end = trace_start + bounds[0]['dur'] if len(bounds) == 1 else 0
    # trace_bounds describes imported events, not the recorder's wall-clock span.
    # Parent bookkeeping may precede the first fork or follow the last exit.
    # Actual thread births/exits and raw log intervals prove workload coverage.
    check(trace_start > 0 and trace_end > trace_start, 'Trace has invalid or empty bounds')

    stats = observations['stat']
    lookup = {(row['name'], row['idx']): row['value'] for row in stats}
    check(len(lookup) == len(stats), 'Duplicate trace statistics')
    for row in stats:
        bad = (row['severity'] in ('error', 'data_loss') or row['name'] in LOSS_STATS
               or CPU_LOSS.fullmatch(row['name'] or ''))
        check(not bad or row['value'] == 0,
              f"Trace loss/error: {row['name']}[{row['idx']}]={row['value']}")
    online = cpu_list(context['settings']['/sys/devices/system/cpu/online'])
    check(2 in online, 'Workload CPU was offline')
    for cpu in sorted(online):
        for name in CPU_FOOTER:
            check((f'ftrace_cpu_{name}_end', cpu) in lookup,
                  f'Missing end-of-trace {name} stats for CPU {cpu}')
    for name in ('traced_buf_bytes_overwritten', 'traced_buf_chunks_overwritten', 'traced_buf_chunks_discarded'):
        check((name, 0) in lookup, f'Missing central-buffer footer: {name}')

    intervals = log_intervals(directory, metadata)
    metrics = []
    for expected in metadata['threads']:
        tid = expected['tid']
        low, high = (value + offset for value in intervals[tid])
        # /proc scraping can introduce an empty historical row before task_newtask
        # establishes the real lifetime. Only an executing lifetime can match.
        matching = [row for row in observations['thread']
                    if row['tid'] == tid and row['pid'] == metadata['pid']
                    and any(s['utid'] == row['utid'] and s['ts'] < high
                            and (s['dur'] < 0 or s['ts'] + s['dur'] > low)
                            for s in observations['sched'])]
        check(len(matching) == 1, f'Missing or ambiguous thread identity for TID {tid}')
        if len(matching) != 1:
            continue
        thread = matching[0]
        check(thread['name'] == expected['name'], f'Thread name mismatch for TID {tid}')
        check(start - CLOCK_TOLERANCE_NS <= low < high <= end + CLOCK_TOLERANCE_NS,
              f'Raw log lies outside the captured workload for TID {tid}')
        check(trace_start <= low + CLOCK_TOLERANCE_NS and trace_end >= high - CLOCK_TOLERANCE_NS,
              f'Trace does not cover the raw log interval for TID {tid}')
        check(thread['start_ts'] is not None and trace_start <= thread['start_ts'] <= low + CLOCK_TOLERANCE_NS,
              f'Thread birth missing or late for TID {tid}')
        exits = [row['ts'] for row in observations['exit'] if row['tid'] == tid]
        check(len(exits) == 1 and high - CLOCK_TOLERANCE_NS <= exits[0] <= trace_end,
              f'Thread exit missing or outside the trace for TID {tid}')
        slices = [row for row in observations['sched'] if row['utid'] == thread['utid']]
        check(bool(slices) and all(row['dur'] >= 0 for row in slices), f'Incomplete scheduling slices for TID {tid}')
        on_cpu = 0
        for row in slices:
            overlap = max(0, min(row['ts'] + row['dur'], high) - max(row['ts'], low))
            on_cpu += overlap
            pinned_low = max(low + CLOCK_TOLERANCE_NS, verified)
            pinned_overlap = max(0, min(row['ts'] + row['dur'], high - CLOCK_TOLERANCE_NS)
                                 - max(row['ts'], pinned_low))
            check(not pinned_overlap or row['cpu'] == 2, f'TID {tid} ran outside CPU 2 after affinity verification')
        check(on_cpu > 0, f'No observed workload execution for TID {tid}')
        runnable = {'R': [], 'R+': []}
        for row in observations['runnable']:
            if row['utid'] != thread['utid']:
                continue
            check(row['dur'] >= 0, f'Incomplete runnable interval for TID {tid}')
            overlap = max(0, min(row['ts'] + row['dur'], high) - max(row['ts'], low))
            if overlap:
                runnable[row['state']].append(overlap)
        metrics.append(dict(tid=tid, name=expected['name'], interval_ns=high-low,
                            on_cpu_ns=on_cpu, runnable=distribution(runnable['R']),
                            preempted_runnable=distribution(runnable['R+'])))
    return dict(valid=not errors, errors=errors, trace_bounds_ns=[trace_start, trace_end],
                clock_offset_ns=offset, clock_tolerance_ns=CLOCK_TOLERANCE_NS,
                thread_metrics=metrics,
                metric_note='Runnable durations are diagnostic scheduler waits; R+ includes preemption. '
                            'These are not rt-app scheduled-release-to-completion latency.')


def analyze_trace(directory, tools_manifest):
    """Parse on the node and return an inspectable health report, including failures."""
    directory = Path(directory)
    metadata = read(directory / 'measured/metadata.json')
    tool = tools_manifest['tools']['trace_processor_shell']
    require(digest(tool['path']) == tool['sha256'], 'Trace processor binary changed')
    query = query_text(metadata)
    query_path = directory / 'trace-query.sql'
    query_path.write_text(query)
    csv_path = directory / 'trace-query.csv'
    with csv_path.open('w') as output, (directory / 'trace-processor.log').open('w') as log:
        result = subprocess.run([tool['path'], 'query', '--format', 'csv', '--no-agent',
                                 '-f', str(query_path), str(directory / 'trace.pftrace')],
                                stdout=output, stderr=log, timeout=180)
    require(result.returncode == 0, 'Trace processor failed; inspect trace-processor.log')
    observations = parse_query(csv_path.read_text())
    validation = assess(directory, observations)
    return dict(schema_version=1, kind='diagnostic', valid=validation['valid'],
                errors=validation['errors'], tools=portable_tools(tools_manifest),
                trace_sha256=digest(directory / 'trace.pftrace'),
                config_sha256=digest(directory / 'trace-config.pbtxt'),
                query_sha256=digest(query_path), observations=observations,
                validation=validation)


def verify_trace(directory, plan, variant, case):
    """Validate a completed diagnostic without executing native tools on the laptop."""
    directory = Path(directory)
    complete = read(directory / 'complete.json')
    require(complete.get('kind') == 'diagnostic', 'Expected a diagnostic completion record')
    require(file_hashes(directory) == complete['sha256'], 'Diagnostic file checksum mismatch')
    require(read(directory / 'state.json')['status'] == 'complete', 'Diagnostic worker did not complete')
    ctx = read(directory / 'context.json')
    require(identity(ctx) == plan['identity'] and ctx['kernel'] == kernel_release(plan.get('series', '6.6'), variant),
            'Diagnostic identity differs from plan')
    require(ctx.get('experiment', 'sweep') == plan.get('experiment', 'sweep'), 'Diagnostic experiment differs')
    require(ctx.get('kind') == 'diagnostic' and ctx.get('trace_seconds') == plan['tracing']['seconds']
            and ctx.get('tools') == plan['tracing']['tools'], 'Diagnostic context provenance differs')
    require((directory / 'taint.txt').read_text().strip() == '0'
            and (directory / 'dmesg-before.txt').read_bytes() == (directory / 'dmesg-after.txt').read_bytes(),
            'Diagnostic kernel logs or taint changed')
    uid = None
    for name in ('warmup', 'measured'):
        metadata = read(directory / name / 'metadata.json')
        expected = dict(case=case, calibration=plan['calibration'], min_seconds=plan['tracing']['seconds'],
                        min_jobs=1, repeat=1, warmup=name == 'warmup', kind='diagnostic',
                        kernel=kernel_release(plan.get('series', '6.6'), variant), variant=variant,
                        hostname=plan['hostname'], harness_sha256=plan['harness_sha256'])
        if plan.get('experiment'):
            expected['experiment'] = plan['experiment']
        require(all(metadata.get(key) == value for key, value in expected.items()),
                f'{name} diagnostic metadata differs from plan')
        require(metadata.get('instrumented') is (name == 'measured')
                and metadata.get('tools') == plan['tracing']['tools']
                and type(metadata.get('uid')) is int and metadata['uid'] > 0,
                f'{name} diagnostic instrumentation, tools, or user differs')
        require(uid is None or uid == metadata['uid'], 'Diagnostic user changed between stages')
        uid = metadata['uid']
        require(analyze_run(directory / name) == complete[name], 'Diagnostic raw analysis differs')
    health = read(directory / 'trace-health.json')
    tools = read(directory / 'trace-tools.json')
    recorder = read(directory / 'recorder-state.json')
    require(health['schema_version'] == 1 and health['kind'] == 'diagnostic', 'Unsupported trace health format')
    require(tools == plan['tracing']['tools'] == health['tools'], 'Diagnostic tools differ from plan')
    require(recorder['tool_sha256'] == tools['tools']['tracebox']['sha256'], 'Recorder checksum differs')
    require(recorder['config_sha256'] == health['config_sha256'] == digest(directory / 'trace-config.pbtxt'),
            'Trace configuration checksum differs')
    expected_config = build_trace_config(recorder['instance_name'], math.ceil(recorder['watchdog_seconds'] * 1000))
    require((directory / 'trace-config.pbtxt').read_text() == expected_config, 'Trace configuration changed')
    require(health['trace_sha256'] == digest(directory / 'trace.pftrace'), 'Trace checksum differs')
    require((directory / 'trace-query.sql').read_text() == query_text(read(directory / 'measured/metadata.json')),
            'Trace query changed')
    require(health['query_sha256'] == digest(directory / 'trace-query.sql'), 'Trace query checksum differs')
    require(parse_query((directory / 'trace-query.csv').read_text()) == health['observations'],
            'Saved trace observations changed')
    validation = assess(directory, health['observations'])
    require(validation == health['validation'] and health['valid'] is True
            and validation['valid'] is True and health['errors'] == [], 'Trace health validation failed')
    require(complete['trace_health'] == health, 'Completion trace health differs')
    return dict(kind='diagnostic', variant=variant, case=case, trace_file='trace.pftrace',
                trace_sha256=health['trace_sha256'], validation=validation,
                rt_app_completed_jobs=complete['measured']['completed'])
