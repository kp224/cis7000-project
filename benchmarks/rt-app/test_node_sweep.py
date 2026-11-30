"""Recovery and export tests using real synthetic rt-app logs, without rebooting."""
import argparse
from datetime import datetime
from contextlib import ExitStack
import fcntl
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import fetch_results
import node_sweep as node
import run_sweep_case
from protocol import identity
from sweep import analyze_run, code_hash, file_hashes
import test_fixtures as fixtures


class NodeFixture:
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.output = Path(temporary.name) / 'data'
        self.output.mkdir()
        self.fixture = fixtures.SyntheticLogs()
        template = Path(temporary.name) / 'template'
        case = self.fixture.write_completed_case(template)
        context = node.read(template / 'context.json')
        self.plan = dict(controller='node_sweep', schema_version=1, dataset='data',
                         root='/project', output='/project/results/data',
                         hostname='node', identity=identity(context),
                         harness_sha256='saved-code', cases=[case], repeats=2, seed=7000,
                         calibration=19, min_seconds=.02, min_jobs=12,
                         allocation_expiration='2090-01-01T00:00:00+00:00',
                         allocation_deadline=datetime.fromisoformat('2090-01-01T00:00:00+00:00').timestamp(),
                         deadline=datetime.fromisoformat('2090-01-01T00:00:00+00:00').timestamp() - 3600,
                         download_margin_minutes=60,
                         min_free_bytes=1024, machine={})
        node.save(self.output / 'plan.json', self.plan)
        node.save(self.output / 'completed.json', {})
        node.save(self.output / 'progress.json', dict(status='ready', completed=0, expected=4))
        self.current = dict(boot='boot1', kernel='6.6.0-cis7000-eevdf')
        self.launches = []

    def write_case(self, plan, output, relative, variant, repeat, case, lock_fd):
        folder = output / relative
        self.fixture.write_completed_case(folder, variant=variant)
        common = node.read(folder / 'context.json')
        common['harness_sha256'] = plan['harness_sha256']
        common['boot_id'] = self.current['boot']
        node.save(folder / 'context.json', common)
        results = {}
        for name in ('warmup', 'measured'):
            metadata = node.read(folder / name / 'metadata.json')
            metadata.update(common, repeat=repeat)
            node.save(folder / name / 'metadata.json', metadata)
            results[name] = analyze_run(folder / name)
        results['sha256'] = file_hashes(folder)
        node.save(folder / 'complete.json', results)
        node.save(folder / 'state.json', dict(status='complete'))
        self.launches.append((variant, repeat))

    def environment(self):
        stack = ExitStack()
        stack.enter_context(patch.object(node, 'validate_plan'))
        stack.enter_context(patch.object(node, 'wait_for_boot_identity'))
        stack.enter_context(patch.object(node, 'boot_checks'))
        stack.enter_context(patch.object(node, 'boot_id', side_effect=lambda: self.current['boot']))
        stack.enter_context(patch.object(node.os, 'uname', side_effect=lambda:
            SimpleNamespace(release=self.current['kernel'])))
        stack.enter_context(patch.object(node.os, 'sync', create=True))
        stack.enter_context(patch.object(node.shutil, 'disk_usage', return_value=SimpleNamespace(free=10**12)))
        stack.enter_context(patch.object(node, 'run_case', side_effect=self.write_case))
        return stack


