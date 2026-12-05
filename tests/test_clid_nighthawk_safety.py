"""Cache mutation and real pipe failure regressions; no model/native SLAM."""
from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from Utilities import clid_stereo_pipeline as pipeline
from Utilities.clid_nighthawk import NightHawkPolicy, NightHawkWorker
from Utilities.clid_nighthawk_worker import runtime_package_versions
from tests.test_clid_nighthawk import FakeWorker, native_variant_fixture


class CacheSafetyTests(unittest.TestCase):
    def test_gp_dependency_changes_invalidate_runtime_identity(self):
        from Utilities.clid_relight import object_fingerprint
        with patch('Utilities.clid_nighthawk_worker.version',return_value='original'):
            reference=runtime_package_versions()
        for name in ('scipy','joblib','threadpoolctl'):
            with self.subTest(package=name),patch('Utilities.clid_nighthawk_worker.version',
                    side_effect=lambda key:'upgraded' if key==name else 'original'):
                changed=runtime_package_versions()
                self.assertNotEqual(object_fingerprint(reference),object_fingerprint(changed))
                self.assertEqual(changed[name],'upgraded')

    def test_gp_dependency_change_selects_a_new_variant(self):
        with native_variant_fixture() as fixture:
            worker=FakeWorker()
            # Metadata only: no model import or real dependency upgrade.
            with patch('Utilities.clid_nighthawk_worker.version',return_value='original'):
                worker.identity={**worker.identity,'packages':runtime_package_versions()}
            old=fixture.prepare(worker)
            with patch('Utilities.clid_nighthawk_worker.version',
                    side_effect=lambda name:'upgraded' if name=='scipy' else 'original'):
                worker.identity={**worker.identity,'packages':runtime_package_versions()}
            new=fixture.prepare(worker)
            self.assertNotEqual(old,new)
            self.assertEqual(worker.scored,20)
            self.assertTrue((old/'relight.json').is_file())

    def test_cached_asset_change_is_rejected_without_touching_frozen_variant(self):
        with native_variant_fixture() as fixture:
            worker=FakeWorker();result=fixture.prepare(worker)
            marker=(result/'relight.json').read_bytes()
            validate=pipeline.valid_nighthawk_trace
            def validate_then_change(*args):
                valid=validate(*args)
                def changed_checkpoint():raise ValueError('Checkpoint changed during cache verification')
                worker.verify=changed_checkpoint
                return valid
            with patch.object(pipeline,'valid_nighthawk_trace',side_effect=validate_then_change), \
                 self.assertRaisesRegex(ValueError,'Checkpoint changed'):
                fixture.prepare(worker)
            self.assertEqual(worker.scored,10)
            self.assertEqual((result/'relight.json').read_bytes(),marker)

    def test_cached_policy_or_renderer_change_is_rejected(self):
        for changed in ('policy','renderer'):
            with self.subTest(changed=changed),native_variant_fixture() as fixture:
                worker=FakeWorker();result=fixture.prepare(worker)
                marker=(result/'relight.json').read_bytes();mutated=False
                validate=pipeline.valid_nighthawk_trace
                original_hash=pipeline.sha256_file;original_identity=pipeline.implementation_identity
                def validate_then_change(*args):
                    nonlocal mutated
                    valid=validate(*args);mutated=True;return valid
                def hash_file(path):
                    return 'changed' if mutated and changed=='policy' and Path(path)==Path(pipeline.__file__) else original_hash(path)
                def identity():
                    return {'changed':True} if mutated and changed=='renderer' else original_identity()
                with patch.object(pipeline,'valid_nighthawk_trace',side_effect=validate_then_change), \
                     patch.object(pipeline,'sha256_file',side_effect=hash_file), \
                     patch.object(pipeline,'implementation_identity',side_effect=identity), \
                     self.assertRaisesRegex(ValueError,'code changed|Renderer changed'):
                    fixture.prepare(worker)
                self.assertEqual(worker.scored,10)
                self.assertEqual((result/'relight.json').read_bytes(),marker)


@contextmanager
def synthetic_worker(script):
    """Launch a standard-library-only child through the real pipe client."""
    with tempfile.TemporaryDirectory() as directory:
        root=Path(directory);model=root/'model';model.write_bytes(b'synthetic')
        # Use the true Popen before patching the command, preserving binary raw
        # pipes, private process group and all production client cleanup logic.
        popen=subprocess.Popen
        def launch(_command,**kwargs):return popen([sys.executable,'-u','-c',script],**kwargs)
        with patch('Utilities.clid_nighthawk.subprocess.Popen',side_effect=launch):
            # Child startup gets the production deadline; tests shorten only
            # subsequent requests, so a slow CI interpreter is not a false fail.
            with NightHawkWorker(sys.executable,root,model,NightHawkPolicy()) as worker:
                yield worker


