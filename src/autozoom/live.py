"""Running the auto-zoom on the app's live stream.

The app (src/app.py) delays its outgoing stream by a few seconds, so the
auto-zoom can see what happens next before it frames each moment:

    phone -> MediaMTX -> tap FFmpeg (-c copy, MPEG-TS) -> DelayLine --+-- now --> LiveFeed -> analysis FFmpeg (960x540, 10 fps)
                                                                      |                          -> AnalysisRunner (detector, AutoZoom, LookAhead)
                                                                      |                          -> CropSender -> zmq -> crop chain
                                                                      +-- delay_sec later --> overlay FFmpeg (crop chain, overlay, outputs)

Everything that changes the stream (overlay text, mute, celebrate audio) is
delayed by the same amount with a StreamScheduler, so it lines up with the
picture.

The crop is sent to the overlay FFmpeg's `zmq` filter: crop_commands() turns
a box into commands for its exact crop chain (crop_chain()). FFmpeg's stdin
command channel only takes about ten commands a second, and each crop update
needs up to eight.

No Flask here, so it can be tested on its own. numpy, OpenCV, ONNX Runtime and
pyzmq are only imported when they're used, so the app starts without them.
Python 3.9 compatible: this runs inside the app.
"""

import bisect
import collections
import heapq
import itertools
import math
import os
import socket
import subprocess
import threading
import time

FULL = (0.5, 0.5, 1.0)
ANALYSIS_WIDTH, ANALYSIS_HEIGHT, ANALYSIS_FPS = 960, 540, 10
DETECT_EVERY = 2           # analysis frames per detection (5 a second)
LOOKAHEAD_MARGIN = 0.5     # seconds: the plan for a frame is ready this long before it's shown
OFF_EASE_SECONDS = 0.35    # turning off: ease out to the full frame (time constant)
CROP_FILTERS = ('crop@zoom', 'scale@zs', 'crop@fine')
MODE_LABELS = {
    'play': 'Following play',
    'settling': 'Settling',
    'whistle': 'Whistle',
    'faceoff': 'Faceoff',
    'locked': 'Faceoff',
    'panning': 'Camera moving',
    'off': 'Off',
}


def _noop(*args):
    pass


# -- delayed actions -----------------------------------------------------------
class StreamScheduler(object):
    """Runs actions at a later time, in order, on one worker thread."""

    def __init__(self, log=None, clock=time.monotonic):
        self.log = log or _noop
        self.clock = clock
        self._heap = []
        self._order = itertools.count()
        self._cv = threading.Condition()
        self._thread = threading.Thread(target=self._run, name='stream-scheduler', daemon=True)
        self._thread.start()

    def call_at(self, due, action, *args):
        with self._cv:
            heapq.heappush(self._heap, (due, next(self._order), action, args))
            self._cv.notify()

    def call_later(self, delay, action, *args):
        self.call_at(self.clock() + delay, action, *args)

    def pending(self):
        with self._cv:
            return len(self._heap)

    def _run(self):
        while True:
            with self._cv:
                while not self._heap or self._heap[0][0] > self.clock():
                    timeout = None if not self._heap else max(self._heap[0][0] - self.clock(), 0.0)
                    self._cv.wait(timeout)
                _, _, action, args = heapq.heappop(self._heap)
            try:
                action(*args)
            except Exception as e:     # one bad action mustn't stop the others
                self.log('Delayed stream action %s failed: %s' % (getattr(action, '__name__', action), e))


