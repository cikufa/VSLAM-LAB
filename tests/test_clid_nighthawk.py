import hashlib
from contextlib import contextmanager
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from Utilities.clid_nighthawk import NightHawkPolicy,NightHawkController,check_change,load_trace
from Utilities.clid_nighthawk_worker import utility_from_maps


class FakeWorker:
    policy=NightHawkPolicy(settle_ms=100,monitor_ms=100)
    identity={'test':'native-pixel-worker','policy':policy.identity()}
    def __init__(self):self.started=[];self.samples=[];self.scored=0;self.calls=0;self.verifications=0
    def start(self,episode):self.started.append(episode);self.calls=0
    def ask(self):return [4.,.2] if self.calls==0 else [8.,.8]
    def tell(self,controls,utility):
        self.calls+=1;self.samples.append((controls,utility))
        return {'calls':self.calls,'done':self.calls==2,'best_utility':.9,'best_controls':[4.,.2],'stop_reason':'DELTA_Y' if self.calls==2 else ''}
    def score(self,image):
        self.scored+=1
        return {'utility':.9,'repeatability_mean':.9,'reliability_mean':1.,'input_sha256':hashlib.sha256(image.tobytes()).hexdigest()}
    def verify(self):self.verifications+=1;return True


def stats(utility):return {'utility':utility,'repeatability_mean':utility,'reliability_mean':1.,'input_sha256':'fake'}


@contextmanager
def native_variant_fixture():
    """Real cache/PNG/trace contract with tiny synthetic images; no inference."""
    from Utilities.clid_stereo_pipeline import prepare_variant
    with tempfile.TemporaryDirectory() as directory:
        root=Path(directory);base=root/'base';coeff=root/'coeff';artifacts=root/'release'
        for folder in (base,coeff,artifacts):folder.mkdir()
        stamps=[i*100_000_000 for i in range(10)]
        (base/'pairing.csv').write_text('timestamp_ns\n'+''.join(f'{t}\n' for t in stamps))
        (base/'groundtruth.csv').write_text('timestamp (ns),x,y,z,qx,qy,qz,qw\n')
        (base/'extraction_metadata.json').write_text(json.dumps({'fps':10}))
        (coeff/'stereo-manifest.json').write_text('{}')
        release={'cameras':{}};frames={};calls=[]
        for side in ('left','right'):
            release['cameras'][side]={'calibration':side+'.json'}
            (artifacts/(side+'.json')).write_text(json.dumps({'side':side,'power_response':{'commanded':[0,1],'effective':[0,1]}}))
            frames[side]={t:{'file':'fake','sha256':'fake'} for t in stamps}
        def render(values,cal,light,ev,maps):
            calls.append((cal['side'],light,ev))
            return np.full((8,8,3),int(light*100+ev*10+20),np.uint8)
        def prepare(worker):
            return prepare_variant(base,root/'fake.mcap',coeff,frames,artifacts,release,None,root/'out',nighthawk=worker)
        with patch('Utilities.clid_stereo_pipeline.stereo_maps',return_value=({'left':(None,None),'right':(None,None)},np.eye(3,4),.1)), \
             patch('Utilities.clid_stereo_pipeline.read_component',return_value={}), \
             patch('Utilities.clid_stereo_pipeline.render_rectified',side_effect=render):
            yield SimpleNamespace(prepare=prepare,stamps=stamps,calls=calls)


