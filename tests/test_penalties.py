import unittest

from src.penalties import (
    PenaltyAssessment,
    PenaltyStateMachine,
    PenaltyStatus,
    PenaltyType,
    Team,
)


class PenaltyStateMachineTests(unittest.TestCase):
    def test_one_penalty_each_side_is_four_on_four(self):
        game = PenaltyStateMachine()
        game.assess_penalty(Team.HOME, "H1")
        game.assess_penalty(Team.AWAY, "A1")

        self.assertEqual(game.strength, "4-on-4")
        self.assertIsNone(game.power_play_team)

    def test_next_manpower_change_reports_first_uneven_strength(self):
        game = PenaltyStateMachine()
        game.assess_penalty(Team.HOME, "H1", duration_seconds=30)
        game.assess_penalty(Team.AWAY, "A1", duration_seconds=60)

        self.assertEqual(game.next_manpower_change, (5, 4, 30))

    def test_next_manpower_change_skips_queued_replacement(self):
        game = PenaltyStateMachine()
        game.assess_penalties([
            PenaltyAssessment(Team.AWAY, "A1", duration_seconds=10),
            PenaltyAssessment(Team.AWAY, "A2", duration_seconds=20),
            PenaltyAssessment(Team.AWAY, "A3", duration_seconds=30),
        ])

        self.assertEqual(game.next_manpower_change, (5, 4, 20))

    def test_queued_penalty_starts_and_ticks_after_first_expires(self):
        game = PenaltyStateMachine()
        first, second, queued = game.assess_penalties([
            PenaltyAssessment(Team.AWAY, "A1", duration_seconds=10),
            PenaltyAssessment(Team.AWAY, "A2", duration_seconds=20),
            PenaltyAssessment(Team.AWAY, "A3", duration_seconds=30),
        ])

        self.assertIs(queued.status, PenaltyStatus.QUEUED)
        game.advance(15)

        self.assertIs(first.status, PenaltyStatus.SERVED)
        self.assertEqual(second.remaining_seconds, 5)
        self.assertIs(queued.status, PenaltyStatus.ACTIVE)
        self.assertEqual(queued.remaining_seconds, 25)

    def test_power_play_goal_cancels_minor_but_not_major(self):
        game = PenaltyStateMachine()
        major, minor = game.assess_penalties([
            PenaltyAssessment(Team.AWAY, "A1", PenaltyType.MAJOR),
            PenaltyAssessment(Team.AWAY, "A2", PenaltyType.MINOR),
        ])

        cancelled = game.record_goal(Team.HOME)

        self.assertIs(cancelled, minor)
        self.assertIs(minor.status, PenaltyStatus.CANCELLED)
        self.assertIs(major.status, PenaltyStatus.ACTIVE)
        self.assertEqual(game.strength, "5-on-4")

    def test_goal_during_first_double_minor_segment_starts_second_segment(self):
        game = PenaltyStateMachine()
        double_minor = game.assess_penalty(Team.AWAY, "A1", PenaltyType.DOUBLE_MINOR)
        game.advance(30)

        self.assertIs(game.record_goal(Team.HOME), double_minor)

        self.assertIs(double_minor.status, PenaltyStatus.ACTIVE)
        self.assertEqual(double_minor.remaining_seconds, 120)
        self.assertEqual(double_minor.segments_remaining, 1)
        self.assertEqual(game.strength, "5-on-4")

    def test_goal_during_second_double_minor_segment_cancels_it(self):
        game = PenaltyStateMachine()
        double_minor = game.assess_penalty(Team.AWAY, "A1", PenaltyType.DOUBLE_MINOR)
        game.advance(120)

        self.assertEqual(double_minor.segments_remaining, 1)
        self.assertIs(game.record_goal(Team.HOME), double_minor)

        self.assertIs(double_minor.status, PenaltyStatus.CANCELLED)
        self.assertEqual(game.strength, "5-on-5")

    def test_double_minor_and_later_minor_keep_distinct_players(self):
        game = PenaltyStateMachine()
        double_minor = game.assess_penalty(Team.AWAY, "A1", PenaltyType.DOUBLE_MINOR)
        later_minor = game.assess_penalty(Team.AWAY, "A2", PenaltyType.MINOR)

        self.assertNotEqual(double_minor.id, later_minor.id)
        self.assertEqual(double_minor.player, "A1")
        self.assertEqual(later_minor.player, "A2")
        self.assertEqual(game.strength, "5-on-3")
        game.record_goal(Team.HOME)
        self.assertIs(double_minor.status, PenaltyStatus.ACTIVE)
        self.assertEqual(double_minor.remaining_seconds, 120)
        self.assertIs(later_minor.status, PenaltyStatus.ACTIVE)

    def test_goal_cancels_later_minor_before_second_double_minor_segment(self):
        game = PenaltyStateMachine()
        double_minor = game.assess_penalty(Team.AWAY, "A1", PenaltyType.DOUBLE_MINOR)
        game.advance(20)
        game.record_goal(Team.HOME)

        game.advance(10)
        single_minor = game.assess_penalty(Team.AWAY, "A2", PenaltyType.MINOR)
        game.advance(10)
        cancelled = game.record_goal(Team.HOME)

        self.assertIs(cancelled, single_minor)
        self.assertIs(single_minor.status, PenaltyStatus.CANCELLED)
        self.assertIs(double_minor.status, PenaltyStatus.ACTIVE)
        self.assertEqual(double_minor.segments_remaining, 1)
        self.assertEqual(double_minor.remaining_seconds, 100)

    def test_short_handed_goal_does_not_cancel_opponent_minor(self):
        game = PenaltyStateMachine()
        game.assess_penalties([
            PenaltyAssessment(Team.HOME, "H1"),
            PenaltyAssessment(Team.HOME, "H2"),
        ])
        minor = game.assess_penalty(Team.AWAY, "A1")

        self.assertEqual(game.strength, "3-on-4")
        self.assertIsNone(game.record_goal(Team.HOME))
        self.assertIs(minor.status, PenaltyStatus.ACTIVE)

    def test_clock_expiry_restores_strength(self):
        game = PenaltyStateMachine()
        penalty = game.assess_penalty(Team.AWAY, "A1", duration_seconds=12)
        game.advance(12)

        self.assertIs(penalty.status, PenaltyStatus.SERVED)
        self.assertEqual(game.strength, "5-on-5")

    def test_cancelled_penalty_activates_queued_penalty(self):
        game = PenaltyStateMachine()
        active, _, queued = game.assess_penalties([
            PenaltyAssessment(Team.AWAY, "A1"),
            PenaltyAssessment(Team.AWAY, "A2"),
            PenaltyAssessment(Team.AWAY, "A3"),
        ])

        self.assertIs(game.cancel_penalty(active.id), active)

        self.assertIs(active.status, PenaltyStatus.CANCELLED)
        self.assertIs(queued.status, PenaltyStatus.ACTIVE)
        self.assertEqual(game.strength, "5-on-3")

    def test_remaining_time_can_be_edited_and_zero_serves_penalty(self):
        game = PenaltyStateMachine()
        penalty = game.assess_penalty(Team.AWAY, "A1", PenaltyType.DOUBLE_MINOR)

        self.assertIs(game.set_remaining_seconds(penalty.id, 45), penalty)
        self.assertEqual(penalty.remaining_seconds, 45)
        self.assertEqual(penalty.segments_remaining, 1)

        game.set_remaining_seconds(penalty.id, 0)

        self.assertIs(penalty.status, PenaltyStatus.SERVED)
        self.assertEqual(game.strength, "5-on-5")

    def test_penalty_type_change_resets_standard_duration(self):
        game = PenaltyStateMachine()
        penalty = game.assess_penalty(Team.AWAY, "Player")
        game.set_remaining_seconds(penalty.id, 75)

        self.assertIs(game.set_penalty_kind(penalty.id, PenaltyType.DOUBLE_MINOR), penalty)
        self.assertEqual(penalty.duration_seconds, 240)
        self.assertEqual(penalty.remaining_seconds, 240)
        self.assertEqual(penalty.segments_remaining, 2)

        game.set_penalty_kind(penalty.id, PenaltyType.MAJOR)
        self.assertEqual(penalty.duration_seconds, 300)
        self.assertEqual(penalty.remaining_seconds, 300)
        self.assertEqual(penalty.segments_remaining, 1)

    def test_game_clock_adjustment_changes_active_penalty_time_only(self):
        game = PenaltyStateMachine()
        active, _, queued = game.assess_penalties([
            PenaltyAssessment(Team.AWAY, "A1"),
            PenaltyAssessment(Team.AWAY, "A2"),
            PenaltyAssessment(Team.AWAY, "A3"),
        ])
        game.advance(10)

        game.adjust_remaining_seconds(1)

        self.assertEqual(active.remaining_seconds, 111)
        self.assertEqual(queued.remaining_seconds, 120)

    def test_game_clock_adjustment_leaves_penalty_not_yet_started(self):
        game = PenaltyStateMachine()
        minor = game.assess_penalty(Team.AWAY, "A1")
        major = game.assess_penalty(Team.HOME, "H1", PenaltyType.MAJOR)

        game.adjust_remaining_seconds(1)
        game.adjust_remaining_seconds(-2)

        self.assertEqual(minor.remaining_seconds, 120)
        self.assertEqual(major.remaining_seconds, 300)

    def test_game_clock_adjustment_changes_penalty_once_started(self):
        game = PenaltyStateMachine()
        started = game.assess_penalty(Team.AWAY, "A1")
        game.advance(1)
        not_started = game.assess_penalty(Team.HOME, "H1")

        game.adjust_remaining_seconds(-1)

        self.assertEqual(started.remaining_seconds, 118)
        self.assertEqual(not_started.remaining_seconds, 120)

    def test_changing_penalty_kind_restarts_it(self):
        game = PenaltyStateMachine()
        penalty = game.assess_penalty(Team.AWAY, "A1")
        game.advance(1)

        game.set_penalty_kind(penalty.id, PenaltyType.DOUBLE_MINOR)
        game.adjust_remaining_seconds(1)

        self.assertEqual(penalty.remaining_seconds, 240)

    def test_clock_adjustment_does_not_adjust_newly_activated_queue(self):
        game = PenaltyStateMachine()
        active, _, queued = game.assess_penalties([
            PenaltyAssessment(Team.AWAY, "A1", duration_seconds=2),
            PenaltyAssessment(Team.AWAY, "A2", duration_seconds=20),
            PenaltyAssessment(Team.AWAY, "A3", duration_seconds=30),
        ])
        game.advance(1)

        game.adjust_remaining_seconds(-1)

        self.assertIs(active.status, PenaltyStatus.SERVED)
        self.assertIs(queued.status, PenaltyStatus.ACTIVE)
        self.assertEqual(queued.remaining_seconds, 30)


if __name__ == "__main__":
    unittest.main()