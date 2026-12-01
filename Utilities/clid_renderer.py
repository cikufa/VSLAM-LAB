"""Canonical CLID stereo image renderer, shared by VSLAM and Lightning.

The numerical operations were extracted unchanged from clid_stereo_pipeline.
No inference, AE controller, SLAM backend or optional GP dependencies here.
Native output: rectified1280x800 uint8 BGR. Reference exposure and response are
provided by the coefficient export calibration; EV is physical stops.
"""
from __future__ import annotations
import csv
import json
import math
from hashlib import sha256
from pathlib import Path
from typing import Any
import cv2
import numpy as np
from Utilities.extract_lightning_mcap import read_camera_info,camera_values

SIDES=('left','right')
KEYS=('A','F','C1','C2')
INFO_TOPICS=('/cam_sync/cam0/camera_info','/cam_sync/cam1/camera_info')
RENDERER_VERSION='native_clid_stereo_v1'

def sha256_file(path):return sha256(Path(path).read_bytes()).hexdigest()

def read_component(path: Path, expected_hash: str) -> dict[str, np.ndarray]:
    if sha256_file(path) != expected_hash:
        raise ValueError(f'Component checksum mismatch: {path}')
    with np.load(path, allow_pickle=False) as archive:
        if not set(KEYS).issubset(archive.files):
            raise ValueError(f'Missing coefficient arrays: {path}')
        values = {key: archive[key] for key in KEYS}
    if any(value.dtype != np.float32 or value.shape != (4, 400, 640) or not np.isfinite(value).all() for value in values.values()):
        raise ValueError(f'Invalid float32 coefficients: {path}')
    quantized = {key: value.astype(np.float16) for key, value in values.items()}
    if any(not np.isfinite(value).all() for value in quantized.values()):
        raise ValueError(f'Coefficient cannot be represented as finite float16: {path}')
    return quantized

def synthetic_bayer(values: dict[str, np.ndarray], calibration: dict[str, Any], light: float,
                    ev: float, maximum: int = 65535) -> np.ndarray:
    """Calibrated, unrectified Bayer response; AE meters this before display gamma."""
    response = calibration['power_response']
    q = np.float32(np.interp(light, response['commanded'], response['effective']))
    a, f, c1, c2 = (values[key].astype(np.float32) for key in KEYS)
    linear = (a + q * f + q * (1 - q) * c1 + q * (1 - q) * (2 * q - 1) * c2) * np.float32(2.0 ** ev)
    site = np.clip(linear, 0, 1)
    alpha = np.asarray([calibration['response']['bayer_alpha'][key] for key in ('R', 'G1', 'G2', 'B')], np.float32)
    site = np.power(site, alpha[:, None, None])
    mosaic = np.empty((site.shape[1] * 2, site.shape[2] * 2), np.float32)
    mosaic[0::2, 0::2], mosaic[0::2, 1::2] = site[0], site[1]
    mosaic[1::2, 0::2], mosaic[1::2, 1::2] = site[2], site[3]
    return np.round(mosaic * maximum).astype(np.uint16)

def render(values: dict[str, np.ndarray], calibration: dict[str, Any], light: float, ev: float) -> np.ndarray:
    bayer = synthetic_bayer(values, calibration, light, ev)
    # In OpenCV's Bayer aliases, RG2RGB yields BGR bytes for our R-at-(0,0)
    # mosaic. Verify with the red-site regression test before changing this.
    bgr = cv2.cvtColor(bayer, cv2.COLOR_BAYER_RG2RGB).astype(np.float32) / 65535.0
    return np.round(np.power(np.clip(bgr, 0, 1), 1 / 2.2) * 255).astype(np.uint8)

def stereo_maps(bag: Path, size: tuple[int, int]) -> tuple[dict[str, tuple[np.ndarray, np.ndarray]], np.ndarray, float]:
    info = read_camera_info(bag, INFO_TOPICS)
    maps = {}
    projections = []
    for side, topic in zip(SIDES, INFO_TOPICS):
        camera, distortion, rectification, projection, source_size = camera_values(info[topic])
        sx, sy = size[0] / source_size[0], size[1] / source_size[1]
        if not math.isclose(sx, sy, abs_tol=1e-9):
            raise ValueError(f'CLID output aspect ratio differs from {side} CameraInfo: {source_size} -> {size}')
        camera[:2, :] *= sx
        projection[:2, :] *= sx
        maps[side] = cv2.initUndistortRectifyMap(camera, distortion, rectification, projection[:, :3], size, cv2.CV_16SC2)
        projections.append(projection)
    if not np.allclose(projections[0][:, :3], projections[1][:, :3], rtol=0, atol=1e-6):
        raise ValueError('Stereo rectified projection matrices have different intrinsics')
    baseline = -float(projections[1][0, 3] - projections[0][0, 3]) / float(projections[0][0, 0])
    if not 0 < baseline < 5:
        raise ValueError(f'Implausible stereo baseline: {baseline} m')
    return maps, projections[0], baseline

def render_rectified(values, calibration, light, ev, maps):
    """Canonical native uint8 BGR, before any oracle-specific downsampling."""
    return cv2.remap(render(values,calibration,light,ev),*maps,interpolation=cv2.INTER_LINEAR)


def implementation_identity():
    return {'version':RENDERER_VERSION,'source_sha256':sha256_file(__file__),
            'camera_info_sha256':sha256_file(Path(__file__).with_name('extract_lightning_mcap.py'))}

def runtime_identity():
    return {'opencv':cv2.__version__,'numpy':np.__version__,
            'opencv_build_sha256':sha256(cv2.getBuildInformation().encode()).hexdigest()}


def verify_selected_pixels(prepared, receipt_path):
    """Fail before SLAM unless every selected left PNG matches oracle pixels."""
    receipt=json.loads(Path(receipt_path).read_text())
    if receipt['implementation']!=implementation_identity():
        raise ValueError('Oracle/VSLAM shared renderer implementation differs')
    with (Path(prepared)/'rgb.csv').open() as stream:
        rows=list(csv.DictReader(stream))
    expected=receipt['selected_left']
    if len(rows)!=len(expected):raise ValueError('Oracle/VSLAM selected frame counts differ')
    for index,(row,item) in enumerate(zip(rows,expected)):
        path=Path(prepared)/row['path_rgb_0']
        if int(Path(row['path_rgb_0']).stem)!=item['timestamp_ns'] or item['frame_id']!=index:
            raise ValueError(f'Oracle/VSLAM selected frame ordering differs: {index}')
        image=cv2.imread(str(path),cv2.IMREAD_COLOR)
        if image is None or list(image.shape)!=[800,1280,3]:raise ValueError(f'Invalid native image: {path}')
        if sha256(np.ascontiguousarray(image).tobytes()).hexdigest()!=item['bgr_sha256']:
            raise ValueError(f'Oracle/VSLAM selected pixels differ: {path}')
    return {'verified_frames':len(rows),'implementation':receipt['implementation']}