class NightHawkTests(unittest.TestCase):
    def test_metric_is_product_of_means_not_mean_of_products(self):
        result=utility_from_maps(np.array([0.,1.],np.float32),np.array([1.,0.],np.float32))
        self.assertEqual(result['utility'],.125)

    def test_original_counter_triggers_on_fifth_check_and_resets(self):
        count=0;seen=[]
        for _ in range(5):
            triggered,count=check_change(.8,1.,15,count,3);seen.append(triggered)
        self.assertEqual(seen,[False,False,False,False,True])
        self.assertEqual(check_change(.99,1.,15,count,3),(False,0))

    def test_sequential_probe_timing_then_hold_and_event_retrigger(self):
        worker=FakeWorker();controller=NightHawkController(worker.policy,worker)
        rows=[]
        for index in range(9):
            control=controller.controls(index*100_000_000)
            value=.9 if index<2 else .1
            rows.append(controller.observe(index,index*100_000_000,stats(value)))
            self.assertEqual(control['light'],rows[-1]['light_commanded'])
        self.assertEqual(rows[0]['probe_sampled'],False)
        self.assertEqual(rows[1]['event'],'PROBE_COMPLETE')
        self.assertEqual(rows[2]['event'],'OPTIMUM_SELECTED')
        self.assertEqual(rows[1]['applied_exposure_ms'],4.)
        self.assertEqual(rows[2]['applied_exposure_ms'],8.)
        self.assertTrue(all(r['light_commanded']==.2 and r['applied_exposure_ms']==4. for r in rows[3:8]))
        self.assertEqual(rows[7]['event'],'UTILITY_DROP_TRIGGER')
        self.assertEqual(rows[8]['event'],'BO_STARTED')
        self.assertEqual(len(worker.samples),2)
        self.assertEqual(worker.started,[1,2])

    def test_no_unsettled_probes_or_nonincreasing_timestamps(self):
        worker=FakeWorker();c=NightHawkController(worker.policy,worker)
        for index in range(5):c.controls(index);c.observe(index,index,stats(.9))
        self.assertEqual(worker.samples,[])
        self.assertEqual(c.finish()['status'],'TRUNCATED_AT_END_OF_SEQUENCE')
        with self.assertRaises(ValueError):c.observe(5,4,stats(.9))

    def test_native_stereo_pixels_trace_and_cache_reuse(self):
        import cv2
        with native_variant_fixture() as fixture:
            worker=FakeWorker()
            result=fixture.prepare(worker)
            rows=load_trace(result,fixture.stamps)
            again=fixture.prepare(worker)
            self.assertEqual(result,again);self.assertEqual(worker.scored,10)
            self.assertEqual(worker.verifications,2) # Cold AND valid-cache paths.
            for i in range(10):self.assertEqual(fixture.calls[2*i][1:],fixture.calls[2*i+1][1:])
            self.assertEqual(rows[2]['event'],'OPTIMUM_SELECTED')
            # Same-size corruption must not be a valid cache hit.
            image=result/'rgb_0'/f'{fixture.stamps[0]}.png';cv2.imwrite(str(image),np.zeros((8,8,3),np.uint8))
            with self.assertRaises(ValueError):load_trace(result,fixture.stamps)
            fixture.prepare(worker)
            self.assertEqual(worker.scored,20)
            from Utilities.clid_nighthawk_plot import State
            state=State(result)
            try:
                self.assertIsNone(state.cursor()['frame'])
                (result/'rgb_0'/f'{fixture.stamps[3]}.png').read_bytes()
                self.assertEqual(state.cursor()['frame'],3)
            finally:state.monitor.close()

    def test_nighthawk_cli_rejects_conflicting_controls_before_any_data_work(self):
        import contextlib,io,sys
        from Utilities.clid_stereo_pipeline import main
        for extra in (['--ae','--light','.1'],['--schedule-yaml','fake.yaml'],['--auto-light']):
            with patch.object(sys,'argv',['clid-stereo','prepare','/unused','--nighthawk',*extra]), \
                 contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit) as error:
                main()
            self.assertEqual(error.exception.code,2)

    def test_demo_entry_needs_no_schedule_and_closes_worker_before_native_slam(self):
        import contextlib,io,sys,cv2
        from Utilities.clid_stereo_pipeline import main
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);source=root/'source';(source/'research-bag').mkdir(parents=True)
            (source/'manifest.json').write_text('{}');(source/'research-bag/bag.mcap').write_bytes(b'fake')
            release=root/'release';release.mkdir();(release/'manifest.json').write_text('{"sha256":{}}')
            model=root/'r2d2/models';model.mkdir(parents=True);(model/'faster2d2_WASF_N16.pt').write_bytes(b'fake')
            python=root/'worker-python';python.write_text('fake')
            prepared=root/'prepared';prepared.mkdir()
            (prepared/'rgb.csv').write_text('ts_rgb_0 (ns),path_rgb_0,ts_rgb_1 (ns),path_rgb_1\n1,rgb_0/1.png,1,rgb_1/1.png\n2,rgb_0/2.png,2,rgb_1/2.png\n3,rgb_0/3.png,3,rgb_1/3.png\n')
            for side in ('rgb_0','rgb_1'):
                (prepared/side).mkdir()
                for stamp in (1,2,3):cv2.imwrite(str(prepared/side/f'{stamp}.png'),np.zeros((8,8,3),np.uint8))
            events=[]
            class Worker:
                def __init__(self,*a):events.append('worker_open')
                def __enter__(self):return self
                def __exit__(self,*a):events.append('worker_closed')
            def prepare(*a,**kw):
                self.assertIsInstance(kw['nighthawk'],Worker);self.assertIsNone(a[6])
                events.append('prepare');return prepared
            def slam(*a,**kw):
                self.assertFalse(kw['headless']);self.assertTrue(kw['control_plot']);events.append('slam')
            args=['clid-stereo','demo',str(source),'--local-root',str(root/'work'),'--artifacts',str(release),
                  '--nighthawk','--nighthawk-r2d2-root',str(root/'r2d2'),'--nighthawk-python',str(python),'--control-plot']
            frames={s:{t:{} for t in (1,2,3)} for s in ('left','right')}
            with patch.object(sys,'argv',args),contextlib.redirect_stdout(io.StringIO()), \
                 patch('Utilities.clid_stereo_pipeline.sha256_file',return_value='hash'), \
                 patch('Utilities.clid_stereo_pipeline.RELEASE_MANIFEST_SHA256','hash'), \
                 patch('Utilities.clid_stereo_pipeline.source_identity',return_value={}), \
                 patch('Utilities.clid_stereo_pipeline.validate_coefficients',return_value=frames), \
                 patch('Utilities.clid_stereo_pipeline.validate_base',return_value=[1,2,3]), \
                 patch('Utilities.clid_stereo_pipeline.NightHawkWorker',Worker), \
                 patch('Utilities.clid_stereo_pipeline.prepare_variant',side_effect=prepare), \
                 patch('Utilities.clid_stereo_pipeline.run_slam',side_effect=slam), \
                 patch('Utilities.clid_slam_guard.ensure_supervised',return_value=None):main()
            self.assertEqual(events,['worker_open','prepare','worker_closed','slam'])


@unittest.skipUnless(importlib.util.find_spec('skopt'),'Use clid-nighthawk environment for GP parity')
class GPParityTests(unittest.TestCase):
    def test_incremental_gp_matches_published_gp_minimize(self):
        from skopt import gp_minimize
        from skopt.callbacks import DeltaYStopper
        from skopt.space import Real
        from Utilities.clid_nighthawk_worker import GP
        policy=NightHawkPolicy(seed=7,max_calls=8,initial_points=3,stopping_nbest=3,stopping_delta=1e-9)
        utility=lambda x:.5+.001*x[0]+.01*x[1]
        reference=gp_minimize(lambda x:-utility(x),[Real(1.,16.,name='exposure_time_ms'),Real(.1,1.,name='light_intensity')],
            n_calls=8,n_initial_points=3,n_jobs=2,acq_func='EI',random_state=7,callback=[DeltaYStopper(1e-9,3)])
        gp=GP(policy,1);points=[]
        for _ in range(8):
            x=gp.ask();points.append(x);result=gp.tell(x,utility(x))
        np.testing.assert_allclose(points,reference.x_iters,rtol=0,atol=0)
        self.assertEqual(result['best_controls'],reference.x)
        self.assertTrue(result['done'])
