#!/usr/bin/env python3
"""Prepare a processed CLID bag for stereo relit SLAM using IllumiNet release 2.

NAS input and release artifacts are read-only. All generated files live on a
caller-selected local disk. Inference is deliberately a separate, immutable
stage: the IllumiNet release refuses to resume or overwrite partial exports.
"""

from __future__ import annotations

import argparse
from hashlib import sha256
import csv
import json
import math
import os
import select
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import yaml
from mcap.reader import make_reader
from mcap_ros2.decoder import DecoderFactory

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from Utilities.clid_relight import (  # noqa: E402
    atomic_json, load_schedule, object_fingerprint, sha256_file, temporal_completion,
)
from Utilities.borealhdr import (  # noqa: E402
    AE50_GAIN, AE50_SOURCE, AE50_TARGET, AE50_THRESHOLD, ae50_next_exposure,
)
from Utilities.clid_auto_light import AutoLightController, AutoLightPolicy  # noqa: E402
from Utilities.clid_nighthawk import NightHawkController, NightHawkPolicy, NightHawkWorker, load_trace as load_nighthawk_trace
from Utilities.extract_lightning_mcap import (  # noqa: E402
    camera_values, read_camera_info, timestamp_ns, write_calibration, write_csv,
)

from Utilities.clid_renderer import (  # noqa: E402
    read_component, synthetic_bayer, render, stereo_maps, render_rectified,
    implementation_identity, runtime_identity, verify_selected_pixels,
)
from Utilities.clid_renderer import CaptureRenderer, FlowBundle, blur_geometry, save_blur_diagnostics

DEFAULT_ARTIFACTS = Path('/mnt/share/nas/eph/clid-hdr-releases/clid-hdr-v634-release-2')
RELEASE_MANIFEST_SHA256 = 'e4629a19c5ff9370b56b6fed7f2fb23746860c1471f1597dadfff2b1dd927739'
SIDES = ('left', 'right')
KEYS = ('A', 'F', 'C1', 'C2')
INFO_TOPICS = ('/cam_sync/cam0/camera_info', '/cam_sync/cam1/camera_info')
RAW_TOPICS = ('/cam_sync/cam0/image_raw', '/cam_sync/cam1/image_raw')
ODOMETRY_TOPIC = '/odometry'
RENDER_VERSION = 1
AE50_FEEDBACK_VERSION = 1
AE50_INITIAL_MS = 4.0
AE50_MIN_MS = 1.0
AE50_MAX_MS = 16.0
AUTO_LIGHT_VERSION = 2


def local_root_default() -> Path | None:
    if root := os.environ.get('VSLAM_LOCAL_ROOT'):
        return Path(root)
    config = REPO / '.vslamlab-storage'
    if config.is_file() and (root := config.read_text().strip()):
        return Path(root) / 'clid_stereo'
    return None


def inference_command(artifacts: Path, source: Path, coefficients: Path, review: Path,
                      illuminet: Path | None, python: Path | None) -> tuple[list[str], Path, dict[str, str] | None]:
    arguments = ['--manifest', str(artifacts / 'manifest.json'), '--artifacts', str(artifacts),
                 '--camera', 'both', '--sequence', str(source),
                 '--coefficients-output', str(coefficients), '--output', str(review)]
    if illuminet is not None and python is not None:
        illuminet = illuminet.expanduser().resolve()
        # Preserve the venv launcher location: dereferencing bin/python can
        # bypass pyvenv.cfg and also drop its ffmpeg from the inference PATH.
        python = Path(os.path.abspath(python.expanduser()))
        if not python.is_file() or not (illuminet / 'scripts/infer_clid_hdr_release.py').is_file():
            raise FileNotFoundError('Explicit IllumiNet checkout or Python runtime is missing')
        environment = os.environ.copy()
        environment['PATH'] = str(python.parent) + os.pathsep + environment.get('PATH', '')
        if shutil.which('ffmpeg', path=environment['PATH']) is None:
            raise FileNotFoundError(f'ffmpeg is unavailable in the inference runtime PATH: {python.parent}')
        return [str(python), str(illuminet / 'scripts/infer_clid_hdr_release.py'), *arguments], illuminet, environment
    pixi = shutil.which('pixi')
    if pixi is None:
        raise FileNotFoundError('pixi is required for packaged CLID inference')
    prefix = [pixi, 'run', '--frozen', '--platform', 'linux-64-cuda128',
              '--manifest-path', str(REPO / 'pixi.toml'), '-e', 'clid-infer']
    subprocess.run([*prefix, 'python', '-c',
                    'import shutil, torch; assert torch.cuda.is_available(), "CUDA GPU unavailable"; '
                    'cap = torch.cuda.get_device_capability(); arch = f"sm_{cap[0]}{cap[1]}"; '
                    'assert arch in torch.cuda.get_arch_list(), f"PyTorch lacks {arch} kernels"; '
                    'assert shutil.which("ffmpeg"), "ffmpeg unavailable"; '
                    'torch.ones(1, device="cuda").square()'], cwd=REPO, check=True)
    return [*prefix, 'illuminet-clid-hdr-release', *arguments], REPO, None


def local_destination(path: Path, source: Path) -> Path:
    resolved = path.expanduser().resolve()
    if resolved.is_relative_to(Path('/mnt/share/nas')) or resolved.is_relative_to(source):
        raise ValueError(f'Output must not be in NAS or the source tree: {resolved}')
    if resolved.is_relative_to(Path('/mnt/share')) and not resolved.is_relative_to(Path('/mnt/share/local')):
        raise ValueError(f'Output must be under /mnt/share/local, not shared NAS: {resolved}')
    mounts = []
    for line in Path('/proc/mounts').read_text().splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        mount = Path(fields[1].replace('\\040', ' '))
        if resolved == mount or resolved.is_relative_to(mount):
            mounts.append((len(mount.parts), fields[2]))
    if resolved.is_relative_to(Path('/mnt/share/local')) and not any(
        line.split()[1].replace('\\040', ' ') == '/mnt/share/local'
        for line in Path('/proc/mounts').read_text().splitlines() if len(line.split()) >= 3
    ):
        raise ValueError('/mnt/share/local is not mounted; refusing to write onto the underlying disk')
    if mounts:
        filesystem = max(mounts)[1]
        if filesystem.startswith(('nfs', 'cifs', 'smb', 'fuse.sshfs', 'fuse.rclone')):
            raise ValueError(f'Output resolves to a network filesystem ({filesystem}): {resolved}')
    return resolved


