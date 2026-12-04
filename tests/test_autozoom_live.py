import io
import os
import socket
import threading
import time
import unittest

from src.autozoom import live

W, H = 1920, 1080


class FakeClock(object):
    def __init__(self, now=100.0):
        self.now = now

    def __call__(self):
        return self.now


def settings(commands):
    return {(target, option): value for target, option, value in commands}


class CropCommandTests(unittest.TestCase):
    def test_the_full_frame_is_no_crop(self):
        s = settings(live.crop_commands(live.FULL, W, H))
        self.assertEqual(s, {('crop@zoom', 'w'): W, ('crop@zoom', 'h'): H, ('crop@zoom', 'x'): 0,
                             ('crop@zoom', 'y'): 0, ('scale@zs', 'w'): W, ('scale@zs', 'h'): H,
                             ('crop@fine', 'x'): 0, ('crop@fine', 'y'): 0})

    def test_a_box_is_scaled_to_the_output_size_at_its_exact_position(self):
        for box in [(0.5, 0.5, 0.5), (0.3137, 0.4421, 0.4567), (0.9, 0.1, 0.41)]:
            s = settings(live.crop_commands(box, W, H))
            cw, ch = box[2] * W, box[2] * H
            x = min(max(box[0] * W - cw / 2, 0), W - cw)
            y = min(max(box[1] * H - ch / 2, 0), H - ch)
            # The whole-pixel crop holds the box...
            self.assertLessEqual(s[('crop@zoom', 'x')], x)
            self.assertLessEqual(s[('crop@zoom', 'y')], y)
            self.assertGreaterEqual(s[('crop@zoom', 'x')] + s[('crop@zoom', 'w')], x + cw - 1e-6)
            self.assertGreaterEqual(s[('crop@zoom', 'y')] + s[('crop@zoom', 'h')], y + ch - 1e-6)
            self.assertLessEqual(s[('crop@zoom', 'x')] + s[('crop@zoom', 'w')], W)
            self.assertLessEqual(s[('crop@zoom', 'y')] + s[('crop@zoom', 'h')], H)
            # ... is scaled so the box is the output size ...
            scale = W / cw
            self.assertAlmostEqual(s[('scale@zs', 'w')], s[('crop@zoom', 'w')] * scale, delta=1)
            self.assertGreaterEqual(s[('scale@zs', 'w')], W)
            self.assertGreaterEqual(s[('scale@zs', 'h')], H)
            # ... and the fine crop starts at the box, and fits.
            self.assertAlmostEqual(s[('crop@fine', 'x')], (x - s[('crop@zoom', 'x')]) * scale, delta=0.5)
            self.assertLessEqual(s[('crop@fine', 'x')] + W, s[('scale@zs', 'w')])
            self.assertLessEqual(s[('crop@fine', 'y')] + H, s[('scale@zs', 'h')])

    def test_a_box_past_the_edge_is_kept_inside_the_frame(self):
        s = settings(live.crop_commands((0.02, 0.98, 0.5), W, H))
        self.assertEqual(s[('crop@zoom', 'x')], 0)
        self.assertEqual(s[('crop@zoom', 'y')] + s[('crop@zoom', 'h')], H)

    def test_the_crop_chain_names_the_filters_the_commands_go_to(self):
        chain = live.crop_chain('0:v', 'v_cropped', W, H, 5599)
        for target in live.CROP_FILTERS:
            self.assertIn(target + '=', chain)
        self.assertIn('zmq=bind_address=tcp\\\\://127.0.0.1\\\\:5599', chain)
        self.assertTrue(chain.startswith('[0:v]') and chain.endswith('[v_cropped]'))


class InterpolateTests(unittest.TestCase):
    def test_between_and_outside_the_points(self):
        times, boxes = [1.0, 2.0], [(0.5, 0.5, 1.0), (0.3, 0.7, 0.5)]
        self.assertEqual(live.interpolate(times, boxes, 0.0), boxes[0])
        self.assertEqual(live.interpolate(times, boxes, 3.0), boxes[1])
        for a, b in zip(live.interpolate(times, boxes, 1.5), (0.4, 0.6, 0.75)):
            self.assertAlmostEqual(a, b)
        self.assertIsNone(live.interpolate([], [], 1.0))


class CropSenderTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.sent = []
        self.sender = live.CropSender(self.send, W, H, fps=30, clock=self.clock)

    def send(self, commands):
        self.sent.append(commands)
        return True

    def test_follows_the_plan_when_enabled(self):
        self.sender.enabled = True
        self.sender.plan(100.0, (0.5, 0.5, 1.0))
        self.sender.plan(101.0, (0.4, 0.5, 0.5))
        box = self.sender.tick(100.5)
        for a, b in zip(box, (0.45, 0.5, 0.75)):
            self.assertAlmostEqual(a, b)

    def test_only_changed_settings_are_sent(self):
        self.sender.enabled = True
        self.sender.plan(100.0, (0.5, 0.5, 0.5))
        self.sender.tick(100.0)
        self.assertEqual(len(self.sent[-1]), 8)
        self.sender.tick(100.1)
        self.assertEqual(len(self.sent), 1)          # nothing changed: nothing sent
        self.sender.plan(101.0, (0.52, 0.5, 0.5))
        self.sender.tick(100.5)
        targets = {(t, o) for t, o, _ in self.sent[-1]}
        self.assertIn(('crop@zoom', 'x'), targets)       # moved sideways...
        for unchanged in [('crop@zoom', 'y'), ('crop@zoom', 'h'), ('scale@zs', 'h'), ('crop@fine', 'y')]:
            self.assertNotIn(unchanged, targets)         # ... not up or down

    def test_unsent_settings_are_sent_again(self):
        self.sender.send = lambda commands: False   # FFmpeg not taking commands yet
        self.sender.enabled = True
        self.sender.plan(100.0, (0.5, 0.5, 0.5))
        self.sender.tick(100.0)
        self.sender.send = self.send
        self.sender.tick(100.0)
        self.assertEqual(len(self.sent[-1]), 8)

    def test_turning_off_eases_out_to_the_full_frame_at_once(self):
        self.sender.enabled = True
        self.sender.plan(100.0, (0.3, 0.5, 0.5))
        self.sender.plan(110.0, (0.3, 0.5, 0.5))   # the plan stays zoomed in
        self.sender.tick(100.0)
        self.sender.enabled = False
        widths = [self.sender.tick(100.0 + i / 30.0)[2] for i in range(1, 60)]
        self.assertTrue(all(b >= a for a, b in zip(widths, widths[1:])))
        self.assertGreater(widths[0], 0.5)
        self.assertEqual(self.sender.box, live.FULL)    # within two seconds

    def test_old_plan_points_are_dropped(self):
        self.sender.enabled = True
        for i in range(10):
            self.sender.plan(100.0 + i, (0.5, 0.5, 1.0))
        self.sender.tick(105.5)
        self.assertEqual(self.sender._times[0], 105.0)
        self.sender.plan(104.0, (0.1, 0.1, 0.5))       # out of order: ignored
        self.assertEqual(len(self.sender._times), 5)


class SafeguardTests(unittest.TestCase):
    def test_slow_detection_only_trips_after_it_lasts(self):
        guard = live.Safeguard(max_detect_ms=150, slow_seconds=10)
        self.assertIsNone(guard.check(0.0, detect_ms=200))
        self.assertIsNone(guard.check(9.0, detect_ms=200))
        self.assertIn('Too slow', guard.check(10.0, detect_ms=200))

    def test_a_fast_detection_starts_the_count_again(self):
        guard = live.Safeguard(max_detect_ms=150, slow_seconds=10)
        guard.check(0.0, detect_ms=200)
        guard.check(5.0, detect_ms=50)
        self.assertIsNone(guard.check(12.0, detect_ms=200))
        self.assertIsNone(guard.check(21.0, detect_ms=200))
        self.assertIsNotNone(guard.check(22.0, detect_ms=200))

    def test_lag_and_memory(self):
        guard = live.Safeguard(max_lag=1.0, max_memory_percent=75)
        self.assertIsNone(guard.check(0.0, lag=0.5, memory_percent=60))
        self.assertIn('behind', guard.check(0.0, lag=1.5))
        self.assertIn('memory', guard.check(0.0, memory_percent=80))


class SchedulerTests(unittest.TestCase):
    def test_runs_actions_in_time_order(self):
        scheduler = live.StreamScheduler()
        done, ran = threading.Event(), []
        scheduler.call_later(0.10, ran.append, 'b')
        scheduler.call_later(0.05, ran.append, 'a')
        scheduler.call_later(0.10, ran.append, 'c')   # same time: in the order given
        scheduler.call_later(0.15, done.set)
        self.assertTrue(done.wait(2))
        self.assertEqual(ran, ['a', 'b', 'c'])

    def test_a_failing_action_does_not_stop_the_rest(self):
        logged = []
        scheduler = live.StreamScheduler(log=logged.append)
        done = threading.Event()
        scheduler.call_later(0.0, lambda: 1 / 0)
        scheduler.call_later(0.01, done.set)
        self.assertTrue(done.wait(2))
        self.assertEqual(len(logged), 1)


