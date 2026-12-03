"""Shared CLID CFA motion integration; no Lightning imports or inference.

The reviewed 4ms-window model and continuous interpolation live only here.
Velocities are rectified640x400 pixels/second; raw CFA coordinates are calibrated.
"""
import math
import cv2
import numpy as np
from pathlib import Path
from hashlib import sha256
LOADED_SHA256=sha256(Path(__file__).read_bytes()).hexdigest()

SITES=((0,0),(1,0),(0,1),(1,1))
OFFSETS={1:(-.002,.002),2:(-.006,-.002,.002,.006)}
WINDOWS={**OFFSETS,math.log2(3):(-.004,0.,.004)}

def exposure_mix(exposure_ms):
    """Return neighboring ms anchors and variance-matching weight, without snapping.

    For a uniform shutter, temporal variance is T²/12. Interpolating normalized
    centered anchor signals with w=(T²-A²)/(B²-A²) matches that variance, but not
    the entire shutter shape. A true non-anchor exposure cannot be recovered
    exactly from a single already-integrated 4ms source.
    """
    t = float(exposure_ms)
    if not math.isfinite(t) or not 1 <= t <= 16:
        raise ValueError('Exposure must be finite and within 1..16 ms')
    if t <= 4:
        return 4, 4, 0.
    if t % 4 == 0:
        return int(t), int(t), 0.
    a = int(t // 4) * 4
    b = a + 4
    return a, b, (t*t-a*a)/(b*b-a*a)


def continuous_signal(anchors, exposure_ms):
    """Integrated linear CFA signal; exposure/brightness is applied exactly once.

    H(T)=T*((1-w)*H(A)/A+w*H(B)/B). Exact anchors bypass interpolation so the
    previous 8/16ms summation order and resulting pixels remain unchanged.
    Below 4ms only brightness changes; the inherited spatial blur remains.
    """
    t = float(exposure_ms)
    a, b, w = exposure_mix(t)
    if t <= 4:
        return anchors[4] * np.float32(t/4)
    if a == b:
        return anchors[a]
    return np.float32(t) * (np.float32(1-w)*(anchors[a]/np.float32(a))
                            + np.float32(w)*(anchors[b]/np.float32(b)))


class RawWarpPlan:
    """Map rectified image motion to same-color raw samples, preserving CFA phase.

    Rectified velocity is processing-grid px/s, at half full-image resolution.
    Zero velocity is an exact identity: use displacement of inverse rectification
    rather than its absolute round-trip location, avoiding calibration-map noise.
    All source-map arrays are independent of lighting and reused across states.
    """
    def __init__(self,velocity,k,distortion,rotation,projection,inverse_maps,windows=None):
        h,w=velocity.shape[:2];self.shape=(h,w);self.maps={};self.valid={}
        self.windows=OFFSETS if windows is None else windows
        yy,xx=np.indices((h,w),dtype=np.float32)
        full_h,full_w=h*2,w*2
        if velocity.shape!=(h,w,2):raise ValueError('expected HWC2 velocity')
        imx,imy=inverse_maps
        if imx.shape!=(full_h,full_w) or imy.shape!=imx.shape:raise ValueError('rectification/flow shapes differ')
        def sample(image,x,y):
            return cv2.remap(image,x.astype(np.float32),y.astype(np.float32),cv2.INTER_LINEAR,
                             borderMode=cv2.BORDER_REPLICATE)
        def inside(x,y,width,height):return np.isfinite(x)&np.isfinite(y)&(x>=0)&(x<=width-1)&(y>=0)&(y<=height-1)
        for color,(sx,sy) in enumerate(SITES):
            raw_x=xx*2+sx;raw_y=yy*2+sy
            coords=np.stack((raw_x,raw_y),axis=-1).reshape(-1,1,2)
            rect=cv2.undistortPoints(coords,k,distortion,R=rotation,P=projection).reshape(h,w,2)
            rx,ry=rect[...,0],rect[...,1]
            vx=sample(velocity[...,0],(rx+.5)/2-.5,(ry+.5)/2-.5)*2
            vy=sample(velocity[...,1],(rx+.5)/2-.5,(ry+.5)/2-.5)*2
            origin_x=sample(imx,rx,ry);origin_y=sample(imy,rx,ry)
            base=inside(rx,ry,full_w,full_h)&np.isfinite(vx)&np.isfinite(vy)
            for dt in set(sum((list(v) for v in self.windows.values()),[])):
                qx=rx-vx*dt;qy=ry-vy*dt
                tx=(raw_x+sample(imx,qx,qy)-origin_x-sx)/2
                ty=(raw_y+sample(imy,qx,qy)-origin_y-sy)/2
                valid=base&inside(qx,qy,full_w,full_h)&inside(tx,ty,w,h)
                self.maps[color,dt]=(np.nan_to_num(tx,nan=0.).astype(np.float32),np.nan_to_num(ty,nan=0.).astype(np.float32))
                self.valid[color,dt]=valid

    def integrate(self,linear,ev):
        """Sum reference windows; unknown sample => brightness-only fallback.

        Returned mask is per-CFA-site fallback, not calibrated confidence.
        No clipping/response/gamma here. Unsupported output is never black/hatch.
        """
        if ev not in self.windows or linear.shape!=(4,*self.shape):raise ValueError('invalid Bayer exposure/shape')
        result=np.empty_like(linear);fallback=np.empty_like(linear,dtype=bool)
        for color in range(4):
            samples=[cv2.remap(linear[color],*self.maps[color,dt],cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE) for dt in self.windows[ev]]
            valid=np.logical_and.reduce([self.valid[color,dt] for dt in self.windows[ev]])
            total=samples[0]+samples[1]
            if len(samples)==4:total=total+(samples[2]+samples[3])
            elif len(samples)==3:total=total+samples[2]
            elif len(samples)!=2:raise ValueError('expected 2, 3 or 4 reference windows')
            result[color]=np.where(valid,total,linear[color]*len(samples))
            fallback[color]=~valid
        return result,fallback