def check_inference_space(bag: Path, work: Path) -> None:
    """Reserve approximate full-sequence coefficient and review space."""
    with bag.open('rb') as stream:
        summary = make_reader(stream).get_summary()
    if summary is None or summary.statistics is None:
        raise ValueError(f'MCAP summary unavailable for disk preflight: {bag}')
    counts = {channel.topic: summary.statistics.channel_message_counts.get(channel.id, 0)
              for channel in summary.channels.values()}
    if not all(counts.get(topic, 0) for topic in RAW_TOPICS):
        raise ValueError(f'Both RAW camera topics are required for disk preflight: {bag}')
    frames = max(counts[topic] for topic in RAW_TOPICS)
    required = frames * 50 * 1024**2 + 2 * 1024**3
    free = shutil.disk_usage(work).free
    print(f'Inference disk preflight: ~{required / 1024**3:.1f} GiB needed for {frames} frames/camera; '
          f'{free / 1024**3:.1f} GiB free (estimate)', flush=True)
    if free < required:
        raise OSError(f'Insufficient local space for estimated stereo inference: '
                      f'{free / 1024**3:.1f} GiB free < {required / 1024**3:.1f} GiB estimated')


def source_bag(source: Path) -> Path:
    if not (source / 'manifest.json').is_file():
        raise FileNotFoundError(source / 'manifest.json')
    bags = sorted((source / 'research-bag').glob('*.mcap'))
    if len(bags) != 1:
        raise ValueError(f'Expected exactly one research-bag MCAP in {source}')
    return bags[0]


def source_identity(source: Path, bag: Path) -> dict[str, Any]:
    stat = bag.stat()
    return {
        'source': str(source), 'bag': str(bag), 'bag_size': stat.st_size,
        'bag_mtime_ns': stat.st_mtime_ns,
        'capture_manifest_sha256': sha256_file(source / 'manifest.json'),
    }


def rgb_pairs(path: Path) -> list[int]:
    with path.open(newline='', encoding='utf-8') as stream:
        reader = csv.DictReader(stream)
        required = {'ts_rgb_0 (ns)', 'path_rgb_0', 'ts_rgb_1 (ns)', 'path_rgb_1'}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError(f'Stereo rgb.csv columns missing: {path}')
        rows = list(reader)
    stamps = []
    for row in rows:
        left, right = int(row['ts_rgb_0 (ns)']), int(row['ts_rgb_1 (ns)'])
        if left != right or Path(row['path_rgb_0']).stem != str(left) or Path(row['path_rgb_1']).stem != str(right):
            raise ValueError(f'Non-synchronous or mismatched preview pair: {row}')
        for side in (0, 1):
            if not (path.parent / row[f'path_rgb_{side}']).is_file():
                raise FileNotFoundError(path.parent / row[f'path_rgb_{side}'])
        stamps.append(left)
    if len(stamps) < 3 or len(set(stamps)) != len(stamps) or stamps != sorted(stamps):
        raise ValueError('Need at least three unique, increasing exact stereo timestamps')
    return stamps


def paired_timestamps(path: Path) -> list[int]:
    with path.open(newline='', encoding='utf-8') as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != ['timestamp_ns']:
            raise ValueError(f'Invalid RAW pairing index: {path}')
        stamps = [int(row['timestamp_ns']) for row in reader]
    if len(stamps) < 3 or stamps != sorted(set(stamps)):
        raise ValueError('Need at least three unique increasing RAW stereo timestamps')
    return stamps


def index_source(bag: Path, sequence: Path, identity: dict[str, Any],
                 frames: dict[str, dict[int, dict[str, Any]]], coefficients_hash: str) -> dict[str, Any]:
    """Pair verified inference RAW headers and read odometry; never decode previews."""
    paired = sorted(set(frames['left']) & set(frames['right']))
    if len(paired) < 3:
        raise ValueError(f'Only {len(paired)} exact RAW stereo timestamp matches')
    odometry = {}
    with bag.open('rb') as stream:
        reader = make_reader(stream, decoder_factories=[DecoderFactory()])
        for _, _, _, message in reader.iter_decoded_messages(topics=[ODOMETRY_TOPIC]):
            stamp = timestamp_ns(message)
            pose = message.pose.pose
            odometry.setdefault(stamp, [stamp, pose.position.x, pose.position.y, pose.position.z,
                                         pose.orientation.x, pose.orientation.y, pose.orientation.z,
                                         pose.orientation.w])
            if len(odometry) % 500 == 0:
                print(f'Odometry index: {len(odometry)} poses', flush=True)
    if not odometry:
        raise ValueError('No odometry messages in source bag')
    intervals = np.diff(np.asarray(paired, np.int64)) / 1e9
    fps = float(1 / np.median(intervals[intervals > 0]))
    sequence.mkdir(parents=True, exist_ok=True)
    write_csv(sequence / 'pairing.csv', ['timestamp_ns'], [[stamp] for stamp in paired])
    write_csv(sequence / 'groundtruth.csv',
              ['ts (ns)', 'tx (m)', 'ty (m)', 'tz (m)', 'qx', 'qy', 'qz', 'qw'],
              [odometry[stamp] for stamp in sorted(odometry)])
    metadata = {'schema_version': 1, 'status': 'complete', 'source_bag': str(bag),
                'source_fingerprint': identity, 'coefficients_manifest_sha256': coefficients_hash,
                'stereo_pairs': len(paired),
                'left_raw_frames': len(frames['left']),
                'right_raw_frames': len(frames['right']),
                'odometry_poses': len(odometry), 'fps': fps,
                'topics': {'left': RAW_TOPICS[0], 'right': RAW_TOPICS[1], 'odometry': ODOMETRY_TOPIC}}
    atomic_json(sequence / 'extraction_metadata.json', metadata)
    print(f'RAW index: {len(paired)} exact stereo pairs, {len(odometry)} odometry poses, {fps:.3f} Hz', flush=True)
    return metadata


def validate_base(sequence: Path, identity: dict[str, Any], coefficients_hash: str | None = None) -> list[int] | None:
    marker = sequence / 'extraction_metadata.json'
    if not marker.is_file():
        return None
    try:
        metadata = json.loads(marker.read_text())
        if metadata.get('source_fingerprint') != identity or metadata.get('status') != 'complete':
            return None
        if coefficients_hash is not None and metadata.get('coefficients_manifest_sha256') != coefficients_hash:
            return None
        stamps = paired_timestamps(sequence / 'pairing.csv')
        if len(stamps) != metadata.get('stereo_pairs'):
            return None
        if not (sequence / 'groundtruth.csv').is_file():
            return None
        return stamps
    except (OSError, ValueError, KeyError, json.JSONDecodeError):
        return None


