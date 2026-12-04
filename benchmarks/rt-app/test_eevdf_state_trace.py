import json
from pathlib import Path
import tempfile
import unittest

import eevdf_state_trace as trace

SNAPSHOT = '''cpu#2, 2000.000 MHz
  .nr_running                    : 3
  .curr->pid                     : 1234

cfs_rq[2]:/user.slice/x
  .exec_clock                    : 0.000000
  .min_vruntime                  : 99.000000
  .avg_vruntime                  : 100.000000
  .nr_running                    : 3

rt_rq[2]:
  .rt_nr_running                 : 0

runnable tasks:
 S            task   PID         tree-key  switches  prio     wait-time             sum-exec        sum-sleep
-------------------------------------------------------------------------------------------------------------
>R    background-1  1234        99.500000 E       101.000000         3.000000        50.000000     10   120         0.000000        50.000000         0.000000         0.000000 0 0 /user.slice/x
 R    background-2  1236        99.800000 E       102.500000         3.000000        49.000000     10   120         0.000000        49.000000         0.000000         0.000000 0 0 /user.slice/x
 R      periodic-0  1235       100.200000 N       103.200000         3.000000         5.000000     20   120         0.000000         5.000000         0.000000         0.000000 0 0 /user.slice/x
 S       ksoftirqd/2   30         1.000000 E         4.000000         3.000000         1.000000      5   120         0.000000         1.000000         0.000000         0.000000 0 0 /
'''

EVENTS = '''# tracer: nop
      background-1-1234    [002] d..2.     1.010000: sched_wakeup: comm=periodic-0 pid=1235 prio=120 target_cpu=002
      background-1-1234    [002] d..2.     1.011200: sched_switch: prev_comm=background-1 prev_pid=1234 prev_prio=120 prev_state=R ==> next_comm=background-2 next_pid=1236 next_prio=120
      background-2-1236    [002] d..2.     1.013500: sched_switch: prev_comm=background-2 prev_pid=1236 prev_prio=120 prev_state=R ==> next_comm=periodic-0 next_pid=1235 next_prio=120
'''


class EevdfStateTraceTest(unittest.TestCase):
    def test_parse_snapshot(self):
        snap = trace.parse_snapshot(SNAPSHOT)
        self.assertEqual(snap['cfs_rq']['/user.slice/x']['avg_vruntime'], 100_000_000)
        names = [t['comm'] for t in snap['tasks']]
        self.assertEqual(names, ['background-1', 'background-2', 'periodic-0', 'ksoftirqd/2'])
        first = snap['tasks'][0]
        self.assertTrue(first['running'] and first['eligible'])
        self.assertEqual((first['vruntime'], first['deadline'], first['group']),
                         (99_500_000, 101_000_000, '/user.slice/x'))
        self.assertEqual(trace.ns('-1', '048576'), -1_048_576)

    def test_parse_612_task_lines(self):
        block = SNAPSHOT.replace(
            ' R      periodic-0  1235       100.200000 N       103.200000         3.000000',
            ' S      periodic-0  1235       100.200000 N       103.200000 S         0.100000')
        block = block.replace('         3.000000        50.000000     10', '   '
                              '      3.000000        50.000000     10', 1)
        snap = trace.parse_snapshot(block)
        periodic = next(t for t in snap['tasks'] if t['comm'] == 'periodic-0')
        self.assertEqual((periodic['state'], periodic['custom_slice'], periodic['slice'], periodic['sum_exec']),
                         ('S', True, 100_000, 5_000_000))
        self.assertFalse(snap['tasks'][0]['custom_slice'])

    def test_cpu_section(self):
        text = 'Sched Debug\ncpu#1, 1 MHz\nA\ncpu#2, 1 MHz\nB\ncpu#3, 1 MHz\nC\n'
        self.assertEqual(trace.cpu_section(text), 'cpu#2, 1 MHz\nB\n')

    def test_analyze_case(self):
        period, t_first = 10_000, 1_000_000
        rows = []
        for k, late in enumerate((0, 3_500, 0)):
            start = t_first + k * period + late
            slack = t_first + (k + 1) * period - (start + 1000)
            rows.append([k, 29, 1000, period, start, start + 1000, 0, slack, 1000, period, max(0, -slack)])
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / 'workload.json').write_text(json.dumps(
                {'tasks': {'periodic': {'phases': {'work': {'timer': {'period': period}}}}}}))
            (folder / 'rt-app-periodic-0.log').write_text(
                '#' + ' '.join(trace.RT_APP_FIELDS) + '\n' + '\n'.join(' '.join(map(str, r)) for r in rows) + '\n')
            (folder / 'snapshots.txt').write_text(f'@@ 1010500000 1010600000\n{SNAPSHOT}')
            (folder / 'sched-events.txt').write_text(EVENTS)
            snaps, events, wakes = trace.analyze_case(folder)
            (folder / 'run.json').write_text(json.dumps({'task_slice': {'applied_monotonic_us': 1_015_000}}))
            self.assertEqual(trace.analyze_case(folder)[2], [])  # job 1 was released before the slice applied
        self.assertEqual(len(snaps), 3)  # rt-app threads only
        periodic = next(r for r in snaps if r['task'] == 'periodic-0')
        self.assertEqual((periodic['lag_ms'], periodic['eligible'], periodic['deadline_minus_V_ms']), (-0.2, 0, 3.2))
        self.assertEqual(len(events), 3)
        self.assertEqual(len(wakes), 1)
        w = wakes[0]
        self.assertEqual((w['job'], w['lateness_ms'], w['wait_after_wakeup_ms']), (1, 3.5, 3.5))
        self.assertEqual((w['running'], w['periodic_eligible'], w['hogs_eligible_with_earlier_deadline']),
                         ('background-1', 0, 2))
        self.assertEqual((w['hogs_run_while_waiting'], w['switches_while_waiting']), ('background-2', 1))
        # The snapshot was taken after the wake-up, so there is no 'before' snapshot here.
        self.assertNotIn('before_wakeup_state', w)
        self.assertEqual(snaps[0]['queued_sleepers'], 0)
        summary = trace.run_summary(Path('x'), wakes)
        self.assertEqual((summary['jobs'], summary['late_over_1ms'], summary['lateness_max_ms']), (1, 1, 3.5))


if __name__ == '__main__':
    unittest.main()
