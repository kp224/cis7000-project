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
