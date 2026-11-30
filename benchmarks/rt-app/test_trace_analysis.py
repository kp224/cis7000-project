"""Synthetic trace-evidence tests; these are not recorded benchmark measurements."""
import copy
import csv
import io
from pathlib import Path
import tempfile
import unittest

from artifacts import digest, read, save
from sweep import FIELDS, analyze_run, cases, file_hashes, make_config
import trace_analysis as analysis


def csv_text(observations):
    output = io.StringIO()
    writer = csv.DictWriter(output, analysis.CSV_COLUMNS)
    writer.writeheader()
    for kind, records in observations.items():
        for row in records:
            writer.writerow({key: '[NULL]' if value is None else value
                             for key, value in dict(record_type=kind, **row).items()})
    return output.getvalue()


def observation(**fields):
    result = {key: None for key in analysis.CSV_COLUMNS if key != 'record_type'}
    result.update(fields)
    return result


def write_valid_diagnostic(directory, plan=None, variant='eevdf', case=None):
    """Build checksum-consistent evidence for a zero-competitor unit-test case.

    Returns (plan, case, health). A supplied plan must contain a matching
    identity with settings['/sys/devices/system/cpu/online'] = '0,2'.
    """
    directory = Path(directory)
    directory.mkdir(parents=True)
    case = case or next(c for c in cases() if c['work_us'] == 1000 and c['period_us'] == 10000 and not c['workers'])
    assert case['workers'] == 0, 'Synthetic evidence helper supports zero competitors'
    tools = dict(schema_version=1, version='v59.1', platform='linux-amd64', tools={
        name: dict(url='https://example.invalid/' + name, sha256=('a' if name == 'tracebox' else 'b') * 64,
                   version='Perfetto v59.1 test') for name in ('tracebox', 'trace_processor_shell')})
    if plan is None:
        common = dict(hostname='node', settings={'/sys/devices/system/cpu/online': '0,2'},
                      rt_app_commit='rt-app', binary_sha256='binary', harness_sha256='saved-code',
                      normalized_kernel_config_sha256='config')
        plan = dict(hostname='node', harness_sha256='saved-code', calibration=19, identity=common,
                    tracing=dict(seconds=.03, tools=tools))
    tools = plan['tracing']['tools']
    common = dict(plan['identity'], kernel='6.6.0-cis7000-' + variant, variant=variant,
                  boot_id='boot1', cmdline='root=/dev/test', kind='diagnostic',
                  tools=tools, trace_seconds=plan['tracing']['seconds'])
    save(directory / 'context.json', common)
    save(directory / 'trace-tools.json', tools)
    completed = {'kind': 'diagnostic'}
    offset = 500_000_000
    for warmup, name in ((True, 'warmup'), (False, 'measured')):
        folder = directory / name
        folder.mkdir()
        config = make_config(case, plan['calibration'], warmup=warmup,
                             min_seconds=plan['tracing']['seconds'], min_jobs=1)
        save(folder / 'workload.json', config)
        count = config['tasks']['periodic']['loop']
        work, period = case['work_us'], case['period_us']
        base = 100_000 if warmup else 2_000_000
        rows = []
        for i in range(count):
            start = base + i * period
            rows.append([i, work // plan['calibration'], work, period, start, start + period,
                         i * period, period - work, work, period, 0])
        (folder / 'rt-app-periodic-0.log').write_text('# ' + ' '.join(FIELDS) + '\n' +
            ''.join(' '.join(map(str, row)) + '\n' for row in rows))
        (folder / 'console.log').write_text(f"pLoad = {plan['calibration']}ns\n")
        low, high = base * 1000, (base + count * period) * 1000
        metadata = dict(common, case=case, repeat=1, warmup=warmup, calibration=plan['calibration'],
                        min_seconds=plan['tracing']['seconds'], min_jobs=1, returncode=0,
                        config_sha256=digest(folder / 'workload.json'), instrumented=not warmup, uid=1000,
                        pid=40, threads=[dict(tid=42, name='periodic-0', affinity=[2], policy=0, nice=0,
                                             cgroup='same', autogroup='same')],
                        started_monotonic_ns=low-1_000_000, finished_monotonic_ns=high+1_000_000,
                        threads_verified_monotonic_ns=low,
                        started_boottime_ns=low-1_000_000+offset, finished_boottime_ns=high+1_000_000+offset,
                        threads_verified_boottime_ns=low+offset, started_unix=1000, finished_unix=1001)
        save(folder / 'metadata.json', metadata)
        completed[name] = analyze_run(folder)
    low += offset
    high += offset
    recorder = dict(status='complete', readiness='notify-fd', returncode=0,
                    cleanup_ok=True, instance_removed=True, trace_clock='boot',
                    ready_boottime_ns=low-2_000_000, stop_requested_boottime_ns=high+2_000_000,
                    finished_boottime_ns=high+3_000_000, instance_name='cis7000-test', watchdog_seconds=120,
                    tool_sha256=tools['tools']['tracebox']['sha256'],
                    global_before={'tracing_on': '0'}, global_after={'tracing_on': '0'})
    recorder.update(stop_method='trigger', stop_trigger='cis7000-test-stop',
                    owned_processes_reaped=True, socket_directory_removed=True,
                    services=[dict(name=name, pid=50+i, returncode=0, group_clean=True)
                              for i, name in enumerate(('traced', 'traced_probes', 'perfetto'))])
    config = analysis.build_trace_config(recorder['instance_name'], 120_000)
    (directory / 'trace-config.pbtxt').write_text(config)
    recorder['config_sha256'] = digest(directory / 'trace-config.pbtxt')
    save(directory / 'recorder-state.json', recorder)
    (directory / 'dmesg-before.txt').write_text('boot clean\n')
    (directory / 'dmesg-after.txt').write_text('boot clean\n')
    (directory / 'taint.txt').write_text('0\n')
    (directory / 'trace.pftrace').write_bytes(b'Synthetic unit-test trace evidence, not a real Perfetto recording.')
    observations = {kind: [] for kind in ('bounds', 'stat', 'thread', 'sched', 'runnable', 'exit')}
    observations['bounds'] = [observation(ts=low-3_000_000, dur=high-low+7_000_000)]
    for cpu in (0, 2):
        for counter in analysis.CPU_FOOTER:
            observations['stat'].append(observation(name=f'ftrace_cpu_{counter}_end', idx=cpu,
                                                   severity='info', value=100 if counter == 'read_events' else 0))
    for counter in ('bytes_overwritten', 'chunks_overwritten', 'chunks_discarded'):
        observations['stat'].append(observation(name='traced_buf_' + counter, idx=0, severity='info', value=0))
    observations['thread'] = [observation(name='periodic-0', tid=42, pid=40, utid=1, upid=1,
                                         start_ts=low-500_000, end_ts=None)]
    observations['sched'] = [observation(tid=42, pid=40, utid=1, upid=1, ts=low-500_000,
                                        dur=100_000, cpu=0, state='R'),
                             observation(tid=42, pid=40, utid=1, upid=1, ts=low,
                                         dur=high-low, cpu=2, state='X')]
    observations['exit'] = [observation(tid=42, ts=high+100_000)]
    query = analysis.query_text(metadata)
    (directory / 'trace-query.sql').write_text(query)
    (directory / 'trace-query.csv').write_text(csv_text(observations))
    health = dict(schema_version=1, kind='diagnostic', valid=True, errors=[], tools=tools,
                  trace_sha256=digest(directory / 'trace.pftrace'),
                  config_sha256=digest(directory / 'trace-config.pbtxt'),
                  query_sha256=digest(directory / 'trace-query.sql'), observations=observations,
                  validation=analysis.assess(directory, observations))
    assert health['validation']['valid'], health['validation']
    save(directory / 'trace-health.json', health)
    completed['trace_health'] = health
    completed['sha256'] = file_hashes(directory)
    save(directory / 'complete.json', completed)
    save(directory / 'state.json', {'status': 'complete'})
    return plan, case, health


class TraceAnalysisTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name) / 'diagnostic'
        self.plan, self.case, self.health = write_valid_diagnostic(self.directory)

    def test_private_config_is_bounded_and_does_not_filter_cross_cpu_wakeups(self):
        config = analysis.build_trace_config('cis7000-test', 120_000)
        self.assertIn('instance_name: "cis7000-test"', config)
        self.assertIn('compact_sched { enabled: false }', config)
        self.assertIn('fill_policy: DISCARD', config)
        self.assertIn('trigger_mode: STOP_TRACING', config)
        self.assertIn('name: "cis7000-test-stop"', config)
        self.assertNotIn('duration_ms:', config)
        self.assertNotIn('tracing_cpumask', config)
        self.assertNotIn('ftrace/print', config)
        for event in analysis.FTRACE_EVENTS:
            self.assertIn(event, config)
        for invalid in ('../root', 'hyp', 'x"\nduration_ms: 0'):
            with self.assertRaises(RuntimeError):
                analysis.build_trace_config(invalid, 120_000)

    def test_native_csv_null_and_integer_precision(self):
        observations = copy.deepcopy(self.health['observations'])
        observations['bounds'][0]['ts'] = 1234567890123456789
        self.assertEqual(analysis.parse_query(csv_text(observations)), observations)

    def test_valid_offline_trace_uses_exit_event_not_deferred_free(self):
        result = analysis.verify_trace(self.directory, self.plan, 'eevdf', self.case)
        self.assertEqual(result['kind'], 'diagnostic')
        self.assertTrue(result['validation']['valid'])
        self.assertNotIn('p99_us', result)
        self.assertIsNone(self.health['observations']['thread'][0]['end_ts'])

    def test_loss_is_rejected_even_if_stat_severity_is_info(self):
        for counter in ('ftrace_cpu_overrun_end', 'traced_buf_chunks_overwritten', 'traced_buf_chunks_discarded'):
            observations = copy.deepcopy(self.health['observations'])
            row = next(s for s in observations['stat'] if s['name'] == counter)
            row['value'] = 1
            result = analysis.assess(self.directory, observations)
            self.assertFalse(result['valid'])
            self.assertTrue(any(counter in error for error in result['errors']))

    def test_missing_ftrace_footer_is_rejected(self):
        observations = copy.deepcopy(self.health['observations'])
        observations['stat'] = [s for s in observations['stat'] if s['idx'] != 2]
        self.assertFalse(analysis.assess(self.directory, observations)['valid'])

    def test_missing_workload_exit_is_rejected(self):
        observations = copy.deepcopy(self.health['observations'])
        observations['exit'] = []
        self.assertFalse(analysis.assess(self.directory, observations)['valid'])

    def test_unused_proc_snapshot_thread_is_not_a_second_workload_lifetime(self):
        observations = copy.deepcopy(self.health['observations'])
        ghost = dict(observations['thread'][0], utid=999, start_ts=None)
        observations['thread'].append(ghost)
        self.assertTrue(analysis.assess(self.directory, observations)['valid'])

    def test_trace_bounds_need_only_cover_events_not_parent_bookkeeping(self):
        observations = copy.deepcopy(self.health['observations'])
        first = observations['thread'][0]['start_ts']
        last = observations['exit'][0]['ts']
        observations['bounds'][0].update(ts=first, dur=last-first)
        self.assertTrue(analysis.assess(self.directory, observations)['valid'])
        observations['bounds'][0]['dur'] -= 20_000_000
        self.assertFalse(analysis.assess(self.directory, observations)['valid'])

    def test_preempted_runnable_time_is_reported_separately(self):
        observations = copy.deepcopy(self.health['observations'])
        low = observations['sched'][1]['ts']
        observations['runnable'] = [observation(tid=42, pid=40, utid=1, upid=1,
                                                ts=low+1_000_000, dur=100_000, state='R'),
                                     observation(tid=42, pid=40, utid=1, upid=1,
                                                ts=low+2_000_000, dur=200_000, state='R+')]
        result = analysis.assess(self.directory, observations)
        self.assertTrue(result['valid'])
        metrics = result['thread_metrics'][0]
        self.assertEqual(metrics['runnable']['total_ns'], 100_000)
        self.assertEqual(metrics['preempted_runnable']['total_ns'], 200_000)

    def test_initial_cpu0_startup_is_allowed_but_post_affinity_cpu0_is_not(self):
        self.assertTrue(analysis.assess(self.directory, self.health['observations'])['valid'])
        observations = copy.deepcopy(self.health['observations'])
        observations['sched'][1]['cpu'] = 0
        self.assertFalse(analysis.assess(self.directory, observations)['valid'])

    def test_recording_must_bracket_the_workload_and_preserve_global_state(self):
        original = read(self.directory / 'recorder-state.json')
        for change in ({'ready_boottime_ns': original['stop_requested_boottime_ns']},
                       {'global_after': {'tracing_on': '1'}}, {'cleanup_ok': False}):
            save(self.directory / 'recorder-state.json', dict(original, **change))
            self.assertFalse(analysis.assess(self.directory, self.health['observations'])['valid'])

    def test_clock_discontinuity_is_rejected(self):
        metadata = read(self.directory / 'measured/metadata.json')
        metadata['finished_boottime_ns'] += 10_000_000
        save(self.directory / 'measured/metadata.json', metadata)
        self.assertFalse(analysis.assess(self.directory, self.health['observations'])['valid'])

    def test_native_trace_corruption_and_changed_plan_are_rejected(self):
        with self.assertRaises(RuntimeError):
            analysis.verify_trace(self.directory, dict(self.plan, calibration=99), 'eevdf', self.case)
        (self.directory / 'trace.pftrace').write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError, 'checksum'):
            analysis.verify_trace(self.directory, self.plan, 'eevdf', self.case)


if __name__ == '__main__':
    unittest.main()
