import unittest

from src.autozoom.lookahead import LookAhead

FPS = 10


def plan(delay, mode_raw_at, seconds):
    planner = LookAhead(delay, fps=FPS)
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
        self.assertAlmostEqual(out[7.0][1][0], 0.7, places=2)  # arrived soon after
        self.assertAlmostEqual(out[1.0][1][0], 0.3, places=2)  # steady before

    def test_full_frame_by_the_time_a_pan_starts(self):
        out = plan(3, lambda t: ('panning', None) if 6 <= t < 7 else ('play', [0.3, 0.5, 0.6]), 12)
        self.assertLess(out[4.0][1][2], 0.7)            # still zoomed well before
        self.assertGreater(out[5.9][1][2], 0.95)        # out to full just before
        self.assertEqual(out[6.0][1], [0.5, 0.5, 1.0])

    def test_hold_keeps_the_last_framing(self):
        out = plan(2, lambda t: ('play', [0.3, 0.5, 0.6]) if t < 3 else ('stoppage', None), 8)
        self.assertAlmostEqual(out[6.0][1][0], 0.3, places=2)

    def test_faceoff_framing_held_until_the_drop(self):
        # Players keep closing in until the puck drops at t=8; the framing shown
        # holds for the last 3 s instead of creeping in (and through the drop).
        def at(t):
            if t < 8:
                return 'faceoff', [0.6, 0.5, max(0.9 - 0.05 * t, 0.4)]
            if t < 9:
                return 'drop', None
            return 'play', [0.6, 0.5, 0.5]
        out = plan(3, at, 14)
        held = out[6.0][1]
        for t in (6.5, 7.0, 7.9, 8.5):
            for got, want in zip(out[t][1], held):
                self.assertAlmostEqual(got, want, delta=0.01)
        self.assertGreater(out[3.0][1][2], held[2])     # it was zooming in before that


if __name__ == '__main__':
    unittest.main()
