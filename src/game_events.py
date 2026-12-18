"""Logs the game's events: play starting and stopping, phases, score changes
and penalties.

Events come from comparing the game before and after each change
(game_events), not from the buttons, so they're caught however they happen: a
penalty running out, or a period ending, as well as a click.

EventLog stores them in the run's metrics database (game_events table) and
writes them all to a CSV file for people to read. Each event has its
wall-clock time and the recording under way, if any; its place in the video is
worked out from the recordings table when the CSV is written, because a
recording's start time is only known, and then refined, after it starts.

No player names are logged.
"""
import csv
import os
import queue
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional

# How long to wait before trying again when the CSV can't be written, such as
# while Excel has it open on Windows.
retry_seconds = 5

sides = ('left', 'right')
csv_columns = ('Time', 'Video Time', 'Phase', 'Clock', 'Event', 'Team', 'Details',
               'Left Team', 'Left Score', 'Right Team', 'Right Score', 'Strength', 'Recording')


@dataclass(frozen=True)
class PenaltySnapshot:
    side: str
    kind: str  # minor, double_minor or major
    status: str  # active, queued, served or cancelled
    remaining_seconds: float


@dataclass(frozen=True)
class GameSnapshot:
    phase: str
    clock: str  # As on the overlay (time left); '' if the phase has no time.
    running: bool
    teams: Dict[str, str]
    scores: Dict[str, int]
    strength: str
    penalties: Dict[int, PenaltySnapshot] = field(default_factory=dict)


@dataclass(frozen=True)
class GameEvent:
    event: str
    game: GameSnapshot  # The phase, clock and score to log with it.
    side: Optional[str] = None
    details: str = ''


def format_seconds(seconds):
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    return f'{minutes}:{seconds:02d}'


def format_video_time(seconds):
    # 1:02:03, as QuickTime shows it. Blank before the video's start.
    if seconds is None or seconds < 0:
        return ''
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours}:{minutes:02d}:{seconds:02d}'


def penalty_events(before, after, reason):
    events = []
    for penalty_id, penalty in after.penalties.items():
        kind = penalty.kind.replace('_', ' ')
        old = before.penalties.get(penalty_id)

        def add(event, details=kind):
            events.append(GameEvent(event, after, penalty.side, details))

        if old is None:
            add('Penalty', f'{kind}, waiting to start' if penalty.status == 'queued' else kind)
            continue
        if old.kind != penalty.kind:
            add('Penalty changed', f"{old.kind.replace('_', ' ')} to {kind}")
        elif old.status in ('active', 'queued') and penalty.status in ('active', 'queued'):
            # Otherwise the time only changes with the game clock.
            if old.remaining_seconds != penalty.remaining_seconds and reason in ('goal', 'penalty edit'):
                add('Penalty reduced by goal' if reason == 'goal' else 'Penalty time changed',
                    f'{kind}, {format_seconds(old.remaining_seconds)} to {format_seconds(penalty.remaining_seconds)}')
        if old.status != penalty.status:
            if penalty.status == 'active':
                add('Penalty started')
            elif penalty.status == 'served':
                add('Penalty over')
            elif penalty.status == 'cancelled':
                add('Penalty ended by goal' if reason == 'goal' else 'Penalty removed')
    return events


def game_events(before, after, reason=''):
    """The events between two GameSnapshots. reason is 'goal' for a goal (the
    "+" button) and 'penalty edit' for a penalty changed by hand."""
    events = []
    phase_changed = before.phase != after.phase
    if before.running and not after.running:
        # When changing the phase stops the clock, play stopped in the old one.
        events.append(GameEvent('Play stopped', before if phase_changed else after))
    if phase_changed:
        events.append(GameEvent('Phase', after, details=f'{before.phase} to {after.phase}'))
    for side in sides:
        old, new = before.scores[side], after.scores[side]
        if old != new:
            events.append(GameEvent('Goal' if reason == 'goal' else 'Score changed', after, side, f'{old} to {new}'))
    events += penalty_events(before, after, reason)
    if after.running and not before.running:
        events.append(GameEvent('Play started', after))
    return events


