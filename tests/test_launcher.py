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


class PidFileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        patcher = mock.patch.object(launcher, 'data_dir', directory.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.service = launcher.Service('test', lambda programs: [])

    def test_a_running_process(self):
        launcher.write_pid_file(self.service, psutil.Process(), {'config_file': 'game.yml'})

        self.assertEqual(launcher.running_process(self.service).pid, os.getpid())
        self.assertEqual(launcher.read_pid_file(self.service)['config_file'], 'game.yml')

    def test_a_reused_pid_is_not_ours(self):
        launcher.write_pid_file(self.service, psutil.Process())
        record = launcher.read_pid_file(self.service)
        with open(self.service.pid_file, 'w', encoding='utf-8') as pid_file:
            pid_file.write(f'{{"pid": {record["pid"]}, "create_time": {record["create_time"] - 60}}}')

        self.assertIsNone(launcher.running_process(self.service))

    def test_no_or_unreadable_pid_file(self):
        self.assertIsNone(launcher.running_process(self.service))
        with open(self.service.pid_file, 'w', encoding='utf-8') as pid_file:
            pid_file.write('not json')
        self.assertIsNone(launcher.running_process(self.service))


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
        launcher.write_pid_file(self.service, psutil.Process(), {'log_file': '/somewhere/test.log'})

        self.assertEqual(self.service.current_log_file(), '/somewhere/test.log')

    def test_otherwise_the_latest_runs_log(self):
        self.write_log('2026-01-01-config', 1000)
        latest = self.write_log('2026-01-01-other', 2000)
        self.write_log('2026-01-02-config', 1500)
        open(os.path.join(self.data_dir, 'test.pid'), 'w').close()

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
