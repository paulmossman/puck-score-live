"""Stacked demo: a raw video on top, auto-zoomed below.

Play stops and starts come from a small text file, as the live app's
operator would signal them, one per line:

    0:10: Play starts
    0:47: Play stops

(Lines without "Play starts"/"Play stops" are ignored. Before the first event,
play is stopped unless the file says otherwise.) The whole video is treated as
a game period. Uses the same Detector, AutoZoom and look-ahead plan as the
renders, and writes work/renders/demo/<video name>-<faceoff zoom>-<smoothing>.mp4.

The raw video has an outline where the auto-zoom is (at its edges when not
zoomed). The zoomed picture is cropped to the exact box, not rounded to whole
pixels: a whole-pixel crop just around the box is scaled up, then cropped to
the box's exact position, so slow pans glide instead of stepping.
"""

import math

import json
import os
import re
import subprocess
import tempfile

from .. import zoom as az
from .. import model
from ..detector import Detector
from . import render, video

EVENT = re.compile(r'^\s*(?:[-*]\s*)?(\d+(?::\d+){1,2}(?:\.\d+)?)\s*:\s*play\s+(starts|stops)', re.I)
PANEL_W, PANEL_H = 1280, 720
OUTLINE = 'yellow@0.9'


def read_events(path):
    """[(seconds, running)] from the events file, in time order."""
    events = []
    with open(path) as f:
        for line in f:
            m = EVENT.match(line)
            if not m:
                continue
            t = 0.0
            for part in m.group(1).split(':'):
                t = t * 60 + float(part)
            events.append((t, m.group(2).lower() == 'starts'))
    return sorted(events)


def running_at(events, t):
    running = False
    for when, state in events:
        if when > t:
            break
        running = state
    return running


def _label(path, text):
    import cv2
    import numpy as np
    img = np.zeros((48, 16 + 18 * len(text), 4), np.uint8)
    img[:, :, 3] = 190
    cv2.putText(img, text, (12, 34), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255, 255), 2, cv2.LINE_AA)
    cv2.imwrite(path, img)


def analyse(args, events, duration, log):
    detector = Detector(args.model, log=log)
    log('Analysing %s (%.0f s), detector on %s' % (args.video, duration, detector.providers[0]))
    settings = az.Settings()
    settings.faceoff_zoom = args.faceoff_zoom
    zoomer = az.AutoZoom(settings, fps=render.FPS)
    rows = []
    filters = '[0:v]fps=%d,scale=960:540' % render.FPS
    for i, frame in enumerate(video.frames(args.video, 960, 540, filters, pix_fmt='bgr24',
                                           start=0, duration=duration)):
        t = i / render.FPS
        running = running_at(events, t)
        dets = detector(frame) if i % render.DETECT_EVERY == 0 else None
        box, mode = zoomer.step(t, detections=dets, play_phase=True, clock_running=running, bgr=frame)
        rows.append({'t_video': round(t, 1), 'mode': mode,
                     'cx': float(box[0]), 'cy': float(box[1]), 'w': float(box[2]),
                     'raw': None if zoomer.raw is None else [float(v) for v in zoomer.raw],
                     'level': float(zoomer.level)})
    return rows


def write_commands(path, rows, width, height, fps):
    """sendcmd commands for every output frame: the exact crop (crop@zoom ->
    scale@zs -> crop@fine) and the outline on the raw panel (drawbox@box)."""
    import numpy as np
    times = np.array([r['t_video'] for r in rows])
    boxes = np.array([[r['cx'], r['cy'], r['w']] for r in rows])
    k = PANEL_W / float(width)
    with open(path, 'w') as f:
        for i in range(int(len(rows) / render.FPS * fps)):
            t = i / fps
            cx, cy, w = [float(np.interp(t, times, boxes[:, d])) for d in range(3)]
            cw, ch = w * width, w * height
            x = min(max(cx * width - cw / 2, 0.0), width - cw)
            y = min(max(cy * height - ch / 2, 0.0), height - ch)
            x0, y0 = int(math.floor(x)), int(math.floor(y))
            x1, y1 = min(int(math.ceil(x + cw)), width), min(int(math.ceil(y + ch)), height)
            scale = PANEL_W / cw
            sw, sh = int(math.ceil((x1 - x0) * scale)), int(math.ceil((y1 - y0) * scale))
            fx = min(max(int(round((x - x0) * scale)), 0), sw - PANEL_W)
            fy = min(max(int(round((y - y0) * scale)), 0), sh - PANEL_H)
            f.write('%.4f crop@zoom w %d, crop@zoom h %d, crop@zoom x %d, crop@zoom y %d, '
                    'scale@zs w %d, scale@zs h %d, crop@fine x %d, crop@fine y %d, '
                    'drawbox@box x %d, drawbox@box y %d, drawbox@box w %d, drawbox@box h %d;\n' % (
                        t, x1 - x0, y1 - y0, x0, y0, sw, sh, fx, fy,
                        round(x * k), round(y * k), round(cw * k), round(ch * k)))