class NodeTest(NodeFixture, unittest.TestCase):
    def test_reboot_waits_for_transient_hostname_and_forward_clock(self):
        expected = dict(hostname='allocated-node', machine_id='same', cpu_models=['cpu'])
        progress = dict(pending_reboot=dict(from_boot='old', kernel='6.6.0-cis7000-cfs', requested_unix=1000))
        with patch.object(node, 'boot_id', return_value='new'), \
             patch.object(node.os, 'uname', return_value=SimpleNamespace(release='6.6.0-cis7000-cfs')), \
             patch.object(node, 'machine', side_effect=[dict(expected, hostname='localhost'), expected, expected]), \
             patch.object(node.subprocess, 'check_output', return_value='no\n'), \
             patch.object(node.time, 'time', side_effect=[900,900,1001]), \
             patch.object(node.time, 'sleep') as sleep:
            node.wait_for_boot_identity({'machine': expected}, progress)
        self.assertEqual(sleep.call_count, 2)
        self.assertFalse(progress['boot_clock']['ntp_synchronized'])
        self.assertTrue(progress['boot_clock']['past_reboot_request'])

    def test_reboot_identity_wait_never_accepts_different_hardware(self):
        expected = dict(hostname='allocated-node', machine_id='same', cpu_models=['cpu'])
        progress = dict(pending_reboot=dict(from_boot='old', kernel='6.6.0-cis7000-cfs'))
        with patch.object(node, 'boot_id', return_value='new'), \
             patch.object(node.os, 'uname', return_value=SimpleNamespace(release='6.6.0-cis7000-cfs')), \
             patch.object(node, 'machine', return_value=dict(expected, machine_id='different')), \
             patch.object(node.time, 'sleep') as sleep, self.assertRaisesRegex(RuntimeError, 'identity changed'):
            node.wait_for_boot_identity({'machine': expected}, progress)
        sleep.assert_not_called()

    def test_planned_boot_restores_only_localhost_on_verified_hardware(self):
        expected = dict(hostname='allocated-node', machine_id='same', product_uuid='hardware-uuid', cpu_models=['cpu'])
        progress = dict(pending_reboot=dict(from_boot='old', kernel='6.6.0-cis7000-cfs'))
        with patch.object(node, 'boot_id', return_value='new'), \
             patch.object(node.os, 'uname', return_value=SimpleNamespace(release='6.6.0-cis7000-cfs')), \
             patch.object(node, 'machine', side_effect=[dict(expected, hostname='localhost'), expected]), \
             patch.object(node.subprocess, 'check_output', return_value='yes\n'), \
             patch.object(node.subprocess, 'run') as restore:
            node.wait_for_boot_identity({'machine': expected}, progress)
        self.assertEqual(restore.call_args.args[0], ['sudo', '-n', 'hostname', 'allocated-node'])
        self.assertEqual(progress['hostname_restore']['boot_id'], 'new')

    def test_full_sweep_continues_after_two_reboots_without_laptop(self):
        with self.environment(), patch.object(node.subprocess, 'run') as commands:
            self.assertEqual(node.run(self.plan, self.output, 123), 0)
            progress = node.read(self.output / 'progress.json')
            self.assertEqual(progress['status'], 'rebooting')
            self.assertEqual(progress['completed'], 1)
            self.current.update(boot='boot2', kernel='6.6.0-cis7000-cfs')
            self.assertEqual(node.run(self.plan, self.output, 123), 0)
            self.current.update(boot='boot3', kernel='6.6.0-cis7000-eevdf')
            self.assertEqual(node.run(self.plan, self.output, 123), 0)
            # A future service start does not repeat any completed work.
            self.assertEqual(node.run(self.plan, self.output, 123), 0)
        self.assertEqual(self.launches, [('eevdf', 1), ('cfs', 1), ('cfs', 2), ('eevdf', 2)])
        self.assertEqual(node.read(self.output / 'progress.json')['status'], 'complete')
        self.assertEqual(len(node.read(self.output / 'summary.json')['runs']), 4)
        self.assertEqual(len(node.read(self.output / 'completed.json')), 4)
        self.assertEqual([c.args[0][-1] for c in commands.call_args_list if 'grub-reboot' in c.args[0]],
                         ['cis7000-cfs', 'cis7000-eevdf'])
        self.assertTrue(all(call.args[0][0] == 'sudo' for call in commands.call_args_list))

    def test_completed_but_unpublished_run_is_recovered_without_relaunch(self):
        case = self.plan['cases'][0]
        relative = f"eevdf/{case['id']}/run-1"
        self.write_case(self.plan, self.output, relative, 'eevdf', 1, case, 123)
        self.launches.clear()
        with self.environment(), patch.object(node.subprocess, 'run'):
            node.run(self.plan, self.output, 123)
        self.assertEqual(self.launches, [])
        self.assertIn(relative, node.read(self.output / 'completed.json'))

    def test_interrupted_attempt_is_preserved_and_failure_latches(self):
        partial = self.output / f"eevdf/{self.plan['cases'][0]['id']}/run-1"
        partial.mkdir(parents=True)
        (partial / 'job.log').write_text('unfinished raw data')
        with self.environment(), patch.object(node.subprocess, 'run') as commands:
            self.assertEqual(node.run(self.plan, self.output, 123), 2)
            self.assertEqual(node.run(self.plan, self.output, 123), 2)
        self.assertEqual((partial / 'job.log').read_text(), 'unfinished raw data')
        self.assertEqual(self.launches, [])
        commands.assert_not_called()

    def test_wrong_or_unchanged_boot_stops_without_reboot_loop(self):
        for current_boot, current_kernel in [('old', '6.6.0-cis7000-eevdf'), ('new', 'ubuntu')]:
            progress = dict(pending_reboot=dict(from_boot='old', kernel='6.6.0-cis7000-cfs'))
            with self.assertRaises(RuntimeError):
                node.reconcile_boot(progress, current_boot, current_kernel)
        progress = dict(pending_reboot=dict(from_boot='old', kernel='6.6.0-cis7000-cfs'))
        node.reconcile_boot(progress, 'new', '6.6.0-cis7000-cfs')
        self.assertNotIn('pending_reboot', progress)

    def test_reboot_checkpoint_is_durable_before_privileged_commands(self):
        progress = node.read(self.output / 'progress.json')
        seen = []
        def command(args, **kwargs):
            saved = node.read(self.output / 'progress.json')
            self.assertEqual(saved['pending_reboot']['kernel'], '6.6.0-cis7000-cfs')
            self.assertEqual(saved['pending_reboot']['from_boot'], 'old')
            seen.append(args)
        with patch.object(node, 'boot_id', return_value='old'), \
             patch.object(node.os, 'sync', create=True), patch.object(node.subprocess, 'run', side_effect=command):
            node.request_reboot(self.output, progress, 'cfs')
        self.assertEqual(len(seen), 2)

    def test_cutoff_and_disk_shortage_do_not_start_work_or_reboot(self):
        for reason in ('deadline', 'disk'):
            node.save(self.output / 'progress.json', dict(status='ready', completed=0, expected=4))
            with self.environment(), patch.object(node.subprocess, 'run') as commands:
                if reason == 'deadline':
                    with patch.object(node, 'launch_fits', return_value=False):
                        node.run(self.plan, self.output, 123)
                else:
                    with patch.object(node.shutil, 'disk_usage', return_value=SimpleNamespace(free=0)):
                        node.run(self.plan, self.output, 123)
            self.assertTrue(node.read(self.output / 'progress.json')['status'].startswith('paused_'))
            self.assertEqual(self.launches, [])
            commands.assert_not_called()

    def test_identity_change_stops_before_measurement(self):
        with self.environment(), patch.object(node, 'boot_checks', side_effect=RuntimeError('settings changed')):
            self.assertEqual(node.run(self.plan, self.output, 123), 2)
        self.assertEqual(self.launches, [])

    def test_completed_data_corruption_stops_instead_of_overwriting(self):
        case = self.plan['cases'][0]
        relative = f"eevdf/{case['id']}/run-1"
        self.write_case(self.plan, self.output, relative, 'eevdf', 1, case, 123)
        (self.output / relative / 'measured/rt-app-periodic-0.log').write_text('corrupted')
        self.launches.clear()
        with self.environment():
            self.assertEqual(node.run(self.plan, self.output, 123), 2)
        self.assertEqual(self.launches, [])
        self.assertEqual(node.read(self.output / 'completed.json'), {})

    def test_service_uses_boot_activation_and_stops_on_validation_failure(self):
        unit = node.unit_text(Path('/users/test/project/results/data'), 'test')
        self.assertIn('WantedBy=multi-user.target', unit)
        self.assertNotIn('After=multi-user.target', unit)
        self.assertIn('Requires=testbed.service', unit)
        self.assertIn('After=local-fs.target testbed.service', unit)
        self.assertIn('RestartPreventExitStatus=2', unit)
        self.assertIn('KillMode=control-group', unit)
        self.assertIn('CPUAffinity=0 2', unit)
        with self.assertRaises(RuntimeError):
            node.unit_text(Path('/users/test/project/results/bad%name'), 'test')

    def test_dataset_names_and_expiration_are_checked(self):
        for name in ('../old', '/tmp/run', 'two names', '-option'):
            with self.assertRaises(argparse.ArgumentTypeError):
                node.dataset_name(name)
        with self.assertRaises(RuntimeError):
            node.deadline_values('2030-01-01T00:00:00', 60)
        with self.assertRaises(RuntimeError):
            node.deadline_values('2000-01-01T00:00:00+00:00', 60)

    def test_initialization_freezes_sources_and_rejects_reusing_a_dataset(self):
        root = self.output.parent / 'repo'
        (root / 'results').mkdir(parents=True)
        (root / 'tests').mkdir()
        (root / 'tests/smoke_scheduler.py').write_text('# smoke source\n')
        output = root / 'results/fresh'
        ctx = node.read(self.output.parent / 'template/context.json')
        ctx['harness_sha256'] = code_hash(node.HERE)
        args = SimpleNamespace(deadline='2099-01-01T00:00:00+00:00', calibration=23,
            repeats=5, min_seconds=30, min_jobs=1000, min_free_gib=2,
            download_margin_minutes=60, seed=7000, case_ids=None)
        with patch.object(node, 'ROOT', root), patch.object(node, 'machine', return_value={}), \
             patch.object(node, 'live_context', return_value=ctx), \
             patch.object(node.os, 'uname', return_value=SimpleNamespace(release='6.6.0-cis7000-eevdf')):
            plan = node.initialize(args, output)
            self.assertEqual(plan['calibration'], 23)
            self.assertEqual(plan['allocation_deadline'] - plan['deadline'], 3600)
            self.assertEqual(node.read(output / 'progress.json')['expected'], 1140)
            node.validate_plan(plan, output)
            with self.assertRaisesRegex(RuntimeError, 'already exists'):
                node.initialize(args, output)
            (output / 'harness/sweep.py').write_text('# changed\n')
            with self.assertRaisesRegex(RuntimeError, 'source changed'):
                node.validate_plan(plan, output)

    def test_smoke_checks_run_once_per_boot_and_detect_later_corruption(self):
        ctx = node.read(self.output.parent / 'template/context.json')
        ctx.update(boot_id='boot1', cmdline='root=/dev/test', project_commit='old',
                   settings={'offline_siblings': []})
        node.save(self.output / 'boots.json', {})
        def smoke(args, **kwargs):
            kwargs['stdout'].write(json.dumps({'pass': True}))
        with patch.object(node, 'check_context', return_value=ctx), \
             patch.object(node, 'live_context', return_value=ctx), \
             patch.object(node.os, 'sync', create=True), \
             patch.object(node.subprocess, 'run', side_effect=smoke) as command:
            node.boot_checks(self.plan, self.output)
            ctx = dict(ctx, project_commit='unrelated-new-commit')
            # Snapshot data comes from JSON, so changing only git provenance
            # must not invalidate the previously recorded boot.
            with patch.object(node, 'check_context', return_value=ctx):
                node.boot_checks(self.plan, self.output)
            command.assert_called_once()
            self.assertIn('boot1', node.read(self.output / 'boots.json'))
            (self.output / 'boots/boot1/smoke.json').write_text('{"pass": false}')
            with self.assertRaisesRegex(RuntimeError, 'Boot checks changed'):
                node.boot_checks(self.plan, self.output)

    def test_boot_identity_checks_kernel_command_line_and_settings_but_not_git(self):
        ctx = node.read(self.output.parent / 'template/context.json')
        ctx.update(boot_id='boot1', cmdline='root=/dev/test', project_commit='old')
        self.assertEqual(node.boot_identity(ctx), node.boot_identity(dict(ctx, project_commit='new')))
        for key, value in [('boot_id', 'boot2'), ('kernel', 'different'), ('cmdline', 'changed'),
                           ('settings', {'frequency': 'changed'})]:
            self.assertNotEqual(node.boot_identity(ctx), node.boot_identity(dict(ctx, **{key: value})))

    def test_disk_pause_resumes_only_after_space_is_available(self):
        case = self.plan['cases'][0]
        node.save(self.output / 'progress.json', dict(status='paused_disk_space', completed=0,
                  expected=4, next_case=f"eevdf/{case['id']}/run-1"))
        original = (self.output / 'plan.json').read_bytes()
        with patch.object(node, 'validate_plan'), \
             patch.object(node.shutil, 'disk_usage', return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(RuntimeError, 'disk space'):
                node.resume(SimpleNamespace(deadline=None), self.output)
        with patch.object(node, 'validate_plan'), \
             patch.object(node.shutil, 'disk_usage', return_value=SimpleNamespace(free=10**12)):
            node.resume(SimpleNamespace(deadline=None), self.output)
        self.assertEqual(node.read(self.output / 'progress.json')['status'], 'ready')
        self.assertEqual((self.output / 'plan.json').read_bytes(), original)

    def test_expiration_resume_preserves_plan_and_requires_new_admission_window(self):
        case = self.plan['cases'][0]
        old = dict(self.plan, allocation_expiration='2000-01-01T00:00:00+00:00',
                   allocation_deadline=946684800, deadline=946681200)
        node.save(self.output / 'plan.json', old)
        original = (self.output / 'plan.json').read_bytes()
        node.save(self.output / 'progress.json', dict(status='paused_before_expiration', completed=0,
                  expected=4, next_case=f"eevdf/{case['id']}/run-1"))
        with patch.object(node, 'validate_plan'), \
             patch.object(node.shutil, 'disk_usage', return_value=SimpleNamespace(free=10**12)):
            with self.assertRaisesRegex(RuntimeError, 'allocation time'):
                node.resume(SimpleNamespace(deadline=None), self.output)
            node.resume(SimpleNamespace(deadline='2099-01-01T00:00:00+00:00'), self.output)
        self.assertEqual((self.output / 'plan.json').read_bytes(), original)
        extended = node.effective_plan(old, self.output)
        self.assertGreater(extended['deadline'], old['deadline'])
        self.assertEqual(node.read(self.output / 'progress.json')['status'], 'ready')
        self.assertEqual(len(node.read(self.output / 'allocation.json')['history']), 1)

    def test_failed_attempts_are_not_unlatched_by_resume(self):
        node.save(self.output / 'progress.json', {'status': 'failed'})
        with patch.object(node, 'validate_plan'), self.assertRaisesRegex(RuntimeError, 'Only disk-space'):
            node.resume(SimpleNamespace(deadline=None), self.output)

    def test_inherited_lock_excludes_competitors_and_remains_held_after_worker_exit(self):
        root = self.output
        (root / 'results').mkdir()
        with patch.object(run_sweep_case, 'ROOT', root), run_sweep_case.benchmark_lock() as fd:
            code = ('import sys; from pathlib import Path; '
                    f'sys.path.insert(0, {str(node.HERE)!r}); import run_sweep_case as worker; '
                    f'worker.ROOT=Path({str(root)!r}); '
                    f'lock=worker.benchmark_lock({fd}); lock.__enter__(); lock.__exit__(None,None,None)')
            subprocess.run([sys.executable, '-B', '-c', code], pass_fds=(fd,), check=True)
            with (root / 'results/.sweep.lock').open('a') as other:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with patch.object(run_sweep_case, 'ROOT', root), run_sweep_case.benchmark_lock():
            pass

    def test_downloader_lock_delays_measurements_and_honors_cutoff(self):
        with (self.output / '.transfer.lock').open('a') as downloader:
            fcntl.flock(downloader, fcntl.LOCK_EX)
            with patch.object(node, 'launch_fits', side_effect=[True, False]), \
                 patch.object(node.time, 'sleep') as sleep:
                with node.measurement_window(self.output, self.plan, self.plan['cases'][0]) as admitted:
                    self.assertFalse(admitted)
            sleep.assert_called_once_with(2)
        with node.measurement_window(self.output, self.plan, self.plan['cases'][0]) as admitted:
            self.assertTrue(admitted)
            with (self.output / '.transfer.lock').open('a') as downloader:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(downloader, fcntl.LOCK_EX | fcntl.LOCK_NB)


class FetchTest(NodeFixture, unittest.TestCase):
    def remote_setup(self):
        self.plan['repeats'] = 1
        harness = self.output / 'harness'
        harness.mkdir()
        for source in [*node.HERE.glob('*.py'), node.HERE / 'periodic.json']:
            shutil.copyfile(source, harness / source.name)
        (harness / 'tests').mkdir()
        (harness / 'tests/smoke_scheduler.py').write_text('# frozen smoke\n')
        self.plan['smoke_sha256'] = node.digest(harness / 'tests/smoke_scheduler.py')
        self.plan['harness_sha256'] = code_hash(harness)
        self.plan['identity']['harness_sha256'] = self.plan['harness_sha256']
        node.save(self.output / 'plan.json', self.plan)
        case = self.plan['cases'][0]
        relative = f"eevdf/{case['id']}/run-1"
        self.write_case(self.plan, self.output, relative, 'eevdf', 1, case, 0)
        boot = self.output / 'boots/boot1'
        boot.mkdir(parents=True)
        node.save(boot / 'smoke.json', {'pass': True})
        node.save(boot / 'complete.json', dict(context=node.read(self.output / relative / 'context.json'),
                                             smoke_sha256=node.digest(boot / 'smoke.json')))
        node.save(self.output / 'boots.json', {'boot1': node.digest(boot / 'complete.json')})
        node.save(self.output / 'completed.json', {relative: node.digest(self.output / relative / 'complete.json')})
        self.local = self.output.parent / 'local'
        self.copies = []
        return relative

    def transport(self, *, interrupt=False):
        def local_path(remote):
            return self.output / remote.relative_to('/project/results/data')
        def copy(host, remote, destination, transfer_lock):
            self.assertEqual(str(transfer_lock), '/project/results/data/.transfer.lock')
            self.copies.append(str(remote))
            shutil.copytree(local_path(remote), destination, dirs_exist_ok=True)
            if interrupt and 'run-' in str(remote):
                raise subprocess.CalledProcessError(255, 'rsync')
        stack = ExitStack()
        stack.enter_context(patch.object(fetch_results, 'remote_json', side_effect=lambda host, p: node.read(local_path(p))))
        stack.enter_context(patch.object(fetch_results, 'copy_directory', side_effect=copy))
        return stack

    def fetch(self):
        return fetch_results.fetch('user@node', Path('/project'), 'data', self.local)

    def test_incremental_fetch_copies_only_published_runs_and_can_repeat(self):
        relative = self.remote_setup()
        case = self.plan['cases'][0]
        unpublished = self.output / f"cfs/{case['id']}/run-1"
        unpublished.mkdir(parents=True)
        (unpublished / 'job.log').write_text('still running')
        with self.transport():
            report = self.fetch()
            self.assertFalse(report['complete'])
            self.assertTrue((self.local / relative / 'complete.json').exists())
            self.assertFalse((self.local / unpublished.relative_to(self.output)).exists())
            copies = list(self.copies)
            self.fetch()
        self.assertEqual(self.copies, copies)

    def test_interrupted_download_is_not_published_locally_and_retry_succeeds(self):
        relative = self.remote_setup()
        with self.transport(interrupt=True), self.assertRaises(subprocess.CalledProcessError):
            self.fetch()
        self.assertFalse((self.local / relative).exists())
        self.assertFalse((self.local / 'completed.json').exists())
        with self.transport():
            self.fetch()
        self.assertTrue((self.local / relative / 'complete.json').exists())

    def test_changed_remote_plan_does_not_merge_datasets(self):
        self.remote_setup()
        with self.transport():
            self.fetch()
            changed = dict(self.plan, calibration=27)
            node.save(self.output / 'plan.json', changed)
            with self.assertRaisesRegex(RuntimeError, 'different plan'):
                self.fetch()

    def test_invalid_manifest_path_is_rejected_before_local_writes(self):
        self.remote_setup()
        node.save(self.output / 'completed.json', {'../../outside': '0' * 64})
        with self.transport(), self.assertRaisesRegex(RuntimeError, 'Unsafe published path'):
            self.fetch()
        self.assertFalse(self.local.exists())

    def test_validation_uses_saved_code_even_when_local_analysis_differs(self):
        self.remote_setup()
        with self.transport(), \
             patch('protocol.schedule', side_effect=AssertionError('local schedule used')), \
             patch('protocol.verify_planned_copy', side_effect=AssertionError('local validator used')), \
             patch('sweep.analyze_run', side_effect=AssertionError('local analyzer used')):
            summary = self.fetch()
        self.assertEqual(len(summary['runs']), 1)


if __name__ == '__main__':
    unittest.main()
