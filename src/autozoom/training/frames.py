"""Pick and extract training frames from the raw recordings.

Frames come only from game periods (Period 1-3, OT, from the overlay timeline),
mapped from stream time to raw time. About 40% come from stoppages (clock
stopped), half of those from the few seconds before the clock restarts (the
faceoff set-up and drop); the rest from play. Frames are at least 3 s apart.

Writes work/frames/<game>_<raw seconds>.jpg and work/frames/manifest.csv.
"""

import concurrent.futures
import csv
import os
import random
import subprocess

from . import align, timeline


def _play_periods(tl):
    return [(s, e) for s, e, name in tl['phases'] if name in timeline.PLAY_PHASES]


def candidates(tl):
    """(stream time, kind) candidates every second within game periods."""
    out = []
    for start, end in _play_periods(tl):
        t = start + 1
        while t < end - 1:
            if timeline.clock_running_at(tl, t):
                kind = 'play'
            else:
                restart = min((s for s, _ in tl['clock_running'] if s > t), default=None)
                kind = 'faceoff' if restart is not None and restart - t <= 6 else 'stoppage'
            out.append((t, kind))
            t += 1
    return out


def pick(cands, count, rng):
    by_kind = {}
    for t, kind in cands:
        by_kind.setdefault(kind, []).append(t)
    quota = {'play': int(count * 0.6), 'faceoff': int(count * 0.2)}
    quota['stoppage'] = count - quota['play'] - quota['faceoff']
    chosen = []
    for kind, n in quota.items():
        pool = list(by_kind.get(kind, []))
        rng.shuffle(pool)
        taken = 0
        for t in pool:
            if taken >= n:
                break
            if all(abs(t - other) >= 3 for other, _ in chosen):
                chosen.append((t, kind))
                taken += 1
    return sorted(chosen)


def _extract(raw, t, path):
    if os.path.exists(path):
        return
    subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-ss', '%.2f' % t, '-i', raw,
                    '-frames:v', '1', '-q:v', '2', '-y', path], check=True)


def run(args, paths, games, log):
    out_dir = os.path.join(args.data, 'work', 'frames')
    os.makedirs(out_dir, exist_ok=True)
    rows = []
    jobs = []
    for game in games:
        pth = paths(args.data, game)
        tl = timeline.load(pth['timeline'])
        al = align.load(pth['align'])
        rng = random.Random(game)
        picked = pick(candidates(tl), args.per_game, rng)
        for t_stream, kind in picked:
            t_raw = align.stream_to_raw(al, t_stream)
            if align.raw_to_stream(al, t_raw) is None:
                continue  # poorly aligned here: the play/stoppage label could be wrong
            name = '%s_%07.1f.jpg' % (game, t_raw)
            jobs.append((pth['raw'], t_raw, os.path.join(out_dir, name)))
            rows.append({'frame': name, 'game': game, 't_raw': round(t_raw, 1),
                         't_stream': t_stream, 'phase': timeline.phase_at(tl, t_stream), 'kind': kind})
        log('%s: %d frames' % (game, len(picked)))
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        list(pool.map(lambda job: _extract(*job), jobs))
    with open(os.path.join(out_dir, 'manifest.csv'), 'w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    log('Wrote %d frames to %s' % (len(rows), out_dir))
