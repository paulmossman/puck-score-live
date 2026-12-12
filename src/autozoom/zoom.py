"""Auto-zoom: decides which part of the frame to show.

Pure logic, no video I/O, so the live app and the offline renderer share it.
Call step() about 10 times a second with a small frame (BGR, or grey) and,
when available, the detector's output (every step or every few steps).
It returns the crop box as (cx, cy, w) fractions of the frame (the crop has the
frame's aspect ratio, so h = w in frame fractions) and the current mode:

  off       not a game period (Warmup, intermission, ...): full frame
  panning   the phone is moving: full frame
  settling  the phone just stopped: full frame for a moment
  play      clock running: follow the play
  whistle   clock just stopped: zoom out to the full frame
  faceoff   clock stopped: zoom in as the faceoff gets ready
  locked    faceoff ready: hold the framing until the puck drops
  drop      clock just restarted (puck drop): still holding, briefly

Each step also records `raw`: the framing wanted right now, before any
smoothing (None: hold), and `level`: in a faceoff, how ready it is (0..1, how
far to zoom in towards `raw`). With a stream delay, LookAhead (lookahead.py) plans
the output from these, knowing the next few seconds. Without one, step()'s own
box is used: changes are acted on after a dwell time and eased in.

Follow the play: players (and goalies) are tracked; each counts more when it
is moving and when other players are close to it (a puck battle is two or
three players together). The box covers the players that count most, minus
anyone far from the rest, with a margin on the side the play is heading. Near
the end boards, that edge of the box is pinned just past the boards (or at the
frame edge, when the corner is beyond it), and the box zooms from the other
side.

Faceoff: after the whistle, zoom out. Then watch for the faceoff getting
ready: players gathering near a still official and stopping. By default
(Settings.faceoff_zoom 'confident') it stays zoomed out until the faceoff is
clearly about to happen: the official crouches, or at least four players are
gathered at the official and all standing still for a couple of seconds. Then
it zooms in, centred on the official, and locks the framing until the puck
drops; widens it if a player leaves it, but never zooms further in; and lets
go if the players start moving again. ('gradual', the earlier behaviour, zooms
in step by step as the players gather.) With look-ahead, LookAhead shows none
of this until the puck drop is in sight: it stays on the full frame, then
zooms in on the faceoff framing just before the drop.

Python 3.9 compatible: this runs inside the app.
"""

import math

import cv2
import numpy as np

AW, AH = 320, 180  # the small frame size step() expects
PLAYER, GOALIE, REFEREE = 0, 1, 2
FULL = [0.5, 0.5, 1.0]


class Settings(object):
    max_zoom = 2.5
    still_seconds = 1.5        # after a pan, before zooming (without look-ahead)
    pan_shift = 0.8            # px (at 320x180) per step, for 2 steps: panning
    drift_shift = 2.5          # px since settling, for 3 steps: the phone moved
    track_memory = 1.5         # seconds a lost track is remembered
    edge_memory = 4.0          # ... if it was lost at the frame edge, or in a crowd (hidden behind others)
    idle_seconds = 4.0         # no players: back to full frame
    bench_seconds = 8.0        # a skater who hasn't moved this long during play: bench or stands
    # Play framing
    pad_bodies = 0.5           # margin all round, in body heights
    lead_seconds = 0.6         # margin ahead: where the group will be this much later
    outlier = 2.5              # drop players this many times the median distance from the action...
    outlier_bodies = 4.0       # ... and more than this many body heights from it
    corner_reach = 2.5         # play this close (body heights) to the end boards pins that edge
    corner_margin = 0.015      # frame widths shown past the boards
    # Stoppage and faceoff
    whistle_seconds = 2.0      # after the clock stops: full frame
    faceoff_radius = 3.5       # players this close (body heights) to the official/each other: the group
    faceoff_players = 6        # this many players gathered: fully gathered
    still_speed = 0.8          # body heights per second: standing still (allowing for box jitter)
    ready_lock = 0.9           # readiness held for lock_seconds locks the framing...
    lock_seconds = 1.5
    lock_max_w = 0.75          # ... if it's at least this zoomed in
    unlock_w = 0.9             # a lock widened past this is let go
    leave_bodies = 1.5         # a locked player this far (body heights) outside it has left the faceoff
    crouch_ratio = 0.82        # official's height below this share of standing: crouching
    drop_hold = 1.0            # seconds to hold after the clock restarts
    # How a stoppage zooms in:
    #   'confident': stay on the full frame until the faceoff is clearly about to
    #                happen (official crouching, or the players gathered and
    #                standing still), then zoom in and hold.
    #   'gradual':   the earlier behaviour: zoom in step by step as the players
    #                gather (readiness), which moves around when they drift.
    faceoff_zoom = 'confident'
    confident_min_stoppage = 8.0   # seconds after the whistle before a faceoff can lock
    confident_players = 4          # players gathered at the official...
    confident_still_seconds = 2.0  # ... all standing still this long
    confident_release = 1.5        # most locked players moving again this long: not a faceoff after all
    # Smoothing without look-ahead
    dwell = 1.0                # a new target must last this long
    dwell_widen = 0.4          # ... unless it's wider (players leaving the box)
    deadband = 0.10            # target changes smaller than this (of crop width) are ignored
    faceoff_deadband = 0.2
    pan_tau = 0.7
    zoom_in_tau = 1.4
    zoom_out_tau = 0.45
    max_pan_speed = 0.45       # frame widths per second