def validate_coefficients(root: Path, release: dict[str, Any], identity: dict[str, Any],
                          release_manifest_hash: str | None = None) -> dict[str, dict[int, dict[str, Any]]] | None:
    group_path = root / 'stereo-manifest.json'
    if not group_path.is_file():
        return None
    try:
        group = json.loads(group_path.read_text())
        if group.get('complete') is not True or group.get('is_full_sequence') is not True:
            return None
        if release_manifest_hash is not None and group.get('release_manifest_sha256') != release_manifest_hash:
            return None
        if group.get('checkpoint_sha256') != release['sha256'][release['checkpoint']]:
            return None
        if group.get('exact_common_timestamp_count', 0) < 3:
            return None
        result = {}
        for side in SIDES:
            folder = root / side
            manifest_path = folder / 'manifest.json'
            manifest = json.loads(manifest_path.read_text())
            contract = release['cameras'][side]
            if not (manifest.get('complete') and manifest.get('is_full_sequence')):
                return None
            if manifest.get('camera') != side or manifest.get('camera_serial') != contract['serial']:
                return None
            if manifest.get('topic') != contract['input_topic'] or manifest.get('metadata_topic') != contract['metadata_topic']:
                return None
            if manifest.get('checkpoint_sha256') != group['checkpoint_sha256']:
                return None
            if manifest.get('config_sha256') != release['sha256'][contract['calibration']]:
                return None
            if manifest.get('bag') != identity['bag'] or manifest.get('bag_bytes') != identity['bag_size'] or manifest.get('bag_mtime_ns') != identity['bag_mtime_ns']:
                return None
            if manifest.get('capture_manifest_sha256') != identity['capture_manifest_sha256']:
                return None
            if manifest.get('frame_count') != len(manifest.get('frames', [])):
                return None
            if sha256_file(manifest_path) != group['cameras'][side]['manifest_sha256']:
                return None
            frames = {}
            for frame in manifest['frames']:
                stamp = int(frame['header_stamp_ns'])
                if stamp in frames:
                    return None
                info = frame['coefficients']
                file = folder / info['path']
                if file.stat().st_size != info['bytes']:
                    return None
                frames[stamp] = {'file': file, 'sha256': info['sha256'], 'record': frame}
            if len(frames) != manifest['expected_frames']:
                return None
            result[side] = frames
        if len(set(result['left']) & set(result['right'])) != group['exact_common_timestamp_count']:
            return None
        return result
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None










def valid_ae_trace(destination: Path, stamps: list[int], light: float) -> bool:
    """Do not reuse an AE variant with incomplete or inconsistent feedback."""
    try:
        with (destination / 'ae_trace.csv').open(newline='') as stream:
            rows = list(csv.DictReader(stream))
        dense = load_schedule(destination / 'schedule.yaml', len(stamps))
        if len(rows) != len(stamps):
            return False
        for index, (stamp, row, setting) in enumerate(zip(stamps, rows, dense)):
            if int(row['frame_num']) != index or int(row['timestamp_ns']) != stamp:
                return False
            exposure = float(row['applied_exposure_ms'])
            if not AE50_MIN_MS <= exposure <= AE50_MAX_MS:
                return False
            if not math.isclose(exposure, AE50_INITIAL_MS * 2 ** setting['exposure_ev'], abs_tol=1e-9):
                return False
            if not math.isclose(float(row['light_commanded']), light, abs_tol=1e-12):
                return False
            if index + 1 < len(rows) and not math.isclose(
                float(row['applied_next_ms']), float(rows[index + 1]['applied_exposure_ms']), abs_tol=1e-9
            ):
                return False
        return True
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        return False


def valid_auto_light_trace(destination: Path, stamps: list[int], policy: AutoLightPolicy) -> bool:
    try:
        with (destination / 'auto_light_trace.csv').open(newline='') as stream:
            rows = list(csv.DictReader(stream))
        dense = load_schedule(destination / 'schedule.yaml', len(stamps))
        if len(rows) != len(stamps):
            return False
        last_change = None
        for index, (stamp, row, setting) in enumerate(zip(stamps, rows, dense)):
            light = float(row['light_commanded'])
            ms = float(row['applied_exposure_ms'])
            right_mean = float(row['right_mean_dn_12bit'])
            right_saturated = float(row['right_saturated_fraction'])
            if int(row['frame_num']) != index or int(row['timestamp_ns']) != stamp:
                return False
            if not policy.light_min <= light <= 1 or not 1 <= ms <= 16:
                return False
            if not math.isfinite(right_mean) or not 0 <= right_mean <= 4095:
                return False
            if not math.isfinite(right_saturated) or not 0 <= right_saturated <= 1:
                return False
            if not math.isclose(light, setting['light'], abs_tol=1e-9) or not math.isclose(
                ms, 4 * 2 ** setting['exposure_ev'], abs_tol=1e-9):
                return False
            if index and not math.isclose(light, float(rows[index - 1]['applied_next_light']), abs_tol=1e-9):
                return False
            if index and not math.isclose(ms, float(rows[index - 1]['applied_next_ms']), abs_tol=1e-9):
                return False
            if index and abs(light - float(rows[index - 1]['light_commanded'])) > 1e-12:
                if abs(light - float(rows[index - 1]['light_commanded'])) > policy.max_step + 1e-9:
                    return False
                if last_change is not None and stamp - last_change < math.ceil(1e9 / policy.rate_hz):
                    return False
                last_change = stamp
        return True
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        return False


def valid_nighthawk_trace(destination,stamps):
    try:load_nighthawk_trace(destination,stamps);return True
    except (OSError,ValueError,KeyError,TypeError):return False


def verify_variant_sources(policy_sources,implementation,nighthawk=None):
    """Recheck frozen inputs before accepting a cache OR publishing new images."""
    if nighthawk is not None:nighthawk.verify()
    if any(sha256_file(Path(__file__).with_name(name))!=value for name,value in policy_sources.items()):
        raise ValueError('Control policy code changed during variant preparation')
    if implementation_identity()!=implementation:raise ValueError('Renderer changed during variant preparation')


def prepare_variant(base: Path, bag: Path, coefficients: Path, frames: dict[str, dict[int, dict[str, Any]]],
                    artifacts: Path, release: dict[str, Any], schedule: Path | None, output: Path,
                    ae_light: float | None = None, auto_policy: AutoLightPolicy | None = None,
                    blur_manifest: Path | None = None, blur_diagnostics: bool = False,
                    nighthawk: NightHawkWorker | None = None) -> Path:
    """Serialize variant writers; publish a complete marker only after verification."""
    import fcntl
    output.mkdir(parents=True,exist_ok=True)
    with (output/'.variant-render.lock').open('a+b') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        return _prepare_variant(base,bag,coefficients,frames,artifacts,release,schedule,output,
                                ae_light,auto_policy,blur_manifest,blur_diagnostics,nighthawk)


