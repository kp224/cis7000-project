"""Linux process inspection shared by the rt-app workload runner."""
import os
from pathlib import Path
import subprocess
import time


def command(*args):
    return subprocess.check_output(args, text=True).strip()


def threads(pid, count):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        found = []
        try:
            for task in Path(f'/proc/{pid}/task').iterdir():
                name = (task / 'comm').read_text().strip()
                if not name.startswith(('periodic-', 'background-')):
                    continue
                tid = int(task.name)
                found.append(dict(tid=tid, name=name, affinity=sorted(os.sched_getaffinity(tid)),
                                  policy=os.sched_getscheduler(tid),
                                  nice=os.getpriority(os.PRIO_PROCESS, tid),
                                  cgroup=(task / 'cgroup').read_text().strip(),
                                  autogroup=Path(f'/proc/{pid}/autogroup').read_text().strip()))
            if len(found) == count and all(t['affinity'] == [2] and t['policy'] == 0
                                           and t['nice'] == 0 for t in found):
                if len({(t['cgroup'], t['autogroup']) for t in found}) != 1:
                    raise RuntimeError('Workers are in different scheduling groups.')
                return found
        except (FileNotFoundError, ProcessLookupError):
            pass
        time.sleep(.1)
    raise RuntimeError('Could not verify all workload threads on CPU 2 at normal priority.')
