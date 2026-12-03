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
from Utilities.clid_motion_blur import RawWarpPlan, SITES, WINDOWS, exposure_mix, continuous_signal
from Utilities.clid_flow import FlowBundle
LOADED_SHA256=sha256(Path(__file__).read_bytes()).hexdigest()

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

def linear_bayer(values: dict[str, np.ndarray], calibration: dict[str, Any], light: float,
                 ev: float = 0.0) -> np.ndarray:
    """Unclipped linear CFA signal; EV scales exposure once, before sensor response.

    This is the existing radiometric expression, exposed for pre-response temporal
    integration. Plane order is R/G1/G2/B; this is not a gamma-encoded image.
    """
    response = calibration['power_response']
    q = np.float32(np.interp(light, response['commanded'], response['effective']))
    a, f, c1, c2 = (values[key].astype(np.float32) for key in KEYS)
    return (a + q * f + q * (1 - q) * c1 + q * (1 - q) * (2 * q - 1) * c2) * np.float32(2.0 ** ev)


def bayer_from_linear(linear: np.ndarray, calibration: dict[str, Any],
                      maximum: int = 65535) -> np.ndarray:
    """Apply the existing response/quantization to an already integrated CFA signal."""
    site = np.clip(linear, 0, 1)
    alpha = np.asarray([calibration['response']['bayer_alpha'][key] for key in ('R', 'G1', 'G2', 'B')], np.float32)
    site = np.power(site, alpha[:, None, None])
    mosaic = np.empty((site.shape[1] * 2, site.shape[2] * 2), np.float32)
    mosaic[0::2, 0::2], mosaic[0::2, 1::2] = site[0], site[1]
    mosaic[1::2, 0::2], mosaic[1::2, 1::2] = site[2], site[3]
    return np.round(mosaic * maximum).astype(np.uint16)

def synthetic_bayer(values: dict[str, np.ndarray], calibration: dict[str, Any], light: float,
                    ev: float, maximum: int = 65535) -> np.ndarray:
    """Calibrated, unrectified Bayer response; AE meters this before display gamma."""
    return bayer_from_linear(linear_bayer(values, calibration, light, ev), calibration, maximum)


def display_bayer(bayer: np.ndarray) -> np.ndarray:
    """Existing uint16 CFA demosaic/display stage, returning native uint8 BGR."""
    # In OpenCV's Bayer aliases, RG2RGB yields BGR bytes for our R-at-(0,0)
    # mosaic. Verify with the red-site regression test before changing this.
    bgr = cv2.cvtColor(bayer, cv2.COLOR_BAYER_RG2RGB).astype(np.float32) / 65535.0
    return np.round(np.power(np.clip(bgr, 0, 1), 1 / 2.2) * 255).astype(np.uint8)


def render(values: dict[str, np.ndarray], calibration: dict[str, Any], light: float, ev: float) -> np.ndarray:
    return display_bayer(synthetic_bayer(values, calibration, light, ev))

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


