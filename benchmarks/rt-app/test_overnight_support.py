import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from experiment1_spec import all_cases, burst_cases, cases, validate_case
from run_sweep_case import dmesg_changes
from sweep import make_config

PERF = '[ 1234.567890] perf: interrupt took too long (2504 > 2500), lowering kernel.perf_event_max_sample_rate to 79750'


class OvernightSupportTest(unittest.TestCase):
    def test_dmesg_allows_only_the_perf_sample_rate_line(self):
        self.assertEqual(dmesg_changes('a\nb', 'a\nb'), [])
        self.assertEqual(dmesg_changes('a', 'a\n' + PERF), [PERF])
        with self.assertRaises(RuntimeError):
            dmesg_changes('a', 'a\n' + PERF + '\n[ 1.0] BUG: soft lockup')
        with self.assertRaises(RuntimeError):
            dmesg_changes('a\nb', 'b\n' + PERF)

    def test_burst_cases_are_admissible_and_validated(self):
        burst = burst_cases()
        self.assertEqual(len(burst), 12)
        self.assertEqual(len(cases()), 33)
        self.assertTrue(all(c['period_us'] > (c['workers'] + 1) * c['work_us'] for c in burst))
        for case in burst:
            self.assertEqual(validate_case(case), case)
            make_config(case, 34, experiment='experiment1', coverage_factor=4)
        self.assertEqual(len(all_cases()), 33 + 10)  # two burst cases equal Exp 1 cases

    def test_coverage_factor_defaults_to_historical_eight(self):
        case = [c for c in cases() if c['workers'] == 4][0]
        default = make_config(case, 34, experiment='experiment1')
        explicit = make_config(case, 34, experiment='experiment1', coverage_factor=8)
        smaller = make_config(case, 34, experiment='experiment1', coverage_factor=4)
        self.assertEqual(default, explicit)
        self.assertLess(smaller['tasks']['background']['loop'], default['tasks']['background']['loop'])


if __name__ == '__main__':
    unittest.main()


class OvernightPlanTest(unittest.TestCase):
    def test_blocks_alternate_kernels_and_minimize_reboots(self):
        from overnight import build_blocks
        blocks = build_blocks('cfs')
        order = [(b['experiment'], b['repeat'], b['variant'], b['slice_ns']) for b in blocks]
        self.assertEqual([o[2] for o in order if o[0] == 'exp1' and o[1] <= 3],
                         ['cfs', 'eevdf', 'eevdf', 'cfs', 'cfs', 'eevdf'])
        self.assertEqual([o[3] for o in order if o[0] == 'exp2'], [750000, 1500000, 1500000, 750000])
        main = [b for b in blocks if b['group'] == 'main']
        switches = sum(a['variant'] != b['variant'] for a, b in zip(main, main[1:]))
        self.assertEqual(switches, 5)
        self.assertEqual([b['variant'] for b in blocks if b['group'] == 'bonus-r4'], ['eevdf', 'cfs'])
        counts = {}
        for b in main:
            counts[b['experiment']] = counts.get(b['experiment'], 0) + len(b['jobs'])
        self.assertEqual(counts, dict(exp1=24 * 6, exp2=8 * 4, exp3=12 * 4))
        self.assertTrue(all(j['slice_ns'] == 3000000 for b in blocks for j in b['jobs']
                            if j['variant'] == 'eevdf' and j['experiment'] != 'exp2'))
        self.assertTrue(all(j['slice_ns'] is None for b in blocks for j in b['jobs'] if j['variant'] == 'cfs'))
        paths = [j['path'] for b in blocks for j in b['jobs']]
        self.assertEqual(len(paths), len(set(paths)))

    def test_report_writes_case_summaries(self):
        import json, tempfile, csv
        import overnight_report
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = {}
            for repeat, p99 in ((1, 100), (2, 300)):
                jobs[f'exp1/cfs/x/run-{repeat}'] = dict(status='done', experiment='exp1', variant='cfs', slice_ns=None,
                                                         workers=4, period_ms=10, work_us=1000, repeat=repeat,
                                                         p50_us=10, p99_us=p99, max_us=900)
            (root / 'progress.json').write_text(json.dumps(dict(jobs=jobs)))
            sys.argv = ['x', str(root), '--no-figures']
            overnight_report.main()
            rows = list(csv.DictReader((root / 'exp1-cases.csv').open()))
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]['p99_us_median'], rows[0]['p99_us_min'], rows[0]['p99_us_max'], rows[0]['repeats']),
                             ('200.0', '100', '300', '2'))


