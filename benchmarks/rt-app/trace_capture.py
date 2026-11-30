#!/usr/bin/env python3
"""Own one private tracefs instance and a foreground Perfetto recorder.

The normal-user worker talks to this root helper through stdin/stdout. Perfetto's
readiness FD is created inside the helper, so sudo never has to preserve it.
"""
import argparse
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import time
import uuid

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from artifacts import digest, read, require, save

ROOT = Path(__file__).resolve().parents[2]
READY_TIMEOUT = 35
STOP_TIMEOUT = 15
GLOBAL_CONTROLS = ('current_tracer', 'tracing_on', 'events/enable', 'trace_clock')


def boottime_ns():
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)


def tracefs_root():
    for root in (Path('/sys/kernel/tracing'), Path('/sys/kernel/debug/tracing')):
        if (root / 'available_events').is_file() and (root / 'instances').is_dir():
            return root
    raise RuntimeError('tracefs is not mounted; tracing setup must mount it first')


def control_state(root):
    return {name: (root / name).read_text().strip() for name in GLOBAL_CONTROLS}


def assert_idle(root):
    state = control_state(root)
    require(state['current_tracer'] == 'nop' and state['events/enable'] == '0',
            'Global tracing is already configured; refusing to disturb another session')
    for instance in (root / 'instances').iterdir():
        if not instance.is_dir():
            continue
        state = control_state(instance)
        # tracing_on=0 stops buffer writes, but configured event callbacks or a
        # function tracer can still perturb a supposedly untraced workload.
        require(state['current_tracer'] == 'nop' and state['events/enable'] == '0',
                f'Another tracefs instance is configured: {instance.name}')


def validate_events(root, names):
    available = set((root / 'available_events').read_text().split())
    missing = sorted(name for name in names if name.replace('/', ':') not in available)
    require(not missing, 'Required scheduler events are unavailable: ' + ', '.join(missing))


def selected_clock(instance):
    match = re.search(r'\[([^]]+)\]', (instance / 'trace_clock').read_text())
    require(match is not None, 'Cannot determine the tracefs timestamp clock')
    return match.group(1)


def cpu_stats(instance):
    return {path.parent.name: path.read_text()
            for path in sorted((instance / 'per_cpu').glob('cpu*/stats'))}


def wait_ready(fd, process, timeout=READY_TIMEOUT, success=b'\0'):
    """Only the documented zero status byte establishes recorder readiness."""
    end = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while time.monotonic() < end:
            if selector.select(min(.25, max(0, end - time.monotonic()))):
                require(os.read(fd, 1) == success, 'Perfetto did not report successful data-source startup')
                require(process.poll() is None, 'Perfetto exited during startup')
                return
            require(process.poll() is None, 'Perfetto exited before reporting readiness')
    raise TimeoutError('Timed out waiting for Perfetto data sources')


def stop_recorder(process, stop_command, *, env=None, log=None):
    """Request a stop over Perfetto IPC, then wait for the client to flush its file."""
    if process.poll() is None:
        subprocess.run(stop_command, env=env, stdin=subprocess.DEVNULL,
                       stdout=log, stderr=log, check=True, timeout=10)
        try:
            process.wait(timeout=STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)
            raise RuntimeError('Perfetto did not finish flushing; recorder group was killed')
    return process.returncode


def start_service(tracebox, applet, notify_name, environment, log, owned):
    reader, writer = os.pipe()
    try:
        process = subprocess.Popen([tracebox, applet],
            env=dict(environment, **{notify_name: str(writer)}), stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT, pass_fds=(writer,), start_new_session=True)
        owned.append((applet, process))
        os.close(writer)
        writer = None
        wait_ready(reader, process, success=b'1')
        return process
    finally:
        os.close(reader)
        if writer is not None:
            os.close(writer)


def live_group_members(group):
    """Zombie descendants hold no tracefs handles; count only live processes."""
    found = []
    for path in Path('/proc').glob('[0-9]*/stat'):
        try:
            fields = path.read_text().rsplit(')', 1)[1].split()
            if int(fields[2]) == group and fields[0] != 'Z':
                found.append(int(path.parent.name))
        except (FileNotFoundError, ProcessLookupError):
            pass
    return found


