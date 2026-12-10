"""Patch the packaged DROID stereo launcher for fisheye data and clean exit."""

from pathlib import Path
import sysconfig
from tempfile import NamedTemporaryFile


old_rectify = """    R_l, R_r, P_l, P_r, Q, _, _ = cv2.stereoRectify(
        K['l'], D['l'], K['r'], D['r'], (w0, h0), R_01_B.astype(np.float64), t_01_B.astype(np.float64),
            flags=cv2.CALIB_ZERO_DISPARITY, alpha=0, newImageSize=(w, h)
    )
    map_l = cv2.initUndistortRectifyMap(K['l'], D['l'], R_l, P_l[:3,:3], (w, h), cv2.CV_32F)
    map_r = cv2.initUndistortRectifyMap(K['r'], D['r'], R_r, P_r[:3,:3], (w, h), cv2.CV_32F)
"""
new_rectify = """    if cam_l.get('distortion_type') == cam_r.get('distortion_type') == 'equid4':
        R_l, R_r, P_l, P_r, Q = cv2.fisheye.stereoRectify(
            K['l'].astype(np.float64), D['l'].astype(np.float64),
            K['r'].astype(np.float64), D['r'].astype(np.float64),
            (w0, h0), R_01_B.astype(np.float64), t_01_B.astype(np.float64),
            flags=cv2.CALIB_ZERO_DISPARITY, newImageSize=(w, h), balance=0,
        )
        map_l = cv2.fisheye.initUndistortRectifyMap(K['l'], D['l'], R_l, P_l[:3, :3], (w, h), cv2.CV_32FC1)
        map_r = cv2.fisheye.initUndistortRectifyMap(K['r'], D['r'], R_r, P_r[:3, :3], (w, h), cv2.CV_32FC1)
    else:
        R_l, R_r, P_l, P_r, Q, _, _ = cv2.stereoRectify(
            K['l'], D['l'], K['r'], D['r'], (w0, h0), R_01_B.astype(np.float64), t_01_B.astype(np.float64),
            flags=cv2.CALIB_ZERO_DISPARITY, alpha=0, newImageSize=(w, h)
        )
        map_l = cv2.initUndistortRectifyMap(K['l'], D['l'], R_l, P_l[:3,:3], (w, h), cv2.CV_32F)
        map_r = cv2.initUndistortRectifyMap(K['r'], D['r'], R_r, P_r[:3,:3], (w, h), cv2.CV_32F)
"""
old_exit = "    time.sleep(10)\n    import signal\n    os.killpg(os.getpgrp(), signal.SIGTERM)"

METRIC_SCALE_HELPER = """
def stereo_metric_scale(calibration_yaml, camera_names):
    # DROID kernels fix stereo translation at 0.1 internal length units.
    # disparity=f*b/Z => Z_metric=(b_calibrated/0.1)*Z_internal.
    with open(calibration_yaml) as stream:
        cameras = yaml.safe_load(stream)['cameras']
    transforms = []
    for name in camera_names:
        matches = [cam for cam in cameras if cam['cam_name'] == name]
        if len(matches) != 1:
            raise ValueError('Expected one calibration for camera ' + name)
        transform = np.asarray(matches[0]['T_BS'], dtype=float).reshape(4, 4)
        if not np.isfinite(transform).all():
            raise ValueError('Nonfinite stereo transform')
        transforms.append(transform)
    baseline_m = float(np.linalg.norm(transforms[1][:3, 3]-transforms[0][:3, 3]))
    if not np.isfinite(baseline_m) or baseline_m <= 0:
        raise ValueError('Stereo baseline must be finite and positive')
    return baseline_m / 0.1

"""


def patch_source(source):
    if old_rectify in source and old_exit in source:
        source = source.replace(old_rectify, new_rectify, 1).replace(old_exit, "    return", 1)
    elif new_rectify not in source or old_exit in source:
        raise RuntimeError('Unrecognized DROID stereo launcher')
    if 'def stereo_metric_scale(' not in source:
        source = source.replace('def main():', METRIC_SCALE_HELPER + 'def main():', 1)
        old = '    args.stereo = True'
        new = """    metric_scale = stereo_metric_scale(args.calibration_yaml, S.get('cam_stereo', ['rgb_0', 'rgb_1']))
    import json
    scale_record = dict(internal_stereo_baseline=0.1, calibrated_baseline_m=0.1*metric_scale,
                        translation_scale_to_metres=metric_scale, source='camera extrinsics; no trajectory fitting')
    (args.exp_folder / (args.exp_it.zfill(5) + '_stereo_scale.json')).write_text(json.dumps(scale_record, indent=2))
    print('DROID stereo metric scale:', scale_record)
    args.stereo = True"""
        if source.count(old) != 1:
            raise RuntimeError('Unrecognized stereo initialization')
        source = source.replace(old, new, 1)
        old = 'writer.writerow([ts, tx, ty, tz, qx, qy, qz, qw])'
        new = 'writer.writerow([ts, tx*metric_scale, ty*metric_scale, tz*metric_scale, qx, qy, qz, qw])'
        if source.count(old) != 1:
            raise RuntimeError('Unrecognized trajectory writer')
        source = source.replace(old, new, 1)
    elif 'tx*metric_scale' not in source:
        raise RuntimeError('Incomplete stereo metric-scale patch')
    return source


if __name__ == '__main__':
    launcher = Path(sysconfig.get_paths()["purelib"]) / "vslamlab_droidslam_stereo.py"
    original = launcher.read_text()
    updated = patch_source(original)
    compile(updated, str(launcher), 'exec')
    if updated != original:
        # Pixi can hard-link package files across environments. Replace only the
        # launcher in this prefix and preserve the packaged file permissions.
        with NamedTemporaryFile(mode="w", dir=launcher.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(updated)
        try:
            temporary.chmod(launcher.stat().st_mode)
            temporary.replace(launcher)
        finally:
            temporary.unlink(missing_ok=True)
    print(f"DROID stereo launcher ready: {launcher}")
