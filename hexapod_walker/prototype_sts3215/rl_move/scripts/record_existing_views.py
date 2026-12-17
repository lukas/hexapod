"""Bounded recording of existing timestamped previews; never owns cameras or motors.

Replaces per-experiment copies of multi-view recorders. The supplied output
directory must be new. Touch OUTPUT/STOP for normal early finalization.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import shutil
import signal
import time
from urllib.parse import urlsplit

from rl_move.scripts.experiment_run import atomic_json
from rl_move.scripts.run_rl_walk_trial import HttpFrameRecorder


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--camera-base', default='http://127.0.0.1:8766')
    parser.add_argument('--extra-view', action='append', default=[],
                        help='Additional existing timestamped preview URL; repeat for more views')
    parser.add_argument('--seconds', type=float, default=180)
    args = parser.parse_args()
    if not math.isfinite(args.seconds) or not 1 <= args.seconds <= 600:
        parser.error('--seconds must be finite and between 1 and 600')
    url = urlsplit(args.camera_base)
    if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password or url.query or url.fragment:
        parser.error('--camera-base must be an HTTP(S) origin without credentials, query or fragment')
    sources = [args.camera_base.rstrip('/') + f'/preview/{camera}.jpg' for camera in (0, 1)]
    for source in args.extra_view:
        view_url = urlsplit(source)
        if view_url.scheme not in ('http', 'https') or not view_url.hostname or view_url.username or view_url.password or view_url.fragment:
            parser.error('--extra-view must be an HTTP(S) URL without credentials or fragment')
        if source in sources:
            parser.error('--extra-view duplicates a recording source')
        sources.append(source)
    args.output.mkdir(parents=True, exist_ok=False)
    stopped = False

    def stop(*_):
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    recorders = []
    error = None
    started = time.time()
    deadline = time.monotonic() + args.seconds
    try:
        if shutil.disk_usage(args.output).free < 3 * 1024**3:
            raise RuntimeError('Recording requires the existing 3 GiB disk reserve')
        for camera, source in enumerate(sources):
            recorder = HttpFrameRecorder(args.output / f'camera{camera}.mp4',
                args.output / f'camera{camera}-timestamps.csv',
                source)
            recorders.append(recorder)
            recorder.start()
        for recorder in recorders:
            recorder.assert_live()
        atomic_json(args.output / 'ready.json', {
            'started_at_unix': started, 'ready_at_unix': time.time(),
            'deadline_unix': started + args.seconds,
            'source': args.camera_base, 'sources': sources, 'motion_authority': False,
        })
        print(json.dumps({'ready': True, 'output': str(args.output), 'seconds': args.seconds}), flush=True)
        while not stopped and not (args.output / 'STOP').exists() and time.monotonic() < deadline:
            for recorder in recorders:
                recorder.assert_live()
            if shutil.disk_usage(args.output).free < 3 * 1024**3:
                raise RuntimeError('Recording disk reserve reached; no motor command sent')
            time.sleep(min(.2, max(0, deadline - time.monotonic())))
    except Exception as issue:
        error = f'{type(issue).__name__}: {issue}'
    finally:
        for recorder in recorders:
            recorder.stop()
        result = {
            'started_at_unix': started, 'finished_at_unix': time.time(), 'error': error,
            'views': [{'camera': camera, 'source': sources[camera], 'frames': recorder.frames, 'error': recorder.error}
                      for camera, recorder in enumerate(recorders)],
            'motion_authority': False, 'source_timestamps': 'cameraN-timestamps.csv',
        }
        atomic_json(args.output / 'recorders.json', result)
        print(json.dumps(result), flush=True)
    return int(error is not None or any(recorder.error for recorder in recorders))


if __name__ == '__main__':
    raise SystemExit(main())
