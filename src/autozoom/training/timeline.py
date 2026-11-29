"""Read the game timeline from a livestream recording's overlay.

The overlay this app draws has the game clock at the top centre and the phase
("Period 1", "Warmup", ...) at the bottom left. From a recording of the stream
(e.g. downloaded from YouTube) this works out:

  - when the clock was running: read once a second (Tesseract), it goes down
    by a second each second while running, and stays put (or jumps, for the
    operator's adjustments) while stopped;
  - the phase at each moment, by OCR (Tesseract) every few seconds.

Clock stops are stoppages; clock starts are (roughly, after the operator's
reaction time) puck drops. Times are in seconds of the stream recording; see
align.py to map them onto the raw recording.

Only the overlay areas are read: no names or images are kept.
"""

import concurrent.futures
import json
import re
import subprocess

import numpy as np

from . import video

SAMPLE_FPS = 2
# Overlay boxes at 1280x720 (the overlay scales with the frame, so scale these too).
CLOCK_BOX = (560, 8, 160, 52)    # x, y, w, h
PHASE_BOX = (5, 668, 180, 46)
PHASES = ['Warmup', 'Period 1', 'Period 2', 'Period 3', 'OT', 'Flood', 'Final', 'Shootout']
PLAY_PHASES = {'Period 1', 'Period 2', 'Period 3', 'OT'}
OCR_EVERY = 10  # seconds


def _filters():
    cw, ch = CLOCK_BOX[2], CLOCK_BOX[3]
    pw, ph = PHASE_BOX[2], PHASE_BOX[3]
    width = max(cw, pw)
    return ('[0:v]fps=%d,scale=1280:720,format=gray,split[a][b];'
            '[a]crop=%d:%d:%d:%d,pad=%d:%d[c];'
            '[b]crop=%d:%d:%d:%d,pad=%d:%d[p];'
            '[c][p]vstack' % (SAMPLE_FPS, cw, ch, CLOCK_BOX[0], CLOCK_BOX[1], width, ch,
                              pw, ph, PHASE_BOX[0], PHASE_BOX[1], width, ph)), width, ch + ph


def _ocr(image, whitelist=None, psm=7):
    """Tesseract on a white-on-dark overlay crop."""
    big = np.kron(255 - image, np.ones((3, 3), dtype=np.uint8))  # dark text, 3x size
    header = b'P5 %d %d 255\n' % (big.shape[1], big.shape[0])
    cmd = ['tesseract', 'stdin', 'stdout', '--psm', str(psm)]
    if whitelist:
        cmd += ['-c', 'tessedit_char_whitelist=' + whitelist]
    out = subprocess.run(cmd, input=header + big.tobytes(), capture_output=True).stdout
    return out.decode('utf-8', 'replace').strip()


def _phase_name(text):
    text = re.sub(r'\s+', ' ', text).strip().lower()
    for name in PHASES:
        if name.lower() in text:
            return name
    match = re.search(r'period\s*([123])', text)
    if match:
        return 'Period ' + match.group(1)
    return None


def _segments(flags, times, min_seconds):
    """[(start, end)] runs of True lasting at least min_seconds."""
    runs, start = [], None
    for flag, t in zip(flags, times):
        if flag and start is None:
            start = t
        elif not flag and start is not None:
            if t - start >= min_seconds:
                runs.append([round(start, 2), round(t, 2)])
            start = None
    if start is not None and times[-1] - start >= min_seconds:
        runs.append([round(start, 2), round(times[-1], 2)])
    return runs


def _seconds(reading):
    match = re.fullmatch(r'(\d{1,2}):(\d{2})', reading)
    if not match or int(match.group(2)) > 59:
        return None
    return int(match.group(1)) * 60 + int(match.group(2))


def extract(path, progress=None):
    filters, width, height = _filters()
    ch = CLOCK_BOX[3]
    clock_crops, phases_raw = [], []
    for i, frame in enumerate(video.frames(path, width, height, filters)):
        t = i / SAMPLE_FPS
        if i % SAMPLE_FPS == 0:
            clock_crops.append(frame[:ch, :CLOCK_BOX[2]].copy())
        if i % (OCR_EVERY * SAMPLE_FPS) == 0:
            phases_raw.append((t, _phase_name(_ocr(frame[ch:, :PHASE_BOX[2]]))))
        if progress and i % (600 * SAMPLE_FPS) == 0 and i:
            progress('%s: %d min' % (path, t // 60))
    if not clock_crops:
        raise SystemExit('No frames read from %s' % path)

    # Read the clock once a second (in parallel: Tesseract is the slow part).
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        readings = list(pool.map(lambda crop: _ocr(crop, whitelist='0123456789:'), clock_crops))
    values = [_seconds(r) for r in readings]
    clock_reads = [[float(i), r] for i, r in enumerate(readings) if values[i] is not None]

    # Running: the clock went down by about a second since the previous second,
    # in at least 3 of the 5 one-second steps around this one.
    ticked = [False] * len(values)
    for i in range(1, len(values)):
        a, b = values[i - 1], values[i]
        ticked[i] = a is not None and b is not None and 0 < a - b <= 2
    running = []
    for i in range(len(values)):
        window = ticked[max(i - 2, 0):i + 3]
        running.append(sum(window) >= 3)
    times = [float(i) for i in range(len(values))]
    clock_running = _segments(running, times, min_seconds=3)

    # Phases: majority of the OCR readings around each one, then runs.
    names = [name for _, name in phases_raw]
    smoothed = []
    for i in range(len(names)):
        window = [n for n in names[max(i - 2, 0):i + 3] if n]
        smoothed.append(max(set(window), key=window.count) if window else None)
    phases = []
    for (t, _), name in zip(phases_raw, smoothed):
        if phases and phases[-1][2] == name:
            phases[-1][1] = round(t + OCR_EVERY, 1)
        else:
            phases.append([round(t, 1), round(t + OCR_EVERY, 1), name])

    return {
        'source': path,
        'duration': float(len(values)),
        'clock_running': clock_running,
        'phases': phases,
        'clock_readings': clock_reads,
    }


def save(timeline, path):
    with open(path, 'w') as f:
        json.dump(timeline, f, indent=1)


def load(path):
    with open(path) as f:
        return json.load(f)


def phase_at(timeline, t):
    for start, end, name in timeline['phases']:
        if start <= t < end:
            return name
    return None


def clock_running_at(timeline, t):
    return any(start <= t < end for start, end in timeline['clock_running'])