class OvernightRetryTest(unittest.TestCase):
    def _run(self, outcomes):
        import tempfile
        import overnight
        from experiment1_spec import cases
        case = [c for c in cases() if c['workers'] == 0][0]
        job = overnight._job('exp1', 'cfs', 1, case)
        plan = dict(calibration=34, min_seconds=10, min_jobs=300, coverage_factor=4)
        progress = dict(jobs={}, failures=[])
        calls = iter(outcomes)

        def fake_run(plan, output, job, lock_fd, folder):
            folder.mkdir(parents=True)
            if next(calls):
                raise RuntimeError('boom')
        saved = overnight.run_job, overnight.verify_job, overnight.save
        overnight.run_job = fake_run
        overnight.verify_job = lambda plan, folder, job, expected=None: dict(p99_us=5)
        overnight.save = lambda path, value: None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                overnight.attempt_job(plan, Path(tmp), progress, job, 0)
                kept = sorted(p.name for p in (Path(tmp) / job['path']).parent.iterdir())
        finally:
            overnight.run_job, overnight.verify_job, overnight.save = saved
        return progress, progress['jobs'][job['path']], kept

    def test_failure_is_retried_once_then_skipped(self):
        progress, record, kept = self._run([True, True])
        self.assertEqual((record['status'], record['attempts'], len(progress['failures'])), ('skipped', 2, 2))
        self.assertEqual(kept, ['run-1.failed-1', 'run-1.failed-2'])

    def test_retry_can_succeed(self):
        progress, record, kept = self._run([True, False])
        self.assertEqual((record['status'], record['attempts'], record['p99_us']), ('done', 2, 5))
        self.assertEqual(kept, ['run-1', 'run-1.failed-1'])


MEMFD = '[  812.004211] systemd[1]: memfd_create() called without MFD_EXEC or MFD_NOEXEC_SEAL set'