class WorkerDeadlineTests(unittest.TestCase):
    def _assert_cleaned(self,worker):
        self.assertIsNotNone(worker.process.poll())
        self.assertTrue(worker.process.stdin.closed)
        self.assertTrue(worker.process.stdout.closed)
        with self.assertRaisesRegex(RuntimeError,'closed'):worker.request('identity')

    def test_large_request_and_fragmented_valid_response(self):
        script="""import sys,json,time
for line in sys.stdin:
    request=json.loads(line)
    result={'synthetic':True} if request['op']=='identity' else len(request['image_png'])
    encoded=json.dumps({'result':result})+'\\n'
    sys.stdout.write(encoded[:4]);sys.stdout.flush();time.sleep(.01)
    sys.stdout.write(encoded[4:]);sys.stdout.flush()
"""
        with synthetic_worker(script) as worker:
            worker.REQUEST_TIMEOUT_SECONDS=2
            self.assertEqual(worker.request('score',image_png='x'*2_000_000),2_000_000)
            self.assertEqual(worker.request('identity'),{'synthetic':True})
        self._assert_cleaned(worker)

    def test_nonreading_worker_cannot_block_large_png_write(self):
        script="import sys,json,time\njson.loads(sys.stdin.readline())\nprint(json.dumps({'result':{}}),flush=True)\ntime.sleep(60)"
        with synthetic_worker(script) as worker:
            worker.REQUEST_TIMEOUT_SECONDS=.2;start=time.monotonic()
            with self.assertRaisesRegex(RuntimeError,'timed out'):
                worker.request('score',image_png='x'*2_000_000)
            self.assertLess(time.monotonic()-start,3)
            self._assert_cleaned(worker)

    def test_partial_response_does_not_reset_the_deadline(self):
        script="""import sys,json,time
json.loads(sys.stdin.readline());print(json.dumps({'result':{}}),flush=True)
json.loads(sys.stdin.readline())
for char in '{"result":':
    sys.stdout.write(char);sys.stdout.flush();time.sleep(.06)
time.sleep(60)
"""
        with synthetic_worker(script) as worker:
            worker.REQUEST_TIMEOUT_SECONDS=.2;start=time.monotonic()
            with self.assertRaisesRegex(RuntimeError,'timed out'):worker.request('score')
            self.assertLess(time.monotonic()-start,3)
            self._assert_cleaned(worker)

    def test_worker_eof_mid_response_is_reaped(self):
        script="import sys,json\njson.loads(sys.stdin.readline())\nprint(json.dumps({'result':{}}),flush=True)\njson.loads(sys.stdin.readline())\nsys.stdout.write('{');sys.stdout.flush()"
        with synthetic_worker(script) as worker:
            with self.assertRaisesRegex(RuntimeError,'exited before a complete response'):worker.request('score')
            self._assert_cleaned(worker)

    def test_unresponsive_worker_ignoring_sigterm_is_killed(self):
        script="import sys,json,time,signal\nsignal.signal(signal.SIGTERM,signal.SIG_IGN)\njson.loads(sys.stdin.readline())\nprint(json.dumps({'result':{}}),flush=True)\ntime.sleep(60)"
        with synthetic_worker(script) as worker:
            worker.REQUEST_TIMEOUT_SECONDS=.2;start=time.monotonic()
            with self.assertRaisesRegex(RuntimeError,'timed out'):worker.request('score')
            self.assertLess(time.monotonic()-start,3)
            self.assertEqual(worker.process.returncode,-9)
            self._assert_cleaned(worker)

    def test_failed_initial_handshake_is_reaped(self):
        process=None;popen=subprocess.Popen
        def launch(_command,**kwargs):
            nonlocal process
            process=popen([sys.executable,'-u','-c','import time;time.sleep(60)'],**kwargs)
            return process
        with tempfile.TemporaryDirectory() as directory, \
             patch('Utilities.clid_nighthawk.subprocess.Popen',side_effect=launch), \
             patch.object(NightHawkWorker,'REQUEST_TIMEOUT_SECONDS',.2):
            with self.assertRaisesRegex(RuntimeError,'timed out'):
                NightHawkWorker(sys.executable,Path(directory),Path(directory),NightHawkPolicy())
        self.assertIsNotNone(process.poll())
        self.assertTrue(process.stdin.closed);self.assertTrue(process.stdout.closed)
