"""Plan the auto-zoom with look-ahead: the output is delayed, so the framing
for each moment can be chosen knowing the next few seconds.

AutoZoom.step() runs on the live (undelayed) frames and records, each step,
the mode and the framing it wants right then (AutoZoom.raw, unsmoothed; None
means "hold"). LookAhead collects these and, once a step is `delay` seconds
old, decides its framing from what came before and after it:

  - anticipate: each moment is shown with the framing wanted a moment later,
            so the box arrives with the play instead of chasing it.
  - smooth: a centred (Hann-weighted) average over the steps either side,
            which is smooth without lagging. So the zoom-out after a whistle
            starts as the whistle blows, not when the clock is stopped.
  - faceoff: zoom in as the faceoff gets ready (AutoZoom's level); a locked
            faceoff framing is held exactly. In the last few seconds before the
            puck drop (known, thanks to the delay), the framing shown is held
            through the drop (no creeping in on the players); afterwards, the
            smoothing eases into following the play.
            (FACEOFF_CAP below 1 zooms in only part of the way until then.)
  - pans:   when the phone is about to pan, ease out to the full frame so it's
            there when the pan starts; after a pan, the smoothing eases back in.

Live: push() each analysed step; it returns the steps that are now `delay`
seconds old, with their box. Offline: push() everything, then flush().
Python 3.9 compatible: this runs inside the app.
"""

import math

FULL = [0.5, 0.5, 1.0]
HOLD_MODES = ('panning', 'off')     # full frame
FACEOFF_MODES = ('faceoff', 'locked')
FOLLOW_MODES = ('play', 'settling')
FACEOFF_CAP = 1.0                   # how far a faceoff zooms in before the drop is in sight
# "Never cut the play": the output is made to contain the framing wanted around
# each moment, averaged over this many seconds either side (the framing wanted
# at a single step jitters with each detection, and that jitter would show).
CONTAIN_HALF = 1.0                  # seconds (0: the step's own framing; None: off)
MAX_MOVE = 1.0                      # most the box moves, frame widths per second...
MAX_ZOOM_CHANGE = 0.6               # ... and changes size
# How smoothly to follow. The framing wanted at each step jumps around with
# each set of detections (a player missed for a moment, or counting a bit more
# or less), which made the 'responsive' output "breathe" (zoom in and out) and
# surge. 'steady' holds each edge at its widest over a short window and eases
# the zoom more slowly than the position: about half the jerkiness and zoom
# swings, without cutting off more of the play.
#   envelope:  seconds either side: each edge held at its widest over this window (0: off)
#   post_tau:  final two-stage ease of the position, seconds per stage (0: off)
#   zoom_tau:  ... and of the zoom (crop width)
#   limit_target: apply the speed limits (MAX_MOVE, MAX_ZOOM_CHANGE) to the
#              target before the final ease. (Applied to the eased output, as
#              'responsive' does, the two together move much slower than the
#              limits: a zoom-out before a pan could arrive late.)
PROFILES = {
    'steady': {'envelope': 0.4, 'post_tau': 0.3, 'zoom_tau': 0.4, 'limit_target': True},
    'responsive': {'envelope': 0.0, 'post_tau': 0.2, 'zoom_tau': 0.2, 'limit_target': False},   # the earlier behaviour
}
SMOOTHING = 'steady'


def _fit(box, min_w):
    box = list(box)
    cx, cy, w = box
    w = min(max(w, min_w), 1.0)
    return [min(max(cx, w / 2), 1 - w / 2), min(max(cy, w / 2), 1 - w / 2), w]


def _lerp(a, b, f):
    return [x + (y - x) * f for x, y in zip(a, b)]


def _contain(box, inner):
    """The smallest box (same aspect) holding both `box` and `inner`."""
    x0 = min(box[0] - box[2] / 2, inner[0] - inner[2] / 2)
    x1 = max(box[0] + box[2] / 2, inner[0] + inner[2] / 2)
    y0 = min(box[1] - box[2] / 2, inner[1] - inner[2] / 2)
    y1 = max(box[1] + box[2] / 2, inner[1] + inner[2] / 2)
    w = max(x1 - x0, y1 - y0)
    return [(x0 + x1) / 2, (y0 + y1) / 2, w]


