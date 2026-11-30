"""Recorder startup/cleanup tests with real pipes and child processes, without root."""
import io
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import trace_capture as capture


class CaptureTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def child(self, program, *args, pass_fds=()):
        process = subprocess.Popen([sys.executable, '-B', '-c', program, *map(str, args)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   pass_fds=pass_fds, start_new_session=True)
        def cleanup():
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
        self.addCleanup(cleanup)
        return process

    def test_only_success_status_byte_confirms_readiness(self):
        for status in (0, 1):
            with self.subTest(status=status):
                reader, writer = os.pipe()
                process = self.child('import os,sys,time; os.write(int(sys.argv[1]),bytes([int(sys.argv[2])])); time.sleep(5)',
                                     writer, status, pass_fds=(writer,))
                os.close(writer)
                try:
                    if status == 0:
                        capture.wait_ready(reader, process, timeout=2)
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'successful'):
                            capture.wait_ready(reader, process, timeout=2)
                finally:
                    os.close(reader)

    def test_missing_readiness_times_out(self):
        reader, writer = os.pipe()
        process = self.child('import time; time.sleep(5)', pass_fds=(writer,))
        os.close(writer)
        try:
            with self.assertRaises(TimeoutError):
                capture.wait_ready(reader, process, timeout=.05)
        finally:
            os.close(reader)

    def test_closed_startup_pipe_is_not_readiness(self):
        reader, writer = os.pipe()
        process = self.child('pass', pass_fds=(writer,))
        os.close(writer)
        try:
            with self.assertRaises(RuntimeError):
                capture.wait_ready(reader, process, timeout=2)
        finally:
            os.close(reader)

    def test_graceful_stop_waits_for_flush(self):
        reader, writer = os.pipe()
        output = self.root / 'flushed'
        program = '''import os,signal,sys,time
from pathlib import Path
def stop(sig, frame):
    Path(sys.argv[2]).write_text('flushed')
    raise SystemExit(0)
signal.signal(signal.SIGINT,stop)
os.write(int(sys.argv[1]),b'\\0')
while True: time.sleep(.1)
'''
        process = self.child(program, writer, output, pass_fds=(writer,))
        os.close(writer)
        try:
            capture.wait_ready(reader, process, timeout=2)
            stop = [sys.executable, '-c', 'import os,signal,sys; os.kill(int(sys.argv[1]),signal.SIGINT)',
                    str(process.pid)]
            self.assertEqual(capture.stop_recorder(process, stop), 0)
        finally:
            os.close(reader)
        self.assertEqual(output.read_text(), 'flushed')

    def controls(self, directory, *, enabled='0', tracer='nop', on='1'):
        (directory / 'events').mkdir(parents=True)
        for name, value in {'events/enable': enabled, 'current_tracer': tracer,
                            'tracing_on': on, 'trace_clock': 'local [boot]'}.items():
            (directory / name).write_text(value)

    def test_other_tracers_are_refused_without_changes(self):
        self.controls(self.root)
        (self.root / 'instances').mkdir()
        capture.assert_idle(self.root)
        other = self.root / 'instances/other'
        self.controls(other, enabled='1')
        before = capture.control_state(other)
        with self.assertRaisesRegex(RuntimeError, 'Another tracefs instance'):
            capture.assert_idle(self.root)
        self.assertEqual(capture.control_state(other), before)
        (other / 'tracing_on').write_text('0')
        with self.assertRaisesRegex(RuntimeError, 'Another tracefs instance'):
            capture.assert_idle(self.root)
        (other / 'events/enable').write_text('0')
        capture.assert_idle(self.root)
        (self.root / 'current_tracer').write_text('function_graph')
        with self.assertRaisesRegex(RuntimeError, 'Global tracing'):
            capture.assert_idle(self.root)

    def test_required_events_and_clock_are_checked(self):
        self.controls(self.root)
        (self.root / 'available_events').write_text('sched:sched_switch\nsched:sched_waking\n')
        capture.validate_events(self.root, ['sched/sched_switch', 'sched/sched_waking'])
        with self.assertRaisesRegex(RuntimeError, 'sched/sched_wakeup'):
            capture.validate_events(self.root, ['sched/sched_wakeup'])
        self.assertEqual(capture.selected_clock(self.root), 'boot')

    def test_idle_cli_needs_no_tools_and_does_not_mutate_tracefs(self):
        self.controls(self.root)
        (self.root / 'instances').mkdir()
        original = {str(path.relative_to(self.root)): path.read_bytes()
                    for path in self.root.rglob('*') if path.is_file()}
        output = io.StringIO()
        with patch.object(capture.sys, 'argv', ['trace_capture.py', '--check-idle']), \
             patch.object(capture.sys, 'platform', 'linux'), \
             patch.object(capture.os, 'geteuid', return_value=0), \
             patch.object(capture, 'tracefs_root', return_value=self.root), \
             patch.object(capture.sys, 'stdout', output), \
             patch('trace_tools.load_tools', side_effect=AssertionError('tools must not be loaded')), \
             patch.object(capture, 'capture', side_effect=AssertionError('recorder must not run')):
            self.assertEqual(capture.main(), 0)
        self.assertTrue(json.loads(output.getvalue())['idle'])
        self.assertEqual({str(path.relative_to(self.root)): path.read_bytes()
                          for path in self.root.rglob('*') if path.is_file()}, original)

    def test_idle_cli_rejects_recording_arguments(self):
        with patch.object(capture.sys, 'argv', ['trace_capture.py', '--check-idle', '/tmp/output']), \
             patch.object(capture.sys, 'platform', 'linux'), \
             patch.object(capture.os, 'geteuid', return_value=0), patch.object(capture.sys, 'stderr', io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                capture.main()
        self.assertEqual(error.exception.code, 2)

    def test_helper_protocol_handles_coalesced_ready_messages_and_finishes(self):
        real_popen = subprocess.Popen
        program = '''import json,os,sys
from pathlib import Path
root=Path(sys.argv[1])
messages=[{'event':'starting','helper_pid':os.getpid()},
          {'event':'ready','helper_pid':os.getpid(),'recorder_pid':os.getpid(),'ready_boottime_ns':1}]
sys.stdout.write(''.join(json.dumps(m)+'\\n' for m in messages)); sys.stdout.flush()
request=sys.stdin.readline()
state={'status':'complete' if request=='stop\\n' else 'failed','cleanup_ok':True}
(root/'recorder-state.json').write_text(json.dumps(state))
raise SystemExit(0 if request=='stop\\n' else 2)
'''
        commands = []
        def spawn(args, **kwargs):
            commands.append(args)
            return real_popen([sys.executable, '-B', '-c', program, str(self.root)], **kwargs)
        recorder = capture.TraceRecorder(self.root, self.root / 'tools.json', 20)
        with patch.object(capture.subprocess, 'Popen', side_effect=spawn):
            try:
                ready = recorder.start()
                self.assertEqual(ready['event'], 'ready')
                self.assertEqual(recorder.finish()['status'], 'complete')
            finally:
                recorder.abort()
        self.assertEqual(commands[0][:5], ['sudo', '-n', 'taskset', '-c', '0'])

    def test_abort_closes_control_pipe_and_waits_for_helper(self):
        real_popen = subprocess.Popen
        program = '''import json,os,sys
from pathlib import Path
root=Path(sys.argv[1])
print(json.dumps({'event':'ready','helper_pid':os.getpid()}),flush=True)
request=sys.stdin.readline()
(root/'aborted').write_text('eof' if request=='' else request)
'''
        def spawn(args, **kwargs):
            return real_popen([sys.executable, '-B', '-c', program, str(self.root)], **kwargs)
        recorder = capture.TraceRecorder(self.root, self.root / 'tools.json', 20)
        with patch.object(capture.subprocess, 'Popen', side_effect=spawn):
            recorder.start()
            recorder.abort()
        self.assertEqual((self.root / 'aborted').read_text(), 'eof')
        self.assertIsNotNone(recorder.process.returncode)

    def test_private_services_flush_and_cleanup_on_stop_or_parent_eof(self):
        from trace_analysis import FTRACE_EVENTS
        for abort in (False, True):
            with self.subTest(abort=abort):
                directory = self.root / ('abort' if abort else 'stop')
                directory.mkdir()
                output = directory / 'output'
                output.mkdir()
                tracefs = directory / 'tracefs'
                self.controls(tracefs)
                (tracefs / 'instances').mkdir()
                (tracefs / 'available_events').write_text('\n'.join(e.replace('/', ':') for e in FTRACE_EVENTS))
                original = capture.control_state(tracefs)
                binary = directory / 'tracebox'
                binary.write_text(f'#!{sys.executable}\n' + '''import os,signal,sys,time
from pathlib import Path
applet=sys.argv[1]
stop=Path(os.environ['PERFETTO_CONSUMER_SOCK_NAME']+'.stop')
if applet=='trigger_perfetto':
    stop.write_text('stop')
    raise SystemExit(0)
if applet in ('traced','traced_probes'):
    def terminate(*_): raise SystemExit(0)
    signal.signal(signal.SIGTERM,terminate)
    key='TRACED_NOTIFY_FD' if applet=='traced' else 'TRACED_PROBES_NOTIFY_FD'
    os.write(int(os.environ[key]),b'1')
    while True: time.sleep(.01)
fd=int(sys.argv[sys.argv.index('--notify-fd')+1])
output=Path(sys.argv[sys.argv.index('-o')+1])
os.write(fd,b'\\0')
while not stop.exists(): time.sleep(.01)
output.write_bytes(b'flushed fake trace')
''')
                binary.chmod(0o755)
                tools={'tools':{'tracebox':{'path':str(binary),'sha256':capture.digest(binary)}}}
                def configure(instance):
                    self.controls(instance, on='0')
                    stats=instance/'per_cpu/cpu2'
                    stats.mkdir(parents=True)
                    (stats/'stats').write_text('overrun: 0\n')
                def remove(instance):
                    stats=capture.cpu_stats(instance)
                    shutil.rmtree(instance)
                    return stats
                reader,writer=os.pipe()
                if not abort: os.write(writer,b'stop\n')
                os.close(writer)
                with os.fdopen(reader) as control, \
                     patch.object(capture,'tracefs_root',return_value=tracefs), \
                     patch.object(capture,'configure_instance',side_effect=configure), \
                     patch.object(capture,'remove_instance',side_effect=remove), \
                     patch.object(capture,'boottime_ns',side_effect=__import__('time').monotonic_ns), \
                     patch.object(capture.os,'chown'), patch.object(capture.sys,'stdin',control), \
                     patch.object(capture.sys,'stdout',io.StringIO()), \
                     patch('trace_tools.load_tools',return_value=tools):
                    if abort:
                        with self.assertRaisesRegex(RuntimeError,'aborted'):
                            capture.capture(output,directory/'tools.json',10,'cis7000-test',os.getuid(),os.getgid())
                    else:
                        capture.capture(output,directory/'tools.json',10,'cis7000-test',os.getuid(),os.getgid())
                state=json.loads((output/'recorder-state.json').read_text())
                self.assertEqual(state['status'],'failed' if abort else 'complete')
                self.assertTrue(state['cleanup_ok'])
                self.assertEqual(len(state['services']),3)
                self.assertTrue(all(p['group_clean'] for p in state['services']))
                self.assertEqual((output/'trace.pftrace').read_bytes(),b'flushed fake trace')
                self.assertEqual(capture.control_state(tracefs),original)
                self.assertEqual(list((tracefs/'instances').iterdir()),[])

    @unittest.skipUnless(sys.platform == 'linux', 'Requires Linux /proc process-group inspection')
    def test_cleanup_reaps_descendants_after_group_leader_exits(self):
        process=self.child('import os,time\nif os.fork()==0: time.sleep(30)\nelse: os._exit(0)')
        process.wait(timeout=3)
        self.assertTrue(capture.live_group_members(process.pid))
        capture.terminate_owned_group(process)
        self.assertEqual(capture.live_group_members(process.pid),[])


if __name__ == '__main__':
    unittest.main()
