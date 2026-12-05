"""Causal NightHawk replay: initialize BO, then hold until the original trigger.

The published check_change counter is preserved (nominal3 triggers on check5).
GP works in physical milliseconds. Images are provided by the native renderer;
this module neither synthesizes images nor accesses future sequence frames.
"""
from __future__ import annotations

from dataclasses import asdict,dataclass
import base64
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

import cv2


@dataclass(frozen=True)
class NightHawkPolicy:
    max_calls: int = 20
    initial_points: int = 5
    stopping_delta: float = .01
    stopping_nbest: int = 5
    threshold_percent: float = 15.
    required_warnings: int = 3
    settle_ms: float = 500.
    monitor_ms: float = 500.
    width: int = 640
    height: int = 400
    seed: int = 0
    jobs: int = 2

    def __post_init__(self):
        for name in ('max_calls','initial_points','stopping_nbest','width','height','jobs'):
            value=getattr(self,name)
            if type(value) is not int or value<1:raise ValueError(f'NightHawk {name} must be a positive integer')
        for name in ('seed','required_warnings'):
            value=getattr(self,name)
            if type(value) is not int or value<0:raise ValueError(f'NightHawk {name} must be a nonnegative integer')
        if self.initial_points>self.max_calls or self.stopping_nbest>self.max_calls:
            raise ValueError('NightHawk initial points/stop support exceed budget')
        for name in ('stopping_delta','threshold_percent','settle_ms','monitor_ms'):
            value=getattr(self,name)
            if type(value) not in (int,float) or not math.isfinite(value) or value<=0:
                raise ValueError(f'NightHawk {name} must be finite and positive')
        if self.threshold_percent>100:raise ValueError('NightHawk threshold percent exceeds100')

    def identity(self):
        return {'version':1,'paper':'arXiv:2506.06394v1','source_commit':'a3f599482633d445bdc094afda3dfa7a6395d1c7',
                **asdict(self),'light_bounds':[.1,1.], 'exposure_ms_bounds':[1.,16.],
                'reference_exposure_ms':4.,'utility':'mean(R)*mean(Q)^2','acquisition':'EI',
                'counter':'published_leq_required_warnings_v1','replay':'sequential_timestamped_probes_v1'}


def check_change(current,best,percent,count,required):
    """Published relative drop and counter EXACTLY; deliberately not off-by-one fixed."""
    change=max(0.,best-current)
    if change<percent/100*best:return False,0
    if count<=required:return False,count+1
    return True,count


