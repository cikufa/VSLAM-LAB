"""Isolated R2D2 + original GP/EI engine; never renders CLID images or runs SLAM."""
from __future__ import annotations

import argparse
import ast
import base64
from contextlib import redirect_stdout
from dataclasses import asdict
import hashlib
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import signal
import sys
import traceback

import cv2
import numpy as np

REPO=Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:sys.path.insert(0,str(REPO))
from Utilities.clid_nighthawk import NightHawkPolicy


def runtime_package_versions():
    """Fingerprint scorer AND GP numerics; dependency upgrades invalidate reuse."""
    return {name:version(name) for name in (
        'torch','numpy','scipy','scikit-learn','scikit-optimize','joblib','threadpoolctl','Pillow')}


def utility_from_maps(repeatability,reliability):
    """Paper Eq1: mean(R)*mean(Q)^2, NOT mean(R*Q^2) or feature count."""
    r=np.mean(repeatability);q=np.mean(reliability)
    score=r*(q**2)
    values=[float(r),float(q),float(score)]
    if any(not math.isfinite(v) or not 0<=v<=1 for v in values):raise ValueError('Nonfinite/out-of-range R2D2 maps')
    return dict(zip(('repeatability_mean','reliability_mean','utility'),values))


class GP:
    """Incremental scheduling of gp_minimize defaults, with original stop callback.

    The RNG draw for constructing the GP matches gp_minimize, not Optimizer's
    different direct-string-estimator initialization. Parity tested on same seed.
    """
    def __init__(self,policy,episode):
        from sklearn.utils import check_random_state
        from skopt import Optimizer
        from skopt.callbacks import DeltaYStopper
        from skopt.space import Real
        from skopt.utils import cook_estimator,normalize_dimensions
        self.policy=policy
        rng=check_random_state(policy.seed+episode-1)
        space=normalize_dimensions([Real(1.,16.,name='exposure_time_ms'),Real(.1,1.,name='light_intensity')])
        estimator=cook_estimator('GP',space=space,random_state=rng.randint(0,np.iinfo(np.int32).max),noise='gaussian')
        self.optimizer=Optimizer(space.dimensions,base_estimator=estimator,
            n_initial_points=policy.initial_points,initial_point_generator='random',
            acq_func='EI',acq_optimizer='auto',random_state=rng,n_jobs=policy.jobs,
            acq_func_kwargs={'xi':.01,'kappa':1.96},
            acq_optimizer_kwargs={'n_points':10000,'n_restarts_optimizer':5,'n_jobs':policy.jobs})
        self.stopper=DeltaYStopper(policy.stopping_delta,policy.stopping_nbest)
        self.pending=None;self.done=False

    def ask(self):
        if self.done or self.pending is not None:raise ValueError('NightHawk ask without completing previous probe')
        self.pending=[float(x) for x in self.optimizer.ask()]
        return self.pending

    def tell(self,controls,utility):
        if self.pending!=controls:raise ValueError('NightHawk observation does not match proposed controls')
        if not math.isfinite(utility) or not 0<=utility<=1:raise ValueError('Invalid probe utility')
        result=self.optimizer.tell(controls,-utility);self.pending=None
        early=bool(self.stopper(result));budget=len(result.func_vals)>=self.policy.max_calls
        self.done=early or budget
        return {'calls':len(result.func_vals),'done':self.done,'best_utility':float(-result.fun),
                'best_controls':[float(x) for x in result.x],
                'stop_reason':'DELTA_Y' if early else 'MAX_CALLS' if budget else ''}


