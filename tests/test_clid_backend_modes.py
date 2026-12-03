"""Camera-mode compatibility is checked before any backend starts."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import tempfile
import unittest
import yaml
from Utilities.clid_stereo_pipeline import run_slam


class BackendModeTests(unittest.TestCase):
    def test_mono_only_backend_rejects_default_stereo_before_launch(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch('Baselines.get_baseline.list_available_baselines',return_value=['anyfeature']), \
             patch('Baselines.get_baseline.get_baseline',return_value=SimpleNamespace(modes=['mono'])), \
             patch('Run.single_sequence.run_single_baseline') as launch:
            with self.assertRaisesRegex(ValueError, 'stereo'):
                run_slam(Path(tmp)/'prepared','anyfeature',True,Path(tmp))
            launch.assert_not_called()
            self.assertFalse((Path(tmp)/'results').exists())

    def test_explicit_mono_uses_left_camera_mode_and_preserves_provenance(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch('Baselines.get_baseline.list_available_baselines',return_value=['anyfeature']), \
             patch('Baselines.get_baseline.get_baseline',return_value=SimpleNamespace(modes=['mono'])), \
             patch('Run.single_sequence.run_single_baseline',return_value=Path(tmp)/'poses.csv') as launch, \
             patch('Run.single_sequence.evaluate_single_trajectory'), \
             patch('Utilities.clid_stereo_pipeline.temporal_completion',return_value={}):
            result=run_slam(Path(tmp)/'prepared','anyfeature',True,Path(tmp),mode='mono')
            config=yaml.safe_load(launch.call_args.args[0].read_text())
            self.assertEqual(config['DATASET']['sensor_type'],'mono')
            self.assertEqual(json.loads((result/'clid_run.json').read_text())['mode'],'mono')
