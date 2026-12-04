import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from collections import namedtuple
from unittest import mock

import psutil

from src import launcher

Address = namedtuple('Address', 'family address')
Stats = namedtuple('Stats', 'isup')


class LanAddressTests(unittest.TestCase):
    def test_lists_ipv4_of_interfaces_that_are_up_except_loopback(self):
        addresses = {
            'lo0': [Address(socket.AF_INET, '127.0.0.1')],
            'en0': [Address(socket.AF_INET6, 'fe80::1'), Address(socket.AF_INET, '10.0.2.199')],
            'en1': [Address(socket.AF_INET, '192.168.1.20')],
            'en2': [Address(socket.AF_INET, '172.16.0.5')],
        }
        stats = {'lo0': Stats(True), 'en0': Stats(True), 'en1': Stats(True), 'en2': Stats(False)}

        self.assertEqual(launcher.lan_ipv4_addresses(addresses, stats), ['10.0.2.199', '192.168.1.20'])

    def test_skips_interfaces_without_stats_and_duplicates(self):
        addresses = {
            'en0': [Address(socket.AF_INET, '10.0.0.2')],
            'bridge0': [Address(socket.AF_INET, '10.0.0.2')],
            'gone0': [Address(socket.AF_INET, '10.0.0.3')],
        }
        stats = {'en0': Stats(True), 'bridge0': Stats(True)}

        self.assertEqual(launcher.lan_ipv4_addresses(addresses, stats), ['10.0.0.2'])