def terminate_owned_group(process):
    # The leader may have exited while descendants still retain tracing handles.
    # Every group here was created by us with start_new_session=True.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass
    if live_group_members(process.pid):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait(timeout=3)
    limit = time.monotonic() + 3
    while live_group_members(process.pid) and time.monotonic() < limit:
        time.sleep(.05)
    require(not live_group_members(process.pid), 'Owned recorder descendants survived cleanup')


def configure_instance(instance):
    (instance / 'tracing_on').write_text('0')
    (instance / 'trace_clock').write_text('boot')


def remove_instance(instance):
    (instance / 'tracing_on').write_text('0')
    stats = cpu_stats(instance)
    instance.rmdir()
    return stats


@contextmanager
def interruptible():
    def interrupted(signum, _frame):
        raise InterruptedError(f'Recorder helper interrupted by signal {signum}')
    old = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def emit(message):
    print(json.dumps(message), flush=True)


def capture(output, manifest_path, watchdog_seconds, instance_name, uid, gid):
    from trace_analysis import build_trace_config, FTRACE_EVENTS
    from trace_tools import load_tools

    output = Path(output).resolve()
    require(output.is_dir() and output.stat().st_uid == uid, 'Output must be owned by the benchmark user')
    require(re.fullmatch(r'cis7000-[a-z0-9-]+', instance_name), 'Invalid private tracefs instance name')
    require(math.isfinite(watchdog_seconds) and 0 < watchdog_seconds <= 86400, 'Invalid recorder watchdog')
    owned = ('trace.pftrace', 'trace-config.pbtxt', 'recorder.log', 'recorder-state.json')
    require(not any((output / name).exists() or (output / name).is_symlink() for name in owned),
            'Existing recorder artifacts are preserved')
    state = dict(schema_version=1, helper_pid=os.getpid(), instance_name=instance_name,
                 readiness='notify-fd', watchdog_seconds=watchdog_seconds, cleanup_ok=False,
                 started_boottime_ns=boottime_ns())
    emit(dict(event='starting', helper_pid=os.getpid()))
    root = tracefs_root()
    instance = root / 'instances' / instance_name
    recorder = None
    owned_processes = []
    sockets = None
    environment = None
    stop_command = None
    created = False
    before = None
    error = None
    try:
        tools = load_tools(ROOT, manifest_path)
        state['tool_sha256'] = tools['tools']['tracebox']['sha256']
        assert_idle(root)
        validate_events(root, FTRACE_EVENTS)
        before = control_state(root)
        state['global_before'] = before
        instance.mkdir()  # Never reuse or remove somebody else's instance.
        created = True
        configure_instance(instance)
        require(selected_clock(instance) == 'boot', 'Kernel does not provide the required boot trace clock')
        state['trace_clock'] = 'boot'
        state['kernel_stats_before'] = cpu_stats(instance)
        config = output / 'trace-config.pbtxt'
        config.write_text(build_trace_config(instance_name, math.ceil(watchdog_seconds * 1000)))
        state['config_sha256'] = digest(config)
        sockets = tempfile.TemporaryDirectory(prefix='cis7000-perfetto-')
        environment = dict(os.environ,
            PERFETTO_PRODUCER_SOCK_NAME=str(Path(sockets.name) / 'producer'),
            PERFETTO_CONSUMER_SOCK_NAME=str(Path(sockets.name) / 'consumer'))
        for key in ('TRACED_NOTIFY_FD', 'TRACED_PROBES_NOTIFY_FD', 'TRACED_PERF_NOTIFY_FD'):
            environment.pop(key, None)
        tracebox = tools['tools']['tracebox']['path']
        state.update(stop_method='trigger', stop_trigger=instance_name + '-stop')
        stop_command = [tracebox, 'trigger_perfetto', state['stop_trigger']]
        reader, writer = os.pipe()
        try:
            with (output / 'recorder.log').open('w') as log:
                # Autostart adds --reset-ftrace; explicit private services avoid
                # changing global tracefs configuration or sharing system sockets.
                start_service(tracebox, 'traced', 'TRACED_NOTIFY_FD', environment, log, owned_processes)
                start_service(tracebox, 'traced_probes', 'TRACED_PROBES_NOTIFY_FD', environment, log, owned_processes)
                recorder = subprocess.Popen(
                    [tracebox, 'perfetto', '--notify-fd', str(writer), '--no-clobber',
                     '--txt', '-c', str(config), '-o', str(output / 'trace.pftrace')],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    env=environment, pass_fds=(writer,), start_new_session=True)
                owned_processes.append(('perfetto', recorder))
                os.close(writer)
                writer = None
                state['recorder_pid'] = recorder.pid
                wait_ready(reader, recorder)
                require(selected_clock(instance) == 'boot', 'Recorder changed the required trace clock')
                state['ready_boottime_ns'] = boottime_ns()
                save(output / 'recorder-state.json', state)
                emit(dict(event='ready', helper_pid=os.getpid(), recorder_pid=recorder.pid,
                          ready_boottime_ns=state['ready_boottime_ns']))
                limit = time.monotonic() + watchdog_seconds
                with selectors.DefaultSelector() as selector:
                    selector.register(sys.stdin, selectors.EVENT_READ)
                    while True:
                        require(recorder.poll() is None, 'Recorder stopped before the workload requested a flush')
                        require(all(process.poll() is None for _, process in owned_processes),
                                'A private recorder service exited unexpectedly')
                        require(time.monotonic() < limit, 'Recorder watchdog expired')
                        if selector.select(.25):
                            request = sys.stdin.readline()
                            require(request == 'stop\n', 'Workload aborted or control connection closed')
                            state['stop_requested_boottime_ns'] = boottime_ns()
                            break
                state['returncode'] = stop_recorder(recorder, stop_command, env=environment, log=log)
                require(state['returncode'] == 0, 'Perfetto exited unsuccessfully')
                require((output / 'trace.pftrace').stat().st_size > 0, 'Perfetto produced an empty trace')
        finally:
            os.close(reader)
            if writer is not None:
                os.close(writer)
    except BaseException as exc:
        error = exc
        state['error'] = str(exc)
    finally:
        # Ignore further stop signals while bounded cleanup drains/kills our own recorder.
        previous = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            if recorder is not None:
                try:
                    with (output / 'recorder.log').open('a') as log:
                        state['returncode'] = stop_recorder(recorder, stop_command, env=environment, log=log)
                except Exception as exc:
                    state['cleanup_error'] = str(exc)
                    error = error or exc
            processes_clean = True
            state['services'] = []
            for name, process in reversed(owned_processes):
                try:
                    terminate_owned_group(process)
                    state['services'].append(dict(name=name, pid=process.pid,
                                                  returncode=process.returncode, group_clean=True))
                except Exception as exc:
                    processes_clean = False
                    state['cleanup_error'] = str(exc)
                    error = error or exc
            state['owned_processes_reaped'] = processes_clean
            if created:
                try:
                    state['kernel_stats_after'] = remove_instance(instance)
                    state['instance_removed'] = True
                except Exception as exc:
                    state['cleanup_error'] = str(exc)
                    error = error or exc
            if sockets is not None:
                try:
                    sockets.cleanup()
                    state['socket_directory_removed'] = True
                except Exception as exc:
                    state['cleanup_error'] = str(exc)
                    error = error or exc
            after = control_state(root)
            state['global_after'] = after
            if before is not None and after != before:
                exc = RuntimeError('Global tracefs controls changed; inspect the node before another benchmark')
                state['cleanup_error'] = str(exc)
                error = error or exc
            state['cleanup_ok'] = (created and state.get('instance_removed', False) and before == after
                                   and processes_clean and state.get('socket_directory_removed', False))
            state['finished_boottime_ns'] = boottime_ns()
            state['status'] = 'complete' if error is None and state['cleanup_ok'] else 'failed'
            save(output / 'recorder-state.json', state)
            for name in owned:
                path = output / name
                if path.exists() and not path.is_symlink():
                    os.chown(path, uid, gid)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    if error is not None:
        raise RuntimeError(str(error)) from error
    require(state['cleanup_ok'], 'Recorder cleanup was not verified')
    return state


