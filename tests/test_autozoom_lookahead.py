import unittest

from src.autozoom.lookahead import LookAhead

FPS = 10


def plan(delay, mode_raw_at, seconds, smoothing=None):
    planner = LookAhead(delay, fps=FPS, smoothing=smoothing)
    out = []
    for i in range(int(seconds * FPS)):
        t = i / FPS
        mode, raw = mode_raw_at(t)
        out += planner.push(t, mode, raw)
    out += planner.flush()
    return {round(t, 1): (mode, box) for t, mode, box in out}


class LookAheadTests(unittest.TestCase):
    def test_outputs_every_step_once(self):
        out = plan(3, lambda t: ('play', [0.3, 0.5, 0.6]), 10)
        self.assertEqual(len(out), 100)

    def test_moves_before_the_play_does(self):
        # The group jumps from the left to the right at t=5.
        out = plan(3, lambda t: ('play', [0.3 if t < 5 else 0.7, 0.5, 0.6]), 12)
        self.assertGreater(out[4.5][1][0], 0.32)        # already on its way
        self.assertAlmostEqual(out[7.0][1][0], 0.7, delta=0.03)  # nearly there soon after
        self.assertAlmostEqual(out[8.0][1][0], 0.7, places=2)    # ... and settled
        self.assertAlmostEqual(out[1.0][1][0], 0.3, places=2)  # steady before

    def test_responsive_smoothing_arrives_sooner(self):
        # The earlier smoothing ('responsive'), kept for comparison.
        out = plan(3, lambda t: ('play', [0.3 if t < 5 else 0.7, 0.5, 0.6]), 12, smoothing='responsive')
        self.assertGreater(out[4.5][1][0], 0.32)
        self.assertAlmostEqual(out[7.0][1][0], 0.7, places=2)

    def test_a_player_missed_for_a_moment_does_not_shrink_the_framing(self):
        # For two steps, the detections miss the right-hand player (the wanted framing narrows).
        def dropout(t):
            return ('play', [0.35, 0.5, 0.5] if 6.0 <= t < 6.2 else [0.4, 0.5, 0.6])
        steady = plan(3, dropout, 12)
        responsive = plan(3, dropout, 12, smoothing='responsive')
        widths = lambda out: [out[round(4 + i / 10, 1)][1][2] for i in range(50)]
        self.assertLess(0.6 - min(widths(steady)), 0.002)
        self.assertGreater(0.6 - min(widths(responsive)), 0.005)

    def test_full_frame_by_the_time_a_pan_starts(self):
        for smoothing in ('steady', 'responsive'):
            out = plan(3, lambda t: ('panning', None) if 6 <= t < 7 else ('play', [0.3, 0.5, 0.6]), 12, smoothing)
            self.assertLess(out[3.5][1][2], 0.7, smoothing)            # still zoomed well before
            self.assertGreater(out[5.9][1][2], 0.95, smoothing)        # out to full just before
            self.assertEqual(out[6.0][1], [0.5, 0.5, 1.0], smoothing)

    def test_hold_keeps_the_last_framing(self):
        out = plan(2, lambda t: ('play', [0.3, 0.5, 0.6]) if t < 3 else ('stoppage', None), 8)
        self.assertAlmostEqual(out[6.0][1][0], 0.3, places=2)

    def test_faceoff_framing_held_until_the_drop(self):
        # Players keep closing in until the puck drops at t=8; the framing shown
        # is the faceoff just before the drop, held (no creeping in on the
        # players) through the drop.
        def at(t):
            if t < 8:
                return 'faceoff', [0.6, 0.5, max(0.9 - 0.05 * t, 0.4)]
            if t < 9:
                return 'drop', None
            return 'play', [0.6, 0.5, 0.5]
        out = plan(5, at, 14)
        for t in (7.0, 7.5, 7.9, 8.5):
            self.assertAlmostEqual(out[t][1][2], 0.525, delta=0.015, msg=t)
            self.assertAlmostEqual(out[t][1][0], 0.6, delta=0.01, msg=t)

    def test_faceoff_zooms_in_only_when_the_drop_is_in_sight(self):
        # A long stoppage, the faceoff locked from t=10, the clock starts at t=30.
        def at(t):
            if t < 2:
                return 'whistle', [0.5, 0.5, 1.0]
            if t < 10:
                return 'faceoff', [0.55, 0.5, 0.5]
            if t < 30:
                return 'locked', [0.6, 0.55, 0.45]
            if t < 31:
                return 'drop', None
            return 'play', [0.6, 0.5, 0.55]
        for delay in (2.5, 4.5):
            out = plan(delay, at, 40)
            lead = min(delay, 3.5)
            before = [out[round(t / 10.0, 1)][1] for t in range(0, int((30 - lead) * 10))]
            self.assertTrue(all(box == [0.5, 0.5, 1.0] for box in before), delay)  # full frame until then
            self.assertLess(out[29.9][1][2], 0.48, delay)                           # zoomed in at the start
            self.assertAlmostEqual(out[30.5][1][0], 0.6, delta=0.01)                # held through the drop

    def test_a_stoppage_without_a_drop_never_zooms_in(self):
        # The end of a period: the clock stops and the players gather at the bench.
        out = plan(4.5, lambda t: ('play', [0.4, 0.5, 0.6]) if t < 5 else ('locked', [0.3, 0.6, 0.4]), 60)
        self.assertGreater(min(out[round(t / 10.0, 1)][1][2] for t in range(100, 600)), 0.999)


if __name__ == '__main__':
    unittest.main()
