"""Versioned, checksum-verified stereo flow inputs for the shared CLID renderer.

Import existing RAFT caches once with this module's CLI. No neural inference or
Lightning dependency. Only exact timestamps shared by both cameras are paired.
Stored fields are rectified640x400 pixels/second, with an explicit per-frame
timestamp and a signed backward rule for the final frame.
"""
from __future__ import annotations
from argparse import ArgumentParser
import csv
import fcntl
from hashlib import sha256
import json
from pathlib import Path
import numpy as np
LOADED_SHA256=sha256(Path(__file__).read_bytes()).hexdigest()

SIDES=('left','right')
POLICY={'version':'cfa_4ms_tiling_variance_interpolation_v1',
        'support':'finite_flow_brightness_only_raw_fallback',
        'velocity_grid':[640,400],'velocity_units':'grid_px_per_second',
        'native_size':[1280,800],'reference_ms':4,'exposure_ms_range':[1,16],
        'last_frame':'negative_backward_over_actual_dt',
        'pixel_centers':'native=(grid+0.5)*2-0.5'}


def file_hash(path):return sha256(Path(path).read_bytes()).hexdigest()
def object_hash(value):return sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def _coefficient_timestamps(manifest):
    stamps=[row['header_stamp_ns'] for row in manifest['frames']]
    if any(type(t) is not int for t in stamps) or any(a>=b for a,b in zip(stamps,stamps[1:])):
        raise ValueError('Coefficient timestamps must be unique increasing integers')
    return stamps


class FlowBundle:
    """Fail closed on changed manifests, fields, camera side or frame timing."""
    def __init__(self,path):
        self.path=Path(path).expanduser().resolve(strict=True)
        self._bytes=self.path.read_bytes();self.document=json.loads(self._bytes)
        doc=self.document
        if doc.get('schema_version')!=1 or doc.get('complete') is not True or doc.get('policy')!=POLICY:
            raise ValueError('Unsupported/incomplete blur manifest or policy')
        stamps=doc['timestamps_ns']
        if len(stamps)<3 or any(type(t) is not int for t in stamps) or any(a>=b for a,b in zip(stamps,stamps[1:])):
            raise ValueError('Invalid blur timestamps')
        self.rows={}
        for side in SIDES:
            rows=doc['cameras'][side]['frames']
            if [r['timestamp_ns'] for r in rows]!=stamps or [r['frame_id'] for r in rows]!=list(range(len(stamps))):
                raise ValueError('Incomplete/reordered '+side+' flow')
            self.rows[side]={r['timestamp_ns']:r for r in rows}
            for row in rows:self._verify_field(row)
        self.identity={'schema_version':1,'manifest_sha256':sha256(self._bytes).hexdigest(),
                       'policy':POLICY,'content_sha256':object_hash(doc)}

    def _field_path(self,row):
        path=(self.path.parent/row['path']).resolve()
        if not path.is_relative_to(self.path.parent):raise ValueError('Flow path escapes bundle')
        return path

    def _verify_field(self,row):
        path=self._field_path(row)
        if not path.is_file() or file_hash(path)!=row['sha256']:
            raise ValueError('Flow field checksum mismatch: '+str(path))
        return path

    def bind(self,coefficients,side,timestamps=None):
        if side not in SIDES:raise ValueError('Invalid flow camera side')
        manifest=Path(coefficients)/'manifest.json'
        if file_hash(manifest)!=self.document['cameras'][side]['coefficient_manifest_sha256']:
            raise ValueError('Flow was prepared for different '+side+' coefficients/calibration')
        meta=json.loads(manifest.read_text())
        if meta.get('camera')!=side or float(meta['calibration']['reference']['exposure_us'])!=4000:
            raise ValueError('Wrong camera or non4ms reference')
        coefficient_stamps=set(_coefficient_timestamps(meta))
        # A camera may have captured extra frames whose stereo mate was dropped.
        # The bundle retains the shared timeline and the original manifest hash.
        if any(t not in coefficient_stamps for t in self.document['timestamps_ns']):
            raise ValueError('Coefficient/flow timestamps differ')
        if timestamps is not None:
            requested=list(timestamps)
            if any(a>=b for a,b in zip(requested,requested[1:])) or any(t not in self.rows[side] for t in requested):
                raise ValueError('Unknown/duplicate/reordered prepared-frame timestamps')

    def velocity(self,side,stamp):
        if self.path.read_bytes()!=self._bytes:raise ValueError('Blur manifest changed during rendering')
        path=self._verify_field(self.rows[side][int(stamp)])
        with np.load(path,allow_pickle=False) as data:velocity=data['velocity'].copy()
        if velocity.dtype!=np.float32 or velocity.shape!=(400,640,2) or np.isinf(velocity).any():
            raise ValueError('Invalid velocity field shape/dtype/units')
        return velocity

    def verify_reference(self,side,stamp,image):
        # Pixel checksum, rather than PNG encoding, permits identical references
        # saved by different lossless PNG encoders.
        row=self.rows[side][int(stamp)]
        if sha256(np.ascontiguousarray(image).tobytes()).hexdigest()!=row['reference_bgr_sha256']:
            raise ValueError('Flow reference differs from current native4ms pixels')


