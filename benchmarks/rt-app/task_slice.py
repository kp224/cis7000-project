"""Per-task EEVDF slice (Linux >= 6.12): sched_setattr(sched_runtime) on one thread.

rt-app calls sched_setattr itself at the start of a thread's first loop, which
would reset a custom slice applied earlier. apply_after_start() therefore waits
until the thread has accumulated CPU time (it is inside its first run event),
then sets the slice and reads it back with sched_getattr.
"""
import ctypes
import os
from pathlib import Path
import time

SYS_SCHED_SETATTR = 314  # x86-64
SYS_SCHED_GETATTR = 315
SCHED_OTHER = 0


class SchedAttr(ctypes.Structure):
    _fields_ = [('size', ctypes.c_uint32), ('sched_policy', ctypes.c_uint32),
                ('sched_flags', ctypes.c_uint64), ('sched_nice', ctypes.c_int32),
                ('sched_priority', ctypes.c_uint32), ('sched_runtime', ctypes.c_uint64),
                ('sched_deadline', ctypes.c_uint64), ('sched_period', ctypes.c_uint64)]


_libc = ctypes.CDLL(None, use_errno=True)
_libc.syscall.restype = ctypes.c_long


def get_attr(tid):
    attr = SchedAttr()
    if _libc.syscall(SYS_SCHED_GETATTR, ctypes.c_int(tid), ctypes.byref(attr),
                     ctypes.c_uint(ctypes.sizeof(SchedAttr)), ctypes.c_uint(0)) != 0:
        error = ctypes.get_errno()
        raise OSError(error, f'sched_getattr({tid}): {os.strerror(error)}')
    return dict(policy=attr.sched_policy, nice=attr.sched_nice, runtime_ns=attr.sched_runtime,
                flags=attr.sched_flags)


def set_runtime(tid, runtime_ns, nice=0):
    attr = SchedAttr(size=ctypes.sizeof(SchedAttr), sched_policy=SCHED_OTHER, sched_flags=0,
                     sched_nice=nice, sched_priority=0, sched_runtime=runtime_ns)
    if _libc.syscall(SYS_SCHED_SETATTR, ctypes.c_int(tid), ctypes.byref(attr), ctypes.c_uint(0)) != 0:
        error = ctypes.get_errno()
        raise OSError(error, f'sched_setattr({tid}, runtime={runtime_ns}): {os.strerror(error)}')


def cpu_ns(pid, tid):
    return int(Path(f'/proc/{pid}/task/{tid}/schedstat').read_text().split()[0])


def apply_after_start(pid, tid, runtime_ns, *, min_cpu_ns=100_000, timeout=20.0, recheck_s=0.3):
    """Set the slice once the thread runs; return evidence (CLOCK_MONOTONIC µs)."""
    baseline = cpu_ns(pid, tid)
    limit = time.monotonic() + timeout
    while cpu_ns(pid, tid) - baseline < min_cpu_ns:
        if time.monotonic() > limit:
            raise RuntimeError('Periodic thread did not start running; slice not applied')
        time.sleep(0.002)
    before = get_attr(tid)
    set_runtime(tid, runtime_ns)
    applied = time.clock_gettime_ns(time.CLOCK_MONOTONIC) // 1000
    readback = get_attr(tid)
    used = cpu_ns(pid, tid) - baseline
    time.sleep(recheck_s)
    later = get_attr(tid)
    if readback['runtime_ns'] != runtime_ns or later['runtime_ns'] != runtime_ns:
        raise RuntimeError(f'Custom slice not in effect: set {runtime_ns}, read {readback}, later {later}')
    if readback['policy'] != SCHED_OTHER or readback['nice'] != 0:
        raise RuntimeError(f'sched_setattr changed policy or nice: {readback}')
    return dict(tid=tid, requested_ns=runtime_ns, before=before, readback=readback, later=later,
                applied_monotonic_us=applied, cpu_ns_at_apply=used)