class TraceRecorder:
    """Normal-user side of the bounded root recorder protocol."""
    def __init__(self, output, manifest_path, watchdog_seconds):
        self.output = Path(output)
        self.manifest_path = Path(manifest_path)
        self.watchdog_seconds = watchdog_seconds
        self.instance_name = f'cis7000-{os.getpid()}-{uuid.uuid4().hex[:12]}'
        self.process = None
        self.helper_pid = None
        self.log = None

    def start(self):
        self.log = (self.output / 'recorder-helper.log').open('w')
        self.process = subprocess.Popen(
            ['sudo', '-n', 'taskset', '-c', '0', '/usr/bin/python3', '-I', '-B',
             str(Path(__file__).resolve()), str(self.output), '--tool-manifest', str(self.manifest_path),
             '--watchdog-seconds', str(self.watchdog_seconds), '--instance-name', self.instance_name],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log,
            bufsize=0, start_new_session=True)
        end = time.monotonic() + READY_TIMEOUT + 30  # Includes tool verification before startup.
        pending = b''
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self.process.stdout, selectors.EVENT_READ)
                while time.monotonic() < end:
                    if selector.select(.25):
                        chunk = os.read(self.process.stdout.fileno(), 4096)
                        require(chunk, 'Recorder helper closed its startup pipe')
                        pending += chunk
                        require(len(pending) < 65536, 'Recorder helper startup response is too large')
                        while b'\n' in pending:
                            line, pending = pending.split(b'\n', 1)
                            message = json.loads(line)
                            if message['event'] == 'starting':
                                self.helper_pid = int(message['helper_pid'])
                            elif message['event'] == 'ready':
                                self.helper_pid = int(message['helper_pid'])
                                self.assert_running()
                                return message
                    self.assert_running()
            raise TimeoutError('Recorder helper did not become ready')
        except BaseException:
            self.abort()
            raise

    def assert_running(self):
        require(self.process is not None and self.process.poll() is None,
                'Recorder helper stopped unexpectedly; inspect recorder logs')

    def finish(self):
        self.assert_running()
        self.process.stdin.write(b'stop\n')
        self.process.stdin.flush()
        self.process.stdin.close()
        try:
            code = self.process.wait(timeout=STOP_TIMEOUT + 15)
            require(code == 0, 'Recorder helper failed; inspect recorder-state.json')
            state = read(self.output / 'recorder-state.json')
            require(state['status'] == 'complete' and state['cleanup_ok'], 'Recorder did not complete cleanly')
            return state
        finally:
            self.close()

    def abort(self):
        if self.process is not None and self.process.poll() is None:
            if self.process.stdin and not self.process.stdin.closed:
                self.process.stdin.close()  # EOF requests cleanup, never successful completion.
            try:
                self.process.wait(timeout=STOP_TIMEOUT + 15)
            except subprocess.TimeoutExpired:
                if self.helper_pid and self.helper_pid > 1:
                    subprocess.run(['sudo', '-n', 'kill', '-TERM', str(self.helper_pid)], check=False, timeout=10)
                try:
                    self.process.wait(timeout=STOP_TIMEOUT + 10)
                except subprocess.TimeoutExpired:
                    raise RuntimeError('Recorder helper is stuck; inspect its PID and private tracefs instance')
        self.close()

    def close(self):
        if self.process is not None:
            for stream in (self.process.stdout, self.process.stdin):
                if stream is not None and not stream.closed:
                    stream.close()
        if self.log is not None and not self.log.closed:
            self.log.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, nargs='?')
    parser.add_argument('--tool-manifest', type=Path)
    parser.add_argument('--watchdog-seconds', type=float)
    parser.add_argument('--instance-name')
    parser.add_argument('--check-idle', action='store_true',
                        help='Read-only guard: reject configured tracing before an untraced workload')
    args = parser.parse_args()
    require(sys.platform == 'linux' and os.geteuid() == 0, 'Recorder helper must run through sudo on Linux')
    recording_args = (args.output, args.tool_manifest, args.watchdog_seconds, args.instance_name)
    if args.check_idle:
        if any(value is not None for value in recording_args):
            parser.error('--check-idle does not accept recording arguments')
        root = tracefs_root()
        assert_idle(root)
        emit(dict(idle=True, tracefs=str(root), global_state=control_state(root)))
        return 0
    if any(value is None for value in recording_args):
        parser.error('Recording requires OUTPUT, --tool-manifest, --watchdog-seconds, and --instance-name')
    uid, gid = int(os.environ['SUDO_UID']), int(os.environ['SUDO_GID'])
    require(uid > 0, 'Root workloads are not supported; invoke tracing as the benchmark user')
    os.sched_setaffinity(0, {0})
    with interruptible():
        capture(args.output, args.tool_manifest, args.watchdog_seconds, args.instance_name, uid, gid)


if __name__ == '__main__':
    main()
