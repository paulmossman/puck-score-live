#!/usr/bin/env python3
"""Offline prototype: auto-zoom on the play while the camera is held still.

Reads a recording, finds the players on the ice while the phone isn't panning,
and renders a "virtual camera" that crops and scales towards the play. When the
phone pans (or nothing is moving for a while) it eases back to the full frame.

Run it with --debug to judge it: the original is on top, with the crop box
(yellow = auto-zoom active, red = panning/settling), and the result below.

    .venv/bin/python3 bin/autozoom_prototype.py ~/Desktop/11-15-1080p.mov \
        --start 10:00 --duration 120 --debug

--analyse-only --log run.csv skips rendering and writes per-step numbers, for
tuning thresholds.

How it works, and the knobs to tune:
  1. FFmpeg decodes a small 320x180 colour copy at --analysis-fps.
  2. Panning: phase correlation measures how far the whole picture shifted,
     since the previous step (--pan-shift, for 2 steps in a row) and since the
     camera last settled (--drift-shift, for 3 steps in a row, which catches
     slow drift). Either one means "panning": the
     background model restarts, and zoom stays off until the camera has been
     still for --still-seconds.
  3. Players: OpenCV's MOG2 background subtractor finds moving blobs. A blob
     counts only if its feet (bottom centre) are on the ice, which is the bright,
     unsaturated part of the background, and it isn't too big (--max-blob).
     That drops spectators in front of the glass, whose feet aren't on the ice.
  4. Target box: the 10th-90th percentile extent of those blobs, padded,
     made 16:9, no tighter than --max-zoom. A dead band ignores small changes.
     With no players moving for --idle-seconds (a stoppage), the target is the
     full frame.
  5. Smoothing: two exponential stages (so moves ease in and out), with
     zoom-out faster than zoom-in, and a maximum pan speed.
  6. The crop path is written as FFmpeg sendcmd commands, interpolated to the
     output frame rate, and rendered with crop -> scale, as the live pipeline
     would do it.

Uses numpy, opencv-python-headless and the ffmpeg/ffprobe on PATH. Nothing
here is used by the app.
"""

import argparse
import csv
import json
import math
import os
import subprocess
import sys
import tempfile

import cv2
import numpy as np

AW, AH = 320, 180  # Analysis resolution.


def parse_time(text):
    """'90', '1:30' or '1:02:03' -> seconds."""
    seconds = 0.0
    for part in str(text).split(':'):
        seconds = seconds * 60 + float(part)
    return seconds


def probe(path):
    out = subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
         '-show_entries', 'stream=width,height,r_frame_rate',
         '-of', 'json', path],
        check=True, capture_output=True, text=True).stdout
    stream = json.loads(out)['streams'][0]
    num, den = stream['r_frame_rate'].split('/')
    return int(stream['width']), int(stream['height']), float(num) / float(den)


def analysis_frames(args):
    cmd = ['ffmpeg', '-v', 'error', '-ss', str(args.start)]
    if args.duration:
        cmd += ['-t', str(args.duration)]
    cmd += ['-i', args.input, '-an',
            '-vf', 'fps=%g,scale=%d:%d,format=bgr24' % (args.analysis_fps, AW, AH),
            '-f', 'rawvideo', '-']
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    size = AW * AH * 3
    try:
        while True:
            data = proc.stdout.read(size)
            if len(data) < size:
                break
            yield np.frombuffer(data, dtype=np.uint8).reshape(AH, AW, 3)
    finally:
        proc.stdout.close()
        proc.wait()


def fit_box(cx, cy, w, min_w):
    """A 16:9 box (cx, cy, w) in analysis coordinates, inside the frame."""
    w = min(max(w, min_w), AW)
    h = w * AH / AW
    x = min(max(cx - w / 2, 0), AW - w)
    y = min(max(cy - h / 2, 0), AH - h)
    return [x + w / 2, y + h / 2, w]