class LookAhead(object):
    def __init__(self, delay, fps=10.0, max_zoom=2.5, smoothing=None):
        self.fps = fps
        self.min_w = 1.0 / max_zoom
        self.ahead = int(round(delay * fps))          # steps held back
        profile = PROFILES[smoothing or SMOOTHING]
        self.post_tau, zoom_tau = profile['post_tau'], profile['zoom_tau']
        self.lead = int(round((min(0.15 * delay, 0.5) + 2 * self.post_tau) * fps))   # anticipation (+ the final ease's lag)
        self.zoom_lead = int(round((min(0.15 * delay, 0.5) + 2 * zoom_tau) * fps))
        self.half = int(round(min(0.5 * delay, 2.0) * fps))
        self.envelope = int(round(profile['envelope'] * fps))
        self.limit_target = profile['limit_target']
        self.limited = None    # the last speed-limited target (limit_target)
        self.k_move = 1 - math.exp(-1.0 / (fps * self.post_tau)) if self.post_tau > 0 else 1.0
        self.k_zoom = 1 - math.exp(-1.0 / (fps * zoom_tau)) if zoom_tau > 0 else 1.0
        # Before a pan: ease out to the full frame over `ramp` seconds, ending
        # `ramp_early` before the pan (the final ease lags behind); shorter
        # if the slower ease leaves less of the look-ahead for it.
        self.ramp_early = 5 * max(self.post_tau, zoom_tau)
        self.ramp = max(min(0.6 * delay, 2.5, delay - self.ramp_early - 0.1), 0.5)
        self.ramp_in = 1.2                             # ... and back in after one
        self.hold = int(round(min(delay, 3.0) * fps))  # faceoff framing frozen this long before the drop
        self.max_move = MAX_MOVE / fps
        self.max_zoom_change = MAX_ZOOM_CHANGE / fps
        self.last = None       # the last box output
        self.eased = None      # the final ease's first stage
        self.frozen = None     # the faceoff framing held until the drop
        # Steps kept: times, modes and held framings (raw with holds filled in).
        self.base = 0          # absolute index of the first kept step
        self.t, self.mode, self.held, self.level = [], [], [], []
        self.next_out = 0      # absolute index of the next step to output

    # -- input ----------------------------------------------------------------
    def push(self, t, mode, raw, level=1.0):
        """Add a step (AutoZoom's mode, raw and level). Returns [(t, mode, box)]
        for the steps now ready."""
        prev = self.held[-1] if self.held else FULL
        self.t.append(t)
        self.mode.append(mode)
        self.level.append(level)
        self.held.append(list(FULL) if mode in HOLD_MODES else (list(raw) if raw is not None else prev))
        out = []
        while self.next_out + self.ahead < self.base + len(self.t):
            out.append(self._output(self.next_out))
            self.next_out += 1
        self._trim()
        return out

    def flush(self):
        """The remaining steps (end of the stream: less look-ahead at the very end)."""
        out = []
        while self.next_out < self.base + len(self.t):
            out.append(self._output(self.next_out))
            self.next_out += 1
        return out

    def _trim(self):
        keep_from = self.next_out - self.half - max(self.lead, self.zoom_lead) - self.envelope - 1
        drop = keep_from - self.base
        if drop > 500:
            del self.t[:drop], self.mode[:drop], self.held[:drop], self.level[:drop]
            self.base += drop

    # -- planning -------------------------------------------------------------
    def _led(self, i):
        """The framing wanted a moment after step i (within the same mode)."""
        n = len(self.t)
        k = i - self.base
        if self.mode[k] in HOLD_MODES:
            return list(FULL)
        if self.mode[k] in FACEOFF_MODES:
            return _lerp(FULL, self.held[k], min(self.level[k], FACEOFF_CAP))
        def ahead(steps):
            j = k
            while j + 1 < min(k + steps + 1, n) and self.mode[j + 1] == self.mode[k]:
                j += 1
            return self._enveloped(j)
        box = ahead(self.lead)
        if self.zoom_lead != self.lead:
            # The zoom eases more slowly, so it looks further ahead: keep the
            # position from `lead` and take the size from `zoom_lead`.
            box[2] = ahead(self.zoom_lead)[2]
        return box

    def _enveloped(self, k):
        """held[k], or with an envelope: the box holding the widest edges over the
        steps around k in the same mode (so a player missed for a moment
        doesn't shrink the framing)."""
        if not self.envelope:
            return list(self.held[k])
        boxes = [self.held[j] for j in range(max(k - self.envelope, 0), min(k + self.envelope + 1, len(self.t)))
                 if self.mode[j] == self.mode[k]]
        x0 = min(b[0] - b[2] / 2 for b in boxes)
        x1 = max(b[0] + b[2] / 2 for b in boxes)
        y0 = min(b[1] - b[2] / 2 for b in boxes)
        y1 = max(b[1] + b[2] / 2 for b in boxes)
        return [(x0 + x1) / 2, (y0 + y1) / 2, max(x1 - x0, y1 - y0)]

    def _smoothed(self, k):
        """Centred, Hann-weighted average of the led boxes around step k (kept index)."""
        n = len(self.t)
        total, acc = 0.0, [0.0, 0.0, 0.0]
        for j in range(max(k - self.half, 0), min(k + self.half + 1, n)):
            w = 0.5 + 0.5 * math.cos(math.pi * (j - k) / (self.half + 1))
            box = self._led(self.base + j)
            total += w
            for d in range(3):
                acc[d] += w * box[d]
        return [a / total for a in acc]

    def _wanted(self, k):
        """The framing wanted around step k (play steps, Hann-averaged over CONTAIN_HALF)."""
        half = int(round(CONTAIN_HALF * self.fps))
        total, acc = 0.0, [0.0, 0.0, 0.0]
        for j in range(max(k - half, 0), min(k + half + 1, len(self.t))):
            if self.mode[j] not in FOLLOW_MODES:
                continue
            w = 0.5 + 0.5 * math.cos(math.pi * (j - k) / (half + 1))
            total += w
            for d in range(3):
                acc[d] += w * self.held[j][d]
        return [a / total for a in acc] if total else list(self.held[k])

    def _drop_ahead(self, k):
        """Is the puck dropped (the clock restarted) within the hold time after step k?"""
        for j in range(k + 1, min(k + self.hold + 1, len(self.t))):
            if self.mode[j] in ('drop', 'play'):
                return True
            if self.mode[j] not in FACEOFF_MODES:
                return False
        return False

    def _output(self, i):
        k = i - self.base
        n = len(self.t)
        t, mode = self.t[k], self.mode[k]
        if mode in HOLD_MODES:
            self.last, self.eased, self.frozen, self.limited = list(FULL), list(FULL), None, list(FULL)
            return t, mode, list(FULL)
        if mode not in FACEOFF_MODES + ('drop',):
            self.frozen = None
        if mode == 'drop':
            box = list(self.frozen or self.last or self.held[k])   # hold through the drop
        elif mode in FACEOFF_MODES and self.frozen is not None:
            box = list(self.frozen)
        elif mode == 'locked':
            box = list(self.held[k])
            if self._drop_ahead(k):
                self.frozen = list(box)
        else:
            box = self._smoothed(k)
            if mode == 'faceoff' and self._drop_ahead(k):
                self.frozen = list(box)                 # the drop is coming: hold this framing
            # About to pan: ease out to the full frame.
            for j in range(k + 1, n):
                dt = self.t[j] - t
                if dt > self.ramp + self.ramp_early:
                    break
                if self.mode[j] == 'panning':
                    # 0 at ramp seconds before; 1 a little before the pan (the final ease lags)
                    f = min(max(1 - (dt - self.ramp_early) / self.ramp, 0.0), 1.0)
                    f = f * f * (3 - 2 * f)
                    box = [b + (full - b) * f for b, full in zip(box, FULL)]
                    break
            # Just after a pan: ease in from the full frame.
            for j in range(k - 1, -1, -1):
                dt = t - self.t[j]
                if dt > self.ramp_in:
                    break
                if self.mode[j] == 'panning':
                    f = dt / self.ramp_in           # 0 at the pan, 1 ramp_in seconds after
                    f = f * f * (3 - 2 * f)
                    box = [full + (b - full) * f for b, full in zip(box, FULL)]
                    break
        if mode in FOLLOW_MODES and CONTAIN_HALF is not None:
            box = _contain(box, self._wanted(k))        # smoothing may add room, never cut the play
        box = _fit(box, self.min_w)
        if self.last is not None:                       # no jumps (e.g. into the faceoff, out of a drop)
            limits = (self.max_move, self.max_move, self.max_zoom_change)
            ref = self.limited if self.limit_target and self.limited is not None else self.last
            box = [p + min(max(b - p, -m), m) for p, b, m in zip(ref, box, limits)]
            box = _fit(box, self.min_w)
        self.limited = list(box)
        if (self.k_move < 1 or self.k_zoom < 1) and self.last is not None:   # ease in and out of every change
            ks = (self.k_move, self.k_move, self.k_zoom)
            self.eased = [e + (b - e) * k_e for e, b, k_e in zip(self.eased, box, ks)]
            box = _fit([l + (e - l) * k_e for l, e, k_e in zip(self.last, self.eased, ks)], self.min_w)
        elif self.eased is None:
            self.eased = list(box)
        self.last = box
        return t, mode, box
