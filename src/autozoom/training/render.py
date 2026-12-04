"""Render an auto-zoom debug video for a game.

Runs the same AutoZoom and Detector as the live feature over the raw
recording, with the game phase and clock state from the overlay timeline (the
live app knows these directly). Output, stacked: the original with the crop
box on top, the auto-zoomed picture below. Box colours:

  yellow   play: following the play       orange   whistle: zooming out
  cyan     faceoff: zooming in as it gets ready
  blue     locked: holding the faceoff framing until the drop
  magenta  drop: holding through the drop
  red      panning / settling              grey     off: not a game period

Writes work/renders/<game>.mp4 and <game>.csv (per-step mode and box, by
video time and raw time).
"""

import csv
import json
import os
import subprocess
import tempfile

import numpy as np

from .. import zoom as az
from ..detector import Detector
from ..lookahead import LookAhead
from . import align, timeline, video

FPS = 10
DETECT_EVERY = 2
COLOURS = {'off': 'gray', 'panning': 'red', 'settling': 'red', 'play': 'yellow',
           'whistle': 'orange', 'faceoff': 'cyan', 'locked': 'blue', 'drop': 'magenta'}
OUT_W, OUT_H = 1280, 720


def _range(tl, al, args, raw_duration):
    if args.start is not None:
        start = args.start
    else:
        play = [s for s, _, name in tl['phases'] if name in timeline.PLAY_PHASES]
        start = max(align.stream_to_raw(al, min(play)) - 20, 0) if play else 0
    if args.duration is not None:
        return start, args.duration
    play_ends = [e for _, e, name in tl['phases'] if name in timeline.PLAY_PHASES]
    end = align.stream_to_raw(al, max(play_ends)) + 20 if play_ends else raw_duration
    return start, min(end, raw_duration) - start


