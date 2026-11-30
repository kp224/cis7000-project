"""Experiment 1 matrix, zero exclusion, repeat summaries, and dataset boundaries."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import experiment1_spec as spec
from artifacts import digest, read, save
from protocol import identity, schedule_jobs
from sweep import analyze_run, file_hashes
from test_fixtures import SyntheticLogs
from test_experiment1_environment import write_valid_run_environment


class Experiment1Test(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.logs = SyntheticLogs()
        self.case = next(case for case in spec.cases() if case['period_us'] == 10000 and case['workers'] == 0)

    def stage(self, path, values, *, variant='eevdf', repeat=1, warmup=False):
        self.logs.write_run(path, 0, warmup=warmup, work=1000, period=10000)
        meta = read(path / 'metadata.json')
        meta.update(case=self.case, variant=variant, kernel='6.6.0-cis7000-' + variant,
                    repeat=repeat, experiment='experiment1', kind='performance', instrumented=False,
                    hostname='node', boot_id='boot-' + variant, harness_sha256='saved-code',
                    settings={}, rt_app_commit='rt-app', binary_sha256='binary',
                    normalized_kernel_config_sha256='config')
        save(path / 'metadata.json', meta)
        write_valid_run_environment(path, variant)
        log = path / 'rt-app-periodic-0.log'
        lines = log.read_text().splitlines()
        for i in range(1, len(lines)):
            fields = lines[i].split()
            fields[-1] = str(values[(i - 1) % len(values)])
            lines[i] = ' '.join(fields)
        log.write_text('\n'.join(lines) + '\n')
        return read(path / 'metadata.json')

    def completed(self, path, values, variant='eevdf', repeat=1):
        path.mkdir(parents=True)
        for warmup, stage in ((True, 'warmup'), (False, 'measured')):
            metadata = self.stage(path / stage, values, variant=variant, repeat=repeat, warmup=warmup)
        context = {key: metadata[key] for key in ('kernel', 'variant', 'hostname', 'boot_id',
            'harness_sha256', 'settings', 'rt_app_commit', 'binary_sha256', 'normalized_kernel_config_sha256')}
        context['experiment'] = 'experiment1'
        save(path / 'context.json', context)
        complete = {stage: analyze_run(path / stage) for stage in ('warmup', 'measured')}
        complete['sha256'] = file_hashes(path)
        save(path / 'complete.json', complete)
        save(path / 'state.json', {'status': 'complete'})
        return context

    def dataset(self, *, repeats=1, tracing=False):
        output = self.root / 'dataset'
        output.mkdir()
        published = {}
        context = None
        for variant in ('eevdf', 'cfs'):
            for repeat in range(1, repeats + 1):
                relative = f"{variant}/{self.case['id']}/run-{repeat}"
                context = self.completed(output / relative, [0, 1, 2, 3, 100, 0], variant, repeat)
                published[relative] = digest(output / relative / 'complete.json')
        plan = dict(controller='node_sweep', schema_version=1, experiment='experiment1',
                    cases=[self.case], repeats=repeats, seed=7000, calibration=19,
                    min_seconds=.02, min_jobs=12, hostname='node', harness_sha256='saved-code',
                    identity=identity(context))
        if tracing:
            plan.update(schema_version=2, tracing={'case_ids': [self.case['id']], 'seconds': 2})
            for job in schedule_jobs(plan):
                if job['kind'] == 'diagnostic':
                    published[job['path']] = '0' * 64
        save(output / 'plan.json', plan)
        save(output / 'completed.json', published)
        return output, plan

    def analyze(self, root, **kwargs):
        with patch.object(spec, '_harness_hash', return_value='saved-code'):
            return spec.analyze_dataset(root, **kwargs)

    def test_exact_matrix_and_strict_admission(self):
        cases = spec.cases()
        self.assertEqual(len(cases), 33)
        self.assertEqual(len({case['id'] for case in cases}), 33)
        self.assertEqual({workers: sum(case['workers'] == workers for case in cases)
                          for workers in spec.WORKERS}, {0: 11, 2: 9, 4: 7, 8: 6})
        self.assertTrue(all(case['work_us'] == 1000 and case['period_us'] > 1000 * (case['workers'] + 1)
                            and case['families'] == ['experiment1'] for case in cases))
        ids = {case['id'] for case in cases}
        self.assertNotIn('work-1000_period-3000_workers-2', ids)
        self.assertNotIn('work-1000_period-5000_workers-4', ids)
        self.assertIn('work-1000_period-4000_workers-2', ids)
        self.assertIn('work-1000_period-10000_workers-8', ids)

    def test_filters_only_zero_rows_and_uses_nearest_rank(self):
        path = self.root / 'measured'
        self.stage(path, [0, 1, 2, 3, 100, 0])
        result = spec.analyze_wakeup_run(path)
        self.assertEqual((result['row_count'], result['sample_count'], result['zero_wu_lat_excluded']), (12, 8, 4))
        self.assertEqual((result['p50_us'], result['p99_us'], result['max_us']), (2, 100, 100))
        self.assertEqual(result['zero_wu_lat_fraction'], 1 / 3)
        self.assertNotIn('no_sleep_count', result)

    def test_all_zero_rows_report_no_samples_not_zero_latency(self):
        path = self.root / 'measured'
        self.stage(path, [0])
        result = spec.analyze_wakeup_run(path)
        self.assertEqual(result['sample_count'], 0)
        self.assertEqual(result['zero_wu_lat_excluded'], 12)
        self.assertEqual(result['status'], 'no_positive_wu_lat')
        self.assertTrue(all(result[name] is None for name in ('p50_us', 'p99_us', 'max_us')))

    def test_diagnostic_warmup_and_missing_environment_are_rejected(self):
        path = self.root / 'measured'
        metadata = self.stage(path, [5])
        for change in ({'kind': 'diagnostic'}, {'instrumented': True}):
            save(path / 'metadata.json', dict(metadata, **change))
            with self.assertRaisesRegex(ValueError, 'Only untraced'):
                spec.analyze_wakeup_run(path)
        save(path / 'metadata.json', metadata)
        (path / 'environment-before.json').unlink()
        with self.assertRaises(FileNotFoundError):
            spec.analyze_wakeup_run(path)
        warmup = self.root / 'warmup'
        self.stage(warmup, [5], warmup=True)
        with self.assertRaisesRegex(ValueError, 'Only untraced'):
            spec.analyze_wakeup_run(warmup)

    def test_negative_values_and_wrong_experiment_are_rejected(self):
        path = self.root / 'measured'
        metadata = self.stage(path, [-1, 5])
        with self.assertRaisesRegex(ValueError, 'Negative'):
            spec.analyze_wakeup_run(path)
        metadata.pop('experiment')
        save(path / 'metadata.json', metadata)
        with self.assertRaisesRegex(ValueError, 'Expected Experiment 1'):
            spec.analyze_wakeup_run(path)

    def test_repeat_summaries_do_not_pool_jobs(self):
        path = self.root / 'measured'
        self.stage(path, [1])
        first = spec.analyze_wakeup_run(path)
        second = dict(first, repeat=2, row_count=1, sample_count=1, p50_us=100, p99_us=100, max_us=100)
        group = spec.summarize_runs([first, second], expected_repeats=2)[0]
        self.assertEqual(group['metrics']['p99_us'], {'median': 50.5, 'min': 1, 'max': 100})
        self.assertEqual(len(group['per_repeat']), 2)
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            spec.summarize_runs([first, first])

    def test_scheduler_signature_ignores_feature_order_access_and_idle_counters(self):
        path = self.root / 'measured'
        self.stage(path, [5])
        original = read(path / 'environment-before.json')
        changed = json.loads(json.dumps(original))
        features = changed['scheduler']['files']['features']
        features['value'] = ' '.join(reversed(features['value'].split()))
        features['access'] = 'sudo'
        changed['scheduler']['path'] = '/another/mount'
        changed['captured_unix'] += 100
        changed['cpu_idle']['states'][0]['attributes']['time']['value'] = '999'
        self.assertEqual(spec.scheduler_settings(original), spec.scheduler_settings(changed))
        self.assertEqual(spec.scheduler_signature(spec.scheduler_settings(original)),
                         spec.scheduler_signature(spec.scheduler_settings(changed)))

    def test_same_kernel_settings_changes_are_rejected_across_repeats_and_cases(self):
        output, plan = self.dataset(repeats=2)
        report = self.analyze(output, write=False)
        self.assertEqual(set(report['scheduler_settings_by_kernel']), {'cfs', 'eevdf'})
        self.assertNotEqual(report['scheduler_settings_by_kernel']['cfs'],
                            report['scheduler_settings_by_kernel']['eevdf'])
        rows = json.loads(json.dumps(report['rows']))
        changed = next(row for row in rows if row['variant'] == 'eevdf' and row['repeat'] == 2)
        changed['scheduler_settings']['base_slice_ns']['value'] = '3000000'
        changed['scheduler_settings_sha256'] = spec.scheduler_signature(changed['scheduler_settings'])
        with self.assertRaisesRegex(ValueError, 'Scheduler settings changed across eevdf'):
            spec.report_from_rows(plan, rows)
        first = next(row for row in rows if row['variant'] == 'eevdf' and row['repeat'] == 1)
        changed['case'] = next(case for case in spec.cases() if case['workers'] == 0 and case['period_us'] == 25000)
        with self.assertRaisesRegex(ValueError, 'Scheduler settings changed across eevdf'):
            spec.summarize_runs([first, changed])
        changed['scheduler_settings_sha256'] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'signature differs'):
            spec.summarize_runs([changed])

    def test_unreadable_thread_slack_remains_explicit_in_reported_metrics(self):
        path = self.root / 'measured'
        metadata = self.stage(path, [0, 5])
        probe = metadata['timer_slack_threads']
        thread = probe['threads'][0]
        thread.update(available=False, reason='permission')
        thread.pop('value_ns')
        probe.update(verified_tids=[], unavailable_tids=[thread['tid']], all_readable=False)
        save(path / 'metadata.json', metadata)
        row = spec.analyze_wakeup_run(path)
        self.assertEqual(row['environment_validation']['unavailable_timer_slack_threads'], 1)
        self.assertEqual(row['environment_validation']['verified_timer_slack_threads'], 0)
        self.assertIn('explicitly unverified', row['environment_validation']['timer_slack_note'])
        self.assertEqual(row['zero_wu_lat_excluded'], 6)

    def test_dataset_excludes_diagnostics_and_writes_separate_primary_outputs(self):
        output, _ = self.dataset(tracing=True)
        result = self.analyze(output)
        self.assertTrue(result['complete'])
        self.assertEqual(result['expected_runs'], 2)
        self.assertEqual(result['analyzed_runs'], 2)
        self.assertEqual(result['excluded_diagnostic_jobs'], 2)
        self.assertTrue((output / 'experiment1-summary.json').exists())
        self.assertTrue((output / 'experiment1-runs.csv').exists())
        self.assertTrue((output / 'experiment1-cases.csv').exists())
        self.assertFalse((output / 'summary.json').exists())
        self.assertTrue(all(row['zero_wu_lat_excluded'] == 4 for row in result['rows']))

    def test_incremental_report_derives_missing_runs_without_reading_raw_data(self):
        output, plan = self.dataset(tracing=True)
        jobs = [job for job in schedule_jobs(plan) if job['kind'] == 'performance']
        rows = [dict(spec.analyze_wakeup_run(output / job['path'] / 'measured'), path=job['path'])
                for job in jobs]
        with patch.object(spec, 'read', side_effect=AssertionError('Unexpected disk read')), \
             patch.object(spec, 'digest', side_effect=AssertionError('Unexpected checksum read')), \
             patch.object(spec, '_harness_hash', side_effect=AssertionError('Unexpected source read')):
            partial = spec.report_from_rows(plan, rows[:1], missing_runs=[])
            self.assertFalse(partial['complete'])
            self.assertEqual(partial['missing_runs'], [jobs[1]['path']])
            self.assertEqual(partial['excluded_diagnostic_jobs'], 2)
            complete = spec.report_from_rows(plan, reversed(rows))
            self.assertTrue(complete['complete'])
            self.assertEqual([row['path'] for row in complete['rows']], [job['path'] for job in jobs])
            invalid = spec.report_from_rows(plan, rows[:1],
                        invalid_runs=[{'path': jobs[1]['path'], 'error': 'checksum mismatch'}])
            self.assertFalse(invalid['complete'])
            self.assertEqual(invalid['missing_runs'], [])
            self.assertEqual(len(invalid['invalid_runs']), 1)

    def test_incremental_report_rejects_duplicates_diagnostics_and_identity_mismatch(self):
        output, plan = self.dataset(tracing=True)
        job = next(job for job in schedule_jobs(plan) if job['kind'] == 'performance')
        row = dict(spec.analyze_wakeup_run(output / job['path'] / 'measured'), path=job['path'])
        with self.assertRaisesRegex(ValueError, 'Duplicate Experiment 1 run path'):
            spec.report_from_rows(plan, [row, row])
        diagnostic = next(job for job in schedule_jobs(plan) if job['kind'] == 'diagnostic')
        with self.assertRaisesRegex(ValueError, 'Unexpected or diagnostic path'):
            spec.report_from_rows(plan, [dict(row, path=diagnostic['path'])])
        with self.assertRaisesRegex(ValueError, 'differ from the planned run'):
            spec.report_from_rows(plan, [dict(row, repeat=99)])
        with self.assertRaisesRegex(ValueError, 'already analyzed path'):
            spec.report_from_rows(plan, [row], invalid_runs=[{'path': row['path'], 'error': 'bad'}])

    def test_unpublished_data_is_missing_and_corruption_is_invalid(self):
        output, _ = self.dataset()
        published = read(output / 'completed.json')
        first, second = sorted(published)
        published.pop(first)
        save(output / 'completed.json', published)
        (output / second / 'measured/rt-app-periodic-0.log').write_text('corrupt')
        with self.assertRaisesRegex(ValueError, '1 missing, 1 invalid'):
            self.analyze(output)
        report = self.analyze(output, allow_partial=True)
        self.assertEqual((report['analyzed_runs'], len(report['missing_runs']), len(report['invalid_runs'])), (0, 1, 1))
        self.assertFalse(report['complete'])
        self.assertTrue((output / 'experiment1-summary.partial.json').exists())

    def test_source_mismatch_and_trace_only_plans_are_rejected(self):
        output, plan = self.dataset(tracing=True)
        with self.assertRaisesRegex(ValueError, 'source differs'):
            spec.analyze_dataset(output, write=False)
        plan['tracing']['only'] = True
        save(output / 'plan.json', plan)
        with self.assertRaisesRegex(ValueError, 'no untraced'):
            self.analyze(output, write=False)


if __name__ == '__main__':
    unittest.main()