def ice_mask(background):
    """Bright, unsaturated pixels of the background: the ice (and maybe some walls)."""
    hsv = cv2.cvtColor(background, cv2.COLOR_BGR2HSV)
    ice = ((hsv[:, :, 2] > 150) & (hsv[:, :, 1] < 60)).astype(np.uint8)
    # Close small gaps (lines, logos, puck marks) so they still count as ice.
    return cv2.morphologyEx(ice, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))


class VirtualCamera:
    """Turns small BGR frames into a smoothed crop box (cx, cy, w), analysis coords."""

    def __init__(self, args):
        self.args = args
        self.dt = 1.0 / args.analysis_fps
        self.min_w = AW / args.max_zoom
        self.window = cv2.createHanningWindow((AW, AH), cv2.CV_32F)
        self.full = [AW / 2, AH / 2, float(AW)]
        self.target = list(self.full)
        self.stage1 = list(self.full)
        self.box = list(self.full)
        self.prev = None
        self.ref = None
        self.still_steps = 0
        self.idle_steps = 0
        self.shift_steps = 0
        self.drift_steps = 0
        self.ice = None
        self.stats = {'steps': 0, 'active': 0, 'pans': 0}
        self._restart_background()

    def _restart_background(self):
        history = int(self.args.history_seconds * self.args.analysis_fps)
        self.bgsub = cv2.createBackgroundSubtractorMOG2(
            history=history, varThreshold=self.args.var_threshold, detectShadows=False)
        self.ice = None

    def step(self, bgr):
        a = self.args
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
        if self.prev is None:
            self.prev = self.ref = gray
        (dx, dy), _ = cv2.phaseCorrelate(self.prev, gray, self.window)
        (rx, ry), _ = cv2.phaseCorrelate(self.ref, gray, self.window)
        shift, drift = math.hypot(dx, dy), math.hypot(rx, ry)
        # Debounced: a single jolt (or players fooling the correlation) isn't a pan.
        self.shift_steps = self.shift_steps + 1 if shift > a.pan_shift else 0
        self.drift_steps = self.drift_steps + 1 if drift > a.drift_shift else 0
        panning = self.shift_steps >= 2 or self.drift_steps >= 3
        self.prev = gray

        was_active = self.still_steps >= a.still_seconds * a.analysis_fps
        if panning:
            self.stats['pans'] += int(was_active)
            self.still_steps = 0
            self.ref = gray
            self._restart_background()
        else:
            self.still_steps += 1
        active = self.still_steps >= a.still_seconds * a.analysis_fps

        fg = self.bgsub.apply(bgr)
        blobs = []
        if active:
            if self.ice is None or self.still_steps % int(a.analysis_fps) == 0:
                self.ice = ice_mask(self.bgsub.getBackgroundImage())
            blobs = self._players(fg)

        if not active:
            self.target = list(self.full)
        elif blobs:
            self.idle_steps = 0
            boxes = np.array(blobs, dtype=np.float32)
            x0 = np.percentile(boxes[:, 0], 10)
            x1 = np.percentile(boxes[:, 0] + boxes[:, 2], 90)
            y0 = np.percentile(boxes[:, 1], 10)
            y1 = np.percentile(boxes[:, 1] + boxes[:, 3], 90)
            w = max((x1 - x0) * a.padding, (y1 - y0) * a.padding * AW / AH)
            new = fit_box((x0 + x1) / 2, (y0 + y1) / 2, w, self.min_w)
            tx, ty, tw = self.target
            if (abs(new[0] - tx) > a.deadband * tw or abs(new[1] - ty) > a.deadband * tw
                    or abs(new[2] - tw) > a.deadband * tw):
                self.target = new
        else:
            self.idle_steps += 1
            if self.idle_steps >= a.idle_seconds * a.analysis_fps:
                self.target = list(self.full)

        if panning:
            # The phone is moving anyway: don't crop a moving picture.
            self.stage1 = list(self.full)
            self.box = list(self.full)
        else:
            self.stage1 = self._approach(self.stage1, self.target, 1.0)
            self.box = self._approach(self.box, self.stage1, 0.5)

        self.stats['steps'] += 1
        self.stats['active'] += int(active)
        info = {'shift': round(shift, 2), 'drift': round(drift, 2), 'panning': int(panning),
                'active': int(active), 'players': len(blobs)}
        return list(self.box), active, info

    def _players(self, fg):
        """Moving blobs whose feet are on the ice: (x, y, w, h) each."""
        a = self.args
        fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
        fg = cv2.dilate(fg, np.ones((3, 3), np.uint8))
        count, _, stats, _ = cv2.connectedComponentsWithStats(fg)
        max_area = a.max_blob * AW * AH
        blobs = []
        for x, y, w, h, area in stats[1:count]:
            if area < a.min_blob or area > max_area:
                continue
            fx = x + w // 2
            fy = min(y + h, AH - 1)
            if self.ice[max(fy - 2, 0):fy + 1, max(fx - 1, 0):fx + 2].any():
                blobs.append((x, y, w, h))
        return blobs

    def _approach(self, current, target, scale):
        a = self.args
        tau_w = (a.zoom_out_tau if target[2] > current[2] else a.zoom_in_tau) * scale
        k_w = 1 - math.exp(-self.dt / tau_w)
        k_p = 1 - math.exp(-self.dt / (a.pan_tau * scale))
        max_move = a.max_pan_speed * AW * self.dt
        dx = float(np.clip((target[0] - current[0]) * k_p, -max_move, max_move))
        dy = float(np.clip((target[1] - current[1]) * k_p, -max_move, max_move))
        w = current[2] + (target[2] - current[2]) * k_w
        return fit_box(current[0] + dx, current[1] + dy, w, self.min_w)


