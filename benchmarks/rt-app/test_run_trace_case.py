"""Diagnostic workload process handling, clock anchors, and privilege checks."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import run_trace_case as worker
from sweep import make_config


class TraceWorkloadTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        binary = self.root / 'work/build-rt-app/src/rt-app'
        binary.parent.mkdir(parents=True)
        binary.write_text(f'#!{sys.executable}\n' + '''import json,time
from pathlib import Path
config=json.loads(Path('workload.json').read_text())
task=config['tasks']['periodic']; phase=task['phases']['work']; c=phase['run']; p=phase['timer']['period']
cal=config['global']['calibration']; n=task['loop']
header='# idx perf run period start end rel_st slack c_duration c_period wu_lat\\n'
rows=[]
for i in range(n):
    start=500000+i*p
    rows.append(f'{i} {c//cal} {c} {p} {start} {start+p} {i*p} {p-c} {c} {p} 0\\n')
Path('rt-app-periodic-0.log').write_text(header+''.join(rows))
print(f'pLoad = {cal}ns',flush=True)
time.sleep(.1)
''')
        binary.chmod(0o755)
        self.case=dict(id='synthetic',work_us=1000,period_us=10000,workers=0,families=['test'])
        self.meta=dict(case=self.case,calibration=20,min_seconds=.05,min_jobs=1,warmup=False,
                       kernel='6.6.0-cis7000-eevdf',variant='eevdf',repeat=1,kind='diagnostic')
        self.threads=[dict(name='periodic-0',tid=123,affinity=[2],policy=0,nice=0,
                           cgroup='same',autogroup='same')]

    def test_stage_records_process_threads_and_aligned_clock_anchors(self):
        config=make_config(self.case,20,min_seconds=.05,min_jobs=1)
        recorder=SimpleNamespace(assert_running=Mock())
        with patch.object(worker,'ROOT',self.root), patch.object(worker,'threads',return_value=self.threads), \
             patch.object(worker,'boottime_ns',side_effect=time.monotonic_ns):
            result=worker.run_stage(self.root/'measured',config,self.meta,time.time()+120,recorder)
        metadata=json.loads((self.root/'measured/metadata.json').read_text())
        self.assertEqual(result['completed'],5)
        self.assertEqual(metadata['returncode'],0)
        self.assertGreater(metadata['pid'],1)
        for clock in ('boottime_ns','monotonic_ns'):
            self.assertLessEqual(metadata['started_'+clock],metadata['threads_verified_'+clock])
            self.assertLessEqual(metadata['threads_verified_'+clock],metadata['finished_'+clock])
        recorder.assert_running.assert_called()

    def test_recorder_failure_stops_workload_and_preserves_metadata(self):
        config=make_config(self.case,20,min_seconds=.05,min_jobs=1)
        recorder=SimpleNamespace(assert_running=Mock())
        recorder.assert_running.side_effect=RuntimeError('recorder disappeared')
        with patch.object(worker,'ROOT',self.root), patch.object(worker,'threads',return_value=self.threads), \
             patch.object(worker,'boottime_ns',side_effect=time.monotonic_ns):
            with self.assertRaisesRegex(RuntimeError,'recorder disappeared'):
                worker.run_stage(self.root/'failed',config,self.meta,time.time()+120,recorder)
        metadata=json.loads((self.root/'failed/metadata.json').read_text())
        self.assertNotEqual(metadata['returncode'],0)
        self.assertIn('finished_boottime_ns',metadata)
        with self.assertRaises(ProcessLookupError):
            os.kill(metadata['pid'],0)

    def test_root_rt_app_workloads_are_rejected_before_creating_attempt(self):
        output=self.root/'root-attempt'
        with patch.object(worker.sys,'platform','linux'), patch.object(worker.os,'getuid',return_value=0):
            with self.assertRaisesRegex(RuntimeError,'normal Linux benchmark user'):
                worker.run(SimpleNamespace(),output)
        self.assertFalse(output.exists())


if __name__=='__main__':
    unittest.main()
