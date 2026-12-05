"""Synthetic children only: shared lock adoption and detached-child lifetime."""
import io
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from Utilities.clid_slam_guard import supervise,ancestor_holds_lock


@unittest.skipUnless(sys.platform.startswith('linux'),'Linux flock/subreaper')
class GuardTests(unittest.TestCase):
    def test_outer_supervisor_lock_is_recognized_without_recursive_acquire(self):
        with tempfile.TemporaryDirectory() as directory:
            lock=Path(directory)/'slam.lock';output=Path(directory)/'owner.txt'
            code='from pathlib import Path;from Utilities.clid_slam_guard import ancestor_holds_lock;Path('+repr(str(output))+').write_text(str(ancestor_holds_lock(Path('+repr(str(lock))+'))))'
            with redirect_stdout(io.StringIO()):
                self.assertEqual(supervise([sys.executable,'-c',code],lock_path=lock),0)
            self.assertEqual(output.read_text(),'True')
            self.assertFalse(ancestor_holds_lock(lock))

    def test_supervisor_waits_for_detached_grandchild(self):
        with tempfile.TemporaryDirectory() as directory:
            lock=Path(directory)/'slam.lock'
            code='import subprocess,sys;subprocess.Popen([sys.executable,"-c","import time;time.sleep(.2)"],start_new_session=True)'
            start=time.monotonic()
            with redirect_stdout(io.StringIO()):
                self.assertEqual(supervise([sys.executable,'-c',code],lock_path=lock),0)
            self.assertGreaterEqual(time.monotonic()-start,.18)