class LiveFeedTests(unittest.TestCase):
    def test_lag_is_the_age_of_the_oldest_waiting_chunk_and_a_long_backlog_is_dropped(self):
        clock, release, written = FakeClock(), threading.Event(), []

        def slow_write(chunk):
            release.wait(2)
            written.append(chunk)

        feed = live.LiveFeed(slow_write, clock=clock, max_wait=10.0)
        feed.put(b'a')
        clock.now += 3
        self.assertAlmostEqual(feed.lag(), 3.0)
        clock.now += 8
        feed.put(b'b')                         # the backlog is 11 s old: dropped
        self.assertEqual(feed.dropped, 1)
        release.set()
        deadline = time.time() + 2
        while b'b' not in written and time.time() < deadline:
            time.sleep(0.01)
        feed.close()
        self.assertIn(b'b', written)


class DelayLineTests(unittest.TestCase):
    def test_passes_the_stream_on_at_once_and_after_the_delay(self):
        server = socket.socket()
        server.bind(('127.0.0.1', 0))
        server.listen(1)
        port = server.getsockname()[1]
        read_fd, write_fd = os.pipe()
        source = io.open(read_fd, 'rb', buffering=0)
        live_chunks, received = [], []

        def accept():
            conn, _ = server.accept()
            while True:
                data = conn.recv(65536)
                if not data:
                    break
                received.append((time.monotonic(), data))
            conn.close()

        listener = threading.Thread(target=accept, daemon=True)
        listener.start()
        line = live.DelayLine(source, 0.3, port)
        line.live = live_chunks.append
        line.start()
        sent_at = time.monotonic()
        os.write(write_fd, b'hello')
        deadline = time.time() + 2
        while not live_chunks and time.time() < deadline:
            time.sleep(0.005)
        self.assertEqual(live_chunks, [b'hello'])
        self.assertLess(time.monotonic() - sent_at, 0.2)
        os.close(write_fd)                       # end of stream: the connection closes
        listener.join(3)
        server.close()
        source.close()
        self.assertEqual(b''.join(d for _, d in received), b'hello')
        self.assertGreaterEqual(received[0][0] - sent_at, 0.28)


class FakeZoom(object):
    def __init__(self, fps):
        self.raw, self.level, self.calls = list(live.FULL), 1.0, []

    def step(self, t, detections=None, play_phase=True, clock_running=None, bgr=None):
        self.calls.append((t, detections, play_phase, clock_running))
        if not play_phase:
            self.raw = list(live.FULL)
            return list(live.FULL), 'off'
        self.raw = [0.4, 0.5, 0.5]
        return self.raw, 'play'


class FakeSender(object):
    def __init__(self):
        self.planned = []

    def plan(self, due, box):
        self.planned.append((due, box))


class AnalysisRunnerTests(unittest.TestCase):
    def runner(self, active=True, detect_seconds=0.0, **kwargs):
        self.clock = FakeClock(0.0)
        self.sender = FakeSender()
        self.trips = []

        def detector(frame):
            self.clock.now += detect_seconds
            return ['a detection']

        return live.AnalysisRunner(detector, self.sender, 3.0, lambda: (self.active, True),
                                   on_trip=self.trips.append, memory=None, clock=self.clock,
                                   zoom_factory=FakeZoom, **kwargs)

    def test_plans_each_frame_for_when_it_is_shown(self):
        self.active = True
        runner = self.runner()
        for i in range(60):
            runner.step(i, 1000.0 + i / 10.0, None)
        # The look-ahead holds back (delay - margin) = 2.5 s: 25 steps.
        self.assertEqual(len(self.sender.planned), 60 - 25)
        due, box = self.sender.planned[0]
        self.assertAlmostEqual(due, 1003.0)       # read at 1000.0, shown 3 s later
        self.assertEqual(len(box), 3)

    def test_detects_every_other_frame_only_while_active(self):
        self.active = True
        runner = self.runner()
        for i in range(4):
            runner.step(i, float(i), None)
        self.active = False
        runner.step(4, 4.0, None)
        calls = runner.zoomer.calls
        self.assertEqual([c[1] is not None for c in calls], [True, False, True, False, False])
        self.assertFalse(calls[-1][2])

    def test_turns_itself_off_when_detection_is_too_slow(self):
        self.active = True
        runner = self.runner(detect_seconds=0.3)
        for i in range(200):
            runner.step(i, float(i), None)
            if self.trips:
                self.active = False
        self.assertEqual(len(self.trips), 1)
        self.assertIn('Too slow', self.trips[0])


if __name__ == '__main__':
    unittest.main()