class NightHawkController:
    def __init__(self,policy,worker):
        self.policy,self.worker=policy,worker
        self.episode=0;self.phase='OPTIMIZING';self.warnings=0
        self.best=None;self.episode_best=None;self.probes=0
        self.command_ns=None;self.last_ns=None;self.monitor_ns=None;self.start_ns=None
        self._start_episode()

    def _start_episode(self):
        self.episode+=1;self.probes=0;self.warnings=0;self.episode_best=None
        self.worker.start(self.episode)
        self.ms,self.light=self.worker.ask()
        self._bounds();self.phase='OPTIMIZING'

    def _bounds(self):
        if not (math.isfinite(self.ms) and 1<=self.ms<=16 and math.isfinite(self.light) and .1<=self.light<=1):
            raise ValueError('NightHawk proposed controls outside shared OIS bounds')

    def controls(self,stamp_ns):
        if self.command_ns is None:self.command_ns=stamp_ns
        return {'light':self.light,'exposure_ev':math.log2(self.ms/4.)}

    def observe(self,index,stamp_ns,stats):
        if self.last_ns is not None and stamp_ns<=self.last_ns:raise ValueError('NightHawk timestamps must increase')
        self.last_ns=stamp_ns
        for name in ('utility','repeatability_mean','reliability_mean'):
            if not math.isfinite(stats[name]) or not 0<=stats[name]<=1:raise ValueError('Invalid NightHawk utility')
        phase=self.phase;ms,light=self.ms,self.light
        utility=stats['utility'];event='';sampled=False;stop_reason=''
        if phase=='OPTIMIZING' and stamp_ns-self.command_ns>=math.ceil(self.policy.settle_ms*1e6):
            result=self.worker.tell([ms,light],utility);sampled=True
            self.probes=result['calls'];self.episode_best=result['best_utility']
            if result['done']:
                self.ms,self.light=result['best_controls'];self._bounds()
                self.best=result['best_utility'];self.phase='HOLD'
                self.monitor_ns=stamp_ns+math.ceil(self.policy.monitor_ms*1e6)
                event='OPTIMUM_SELECTED';stop_reason=result['stop_reason']
            else:
                self.ms,self.light=self.worker.ask();self._bounds();event='PROBE_COMPLETE'
            # This command is made AFTER observing the current frame. The
            # caller's immutable applied setting remains unchanged for right.
            self.command_ns=stamp_ns
        elif phase=='HOLD' and stamp_ns>=self.monitor_ns:
            trigger,self.warnings=check_change(utility,self.best,self.policy.threshold_percent,
                                                self.warnings,self.policy.required_warnings)
            self.monitor_ns=stamp_ns+math.ceil(self.policy.monitor_ms*1e6)
            if trigger:
                self.phase='TRIGGERED';self.start_ns=self.monitor_ns;event='UTILITY_DROP_TRIGGER'
        elif phase=='TRIGGERED' and stamp_ns>=self.start_ns:
            self._start_episode();self.command_ns=stamp_ns;event='BO_STARTED'
        if index==0:event='BO_STARTED'
        return {'frame_num':index,'timestamp_ns':stamp_ns,'phase':phase,'event':event,
                'episode':self.episode,'probe_count':self.probes,'max_calls':self.policy.max_calls,'probe_sampled':sampled,
                'light_commanded':light,'applied_exposure_ms':ms,'utility':utility,
                'repeatability_mean':stats['repeatability_mean'],'reliability_mean':stats['reliability_mean'],
                'held_optimal_utility':self.best,'episode_best_utility':self.episode_best,
                'trigger_floor':None if self.best is None else self.best*(1-self.policy.threshold_percent/100),
                'warning_count':self.warnings,'applied_next_light':self.light,'applied_next_ms':self.ms,
                'next_phase':self.phase,'stop_reason':stop_reason,'scored_bgr_sha256':stats['input_sha256']}

    def finish(self):
        return {'status':'HOLD' if self.phase=='HOLD' else 'TRUNCATED_AT_END_OF_SEQUENCE',
                'episode':self.episode,'probes':self.probes,'held_optimal_utility':self.best}


class NightHawkWorker:
    """Persistent isolated scorer/GP; PNG IPC preserves native BGR pixels exactly."""
    REQUEST_TIMEOUT_SECONDS=180.

    def __init__(self,python,r2d2,checkpoint,policy,device='auto'):
        self.policy=policy
        self._closed=False
        for p in (python,r2d2,checkpoint):
            if not Path(p).exists():raise FileNotFoundError(p)
        self.process=subprocess.Popen([str(python),'-u',str(Path(__file__).with_name('clid_nighthawk_worker.py')),
            '--r2d2-root',str(r2d2),'--checkpoint',str(checkpoint),'--device',device,
            '--policy',json.dumps(asdict(policy)),'--parent-pid',str(os.getpid())],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,bufsize=0,start_new_session=True)
        # Raw nonblocking pipes: neither sending a large PNG nor reading a
        # partial JSON line may bypass the request's monotonic deadline.
        try:
            os.set_blocking(self.process.stdin.fileno(),False)
            os.set_blocking(self.process.stdout.fileno(),False)
            self.identity=self.request('identity')
        except BaseException:self.close(force=True);raise

    def request(self,operation,**fields):
        """One bounded write/read transaction; a failed channel is never reused."""
        if self._closed:raise RuntimeError('NightHawk worker is closed')
        deadline=time.monotonic()+self.REQUEST_TIMEOUT_SECONDS
        payload=memoryview((json.dumps({'op':operation,**fields},allow_nan=False)+'\n').encode())
        try:
            send=self.process.stdin.fileno();receive=self.process.stdout.fileno()
            while payload:
                self._wait(send,write=True,deadline=deadline)
                try:written=os.write(send,payload)
                except BlockingIOError:continue
                payload=payload[written:]
            response_bytes=bytearray()
            while b'\n' not in response_bytes:
                self._wait(receive,write=False,deadline=deadline)
                try:chunk=os.read(receive,65536)
                except BlockingIOError:continue
                if not chunk:raise RuntimeError('NightHawk worker exited before a complete response')
                response_bytes.extend(chunk)
            line,extra=response_bytes.split(b'\n',1)
            if extra:raise RuntimeError('Unexpected extra NightHawk response data')
            response=json.loads(line)
            if 'error' in response:raise RuntimeError('NightHawk worker: '+response['error'])
            return response['result']
        except BaseException:
            # Terminate/reap the isolated worker and stop its GP descendants
            # before unwinding out of the machine-wide supervisor's lock.
            self.close(force=True)
            raise

    @staticmethod
    def _wait(fd,*,write,deadline):
        remaining=deadline-time.monotonic()
        if remaining<=0:raise RuntimeError('NightHawk worker timed out')
        readable,writable,_=select.select([] if write else [fd],[fd] if write else [],[],remaining)
        if not (readable or writable):raise RuntimeError('NightHawk worker timed out')

    def start(self,episode):return self.request('start',episode=episode)
    def ask(self):return self.request('ask')
    def tell(self,controls,utility):return self.request('tell',controls=controls,utility=utility)
    def score(self,image):
        ok,encoded=cv2.imencode('.png',image)
        if not ok:raise OSError('Could not transfer NightHawk scoring image')
        result=self.request('score',image_png=base64.b64encode(encoded).decode())
        if result['input_sha256']!=hashlib.sha256(image.tobytes()).hexdigest():
            raise ValueError('NightHawk scorer did not receive native image pixels')
        return result

    def verify(self):return self.request('verify')

    def close(self,*,force=False):
        """Close without buffered flushes; also clean up private GP subprocesses."""
        if self._closed:return
        self._closed=True
        def stop_group(sig):
            try:os.killpg(self.process.pid,sig)
            except ProcessLookupError:pass
        try:
            if force:stop_group(signal.SIGTERM)
            if self.process.stdin:self.process.stdin.close()
            try:self.process.wait(timeout=1 if force else 10)
            except subprocess.TimeoutExpired:
                stop_group(signal.SIGKILL);self.process.wait()
        finally:
            stop_group(signal.SIGKILL)
            if self.process.stdout:self.process.stdout.close()

    def __enter__(self):return self
    def __exit__(self,*args):self.close()