class Scorer:
    def __init__(self,root,checkpoint,policy,device):
        import torch
        self.torch=torch;self.root=root;self.checkpoint=checkpoint;self.policy=policy;self.net=None
        if device=='auto':device='cuda:0' if torch.cuda.is_available() else 'cpu'
        if device.startswith('cuda') and not torch.cuda.is_available():raise ValueError('Requested CUDA is unavailable')
        self.device=torch.device(device)
        torch.set_num_threads(1);torch.manual_seed(policy.seed)
        torch.backends.cudnn.benchmark=False;torch.backends.cudnn.deterministic=True
        self.identity={'checkpoint_sha256':hashlib.sha256(checkpoint.read_bytes()).hexdigest(),
            'r2d2_sources':{str(p.relative_to(root)):hashlib.sha256(p.read_bytes()).hexdigest()
                            for name in ('nets','tools') for p in sorted((root/name).glob('*.py'))},
            'worker_sources':{p.name:hashlib.sha256(p.read_bytes()).hexdigest()
                               for p in (Path(__file__),Path(__file__).with_name('clid_nighthawk.py'))},
            'packages':runtime_package_versions(),
            'opencv':cv2.__version__,'opencv_build_sha256':hashlib.sha256(cv2.getBuildInformation().encode()).hexdigest(),
            'device':str(self.device),'cuda':torch.version.cuda,
            'cudnn':torch.backends.cudnn.version(),'gpu':torch.cuda.get_device_name(self.device) if device.startswith('cuda') else None,
            'policy':policy.identity(),'preprocess':'BGR8->RGB8,INTER_AREA,RGB/255,ImageNet mean/std; float32'}

    def verify(self):
        if hashlib.sha256(self.checkpoint.read_bytes()).hexdigest()!=self.identity['checkpoint_sha256']:
            raise ValueError('NightHawk checkpoint changed during preparation')
        for name,value in self.identity['r2d2_sources'].items():
            if hashlib.sha256((self.root/name).read_bytes()).hexdigest()!=value:
                raise ValueError('R2D2 source changed during preparation')
        for name,value in self.identity['worker_sources'].items():
            if hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()!=value:
                raise ValueError('NightHawk worker/controller source changed during preparation')
        return True

    def load(self):
        if self.net is not None:return
        self.verify()
        import importlib
        torch=self.torch
        sys.path.insert(0,str(self.root))
        patchnet=importlib.import_module('nets.patchnet')
        # The user-provided checkpoint is hash-pinned in variant provenance.
        checkpoint=torch.load(self.checkpoint,map_location='cpu',weights_only=False)
        expression=ast.parse(checkpoint['net'],mode='eval').body
        if not isinstance(expression,ast.Call) or not isinstance(expression.func,ast.Name):
            raise ValueError('Unsupported R2D2 checkpoint architecture')
        factory=getattr(patchnet,expression.func.id)
        self.net=factory(*[ast.literal_eval(a) for a in expression.args],
                         **{kw.arg:ast.literal_eval(kw.value) for kw in expression.keywords})
        self.net.load_state_dict({k.replace('module.',''):v for k,v in checkpoint['state_dict'].items()})
        self.net=self.net.to(self.device).eval()

    def score(self,encoded):
        self.load();torch=self.torch
        image=cv2.imdecode(np.frombuffer(base64.b64decode(encoded,validate=True),dtype=np.uint8),cv2.IMREAD_COLOR)
        if image is None or image.ndim!=3:raise ValueError('No native BGR image received')
        checksum=hashlib.sha256(image.tobytes()).hexdigest()
        rgb=cv2.cvtColor(image,cv2.COLOR_BGR2RGB)
        rgb=cv2.resize(rgb,(self.policy.width,self.policy.height),interpolation=cv2.INTER_AREA)
        tensor=torch.from_numpy(rgb).float().permute(2,0,1)/255.
        mean=torch.tensor([.485,.456,.406]).view(3,1,1)
        std=torch.tensor([.229,.224,.225]).view(3,1,1)
        with torch.no_grad():result=self.net(imgs=[((tensor-mean)/std).unsqueeze(0).to(self.device)])
        r=result['repeatability'][0][0,0].cpu().numpy()
        q=result['reliability'][0][0,0].cpu().numpy()
        return {**utility_from_maps(r,q),'input_sha256':checksum}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--r2d2-root',type=Path,required=True);parser.add_argument('--checkpoint',type=Path,required=True)
    parser.add_argument('--policy',required=True);parser.add_argument('--device',default='auto')
    parser.add_argument('--parent-pid',type=int,required=True)
    args=parser.parse_args()
    if sys.platform.startswith('linux'):
        import ctypes
        # The client gives this worker a private process group. If its parent
        # dies, stop GP/joblib descendants too, not just the worker itself.
        def parent_terminated(_signum,_frame):
            if os.getpgrp()==os.getpid():os.killpg(os.getpid(),signal.SIGKILL)
            raise SystemExit(128+signal.SIGTERM)
        signal.signal(signal.SIGTERM,parent_terminated)
        ctypes.CDLL(None).prctl(1,signal.SIGTERM)
    if os.getppid()!=args.parent_pid:raise RuntimeError('NightHawk parent already exited')
    with redirect_stdout(sys.stderr):scorer=Scorer(args.r2d2_root,args.checkpoint,NightHawkPolicy(**json.loads(args.policy)),args.device)
    gp=None
    for line in sys.stdin:
        try:
            request=json.loads(line);op=request['op']
            with redirect_stdout(sys.stderr):
                if op=='identity':result=scorer.identity
                elif op=='verify':result=scorer.verify()
                elif op=='start':gp=GP(scorer.policy,request['episode']);result=True
                elif op=='ask':result=gp.ask()
                elif op=='tell':result=gp.tell(request['controls'],request['utility'])
                elif op=='score':result=scorer.score(request['image_png'])
                else:raise ValueError('Unknown NightHawk operation')
            print(json.dumps({'result':result},allow_nan=False),flush=True)
        except Exception:
            print(json.dumps({'error':traceback.format_exc()}),flush=True)


if __name__=='__main__':main()