def import_raft(coefficients,reference,caches,jobs_paths,output):
    """Convert verified existing forward/backward displacements to a neutral bundle.

    Identity contains raw field bytes, actual input-image hashes, model settings,
    both coefficient manifests and timestamp semantics. Reference images and
    cached flow intervals must follow the exact common stereo timestamps, using
    their actual elapsed times even across dropped frames. A changed input
    obtains a new content directory; an existing complete bundle is verified
    before reuse.
    """
    import cv2
    coefficients=Path(coefficients).resolve(strict=True);reference=Path(reference).resolve(strict=True)
    manifests={s:json.loads((coefficients/s/'manifest.json').read_text()) for s in SIDES}
    camera_stamps={side:set(_coefficient_timestamps(manifests[side])) for side in SIDES}
    stamps=sorted(camera_stamps['left']&camera_stamps['right'])
    if len(stamps)<3:raise ValueError('Fewer than three exact common stereo timestamps')
    with (reference/'relight.csv').open() as stream:
        controls=list(csv.DictReader(stream))
    if [int(r['timestamp_ns']) for r in controls]!=stamps:
        raise ValueError('Flow reference timestamps differ from common stereo timestamps')
    if any(float(r['light_commanded'])!=1 or float(r['exposure_ev'])!=0 for r in controls):
        raise ValueError('Flow reference must be fixed full-light EV0 for all frames')
    specs={};all_jobs={};images={};source_hashes={}
    for side,number in zip(SIDES,(0,1)):
        folder=Path(caches[side]).resolve(strict=True)
        identity=json.loads((folder/'identity.json').read_text());test=dict(identity);key=test.pop('key')
        if sha256(json.dumps(test,sort_keys=True).encode()).hexdigest()!=key:raise ValueError('RAFT identity mismatch')
        if test['model']!='raft' or test['image_size']!=[640,400] or test['iters']!=20:
            raise ValueError('Requires RAFT640x400 with20iterations')
        if file_hash(test['checkpoint'])!=test['checkpoint_sha256']:raise ValueError('RAFT checkpoint changed')
        jobs=json.loads(Path(jobs_paths[side]).read_text())
        if len(jobs)!=len(stamps)-1:raise ValueError('Incomplete '+side+' flow intervals')
        images[side]=[]
        for stamp in stamps:
            path=reference/f'rgb_{number}'/f'{stamp}.png'
            image=cv2.imread(str(path),cv2.IMREAD_COLOR)
            if image is None or image.shape!=(800,1280,3):raise ValueError('Invalid flow-reference image')
            images[side].append({'file_sha256':file_hash(path),'pixel_sha256':sha256(image.tobytes()).hexdigest()})
        for i,job in enumerate(jobs):
            expected=[str(reference/f'rgb_{number}'/f'{stamps[j]}.png') for j in (i,i+1)]
            if job['frame']!=i or [job['left'],job['next']]!=expected:raise ValueError('RAFT frame ordering differs')
            path=folder/(job['id']+'.npz');source_hashes[str(path)]=file_hash(path)
        specs[side]=identity;all_jobs[side]=jobs
    if specs['left']['checkpoint_sha256']!=specs['right']['checkpoint_sha256']:raise ValueError('Stereo RAFT checkpoints differ')
    spec={'policy':POLICY,'importer_sha256':file_hash(__file__),'numpy':np.__version__,
          'coefficient_manifests':{s:file_hash(coefficients/s/'manifest.json') for s in SIDES},
          'models':specs,'raw_flow_sha256':source_hashes,'reference_images':images,'timestamps_ns':stamps,
          'pairing':'exact_common_header_timestamps'}
    root=Path(output).expanduser().resolve()/object_hash(spec);root.mkdir(parents=True,exist_ok=True)
    with (root/'.lock').open('a+b') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        target=root/'manifest.json'
        if target.is_file():FlowBundle(target);return target
        cameras={}
        for side in SIDES:
            (root/side).mkdir(exist_ok=True);rows=[];folder=Path(caches[side])
            for i,stamp in enumerate(stamps):
                last=i==len(stamps)-1;slot=i-1 if last else i;job=all_jobs[side][slot]
                path=folder/(job['id']+'.npz')
                if file_hash(path)!=source_hashes[str(path.resolve())]:raise ValueError('RAFT field changed during import')
                with np.load(path,allow_pickle=False) as data:
                    expected=[images[side][slot+j]['file_sha256'] for j in (0,1)]
                    if str(data['key'])!=specs[side]['key'] or json.loads(str(data['input_hashes']))!=expected:
                        raise ValueError('Cached RAFT input identity differs')
                    flow=data['backward' if last else 'forward'].copy()
                dt=(stamps[slot+1]-stamps[slot])/1e9
                if flow.dtype!=np.float32 or flow.shape!=(400,640,2) or dt<=0:raise ValueError('Invalid RAFT field')
                velocity=flow/np.float32(dt)*np.float32(-1 if last else 1)
                velocity[~np.isfinite(velocity).all(axis=-1)]=np.nan
                dest=root/side/f'{i:06d}.npz';temporary=dest.with_suffix('.tmp')
                with temporary.open('wb') as stream:np.savez_compressed(stream,velocity=velocity)
                temporary.replace(dest)
                rows.append({'frame_id':i,'timestamp_ns':stamp,'path':str(dest.relative_to(root)),
                             'sha256':file_hash(dest),'reference_bgr_sha256':images[side][i]['pixel_sha256']})
            cameras[side]={'coefficient_manifest_sha256':spec['coefficient_manifests'][side],'frames':rows}
        document={'schema_version':1,'complete':True,'policy':POLICY,'timestamps_ns':stamps,
                  'cameras':cameras,'source':spec}
        temporary=target.with_suffix('.tmp');temporary.write_text(json.dumps(document,indent=2)+'\n');temporary.replace(target)
        FlowBundle(target)
        return target


def main():
    p=ArgumentParser(description=__doc__)
    for name in ('coefficients','reference','left-cache','right-cache','left-jobs','right-jobs','output'):
        p.add_argument('--'+name,type=Path,required=True)
    a=p.parse_args()
    print(import_raft(a.coefficients,a.reference,{'left':a.left_cache,'right':a.right_cache},
                      {'left':a.left_jobs,'right':a.right_jobs},a.output),flush=True)


if __name__=='__main__':main()