class Track(object):
    _next = 1

    def __init__(self, det, t):
        self.id = Track._next
        Track._next += 1
        self.cls = det.cls
        self.x, self.y, self.w, self.h = det.x, det.y, det.w, det.h
        self.vx = self.vy = 0.0
        self.seen = t
        self.first = t
        self.still_since = t
        self.heights = [(t, det.h)]
        self.crowded = False
        self.votes = [0.0, 0.0, 0.0]
        self.votes[det.cls] = 1.0
        self.crouch_since = None

    @property
    def bottom(self):
        return self.y + self.h / 2

    def speed(self):
        """Body heights per second."""
        return math.hypot(self.vx, self.vy) / max(self.h, 1e-3)

    def standing_height(self):
        """A typical recent height (a high percentile, so one odd box doesn't count)."""
        return float(np.percentile([h for _, h in self.heights], 75))

    def update(self, det, t):
        dt = max(t - self.seen, 1e-3)
        a = 0.5
        self.vx = (1 - a) * self.vx + a * (det.x - self.x) / dt
        self.vy = (1 - a) * self.vy + a * (det.bottom - self.bottom) / dt
        self.x, self.y, self.w, self.h = det.x, det.y, det.w, det.h
        self.seen = t
        self.heights = [(tt, h) for tt, h in self.heights if t - tt <= 4.0] + [(t, det.h)]
        # Class: a vote over recent detections (one odd detection doesn't flip it).
        self.votes = [v * 0.9 for v in self.votes]
        self.votes[det.cls] += 1.0
        self.cls = int(np.argmax(self.votes))
        if self.speed() > 0.6:
            self.still_since = t

    def at_edge(self):
        return self.x - self.w / 2 < 0.03 or self.x + self.w / 2 > 0.97 or self.bottom > 0.95


class Tracker(object):
    def __init__(self, settings):
        self.s = settings
        self.tracks = []

    def reset(self):
        self.tracks = []

    def update(self, dets, t):
        unmatched = list(dets)
        for track in sorted(self.tracks, key=lambda tr: -tr.seen):
            best, best_d = None, None
            for det in unmatched:
                d = math.hypot(det.x - track.x, det.bottom - track.bottom) / max(track.h, det.h, 1e-3)
                if d < 1.5 and (best_d is None or d < best_d):
                    best, best_d = det, d
            if best is not None:
                track.update(best, t)
                unmatched.remove(best)
        for det in unmatched:
            self.tracks.append(Track(det, t))
        for tr in self.tracks:
            if tr.seen == t:
                tr.crowded = any(o is not tr and o.seen == t and
                                 math.hypot(o.x - tr.x, o.bottom - tr.bottom) < 2 * max(tr.h, o.h)
                                 for o in self.tracks)
        self.tracks = [tr for tr in self.tracks
                       if t - tr.seen <= (self.s.edge_memory if tr.at_edge() or tr.crowded
                                          else self.s.track_memory)]

    def current(self, t):
        return [tr for tr in self.tracks if t - tr.first >= 0.2 or t - tr.seen < 0.01]


