"""NightHawk live preparation / file-open replay plot. No SLAM or rendering.

During preparation the cursor follows completed scoring rows. During demo it
follows left PNG file opens, NOT a claim of native tracking success/processing.
"""
from __future__ import annotations
import argparse
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading

REPO=Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:sys.path.insert(0,str(REPO))
from Utilities.boreal_ae_plot import FrameOpenMonitor


class State:
    def __init__(self,sequence):
        self.sequence=Path(sequence);self.monitor=FrameOpenMonitor(self.sequence/'rgb_0')
        self.rows=[];self.signature=None;self.current=None;self.overflow=False
        self.complete=(self.sequence/'relight.json').is_file();self.lock=threading.Lock()

    def cursor(self):
        with self.lock:
            path=self.sequence/'nighthawk_trace.jsonl';signature=(path.stat().st_size,path.stat().st_mtime_ns)
            if signature!=self.signature:
                rows=[]
                for line in path.read_text().splitlines():
                    try:rows.append(json.loads(line))
                    except json.JSONDecodeError:break # A live append can be in progress.
                self.rows=rows;self.signature=signature
            completed=(self.sequence/'relight.json').is_file()
            names,overflow=self.monitor.read();self.overflow|=overflow
            if completed and not self.complete:
                self.current=None # Discard preparation/validation file opens.
            elif completed:
                by_name={f'{r["timestamp_ns"]}.png':i for i,r in enumerate(self.rows)}
                for name in names:
                    if name in by_name:self.current=by_name[name]
            self.complete=completed
            return {'frame':self.current if completed else len(self.rows)-1,
                    'revision':list(signature),'rows':len(self.rows),'complete':completed,
                    'overflow':self.overflow,'sequence':getattr(self,'label',None) or self.sequence.name}


def handler_for(state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_GET(self):
            if self.path=='/':data=Path(__file__).with_suffix('.html').read_bytes();kind='text/html; charset=utf-8'
            elif self.path=='/api/cursor':data=json.dumps(state.cursor()).encode();kind='application/json'
            elif self.path=='/api/trace':
                state.cursor()
                with state.lock:
                    first=state.rows[0]['timestamp_ns'] if state.rows else 0
                    data=json.dumps([{**r,'seconds':(r['timestamp_ns']-first)/1e9,
                                      'timestamp_ns':str(r['timestamp_ns'])} for r in state.rows],allow_nan=False).encode()
                kind='application/json'
            else:self.send_error(404);return
            self.send_response(200);self.send_header('Content-Type',kind)
            self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(data)))
            self.end_headers();self.wfile.write(data)
    return Handler


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sequence',type=Path);parser.add_argument('--host');parser.add_argument('--port',type=int,default=0)
    parser.add_argument('--label',help='Explicit diagnostic/replay label')
    args=parser.parse_args()
    host=args.host or subprocess.check_output(['tailscale','ip','-4'],text=True).strip().splitlines()[0]
    state=State(args.sequence);state.label=args.label
    server=ThreadingHTTPServer((host,args.port),handler_for(state))
    print(f'READY http://{host}:{server.server_port}/',flush=True)
    try:server.serve_forever()
    finally:server.server_close();state.monitor.close()


if __name__=='__main__':main()