class CaptureRenderer:
    """One frame's Bayer and rectified output, shared by AE, oracle and export.

    A supplied velocity enables the reviewed incremental blur model. Physical
    exposure brightness is the default; normalization is an explicit viewer-only
    choice. Cached anchors belong to this frame and light only, never another
    frame or a weight-dependent oracle cache.
    """
    def __init__(self, values, calibration, maps, *, velocity=None, geometry=None):
        self.values=values;self.calibration=calibration;self.maps=maps
        self.velocity=velocity;self.plan=None;self._light=None;self._anchors=None;self._masks=None
        if velocity is not None:
            if float(calibration['reference']['exposure_us'])!=4000:
                raise ValueError('Flow blur requires a 4000us reference exposure')
            if geometry is None:raise ValueError('Blur requires calibrated raw/rectified geometry')
            self.plan=RawWarpPlan(velocity,*geometry,windows=WINDOWS)

    def anchors(self,light):
        if not np.isfinite(light) or not 0<=light<=1:raise ValueError('Invalid commanded light')
        if self._light!=light or self._anchors is None:
            signal=linear_bayer(self.values,self.calibration,light,0.)
            self._anchors={4:signal};self._masks={4:np.zeros_like(signal,dtype=bool)}
            if self.plan is not None:
                for ms in (8,12,16):
                    self._anchors[ms],self._masks[ms]=self.plan.integrate(signal,math.log2(ms/4))
            self._light=light
        return self._anchors,self._masks

    def linear(self,light,ev,*,normalize=False):
        if not np.isfinite(ev) or not -2<=ev<=2:raise ValueError('Exposure EV outside [-2,2]')
        if self.plan is None or ev<=0:
            return linear_bayer(self.values,self.calibration,light,0. if normalize else ev)
        anchors,_=self.anchors(light);t=4*2**float(ev)
        result=continuous_signal(anchors,t)
        return result/np.float32(t/4) if normalize else result

    def bayer(self,light,ev,maximum=65535):
        return bayer_from_linear(self.linear(light,ev),self.calibration,maximum)

    def image(self,light,ev,*,normalize=False):
        return self.image_from_linear(self.linear(light,ev,normalize=normalize))

    def image_from_linear(self,linear):
        return render_linear_rectified(linear,self.calibration,self.maps)

    def diagnostics(self,light,ev):
        """Lossless physical-output diagnostics, not a physical blur measurement.

        Grid maps are640x400; velocity and smear units are native1280x800 px/s
        and px. Actual image difference and rectified fallback are native size.
        Requested added RMS describes the ideal local kernel; masks explicitly
        identify where the applied warp falls back to brightness-only signal.
        """
        if self.plan is None:raise ValueError('Diagnostics require flow blur')
        t=4*2**float(ev);a,b,w=exposure_mix(t);_,masks=self.anchors(light)
        fallback=np.logical_or(masks[a],masks[b]) if t>4 else masks[4]
        mosaic=np.zeros((800,1280),np.uint8)
        for color,(sx,sy) in enumerate(SITES):mosaic[sy::2,sx::2]=fallback[color]
        affected=cv2.remap(cv2.dilate(mosaic,np.ones((5,5),np.uint8)),*self.maps,
                           interpolation=cv2.INTER_LINEAR)>0
        velocity=np.asarray(self.velocity,np.float32)*2
        speed=np.linalg.norm(velocity,axis=-1)
        # Actual source-sample displacement moments, after each CFA anchor's
        # fallback decision. Raw-pixel units are intentionally distinct from
        # rectified native-pixel prediction units.
        mean_x=np.zeros_like(fallback,dtype=np.float32);mean_y=np.zeros_like(mean_x);moment2=np.zeros_like(mean_x)
        yy,xx=np.indices(self.plan.shape,dtype=np.float32)
        if t>4:
            for ms,weight in ((a,1-w),(b,w)):
                if ms==4 or weight==0:continue
                offsets=WINDOWS[math.log2(ms/4)]
                for color in range(4):
                    valid=~masks[ms][color]
                    for dt in offsets:
                        mx,my=self.plan.maps[color,dt]
                        dx=np.where(valid,(mx-xx)*2,0);dy=np.where(valid,(my-yy)*2,0)
                        fraction=np.float32(weight/len(offsets))
                        mean_x[color]+=fraction*dx;mean_y[color]+=fraction*dy
                        moment2[color]+=fraction*(dx*dx+dy*dy)
        applied_rms=np.sqrt(np.maximum(0,moment2-mean_x*mean_x-mean_y*mean_y))
        actual=self.image(light,ev)
        ordinary=render_rectified(self.values,self.calibration,light,ev,self.maps)
        return {'velocity_native_px_s':velocity,'speed_native_px_s':speed,
          'predicted_total_smear_native_px':speed*np.float32(t/1000),
          'requested_added_rms_native_px':speed*np.float32(math.sqrt(max(0,t*t-16)/12)/1000),
          'applied_warp_rms_raw_px':applied_rms,
          'raw_fallback_mask':fallback,'rectified_affected_mask':affected,
          'applied_absdiff_bgr_dn':cv2.absdiff(actual,ordinary),
          'rendered_bgr_sha256':np.array(sha256(np.ascontiguousarray(actual).tobytes()).hexdigest()),
          'brightness_only_bgr_sha256':np.array(sha256(np.ascontiguousarray(ordinary).tobytes()).hexdigest()),
          'cfa_order':np.array(['R','G1','G2','B']),
          'exposure_ms':np.float64(t),'anchor_ms':np.array([a,b],np.int16),
          'anchor_weights':np.array([1-w,w],np.float64),'light':np.float64(light),
          'grid_size':np.array([640,400]),'native_size':np.array([1280,800]),
          'grid_to_native_scale_xy':np.array([2.,2.]),
          'pixel_center_mapping':np.array('(grid_xy+0.5)*2-0.5'),
          'units':np.array('velocity/speed: rectified native px/s; predicted smear/requested RMS: rectified native px; applied_warp_rms: raw CFA px; absdiff: uint8 DN'),
          'caveat':np.array('Flow-predicted total smear; requested extra RMS is an ideal-kernel summary, not measured blur; see fallback masks.')}


def blur_geometry(bag,maps,side):
    """CameraInfo scaled to native1280x800, using the same rectification maps."""
    infos=read_camera_info(bag,INFO_TOPICS)
    k,d,r,p,size=camera_values(infos[INFO_TOPICS[SIDES.index(side)]])
    sx,sy=1280/size[0],800/size[1]
    if not math.isclose(sx,sy):raise ValueError('Camera aspect ratio mismatch')
    k[:2]*=sx;p[:2]*=sx
    return k,d,r,p[:,:3],cv2.convertMaps(*maps,cv2.CV_32FC1)


def render_linear_rectified(linear,calibration,maps):
    """Single post-integration path for physical captures and diagnostic viewers."""
    return cv2.remap(display_bayer(bayer_from_linear(linear,calibration)),*maps,
                     interpolation=cv2.INTER_LINEAR)


