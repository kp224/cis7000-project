"""Regression tests for the active workload matrix and strict raw-data validation."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from protocol import PlanMismatch, identity, schedule, verify_planned_copy
from sweep import analyze_run, cases, file_hashes, make_config, verify_copy, workloads
from test_fixtures import SyntheticLogs, plan_for


class MatrixTest(unittest.TestCase):
    def test_short_diagnostic_competitors_cover_delay_even_at_higher_compute_rate(self):
        case = next(c for c in cases() if c['work_us'] == 1000 and c['period_us'] == 10000 and c['workers'] == 2)
        config = make_config(case, 78, min_seconds=2, min_jobs=1)
        # Regression for the live m510 short trace: its advertised clock range
        # permits a 3.25x compute-rate increase after calibration.
        background_work = config['tasks']['background']['loop'] * 2 * 1000
        foreground_wall = config['tasks']['periodic']['delay'] + 200 * 10000
        self.assertGreater(background_work / 3.25, foreground_wall)

    def test_subset_without_reference_anchor(self):
        selected = [c for c in cases() if c['work_us'] == 4000 and c['workers'] in (0, 2)]
        tasks = list(schedule(dict(cases=selected, repeats=1, seed=7000)))
        self.assertEqual(len(tasks), 4)
        self.assertEqual({c['id'] for _, _, c in tasks}, {c['id'] for c in selected})

    def test_sibling_discovery_is_not_an_online_cpu_change(self):
        context = dict(hostname='same-node', rt_app_commit='same-source',
                       binary_sha256='same-binary', harness_sha256='same-harness',
                       normalized_kernel_config_sha256='same-config',
                       settings={'offline_siblings': [18], 'allowed_cpus': [0, 2],
                                 '/sys/devices/system/cpu/online': '0-17,19-31'})
        later = dict(context, settings=dict(context['settings'], offline_siblings=[]))
        self.assertEqual(identity(context), identity(later))
        later['settings']['/sys/devices/system/cpu/online'] = '0-31'
        self.assertNotEqual(identity(context), identity(later))
        self.assertEqual(context['settings']['offline_siblings'], [18])

    def test_exact_union_and_overlap(self):
        rows = workloads()
        self.assertEqual(len(rows), 19)
        self.assertEqual(len(cases()), 114)
        anchor = next(w for w in rows if (w['work_us'], w['period_us']) == (1000, 10000))
        self.assertEqual(anchor['families'], ['work', 'period', 'timescale'])
        for case in cases():
            config = make_config(case, 19)
            task = config['tasks']['periodic']
            self.assertGreaterEqual(task['loop'], 1000)
            self.assertGreaterEqual(task['loop'] * case['period_us'], 30_000_000)
            self.assertEqual('background' in config['tasks'], case['workers'] > 0)
            if case['workers']:
                busy = config['tasks']['background']
                total = busy['loop'] * busy['instance'] * 1000
                self.assertGreaterEqual(total, 2 * task['loop'] * case['period_us'])
                self.assertGreaterEqual(total, 2 * task['loop'] * case['work_us'] * (case['workers'] + 1))

    def test_five_counterbalanced_pairs(self):
        tasks = list(schedule(dict(cases=cases(), repeats=5, seed=7000)))
        self.assertEqual(len(tasks), 1140)
        self.assertEqual(len({(v, r, c['id']) for v, r, c in tasks}), 1140)
        for repeat in range(1, 6):
            selected = [(v, c['id']) for v, r, c in tasks if r == repeat]
            self.assertEqual(selected[0][0], 'eevdf' if repeat % 2 else 'cfs')
            self.assertEqual([c for _, c in selected[:114]], [c for _, c in selected[114:]])


class LogTest(SyntheticLogs, unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_completed_results_must_match_the_plan(self):
        path = self.root / 'complete'
        case = self.write_completed_case(path)
        changes = [('calibration', 99), ('min_seconds', 30), ('min_jobs', 1000),
                   ('hostname', 'other-node'), ('harness_sha256', 'other-code'),
                   ('variant', 'cfs'), ('repeat', 2), ('case', 'other-case')]
        for key, value in changes:
            with self.subTest(field=key):
                plan = plan_for(case)
                variant, repeat, expected_case = 'eevdf', 1, case
                if key == 'variant':
                    variant = value
                elif key == 'repeat':
                    repeat = value
                elif key == 'case':
                    expected_case = dict(case, id=value)
                else:
                    plan[key] = value
                with self.assertRaisesRegex(PlanMismatch, 'differs from saved plan'):
                    verify_planned_copy(path, plan, variant, repeat, expected_case)

    def test_reject_swapped_warmup_and_measured_runs(self):
        path = self.root / 'complete'
        case = self.write_completed_case(path, swapped_stages=True)
        verify_copy(path)  # Each stage is valid by itself, but assigned the wrong role.
        with self.assertRaisesRegex(PlanMismatch, 'warmup differs'):
            verify_planned_copy(path, plan_for(case), 'eevdf', 1, case)

    def test_reject_stage_identity_different_from_context(self):
        path = self.root / 'complete'
        case = self.write_completed_case(path)
        metadata = path / 'measured/metadata.json'
        meta = json.loads(metadata.read_text())
        meta['harness_sha256'] = 'other-code'
        metadata.write_text(json.dumps(meta))
        manifest = json.loads((path / 'complete.json').read_text())
        manifest['sha256'] = file_hashes(path)
        (path / 'complete.json').write_text(json.dumps(manifest))
        verify_copy(path)
        with self.assertRaisesRegex(PlanMismatch, 'harness_sha256 differs'):
            verify_planned_copy(path, plan_for(case), 'eevdf', 1, case)

    def test_completed_data_can_be_validated_after_allocation_expiry(self):
        path = self.root / 'complete'
        case = self.write_completed_case(path)
        result = verify_planned_copy(path, plan_for(case, deadline=1), 'eevdf', 1, case)
        self.assertEqual(result['completed'], 12)

    def test_instrumented_data_cannot_enter_performance_summary(self):
        path = self.root / 'complete'
        case = self.write_completed_case(path)
        meta = json.loads((path / 'measured/metadata.json').read_text())
        meta['instrumented'] = True
        (path / 'measured/metadata.json').write_text(json.dumps(meta))
        complete = json.loads((path / 'complete.json').read_text())
        complete['sha256'] = file_hashes(path)
        (path / 'complete.json').write_text(json.dumps(complete))
        verify_copy(path)
        with self.assertRaisesRegex(PlanMismatch, 'Instrumented artifacts'):
            verify_planned_copy(path, plan_for(case), 'eevdf', 1, case)

    def test_isolated_variable_work(self):
        self.write_run(self.root / 'run', 0)
        result = analyze_run(self.root / 'run')
        self.assertEqual(result['p99_us'], 250)
        self.assertEqual(result['background_chunks_per_s'], 0)
        self.assertEqual(result['completed'], 12)

    def test_background_and_missing_samples(self):
        path = self.root / 'run'
        self.write_run(path, 16)
        self.assertGreater(analyze_run(path)['background_chunks_per_s'], 0)
        log = path / 'rt-app-periodic-0.log'
        log.write_text('\n'.join(log.read_text().splitlines()[:-1]) + '\n')
        with self.assertRaisesRegex(ValueError, 'expected 12 rows'):
            analyze_run(path)

    def test_reject_early_background_end(self):
        path = self.root / 'run'
        self.write_run(path, 1, work=1000, period=100000)
        log = path / 'rt-app-background-1.log'
        lines = log.read_text().splitlines()
        for i in range(1, len(lines)):
            values = lines[i].split()
            values[4:6] = [str(i - 1), str(i)]
            lines[i] = ' '.join(values)
        log.write_text('\n'.join(lines) + '\n')
        with self.assertRaisesRegex(ValueError, 'did not cover'):
            analyze_run(path)

    def test_reject_reversed_timer_order(self):
        path = self.root / 'run'
        self.write_run(path, 0)
        config = json.loads((path / 'workload.json').read_text())
        phase = config['tasks']['periodic']['phases']['work']
        config['tasks']['periodic']['phases']['work'] = dict(reversed(list(phase.items())))
        raw = json.dumps(config).encode()
        (path / 'workload.json').write_bytes(raw)
        meta = json.loads((path / 'metadata.json').read_text())
        meta['config_sha256'] = hashlib.sha256(raw).hexdigest()
        (path / 'metadata.json').write_text(json.dumps(meta))
        with self.assertRaisesRegex(ValueError, 'run then timer'):
            analyze_run(path)

    def test_backup_detects_corruption(self):
        results = {}
        for name in ('warmup', 'measured'):
            self.write_run(self.root / name, 0, warmup=name == 'warmup')
            results[name] = analyze_run(self.root / name)
        results['sha256'] = file_hashes(self.root)
        (self.root / 'complete.json').write_text(json.dumps(results))
        self.assertEqual(verify_copy(self.root)['p99_us'], 250)
        (self.root / '.DS_Store').write_bytes(b'Finder metadata')
        (self.root / 'measured/._workload.json').write_bytes(b'AppleDouble metadata')
        self.assertEqual(verify_copy(self.root)['p99_us'], 250)
        with (self.root / 'measured/rt-app-periodic-0.log').open('a') as stream:
            stream.write('corruption\n')
        with self.assertRaisesRegex(ValueError, 'checksum'):
            verify_copy(self.root)


if __name__ == '__main__':
    unittest.main()