# -- the delay line ------------------------------------------------------------
class LiveFeed(object):
    """Hands chunks to a (possibly slow) writer without blocking the caller.
    lag() is how long the oldest waiting chunk has waited; past max_wait, the
    backlog is dropped (the reader recovers at the next keyframe)."""

    def __init__(self, write, log=None, clock=time.monotonic, max_wait=10.0):
        self.write, self.log, self.clock, self.max_wait = write, log or _noop, clock, max_wait
        self._queue = collections.deque()
        self._cv = threading.Condition()
        self._closed = False
        self.dropped = 0
        self._thread = threading.Thread(target=self._run, name='live-feed', daemon=True)
        self._thread.start()

    def put(self, chunk):
        with self._cv:
            if self._closed:
                return
            now = self.clock()
            if self._queue and now - self._queue[0][0] > self.max_wait:
                self.dropped += len(self._queue)
                self._queue.clear()
            self._queue.append((now, chunk))
            self._cv.notify()

    def lag(self):
        with self._cv:
            return self.clock() - self._queue[0][0] if self._queue else 0.0

    def close(self):
        with self._cv:
            self._closed = True
            self._cv.notify()

    def _run(self):
        while True:
            with self._cv:
                while not self._queue and not self._closed:
                    self._cv.wait()
                if self._closed:
                    return
                item = self._queue[0]
            try:
                self.write(item[1])
            except (OSError, ValueError) as e:
                self.log('Auto-zoom analysis feed stopped: %s' % e)
                self.close()
                return
            with self._cv:
                if self._queue and self._queue[0] is item:   # not if the backlog was dropped meanwhile
                    self._queue.popleft()


class DelayLine(object):
    """Reads the tap's stream and passes it on twice: at once to `live` (if
    set; it mustn't block), and `delay` seconds later to a TCP connection to
    the overlay FFmpeg (which listens on `port`). Ends when the source ends,
    closing the connection so the overlay FFmpeg sees the end of the stream."""

    def __init__(self, source, delay, port, log=None, clock=time.monotonic, connect_timeout=15.0,
                 host='127.0.0.1', chunk_size=65536):
        self.source, self.delay, self.port, self.host = source, delay, port, host
        self.log, self.clock, self.connect_timeout, self.chunk_size = log or _noop, clock, connect_timeout, chunk_size
        self.live = None
        self._queue = collections.deque()
        self._cv = threading.Condition()
        self._ended = self._stopped = False
        self._sock = None
        self.buffered = 0
        self._reader = threading.Thread(target=self._read, name='delay-line-read', daemon=True)
        self._writer = threading.Thread(target=self._write, name='delay-line-write', daemon=True)

    def start(self):
        self._reader.start()
        self._writer.start()
        return self

    def stop(self):
        with self._cv:
            self._stopped = True
            self._cv.notify_all()
        self._close_socket()

    def is_alive(self):
        return self._writer.is_alive()

    def _read(self):
        fd = self.source.fileno()
        try:
            while True:
                chunk = os.read(fd, self.chunk_size)
                if not chunk:
                    break
                with self._cv:
                    if self._stopped:
                        return
                    self._queue.append((self.clock() + self.delay, chunk))
                    self.buffered += len(chunk)
                    self._cv.notify_all()
                live = self.live
                if live is not None:
                    live(chunk)
        except (OSError, ValueError) as e:
            self.log('Delay line: reading the stream failed: %s' % e)
        finally:
            with self._cv:
                self._ended = True
                self._cv.notify_all()

    def _connect(self):
        deadline = self.clock() + self.connect_timeout
        while True:
            with self._cv:
                if self._stopped:
                    return False
            try:
                self._sock = socket.create_connection((self.host, self.port), timeout=2.0)
                self._sock.settimeout(10.0)
                return True
            except OSError:
                if self.clock() > deadline:
                    self.log('Delay line: could not connect to the overlay FFmpeg on port %d' % self.port)
                    return False
                time.sleep(0.1)

    def _write(self):
        try:
            while True:
                with self._cv:
                    while not self._stopped:
                        if self._queue and self._queue[0][0] <= self.clock():
                            break
                        if not self._queue and self._ended:
                            return
                        timeout = max(self._queue[0][0] - self.clock(), 0.001) if self._queue else None
                        self._cv.wait(timeout)
                    if self._stopped:
                        return
                    _, chunk = self._queue.popleft()
                    self.buffered -= len(chunk)
                if self._sock is None and not self._connect():
                    return
                self._sock.sendall(chunk)
        except OSError as e:
            with self._cv:
                stopped = self._stopped
            if not stopped:
                self.log('Delay line: sending to the overlay FFmpeg failed: %s' % e)
        finally:
            self._close_socket()

    def _close_socket(self):
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()


