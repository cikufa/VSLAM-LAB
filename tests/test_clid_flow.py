"""Flow inputs must fail closed rather than reuse wrong arrays or camera metadata."""
import csv
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest
import cv2
import numpy as np
from Utilities.clid_flow import FlowBundle,POLICY,file_hash,import_raft


class FlowBundleTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory();self.root=Path(self.temporary.name)
        cameras={};self.stamps=[100,200,300]
        for side in ('left','right'):
            folder=self.root/side;folder.mkdir()
            manifest=folder/'manifest.json'
            manifest.write_text(json.dumps({'camera':side,'calibration':{'reference':{'exposure_us':4000}},
                'frames':[{'index':i,'header_stamp_ns':t} for i,t in enumerate(self.stamps)]}))
            rows=[]
            for i,stamp in enumerate(self.stamps):
                path=folder/f'{i}.npz';np.savez_compressed(path,velocity=np.zeros((400,640,2),np.float32))
                rows.append({'frame_id':i,'timestamp_ns':stamp,'path':str(path.relative_to(self.root)),
                             'sha256':file_hash(path),'reference_bgr_sha256':'expected'})
            cameras[side]={'coefficient_manifest_sha256':file_hash(manifest),'frames':rows}
        self.document={'schema_version':1,'complete':True,'policy':POLICY,'timestamps_ns':self.stamps,'cameras':cameras}
        self.path=self.root/'flow.json';self.save()

    def tearDown(self):self.temporary.cleanup()
    def save(self):self.path.write_text(json.dumps(self.document))

    def test_field_and_manifest_mutation_rejected_after_load(self):
        bundle=FlowBundle(self.path);bundle.bind(self.root/'left','left',self.stamps)
        self.assertEqual(bundle.velocity('left',100).shape,(400,640,2))
        field=self.root/'left/0.npz';original=field.read_bytes();field.write_bytes(original+b'changed')
        with self.assertRaisesRegex(ValueError,'checksum'):bundle.velocity('left',100)
        field.write_bytes(original);self.path.write_text(self.path.read_text()+' ')
        with self.assertRaisesRegex(ValueError,'manifest changed'):bundle.velocity('left',100)

    def test_order_camera_calibration_and_time_guards(self):
        bundle=FlowBundle(self.path)
        with self.assertRaisesRegex(ValueError,'different right'):bundle.bind(self.root/'left','right')
        with self.assertRaisesRegex(ValueError,'timestamps'):bundle.bind(self.root/'left','left',[999])
        self.document['cameras']['left']['frames'].reverse();self.save()
        with self.assertRaisesRegex(ValueError,'reordered'):FlowBundle(self.path)

    def test_changed_valid_flow_gets_a_different_identity(self):
        before=FlowBundle(self.path).identity
        field=self.root/'left/0.npz';velocity=np.zeros((400,640,2),np.float32);velocity[...,0]=10
        np.savez_compressed(field,velocity=velocity)
        self.document['cameras']['left']['frames'][0]['sha256']=file_hash(field);self.save()
        self.assertNotEqual(before,FlowBundle(self.path).identity)

    def update_coefficient_timestamps(self,stamps):
        manifest=self.root/'left/manifest.json';meta=json.loads(manifest.read_text())
        meta['frames']=[{'index':i,'header_stamp_ns':t} for i,t in enumerate(stamps)]
        manifest.write_text(json.dumps(meta))
        self.document['cameras']['left']['coefficient_manifest_sha256']=file_hash(manifest)
        self.save()

    def test_bind_accepts_shared_subset_of_original_camera_frames(self):
        self.update_coefficient_timestamps([50,100,150,200,300,400])
        bundle=FlowBundle(self.path)
        bundle.bind(self.root/'left','left',self.stamps)
        for requested in ([100,100],[100,999],[200,100]):
            with self.subTest(requested=requested),self.assertRaises(ValueError):
                bundle.bind(self.root/'left','left',requested)
        # Additional unmatched source frames are still covered by the hash.
        manifest=self.root/'left/manifest.json';manifest.write_text(manifest.read_text()+' ')
        with self.assertRaisesRegex(ValueError,'different left'):
            bundle.bind(self.root/'left','left',self.stamps)

    def test_bind_rejects_missing_duplicate_or_reordered_coefficient_timestamps(self):
        for stamps in ([100,300,400],[100,100,200,300],[200,100,300],[100,200,300.0]):
            with self.subTest(stamps=stamps):
                self.update_coefficient_timestamps(stamps)
                with self.assertRaises(ValueError):
                    FlowBundle(self.path).bind(self.root/'left','left',self.stamps)


