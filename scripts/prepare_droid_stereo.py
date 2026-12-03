"""Patch the packaged DROID stereo launcher for fisheye data and clean exit."""

from pathlib import Path
import sysconfig


launcher = Path(sysconfig.get_paths()["purelib"]) / "vslamlab_droidslam_stereo.py"
source = launcher.read_text()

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

if old_rectify in source and old_exit in source:
    source = source.replace(old_rectify, new_rectify, 1).replace(old_exit, "    return", 1)
    launcher.write_text(source)
elif new_rectify in source and old_exit not in source:
    pass
else:
    raise RuntimeError(f"Unrecognized DROID stereo launcher: {launcher}")

print(f"DROID stereo launcher ready: {launcher}")
