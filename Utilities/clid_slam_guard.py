"""VSLAM CLID native supervisor: serialize launches and reap descendants.

Based on Lightning scripts/slam_lock.py; uses the SAME machine-wide lock inode.

The lock file is permanent: never unlink it (that would permit two lock inodes).
Direct external SLAM commands must cooperate with this supervisor too.
"""

import argparse
import ctypes
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess


LOCK_PATH = Path("/mnt/share/local/eph/lightning/locks/slam.lock")


def supervise(command, lock_path=LOCK_PATH, run_record=None):
    """Hold flock until the launcher and all adopted Linux descendants exit.

    A child subreaper adopts orphaned grandchildren even when a backend starts
    a new session. Cancellation forwards to the launcher's process group, then
    waits for every descendant; it never releases early to start another SLAM.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), "cannot enable child subreaper")
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock:
        print(f"Waiting for SLAM lock: {lock_path}", flush=True)
        fcntl.flock(lock, fcntl.LOCK_EX)
        print(f"Acquired SLAM lock: {lock_path}", flush=True)
        if run_record:
            path = Path(run_record)
            record = json.loads(path.read_text())
            record["status"] = "RUNNING"
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
            temporary.replace(path)
        process = None
        cancelled = None

        def forward(signum, _frame):
            nonlocal cancelled
            cancelled = signum
            if process is not None:
                try:
                    os.killpg(process.pid, signum)
                except ProcessLookupError:
                    pass

        previous = {sig: signal.signal(sig, forward)
                    for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            # The launcher inherits the same open lock description as an extra
            # safeguard if the supervisor is killed. Normal completion is still
            # governed by the subreaper, including children that close extra FDs.
            process = subprocess.Popen(command, start_new_session=True,
                                       pass_fds=(lock.fileno(),))
            if cancelled:
                forward(cancelled, None)
            launcher_status = None
            while True:
                try:
                    pid, status = os.waitpid(-1, 0)
                except ChildProcessError:
                    break
                if pid == process.pid:
                    launcher_status = os.waitstatus_to_exitcode(status)
                    process.returncode = launcher_status
            if launcher_status is None:
                raise RuntimeError("SLAM launcher exit status unavailable")
            return 128 + cancelled if cancelled else (
                launcher_status if launcher_status >= 0 else 128 - launcher_status)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)



def ancestor_holds_lock(lock_path=LOCK_PATH):
    """Recognize an outer Lightning supervisor, avoiding a recursive flock deadlock."""
    try:
        stat=Path(lock_path).stat();parents=set();pid=os.getpid()
        while pid>1 and pid not in parents:
            parents.add(pid)
            pid=int(Path(f'/proc/{pid}/stat').read_text().rpartition(') ')[2].split()[1])
        for line in Path('/proc/locks').read_text().splitlines():
            fields=line.split()
            if len(fields)<6 or fields[1]!='FLOCK' or fields[3]!='WRITE':continue
            device=fields[5].split(':')
            if (int(fields[4]) in parents and int(device[-1])==stat.st_ino
                    and int(device[0],16)==os.major(stat.st_dev) and int(device[1],16)==os.minor(stat.st_dev)):
                return True
    except (OSError,ValueError,IndexError):pass
    return False


def ensure_supervised(argv):
    """Re-exec the full NightHawk prepare+demo under the existing host lock.

    An existing ancestor owner is reused; unrelated launches wait. No signal
    freezes a native SLAM process, and detached descendants are reaped first.
    """
    if not ancestor_holds_lock():raise SystemExit(supervise(argv))
