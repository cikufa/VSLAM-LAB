"""Flow inputs must fail closed rather than reuse wrong arrays or camera metadata."""
import json
from pathlib import Path
import tempfile
import unittest
import numpy as np
from Utilities.clid_flow import FlowBundle,POLICY,file_hash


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


if __name__=='__main__':unittest.main()
