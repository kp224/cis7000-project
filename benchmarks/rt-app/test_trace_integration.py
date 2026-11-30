"""Trace-job scheduling, reboot recovery, summary separation, and source freezing."""
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import node_sweep as node
import fetch_results
from protocol import job_plan, schedule, schedule_jobs
from sweep import cases, code_hash
import test_node_sweep as fixtures


class TraceScheduleTest(unittest.TestCase):
    def plan(self):
        return dict(cases=cases()[:3], repeats=3, seed=7000,
                    tracing={'case_ids': [c['id'] for c in cases()[:2]], 'seconds': 8, 'only': False})

    def test_diagnostics_follow_each_kernels_last_performance_block_once(self):
        plan = self.plan()
        jobs = list(schedule_jobs(plan))
        performance = [j for j in jobs if j['kind'] == 'performance']
        self.assertEqual([(j['variant'], j['repeat'], j['case']) for j in performance], list(schedule(plan)))
        for variant in ('eevdf', 'cfs'):
            last = max(i for i, j in enumerate(jobs) if j['variant'] == variant and j['kind'] == 'performance')
            traces = [i for i, j in enumerate(jobs) if j['variant'] == variant and j['kind'] == 'diagnostic']
            self.assertEqual(len(traces), 2)
            self.assertTrue(all(i > last for i in traces))
        self.assertEqual(len({j['path'] for j in jobs}), len(jobs))

    def test_trace_only_has_no_performance_jobs(self):
        plan = self.plan()
        plan['tracing']['only'] = True
        jobs = list(schedule_jobs(plan))
        self.assertEqual(len(jobs), 4)
        self.assertTrue(all(j['kind'] == 'diagnostic' for j in jobs))
        effective = job_plan(dict(plan, min_seconds=30, min_jobs=1000), jobs[0])
        self.assertEqual((effective['min_seconds'], effective['min_jobs']), (8, 1))

    def test_legacy_plan_schedule_is_unchanged(self):
        plan = self.plan()
        plan.pop('tracing')
        jobs = list(schedule_jobs(plan))
        self.assertEqual([(j['variant'], j['repeat'], j['case']) for j in jobs], list(schedule(plan)))
        self.assertTrue(all(j['kind'] == 'performance' for j in jobs))

    def test_hash_keeps_legacy_algorithm_and_covers_trace_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'runner.py').write_bytes(b'pass\n')
            (root / 'periodic.json').write_bytes(b'{}')
            legacy = hashlib.sha256(b'runner.py\0pass\n{}').hexdigest()
            self.assertEqual(code_hash(root), legacy)
            (root / 'tracing').mkdir()
            asset = root / 'tracing/checks.sql'
            asset.write_text('SELECT 1;')
            original = code_hash(root)
            self.assertNotEqual(original, legacy)
            asset.write_text('SELECT 2;')
            self.assertNotEqual(code_hash(root), original)


class TraceControllerTest(fixtures.NodeFixture, unittest.TestCase):
    def traced_plan(self, only=False):
        self.plan.update(schema_version=2, repeats=1, tracing=dict(
            case_ids=[self.plan['cases'][0]['id']], seconds=.024, only=only, tools={}))
        node.save(self.output / 'plan.json', self.plan)
        node.save(self.output / 'progress.json', dict(status='ready', completed=0,
                  expected=2 if only else 4))

    def fake_trace(self, plan, output, job, lock_fd):
        folder = output / job['path']
        folder.mkdir(parents=True)
        node.save(folder / 'complete.json', {'kind': 'diagnostic'})
        node.save(folder / 'state.json', {'status': 'complete'})
        (folder / 'trace.pftrace').write_bytes(b'test trace')

    def verify_job(self, plan, output, job):
        if job['kind'] == 'performance':
            return node.verify_case(plan, output, job['path'], job['variant'], job['repeat'], job['case'])
        self.assertEqual(node.read(output / job['path'] / 'state.json')['status'], 'complete')
        return dict(kind='diagnostic', path=job['path'], trace_valid=True)

    def test_mixed_sweep_resumes_and_keeps_diagnostics_out_of_performance_summary(self):
        self.traced_plan()
        with self.environment(), patch.object(node, 'run_diagnostic', side_effect=self.fake_trace) as record, \
             patch.object(node, 'verify_job', side_effect=self.verify_job), patch.object(node.subprocess, 'run'):
            self.assertEqual(node.run(self.plan, self.output, 123), 0)
            self.assertEqual(node.read(self.output / 'progress.json')['completed'], 2)
            self.current.update(boot='boot2', kernel='6.6.0-cis7000-cfs')
            self.assertEqual(node.run(self.plan, self.output, 123), 0)
            self.assertEqual(node.run(self.plan, self.output, 123), 0)
        self.assertEqual(record.call_count, 2)
        self.assertEqual(len(node.read(self.output / 'summary.json')['runs']), 2)
        self.assertEqual(len(node.read(self.output / 'traces.json')['traces']), 2)
        self.assertEqual(node.read(self.output / 'progress.json')['completed'], 4)

    def test_trace_only_never_calls_performance_worker(self):
        self.traced_plan(only=True)
        with self.environment(), patch.object(node, 'run_case') as performance, \
             patch.object(node, 'run_diagnostic', side_effect=self.fake_trace), \
             patch.object(node, 'verify_job', side_effect=self.verify_job), patch.object(node.subprocess, 'run'):
            node.run(self.plan, self.output, 123)
            self.current.update(boot='boot2', kernel='6.6.0-cis7000-cfs')
            node.run(self.plan, self.output, 123)
        performance.assert_not_called()
        self.assertEqual(node.read(self.output / 'summary.json')['runs'], [])
        self.assertEqual(node.read(self.output / 'summary.json')['expected'], 0)
        self.assertEqual(len(node.read(self.output / 'traces.json')['traces']), 2)

    def test_resume_uses_diagnostic_admission_budget(self):
        self.traced_plan(only=True)
        job = next(schedule_jobs(self.plan))
        node.save(self.output / 'progress.json', dict(status='paused_disk_space', next_case=job['path']))
        with patch.object(node, 'validate_plan'), \
             patch.object(node.shutil, 'disk_usage', return_value=SimpleNamespace(free=10**12)), \
             patch.object(node, 'launch_fits', return_value=True) as admission:
            node.resume(SimpleNamespace(deadline=None), self.output)
        effective = admission.call_args.args[0]
        self.assertEqual((effective['min_seconds'], effective['min_jobs']), (.024, 1))
        self.assertTrue(effective['diagnostic'])


