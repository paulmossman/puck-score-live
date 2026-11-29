"""Re-render the feedback clips and compare them with the full-game renders.

work/clips.csv lists the moments from the feedback (game, start, end, what),
in the full renders' video time (as watched in work/renders/<game>.mp4). For
each clip this renders the current auto-zoom (with --lookahead), then writes
work/renders/clips/<n>-<game>-<tag>.mp4: the full render's zoomed picture on
the left ("Before") and the new one on the right, both labelled. The new
render with the crop box on the original is kept beside it
(<game>-clip<n>-<tag>.mp4 in work/renders/).

New feedback moments go in clips.csv, so each round is checked against all of
them.
"""

import argparse
import csv
import os
import subprocess

import cv2
import numpy as np

from . import align, render, timeline, video

PREROLL = 30.0


def seconds(text):
    t = 0.0
    for part in text.split(':'):
        t = t * 60 + float(part)
    return t


def full_render_start(pth):
    """Where the full render of this game starts, in raw seconds."""
    tl = timeline.load(pth['timeline'])
    al = align.load(pth['align'])
    raw_duration = video.probe(pth['raw'])[3]
    return render._range(tl, al, argparse.Namespace(start=None, duration=None), raw_duration)[0]


def _label(path, text):
    img = np.zeros((44, 12 + 17 * len(text), 4), np.uint8)
    img[:, :, 3] = 170
    cv2.putText(img, text, (10, 31), cv2.FONT_HERSHEY_SIMPLEX, 0.85, (255, 255, 255, 255), 2, cv2.LINE_AA)
    cv2.imwrite(path, img)


def run(args, paths, log):
    work = os.path.join(args.data, 'work')
    out_dir = os.path.join(work, 'renders', 'clips')
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(work, 'clips.csv')) as f:
        clips = list(csv.DictReader(f))
    after = 'After: %g s look-ahead' % args.lookahead if args.lookahead else 'After: no look-ahead'
    _label(os.path.join(out_dir, 'before.png'), 'Before')
    _label(os.path.join(out_dir, 'after.png'), after)
    for n, clip in enumerate(clips, 1):
        if args.only and n not in args.only:
            continue
        game = clip['game']
        pth = paths(args.data, game)
        start, end = seconds(clip['start']), seconds(clip['end'])
        offset = full_render_start(pth)
        log('clip %d: %s %s-%s  %s' % (n, game, clip['start'], clip['end'], clip['what']))
        suffix = '-clip%d-%s' % (n, args.tag)
        steps = os.path.join(work, 'renders', '%s-clip%d.steps.json' % (game, n))
        render.run(argparse.Namespace(data=args.data, model=args.model, start=offset + start,
                                      duration=end - start, suffix=suffix, lookahead=args.lookahead,
                                      preroll=PREROLL, steps=steps, replan=args.replan), game, pth, log)
        new = os.path.join(work, 'renders', game + suffix + '.mp4')
        full = os.path.join(work, 'renders', game + '.mp4')
        out = os.path.join(out_dir, '%d-%s-%s.mp4' % (n, game, args.tag))
        bottom = 'crop=1280:720:0:720,scale=960:540'
        subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-y',
                        '-ss', str(start), '-t', str(end - start), '-i', full, '-i', new,
                        '-i', os.path.join(out_dir, 'before.png'), '-i', os.path.join(out_dir, 'after.png'),
                        '-filter_complex',
                        '[0:v]%s[a];[1:v]%s[b];[a][2:v]overlay=8:8[a2];[b][3:v]overlay=8:8[b2];'
                        '[a2][b2]hstack[v]' % (bottom, bottom),
                        '-map', '[v]', '-map', '1:a?', '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '22',
                        '-c:a', 'aac', '-shortest', out], check=True)
        log('  wrote %s' % out)