def load_trace(destination,stamps=None):
    """Validate actual controls/timestamps/utility; never fabricate missing samples."""
    destination=Path(destination)
    rows=[json.loads(line) for line in (destination/'nighthawk_trace.jsonl').read_text().splitlines() if line]
    if not rows:raise ValueError('Empty NightHawk trace')
    with (destination/'relight.csv').open() as stream:controls=list(csv.DictReader(stream))
    if len(rows)!=len(controls) or (stamps is not None and len(rows)!=len(stamps)):
        raise ValueError('Incomplete NightHawk trace')
    previous=None
    for index,(row,control) in enumerate(zip(rows,controls)):
        stamp=int(row['timestamp_ns'])
        if row['frame_num']!=index or stamp!=int(control['timestamp_ns']) or (stamps is not None and stamp!=stamps[index]):
            raise ValueError('NightHawk frame/timestamp mismatch')
        light=row['light_commanded'];ms=row['applied_exposure_ms']
        if not (.1<=light<=1 and 1<=ms<=16):raise ValueError('NightHawk controls outside bounds')
        if not math.isclose(light,float(control['light_commanded']),abs_tol=1e-12) or not math.isclose(ms,4*2**float(control['exposure_ev']),abs_tol=1e-9):
            raise ValueError('NightHawk applied controls differ from export')
        if previous is not None and (stamp<=previous['timestamp_ns'] or not math.isclose(ms,previous['applied_next_ms'],abs_tol=1e-9)
                                     or not math.isclose(light,previous['applied_next_light'],abs_tol=1e-12)):
            raise ValueError('NightHawk next-frame control mismatch')
        for key in ('utility','repeatability_mean','reliability_mean'):
            if not math.isfinite(row[key]) or not 0<=row[key]<=1:raise ValueError('Invalid NightHawk score')
        if not math.isclose(row['utility'],row['repeatability_mean']*row['reliability_mean']**2,rel_tol=1e-6,abs_tol=1e-12):
            raise ValueError('NightHawk metric formula mismatch')
        if row['phase'] not in ('OPTIMIZING','HOLD','TRIGGERED'):raise ValueError('Invalid NightHawk phase')
        image=cv2.imread(str(destination/'rgb_0'/f'{stamp}.png'))
        if image is None or hashlib.sha256(image.tobytes()).hexdigest()!=row['scored_bgr_sha256']:
            raise ValueError('Scored NightHawk image differs from saved native image')
        previous=row
    return rows