class EventLog:
    """observe() is quick, so it can be called with the game state locked; a
    background thread does the writing."""

    def __init__(self, database_path, csv_path, prepare_database=lambda: None, log=print, clock=time.time):
        self.database_path = database_path
        self.csv_path = csv_path
        # Creates the recordings table, which the CSV's video times come from.
        self.prepare_database = prepare_database
        self.log = log
        self.clock = clock
        self.snapshot = None
        self.queue = queue.Queue()

    def start(self, snapshot, recording_path=None):
        # The app always starts a new game, but may add to an earlier run's
        # log, so mark where each one begins.
        self.snapshot = snapshot
        self.queue.put([(self.clock(), recording_path, GameEvent('App started', snapshot))])
        threading.Thread(target=self._run, daemon=True).start()

    def observe(self, snapshot, reason='', recording_path=None):
        # Does nothing until start().
        if self.snapshot is None:
            return
        now = self.clock()
        events = game_events(self.snapshot, snapshot, reason)
        self.snapshot = snapshot
        if events:
            self.queue.put([(now, recording_path, event) for event in events])

    def refresh(self):
        # A recording's start time changed, and so did its events' video times.
        if self.snapshot is not None:
            self.queue.put([])

    def _run(self):
        unsaved = []
        while True:
            unsaved += self.queue.get()
            while True:
                try:
                    self.prepare_database()
                    self.store(unsaved)
                    unsaved = []
                    self.write_csv()
                    break
                except (OSError, sqlite3.Error) as error:
                    self.log(f'Could not write the game events, trying again in {retry_seconds} s: {error}')
                    time.sleep(retry_seconds)
                    while not self.queue.empty():
                        unsaved += self.queue.get()

    def store(self, entries):
        with closing(sqlite3.connect(self.database_path, timeout=5)) as connection, connection:
            connection.execute('''
                CREATE TABLE IF NOT EXISTS game_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL NOT NULL,
                    phase TEXT NOT NULL,
                    clock TEXT,
                    event TEXT NOT NULL,
                    side TEXT,
                    details TEXT,
                    left_team TEXT,
                    left_score INTEGER,
                    right_team TEXT,
                    right_score INTEGER,
                    strength TEXT,
                    recording_path TEXT
                )
            ''')
            connection.executemany(
                '''INSERT INTO game_events (timestamp, phase, clock, event, side, details, left_team, left_score,
                                            right_team, right_score, strength, recording_path)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                [(timestamp, event.game.phase, event.game.clock or None, event.event, event.side, event.details or None,
                  event.game.teams['left'], event.game.scores['left'], event.game.teams['right'],
                  event.game.scores['right'], event.game.strength, recording_path)
                 for timestamp, recording_path, event in entries],
            )

    def rows(self) -> List[tuple]:
        with closing(sqlite3.connect(self.database_path, timeout=5)) as connection:
            events = connection.execute('''
                SELECT e.timestamp, e.timestamp - r.started_at, e.phase, e.clock, e.event,
                       CASE e.side WHEN 'left' THEN e.left_team WHEN 'right' THEN e.right_team END,
                       e.details, e.left_team, e.left_score, e.right_team, e.right_score, e.strength, e.recording_path
                FROM game_events e LEFT JOIN recordings r ON r.path = e.recording_path
                ORDER BY e.id
            ''').fetchall()
        return [
            (datetime.fromtimestamp(timestamp).strftime('%Y-%m-%d %H:%M:%S'), format_video_time(video_seconds),
             *values, os.path.basename(recording_path or ''))
            for timestamp, video_seconds, *values, recording_path in events
        ]

    def write_csv(self):
        # All of it each time, since the video times can change, and through a
        # second file, so the CSV is always complete.
        temporary_path = f'{self.csv_path}.tmp'
        # utf-8-sig: without the mark, Excel misreads accented letters.
        with open(temporary_path, 'w', encoding='utf-8-sig', newline='') as csv_file:
            writer = csv.writer(csv_file)
            writer.writerow(csv_columns)
            writer.writerows(self.rows())
        os.replace(temporary_path, self.csv_path)