def _fit(cx, cy, w, min_w):
    """A box (cx, cy, w) with the frame's aspect ratio, inside the frame."""
    w = min(max(w, min_w), 1.0)
    cx = min(max(cx, w / 2), 1 - w / 2)
    cy = min(max(cy, w / 2), 1 - w / 2)
    return [cx, cy, w]


def _extent(tracks):
    return (min(tr.x - tr.w / 2 for tr in tracks), max(tr.x + tr.w / 2 for tr in tracks),
            min(tr.y - tr.h / 2 for tr in tracks), max(tr.bottom for tr in tracks))


def _lerp(a, b, f):
    return [x + (y - x) * f for x, y in zip(a, b)]


class Rink(object):
    """Where the ice (with the white boards) ends, from the colour of a still frame."""

    def __init__(self):
        self.ice = None

    def reset(self):
        self.ice = None

    def update(self, small_bgr):
        hsv = cv2.cvtColor(small_bgr, cv2.COLOR_BGR2HSV)
        ice = ((hsv[:, :, 2] > 140) & (hsv[:, :, 1] < 60)).astype(np.float32)
        self.ice = ice if self.ice is None else 0.8 * self.ice + 0.2 * ice

    def _edge_at(self, x, y, step):
        """Walk from x along the row band at y in direction step (-1/+1) to where the ice ends."""
        rows = self.ice[max(int(y * AH) - 3, 0):min(int(y * AH) + 3, AH)]
        if rows.size == 0:
            return None
        profile = rows.mean(axis=0) > 0.3
        col = min(max(int(x * AW), 0), AW - 1)
        last_ice, gap = None, 0
        while 0 <= col < AW:
            if profile[col]:
                last_ice, gap = col, 0
            else:
                gap += 1
                if gap > 0.05 * AW and last_ice is not None:
                    break
            col += step
        if last_ice is None:
            return None
        if (step < 0 and last_ice <= 1) or (step > 0 and last_ice >= AW - 2):
            return 0.0 if step < 0 else 1.0       # the ice runs off the frame
        return (last_ice + (0 if step < 0 else 1)) / float(AW)

    def end_boards(self, x, feet, step):
        """Where the ice ends beyond x, going left (-1) or right (+1), across the
        rows where the group's feet are (the corner boards curve, so the
        outermost row decides); None before the first frame."""
        if self.ice is None:
            return None
        found = [self._edge_at(x, y, step) for y in np.arange(min(feet), max(feet) + 0.001, 0.03)]
        found = [e for e in found if e is not None]
        if not found:
            return None
        return min(found) if step < 0 else max(found)


