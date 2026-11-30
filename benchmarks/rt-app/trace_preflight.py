"""Recorded per-boot Perfetto initialization outside all benchmark intervals."""
from pathlib import Path
import re
import subprocess

from artifacts import digest, read, require, save
from sweep import file_hashes

MEMFD_NOTICE = re.compile(r'^\[\s*\d+\.\d+\] tracebox\[\d+\]: memfd_create\(\) called without MFD_EXEC or MFD_NOEXEC_SEAL set$')


def startup_messages(before, after):
    first, last = before.splitlines(), after.splitlines()
    require(last[:len(first)] == first, 'Kernel log changed unexpectedly during tracing preflight')
    added = last[len(first):]
    require(all(MEMFD_NOTICE.fullmatch(line) for line in added),
            'Unexpected kernel message during tracing preflight')
    return added


def validate_preflight(directory, proof, tools, boot_id):
    directory = Path(directory)
    require(file_hashes(directory) == proof['sha256'], 'Tracing preflight checksum mismatch')
    result = read(directory / 'preflight.json')
    recorder = read(directory / 'recorder-state.json')
    require(result['status'] == 'complete' and result['boot_id'] == boot_id
            and result['tools'] == tools, 'Tracing preflight identity differs')
    require((directory / 'taint-before.txt').read_text().strip() == '0'
            and (directory / 'taint-after.txt').read_text().strip() == '0', 'Preflight kernel is tainted')
    added = startup_messages((directory / 'dmesg-before.txt').read_text(),
                             (directory / 'dmesg-after.txt').read_text())
    require(added == result['startup_messages'], 'Tracing startup messages differ')
    require(recorder['status'] == 'complete' and recorder['returncode'] == 0
            and recorder['cleanup_ok'] and recorder['instance_removed']
            and recorder['socket_directory_removed'] and recorder['owned_processes_reaped']
            and recorder['global_before'] == recorder['global_after'], 'Preflight recorder cleanup failed')
    require(recorder['tool_sha256'] == tools['tools']['tracebox']['sha256']
            and recorder['config_sha256'] == digest(directory / 'trace-config.pbtxt'), 'Preflight recorder identity differs')
    require((directory / 'trace.pftrace').stat().st_size > 0, 'Empty preflight trace')
    return result


def capture_preflight(directory, tools_manifest, portable_tools, boot_id):
    from trace_capture import TraceRecorder
    directory = Path(directory)
    directory.mkdir()  # Partial prior attempts are preserved, not reused.
    before = subprocess.check_output(['sudo', '-n', 'dmesg'], text=True)
    (directory / 'dmesg-before.txt').write_text(before)
    taint = Path('/proc/sys/kernel/tainted')
    (directory / 'taint-before.txt').write_text(taint.read_text())
    require(taint.read_text().strip() == '0', 'Kernel is tainted before tracing preflight')
    recorder = TraceRecorder(directory, tools_manifest, 60)
    try:
        recorder.start()
        recorder.finish()
    finally:
        try:
            recorder.abort()
        finally:
            (directory / 'dmesg-after.txt').write_text(subprocess.check_output(['sudo', '-n', 'dmesg'], text=True))
            (directory / 'taint-after.txt').write_text(taint.read_text())
    added = startup_messages(before, (directory / 'dmesg-after.txt').read_text())
    save(directory / 'preflight.json', dict(status='complete', setup_only=True, boot_id=boot_id,
         tools=portable_tools, startup_messages=added,
         note='Linux 6.6 memfd notice is pr_warn_once; it is retained here before scheduler smoke checks and benchmarks.'))
    proof = dict(sha256=file_hashes(directory))
    validate_preflight(directory, proof, portable_tools, boot_id)
    return proof
