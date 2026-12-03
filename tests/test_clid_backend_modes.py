"""Stereo backend compatibility and result provenance."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import tempfile
import unittest
import yaml
from Utilities.clid_stereo_pipeline import run_slam


class BackendModeTests(unittest.TestCase):
    def test_selected_stereo_backend_records_mode(self):
        for backend in ('pycuvslam', 'droidslam'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as tmp, \
                 patch('Baselines.get_baseline.list_available_baselines', return_value=[backend]), \
                 patch('Baselines.get_baseline.get_baseline', return_value=SimpleNamespace(modes=['stereo'])), \
                 patch('Run.single_sequence.run_single_baseline', return_value=Path(tmp)/'poses.csv') as launch, \
                 patch('Run.single_sequence.evaluate_single_trajectory'), \
                 patch('Utilities.clid_stereo_pipeline.temporal_completion', return_value={}):
                result = run_slam(Path(tmp)/'prepared', backend, True, Path(tmp), mode='stereo')
                config = yaml.safe_load(launch.call_args.args[0].read_text())
                self.assertEqual(config['DATASET']['sensor_type'], 'stereo')
                self.assertEqual(json.loads((result/'clid_run.json').read_text())['mode'], 'stereo')

    def test_unavailable_mode_rejects_before_launch(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch('Baselines.get_baseline.list_available_baselines', return_value=['pycuvslam']), \
             patch('Baselines.get_baseline.get_baseline', return_value=SimpleNamespace(modes=['stereo'])), \
             patch('Run.single_sequence.run_single_baseline') as launch:
            with self.assertRaisesRegex(ValueError, 'mono'):
                run_slam(Path(tmp)/'prepared', 'pycuvslam', True, Path(tmp), mode='mono')
            launch.assert_not_called()