def analyse(raw, start, duration, tl, al, detector, log):
    zoomer = az.AutoZoom(fps=FPS)
    filters = '[0:v]fps=%d,scale=960:540' % FPS
    rows = []
    for i, frame in enumerate(video.frames(raw, 960, 540, filters, pix_fmt='bgr24',
                                           start=start, duration=duration)):
        t_video = i / FPS
        t_raw = start + t_video
        t_stream = align.raw_to_stream(al, t_raw)
        phase = timeline.phase_at(tl, t_stream) if t_stream is not None else None
        play = phase in timeline.PLAY_PHASES
        running = t_stream is not None and timeline.clock_running_at(tl, t_stream)
        dets = detector(frame) if play and i % DETECT_EVERY == 0 else None
        box, mode = zoomer.step(t_video, detections=dets, play_phase=play, clock_running=running, bgr=frame)
        box = [float(v) for v in box]
        raw_box = None if zoomer.raw is None else [float(v) for v in zoomer.raw]
        rows.append({'t_video': round(t_video, 1), 't_raw': round(t_raw, 1), 'phase': phase or '',
                     'clock': int(running), 'mode': mode, 'cx': round(box[0], 4), 'cy': round(box[1], 4),
                     'w': round(box[2], 4), 'players': -1 if dets is None else len(dets),
                     'raw': None if raw_box is None else [round(v, 4) for v in raw_box],
                     'level': float(zoomer.level)})
        if i and i % (FPS * 600) == 0:
            log('  analysed %d min' % (i // (FPS * 60)))
    return rows


def plan_lookahead(rows, delay, smoothing=None):
    """Replace each row's box with the look-ahead plan, run as it would be live."""
    planner = LookAhead(delay, fps=FPS, max_zoom=az.Settings.max_zoom, smoothing=smoothing)
    planned = []
    for r in rows:
        planned += planner.push(r['t_video'], r['mode'], r['raw'], r['level'])
    planned += planner.flush()
    for r, (_, _, box) in zip(rows, planned):
        r['cx'], r['cy'], r['w'] = [round(v, 4) for v in box]


def _pixels(cx, cy, w, width, height):
    cw = int(w * width) // 2 * 2
    ch = int(w * height) // 2 * 2
    x = min(max(int(cx * width - cw / 2) // 2 * 2, 0), width - cw)
    y = min(max(int(cy * height - ch / 2) // 2 * 2, 0), height - ch)
    return x, y, cw, ch


def write_commands(path, rows, width, height, fps, box=True):
    times = np.array([r['t_video'] for r in rows])
    boxes = np.array([[r['cx'], r['cy'], r['w']] for r in rows])
    scale = OUT_W / width
    last = None
    with open(path, 'w') as f:
        for i in range(int(len(rows) / FPS * fps)):
            t = i / fps
            box = [np.interp(t, times, boxes[:, k]) for k in range(3)]
            x, y, w, h = _pixels(box[0], box[1], box[2], width, height)
            mode = rows[min(int(t * FPS), len(rows) - 1)]['mode']
            state = (x, y, w, h, mode)
            if state == last:
                continue
            last = state
            if not box:
                f.write('%.4f crop@zoom w %d, crop@zoom h %d, crop@zoom x %d, crop@zoom y %d;\n' % (t, w, h, x, y))
                continue
            f.write('%.4f crop@zoom w %d, crop@zoom h %d, crop@zoom x %d, crop@zoom y %d, '
                    'drawbox@box x %d, drawbox@box y %d, drawbox@box w %d, drawbox@box h %d, '
                    'drawbox@box color %s;\n' % (
                        t, w, h, x, y, round(x * scale), round(y * scale), round(w * scale),
                        round(h * scale), COLOURS[mode]))


def run(args, game, pth, log):
    work = os.path.join(args.data, 'work')
    out_dir = os.path.join(work, 'renders')
    os.makedirs(out_dir, exist_ok=True)
    tl = timeline.load(pth['timeline'])
    al = align.load(pth['align'])
    width, height, fps, raw_duration = video.probe(pth['raw'])
    start, duration = _range(tl, al, args, raw_duration)
    pre = min(args.preroll, start)
    start, duration = start - pre, duration + pre
    # The auto-zoom's per-step decisions (before the look-ahead plan) are saved,
    # so the plan can be re-run without analysing the video again (--replan).
    steps = getattr(args, 'steps', None)
    if steps and getattr(args, 'replan', False) and os.path.exists(steps):
        with open(steps) as f:
            rows = json.load(f)
        log('%s: replanning from %s' % (game, steps))
    else:
        detector = Detector(args.model, log=log)
        log('%s: raw %.0f-%.0f s, detector on %s' % (game, start, start + duration, detector.providers[0]))
        rows = analyse(pth['raw'], start, duration, tl, al, detector, log)
        if steps:
            with open(steps, 'w') as f:
                json.dump(rows, f)
    if args.lookahead > 0:
        plan_lookahead(rows, args.lookahead)
    for r in rows:
        del r['raw'], r['level']
    base = os.path.join(out_dir, game + args.suffix)
    with open(base + '.csv', 'w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    modes = {}
    for r in rows:
        modes[r['mode']] = modes.get(r['mode'], 0) + 1
    log('  modes: %s' % ', '.join('%s %.0f%%' % (m, 100.0 * n / len(rows)) for m, n in sorted(modes.items())))

    with tempfile.TemporaryDirectory() as tmp:
        cmd_path = os.path.join(tmp, 'crop.cmd')
        write_commands(cmd_path, rows, width, height, fps)
        graph = ('[0:v]sendcmd=f=%s,split[a][b];'
                 '[a]crop@zoom=w=%d:h=%d:x=0:y=0,scale=%d:%d:flags=lanczos,setsar=1[z];'
                 '[b]scale=%d:%d,drawbox@box=x=0:y=0:w=%d:h=%d:color=gray:t=5[o];'
                 '[o][z]vstack[v]' % (cmd_path, width, height, OUT_W, OUT_H, OUT_W, OUT_H, OUT_W, OUT_H))
        subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-ss', str(start), '-t', str(duration),
                        '-i', pth['raw'], '-filter_complex', graph, '-map', '[v]', '-map', '0:a?', '-ss', str(pre),
                        '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '24', '-c:a', 'aac',
                        '-b:a', '128k', base + '.mp4'], check=True)
    log('  wrote %s.mp4' % base)