def free_port():
    """A free localhost TCP port (another program could take it before it's used)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


# -- the crop ------------------------------------------------------------------
def crop_chain(input_label, output_label, width, height, zmq_port):
    """The overlay FFmpeg's crop stage: the zmq filter that receives the crop
    commands, then an exact (sub-pixel) crop that ends at the camera's
    resolution, so the overlay after it is unchanged. yuv444p so odd offsets
    keep the colour lined up."""
    return ('[{i}]zmq=bind_address=tcp\\\\://127.0.0.1\\\\:{port},format=yuv444p,'
            'crop@zoom=w={w}:h={h}:x=0:y=0:exact=1,scale@zs=w={w}:h={h}:flags=lanczos,'
            'crop@fine=w={w}:h={h}:x=0:y=0:exact=1,setsar=1[{o}]').format(
                i=input_label, o=output_label, w=width, h=height, port=zmq_port)


def crop_commands(box, width, height):
    """The crop chain's settings for a box (cx, cy, w: frame fractions; the
    crop has the frame's shape), as [(filter, option, value)]. A whole-pixel
    crop just around the box, scaled so the box is width x height, then
    cropped at the box's exact position."""
    cx, cy, w = (float(v) for v in box)
    w = min(max(w, 0.05), 1.0)
    cw, ch = w * width, w * height
    x = min(max(cx * width - cw / 2, 0.0), width - cw)
    y = min(max(cy * height - ch / 2, 0.0), height - ch)
    x0, y0 = int(math.floor(x)), int(math.floor(y))
    x1, y1 = min(int(math.ceil(x + cw - 1e-6)), width), min(int(math.ceil(y + ch - 1e-6)), height)
    scale = width / cw
    sw = max(int(math.ceil((x1 - x0) * scale - 1e-6)), width)
    sh = max(int(math.ceil((y1 - y0) * scale - 1e-6)), height)
    fx = min(max(int(round((x - x0) * scale)), 0), sw - width)
    fy = min(max(int(round((y - y0) * scale)), 0), sh - height)
    return [('crop@zoom', 'w', x1 - x0), ('crop@zoom', 'h', y1 - y0),
            ('crop@zoom', 'x', x0), ('crop@zoom', 'y', y0),
            ('scale@zs', 'w', sw), ('scale@zs', 'h', sh),
            ('crop@fine', 'x', fx), ('crop@fine', 'y', fy)]


def interpolate(times, boxes, t):
    """The box at time t, from planned (time, box) points (times ascending).
    Holds the first/last box outside them."""
    if not times:
        return None
    i = bisect.bisect_right(times, t)
    if i == 0:
        return boxes[0]
    if i == len(times):
        return boxes[-1]
    t0, t1 = times[i - 1], times[i]
    f = (t - t0) / (t1 - t0) if t1 > t0 else 1.0
    return tuple(a + (b - a) * f for a, b in zip(boxes[i - 1], boxes[i]))


class ZmqCommands(object):
    """Sends filter commands to an FFmpeg zmq filter (a REP socket) without
    waiting: a DEALER socket, replies drained as they come."""

    def __init__(self, port, log=None):
        import zmq
        self.zmq, self.log = zmq, log or _noop
        self.context = zmq.Context.instance()
        self.socket = self.context.socket(zmq.DEALER)
        self.socket.setsockopt(zmq.LINGER, 0)
        self.socket.setsockopt(zmq.IMMEDIATE, 1)   # don't queue commands before FFmpeg is there
        self.socket.setsockopt(zmq.SNDHWM, 200)
        self.socket.connect('tcp://127.0.0.1:%d' % port)
        self.failures = 0

    def send(self, commands):
        """Sends [(filter, option, value)]. Returns False if FFmpeg isn't taking them yet."""
        self.drain()
        for target, option, value in commands:
            try:
                self.socket.send_multipart([b'', ('%s %s %s' % (target, option, value)).encode()],
                                           self.zmq.NOBLOCK)
            except self.zmq.Again:
                return False
        return True

    def drain(self):
        while True:
            try:
                reply = self.socket.recv_multipart(self.zmq.NOBLOCK)[-1]
            except self.zmq.Again:
                return
            if not reply.startswith(b'0 '):
                self.failures += 1
                if self.failures <= 5:
                    self.log('Auto-zoom crop command failed: %s' % reply.decode(errors='replace'))

    def close(self):
        self.socket.close(0)