class AutoZoom(object):
    def __init__(self, settings=None, fps=10.0):
        self.s = settings or Settings()
        self.dt = 1.0 / fps
        self.min_w = 1.0 / self.s.max_zoom
        self.window = cv2.createHanningWindow((AW, AH), cv2.CV_32F)
        self.tracker = Tracker(self.s)
        self.rink = Rink()
        self.full = list(FULL)
        self.reset()

    def reset(self):
        self.prev = self.ref = None
        self.shift_steps = self.drift_steps = 0
        self.still_since = None
        self.target = list(self.full)
        self.candidate = None
        self.candidate_since = None
        self.stage1 = list(self.full)
        self.box = list(self.full)
        self.mode = 'off'
        self.raw = list(self.full)
        self.clock_was_running = None
        self.clock_changed = None
        self.last_players = None
        self.locked = None
        self.locked_ids = set()
        self.ready_since = None
        self.moving_since = None
        self.level = 1.0               # faceoff: how far to zoom in towards `raw` (0: full frame)
        self.tracker.reset()
        self.rink.reset()

    # -- pan detection --------------------------------------------------------
    def _panning(self, gray):
        g = gray.astype(np.float32)
        if self.prev is None:
            self.prev = self.ref = g
            return False
        (dx, dy), _ = cv2.phaseCorrelate(self.prev, g, self.window)
        (rx, ry), _ = cv2.phaseCorrelate(self.ref, g, self.window)
        self.prev = g
        self.shift_steps = self.shift_steps + 1 if math.hypot(dx, dy) > self.s.pan_shift else 0
        self.drift_steps = self.drift_steps + 1 if math.hypot(rx, ry) > self.s.drift_shift else 0
        panning = self.shift_steps >= 2 or self.drift_steps >= 3
        if panning:
            self.ref = g
        return panning

    # -- play -----------------------------------------------------------------
    def _play_target(self, tracks, t):
        s = self.s
        skaters = [tr for tr in tracks if tr.cls != REFEREE and
                   (tr.cls == GOALIE or t - tr.still_since < s.bench_seconds)]
        if not skaters:
            return None
        weights = []
        for tr in skaters:
            near = sum(1 for o in skaters if o is not tr and
                       math.hypot(o.x - tr.x, o.bottom - tr.bottom) < 3 * max(tr.h, o.h))
            moving = min(tr.speed() / 2.0, 1.0)
            # (players moving count more, but not so much that skaters arriving
            # outweigh a battle along the boards)
            weights.append((0.6 + 0.4 * moving) * (1 + near))
        top = max(weights)
        chosen = [(tr, w) for tr, w in zip(skaters, weights) if w >= 0.35 * top]
        body = float(np.median([tr.h for tr, _ in chosen]))
        # Leave out anyone far from the action (the weighted centre of the group).
        total = sum(w for _, w in chosen)
        ax = sum(tr.x * w for tr, w in chosen) / total
        ay = sum(tr.bottom * w for tr, w in chosen) / total
        dist = [math.hypot(tr.x - ax, tr.bottom - ay) for tr, _ in chosen]
        if len(chosen) >= 4:
            limit = max(s.outlier * float(np.median(dist)), s.outlier_bodies * body)
            chosen = [c for c, d in zip(chosen, dist) if d <= limit]
        group = [tr for tr, _ in chosen]
        self.last_group = group            # (for debugging)

        x0, x1, y0, y1 = _extent(group)
        pad = s.pad_bodies * body
        bx0, bx1 = x0 - pad, x1 + pad
        y0, y1 = y0 - pad, y1 + pad * 0.5
        # Margin on the side the play is heading.
        vx = sum(tr.vx * w for tr, w in chosen) / sum(w for _, w in chosen)
        ahead = vx * s.lead_seconds
        if ahead > 0:
            bx1 += ahead
        else:
            bx0 += ahead
        # Near the end boards: pin that edge just past them.
        pin_left = pin_right = None
        feet = [tr.bottom for tr in group]
        edge = self.rink.end_boards(x0, feet, -1)
        if edge is not None and x0 - edge < s.corner_reach * body:
            pin_left = max(edge - s.corner_margin, 0.0)
        edge = self.rink.end_boards(x1, feet, +1)
        if edge is not None and edge - x1 < s.corner_reach * body:
            pin_right = min(edge + s.corner_margin, 1.0)
        if pin_left is not None and pin_right is not None:
            pin_left = pin_right = None            # both ends in reach: not a corner
        if pin_left is not None:
            bx0 = pin_left
        if pin_right is not None:
            bx1 = pin_right
        w = min(max(bx1 - bx0, y1 - y0, self.min_w), 1.0)
        if pin_left is not None:
            cx = pin_left + w / 2
        elif pin_right is not None:
            cx = pin_right - w / 2
        else:
            cx = (bx0 + bx1) / 2
        return _fit(cx, (y0 + y1) / 2, w, self.min_w)

    # -- faceoff --------------------------------------------------------------
    def _faceoff(self, tracks, t):
        """(box, readiness 0..1, crouching, members) for the faceoff being set up, or None.

        The faceoff is the densest cluster of players. It's centred on an
        official in that cluster (the one who'll drop the puck), or on the
        cluster itself if no official is found there (the detector can miss
        one who's crouched among the players)."""
        s = self.s
        players = [tr for tr in tracks if tr.cls == PLAYER]
        goalies = [tr for tr in tracks if tr.cls == GOALIE]
        refs = [tr for tr in tracks if tr.cls == REFEREE]
        if len(players) < 2:
            return None

        typical = float(np.median([tr.h for tr in players]))

        def around(c):
            # (in the smaller of this one's height and a typical player's, so a
            # big player near the camera doesn't reach across the ice)
            radius = s.faceoff_radius * min(c.h, typical)
            return [tr for tr in players if tr is not c and math.hypot(tr.x - c.x, tr.bottom - c.bottom) < radius]

        best_ref, ref_group = None, []
        for ref in refs:
            group = around(ref)
            if len(group) > len(ref_group):
                best_ref, ref_group = ref, group
        best_player, player_group = None, []
        for p in players:
            group = around(p) + [p]
            if len(group) > len(player_group):
                best_player, player_group = p, group
        if best_ref is not None and len(ref_group) >= len(player_group) - 1:
            group, official = ref_group, best_ref
        else:
            group, official = player_group, None
        if len(group) < 2:
            return None
        gx = float(np.mean([tr.x for tr in group]))
        gy = float(np.mean([tr.bottom for tr in group]))
        cx = official.x if official is not None else gx

        gathered = min(len(group) / float(s.faceoff_players), 1.0)
        still = sum(1 for tr in group if tr.speed() < s.still_speed) / float(len(group))
        if official is not None:
            centred = 1.0 if abs(official.x - gx) < 2 * official.h else 0.6
            official_still = 1.0 if t - official.still_since >= 0.7 else 0.6
        else:
            centred, official_still = 1.0, 0.8
        readiness = gathered * still * centred * official_still
        crouching = False
        if official is not None:
            # Crouching: noticeably shorter than standing, for a moment, once the players are set.
            if official.h < s.crouch_ratio * official.standing_height() and t - official.first > 1.5:
                if official.crouch_since is None:
                    official.crouch_since = t
            else:
                official.crouch_since = None
            crouching = (official.crouch_since is not None and t - official.crouch_since >= 0.3
                         and readiness >= 0.5 and official_still == 1.0)

        members = group + ([official] if official is not None else [])
        x0, x1, y0, y1 = _extent(members)
        body = float(np.median([tr.h for tr in group]))
        pad = s.pad_bodies * body
        half = max(cx - x0, x1 - cx) + pad
        bx0, bx1 = cx - half, cx + half
        y0, y1 = y0 - pad, y1 + pad * 0.5
        for g in goalies:   # the goalie, if it's an end-zone faceoff
            if math.hypot(g.x - cx, g.bottom - gy) < 2.5 * s.faceoff_radius * body:
                bx0, bx1 = min(bx0, g.x - g.w / 2 - pad), max(bx1, g.x + g.w / 2 + pad)
                y0, y1 = min(y0, g.y - g.h / 2 - pad), max(y1, g.bottom + pad * 0.5)
        w = max(bx1 - bx0, y1 - y0)
        return _fit((bx0 + bx1) / 2, (y0 + y1) / 2, w, self.min_w), readiness, crouching, members

    def _widen_lock(self, tracks, t):
        """Players it locked on left the framing: widen it to take them in
        (or let go, if that's nearly the full frame). Only players in view
        count, not remembered positions of ones out of sight."""
        mine = [tr for tr in tracks if tr.id in self.locked_ids and t - tr.seen < 0.3]
        lx0, lx1 = self.locked[0] - self.locked[2] / 2, self.locked[0] + self.locked[2] / 2
        ly0, ly1 = self.locked[1] - self.locked[2] / 2, self.locked[1] + self.locked[2] / 2
        # A player well outside the framing as first locked has left the faceoff
        # (changing position, or going to the bench): stop following him rather
        # than widen after him.
        o = self.locked_first
        ox0, ox1, oy0, oy1 = o[0] - o[2] / 2, o[0] + o[2] / 2, o[1] - o[2] / 2, o[1] + o[2] / 2
        left = False
        for tr in list(mine):
            out = max(ox0 - (tr.x - tr.w / 2), (tr.x + tr.w / 2) - ox1, oy0 - (tr.y - tr.h / 2), tr.bottom - oy1)
            if out > self.s.leave_bodies * tr.h:
                self.locked_ids.discard(tr.id)
                mine.remove(tr)
                left = True
        if left:
            # Shrink back to the players still in the faceoff (never tighter than first locked).
            lx0, lx1, ly0, ly1 = ox0, ox1, oy0, oy1
            self.locked = list(o)
        if not mine:
            return
        x0, x1, y0, y1 = _extent(mine)
        if x0 >= lx0 and x1 <= lx1 and y0 >= ly0 and y1 <= ly1:
            return
        nx0, nx1 = min(lx0, x0 - 0.01), max(lx1, x1 + 0.01)
        ny0, ny1 = min(ly0, y0 - 0.01), max(ly1, y1 + 0.01)
        self.locked = _fit((nx0 + nx1) / 2, (ny0 + ny1) / 2, max(nx1 - nx0, ny1 - ny0), self.min_w)
        if self.locked[2] > self.s.unlock_w:
            self.locked = None

    # -- choosing -------------------------------------------------------------
    def _choose(self, t, clock_running):
        """The mode, and the framing it wants right now before any smoothing
        (None: hold the current framing)."""
        s = self.s
        tracks = self.tracker.current(t)
        if any(tr.cls != REFEREE for tr in tracks):
            self.last_players = t
        since_change = t - self.clock_changed if self.clock_changed is not None else 1e9
        self.level = 1.0
        if clock_running is False:
            if since_change < s.whistle_seconds:
                self.locked = self.ready_since = None
                return 'whistle', list(self.full)
            confident = s.faceoff_zoom == 'confident'
            if self.locked is not None:
                self._widen_lock(tracks, t)
            if self.locked is not None and confident and self._lock_moving(tracks, t):
                self.locked = self.ready_since = None
            if self.locked is not None:
                return 'locked', list(self.locked)
            face = self._faceoff(tracks, t)
            if face is None:
                self.ready_since = None
                self.level = 0.0
                return 'faceoff', list(self.full)
            box, readiness, crouching, members = face
            if confident:
                return self._confident_faceoff(t, since_change, box, readiness, crouching, members)
            if readiness >= s.ready_lock:
                if self.ready_since is None:
                    self.ready_since = t
            else:
                self.ready_since = None
            ready = crouching or (self.ready_since is not None and t - self.ready_since >= s.lock_seconds)
            if ready and box[2] <= s.lock_max_w:
                self.locked = self.locked_first = box
                self.locked_ids = set(tr.id for tr in members)
                return 'locked', list(box)
            self.level = min(max((readiness - 0.2) / 0.5, 0.0), 1.0)
            return 'faceoff', box
        if clock_running and self.mode in ('faceoff', 'locked', 'drop') and since_change < s.drop_hold:
            return 'drop', list(self.locked) if self.locked is not None else None
        self.locked = self.ready_since = None
        if self.last_players is not None and t - self.last_players > s.idle_seconds:
            return 'play', list(self.full)
        return 'play', self._play_target(tracks, t)

    def _confident_faceoff(self, t, since_change, box, readiness, crouching, members):
        """faceoff_zoom 'confident': full frame until the faceoff is clearly
        about to happen, then lock."""
        s = self.s
        self.level = 0.0
        players = [tr for tr in members if tr.cls == PLAYER]
        set_up = (len(players) >= s.confident_players and readiness >= s.ready_lock
                  and all(tr.speed() < s.still_speed for tr in players))
        if set_up:
            if self.ready_since is None:
                self.ready_since = t
        else:
            self.ready_since = None
        ready = crouching or (self.ready_since is not None and t - self.ready_since >= s.confident_still_seconds)
        if ready and since_change >= s.confident_min_stoppage and box[2] <= s.lock_max_w:
            self.locked = self.locked_first = box
            self.locked_ids = set(tr.id for tr in members)
            self.moving_since = None
            return 'locked', list(box)
        return 'faceoff', box

    def _lock_moving(self, tracks, t):
        """Have most of the locked players (in view) been moving for a while?"""
        mine = [tr for tr in tracks if tr.id in self.locked_ids and t - tr.seen < 0.3 and tr.cls == PLAYER]
        moving = len(mine) >= 2 and sum(1 for tr in mine if tr.speed() >= self.s.still_speed) > len(mine) / 2
        if not moving:
            self.moving_since = None
            return False
        if self.moving_since is None:
            self.moving_since = t
        return t - self.moving_since >= self.s.confident_release

    # -- smoothing (without look-ahead) -----------------------------------------
    def _approach(self, current, target, scale):
        s = self.s
        tau_w = (s.zoom_out_tau if target[2] > current[2] else s.zoom_in_tau) * scale
        k_w = 1 - math.exp(-self.dt / tau_w)
        k_p = 1 - math.exp(-self.dt / (s.pan_tau * scale))
        limit = s.max_pan_speed * self.dt
        dx = min(max((target[0] - current[0]) * k_p, -limit), limit)
        dy = min(max((target[1] - current[1]) * k_p, -limit), limit)
        w = current[2] + (target[2] - current[2]) * k_w
        return _fit(current[0] + dx, current[1] + dy, w, self.min_w)

    def _propose(self, new, t, deadband, dwell):
        """Commit `new` as the target only once it has differed enough for long enough."""
        if new is None:
            return
        cur = self.target
        differs = (abs(new[0] - cur[0]) > deadband * cur[2] or abs(new[1] - cur[1]) > deadband * cur[2]
                   or abs(new[2] - cur[2]) > deadband * cur[2])
        if not differs:
            self.candidate = None
            return
        if self.candidate is None:
            self.candidate_since = t
        self.candidate = new
        wait = self.s.dwell_widen if new[2] > cur[2] * (1 + deadband) else dwell
        if t - self.candidate_since >= wait:
            self.target = new
            self.candidate = None

    # -- main -----------------------------------------------------------------
    def step(self, t, gray=None, detections=None, play_phase=True, clock_running=None, bgr=None):
        """Advance to time t (seconds). Pass the frame as `bgr` (any size; used
        for pan detection and finding the boards) or just `gray` (AW x AH).
        Returns ((cx, cy, w), mode)."""
        s = self.s
        if not play_phase:
            if self.mode != 'off':
                self.reset()
            self.raw = list(self.full)
            return list(self.full), 'off'

        small = None
        if bgr is not None:
            small = bgr if bgr.shape[:2] == (AH, AW) else cv2.resize(bgr, (AW, AH), interpolation=cv2.INTER_AREA)
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)

        if clock_running is not None and clock_running != self.clock_was_running:
            if self.clock_was_running is not None:
                self.clock_changed = t
            self.clock_was_running = clock_running

        if self._panning(gray):
            self.still_since = None
            self.tracker.reset()
            self.rink.reset()
            self.locked = self.ready_since = None
            self.target = list(self.full)
            self.candidate = None
            self.stage1 = list(self.full)
            self.box = list(self.full)
            self.raw = list(self.full)
            self.mode = 'panning'
            return list(self.box), self.mode
        if self.still_since is None:
            self.still_since = t
        if small is not None:
            self.rink.update(small)
        if detections is not None:
            # Spectators in front of the camera: big, and cut off by the bottom of the frame.
            detections = [d for d in detections if not (d.y + d.h / 2 > 0.93 and d.h > 0.22)]
            self.tracker.update(detections, t)
        if t - self.still_since < s.still_seconds:
            # Not acting yet, but say what we'd frame (the look-ahead planner can use it).
            chosen, self.raw = self._choose(t, clock_running)
            if chosen == 'faceoff' and s.faceoff_zoom == 'confident':
                self.raw = _lerp(self.full, self.raw, self.level)   # stopped play: don't zoom in yet
            self.mode = 'settling'
            return list(self.box), self.mode

        self.mode, self.raw = self._choose(t, clock_running)
        if self.mode == 'play':
            self._propose(self.raw, t, s.deadband, s.dwell)
        elif self.mode == 'whistle':
            self._propose(self.raw, t, s.deadband, s.dwell_widen)
        elif self.mode == 'faceoff':
            self._propose(_lerp(self.full, self.raw, self.level), t, s.faceoff_deadband, 1.0)
        elif self.mode == 'locked':
            self.target = list(self.raw)
            self.candidate = None

        self.stage1 = self._approach(self.stage1, self.target, 1.0)
        self.box = self._approach(self.box, self.stage1, 0.5)
        return list(self.box), self.mode
