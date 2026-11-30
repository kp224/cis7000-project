"""Optional native SQL integration test; set PERFETTO_TEST_PROCESSOR on Linux."""
import copy
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from artifacts import digest
from test_trace_analysis import write_valid_diagnostic
from trace_analysis import analyze_trace


TEXT_TRACE = '''
packet { timestamp: 2497000000 ftrace_stats { phase: START_OF_TRACE
  cpu_stats { cpu: 0 overrun: 0 commit_overrun: 0 dropped_events: 0 read_events: 0 }
  cpu_stats { cpu: 2 overrun: 0 commit_overrun: 0 dropped_events: 0 read_events: 0 }
} }
packet { timestamp: 2497500000 process_tree {
  processes { pid: 40 ppid: 1 cmdline: "rt-app" }
  threads { tid: 42 tgid: 40 name: "periodic-0" }
} }
packet { ftrace_events { cpu: 0
  event { timestamp: 2498000000 pid: 40 task_newtask { pid: 42 comm: "periodic-0" clone_flags: 65536 oom_score_adj: 0 } }
  event { timestamp: 2498500000 pid: 0 sched_switch { prev_comm: "swapper/0" prev_pid: 0 prev_prio: 120 prev_state: 0 next_comm: "periodic-0" next_pid: 42 next_prio: 120 } }
  event { timestamp: 2498700000 pid: 42 sched_switch { prev_comm: "periodic-0" prev_pid: 42 prev_prio: 120 prev_state: 0 next_comm: "swapper/0" next_pid: 0 next_prio: 120 } }
} }
packet { ftrace_events { cpu: 2
  event { timestamp: 2499000000 pid: 40 sched_waking { comm: "periodic-0" pid: 42 prio: 120 target_cpu: 2 } }
  event { timestamp: 2499100000 pid: 40 sched_wakeup { comm: "periodic-0" pid: 42 prio: 120 target_cpu: 2 } }
  event { timestamp: 2500000000 pid: 0 sched_switch { prev_comm: "swapper/2" prev_pid: 0 prev_prio: 120 prev_state: 0 next_comm: "periodic-0" next_pid: 42 next_prio: 120 } }
  event { timestamp: 2530100000 pid: 42 sched_process_exit { comm: "periodic-0" pid: 42 tgid: 40 prio: 120 } }
  event { timestamp: 2530200000 pid: 42 sched_switch { prev_comm: "periodic-0" prev_pid: 42 prev_prio: 120 prev_state: 16 next_comm: "swapper/2" next_pid: 0 next_prio: 120 } }
} }
packet { timestamp: 2540000000 ftrace_stats { phase: END_OF_TRACE
  cpu_stats { cpu: 0 overrun: 0 commit_overrun: 0 dropped_events: 0 read_events: 100 }
  cpu_stats { cpu: 2 overrun: 0 commit_overrun: 0 dropped_events: 0 read_events: 100 }
} }
packet { timestamp: 2541000000 trace_stats { buffer_stats {
  buffer_size: 67108864 bytes_written: 1000 bytes_overwritten: 0
  chunks_written: 10 chunks_overwritten: 0 chunks_discarded: 0
} } }
'''


@unittest.skipUnless(os.environ.get('PERFETTO_TEST_PROCESSOR'), 'Set PERFETTO_TEST_PROCESSOR to run native Perfetto integration')
class NativePerfettoTest(unittest.TestCase):
    def test_actual_proto_and_scheduler_query(self):
        processor = os.environ['PERFETTO_TEST_PROCESSOR']
        version = subprocess.check_output([processor, '--version'], text=True, timeout=15).strip()
        self.assertIn('v59.1', version)
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / 'diagnostic'
            plan, _, _ = write_valid_diagnostic(directory)
            text = Path(temp) / 'trace.textproto'
            text.write_text(TEXT_TRACE)
            subprocess.run([processor, 'util', 'text_to_binary', str(text), str(directory / 'trace.pftrace')],
                           check=True, timeout=30)
            tools = copy.deepcopy(plan['tracing']['tools'])
            tools['tools']['trace_processor_shell'].update(path=processor, sha256=digest(processor), version=version)
            health = analyze_trace(directory, tools)
            self.assertTrue(health['valid'], health['errors'])
            self.assertEqual(health['validation']['thread_metrics'][0]['on_cpu_ns'], 30_000_000)
            self.assertEqual(health['validation']['trace_bounds_ns'], [2498000000, 2530200000])


if __name__ == '__main__':
    unittest.main()