def run(args, log):
    events = read_events(args.events)
    if not events:
        raise SystemExit('No "Play starts"/"Play stops" lines in %s' % args.events)
    log('Play events: %s' % ', '.join('%d:%02d %s' % (t // 60, t % 60, 'starts' if r else 'stops')
                                      for t, r in events))
    width, height, fps, duration = video.probe(args.video)
    out_dir = os.path.join(args.data, 'work', 'renders', 'demo')
    os.makedirs(out_dir, exist_ok=True)
    name = '%s-%s' % (os.path.splitext(os.path.basename(args.video))[0], args.faceoff_zoom)   # the analysis
    # The auto-zoom's per-step decisions are saved, so the smoothing can be
    # re-run without analysing the video again (--replan).
    steps = os.path.join(out_dir, name + '.steps.json')
    if args.replan and os.path.exists(steps):
        with open(steps) as f:
            rows = json.load(f)
        log('Replanning from %s' % steps)
    else:
        rows = analyse(args, events, duration, log)
        with open(steps, 'w') as f:
            json.dump(rows, f)
    if args.lookahead > 0:
        render.plan_lookahead(rows, args.lookahead, smoothing=args.smoothing)
    modes = {}
    for r in rows:
        modes[r['mode']] = modes.get(r['mode'], 0) + 1
    log('  modes: %s' % ', '.join('%s %.0f%%' % (m, 100.0 * n / len(rows)) for m, n in sorted(modes.items())))

    out = os.path.join(out_dir, '%s-%s.mp4' % (name, args.smoothing))
    bottom = 'Auto-zoom (%s, %g s look-ahead, %s faceoff, %s)' % (
        os.path.splitext(os.path.basename(args.model))[0] if args.model else model.MODEL_TAG, args.lookahead,
        args.faceoff_zoom, args.smoothing)
    with tempfile.TemporaryDirectory() as tmp:
        cmd_path = os.path.join(tmp, 'crop.cmd')
        write_commands(cmd_path, rows, width, height, fps)
        _label(os.path.join(tmp, 'top.png'), 'Raw (outline: auto-zoom)')
        _label(os.path.join(tmp, 'bottom.png'), bottom)
        graph = ('[0:v]sendcmd=f={cmd},format=yuv444p,split[a][b];'
                 '[a]crop@zoom=w={w}:h={h}:x=0:y=0:exact=1,scale@zs=w={pw}:h={ph}:flags=lanczos,'
                 'crop@fine=w={pw}:h={ph}:x=0:y=0:exact=1,setsar=1[z];'
                 '[b]scale={pw}:{ph},setsar=1,drawbox@box=x=0:y=0:w={pw}:h={ph}:color={outline}:t=4[o];'
                 '[o][1:v]overlay=10:10[o2];[z][2:v]overlay=10:10[z2];'
                 '[o2][z2]vstack,format=yuv420p[v]').format(cmd=cmd_path, w=width, h=height, pw=PANEL_W,
                                                             ph=PANEL_H, outline=OUTLINE)
        subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-i', args.video,
                        '-i', os.path.join(tmp, 'top.png'), '-i', os.path.join(tmp, 'bottom.png'),
                        '-filter_complex', graph, '-map', '[v]', '-map', '0:a?',
                        '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '22', '-c:a', 'aac',
                        '-b:a', '128k', out], check=True)
    log('Wrote %s' % out)
