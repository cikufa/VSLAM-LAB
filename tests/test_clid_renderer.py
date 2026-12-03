"""The pre-SLAM pixel contract must reject mismatched pixels/provenance."""
import csv
import json
from hashlib import sha256
from pathlib import Path
import tempfile
import unittest
import cv2
import numpy as np
from Utilities.clid_renderer import verify_selected_pixels,implementation_identity


class SelectedPixelTests(unittest.TestCase):
    def test_different_blur_configuration_rejected_even_with_identical_pixels(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            identity=implementation_identity()
            (root/'receipt.json').write_text(json.dumps({'implementation':identity,
                'identity':{'blur':{'manifest_sha256':'oracle'}},'selected_left':[]}))
            (root/'relight.json').write_text(json.dumps({'renderer_implementation':identity,
                'blur':{'manifest_sha256':'other'}}))
            with self.assertRaisesRegex(ValueError,'blur inputs/settings'):
                verify_selected_pixels(root,root/'receipt.json')

    def test_exact_pixels_then_corruption_and_source_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);image=np.zeros((800,1280,3),np.uint8)
            path=root/'123.png';cv2.imwrite(str(path),image)
            with (root/'rgb.csv').open('w') as f:
                w=csv.writer(f);w.writerow(['path_rgb_0']);w.writerow(['123.png'])
            receipt={'implementation':implementation_identity(),'selected_left':[
                {'frame_id':0,'timestamp_ns':123,'bgr_sha256':sha256(image.tobytes()).hexdigest()}]}
            target=root/'receipt.json';target.write_text(json.dumps(receipt))
            self.assertEqual(verify_selected_pixels(root,target)['verified_frames'],1)
            image[10,10,1]=1;cv2.imwrite(str(path),image)
            with self.assertRaisesRegex(ValueError,'pixels differ'):verify_selected_pixels(root,target)
            receipt['implementation']['version']='wrong';target.write_text(json.dumps(receipt))
            with self.assertRaisesRegex(ValueError,'implementation'):verify_selected_pixels(root,target)

if __name__=='__main__':unittest.main()