@contextmanager
def raft_import_fixture(dropped_frames=True):
    """Small genuine cache bundle: native PNGs, paired jobs and hashed RAFT fields."""
    with tempfile.TemporaryDirectory() as directory:
        root=Path(directory);coefficients=root/'coefficients';reference=root/'reference'
        coefficients.mkdir();reference.mkdir();checkpoint=root/'raft.pt';checkpoint.write_bytes(b'fixture')
        stamps=[1_000_000_000,1_100_000_000,1_300_000_000]
        camera_stamps={side:list(stamps) for side in ('left','right')}
        if dropped_frames:
            camera_stamps['left']=[900_000_000,*stamps[:1],1_050_000_000,*stamps[1:],1_400_000_000]
            camera_stamps['right']=[*stamps[:2],1_200_000_000,stamps[2],1_500_000_000]
        caches={};jobs_paths={};images={}
        for number,side in enumerate(('left','right')):
            folder=coefficients/side;folder.mkdir()
            (folder/'manifest.json').write_text(json.dumps({'camera':side,
                'calibration':{'reference':{'exposure_us':4000}},
                'frames':[{'index':i,'header_stamp_ns':t} for i,t in enumerate(camera_stamps[side])]}))
            image_folder=reference/f'rgb_{number}';image_folder.mkdir();images[side]=[]
            for i,stamp in enumerate(stamps):
                image=np.full((800,1280,3),20+number*40+i,np.uint8)
                path=image_folder/f'{stamp}.png'
                if not cv2.imwrite(str(path),image):raise OSError(path)
                images[side].append(image)
            cache=root/f'{side}-cache';cache.mkdir();caches[side]=cache
            identity={'model':'raft','image_size':[640,400],'iters':20,
                      'checkpoint':str(checkpoint),'checkpoint_sha256':file_hash(checkpoint)}
            identity['key']=sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()
            (cache/'identity.json').write_text(json.dumps(identity))
            jobs=[]
            for i in range(len(stamps)-1):
                paths=[image_folder/f'{stamps[j]}.png' for j in (i,i+1)]
                job={'frame':i,'id':f'{i:06d}','left':str(paths[0]),'next':str(paths[1])};jobs.append(job)
                forward=np.zeros((400,640,2),np.float32);backward=np.zeros_like(forward)
                forward[...,0]=(10+30*i)*(number+1)
                backward[...,0]=-(30+30*i)*(number+1)
                np.savez_compressed(cache/(job['id']+'.npz'),forward=forward,backward=backward,
                    key=np.array(identity['key']),input_hashes=np.array(json.dumps([file_hash(p) for p in paths])))
            jobs_path=root/f'{side}-jobs.json';jobs_path.write_text(json.dumps(jobs));jobs_paths[side]=jobs_path
        with (reference/'relight.csv').open('w',newline='') as stream:
            writer=csv.writer(stream);writer.writerow(['frame_num','timestamp_ns','light_commanded','exposure_ev'])
            writer.writerows((i,t,1,0) for i,t in enumerate(stamps))
        yield root,coefficients,reference,caches,jobs_paths,stamps,images


class RaftImportTests(unittest.TestCase):
    def test_common_stereo_pairs_keep_actual_intervals_and_final_backward_sign(self):
        for dropped in (False,True):
            with self.subTest(dropped_frames=dropped),raft_import_fixture(dropped) as fixture:
                root,coefficients,reference,caches,jobs,stamps,images=fixture
                path=import_raft(coefficients,reference,caches,jobs,root/'output')
                bundle=FlowBundle(path)
                self.assertEqual(bundle.document['timestamps_ns'],stamps)
                for number,side in enumerate(('left','right')):
                    bundle.bind(coefficients/side,side,stamps)
                    self.assertEqual([row['frame_id'] for row in bundle.document['cameras'][side]['frames']],[0,1,2])
                    for i,(stamp,speed) in enumerate(zip(stamps,(100,200,300))):
                        velocity=bundle.velocity(side,stamp)
                        np.testing.assert_allclose(velocity[...,0],speed*(number+1),rtol=1e-6)
                        np.testing.assert_array_equal(velocity[...,1],0)
                        bundle.verify_reference(side,stamp,images[side][i])
                before=path.read_bytes()
                self.assertEqual(import_raft(coefficients,reference,caches,jobs,root/'output'),path)
                self.assertEqual(path.read_bytes(),before)

    def test_too_few_shared_pairs_fail_before_output_is_created(self):
        with raft_import_fixture() as fixture:
            root,coefficients,reference,caches,jobs,stamps,_=fixture
            manifest=coefficients/'right/manifest.json';meta=json.loads(manifest.read_text())
            meta['frames']=[row for row in meta['frames'] if row['header_stamp_ns']!=stamps[1]]
            manifest.write_text(json.dumps(meta))
            with self.assertRaisesRegex(ValueError,'Fewer than three exact common'):
                import_raft(coefficients,reference,caches,jobs,root/'output')
            self.assertFalse((root/'output').exists())

    def test_reordered_reference_controls_fail_before_output_is_created(self):
        with raft_import_fixture(dropped_frames=False) as fixture:
            root,coefficients,reference,caches,jobs,stamps,_=fixture
            with (reference/'relight.csv').open('w',newline='') as stream:
                writer=csv.writer(stream);writer.writerow(['frame_num','timestamp_ns','light_commanded','exposure_ev'])
                writer.writerows((i,t,1,0) for i,t in enumerate([stamps[1],stamps[0],stamps[2]]))
            with self.assertRaisesRegex(ValueError,'reference timestamps differ'):
                import_raft(coefficients,reference,caches,jobs,root/'output')
            self.assertFalse((root/'output').exists())


if __name__=='__main__':unittest.main()
