import csv
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from Utilities.clid_stereo_pipeline import (
    check_inference_space, index_source, inference_command, local_destination, local_root_default, main,
    paired_timestamps, prepare_variant, read_component,
    render, rgb_pairs, stereo_maps, synthetic_bayer, valid_auto_light_trace,
    validate_base, validate_coefficients,
)
from Utilities.clid_relight import sha256_file
from Utilities.clid_auto_light import AutoLightPolicy


class StereoPipelineTests(unittest.TestCase):
    def test_explicit_inference_preserves_virtualenv_launcher_and_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            base=root/'base/python';base.parent.mkdir();base.write_bytes(b'python')
            python=root/'venv/bin/python';python.parent.mkdir(parents=True);python.symlink_to(base)
            illuminet=root/'illuminet';(illuminet/'scripts').mkdir(parents=True)
            (illuminet/'scripts/infer_clid_hdr_release.py').write_text('')
            with patch('Utilities.clid_stereo_pipeline.shutil.which',return_value='/test/ffmpeg'):
                command,cwd,environment=inference_command(root/'release',root/'source',root/'coefficients',
                    root/'review',illuminet,python)
            self.assertEqual(command[0],str(python))
            self.assertNotEqual(command[0],str(python.resolve()))
            self.assertEqual(environment['PATH'].split(':')[0],str(python.parent))

    def test_ae_cli_rejects_missing_light_conflicting_schedule_and_invalid_light(self):
        invalid = [
            ['--ae'], ['--light', '0.1'],
            ['--ae', '--light', '0.1', '--schedule-yaml', 'schedule.yaml'],
            ['--ae', '--light', 'nan'], ['--ae', '--light', '1.1'],
        ]
        for flags in invalid:
            with self.subTest(flags=flags), patch.object(sys, 'argv', [
                    'clid_stereo_pipeline.py', 'prepare', '/unused', *flags]), \
                 redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as exit_error:
                main()
            self.assertEqual(exit_error.exception.code, 2)

    def test_auto_light_cli_rejects_conflicting_or_invalid_options(self):
        invalid = [
            ['--auto-light'], ['--ae', '--auto-light', '--light', '0.1'],
            ['--ae', '--auto-light', '--schedule-yaml', 'schedule.yaml'],
            ['--ae', '--auto-light', '--light-rate-hz', '0'],
            ['--ae', '--auto-light', '--light-max-step', 'nan'],
            ['--ae', '--light', '0.1', '--light-min', '0.1'],
        ]
        for flags in invalid:
            with self.subTest(flags=flags), patch.object(sys, 'argv', [
                    'clid_stereo_pipeline.py', 'prepare', '/unused', *flags]), \
                 redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as exit_error:
                main()
            self.assertEqual(exit_error.exception.code, 2)

    def test_prepare_coefficients_needs_no_schedule_and_stops_before_rendering(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source'
            (source / 'research-bag').mkdir(parents=True)
            (source / 'manifest.json').write_text('{}')
            (source / 'research-bag' / 'bag.mcap').write_bytes(b'bag')
            illuminet = root / 'illuminet'
            (illuminet / 'releases' / 'clid-hdr-v634-release-2').mkdir(parents=True)
            (illuminet / 'releases' / 'clid-hdr-v634-release-2' / 'manifest.json').write_text(
                json.dumps({'sha256': {}}))
            (illuminet / 'scripts').mkdir()
            (illuminet / 'scripts' / 'infer_clid_hdr_release.py').write_text('')
            runtime = root / 'python'
            runtime.write_text('')
            artifacts = root / 'artifacts'
            artifacts.mkdir()
            (artifacts / 'manifest.json').write_text(json.dumps({'sha256': {}}))
            frames = {side: {stamp: {} for stamp in (1, 2, 3)} for side in ('left', 'right')}
            args = ['clid_stereo_pipeline.py', 'prepare-coefficients', str(source),
                    '--local-root', str(root / 'output'), '--illuminet', str(illuminet),
                    '--illuminet-python', str(runtime), '--artifacts', str(artifacts)]
            for existing in (True, False):
                with self.subTest(existing=existing), \
                     patch.object(sys, 'argv', args), \
                     patch('Utilities.clid_stereo_pipeline.sha256_file', return_value='hash'), \
                     patch('Utilities.clid_stereo_pipeline.RELEASE_MANIFEST_SHA256', 'hash'), \
                     patch('Utilities.clid_stereo_pipeline.shutil.which', return_value='/fake/ffmpeg'), \
                     patch('Utilities.clid_stereo_pipeline.validate_coefficients',
                           side_effect=[frames] if existing else [None, frames]), \
                     patch('Utilities.clid_stereo_pipeline.validate_base', return_value=None), \
                     patch('Utilities.clid_stereo_pipeline.check_inference_space') as disk_check, \
                     patch('Utilities.clid_stereo_pipeline.subprocess.run') as inference, \
                     patch('Utilities.clid_stereo_pipeline.index_source') as indexing, \
                     patch('Utilities.clid_stereo_pipeline.prepare_variant') as rendering, \
                     redirect_stdout(io.StringIO()) as output:
                    main()
                self.assertIn('Coefficients ready: 3 left, 3 right ->', output.getvalue())
                self.assertEqual(inference.call_count, 0 if existing else 1)
                self.assertEqual(disk_check.call_count, 0 if existing else 1)
                indexing.assert_not_called()
                rendering.assert_not_called()

    def test_packaged_inference_uses_pinned_pixi_environment(self):
        with patch('Utilities.clid_stereo_pipeline.shutil.which', return_value='/usr/bin/pixi'), \
             patch('Utilities.clid_stereo_pipeline.subprocess.run') as run:
            command, cwd, environment = inference_command(
                Path('/shared/release'), Path('/shared/bag'), Path('/local/coefficients'),
                Path('/local/review'), None, None)
        self.assertEqual(cwd, Path(__file__).resolve().parents[1])
        self.assertIsNone(environment)
        self.assertEqual(run.call_count, 1)
        self.assertIn('torch.cuda.is_available()', run.call_args.args[0][-1])
        self.assertEqual(command[:3], ['/usr/bin/pixi', 'run', '--frozen'])
        self.assertIn('linux-64-cuda128', command)
        self.assertIn('clid-infer', command)
        self.assertIn('illuminet-clid-hdr-release', command)
        self.assertIn('/shared/release/manifest.json', command)

    def test_local_root_can_come_from_environment(self):
        with patch.dict('os.environ', {'VSLAM_LOCAL_ROOT': '/data/my-vslam'}):
            self.assertEqual(local_root_default(), Path('/data/my-vslam'))

    def test_inference_space_scales_with_raw_frame_count(self):
        with tempfile.TemporaryDirectory() as directory:
            bag = Path(directory) / 'bag.mcap'
            bag.write_bytes(b'fake')
            channels = {1: SimpleNamespace(id=1, topic='/cam_sync/cam0/image_raw'),
                        2: SimpleNamespace(id=2, topic='/cam_sync/cam1/image_raw')}
            summary = SimpleNamespace(channels=channels, statistics=SimpleNamespace(
                channel_message_counts={1: 575, 2: 575}))
            required = 575 * 50 * 1024**2 + 2 * 1024**3
            with patch('Utilities.clid_stereo_pipeline.make_reader') as reader, \
                 patch('Utilities.clid_stereo_pipeline.shutil.disk_usage') as usage, \
                 redirect_stdout(io.StringIO()):
                reader.return_value.get_summary.return_value = summary
                usage.return_value.free = required
                check_inference_space(bag, Path(directory))
                usage.return_value.free = required - 1
                with self.assertRaisesRegex(OSError, 'Insufficient local space'):
                    check_inference_space(bag, Path(directory))

    def test_rgb_pairs_use_exact_equal_stamps_and_existing_images(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for side in (0, 1):
                (root / f'rgb_{side}').mkdir()
                for stamp in (100, 200, 300):
                    (root / f'rgb_{side}' / f'{stamp}.png').write_bytes(b'png')
            file = root / 'rgb.csv'
            with file.open('w', newline='') as stream:
                writer = csv.writer(stream)
                writer.writerow(['ts_rgb_0 (ns)', 'path_rgb_0', 'ts_rgb_1 (ns)', 'path_rgb_1'])
                for stamp in (100, 200, 300):
                    writer.writerow([stamp, f'rgb_0/{stamp}.png', stamp, f'rgb_1/{stamp}.png'])
            self.assertEqual(rgb_pairs(file), [100, 200, 300])
            text = file.read_text().replace('300,rgb_1/300.png', '301,rgb_1/300.png')
            file.write_text(text)
            with self.assertRaisesRegex(ValueError, 'Non-synchronous'):
                rgb_pairs(file)

    def test_raw_pair_index_requires_increasing_integer_timestamps(self):
        with tempfile.TemporaryDirectory() as directory:
            index = Path(directory) / 'pairing.csv'
            index.write_text('timestamp_ns\n100\n200\n300\n')
            self.assertEqual(paired_timestamps(index), [100, 200, 300])
            index.write_text('timestamp_ns\n100\n300\n200\n')
            with self.assertRaises(ValueError):
                paired_timestamps(index)

    def test_index_source_reads_raw_headers_and_odometry_without_previews(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bag = root / 'bag.mcap'
            bag.write_bytes(b'fake')
            pose = SimpleNamespace(position=SimpleNamespace(x=1, y=2, z=3),
                                   orientation=SimpleNamespace(x=0, y=0, z=0, w=1))
            records = []
            for stamp in (100_000_000, 200_000_000, 300_000_000):
                message = SimpleNamespace(header=SimpleNamespace(stamp=SimpleNamespace(
                    sec=0, nanosec=stamp)), pose=SimpleNamespace(pose=pose))
                records.append((None, SimpleNamespace(topic='/odometry'), None, message))
            class Reader:
                def iter_decoded_messages(self, topics):
                    self_topics = set(topics)
                    return (record for record in records if record[1].topic in self_topics)
            identity = {'source': 'fake'}
            frames = {side: {stamp: {} for stamp in (100_000_000, 200_000_000, 300_000_000)}
                      for side in ('left', 'right')}
            with patch('Utilities.clid_stereo_pipeline.make_reader', return_value=Reader()):
                metadata = index_source(bag, root / 'base', identity, frames, 'coefficients-hash')
            self.assertEqual(metadata['stereo_pairs'], 3)
            self.assertAlmostEqual(metadata['fps'], 10)
            self.assertEqual(validate_base(root / 'base', identity, 'coefficients-hash'),
                             [100_000_000, 200_000_000, 300_000_000])
            self.assertIsNone(validate_base(root / 'base', identity, 'wrong-hash'))
            self.assertFalse((root / 'base' / 'rgb_0').exists())

    def test_local_destination_rejects_nas_and_source(self):
        source = Path('/mnt/share/nas/eph/sequence')
        self.assertEqual(local_destination(Path('/mnt/share/local/eph/VSLAM/run'), source),
                         Path('/mnt/share/local/eph/VSLAM/run'))
        for output in (Path('/mnt/share/nas/eph/output'), source / 'output', Path('/mnt/share/other/output')):
            with self.subTest(output=output), self.assertRaises(ValueError):
                local_destination(output, source)

    def test_float32_coefficients_are_validated_and_quantized(self):
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / 'frame.npz'
            arrays = {key: np.full((4, 400, 640), 0.125, np.float32) for key in ('A', 'F', 'C1', 'C2')}
            np.savez_compressed(file, **arrays)
            values = read_component(file, sha256_file(file))
            self.assertTrue(all(value.dtype == np.float16 for value in values.values()))
            with self.assertRaisesRegex(ValueError, 'checksum'):
                read_component(file, 'wrong')

    def test_render_uses_per_camera_power_and_response(self):
        arrays = {key: np.zeros((4, 400, 640), np.float16) for key in ('A', 'F', 'C1', 'C2')}
        arrays['F'].fill(0.25)
        calibration = {'power_response': {'commanded': [0, 1], 'effective': [0, 1]},
                       'response': {'bayer_alpha': {key: 1 for key in ('R', 'G1', 'G2', 'B')}}}
        dark = render(arrays, calibration, 0, 0)
        bright = render(arrays, calibration, 1, 1)
        self.assertEqual(dark.shape, (800, 1280, 3))
        self.assertEqual(dark.dtype, np.uint8)
        self.assertEqual(int(dark.max()), 0)
        self.assertGreater(int(bright.min()), 0)
        right = json.loads(json.dumps(calibration))
        right['power_response']['effective'] = [0, 0.5]
        self.assertLess(float(render(arrays, right, 1, 1).mean()), float(bright.mean()))

    def test_render_keeps_red_bayer_site_red_in_bgr_png_bytes(self):
        arrays = {key: np.zeros((4, 400, 640), np.float16) for key in ('A', 'F', 'C1', 'C2')}
        arrays['A'][0].fill(1)
        calibration = {'power_response': {'commanded': [0, 1], 'effective': [0, 1]},
                       'response': {'bayer_alpha': {key: 1 for key in ('R', 'G1', 'G2', 'B')}}}
        bgr = render(arrays, calibration, 0, 0)
        self.assertGreater(int(bgr[400, 640, 2]), 250)
        self.assertEqual(int(bgr[400, 640, 0]), 0)

    def test_ae_feedback_is_12_bit_pre_gamma_bayer(self):
        arrays = {key: np.zeros((4, 400, 640), np.float16) for key in ('A', 'F', 'C1', 'C2')}
        arrays['A'].fill(0.5)
        calibration = {'power_response': {'commanded': [0, 1], 'effective': [0, 1]},
                       'response': {'bayer_alpha': {key: 1 for key in ('R', 'G1', 'G2', 'B')}}}
        feedback = synthetic_bayer(arrays, calibration, 0.1, 0, maximum=4095)
        self.assertEqual(feedback.dtype, np.uint16)
        self.assertEqual(int(feedback[0, 0]), 2048)
        self.assertEqual(int(feedback.max()), 2048)
        self.assertEqual(int(synthetic_bayer(arrays, calibration, 0.1, 2, maximum=4095).max()), 4095)

    def test_ae50_uses_previous_left_frame_for_shared_stereo_ev_and_reuses_trace(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base, coefficients, artifacts = (root / name for name in ('base', 'coefficients', 'artifacts'))
            for folder in (base, coefficients, artifacts):
                folder.mkdir()
            stamps = (100, 200, 300)
            (base / 'pairing.csv').write_text('timestamp_ns\n100\n200\n300\n')
            (base / 'groundtruth.csv').write_text('ts (ns),tx (m),ty (m),tz (m),qx,qy,qz,qw\n')
            (base / 'extraction_metadata.json').write_text(json.dumps({'fps': 10}))
            (coefficients / 'stereo-manifest.json').write_text('{}')
            release = {'cameras': {}}
            frames = {}
            for side in ('left', 'right'):
                name = f'{side}.json'
                release['cameras'][side] = {'calibration': name}
                (artifacts / name).write_text(json.dumps({
                    'side': side, 'power_response': {'commanded': [0, 1], 'effective': [0, 1]},
                }))
                frames[side] = {stamp: {'file': root / f'{side}-{stamp}.npz', 'sha256': 'hash'}
                                for stamp in stamps}
            projection = np.array([[600., 0, 640, 0], [0, 600, 400, 0], [0, 0, 1, 0]])
            calls = []
            def fake_render(_values, calibration, light, ev):
                calls.append((calibration['side'], light, ev))
                return np.zeros((800, 1280, 3), np.uint8)
            with patch('Utilities.clid_stereo_pipeline.stereo_maps', return_value=(
                    {'left': (None, None), 'right': (None, None)}, projection, 0.1)), \
                 patch('Utilities.clid_stereo_pipeline.read_component', return_value={}), \
                 patch('Utilities.clid_stereo_pipeline.synthetic_bayer',
                       return_value=np.zeros((4, 4), np.uint16)), \
                 patch('Utilities.clid_renderer.render', side_effect=fake_render), \
                 patch('Utilities.clid_stereo_pipeline.cv2.remap', side_effect=lambda image, *_a, **_kw: image):
                destination = prepare_variant(base, root / 'bag.mcap', coefficients, frames,
                                              artifacts, release, None, root / 'out', ae_light=0.1)
                again = prepare_variant(base, root / 'bag.mcap', coefficients, frames,
                                        artifacts, release, None, root / 'out', ae_light=0.1)
            self.assertEqual(destination, again)
            self.assertEqual(len(calls), 6)
            for index in range(3):
                self.assertEqual(calls[2 * index][1:], calls[2 * index + 1][1:])
            self.assertAlmostEqual(calls[0][2], 0)
            self.assertAlmostEqual(calls[2][2], np.log2(8.096 / 4))
            self.assertAlmostEqual(calls[4][2], np.log2(12.192 / 4))
            with (destination / 'ae_trace.csv').open(newline='') as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[0]['clamp'], 'none')
            self.assertEqual(rows[-1]['clamp'], 'max')
            self.assertEqual(float(rows[-1]['applied_next_ms']), 16.0)
            self.assertEqual(json.loads((destination / 'relight.json').read_text())['ae50']['trace'], 'ae_trace.csv')

    def test_auto_light_writes_trace_shared_controls_and_reuses_variant(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base, coefficients, artifacts = (root / name for name in ('base', 'coefficients', 'artifacts'))
            for folder in (base, coefficients, artifacts):
                folder.mkdir()
            stamps = (100_000_000, 200_000_000, 600_000_000)
            (base / 'pairing.csv').write_text('timestamp_ns\n' + ''.join(f'{s}\n' for s in stamps))
            (base / 'groundtruth.csv').write_text('ts (ns),tx (m),ty (m),tz (m),qx,qy,qz,qw\n')
            (base / 'extraction_metadata.json').write_text(json.dumps({'fps': 10}))
            (coefficients / 'stereo-manifest.json').write_text('{}')
            release = {'cameras': {}}
            frames = {}
            for side in ('left', 'right'):
                name = f'{side}.json'
                release['cameras'][side] = {'calibration': name}
                (artifacts / name).write_text(json.dumps({'side': side,
                    'power_response': {'commanded': [0, 1], 'effective': [0, 1]}}))
                frames[side] = {stamp: {'file': root / f'{side}-{stamp}.npz', 'sha256': 'hash'}
                                for stamp in stamps}
            projection = np.array([[600., 0, 640, 0], [0, 600, 400, 0], [0, 0, 1, 0]])
            calls = []
            def fake_render(_values, calibration, light, ev):
                calls.append((calibration['side'], light, ev))
                return np.zeros((8, 8, 3), np.uint8)
            def fake_bayer(_values, _calibration, light, ev, maximum=65535):
                return np.full((8, 8), round(100 * (light + 0.5) * 2 ** ev), np.uint16)
            with patch('Utilities.clid_stereo_pipeline.stereo_maps', return_value=(
                    {'left': (None, None), 'right': (None, None)}, projection, 0.1)), \
                 patch('Utilities.clid_stereo_pipeline.read_component',
                       return_value={'dummy': np.zeros((4, 8, 8), np.float16)}), \
                 patch('Utilities.clid_stereo_pipeline.synthetic_bayer', side_effect=fake_bayer), \
                 patch('Utilities.clid_renderer.render', side_effect=fake_render), \
                 patch('Utilities.clid_stereo_pipeline.cv2.remap', side_effect=lambda image, *_a, **_kw: image):
                destination = prepare_variant(base, root / 'bag.mcap', coefficients, frames,
                    artifacts, release, None, root / 'out', auto_policy=AutoLightPolicy())
                again = prepare_variant(base, root / 'bag.mcap', coefficients, frames,
                    artifacts, release, None, root / 'out', auto_policy=AutoLightPolicy())
            self.assertEqual(destination, again)
            self.assertEqual(len(calls), 6)
            for index in range(3):
                self.assertEqual(calls[2 * index][1:], calls[2 * index + 1][1:])
            with (destination / 'auto_light_trace.csv').open(newline='') as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 3)
            self.assertGreater(float(rows[-1]['light_commanded']), 0.1)
            self.assertGreaterEqual(float(rows[-1]['right_mean_dn_12bit']), 0)
            self.assertEqual(float(rows[-1]['right_saturated_fraction']), 0)
            self.assertEqual(json.loads((destination / 'relight.json').read_text())['auto_light']['light_rate_hz'], 3.0)
            self.assertTrue(valid_auto_light_trace(destination, list(stamps), AutoLightPolicy()))
            trace = destination / 'auto_light_trace.csv'
            trace.write_text(trace.read_text().replace('right_saturated_fraction', 'missing_saturation'))
            self.assertFalse(valid_auto_light_trace(destination, list(stamps), AutoLightPolicy()))

    def test_stereo_projection_scales_baseline_without_changing_meters(self):
        class Info:
            width, height = 1920, 1200
            k = [900, 0, 960, 0, 900, 600, 0, 0, 1]
            d = [0, 0, 0, 0, 0]
            r = [1, 0, 0, 0, 1, 0, 0, 0, 1]
            def __init__(self, tx):
                self.p = [900, 0, 960, tx, 0, 900, 600, 0, 0, 0, 1, 0]
        info = {'/cam_sync/cam0/camera_info': Info(0), '/cam_sync/cam1/camera_info': Info(-90)}
        with patch('Utilities.clid_renderer.read_camera_info', return_value=info):
            maps, projection, baseline = stereo_maps(Path('/ignored.mcap'), (1280, 800))
        self.assertEqual(set(maps), {'left', 'right'})
        self.assertAlmostEqual(float(projection[0, 0]), 600)
        self.assertAlmostEqual(baseline, 0.1)

    def test_coefficient_manifest_requires_full_stereo_and_correct_camera(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity = {'bag': '/source/bag.mcap', 'bag_size': 10, 'bag_mtime_ns': 123,
                        'capture_manifest_sha256': 'capture'}
            release = {'checkpoint': 'best.pt', 'sha256': {'best.pt': 'checkpoint', 'left.json': 'left-hash',
                       'right.json': 'right-hash'}, 'cameras': {}}
            group = {'complete': True, 'is_full_sequence': True, 'checkpoint_sha256': 'checkpoint',
                     'exact_common_timestamp_count': 3, 'cameras': {}}
            for side in ('left', 'right'):
                (root / side).mkdir()
                release['cameras'][side] = {'serial': side, 'input_topic': f'/{side}/raw',
                                            'metadata_topic': f'/{side}/meta', 'calibration': f'{side}.json'}
                records = []
                for index, stamp in enumerate((100, 200, 300)):
                    file = root / side / f'{index}.npz'
                    file.write_bytes(b'coefficient')
                    records.append({'header_stamp_ns': stamp, 'coefficients': {'path': file.name,
                                    'bytes': file.stat().st_size, 'sha256': sha256_file(file)}})
                manifest = {'complete': True, 'is_full_sequence': True, 'camera': side,
                            'camera_serial': side, 'topic': f'/{side}/raw', 'metadata_topic': f'/{side}/meta',
                            'checkpoint_sha256': 'checkpoint', 'config_sha256': f'{side}-hash',
                            'bag': identity['bag'], 'bag_bytes': 10, 'bag_mtime_ns': 123,
                            'capture_manifest_sha256': 'capture', 'expected_frames': 3,
                            'frame_count': 3, 'frames': records}
                path = root / side / 'manifest.json'
                path.write_text(json.dumps(manifest))
                group['cameras'][side] = {'manifest_sha256': sha256_file(path)}
            (root / 'stereo-manifest.json').write_text(json.dumps(group))
            self.assertEqual(len(validate_coefficients(root, release, identity)['left']), 3)
            group['is_full_sequence'] = False
            (root / 'stereo-manifest.json').write_text(json.dumps(group))
            self.assertIsNone(validate_coefficients(root, release, identity))

    def test_prepare_variant_writes_exact_stereo_pairs_and_scaled_calibration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base, coefficients, artifacts = (root / name for name in ('base', 'coefficients', 'artifacts'))
            for folder in (base, coefficients, artifacts):
                folder.mkdir()
            (base / 'pairing.csv').write_text('timestamp_ns\n100\n200\n300\n')
            (base / 'groundtruth.csv').write_text('ts (ns),tx (m),ty (m),tz (m),qx,qy,qz,qw\n')
            (base / 'extraction_metadata.json').write_text(json.dumps({'fps': 10}))
            (coefficients / 'stereo-manifest.json').write_text('{}')
            release = {'cameras': {}}
            frames = {}
            for side in ('left', 'right'):
                name = f'{side}.json'
                release['cameras'][side] = {'calibration': name}
                (artifacts / name).write_text(json.dumps({
                    'side': side, 'power_response': {'commanded': [0, 1], 'effective': [0, 1]},
                }))
                frames[side] = {stamp: {'file': root / f'{side}-{stamp}.npz', 'sha256': 'hash'}
                                for stamp in (100, 200, 300)}
            schedule = root / 'schedule.yaml'
            schedule.write_text('0: {light: 0.2, exposure_ev: 0}\n2: {light: 0.8, exposure_ev: 1}\n')
            projection = np.array([[600., 0, 640, 0], [0, 600, 400, 0], [0, 0, 1, 0]])
            dummy_maps = {'left': (None, None), 'right': (None, None)}
            calls = []
            def synthetic_render(_values, calibration, light, ev):
                calls.append((calibration['side'], light, ev))
                return np.zeros((800, 1280, 3), np.uint8)
            with patch('Utilities.clid_stereo_pipeline.stereo_maps', return_value=(dummy_maps, projection, 0.1)), \
                 patch('Utilities.clid_stereo_pipeline.read_component', return_value={}), \
                 patch('Utilities.clid_renderer.render', side_effect=synthetic_render), \
                 patch('Utilities.clid_stereo_pipeline.cv2.remap', side_effect=lambda image, *_a, **_kw: image):
                destination = prepare_variant(base, root / 'bag.mcap', coefficients, frames,
                                              artifacts, release, schedule, root / 'out')
                again = prepare_variant(base, root / 'bag.mcap', coefficients, frames,
                                        artifacts, release, schedule, root / 'out')
            self.assertEqual(destination, again)
            self.assertEqual(rgb_pairs(destination / 'rgb.csv'), [100, 200, 300])
            self.assertEqual(len(calls), 6)
            self.assertEqual(calls[0], ('left', 0.2, 0.0))
            self.assertEqual(calls[-1], ('right', 0.8, 1.0))
            calibration = json.loads((destination / 'calibration.yaml').read_text())
            self.assertEqual(calibration['cameras'][0]['image_dimension'], [1280, 800])
            self.assertAlmostEqual(calibration['cameras'][1]['T_BS'][3], 0.1)


if __name__ == '__main__':
    unittest.main()