def save_blur_diagnostics(destination,capture,light,ev,*,timestamp_ns,side):
    """Save quantitative arrays and fixed-scale PNG previews for selected frames."""
    destination=Path(destination);destination.mkdir(parents=True,exist_ok=True)
    arrays=capture.diagnostics(light,ev)
    arrays.update(timestamp_ns=np.int64(timestamp_ns),camera=np.array(side),
                  renderer_implementation=np.array(json.dumps(implementation_identity(),sort_keys=True)))
    target=destination/f'{timestamp_ns}.npz';temporary=target.with_suffix('.tmp')
    with temporary.open('wb') as stream:np.savez_compressed(stream,**arrays)
    temporary.replace(target)
    previews={}
    for name,field,maximum in (
        ('speed','speed_native_px_s',1000.),('smear','predicted_total_smear_native_px',16.)):
        values=arrays[field];valid=np.isfinite(values)
        intensity=np.round(np.clip(np.nan_to_num(values,nan=0.)/maximum,0,1)*255).astype(np.uint8)
        heat=cv2.applyColorMap(intensity,cv2.COLORMAP_TURBO);heat[~valid]=0
        path=destination/f'{timestamp_ns}-{name}.png'
        if not cv2.imwrite(str(path),heat):raise OSError(path)
        previews[name]={'path':path.name,'display_max':maximum,'sha256':sha256_file(path)}
    difference=arrays['applied_absdiff_bgr_dn'].mean(axis=-1)
    heat=cv2.applyColorMap(np.round(np.clip(difference/32,0,1)*255).astype(np.uint8),cv2.COLORMAP_TURBO)
    path=destination/f'{timestamp_ns}-applied-difference.png'
    if not cv2.imwrite(str(path),heat):raise OSError(path)
    previews['applied_difference']={'path':path.name,'display_max':32,'units':'mean absolute DN','sha256':sha256_file(path)}
    return {'npz':target.name,'sha256':sha256_file(target),'previews':previews,
            'raw_fallback_fraction':float(arrays['raw_fallback_mask'].mean()),
            'rectified_affected_fraction':float(arrays['rectified_affected_mask'].mean())}


def implementation_identity():
    if LOADED_SHA256!=sha256_file(__file__):raise ValueError('Shared renderer source changed after import; restart Python')
    from Utilities import clid_motion_blur,clid_flow
    for module in (clid_motion_blur,clid_flow):
        if module.LOADED_SHA256!=sha256_file(module.__file__):
            raise ValueError('Shared blur source changed after import; restart Python')
    return {'version':RENDERER_VERSION,'source_sha256':sha256_file(__file__),
            'camera_info_sha256':sha256_file(Path(__file__).with_name('extract_lightning_mcap.py')),
            'motion_blur_sha256':sha256_file(Path(__file__).with_name('clid_motion_blur.py')),
            'flow_contract_sha256':sha256_file(Path(__file__).with_name('clid_flow.py'))}

def runtime_identity():
    return {'opencv':cv2.__version__,'numpy':np.__version__,
            'opencv_build_sha256':sha256(cv2.getBuildInformation().encode()).hexdigest()}


def verify_selected_pixels(prepared, receipt_path):
    """Fail before SLAM unless every selected left PNG matches oracle pixels."""
    receipt=json.loads(Path(receipt_path).read_text())
    if receipt['implementation']!=implementation_identity():
        raise ValueError('Oracle/VSLAM shared renderer implementation differs')
    marker=Path(prepared)/'relight.json';by_stamp=None
    if marker.is_file():
        rendered=json.loads(marker.read_text())
        if rendered.get('renderer_implementation')!=receipt['implementation']:
            raise ValueError('Prepared variant renderer differs from oracle')
        if rendered.get('blur')!=receipt.get('identity',{}).get('blur'):
            raise ValueError('Oracle/VSLAM blur inputs/settings differ')
        path=Path(rendered['coefficients'])/'left/manifest.json'
        by_stamp={row['header_stamp_ns']:row['index'] for row in json.loads(path.read_text())['frames']}
    with (Path(prepared)/'rgb.csv').open() as stream:
        rows=list(csv.DictReader(stream))
    expected=receipt['selected_left']
    if len(rows)!=len(expected):raise ValueError('Oracle/VSLAM selected frame counts differ')
    for index,(row,item) in enumerate(zip(rows,expected)):
        path=Path(prepared)/row['path_rgb_0']
        expected_id=index if by_stamp is None else by_stamp.get(item['timestamp_ns'])
        if int(Path(row['path_rgb_0']).stem)!=item['timestamp_ns'] or item['frame_id']!=expected_id:
            raise ValueError(f'Oracle/VSLAM selected frame ordering differs: {index}')
        image=cv2.imread(str(path),cv2.IMREAD_COLOR)
        if image is None or list(image.shape)!=[800,1280,3]:raise ValueError(f'Invalid native image: {path}')
        if sha256(np.ascontiguousarray(image).tobytes()).hexdigest()!=item['bgr_sha256']:
            raise ValueError(f'Oracle/VSLAM selected pixels differ: {path}')
    return {'verified_frames':len(rows),'implementation':receipt['implementation']}