class RoundTwoTest(unittest.TestCase):
    def test_memfd_line_is_allowed_and_recorded(self):
        self.assertEqual(dmesg_changes('a', 'a\n' + MEMFD + '\n' + PERF), [MEMFD, PERF])
        with self.assertRaises(RuntimeError):
            dmesg_changes('a', 'a\n[ 1.0] bash[77]: memfd_create() called without MFD_EXEC or MFD_NOEXEC_SEAL set')

    def test_start_lateness_keeps_overrun_jobs(self):
        from experiment1_spec import start_lateness
        period, t_first, rows = 10000, 5_000_000, []
        # job k released at t_first + k*period; job 2 overruns so job 3 starts late with no sleep
        starts = [t_first, t_first + period + 5, t_first + 2 * period + 4, t_first + 3 * period + 2600,
                  t_first + 4 * period + 6]
        runs = [1000, 1000, 12596, 1000, 1000]
        for k, (start, run) in enumerate(zip(starts, runs)):
            slack = t_first + (k + 1) * period - (start + run)
            rows.append(dict(start=start, run=run, slack=slack, wu_lat=max(0, -slack)))
        result = start_lateness(rows, period)
        self.assertEqual(result['start_lat_count'], 4)
        self.assertEqual(result['start_lat_max_us'], 2600)
        self.assertEqual(result['start_lat_p50_us'], 5)
        later = start_lateness(rows, period, from_monotonic_us=t_first + 3 * period)
        self.assertEqual(later['start_lat_count'], 2)

    def test_round2_plan_order_and_counts(self):
        import overnight
        blocks = overnight.build_round2_blocks('eevdf')
        keys = [(b['series'], b['variant']) for b in blocks]
        self.assertEqual([b['experiment'] for b in blocks][:8], ['exp1'] * 8)
        self.assertEqual(sum(len(b['jobs']) for b in blocks if b['experiment'] == 'exp1'), 24 * 2 * 4)
        self.assertEqual(blocks[8]['variant'], blocks[7]['variant'])  # mechanism block follows without reboot
        self.assertEqual({b['group'] for b in blocks if b['experiment'] == 'rq2'}, {'rq2'})
        self.assertEqual(sum(a != b for a, b in zip(keys, keys[1:])), 10)
        mech = [j for b in blocks if b['experiment'] == 'mech' for j in b['jobs']]
        self.assertEqual(len(mech), 2 * 3 * 3 * 2)
        rq2 = [j for b in blocks if b['experiment'] == 'rq2' for j in b['jobs']]
        self.assertEqual(sorted({j['task_slice_ns'] or 0 for j in rq2}), [0, 100000, 500000, 1000000])
        self.assertTrue(all(j['slice_ns'] is None for j in rq2))
        paths = [j['path'] for b in blocks for j in b['jobs']]
        self.assertEqual(len(paths), len(set(paths)))

    def test_round3_plan(self):
        import overnight
        blocks = overnight.build_round3_blocks('eevdf')
        self.assertEqual([(b['series'], b['variant']) for b in blocks], [('6.6', 'eevdf'), ('6.12', 'eevdf'), ('6.12', 'cfs')])
        exp2 = blocks[0]['jobs']
        self.assertEqual(len(exp2), 8 * 3 * 4)
        self.assertEqual(sorted({j['slice_ns'] for j in exp2}), [750000, 1500000, 3000000])
        self.assertTrue(all(j['features'] == [] and j['task_slice_ns'] is None for j in exp2))
        self.assertEqual(len(blocks[1]['jobs']), 3 * 4 * 8)
        self.assertEqual(len(blocks[2]['jobs']), 3 * 8)
        self.assertEqual({b['group'] for b in blocks[1:]}, {'rq2'})
        self.assertEqual([b['variant'] for b in overnight.build_round3_blocks('cfs')], ['eevdf', 'cfs', 'eevdf'])
        paths = [j['path'] for b in blocks for j in b['jobs']]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertEqual(len(overnight.smoke_round3_blocks('eevdf')[0]['jobs']), 3)

    def test_ablation_plan(self):
        import overnight
        blocks = overnight.build_ablation_blocks('eevdf')
        self.assertEqual(len(blocks), 1)
        self.assertEqual((blocks[0]['series'], blocks[0]['variant']), ('6.6', 'eevdf'))
        jobs = blocks[0]['jobs']
        self.assertEqual(len(jobs), 3 * 4 * 6)
        self.assertTrue(all(j['slice_ns'] == 3000000 and j['task_slice_ns'] is None for j in jobs))
        self.assertEqual(sorted({tuple(j['features']) for j in jobs}),
                         [(), ('NO_PLACE_LAG',), ('NO_RUN_TO_PARITY',), ('NO_RUN_TO_PARITY', 'NO_PLACE_LAG')])
        # every case and repeat has all four conditions next to each other
        for start in range(0, len(jobs), 4):
            group = jobs[start:start + 4]
            self.assertEqual(len({(j['case']['id'], j['repeat']) for j in group}), 1)
            self.assertEqual(len({j['condition'] for j in group}), 4)
        self.assertEqual(len({j['path'] for j in jobs}), len(jobs))
        self.assertEqual(len(overnight.smoke_ablation_blocks('eevdf')[0]['jobs']), 4)

    def test_ablation_feature_expectation(self):
        import overnight
        base = {'RUN_TO_PARITY', 'PLACE_LAG', 'NO_HRTICK', 'WAKEUP_PREEMPTION'}
        self.assertEqual(overnight.expected_features(base, ['NO_RUN_TO_PARITY', 'NO_PLACE_LAG']),
                         {'NO_RUN_TO_PARITY', 'NO_PLACE_LAG', 'NO_HRTICK', 'WAKEUP_PREEMPTION'})

    def test_round4_plan(self):
        import overnight
        blocks = overnight.build_round4_blocks('eevdf')
        self.assertEqual([b['id'] for b in blocks[:3]], ['rq2f-6.12-eevdf', 'mech-6.6-eevdf', 'mech-6.6-cfs'])
        self.assertEqual(len(blocks[0]['jobs']), 5 * 3 * 6)
        self.assertEqual(sorted({j['task_slice_ns'] or 0 for j in blocks[0]['jobs']}), [0, 100000])
        self.assertEqual(sum(len(b['jobs']) for b in blocks[1:3]), 2 * 3 * 3 * 6)
        exp1 = [b for b in blocks if b['experiment'] == 'exp1']
        self.assertEqual([(b['series'], b['variant']) for b in exp1][:4],
                         [('6.12', 'eevdf'), ('6.12', 'cfs'), ('6.12', 'cfs'), ('6.12', 'eevdf')])
        self.assertEqual(sum(len(b['jobs']) for b in exp1), 24 * 2 * 4)
        self.assertTrue(all(j['slice_ns'] is None and j['path'].startswith('exp1/6.12-') for b in exp1 for j in b['jobs']))
        paths = [j['path'] for b in blocks for j in b['jobs']]
        self.assertEqual(len(paths), len(set(paths)))

    def test_round5_plan(self):
        import overnight
        blocks = overnight.build_round5_blocks(('6.6', 'eevdf'))
        self.assertEqual([(b['id'], b['series']) for b in blocks],
                         [('hrslice-6.6-eevdf', '6.6'), ('tsabl-6.12-eevdf', '6.12')])
        self.assertEqual([len(b['jobs']) for b in blocks], [5 * 3 * 6, 4 * 3 * 10])
        self.assertEqual(sorted({j['slice_ns'] for j in blocks[0]['jobs']}), [375000, 750000, 1500000, 3000000])
        self.assertTrue(all(j['task_slice_ns'] == 100000 and j['slice_ns'] is None for j in blocks[1]['jobs']))
        self.assertEqual(sorted({tuple(j['features']) for j in blocks[1]['jobs']}),
                         [(), ('NO_DELAY_DEQUEUE',), ('NO_PLACE_LAG',), ('NO_PREEMPT_SHORT',)])
        self.assertEqual([b['series'] for b in overnight.build_round5_blocks(('6.12', 'eevdf'))], ['6.12', '6.6'])
        paths = [j['path'] for b in blocks for j in b['jobs']]
        self.assertEqual(len(paths), len(set(paths)))

    def test_feature_expectation(self):
        import overnight
        base = {'GENTLE_FAIR_SLEEPERS', 'WAKEUP_PREEMPTION', 'NO_HRTICK', 'START_DEBIT'}
        self.assertEqual(overnight.expected_features(base, ['NO_GENTLE_FAIR_SLEEPERS']),
                         {'NO_GENTLE_FAIR_SLEEPERS', 'WAKEUP_PREEMPTION', 'NO_HRTICK', 'START_DEBIT'})
        self.assertEqual(overnight.expected_features(base, []), base)
