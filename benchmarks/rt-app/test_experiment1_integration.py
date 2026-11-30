"""Experiment 1 launch hooks, controller summaries, and frozen download reports."""
from contextlib import contextmanager
import io
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import experiment1
import experiment1_environment as environment
import experiment1_spec as spec
import experiment_hooks as hooks
import fetch_results
import node_sweep as node
from protocol import identity
from sweep import code_hash, file_hashes
import test_experiment1_spec as metrics_fixtures
import test_experiment1_environment as environment_fixtures
import test_node_sweep as controller_fixtures
from test_fixtures import SyntheticLogs


class Experiment1IntegrationTest(unittest.TestCase):
    def test_preview_uses_the_full_requested_matrix_and_default_traces(self):
        with patch('sys.stdout', new_callable=io.StringIO):
            report = experiment1.preview(['--calibration', '78'])
        self.assertEqual((report['case_count'], report['performance_runs'], report['diagnostic_runs']), (33, 330, 66))
        self.assertTrue(all(c['period_us'] > 1000 * (c['workers'] + 1) for c in report['cases']))

    def test_requested_short_pilot_uses_only_zero_four_and_eight_workers(self):
        with patch('sys.stdout', new_callable=io.StringIO):
            report = experiment1.preview(['--calibration', '78', '--repeats', '1',
                '--workers', '0', '4', '8', '--min-seconds', '10', '--min-jobs', '300', '--trace-seconds', '2'])
        self.assertEqual((report['case_count'], report['performance_runs'], report['diagnostic_runs']), (24, 48, 48))
        self.assertEqual({c['workers'] for c in report['cases']}, {0, 4, 8})

    def test_stage_hook_persists_restoration_even_when_workload_fails(self):
        current = [50000]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meta = dict(experiment='experiment1', variant='eevdf')
            snapshot = environment_fixtures.environment_fixture()
            with patch.object(environment, 'get_timer_slack', side_effect=lambda: current[0]), \
                 patch.object(environment, 'set_timer_slack', side_effect=lambda v: current.__setitem__(0, v)), \
                 patch.object(environment, 'capture_environment', return_value=snapshot):
                with self.assertRaisesRegex(RuntimeError, 'workload failure'):
                    with hooks.stage_environment(root, meta):
                        self.assertEqual(current[0], 1)
                        raise RuntimeError('workload failure')
            saved = node.read(root / 'metadata.json')
            self.assertTrue(saved['timer_slack']['restored'])
            self.assertEqual(saved['timer_slack']['restored_ns'], 50000)
            self.assertTrue((root / 'environment-before.json').exists())
            self.assertTrue((root / 'environment-after.json').exists())


class Experiment1FetchTest(unittest.TestCase):
    transport = controller_fixtures.FetchTest.transport

    def test_fetch_writes_frozen_primary_wu_lat_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.output = Path(tmp) / 'remote'
            self.output.mkdir()
            self.local = Path(tmp) / 'local'
            self.copies = []
            fixture = metrics_fixtures.Experiment1Test()
            fixture.logs = SyntheticLogs()
            fixture.case = next(c for c in spec.cases() if c['period_us'] == 10000 and c['workers'] == 0)
            harness = self.output / 'harness'
            harness.mkdir()
            for source in [*node.HERE.glob('*.py'), node.HERE / 'periodic.json']:
                shutil.copyfile(source, harness / source.name)
            shutil.copytree(node.HERE / 'tracing', harness / 'tracing')
            (harness / 'tests').mkdir()
            (harness / 'tests/smoke_scheduler.py').write_text('# smoke fixture\n')
            source_hash = code_hash(harness)
            published, boots = {}, {}
            ctx = None
            for variant in ('eevdf', 'cfs'):
                relative = f"{variant}/{fixture.case['id']}/run-1"
                folder = self.output / relative
                ctx = fixture.completed(folder, [0, 1, 2, 3, 100, 0], variant)
                ctx['harness_sha256'] = source_hash
                node.save(folder / 'context.json', ctx)
                for stage in ('warmup', 'measured'):
                    meta = node.read(folder / stage / 'metadata.json')
                    meta['harness_sha256'] = source_hash
                    node.save(folder / stage / 'metadata.json', meta)
                complete = node.read(folder / 'complete.json')
                complete['sha256'] = file_hashes(folder)
                node.save(folder / 'complete.json', complete)
                published[relative] = node.digest(folder / 'complete.json')
                boot = self.output / 'boots' / ctx['boot_id']
                boot.mkdir(parents=True)
                node.save(boot / 'smoke.json', {'pass': True})
                node.save(boot / 'complete.json', dict(context=ctx, smoke_sha256=node.digest(boot / 'smoke.json')))
                boots[ctx['boot_id']] = node.digest(boot / 'complete.json')
            plan = dict(controller='node_sweep', schema_version=1, experiment='experiment1',
                        dataset='data', output='/project/results/data', cases=[fixture.case],
                        repeats=1, seed=7000, hostname='node', identity=identity(ctx),
                        calibration=19, min_seconds=.02, min_jobs=12, harness_sha256=source_hash,
                        smoke_sha256=node.digest(harness / 'tests/smoke_scheduler.py'))
            node.save(self.output / 'plan.json', plan)
            node.save(self.output / 'completed.json', published)
            node.save(self.output / 'boots.json', boots)
            node.save(self.output / 'progress.json', dict(status='complete', completed=2, expected=2))
            with self.transport():
                fetch_results.fetch('user@node', Path('/project'), 'data', self.local)
            report = node.read(self.local / 'experiment1-summary.json')
            self.assertTrue(report['complete'])
            self.assertEqual(report['analyzed_runs'], 2)
            self.assertTrue(all(row['p99_us'] == 100 and row['zero_wu_lat_excluded'] == 4 for row in report['rows']))
            self.assertTrue((self.local / 'experiment1-runs.csv').exists())
            self.assertTrue((self.local / 'experiment1-cases.csv').exists())


if __name__ == '__main__':
    unittest.main()
