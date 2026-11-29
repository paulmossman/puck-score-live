"""Find where a stream recording sits within its raw recording.

The phone records the raw video and streams the same pictures, so the stream
recording (with the overlay) is the raw video shifted in time, possibly with
jumps where the stream reconnected. Both are reduced to a "motion energy"
signal (mean frame-to-frame change, at 10 fps, with the overlay rows cropped
off), and cross-correlated: globally first, then in 10-minute windows to catch
jumps.

The result maps stream time -> raw time: raw = stream + offset, per window.
"""

import json
import os

import numpy as np

from . import video

FPS = 10
W, H = 160, 90
TOP, BOTTOM = 11, 80   # rows kept (the overlay is at the top and bottom)
WINDOW = 600           # seconds
SEARCH = 30            # seconds either side of the global offset, per window


def motion_energy(path, progress=None):
    filters = '[0:v]fps=%d,scale=%d:%d' % (FPS, W, H)
    prev, energy = None, []
    for i, frame in enumerate(video.frames(path, W, H, filters)):
        band = frame[TOP:BOTTOM].astype(np.float32)
        energy.append(0.0 if prev is None else float(np.abs(band - prev).mean()))
        prev = band
        if progress and i and i % (FPS * 1200) == 0:
            progress('%s: %d min' % (path, i // (FPS * 60)))
    return np.log1p(np.array(energy, dtype=np.float32))


def _norm(x):
    x = x - x.mean()
    sd = x.std()
    return x / sd if sd > 0 else x


def _xcorr_peak(a, b, lags):
    """Best lag (in samples) such that a[i + lag] ~ b[i], among `lags`."""
    best, best_score = None, -np.inf
    for lag in lags:
        lo = max(0, -lag)
        hi = min(len(b), len(a) - lag)
        if hi - lo < FPS * 60:
            continue
        score = float(np.dot(_norm(a[lo + lag:hi + lag]), _norm(b[lo:hi])) / (hi - lo))
        if score > best_score:
            best, best_score = lag, score
    return best, best_score


def _cached_energy(path, cache, progress):
    if cache and os.path.exists(cache):
        return np.load(cache)
    energy = motion_energy(path, progress)
    if cache:
        np.save(cache, energy)
    return energy


def _window_full_search(raw, seg):
    """Best lag for one window over every possible lag (FFT), with its score."""
    n = 1 << int(np.ceil(np.log2(len(raw) + len(seg))))
    corr = np.fft.irfft(np.fft.rfft(_norm(raw), n) * np.conj(np.fft.rfft(_norm(seg), n)), n)
    lag = int(np.argmax(corr[:len(raw) - len(seg)]))
    return lag, float(np.dot(_norm(raw[lag:lag + len(seg)]), _norm(seg)) / len(seg))


def align(raw_path, stream_path, progress=None, cache_prefix=None):
    raw = _cached_energy(raw_path, cache_prefix and cache_prefix + '-raw.npy', progress)
    stream = _cached_energy(stream_path, cache_prefix and cache_prefix + '-stream.npy', progress)
    # Global: FFT cross-correlation over all lags.
    n = 1 << int(np.ceil(np.log2(len(raw) + len(stream))))
    corr = np.fft.irfft(np.fft.rfft(_norm(raw), n) * np.conj(np.fft.rfft(_norm(stream), n)), n)
    max_lag = len(raw) - FPS * 60
    candidates = np.concatenate([corr[:max_lag], corr[n - FPS * 600:]])
    lags = np.concatenate([np.arange(max_lag), np.arange(-FPS * 600, 0)])
    global_lag = int(lags[int(np.argmax(candidates))])

    offsets = []
    step = WINDOW * FPS
    for start in range(0, len(stream), step):
        seg = stream[start:start + step]
        if len(seg) < FPS * 120:
            break
        window_lags = range(global_lag - SEARCH * FPS, global_lag + SEARCH * FPS + 1)
        best, score = _xcorr_peak(raw[start:], seg, [lag for lag in window_lags if start + lag >= 0])
        if best is None or score < 0.8:
            # Not near the global offset (e.g. the stream reconnected): search everywhere.
            lag, full_score = _window_full_search(raw, seg)
            if best is None or full_score > score:
                best, score = lag - start, full_score
        if best is None:
            continue
        offsets.append([start / FPS, min(start + step, len(stream)) / FPS,
                        round(best / FPS, 2), round(score, 3)])
    return {'raw': raw_path, 'stream': stream_path,
            'global_offset': round(global_lag / FPS, 2), 'offsets': _split_jumps(raw, stream, offsets)}


def _split_jumps(raw, stream, offsets, piece=60):
    """A window that straddles a jump (stream reconnect) matches neither offset
    well: re-check it a minute at a time against its neighbours' offsets."""
    out = []
    for i, (start, end, offset, score) in enumerate(offsets):
        neighbours = sorted({o[2] for o in offsets[max(i - 1, 0):i + 2] if o[3] >= MIN_SCORE})
        if score >= MIN_SCORE or len(neighbours) < 2:
            out.append([start, end, offset, score])
            continue
        t = start
        while t < end:
            a, b = int(t * FPS), int(min(t + piece, end) * FPS)
            seg = stream[a:b]
            lags = [int(round(n * FPS)) + d for n in neighbours for d in range(-5, 6)]
            best, sc = _xcorr_peak(raw[a:], seg, [lag for lag in lags if a + lag >= 0]) \
                if len(seg) >= FPS * 60 else (None, -1)
            if best is not None:
                out.append([t, min(t + piece, end), round(best / FPS, 2), round(sc, 3)])
            t += piece
    return out


def save(result, path):
    with open(path, 'w') as f:
        json.dump(result, f, indent=1)


def load(path):
    with open(path) as f:
        return json.load(f)


MIN_SCORE = 0.8


def _offset_at(alignment, t):
    """The offset for stream time t: its window's if that matched well, else the
    nearest well-matched window's."""
    good = [o for o in alignment['offsets'] if o[3] >= MIN_SCORE]
    for start, end, offset, _ in good:
        if start <= t < end:
            return offset
    if not good:
        return alignment['global_offset']
    return min(good, key=lambda o: min(abs(t - o[0]), abs(t - o[1])))[2]


def stream_to_raw(alignment, t):
    return t + _offset_at(alignment, t)


def raw_to_stream(alignment, t):
    for start, end, offset, score in alignment['offsets']:
        if score >= MIN_SCORE and start <= t - offset < end:
            return t - offset
    return None  # not in the stream (or not reliably aligned)