def _prepare_variant(base: Path, bag: Path, coefficients: Path, frames: dict[str, dict[int, dict[str, Any]]],
                    artifacts: Path, release: dict[str, Any], schedule: Path | None, output: Path,
                    ae_light: float | None = None, auto_policy: AutoLightPolicy | None = None,
                    blur_manifest: Path | None = None, blur_diagnostics: bool = False,
                    nighthawk: NightHawkWorker | None = None) -> Path:
    stamps = [stamp for stamp in paired_timestamps(base / 'pairing.csv') if stamp in frames['left'] and stamp in frames['right']]
    if len(stamps) < 3:
        raise ValueError('Fewer than three exact preview/left-RAW/right-RAW timestamp matches')
    if sum(value is not None for value in (schedule, ae_light, auto_policy, nighthawk)) != 1:
        raise ValueError('Choose exactly one of schedule YAML, AE50 fixed light, AE50 auto-light, or NightHawk')
    if ae_light is not None and (not math.isfinite(ae_light) or not 0 <= ae_light <= 1):
        raise ValueError('AE50 light must be a finite fraction in [0, 1]')
    dense = load_schedule(schedule, len(stamps)) if schedule is not None else None
    calibrations = {side: json.loads((artifacts / release['cameras'][side]['calibration']).read_text()) for side in SIDES}
    flow=FlowBundle(blur_manifest) if blur_manifest is not None else None
    if blur_diagnostics and flow is None:raise ValueError('Blur diagnostics require --blur-manifest')
    if flow is not None:
        for side in SIDES:
            flow.bind(coefficients/side,side,stamps)
            if json.loads((coefficients/side/'manifest.json').read_text())['calibration']!=calibrations[side]:
                raise ValueError('Release and exported coefficient calibrations differ')
    implementation=implementation_identity()
    maps,projection,baseline=stereo_maps(bag,(1280,800))
    geometry={side:blur_geometry(bag,maps[side],side) for side in SIDES} if flow is not None else {}
    policy_sources={name:sha256_file(Path(__file__).with_name(name)) for name in (
        'clid_stereo_pipeline.py','clid_auto_light.py','borealhdr.py','boreal_ae_controllers.py','clid_relight.py')}
    if nighthawk is not None:
        policy_sources.update({name:sha256_file(Path(__file__).with_name(name)) for name in ('clid_nighthawk.py','clid_nighthawk_worker.py')})
    fingerprint = object_fingerprint({
        'renderer_version': RENDER_VERSION, 'renderer_implementation': implementation, 'renderer_runtime': runtime_identity(), 'bag': str(bag),
        'blur':flow.identity if flow is not None else None,'blur_diagnostics':blur_diagnostics,
        'policy_sources':policy_sources,
        'base_files':{name:sha256_file(base/name) for name in ('pairing.csv','groundtruth.csv')},
        'rectification_maps':{side:[None if value is None else {
            'shape':list(value.shape),'dtype':str(value.dtype),'sha256':sha256(np.ascontiguousarray(value).tobytes()).hexdigest()}
            for value in maps[side]] for side in SIDES},
        'projection':projection.tolist(),'baseline_m':baseline,
        'blur_geometry':{side:[v.tolist() for v in values[:-1]] for side,values in geometry.items()},
        'coefficients_manifest': sha256_file(coefficients / 'stereo-manifest.json'),
        'base_metadata': sha256_file(base / 'extraction_metadata.json'),
        'calibrations': {side: sha256_file(artifacts / release['cameras'][side]['calibration']) for side in SIDES},
        'policy': {'nighthawk':nighthawk.identity} if nighthawk is not None else {'schedule': dense} if dense is not None else {
            'ae50_source': AE50_SOURCE, 'feedback_version': AE50_FEEDBACK_VERSION,
            'light': ae_light, 'initial_ms': AE50_INITIAL_MS,
            'min_ms': AE50_MIN_MS, 'max_ms': AE50_MAX_MS,
        } if auto_policy is None else {'auto_light_version': AUTO_LIGHT_VERSION,
            'ae50_source': AE50_SOURCE, 'feedback_version': AE50_FEEDBACK_VERSION,
            'light_min': auto_policy.light_min, 'preferred_ms': auto_policy.preferred_ms,
            'rate_hz': auto_policy.rate_hz, 'max_step': auto_policy.max_step,
            'initial_ms': AE50_INITIAL_MS, 'max_ms': AE50_MAX_MS},
    })
    destination = output / 'variants' / fingerprint / 'dataset' / base.name
    marker = destination / 'relight.json'
    if marker.is_file():
        previous = json.loads(marker.read_text())
        if previous.get('status') == 'complete' and previous.get('fingerprint') == fingerprint:
            inventory = previous.get('image_bytes', {})
            checksums=previous.get('image_sha256',{})
            diagnostic_files=previous.get('diagnostic_sha256',{})
            metadata_hashes=previous.get('artifact_sha256',{})
            support = ('rgb.csv', 'calibration.yaml', 'groundtruth.csv', 'relight.csv','schedule.yaml')
            if ae_light is not None:
                support += ('schedule.yaml', 'ae_trace.csv')
            if auto_policy is not None:
                support += ('schedule.yaml', 'auto_light_trace.csv')
            if nighthawk is not None:
                support += ('nighthawk_trace.jsonl',)
            if all((destination / name).is_file() for name in support) and len(inventory) == 2 * len(stamps) and all(
                (destination / path).is_file() and (destination / path).stat().st_size == size
                for path, size in inventory.items()
            ) and all(name in metadata_hashes for name in support) and all(
                (destination/path).is_file() and sha256_file(destination/path)==checksum
                for path,checksum in metadata_hashes.items()
            ) and len(checksums)==2*len(stamps) and all(
                sha256_file(destination/path)==checksum for path,checksum in checksums.items()
            ) and (not blur_diagnostics or len(diagnostic_files)>=2*len(stamps)) and all(
                (destination/path).is_file() and sha256_file(destination/path)==checksum
                for path,checksum in diagnostic_files.items()
            ) and rgb_pairs(destination / 'rgb.csv') == stamps and (
                ae_light is None or valid_ae_trace(destination, stamps, ae_light)
            ) and (
                auto_policy is None or valid_auto_light_trace(destination, stamps, auto_policy)
            ) and (nighthawk is None or valid_nighthawk_trace(destination,stamps)):
                verify_variant_sources(policy_sources,implementation,nighthawk)
                print(f'Relight: SKIP (verified) {destination}', flush=True)
                return destination
    marker.unlink(missing_ok=True) # A rebuild/interruption must not retain an old complete marker.
    metadata = json.loads((base / 'extraction_metadata.json').read_text())
    for side in SIDES:
        (destination / ('rgb_0' if side == 'left' else 'rgb_1')).mkdir(parents=True, exist_ok=True)
    rows = []
    trace = []
    ae_rows = []
    auto_rows = []
    image_bytes = {}
    image_sha256={};diagnostic_sha256={};diagnostic_entries={}
    nh_controller=NightHawkController(nighthawk.policy,nighthawk) if nighthawk is not None else None
    nh_rows=[]
    if nighthawk is not None:(destination/'nighthawk_trace.jsonl').write_text('')
    exposure_ms = AE50_INITIAL_MS
    controller = AutoLightController(auto_policy) if auto_policy is not None else None
    interval_ns = int(np.median(np.diff(np.asarray(stamps, dtype=np.int64))))
    if dense is None:
        dense = []
    for index, stamp in enumerate(stamps):
        setting = nh_controller.controls(stamp) if nh_controller is not None else dense[index] if ae_light is None and controller is None else {
            'light': controller.light if controller is not None else ae_light,
            'exposure_ev': math.log2((controller.exposure_ms if controller is not None else exposure_ms)
                                     / AE50_INITIAL_MS),
        }
        row = [stamp, f'rgb_0/{stamp}.png', stamp, f'rgb_1/{stamp}.png']
        for side, relative in zip(SIDES, (row[1], row[3])):
            info = frames[side][stamp]
            packed = read_component(info['file'], info['sha256'])
            capture=None
            if flow is not None:
                capture=CaptureRenderer(packed,calibrations[side],maps[side],
                                        velocity=flow.velocity(side,stamp),geometry=geometry[side])
                flow.verify_reference(side,stamp,capture.image(1.,0.))

            def meter_bayer(light,ev,maximum=4095):
                return capture.bayer(light,ev,maximum) if capture is not None else synthetic_bayer(
                    packed,calibrations[side],light,ev,maximum=maximum)
            if side == 'left' and ae_light is not None:
                bayer12 = meter_bayer(ae_light,setting['exposure_ev'])
                mean_dn, requested_ms = ae50_next_exposure(bayer12, exposure_ms)
                next_ms = min(AE50_MAX_MS, max(AE50_MIN_MS, requested_ms))
                clamp = 'min' if requested_ms < AE50_MIN_MS else 'max' if requested_ms > AE50_MAX_MS else 'none'
                ae_rows.append([index, stamp, ae_light, setting['exposure_ev'], exposure_ms,
                                mean_dn, mean_dn - AE50_TARGET, requested_ms, next_ms, clamp])
            if side == 'left' and controller is not None:
                bayer12 = meter_bayer(setting['light'],setting['exposure_ev'])
                mean_dn, requested_ms = ae50_next_exposure(bayer12, controller.exposure_ms)
                sampled = {key: value[:, ::8, ::8] for key, value in packed.items()}

                @lru_cache(maxsize=256)
                def meter(light: float, ms: float) -> float:
                    # With blur, render full calibrated CFA context before any
                    # metering. Applying a native warp to sliced coefficients
                    # would silently change the coordinate system.
                    candidate = (meter_bayer(light,math.log2(ms/AE50_INITIAL_MS)) if capture is not None
                                 else synthetic_bayer(sampled,calibrations['left'],light,
                                                      math.log2(ms/AE50_INITIAL_MS),maximum=4095))
                    return float(np.mean(cv2.cvtColor(candidate, cv2.COLOR_BAYER_RG2GRAY)))

                next_stamp = stamps[index + 1] if index + 1 < len(stamps) else stamp + interval_ns
                decision = controller.step(requested_ms, next_stamp, meter)

                def full_meter(light: float, ms: float) -> float:
                    candidate = meter_bayer(light,math.log2(ms/AE50_INITIAL_MS))
                    return float(np.mean(cv2.cvtColor(candidate, cv2.COLOR_BAYER_RG2GRAY)))

                requested_full = full_meter(setting['light'], min(16.0, max(1.0, requested_ms)))
                predicted_full = full_meter(float(decision['next_light']), float(decision['next_ms']))
                auto_rows.append([index, stamp, setting['light'],
                                  AE50_INITIAL_MS * 2 ** setting['exposure_ev'], mean_dn,
                                  mean_dn - AE50_TARGET, requested_ms, requested_full,
                                  decision['ideal_light'], decision['next_light'], decision['next_ms'],
                                  decision['light_limit'], decision['exposure_limit'],
                                  predicted_full, predicted_full - requested_full])
            if side == 'right' and controller is not None:
                right_bayer = meter_bayer(setting['light'],setting['exposure_ev'])
                right_mean = float(np.mean(cv2.cvtColor(right_bayer, cv2.COLOR_BAYER_RG2GRAY)))
                right_saturated = float(np.count_nonzero(right_bayer >= 4094) / right_bayer.size)
                auto_rows[-1].extend([right_mean, right_saturated])
            image = (capture.image(setting['light'],setting['exposure_ev']) if capture is not None else
                     render_rectified(packed,calibrations[side],setting['light'],setting['exposure_ev'],maps[side]))
            if side=='left' and nh_controller is not None:
                stats=nighthawk.score(image)
                entry=nh_controller.observe(index,stamp,stats);nh_rows.append(entry)
                with (destination/'nighthawk_trace.jsonl').open('a') as stream:
                    stream.write(json.dumps(entry,allow_nan=False)+'\n');stream.flush()
                print(f"NightHawk {index+1}/{len(stamps)} {entry['phase']} U={entry['utility']:.6g} best={entry['held_optimal_utility']} {entry['event']}",flush=True)
            target = destination / relative
            temporary = target.with_name(f'{target.stem}.tmp.png')
            if not cv2.imwrite(str(temporary), image):
                raise OSError(f'Could not write {temporary}')
            temporary.replace(target)
            image_bytes[relative] = target.stat().st_size
            image_sha256[relative]=sha256_file(target)
            if blur_diagnostics:
                folder=destination/'diagnostics'/side
                diagnostic_entries[f'{side}/{stamp}']=save_blur_diagnostics(folder,capture,setting['light'],
                    setting['exposure_ev'],timestamp_ns=stamp,side=side)
                for path in folder.glob(f'{stamp}*'):
                    diagnostic_sha256[str(path.relative_to(destination))]=sha256_file(path)
        if ae_light is not None or controller is not None or nh_controller is not None:
            dense.append(setting)
            if ae_light is not None:
                exposure_ms = next_ms
        rows.append(row)
        trace.append([index, stamp, setting['light'], setting['exposure_ev'],
                      float(np.interp(setting['light'], calibrations['left']['power_response']['commanded'], calibrations['left']['power_response']['effective'])),
                      float(np.interp(setting['light'], calibrations['right']['power_response']['commanded'], calibrations['right']['power_response']['effective']))])
        if index == 0 or (index + 1) % 25 == 0 or index == len(stamps) - 1:
            ae_status = (f', mean={mean_dn:.1f}/4095 DN, next={next_ms:.3f} ms'
                         f' ({clamp} clamp)' if ae_light is not None else
                         f', mean={mean_dn:.1f}/4095 DN, next light={decision["next_light"]:.3f},'
                         f' next={decision["next_ms"]:.3f} ms'
                         if controller is not None else '')
            print(f'Relight: {index + 1}/{len(stamps)} pairs ({100 * (index + 1) / len(stamps):.1f}%) | light={setting["light"]:g}, EV={setting["exposure_ev"]:+g}{ae_status}', flush=True)
    write_csv(destination / 'rgb.csv', ['ts_rgb_0 (ns)', 'path_rgb_0', 'ts_rgb_1 (ns)', 'path_rgb_1'], rows)
    write_csv(destination / 'relight.csv', ['frame_num', 'timestamp_ns', 'light_commanded', 'exposure_ev', 'left_effective_power', 'right_effective_power'], trace)
    if ae_light is not None:
        (destination / 'schedule.yaml').write_text(yaml.safe_dump({index: setting for index, setting in enumerate(dense)}, sort_keys=False))
        write_csv(destination / 'ae_trace.csv', ['frame_num', 'timestamp_ns', 'light_commanded',
                  'exposure_ev', 'applied_exposure_ms', 'left_mean_dn_12bit', 'error_dn',
                  'requested_next_ms', 'applied_next_ms', 'clamp'], ae_rows)
    if controller is not None:
        (destination / 'schedule.yaml').write_text(yaml.safe_dump({index: setting for index, setting in enumerate(dense)}, sort_keys=False))
        write_csv(destination / 'auto_light_trace.csv', ['frame_num', 'timestamp_ns', 'light_commanded',
                  'applied_exposure_ms', 'left_mean_dn_12bit', 'error_dn', 'ae50_requested_ms',
                  'requested_mean_dn_full', 'ideal_next_light', 'applied_next_light',
                  'applied_next_ms', 'light_limit', 'exposure_limit', 'predicted_next_mean_dn_full',
                  'prediction_error_dn', 'right_mean_dn_12bit', 'right_saturated_fraction'], auto_rows)
    shutil.copy2(base / 'groundtruth.csv', destination / 'groundtruth.csv')
    write_calibration(destination / 'calibration.yaml', projection, baseline, float(metadata['fps']), (1280, 800))
    (destination/'schedule.yaml').write_text(yaml.safe_dump({i:setting for i,setting in enumerate(dense)},sort_keys=False))
    if nighthawk is not None:load_nighthawk_trace(destination,stamps)
    artifact_sha256={name:sha256_file(destination/name) for name in (
        'rgb.csv','calibration.yaml','groundtruth.csv','relight.csv','schedule.yaml','ae_trace.csv','auto_light_trace.csv','nighthawk_trace.jsonl')
        if (destination/name).is_file()}
    verify_variant_sources(policy_sources,implementation,nighthawk)
    atomic_json(marker, {
        'schema_version': 1, 'status': 'complete', 'fingerprint': fingerprint,
        'renderer_implementation': implementation, 'renderer_runtime': runtime_identity(),
        'blur':flow.identity if flow is not None else None,
        'blur_manifest':str(flow.path) if flow is not None else None,
        'image_sha256':image_sha256,'diagnostic_sha256':diagnostic_sha256,
        'artifact_sha256':artifact_sha256,'policy_sources':policy_sources,
        'blur_diagnostics':diagnostic_entries,
        'source_bag': str(bag), 'base_sequence': str(base), 'coefficients': str(coefficients),
        'schedule_yaml':str(destination/'schedule.yaml'),
        'input_schedule_yaml':str(schedule) if schedule is not None else None,
        'ae50': None if ae_light is None else {
            'source': AE50_SOURCE, 'light_commanded': ae_light, 'initial_exposure_ms': AE50_INITIAL_MS,
            'min_exposure_ms': AE50_MIN_MS, 'max_exposure_ms': AE50_MAX_MS,
            'target_dn_12bit': AE50_TARGET, 'deadband_dn': AE50_THRESHOLD, 'gain_ms_per_dn': AE50_GAIN,
            'feedback': 'left synthetic unrectified BayerRG12; frame n controls frame n+1',
            'trace': 'ae_trace.csv', 'feedback_version': AE50_FEEDBACK_VERSION,
        }, 'frame_count': len(stamps), 'baseline_m': baseline,
        'auto_light': None if auto_policy is None else {
            'version': AUTO_LIGHT_VERSION, 'ae50_source': AE50_SOURCE,
            'light_min': auto_policy.light_min, 'light_max': 1.0,
            'light_rate_hz': auto_policy.rate_hz, 'light_max_step': auto_policy.max_step,
            'preferred_exposure_ms': auto_policy.preferred_ms,
            'trace': 'auto_light_trace.csv', 'feedback': 'left synthetic BayerRG12; frame n controls n+1',
            'search': ('full Bayer candidate metering with shared blur' if flow is not None else
                       '8x subsampled Bayer candidate grid; full-resolution prediction logged'),
        },
        'nighthawk':None if nighthawk is None else {'identity':nighthawk.identity,'trace':'nighthawk_trace.jsonl',
            'feedback':'native rectified left BGR8; sequential timestamped probes; applied controls identical stereo',
            'final_state':nh_controller.finish(),'moving_scene_replay':True},
        'resolution': [1280, 800], 'image_bytes': image_bytes,
        'display': 'camera-specific Bayer response, demosaic, gamma 2.2; no independent display exposure',
        'component_storage': 'IllumiNet float32 loaded and quantized to float16 before synthesis',
        'groundtruth_caveat': 'Extracted odometry is body-frame, not independently surveyed camera GT',
        'completed_at': datetime.now(timezone.utc).isoformat(),
    })
    print(f'Stereo SLAM sequence: {destination}', flush=True)
    return destination