class CropSender(object):
    """Sends the crop to FFmpeg at the output frame rate, interpolating the
    plan (boxes from the look-ahead planner, each with the time it's due on
    screen). When `enabled` is off, eases out to the full frame at once, so
    switching auto-zoom off takes effect straight away."""

    def __init__(self, send, width, height, fps=30.0, log=None, clock=time.monotonic):
        self.send, self.width, self.height = send, width, height
        self.interval = 1.0 / max(min(fps or 30.0, 60.0), 10.0)
        self.log, self.clock = log or _noop, clock
        self.enabled = False
        self.box = FULL
        self._times, self._boxes = [], []
        self._sent = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    def plan(self, due, box):
        with self._lock:
            if self._times and due <= self._times[-1]:
                return
            self._times.append(due)
            self._boxes.append(tuple(float(v) for v in box))

    def start(self):
        self._thread = threading.Thread(target=self._run, name='crop-sender', daemon=True)
        self._thread.start()
        return self

    def stop(self):
        # Waits for the thread, so the caller can then close what send() uses.
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(2.0)

    def tick(self, now=None):
        """Works out and sends the crop for now. Returns the box."""
        now = self.clock() if now is None else now
        with self._lock:
            keep = max(bisect.bisect_right(self._times, now) - 1, 0)
            del self._times[:keep], self._boxes[:keep]
            planned = interpolate(self._times, self._boxes, now) if self.enabled else None
        if planned is None:
            k = 1 - math.exp(-self.interval / OFF_EASE_SECONDS)
            planned = tuple(b + (f - b) * k for b, f in zip(self.box, FULL))
            if abs(planned[2] - 1.0) < 0.002:
                planned = FULL
        self.box = planned
        commands = [c for c in crop_commands(planned, self.width, self.height)
                    if self._sent.get(c[:2]) != c[2]]
        if commands and self.send(commands):
            self._sent.update((c[:2], c[2]) for c in commands)
        return planned

    def _run(self):
        next_tick = self.clock()
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:
                self.log('Auto-zoom crop update failed: %s' % e)
            next_tick += self.interval
            pause = next_tick - self.clock()
            if pause < -1.0:
                next_tick = self.clock()
            self._stop.wait(max(pause, 0.0))


# -- safeguards ----------------------------------------------------------------
class Safeguard(object):
    """Decides when auto-zoom must turn itself off: detection too slow for too
    long (overheating, or another program hogging the machine), the analysis
    falling behind the live stream, or memory running out."""

    def __init__(self, max_detect_ms=150.0, slow_seconds=10.0, max_lag=1.0, max_memory_percent=75.0):
        self.max_detect_ms, self.slow_seconds = max_detect_ms, slow_seconds
        self.max_lag, self.max_memory_percent = max_lag, max_memory_percent
        self.slow_since = None

    def reset(self):
        self.slow_since = None

    def check(self, now, detect_ms=None, lag=0.0, memory_percent=None):
        """A reason to turn off, or None."""
        if detect_ms is not None:
            if detect_ms > self.max_detect_ms:
                if self.slow_since is None:
                    self.slow_since = now
                if now - self.slow_since >= self.slow_seconds:
                    return 'Too slow: detection took over %d ms a frame for %d s' % (
                        self.max_detect_ms, self.slow_seconds)
            else:
                self.slow_since = None
        if lag > self.max_lag:
            return 'Too slow: the analysis fell %.1f s behind the stream' % lag
        if memory_percent is not None and self.max_memory_percent and memory_percent > self.max_memory_percent:
            return 'Low memory: %d%% in use (limit %d%%)' % (memory_percent, self.max_memory_percent)
        return None


def memory_percent():
    try:
        import psutil
        return psutil.virtual_memory().percent
    except Exception:
        return None


# -- the analysis --------------------------------------------------------------
def analysis_decoder_command(ffmpeg='ffmpeg'):
    """FFmpeg that decodes the live stream (MPEG-TS on stdin) into small BGR frames."""
    return [ffmpeg, '-nostdin', '-hide_banner', '-v', 'error', '-hwaccel', 'auto',
            '-f', 'mpegts', '-i', 'pipe:0', '-an', '-sn', '-dn',
            '-vf', 'fps=%d,scale=%d:%d' % (ANALYSIS_FPS, ANALYSIS_WIDTH, ANALYSIS_HEIGHT),
            '-pix_fmt', 'bgr24', '-f', 'rawvideo', 'pipe:1']


