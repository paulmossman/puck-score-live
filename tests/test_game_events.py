import csv
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from dataclasses import replace

from src.game_events import EventLog, GameSnapshot, PenaltySnapshot, csv_columns, format_video_time, game_events

base = GameSnapshot('Period 1', '10:00', False, {'left': 'Reds', 'right': 'Blues'}, {'left': 0, 'right': 0}, '5-on-5')


def minor(status='active', remaining=120, kind='minor'):
    return PenaltySnapshot('right', kind, status, remaining)


def names(before, after, reason=''):
    return [(event.event, event.details) for event in game_events(before, after, reason)]


class GameEventsTests(unittest.TestCase):
    def penalty_change(self, before, after, reason=''):
        return names(replace(base, penalties={1: before}), replace(base, penalties={1: after}), reason)

    def test_clock_ticking_is_not_an_event(self):
        before = replace(base, running=True, penalties={1: minor()})
        after = replace(before, clock='9:59', penalties={1: minor(remaining=119)})
        self.assertEqual(names(before, after), [])

    def test_play_starts_and_stops(self):
        running = replace(base, running=True)
        self.assertEqual(names(base, running), [('Play started', '')])
        self.assertEqual(names(running, base), [('Play stopped', '')])

    def test_phase_change_stops_play_in_the_old_phase(self):
        before = replace(base, running=True, clock='0:07')
        events = game_events(before, replace(base, phase='Period 2'))
        self.assertEqual([(e.event, e.game.phase, e.game.clock) for e in events],
                         [('Play stopped', 'Period 1', '0:07'), ('Phase', 'Period 2', '10:00')])

    def test_goal_and_score_typed_in(self):
        after = replace(base, scores={'left': 1, 'right': 0})
        self.assertEqual(names(base, after, 'goal'), [('Goal', '0 to 1')])
        self.assertEqual(names(after, base), [('Score changed', '1 to 0')])

    def test_penalty_assessed(self):
        self.assertEqual(names(base, replace(base, penalties={1: minor()})), [('Penalty', 'minor')])
        self.assertEqual(names(base, replace(base, penalties={1: minor('queued')})),
                         [('Penalty', 'minor, waiting to start')])

    def test_penalty_ends(self):
        self.assertEqual(self.penalty_change(minor(), minor('served', 0)), [('Penalty over', 'minor')])
        self.assertEqual(self.penalty_change(minor(), minor('cancelled', 0), 'penalty edit'), [('Penalty removed', 'minor')])
        self.assertEqual(self.penalty_change(minor(), minor('cancelled', 0), 'goal'), [('Penalty ended by goal', 'minor')])
        self.assertEqual(self.penalty_change(minor('queued'), minor()), [('Penalty started', 'minor')])

    def test_penalty_changed(self):
        self.assertEqual(self.penalty_change(minor(), minor(remaining=300, kind='major'), 'penalty edit'),
                         [('Penalty changed', 'minor to major')])
        self.assertEqual(self.penalty_change(minor(), minor(remaining=90), 'penalty edit'),
                         [('Penalty time changed', 'minor, 2:00 to 1:30')])
        self.assertEqual(
            self.penalty_change(minor(remaining=200, kind='double_minor'), minor(kind='double_minor'), 'goal'),
            [('Penalty reduced by goal', 'double minor, 3:20 to 2:00')])

    def test_video_time(self):
        self.assertEqual(format_video_time(3723.9), '1:02:03')
        self.assertEqual(format_video_time(-0.5), '')
        self.assertEqual(format_video_time(None), '')


class EventLogTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = os.path.join(directory.name, 'm.sqlite3')
        self.csv_path = os.path.join(directory.name, 'game-events.csv')
        self.execute('CREATE TABLE recordings (path TEXT UNIQUE, started_at REAL)')
        self.now = 1000.0
        self.log = EventLog(self.database, self.csv_path, log=lambda message: None, clock=lambda: self.now)

    def execute(self, sql, values=()):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            return connection.execute(sql, values).fetchall()

    def wait_for_rows(self, condition):
        end = time.monotonic() + 5
        rows = []
        while time.monotonic() < end:
            if os.path.exists(self.csv_path):
                with open(self.csv_path, encoding='utf-8-sig', newline='') as csv_file:
                    rows = list(csv.DictReader(csv_file))
                if condition(rows):
                    return rows
            time.sleep(0.02)
        self.fail(f'timed out: {rows}')

    def test_logs_to_database_and_csv(self):
        self.log.start(base)
        self.now = 1065.0
        self.log.observe(replace(base, scores={'left': 0, 'right': 1}), 'goal', 'recordings/a.mov')
        rows = self.wait_for_rows(lambda rows: len(rows) == 2)
        self.assertEqual(tuple(rows[0]), csv_columns)
        self.assertEqual(rows[0]['Event'], 'App started')
        goal = rows[1]
        self.assertEqual((goal['Event'], goal['Team'], goal['Phase'], goal['Clock'], goal['Right Score'], goal['Recording']),
                         ('Goal', 'Blues', 'Period 1', '10:00', '1', 'a.mov'))
        self.assertEqual(goal['Video Time'], '')
        self.assertEqual(self.execute('SELECT timestamp, event, side FROM game_events WHERE id = 2'), [(1065.0, 'Goal', 'right')])
        # The recording's start becomes known only after the event.
        self.execute("INSERT INTO recordings VALUES ('recordings/a.mov', 1000)")
        self.log.refresh()
        self.wait_for_rows(lambda rows: rows[1]['Video Time'] == '0:01:05')

    def test_nothing_before_start(self):
        self.log.observe(replace(base, running=True))
        self.assertTrue(self.log.queue.empty())


if __name__ == '__main__':
    unittest.main()
