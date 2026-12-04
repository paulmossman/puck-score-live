import unittest

import numpy as np

from src.autozoom import zoom as az
from src.autozoom.detector import Detection

FPS = 10.0


def scene(shift=0):
    """A textured grey frame; shift moves it sideways (a pan)."""
    rng = np.random.RandomState(1)
    base = (rng.rand(az.AH, az.AW + 100) * 255).astype(np.uint8)
    return np.ascontiguousarray(base[:, 50 + shift:50 + shift + az.AW])


def rink(ice_from=0.2):
    """A BGR frame: white ice from x=ice_from to the right edge, dark stands to its left."""
    rng = np.random.RandomState(2)
    img = (rng.rand(az.AH, az.AW, 3) * 60).astype(np.uint8)
    img[:, int(ice_from * az.AW):] = 230
    img[: az.AH // 5] = (rng.rand(az.AH // 5, az.AW, 3) * 255).astype(np.uint8)   # some texture up top
    return img


def player(x, y, cls=az.PLAYER, h=0.08):
    """A detection with its centre at x and its feet at y."""
    return Detection(cls, 0.9, x, y - h / 2, h * 0.45, h)


def official(x, y, h=0.09):
    return player(x, y, az.REFEREE, h)


def gradual():
    """An AutoZoom with the earlier stoppage behaviour (zoom in as the players gather)."""
    settings = az.Settings()
    settings.faceoff_zoom = 'gradual'
    return az.AutoZoom(settings, fps=FPS)


def edges(box):
    return box[0] - box[2] / 2, box[0] + box[2] / 2


class AutoZoomTests(unittest.TestCase):
    def run_zoom(self, zoomer, seconds, dets_at=lambda t: [], start=0.0, frame_at=None, bgr_at=None, **kwargs):
        result = None
        for i in range(int(seconds * FPS)):
            t = start + i / FPS
            if bgr_at:
                result = zoomer.step(t, detections=dets_at(t), bgr=bgr_at(t), **kwargs)
            else:
                gray = frame_at(t) if frame_at else scene()
                result = zoomer.step(t, gray, dets_at(t), **kwargs)
        return result

    def test_outside_game_periods_shows_full_frame(self):
        zoomer = az.AutoZoom(fps=FPS)
        box, mode = self.run_zoom(zoomer, 5, lambda t: [player(0.2, 0.5), player(0.25, 0.5)],
                                  play_phase=False, clock_running=True)
        self.assertEqual(mode, 'off')
        self.assertEqual(box, [0.5, 0.5, 1.0])

    def test_follows_a_group_of_players(self):
        zoomer = az.AutoZoom(fps=FPS)
        group = lambda t: [player(0.3, 0.55), player(0.34, 0.57), player(0.38, 0.53)]
        box, mode = self.run_zoom(zoomer, 12, group, clock_running=True)
        self.assertEqual(mode, 'play')
        self.assertLess(box[2], 0.5)          # zoomed in, past the old 1.8x limit
        self.assertLess(box[0], 0.45)         # towards the left, where the players are

    def test_leaves_out_a_player_far_from_the_action(self):
        zoomer = az.AutoZoom(fps=FPS)
        group = lambda t: [player(0.3, 0.55), player(0.33, 0.57), player(0.36, 0.53), player(0.39, 0.56),
                           player(0.9, 0.5)]
        self.run_zoom(zoomer, 4, group, clock_running=True)
        self.assertLess(edges(zoomer.raw)[1], 0.75)

    def test_pins_the_edge_at_the_end_boards(self):
        zoomer = az.AutoZoom(fps=FPS)
        # Play in the left corner: the ice ends at x=0.2.
        group = lambda t: [player(0.26, 0.6), player(0.3, 0.62), player(0.34, 0.58)]
        self.run_zoom(zoomer, 4, group, bgr_at=lambda t: rink(0.2), clock_running=True)
        left, _ = edges(zoomer.raw)
        self.assertAlmostEqual(left, 0.2 - az.Settings.corner_margin, delta=0.015)

    def test_no_pin_in_open_ice(self):
        zoomer = az.AutoZoom(fps=FPS)
        group = lambda t: [player(0.56, 0.6), player(0.6, 0.62), player(0.64, 0.58)]
        self.run_zoom(zoomer, 4, group, bgr_at=lambda t: rink(0.2), clock_running=True)
        left, right = edges(zoomer.raw)
        self.assertGreater(left, 0.3)
        self.assertAlmostEqual((left + right) / 2, 0.6, delta=0.03)

    def test_pan_returns_to_full_frame(self):
        zoomer = az.AutoZoom(fps=FPS)
        group = lambda t: [player(0.2, 0.55), player(0.24, 0.57)]
        self.run_zoom(zoomer, 12, group, clock_running=True)
        box, mode = self.run_zoom(zoomer, 0.5, group, start=12,
                                  frame_at=lambda t: scene(int((t - 12) * 40)), clock_running=True)
        self.assertEqual(mode, 'panning')
        self.assertEqual(box, [0.5, 0.5, 1.0])

    def test_whistle_zooms_out(self):
        zoomer = az.AutoZoom(fps=FPS)
        group = lambda t: [player(0.3, 0.55), player(0.34, 0.57), player(0.38, 0.53)]
        self.run_zoom(zoomer, 6, group, clock_running=True)
        _, mode = self.run_zoom(zoomer, 1, group, start=6, clock_running=False)
        self.assertEqual(mode, 'whistle')
        self.assertEqual(zoomer.raw, [0.5, 0.5, 1.0])

    def test_locks_on_a_gathered_still_faceoff_centred_on_the_official(self):
        zoomer = gradual()
        self.run_zoom(zoomer, 3, lambda t: [player(0.2, 0.5)], clock_running=True)
        faceoff = lambda t: [official(0.6, 0.6), player(0.57, 0.6), player(0.63, 0.6), player(0.53, 0.55),
                             player(0.67, 0.55), player(0.53, 0.66), player(0.69, 0.65)]
        _, mode = self.run_zoom(zoomer, 6, faceoff, start=3, clock_running=False)
        self.assertEqual(mode, 'locked')
        self.assertAlmostEqual(zoomer.raw[0], 0.6, delta=0.02)
        locked = list(zoomer.raw)
        # The wingers move in: the framing holds, it doesn't zoom further in.
        closer = lambda t: [official(0.6, 0.6), player(0.57, 0.6), player(0.63, 0.6), player(0.57, 0.56),
                            player(0.63, 0.56), player(0.57, 0.64), player(0.63, 0.64)]
        _, mode = self.run_zoom(zoomer, 3, closer, start=9, clock_running=False)
        self.assertEqual(mode, 'locked')
        self.assertEqual(zoomer.raw, locked)

    def test_lock_widens_when_a_player_leaves_it(self):
        zoomer = gradual()
        self.run_zoom(zoomer, 3, lambda t: [player(0.2, 0.5)], clock_running=True)
        faceoff = [official(0.6, 0.6), player(0.57, 0.6), player(0.63, 0.6), player(0.53, 0.55),
                   player(0.67, 0.55), player(0.53, 0.66), player(0.69, 0.65)]
        self.run_zoom(zoomer, 6, lambda t: faceoff, start=3, clock_running=False)
        width = zoomer.raw[2]
        # The last winger skates out to the right (and the tracker follows him).
        moved = lambda t: faceoff[:-1] + [player(0.69 + (t - 9) * 0.2, 0.65)]
        self.run_zoom(zoomer, 1, moved, start=9, clock_running=False)
        self.assertGreater(zoomer.raw[2], width)
        self.assertGreater(edges(zoomer.raw)[1], 0.87)

    def test_lock_shrinks_back_when_a_player_leaves_the_faceoff(self):
        zoomer = gradual()
        self.run_zoom(zoomer, 3, lambda t: [player(0.2, 0.5)], clock_running=True)
        faceoff = [official(0.6, 0.6), player(0.57, 0.6), player(0.63, 0.6), player(0.53, 0.55),
                   player(0.67, 0.55), player(0.53, 0.66), player(0.69, 0.65)]
        self.run_zoom(zoomer, 6, lambda t: faceoff, start=3, clock_running=False)
        first = list(zoomer.raw)
        # The last winger skates away to the left (to the bench, say), well out of the faceoff.
        away = lambda t: faceoff[:-1] + [player(0.69 - (t - 9) * 0.3, 0.65)]
        _, mode = self.run_zoom(zoomer, 2.5, away, start=9, clock_running=False)
        self.assertEqual(mode, 'locked')
        self.assertAlmostEqual(zoomer.raw[2], first[2], delta=0.03)

    def test_faceoff_not_ready_stays_wider(self):
        zoomer = az.AutoZoom(fps=FPS)
        self.run_zoom(zoomer, 3, lambda t: [player(0.2, 0.5)], clock_running=True)
        # Only two players near the official so far: barely gathered.
        few = lambda t: [official(0.6, 0.6), player(0.57, 0.6), player(0.63, 0.6), player(0.15, 0.5)]
        _, mode = self.run_zoom(zoomer, 5, few, start=3, clock_running=False)
        self.assertEqual(mode, 'faceoff')
        self.assertLess(zoomer.level, 0.3)        # not ready: barely zoomed in
        box, _ = self.run_zoom(zoomer, 1, few, start=8, clock_running=False)
        self.assertGreater(box[2], 0.8)

    def test_official_crouching_locks(self):
        zoomer = gradual()
        self.run_zoom(zoomer, 3, lambda t: [player(0.2, 0.5)], clock_running=True)
        crouch = lambda t: [official(0.6, 0.6, h=0.09 if t < 6 else 0.065), player(0.57, 0.6),
                            player(0.63, 0.6), player(0.53, 0.55), player(0.15, 0.5)]
        _, mode = self.run_zoom(zoomer, 4, crouch, start=3, clock_running=False)
        self.assertEqual(mode, 'locked')

    def test_holds_through_the_puck_drop(self):
        zoomer = az.AutoZoom(fps=FPS)
        faceoff = lambda t: [official(0.7, 0.55), player(0.66, 0.56), player(0.74, 0.56)]
        self.run_zoom(zoomer, 3, faceoff, clock_running=True)
        self.run_zoom(zoomer, 10, faceoff, start=3, clock_running=False)
        _, mode = self.run_zoom(zoomer, 0.5, faceoff, start=13, clock_running=True)
        self.assertEqual(mode, 'drop')



FACEOFF = [official(0.6, 0.6), player(0.57, 0.6), player(0.63, 0.6), player(0.53, 0.55),
           player(0.67, 0.55), player(0.53, 0.66), player(0.69, 0.65)]


class ConfidentFaceoffTests(AutoZoomTests.__base__):
    """Settings.faceoff_zoom 'confident' (the default): stay zoomed out in a
    stoppage until the faceoff is clearly about to happen."""
    run_zoom = AutoZoomTests.run_zoom

    def whistle(self, zoomer):
        self.run_zoom(zoomer, 3, lambda t: [player(0.2, 0.5)], clock_running=True)   # whistle at t=3

    def test_it_is_the_default(self):
        self.assertEqual(az.Settings.faceoff_zoom, 'confident')

    def test_stays_zoomed_out_soon_after_the_whistle_even_if_players_gather(self):
        zoomer = az.AutoZoom(fps=FPS)
        self.whistle(zoomer)
        box, mode = self.run_zoom(zoomer, 6, lambda t: FACEOFF, start=3, clock_running=False)
        self.assertEqual(mode, 'faceoff')
        self.assertEqual(zoomer.level, 0.0)
        self.assertGreater(box[2], 0.95)

    def test_players_drifting_around_never_zoom_in(self):
        zoomer = az.AutoZoom(fps=FPS)
        self.whistle(zoomer)
        drift = lambda t: [official(0.6, 0.6)] + [
            player(x + 0.04 * np.sin(1.5 * t + k), y) for k, (x, y) in enumerate(
                [(0.57, 0.6), (0.63, 0.6), (0.53, 0.55), (0.67, 0.55), (0.53, 0.66)])]
        self.run_zoom(zoomer, 2, drift, start=3, clock_running=False)    # 'whistle'
        for second in range(5, 20):
            box, mode = self.run_zoom(zoomer, 1, drift, start=second, clock_running=False)
            self.assertEqual(mode, 'faceoff', second)
            self.assertGreater(box[2], 0.95, second)

    def test_locks_once_gathered_and_still_late_enough(self):
        zoomer = az.AutoZoom(fps=FPS)
        self.whistle(zoomer)
        _, mode = self.run_zoom(zoomer, 10, lambda t: FACEOFF, start=3, clock_running=False)
        self.assertEqual(mode, 'locked')
        self.assertAlmostEqual(zoomer.raw[0], 0.6, delta=0.02)

    def test_official_crouching_locks(self):
        zoomer = az.AutoZoom(fps=FPS)
        self.whistle(zoomer)
        # Three players (too few to lock on stillness alone), then the official crouches.
        crouch = lambda t: [official(0.6, 0.6, h=0.09 if t < 12 else 0.065), player(0.57, 0.6),
                            player(0.63, 0.6), player(0.53, 0.55), player(0.15, 0.5)]
        _, mode = self.run_zoom(zoomer, 8.5, crouch, start=3, clock_running=False)
        self.assertEqual(mode, 'faceoff')
        _, mode = self.run_zoom(zoomer, 1.5, crouch, start=11.5, clock_running=False)
        self.assertEqual(mode, 'locked')

    def test_lets_go_when_the_players_start_moving_again(self):
        zoomer = az.AutoZoom(fps=FPS)
        self.whistle(zoomer)
        _, mode = self.run_zoom(zoomer, 10, lambda t: FACEOFF, start=3, clock_running=False)
        self.assertEqual(mode, 'locked')
        # Not a faceoff after all: everyone skates off to the left.
        scatter = lambda t: [FACEOFF[0]] + [player(d.x - (t - 13) * 0.08, d.bottom) for d in FACEOFF[1:]]
        box, mode = self.run_zoom(zoomer, 2.5, scatter, start=13, clock_running=False)
        self.assertEqual(mode, 'faceoff')
        self.assertEqual(zoomer.level, 0.0)

    def test_settling_after_a_pan_in_a_stoppage_stays_zoomed_out(self):
        zoomer = az.AutoZoom(fps=FPS)
        self.whistle(zoomer)
        self.run_zoom(zoomer, 4, lambda t: FACEOFF, start=3, clock_running=False)
        self.run_zoom(zoomer, 1, lambda t: FACEOFF, start=7, clock_running=False,
                      frame_at=lambda t: scene(int((t - 7) * 40)))
        _, mode = self.run_zoom(zoomer, 0.5, lambda t: FACEOFF, start=8, clock_running=False,
                                frame_at=lambda t: scene(40))
        self.assertEqual(mode, 'settling')
        self.assertEqual(zoomer.raw, [0.5, 0.5, 1.0])


if __name__ == '__main__':
    unittest.main()