def read_frames(stream, clock=time.monotonic):
    """(time read, BGR frame) for each frame of the analysis decoder's output."""
    import numpy as np
    size = ANALYSIS_WIDTH * ANALYSIS_HEIGHT * 3
    while True:
        data = stream.read(size)
        if not data or len(data) < size:
            return
        yield clock(), np.frombuffer(data, np.uint8).reshape(ANALYSIS_HEIGHT, ANALYSIS_WIDTH, 3)


class AnalysisRunner(object):
    """The auto-zoom loop for the live stream: for each analysis frame, decide
    the framing (AutoZoom), plan it with look-ahead (LookAhead) and hand each
    planned box to the CropSender with the time it's due on screen (the time
    the frame was read plus the stream delay).

    inputs() -> (active, clock_running): whether auto-zoom is on, and whether
    play is running (None: unknown). on_status(mode, detect_ms) and
    on_trip(reason) report back; on_trip is called once when a safeguard
    turns auto-zoom off."""

    def __init__(self, detector, sender, delay, inputs, on_status=None, on_trip=None, lag=None,
                 safeguard=None, memory=memory_percent, log=None, clock=time.monotonic, zoom_factory=None):
        from .lookahead import LookAhead
        from .zoom import AutoZoom, Settings
        self.detector, self.sender, self.delay = detector, sender, delay
        self.inputs = inputs
        self.on_status, self.on_trip = on_status or _noop, on_trip or _noop
        self.lag = lag or (lambda: 0.0)
        self.safeguard = safeguard or Safeguard()
        self.memory, self.log, self.clock = memory, log or _noop, clock
        self.zoomer = (zoom_factory or AutoZoom)(fps=ANALYSIS_FPS)
        self.planner = LookAhead(max(delay - LOOKAHEAD_MARGIN, 1.0), fps=ANALYSIS_FPS, max_zoom=Settings.max_zoom)
        self.read_at = {}
        self.detect_ms = None
        self.mode = 'off'
        self.was_active = False
        self.last_status = 0.0
        self.last_memory_check = None

    def run(self, frames):
        for i, (read_at, frame) in enumerate(frames):
            self.step(i, read_at, frame)

    def step(self, i, read_at, frame):
        t = i / float(ANALYSIS_FPS)
        self.read_at[i] = read_at
        active, clock_running = self.inputs()
        if active and not self.was_active:
            self.safeguard.reset()
        self.was_active = active
        detections = None
        if active and i % DETECT_EVERY == 0:
            started = self.clock()
            detections = self.detector(frame)
            ms = (self.clock() - started) * 1000.0
            self.detect_ms = ms if self.detect_ms is None else 0.8 * self.detect_ms + 0.2 * ms
        _, mode = self.zoomer.step(t, detections=detections, play_phase=active,
                                   clock_running=clock_running, bgr=frame)
        self.mode = mode
        for t_out, _, box in self.planner.push(t, mode, self.zoomer.raw, self.zoomer.level):
            k = int(round(t_out * ANALYSIS_FPS))
            shown = self.read_at.pop(k, None)
            if shown is not None:
                self.sender.plan(shown + self.delay, box)
        for k in [k for k in self.read_at if k < i - 4 * self.planner.ahead - 10]:
            del self.read_at[k]
        now = self.clock()
        if active:
            memory = None
            if self.last_memory_check is None or now - self.last_memory_check >= 5.0:
                self.last_memory_check = now
                memory = self.memory() if self.memory else None
            reason = self.safeguard.check(now, self.detect_ms if detections is not None else None,
                                          self.lag(), memory)
            if reason:
                self.log('Auto-zoom turned off: %s' % reason)
                self.was_active = False
                self.on_trip(reason)
        if now - self.last_status >= 1.0:
            self.last_status = now
            self.on_status(mode if active else 'off', self.detect_ms if active else None)
