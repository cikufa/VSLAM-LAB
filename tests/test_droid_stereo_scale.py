import tempfile
import unittest
from pathlib import Path
import numpy as np
import yaml
from scripts.prepare_droid_stereo import METRIC_SCALE_HELPER


class StereoScaleTests(unittest.TestCase):
    def test_calibration_scale_and_degenerate_baseline(self):
        namespace = {'np': np, 'yaml': yaml}
        exec(METRIC_SCALE_HELPER, namespace)
        scale = namespace['stereo_metric_scale']
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'calibration.yaml'
            for baseline in (.1, .16443191057806691, .54):
                left, right = np.eye(4), np.eye(4)
                left[:3, 3] = [1, 2, 3]
                right[:3, 3] = [1+baseline, 2, 3]
                data = {'cameras': [{'cam_name': name, 'T_BS': t.reshape(-1).tolist()}
                                   for name, t in [('rgb_0', left), ('rgb_1', right)]]}
                path.write_text(yaml.safe_dump(data))
                factor = scale(path, ['rgb_0', 'rgb_1'])
                self.assertAlmostEqual(factor, baseline/.1)
                # Known stereo point: metric Z=4m, f=500px. The internal
                # reconstruction must map back to4m without fitting a trajectory.
                disparity = 500*baseline/4
                internal_depth = 500*.1/disparity
                self.assertAlmostEqual(factor*internal_depth, 4.)
            data['cameras'][1]['T_BS'] = data['cameras'][0]['T_BS']
            path.write_text(yaml.safe_dump(data))
            with self.assertRaises(ValueError):
                scale(path, ['rgb_0', 'rgb_1'])
            with self.assertRaises(ValueError):
                scale(path, ['rgb_0', 'missing'])


if __name__ == '__main__':
    unittest.main()