class FfmpegTests(unittest.TestCase):
    def filters_output(self, *names):
        lines = [' T.. = Timeline support', ' ------']
        lines += [f" T.C {name:<16} V->V       Some filter." for name in names]
        return subprocess.CompletedProcess([], 0, stdout='\n'.join(lines), stderr='')

    def test_finds_drawtext_in_the_filter_list(self):
        with mock.patch.object(launcher.subprocess, 'run', return_value=self.filters_output('crop', 'drawtext')):
            self.assertTrue(launcher.ffmpeg_has_drawtext('ffmpeg'))

    def test_a_build_without_drawtext(self):
        with mock.patch.object(launcher.subprocess, 'run', return_value=self.filters_output('crop', 'drawbox')):
            self.assertFalse(launcher.ffmpeg_has_drawtext('ffmpeg'))

    def test_an_ffmpeg_that_cannot_run(self):
        with mock.patch.object(launcher.subprocess, 'run', side_effect=OSError):
            self.assertFalse(launcher.ffmpeg_has_drawtext('ffmpeg'))

    def test_an_ffmpeg_without_drawtext_is_an_error(self):
        with mock.patch.object(launcher, 'homebrew_ffmpeg_full_dirs', ()), \
                mock.patch.object(launcher.shutil, 'which', return_value='/usr/bin/ffmpeg'), \
                mock.patch.object(launcher, 'ffmpeg_has_drawtext', return_value=False):
            with self.assertRaisesRegex(launcher.LaunchError, 'no drawtext'):
                launcher.find_ffmpeg_dir()

    def test_no_ffmpeg_is_an_error(self):
        with mock.patch.object(launcher, 'homebrew_ffmpeg_full_dirs', ()), \
                mock.patch.object(launcher.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(launcher.LaunchError, 'not found'):
                launcher.find_ffmpeg_dir()


class SampleStreamTests(unittest.TestCase):
    def test_start_times(self):
        cases = {
            '0:20': 20,
            '4:05': 245,
            '1:05:32': 3932,
            '90': 90,
            ' 4:05 ': 245,
        }
        for text, seconds in cases.items():
            with self.subTest(text=text):
                self.assertEqual(launcher.parse_start_time(text), seconds)

    def test_unrecognized_start_times_are_the_beginning(self):
        for text in (None, '', 'abc', '4:5x', '1:60', '1:2:3:4', '-0:20', '4.5', ':20', '4:'):
            with self.subTest(text=text):
                self.assertEqual(launcher.parse_start_time(text), 0)

    def test_concat_list_starts_the_first_pass_part_way_in(self):
        lines = launcher.concat_list('/videos/game.mp4', 245, full_passes=2).splitlines()
        self.assertEqual(lines, [
            "file '/videos/game.mp4'",
            'inpoint 245',
            "file '/videos/game.mp4'",
            "file '/videos/game.mp4'",
        ])

    def test_concat_list_quotes_apostrophes(self):
        lines = launcher.concat_list("/videos/it's.mp4", 20, full_passes=0).splitlines()
        self.assertEqual(lines[0], "file '/videos/it'\\''s.mp4'")

    def test_command_reads_the_concat_list_only_when_starting_later(self):
        later = launcher.sample_stream_command('ffmpeg', 'game.mp4', '/tmp/list.txt')
        self.assertEqual(later[later.index('-i') + 1], '/tmp/list.txt')
        self.assertIn('concat', later)
        beginning = launcher.sample_stream_command('ffmpeg', 'game.mp4')
        self.assertEqual(beginning[beginning.index('-i') + 1], 'game.mp4')
        self.assertNotIn('concat', beginning)


    def test_format_position(self):
        self.assertEqual(launcher.format_position(5), '0:05')
        self.assertEqual(launcher.format_position(605.9), '10:05')
        self.assertEqual(launcher.format_position(3932), '1:05:32')

    def test_playback_position_wraps_with_the_loop(self):
        self.assertEqual(launcher.playback_position(600, 30, 3600), 630)
        self.assertEqual(launcher.playback_position(3500, 200, 3600), 100)
        self.assertEqual(launcher.playback_position(3500, 200, None), 3700)

    def test_jump_ahead_wraps_past_the_end(self):
        self.assertEqual(launcher.jump_position(630.4, 600, 3600), 1230)
        self.assertEqual(launcher.jump_position(3300, 600, 3600), 300)
        self.assertEqual(launcher.jump_position(3300, 600, None), 3900)

    def test_jump_back_stops_at_the_beginning(self):
        self.assertEqual(launcher.jump_position(1230, -600, 3600), 630)
        self.assertEqual(launcher.jump_position(300, -600, 3600), 0)

    def test_decode_keys(self):
        cases = {
            '\x1b[C': 'right', '\x1bOC': 'right', '\xe0M': 'right', '\x00M': 'right',
            '\x1b[D': 'left', '\x1bOD': 'left', '\xe0K': 'left', '\x00K': 'left',
            'q': 'quit', 'Q': 'quit',
            '\x1b[A': None, 'x': None, '\x1b': None,
        }
        for text, key in cases.items():
            with self.subTest(text=text):
                self.assertEqual(launcher.decode_key(text), key)

    def test_video_duration(self):
        result = subprocess.CompletedProcess([], 0, stdout='3600.250000\n', stderr='')
        with mock.patch.object(launcher.subprocess, 'run', return_value=result):
            self.assertEqual(launcher.video_duration('ffprobe', 'game.mp4'), 3600.25)

    def test_unknown_video_duration(self):
        result = subprocess.CompletedProcess([], 0, stdout='N/A\n', stderr='')
        with mock.patch.object(launcher.subprocess, 'run', return_value=result):
            self.assertIsNone(launcher.video_duration('ffprobe', 'game.mp4'))
        self.assertIsNone(launcher.video_duration(None, 'game.mp4'))


class PidFileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        patcher = mock.patch.object(launcher, 'data_dir', directory.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.service = launcher.Service('test', lambda programs: [])
        self.run_data_dir = os.path.join(directory.name, '2026-01-01-config')
        os.makedirs(self.run_data_dir)

    def test_a_running_process(self):
        launcher.write_pid_file(self.service, psutil.Process(), self.run_data_dir, {'config_file': 'game.yml'})

        self.assertEqual(launcher.running_process(self.service).pid, os.getpid())
        self.assertEqual(launcher.read_pid_file(self.service)['config_file'], 'game.yml')

    def test_a_reused_pid_is_not_ours(self):
        launcher.write_pid_file(self.service, psutil.Process(), self.run_data_dir)
        record = launcher.read_pid_file(self.service)
        with open(self.service.current_pid_file(), 'w', encoding='utf-8') as pid_file:
            pid_file.write(f'{{"pid": {record["pid"]}, "create_time": {record["create_time"] - 60}}}')

        self.assertIsNone(launcher.running_process(self.service))

    def test_no_or_unreadable_pid_file(self):
        self.assertIsNone(launcher.running_process(self.service))
        with open(self.service.pid_file_in(self.run_data_dir), 'w', encoding='utf-8') as pid_file:
            pid_file.write('not json')
        self.assertIsNone(launcher.running_process(self.service))

    def test_found_in_an_earlier_days_run(self):
        # Started before midnight, stopped after.
        launcher.write_pid_file(self.service, psutil.Process(), self.run_data_dir)
        os.makedirs(os.path.join(launcher.data_dir, '2026-01-02-config'))

        self.assertEqual(launcher.running_process(self.service).pid, os.getpid())
        launcher.remove_pid_file(self.service)
        self.assertIsNone(self.service.current_pid_file())


class CurrentLogFileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data_dir = directory.name
        patcher = mock.patch.object(launcher, 'data_dir', self.data_dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.service = launcher.Service('test', lambda programs: [])

    def write_log(self, run, modified):
        os.makedirs(os.path.join(self.data_dir, run), exist_ok=True)
        path = os.path.join(self.data_dir, run, 'test.log')
        open(path, 'w').close()
        os.utime(path, (modified, modified))
        return path

    def test_the_log_recorded_in_the_pid_file(self):
        self.write_log('2026-01-02-config', 2000)
        launcher.write_pid_file(self.service, psutil.Process(), os.path.join(self.data_dir, '2026-01-02-config'),
                                {'log_file': '/somewhere/test.log'})

        self.assertEqual(self.service.current_log_file(), '/somewhere/test.log')

    def test_otherwise_the_latest_runs_log(self):
        self.write_log('2026-01-01-config', 1000)
        latest = self.write_log('2026-01-01-other', 2000)
        self.write_log('2026-01-02-config', 1500)
        open(os.path.join(self.data_dir, '2026-01-01-config', 'test.pid'), 'w').close()

        self.assertEqual(self.service.current_log_file(), latest)

    def test_no_logs(self):
        self.assertIsNone(self.service.current_log_file())
        with mock.patch.object(launcher, 'data_dir', os.path.join(self.data_dir, 'missing')):
            self.assertIsNone(self.service.current_log_file())


class StopTests(unittest.TestCase):
    def test_stops_a_process_and_its_children(self):
        # A parent that starts a child and then waits, like the app and its FFmpeg.
        script = 'import subprocess, sys, time; subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]); time.sleep(60)'
        parent = subprocess.Popen([sys.executable, '-c', script])
        self.addCleanup(parent.wait)
        process = psutil.Process(parent.pid)
        for _ in range(50):
            children = process.children()
            if children:
                break
            time.sleep(0.1)
        self.assertEqual(len(children), 1)

        self.assertTrue(launcher.stop_process_tree(process, timeout=5))
        self.assertFalse(children[0].is_running())


if __name__ == '__main__':
    unittest.main()