class TraceFetchTest(unittest.TestCase):
    transport = fixtures.FetchTest.transport

    def setUp(self):
        from test_trace_analysis import write_valid_diagnostic
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.output = base / 'remote'
        self.output.mkdir()
        self.local = base / 'local'
        self.copies = []
        seed = base / 'seed'
        plan, case, _ = write_valid_diagnostic(seed)
        harness = self.output / 'harness'
        harness.mkdir()
        for source in [*node.HERE.glob('*.py'), node.HERE / 'periodic.json']:
            shutil.copyfile(source, harness / source.name)
        shutil.copytree(node.HERE / 'tracing', harness / 'tracing')
        (harness / 'tests').mkdir()
        (harness / 'tests/smoke_scheduler.py').write_text('# frozen smoke\n')
        (harness / 'tool-pins').mkdir()
        pin = harness / 'tool-pins/perfetto-source.json'
        node.save(pin, {'fixture': 'synthetic pinned tools'})
        plan.update(controller='node_sweep', schema_version=2, dataset='data',
                    output='/project/results/data', cases=[case], repeats=1, seed=7000,
                    smoke_sha256=node.digest(harness / 'tests/smoke_scheduler.py'),
                    harness_sha256=code_hash(harness))
        plan['identity']['harness_sha256'] = plan['harness_sha256']
        plan['tracing'].update(case_ids=[case['id']], only=True, pin_sha256=node.digest(pin))
        node.save(self.output / 'plan.json', plan)
        published, boots = {}, {}
        for variant in ('eevdf', 'cfs'):
            relative = f"diagnostic/{variant}/{case['id']}/run-1"
            folder = self.output / relative
            write_valid_diagnostic(folder, plan, variant, case)
            boot = 'boot-' + variant
            ctx = node.read(folder / 'context.json')
            ctx['boot_id'] = boot
            node.save(folder / 'context.json', ctx)
            for stage in ('warmup', 'measured'):
                meta = node.read(folder / stage / 'metadata.json')
                meta['boot_id'] = boot
                node.save(folder / stage / 'metadata.json', meta)
            complete = node.read(folder / 'complete.json')
            from sweep import file_hashes
            complete['sha256'] = file_hashes(folder)
            node.save(folder / 'complete.json', complete)
            published[relative] = node.digest(folder / 'complete.json')
            proof = self.output / 'boots' / boot
            proof.mkdir(parents=True)
            node.save(proof / 'smoke.json', {'pass': True})
            node.save(proof / 'complete.json', dict(context=ctx, smoke_sha256=node.digest(proof / 'smoke.json')))
            boots[boot] = node.digest(proof / 'complete.json')
        node.save(self.output / 'completed.json', published)
        node.save(self.output / 'boots.json', boots)
        node.save(self.output / 'progress.json', {'status': 'complete', 'completed': 2, 'expected': 2})

    def test_trace_download_is_frozen_validated_incremental_and_separate(self):
        with self.transport():
            summary = fetch_results.fetch('user@node', Path('/project'), 'data', self.local)
            self.assertTrue(summary['complete'])
            self.assertEqual(summary['runs'], [])
            traces = node.read(self.local / 'traces.json')
            self.assertEqual(len(traces['traces']), 2)
            self.assertTrue(traces['diagnostic'])
            copies = list(self.copies)
            fetch_results.fetch('user@node', Path('/project'), 'data', self.local)
            self.assertEqual(self.copies, copies)
        self.assertEqual(len(list(self.local.glob('diagnostic/*/*/run-1/trace.pftrace'))), 2)

    def test_changed_trace_asset_is_rejected_before_run_publication(self):
        asset = self.output / 'harness/tracing/scheduler.sql'
        asset.write_text(asset.read_text() + '\n-- changed\n')
        with self.transport(), self.assertRaisesRegex(RuntimeError, 'harness checksum mismatch'):
            fetch_results.fetch('user@node', Path('/project'), 'data', self.local)
        self.assertFalse((self.local / 'completed.json').exists())


if __name__ == '__main__':
    unittest.main()