def launch_control_plot(prepared: Path) -> subprocess.Popen[str]:
    """Start the file-open plot before SLAM can read the first frame."""
    metadata=json.loads((prepared/'relight.json').read_text()) if (prepared/'relight.json').is_file() else {}
    if metadata.get('nighthawk'):
        process=subprocess.Popen([sys.executable,str(Path(__file__).with_name('clid_nighthawk_plot.py')),str(prepared)],
                                 stdout=subprocess.PIPE,text=True)
        try:
            ready,_,_=select.select([process.stdout],[],[],15)
            line=process.stdout.readline().strip() if ready else ''
            if not line.startswith('READY http'):raise RuntimeError('NightHawk web plot did not start')
        except BaseException:
            if process.poll() is None:process.terminate();process.wait(timeout=3)
            raise
        process.stdout.close()
        print('NightHawk live controls / utility / BO: '+line.removeprefix('READY '),flush=True)
        return process
    if not os.environ.get('DISPLAY'):
        raise RuntimeError('Live control plot requires an X display; use demo with DISPLAY set')
    script = Path(__file__).with_name('clid_control_plot.py')
    process = subprocess.Popen([sys.executable, str(script), str(prepared)],
                               stdout=subprocess.PIPE, text=True)
    try:
        ready, _, _ = select.select([process.stdout], [], [], 10)
        if not ready or process.stdout.readline().strip() != 'READY':
            raise RuntimeError('CLID control plot did not start; check the graphical display')
    except Exception:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=3)
        raise
    process.stdout.close()
    print('CLID control plot: watching prepared left-frame reads', flush=True)
    return process