def to_pixels(box, width, height):
    """Analysis (cx, cy, w) -> even-aligned (x, y, w, h) in source pixels."""
    w = box[2] * width / AW
    h = w * height / width
    x = box[0] * width / AW - w / 2
    y = box[1] * height / AH - h / 2
    w = int(w) // 2 * 2
    h = int(h) // 2 * 2
    x = min(max(int(x) // 2 * 2, 0), width - w)
    y = min(max(int(y) // 2 * 2, 0), height - h)
    return x, y, w, h


def write_commands(path, boxes, actives, args, width, height, fps, out_w):
    """sendcmd file: crop (and debug box) per output frame, interpolated."""
    times = np.arange(len(boxes)) / args.analysis_fps
    arr = np.array(boxes)
    frames = int(len(boxes) / args.analysis_fps * fps)
    scale = out_w / width
    last = None
    with open(path, 'w') as f:
        for i in range(frames):
            t = i / fps
            box = [np.interp(t, times, arr[:, k]) for k in range(3)]
            x, y, w, h = to_pixels(box, width, height)
            act = actives[min(int(t * args.analysis_fps), len(actives) - 1)]
            state = (x, y, w, h, act)
            if state == last:
                continue
            last = state
            cmds = ['crop@zoom w %d' % w, 'crop@zoom h %d' % h,
                    'crop@zoom x %d' % x, 'crop@zoom y %d' % y]
            if args.debug:
                cmds += ['drawbox@box x %d' % round(x * scale), 'drawbox@box y %d' % round(y * scale),
                         'drawbox@box w %d' % round(w * scale), 'drawbox@box h %d' % round(h * scale),
                         'drawbox@box color %s' % ('yellow' if act else 'red')]
            f.write('%.4f %s;\n' % (t, ', '.join(cmds)))


def render(args, cmd_path, width, height, out_w, out_h):
    zoom = ('[a]crop@zoom=w=%d:h=%d:x=0:y=0,scale=%d:%d:flags=lanczos,setsar=1[z]'
            % (width, height, out_w, out_h))
    if args.debug:
        graph = ('[0:v]sendcmd=f=%s,split[a][b];%s;'
                 '[b]scale=%d:%d,drawbox@box=x=0:y=0:w=%d:h=%d:color=red:t=4[o];'
                 '[o][z]vstack[v]' % (cmd_path, zoom, out_w, out_h, out_w, out_h))
    else:
        graph = '[0:v]sendcmd=f=%s,null[a];%s;[z]null[v]' % (cmd_path, zoom)
    cmd = ['ffmpeg', '-v', 'error', '-stats', '-y', '-ss', str(args.start)]
    if args.duration:
        cmd += ['-t', str(args.duration)]
    cmd += ['-i', args.input, '-filter_complex', graph, '-map', '[v]', '-map', '0:a?',
            '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20', '-c:a', 'copy',
            args.output]
    subprocess.run(cmd, check=True)


def main():
    p = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    p.add_argument('input')
    p.add_argument('-o', '--output', help='default: <input>-autozoom.mp4 in the current folder')
    p.add_argument('--start', default='0', type=parse_time, help='seconds or m:ss')
    p.add_argument('--duration', default=None, type=parse_time, help='seconds or m:ss; default: to the end')
    p.add_argument('--debug', action='store_true', help='stacked: original with crop box above the result')
    p.add_argument('--analyse-only', action='store_true', help="don't render")
    p.add_argument('--log', help='write per-step analysis to this CSV file')
    p.add_argument('--out-size', default='1280x720')
    p.add_argument('--analysis-fps', type=float, default=10)
    p.add_argument('--max-zoom', type=float, default=1.7)
    p.add_argument('--pan-shift', type=float, default=0.8,
                   help='shift per step (analysis pixels) that means panning')
    p.add_argument('--drift-shift', type=float, default=2.5,
                   help='shift since the camera settled (analysis pixels) that means it moved')
    p.add_argument('--still-seconds', type=float, default=2.0)
    p.add_argument('--history-seconds', type=float, default=5.0, help='background model memory')
    p.add_argument('--var-threshold', type=float, default=25, help='MOG2 sensitivity (lower = more)')
    p.add_argument('--min-blob', type=int, default=6, help='analysis pixels')
    p.add_argument('--max-blob', type=float, default=0.02, help='fraction of the frame')
    p.add_argument('--idle-seconds', type=float, default=3.0)
    p.add_argument('--padding', type=float, default=1.3, help='box size relative to the players')
    p.add_argument('--deadband', type=float, default=0.12, help='fraction of crop width')
    p.add_argument('--pan-tau', type=float, default=0.8, help='seconds')
    p.add_argument('--zoom-in-tau', type=float, default=1.5, help='seconds')
    p.add_argument('--zoom-out-tau', type=float, default=0.5, help='seconds')
    p.add_argument('--max-pan-speed', type=float, default=0.5, help='frame widths per second')
    args = p.parse_args()

    if not args.output:
        args.output = os.path.splitext(os.path.basename(args.input))[0] + '-autozoom.mp4'
    width, height, fps = probe(args.input)
    out_w, out_h = (int(v) for v in args.out_size.split('x'))

    camera = VirtualCamera(args)
    boxes, actives, rows = [], [], []
    for frame in analysis_frames(args):
        box, active, info = camera.step(frame)
        boxes.append(box)
        actives.append(active)
        if args.log:
            x, y, w, h = to_pixels(box, width, height)
            rows.append(dict(t=round(len(rows) / args.analysis_fps + args.start, 2),
                             zoom=round(width / w, 2), x=x, y=y, **info))
        if len(boxes) % int(args.analysis_fps * 60) == 0:
            print('Analysed %d min' % (len(boxes) // int(args.analysis_fps * 60)), file=sys.stderr)
    if not boxes:
        sys.exit('No frames decoded')
    s = camera.stats
    print('Analysed %.0f s: auto-zoom active %.0f%% of the time, %d pans detected'
          % (s['steps'] / args.analysis_fps, 100.0 * s['active'] / s['steps'], s['pans']))
    if args.log:
        with open(args.log, 'w', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        print('Wrote %s' % args.log)
    if args.analyse_only:
        return

    with tempfile.TemporaryDirectory() as tmp:
        cmd_path = os.path.join(tmp, 'crop.cmd')
        write_commands(cmd_path, boxes, actives, args, width, height, fps, out_w)
        render(args, cmd_path, width, height, out_w, out_h)
    print('Wrote %s' % args.output)


if __name__ == '__main__':
    main()
