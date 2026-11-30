"""Experiment 1 environment checks without requiring a test node."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import experiment1_environment as environment


def environment_fixture(variant='eevdf'):
    def attribute(value):
        return dict(available=True, value=str(value), access='direct')
    fields = {name: attribute(value) for name, value in dict(
        name='C1', desc='Synthetic idle state', disable=0, latency=2, residency=2, time=100, usage=10).items()}
    scheduler = {name: attribute('NO_HRTICK WAKEUP_PREEMPTION' if name == 'features' else 1)
                 for name in (*environment.COMMON_SCHEDULER, *environment.VARIANT_SCHEDULER[variant])}
    return dict(schema_version=1, kernel='6.6.0-cis7000-' + variant, variant=variant, cpu=2,
                captured_unix=1000, cpu_online=attribute('0-9,11-15'),
                cpu_idle=dict(path='/synthetic/cpu2/cpuidle', available=True,
                              driver=attribute('test_idle'), governor=attribute('test_governor'),
                              states=[dict(state='state0', attributes=fields)]),
                scheduler=dict(path='/synthetic/sched', available=True, files=scheduler))


def write_valid_run_environment(directory, variant=None):
    """Add valid synthetic environment records to an existing stage fixture."""
    directory = Path(directory)
    metadata_path = directory / 'metadata.json'
    metadata = json.loads(metadata_path.read_text())
    variant = variant or metadata['variant']
    before = environment_fixture(variant)
    after = copy.deepcopy(before)
    after['captured_unix'] += 1
    after['cpu_idle']['states'][0]['attributes']['time']['value'] = '130'
    after['cpu_idle']['states'][0]['attributes']['usage']['value'] = '12'
    (directory / 'environment-before.json').write_text(json.dumps(before))
    (directory / 'environment-after.json').write_text(json.dumps(after))
    pid = metadata.setdefault('pid', 40)
    for index, thread in enumerate(metadata['threads']):
        thread.setdefault('tid', 42 + index)
    readings = [dict(tid=thread['tid'], name=thread['name'], available=True,
                     expected_ns=1, value_ns=1, access='direct', path=f"/proc/{thread['tid']}/timerslack_ns")
                for thread in metadata['threads']]
    metadata.update(experiment='experiment1',
        timer_slack=dict(original_ns=50000, requested_ns=1, applied_ns=1, restored=True, restored_ns=50000),
        timer_slack_threads=dict(pid=pid, expected_ns=1, threads=readings,
            verified_tids=[thread['tid'] for thread in readings], unavailable_tids=[], all_readable=True))
    metadata_path.write_text(json.dumps(metadata))
    return before, after


class TimerSlackTest(unittest.TestCase):
    def test_applies_and_restores_after_body_failure(self):
        current = [50000]
        evidence = None
        with patch.object(environment, 'get_timer_slack', side_effect=lambda: current[0]), \
             patch.object(environment, 'set_timer_slack', side_effect=lambda value: current.__setitem__(0, value)):
            with self.assertRaisesRegex(ValueError, 'workload failed'):
                with environment.timer_slack(1) as evidence:
                    self.assertEqual(current[0], 1)
                    raise ValueError('workload failed')
        self.assertEqual(current[0], 50000)
        self.assertTrue(evidence['restored'])
        self.assertEqual(evidence['restored_ns'], 50000)

    def test_restore_mismatch_is_a_failure(self):
        with patch.object(environment, 'get_timer_slack', side_effect=[50000, 1, 2]), \
             patch.object(environment, 'set_timer_slack'):
            with self.assertRaisesRegex(RuntimeError, 'could not be restored'):
                with environment.timer_slack(1):
                    pass

    def test_proc_tid_fallback_and_unavailable_are_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = root / '40/task/42'
            task.mkdir(parents=True)
            (task / 'status').write_text('Name:\tperiodic-0\nTgid:\t40\n')
            (root / '42').mkdir()
            (root / '42/timerslack_ns').write_text('1\n')
            with patch.object(environment, 'PROC_ROOT', root):
                report = environment.verify_thread_timer_slack(40, [dict(tid=42, name='periodic-0')])
                self.assertEqual(report['verified_tids'], [42])
                self.assertTrue(report['threads'][0]['path'].endswith('/42/timerslack_ns'))
                (root / '42/timerslack_ns').unlink()
                report = environment.verify_thread_timer_slack(40, [dict(tid=42, name='periodic-0')])
                self.assertFalse(report['all_readable'])
                self.assertEqual(report['unavailable_tids'], [42])

    def test_readable_mismatch_and_wrong_tgid_are_rejected(self):
        for tgid, value, message in [(40, '50000', 'expected 1'), (41, '1', 'different process')]:
            def reader(path, **kwargs):
                return dict(available=True, value=f'Tgid:\t{tgid}' if path.name == 'status' else value, access='direct')
            with patch.object(environment, '_read_attribute', side_effect=reader), self.assertRaisesRegex(RuntimeError, message):
                environment.verify_thread_timer_slack(40, [dict(tid=42, name='periodic-0')])

    @unittest.skipUnless(sys.platform == 'linux', 'Linux prctl inheritance test')
    def test_native_fork_exec_and_thread_inherit_one_nanosecond(self):
        original = environment.get_timer_slack()
        script = ('import ctypes,json,threading; c=ctypes.CDLL(None); values=[c.prctl(30,0,0,0,0)]; '
                  't=threading.Thread(target=lambda: values.append(c.prctl(30,0,0,0,0))); '
                  't.start(); t.join(); print(json.dumps(values))')
        with environment.timer_slack(1) as record:
            values = json.loads(subprocess.check_output([sys.executable, '-B', '-c', script], text=True))
            self.assertEqual(values, [1, 1])
        self.assertEqual(environment.get_timer_slack(), original)
        self.assertTrue(record['restored'])


class EnvironmentTest(unittest.TestCase):
    def test_offline_stage_checks_slack_and_environment_without_sysfs(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            metadata = dict(kernel='6.6.0-cis7000-eevdf', variant='eevdf',
                            threads=[dict(tid=42, name='periodic-0')])
            (folder / 'metadata.json').write_text(json.dumps(metadata))
            write_valid_run_environment(folder)
            report = environment.validate_run_environment(folder)
            self.assertEqual(report['timer_slack_ns'], 1)
            self.assertEqual(report['verified_timer_slack_threads'], 1)
            self.assertEqual(report['idle_deltas'][0]['time_us'], 30)
            metadata = json.loads((folder / 'metadata.json').read_text())
            metadata['timer_slack_threads']['threads'][0]['value_ns'] = 50000
            (folder / 'metadata.json').write_text(json.dumps(metadata))
            with self.assertRaisesRegex(RuntimeError, 'differs from 1 ns'):
                environment.validate_run_environment(folder)

    def test_unreadable_thread_is_not_claimed_as_verified_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            metadata = dict(kernel='6.6.0-cis7000-cfs', variant='cfs',
                            threads=[dict(tid=42, name='periodic-0')])
            (folder / 'metadata.json').write_text(json.dumps(metadata))
            write_valid_run_environment(folder)
            metadata = json.loads((folder / 'metadata.json').read_text())
            probe = metadata['timer_slack_threads']
            probe.update(threads=[dict(tid=42, name='periodic-0', expected_ns=1,
                                       available=False, reason='permission')],
                         verified_tids=[], unavailable_tids=[42], all_readable=False)
            (folder / 'metadata.json').write_text(json.dumps(metadata))
            result = environment.validate_run_environment(folder)
            self.assertEqual(result['verified_timer_slack_threads'], 0)
            self.assertEqual(result['unavailable_timer_slack_threads'], 1)

    def test_privileged_read_fallback_preserves_access_provenance(self):
        with patch.object(Path, 'read_text', side_effect=PermissionError('denied')), \
             patch.object(environment.subprocess, 'run', return_value=SimpleNamespace(
                 returncode=0, stdout='1\n', stderr='')) as command:
            record = environment._read_attribute(Path('/proc/42/timerslack_ns'))
        self.assertEqual(record, dict(available=True, value='1', access='sudo'))
        self.assertEqual(command.call_args.args[0], ['sudo', '-n', 'cat', '--', '/proc/42/timerslack_ns'])

    def test_idle_counters_can_increase_but_settings_cannot_change(self):
        before = environment_fixture()
        after = copy.deepcopy(before)
        after['cpu_idle']['states'][0]['attributes']['time']['value'] = '150'
        after['cpu_idle']['states'][0]['attributes']['usage']['value'] = '13'
        result = environment.validate_environment(before, after)
        self.assertEqual(result['idle_deltas'][0]['time_us'], 50)
        self.assertEqual(result['idle_deltas'][0]['usage_count'], 3)
        after['scheduler']['files']['base_slice_ns']['value'] = '99'
        with self.assertRaisesRegex(RuntimeError, 'base_slice_ns changed'):
            environment.validate_environment(before, after)

    def test_idle_disable_change_and_counter_reset_are_rejected(self):
        for name, value in [('disable', '1'), ('time', '1')]:
            before = environment_fixture()
            after = copy.deepcopy(before)
            after['cpu_idle']['states'][0]['attributes'][name]['value'] = value
            with self.assertRaises(RuntimeError):
                environment.validate_environment(before, after)

    def test_missing_cpuidle_is_recorded_without_inventing_states(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'cpu').mkdir()
            (root / 'sched').mkdir()
            for name in (*environment.COMMON_SCHEDULER, *environment.VARIANT_SCHEDULER['cfs']):
                (root / 'sched' / name).write_text('1')
            with patch.object(environment, 'CPU_ROOT', root / 'cpu'), \
                 patch.object(environment, 'SCHED_ROOT', root / 'sched'), \
                 patch.object(environment.os, 'uname', return_value=SimpleNamespace(release='6.6.0-cis7000-cfs')):
                snapshot = environment.capture_environment()
            self.assertFalse(snapshot['cpu_idle']['available'])
            self.assertEqual(snapshot['cpu_idle']['reason'], 'missing')
            self.assertEqual(snapshot['cpu_idle']['states'], [])
            self.assertTrue(environment.validate_environment(snapshot, snapshot)['stable'])

    def test_required_scheduler_settings_must_be_available(self):
        before = environment_fixture()
        before['scheduler']['files']['features'] = dict(available=False, reason='permission')
        with self.assertRaisesRegex(RuntimeError, 'could not be recorded'):
            environment.validate_environment(before, before)


if __name__ == '__main__':
    unittest.main()