def run_slam(prepared: Path, slam: str, headless: bool, output: Path,
             control_plot: bool = False) -> Path:
    from Baselines.get_baseline import get_baseline, list_available_baselines
    from Run.single_sequence import evaluate_single_trajectory, run_single_baseline
    if slam not in list_available_baselines() or 'stereo' not in get_baseline(slam).modes:
        raise ValueError(f'{slam} is not an available stereo SLAM baseline')
    result = output / 'results' / f'{datetime.now(timezone.utc):%Y%m%d_%H%M%S_%f}_{slam}_stereo'
    result.mkdir(parents=True)
    config = result / 'config.yaml'
    config.write_text(yaml.safe_dump({
        'DATASET': {'base_path': str(prepared.parent), 'name': prepared.name, 'baseline': slam,
                    'dataset': 'lightning', 'sensor_type': 'stereo', 'groundtruth_format': 'kitti',
                    'output_dir': str(result)},
        'EVALUATION': {'max_time_difference_s': 0.02, 'fast_lio': {'enabled': False}},
    }, sort_keys=False))
    plotter = None
    try:
        if control_plot:
            plotter = launch_control_plot(prepared)
        trajectory = run_single_baseline(config, headless=headless)
        evaluate_single_trajectory(config, trajectory)
    finally:
        if plotter is not None and plotter.poll() is None:
            plotter.terminate()
            try:
                plotter.wait(timeout=3)
            except subprocess.TimeoutExpired:
                plotter.kill()
                plotter.wait()
    temporal = temporal_completion(trajectory, prepared / 'groundtruth.csv')
    atomic_json(result / 'clid_run.json', {'prepared': str(prepared), 'trajectory': str(trajectory),
                                           'temporal': temporal, 'slam': slam, 'mode': 'stereo'})
    print(f'SLAM results: {result}', flush=True)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('check', 'status', 'prepare-coefficients', 'prepare', 'run', 'demo'))
    parser.add_argument('source', type=Path, help='Processed CLID sequence root with manifest.json and research-bag/*.mcap')
    parser.add_argument('--schedule-yaml', type=Path)
    parser.add_argument('--oracle-pixel-receipt', type=Path, help='Verify selected oracle pixels before any SLAM')
    parser.add_argument('--blur-manifest',type=Path,help='Verified stereo flow bundle; enable shared incremental blur')
    parser.add_argument('--blur-diagnostics',action='store_true',help='Save flow/smear/applied-difference NPZs and heatmaps')
    parser.add_argument('--nighthawk',action='store_true',help='Event-triggered R2D2/GP light and exposure control')
    parser.add_argument('--nighthawk-config',type=Path,help='NightHawk policy YAML; defaults match published params')
    parser.add_argument('--nighthawk-python',type=Path,help='Isolated scorer Python; default .pixi/envs/clid-nighthawk/bin/python')
    parser.add_argument('--nighthawk-r2d2-root',type=Path,help='R2D2 checkout; or R2D2_ROOT')
    parser.add_argument('--nighthawk-checkpoint',type=Path,help='Default faster2d2_WASF_N16.pt under R2D2 checkout')
    parser.add_argument('--nighthawk-device',default='auto',help='auto, cpu, or cuda:0 in isolated scorer')
    parser.add_argument('--ae', action='store_true', help='Use BorealHDR classical AE50 on CLID left Bayer feedback')
    parser.add_argument('--light', type=float, help='Fixed commanded light fraction [0,1] for --ae')
    parser.add_argument('--auto-light', action='store_true', help='Allocate AE50 brightness to exposure and light')
    parser.add_argument('--light-min', type=float, help='Auto-light floor; default 0.1 commanded')
    parser.add_argument('--preferred-exposure-ms', type=float, help='Soft exposure preference; default 8 ms')
    parser.add_argument('--light-rate-hz', type=float, help='Maximum light-update frequency; default 3 Hz')
    parser.add_argument('--light-max-step', type=float, help='Maximum commanded light change per update; default 0.1')
    parser.add_argument('--local-root', type=Path, default=local_root_default(),
                        help='Local output root; or set VSLAM_LOCAL_ROOT / .vslamlab-storage')
    parser.add_argument('--illuminet', type=Path, help='Optional development checkout override')
    parser.add_argument('--illuminet-python', type=Path, help='Python for --illuminet override')
    parser.add_argument('--artifacts', type=Path, default=DEFAULT_ARTIFACTS)
    parser.add_argument('--slam', default='orbslam3')
    parser.add_argument('--control-plot', action='store_true',
                        help='Show live commanded light and exposure ms during demo')
    parser.add_argument('--ae-plot', action='store_true', help='Alias for --control-plot in demo')
    args = parser.parse_args()
    nh_options=(args.nighthawk_config,args.nighthawk_python,args.nighthawk_r2d2_root,args.nighthawk_checkpoint)
    if not args.nighthawk and (any(v is not None for v in nh_options) or args.nighthawk_device!='auto'):
        parser.error('NightHawk options require --nighthawk')
    if args.nighthawk and (args.action not in ('prepare','run','demo') or args.ae or args.auto_light or args.light is not None or args.schedule_yaml is not None):
        parser.error('--nighthawk is exclusive with schedule/AE and applies to prepare/run/demo')
    nh_policy=None
    if args.nighthawk:
        try:
            fields=yaml.safe_load(args.nighthawk_config.read_text()) if args.nighthawk_config else {}
            if not isinstance(fields,dict):raise ValueError('NightHawk config must be a mapping')
            nh_policy=NightHawkPolicy(**fields)
            nh_root=(args.nighthawk_r2d2_root or Path(os.environ.get('R2D2_ROOT',str(REPO.parent/'r2d2')))).resolve(strict=True)
            nh_checkpoint=(args.nighthawk_checkpoint or nh_root/'models/faster2d2_WASF_N16.pt').resolve(strict=True)
            nh_python=args.nighthawk_python or REPO/'.pixi/envs/clid-nighthawk/bin/python'
            if not nh_python.is_file():raise ValueError('Install scorer first: pixi install -e clid-nighthawk')
        except (OSError,TypeError,ValueError) as error:parser.error(str(error))
    if args.blur_diagnostics and args.blur_manifest is None:parser.error('--blur-diagnostics requires --blur-manifest')
    if args.blur_manifest is not None and args.action not in ('prepare','run','demo'):
        parser.error('--blur-manifest applies to prepare/run/demo only')
    if (args.control_plot or args.ae_plot) and args.action != 'demo':
        parser.error('--control-plot/--ae-plot requires demo')
    if args.action == 'prepare-coefficients' and args.schedule_yaml is not None:
        parser.error('--schedule-yaml is not used by prepare-coefficients')
    options = (args.light_min, args.preferred_exposure_ms, args.light_rate_hz, args.light_max_step)
    if args.action in ('check', 'status', 'prepare-coefficients') and (
        args.ae or args.light is not None or args.auto_light or any(v is not None for v in options)
    ):
        parser.error('AE/light controls are only used by prepare/run/demo')
    if args.ae and args.schedule_yaml is not None:
        parser.error('--ae and --schedule-yaml are mutually exclusive')
    if args.auto_light and (not args.ae or args.light is not None):
        parser.error('--auto-light requires --ae and cannot use fixed --light')
    if not args.auto_light and any(v is not None for v in options):
        parser.error('auto-light settings require --auto-light')
    if not args.auto_light and args.ae != (args.light is not None):
        parser.error('--ae requires --light, and --light requires --ae')
    if args.light is not None and (not math.isfinite(args.light) or not 0 <= args.light <= 1):
        parser.error('--light must be a finite fraction in [0, 1]')
    try:
        auto_policy = AutoLightPolicy(
            light_min=0.1 if args.light_min is None else args.light_min,
            preferred_ms=8.0 if args.preferred_exposure_ms is None else args.preferred_exposure_ms,
            rate_hz=3.0 if args.light_rate_hz is None else args.light_rate_hz,
            max_step=0.1 if args.light_max_step is None else args.light_max_step,
        ) if args.auto_light else None
    except ValueError as error:
        parser.error(str(error))
    if args.local_root is None:
        parser.error('choose --local-root on a local disk, or set VSLAM_LOCAL_ROOT')
    if args.nighthawk:
        from Utilities.clid_slam_guard import ensure_supervised
        ensure_supervised([sys.executable,str(Path(__file__).resolve()),*sys.argv[1:]])
    if (args.illuminet is None) != (args.illuminet_python is None):
        parser.error('--illuminet and --illuminet-python must be used together')
    source = args.source.expanduser().resolve()
    bag = source_bag(source)
    output = local_destination(args.local_root, source)
    identity = source_identity(source, bag)
    key = object_fingerprint(identity)[:12]
    work = local_destination(output / f'{source.name}_{key}', source)
    base = local_destination(work / 'base' / source.name, source)
    coefficients = local_destination(work / 'coefficients', source)
    review = local_destination(work / 'review', source)
    artifacts = args.artifacts.expanduser().resolve()
    manifest_path = artifacts / 'manifest.json'
    if sha256_file(manifest_path) != RELEASE_MANIFEST_SHA256:
        raise ValueError(f'Release manifest checksum mismatch: {manifest_path}')
    release = json.loads(manifest_path.read_text())
    for name, digest in release['sha256'].items():
        if sha256_file(artifacts / name) != digest:
            raise ValueError(f'Release artifact checksum mismatch: {name}')
    frames = validate_coefficients(coefficients, release, identity, sha256_file(manifest_path))
    coefficients_hash = sha256_file(coefficients / 'stereo-manifest.json') if frames else None
    base_stamps = validate_base(base, identity, coefficients_hash) if frames else None
    state = {'source': str(source), 'bag': str(bag), 'work': str(work),
             'coefficients_path': str(coefficients),
             'raw_index': 'ready' if base_stamps else ('partial/stale' if base.exists() else 'missing'),
             'coefficients': 'ready' if frames else ('partial/stale' if coefficients.exists() else 'missing'),
             'exact_pairs': len(set(base_stamps or []) & set(frames['left']) & set(frames['right'])) if frames else 0}
    print(json.dumps(state, indent=2), flush=True)
    if args.action in ('check', 'status'):
        return
    schedule = None
    if args.action != 'prepare-coefficients':
        if not args.ae and not args.nighthawk:
            if args.schedule_yaml is None:
                parser.error('--schedule-yaml or --ae --light is required for prepare/run/demo')
            schedule = args.schedule_yaml.expanduser().resolve()
            if not schedule.is_file():
                raise FileNotFoundError(schedule)
    work.mkdir(parents=True, exist_ok=True)
    if frames is None:
        if coefficients.exists() or review.exists():
            raise RuntimeError(f'Inference is partial/stale; preserved for inspection: {coefficients}, {review}')
        check_inference_space(bag, work)
        print('Stereo inference: starting with camera-specific RAW and calibrations', flush=True)
        command, cwd, inference_env = inference_command(
            artifacts, source, coefficients, review, args.illuminet, args.illuminet_python)
        subprocess.run(command, cwd=cwd, env=inference_env, check=True)
        frames = validate_coefficients(coefficients, release, identity, sha256_file(manifest_path))
        if frames is None:
            raise RuntimeError(f'Inference output failed validation: {coefficients}')
        coefficients_hash = sha256_file(coefficients / 'stereo-manifest.json')
    else:
        print(f'Stereo inference: SKIP (verified) {len(frames["left"])} left, {len(frames["right"])} right', flush=True)
    if args.action == 'prepare-coefficients':
        print(f'Coefficients ready: {len(frames["left"])} left, {len(frames["right"])} right -> {coefficients}', flush=True)
        return
    if base_stamps is None:
        if base.exists():
            raise RuntimeError(f'RAW/odometry index is partial/stale; inspect before replacing: {base}')
        print('RAW/odometry indexing: starting from verified inference timestamps (no preview images)', flush=True)
        index_source(bag, base, identity, frames, coefficients_hash)
        base_stamps = validate_base(base, identity, coefficients_hash)
        if base_stamps is None:
            raise RuntimeError('RAW/odometry index did not validate')
    else:
        print(f'RAW/odometry index: SKIP (verified) {len(base_stamps)} pairs', flush=True)
    if args.nighthawk:
        with NightHawkWorker(nh_python,nh_root,nh_checkpoint,nh_policy,args.nighthawk_device) as worker:
            prepared=prepare_variant(base,bag,coefficients,frames,artifacts,release,None,work,
                                     blur_manifest=args.blur_manifest,blur_diagnostics=args.blur_diagnostics,nighthawk=worker)
    else:
        prepared = prepare_variant(base, bag, coefficients, frames, artifacts, release, schedule, work,
                                   ae_light=args.light, auto_policy=auto_policy,
                                   **({'blur_manifest':args.blur_manifest,'blur_diagnostics':args.blur_diagnostics}
                                      if args.blur_manifest is not None else {}))
    print(f'Prepared {len(rgb_pairs(prepared / "rgb.csv"))} exact stereo pairs', flush=True)
    if args.oracle_pixel_receipt is not None:
        verified = verify_selected_pixels(prepared, args.oracle_pixel_receipt)
        print(f'Oracle pixel equality: {verified["verified_frames"]} frames verified', flush=True)
    if args.action in ('run', 'demo'):
        run_slam(prepared, args.slam, headless=args.action == 'run', output=work,
                 control_plot=args.control_plot or args.ae_plot)


if __name__ == '__main__':
    main()
