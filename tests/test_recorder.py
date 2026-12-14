import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from datetime import datetime

from src import recorder
from src.recorder import IncomingRecorder, Recording, is_hevc, progress_seconds, record_command, recording_file_name, unused_path


class CommandTests(unittest.TestCase):
    def test_copies_to_fragmented_mov(self):
        command = record_command('rtmp://localhost/live', '/r/a.mov')
        self.assertEqual(command[command.index('-i') + 1], 'rtmp://localhost/live')
        self.assertEqual(command[command.index('-c') + 1], 'copy')
        self.assertIn('+frag_keyframe+empty_moov+default_base_moof', command)
        self.assertEqual(command[-3:], ['-f', 'mov', '/r/a.mov'])
        self.assertNotIn('-tag:v', command)

    def test_hevc_is_tagged_for_quicktime(self):
        command = record_command('rtmp://x/y', '/r/a.mov', hevc=True)
        self.assertEqual(command[command.index('-tag:v') + 1], 'hvc1')

    def test_is_hevc_from_mediamtx_tracks(self):
        self.assertTrue(is_hevc(['H265', 'MPEG-4 Audio']))
        self.assertFalse(is_hevc(['H264', 'MPEG-4 Audio']))
        self.assertFalse(is_hevc(None))

    def test_file_name_is_local_start_time(self):
        start = datetime(2026, 12, 13, 19, 5, 3).timestamp()
        self.assertEqual(recording_file_name(start), 'incoming-2026-12-13-190503.mov')

    def test_unused_path_adds_a_number(self):
        with tempfile.TemporaryDirectory() as directory:
            open(os.path.join(directory, 'a.mov'), 'w').close()
            open(os.path.join(directory, 'a-2.mov'), 'w').close()
            self.assertEqual(unused_path(directory, 'a.mov'), os.path.join(directory, 'a-3.mov'))
            self.assertEqual(unused_path(directory, 'b.mov'), os.path.join(directory, 'b.mov'))

    def test_progress_seconds(self):
        self.assertEqual(progress_seconds('out_time_us=2500000\n'), 2.5)
        self.assertIsNone(progress_seconds('out_time=00:00:02.500000\n'))
        self.assertIsNone(progress_seconds('out_time_us=N/A\n'))
        self.assertIsNone(progress_seconds('out_time_us=-5\n'))


class StartTimeTests(unittest.TestCase):
    def test_keeps_the_earliest_estimate(self):
        recording = Recording('/r/a.mov', 'rtmp://x/y', launched_at=100.0)
        self.assertTrue(recording.note_progress(1.0, 102.5))
        self.assertEqual(recording.started_at, 101.5)
        # Reported late: a worse estimate, so not used.
        self.assertFalse(recording.note_progress(2.0, 103.8))
        self.assertEqual(recording.started_at, 101.5)
        self.assertTrue(recording.note_progress(3.0, 104.2))
        self.assertEqual(recording.started_at, 101.2)
        self.assertEqual(recording.seconds, 3.0)

    def test_estimate_settles_after_a_while(self):
        recording = Recording('/r/a.mov', 'rtmp://x/y', launched_at=100.0)
        recording.note_progress(1.0, 102.0)
        self.assertFalse(recording.note_progress(100.0, 100.0 + recorder.start_estimate_seconds + 100.5))
        self.assertEqual(recording.started_at, 101.0)


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'needs ffmpeg and ffprobe')
class RecordingTests(unittest.TestCase):
    """Records a generated FLV file (as the stream would arrive by RTMP) with
    a real FFmpeg, read in real time."""

    @classmethod
    def setUpClass(cls):
        cls.source_dir = tempfile.mkdtemp()
        cls.source = os.path.join(cls.source_dir, 'source.flv')
        subprocess.run(
            ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=320x180:r=30', '-f', 'lavfi', '-i', 'sine',
             '-c:v', 'libx264', '-g', '30', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-t', '30', '-f', 'flv', cls.source],
            check=True,
        )

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.source_dir)

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory)
        self.events = []
        self.recorder = IncomingRecorder(
            self.directory,
            log=lambda message: None,
            on_started=lambda r: self.events.append('started'),
            on_finished=lambda r: self.events.append('finished'),
        )
        # -re reads the file in real time, like a live stream; -rtmp_live is
        # an RTMP option, so it's left out for a file.
        self.recorder.popen = self.popen_reading_in_real_time

    @staticmethod
    def popen_reading_in_real_time(command, **kwargs):
        command = list(command)
        index = command.index('-rtmp_live')
        command[index:index + 2] = ['-re']
        return subprocess.Popen(command, **kwargs)

    def wait_for(self, condition, timeout=15):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if condition():
                return
            time.sleep(0.1)
        self.fail('timed out')

    def probe(self, path):
        result = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_entries', 'format=duration:stream=codec_name,width,height',
             '-of', 'json', path],
            capture_output=True, text=True,
        )
        return json.loads(result.stdout or '{}')

    def test_records_playable_file_and_stops_cleanly(self):
        recording = self.recorder.start(self.source)
        self.wait_for(lambda: recording.seconds >= 3)
        self.assertIn('started', self.events)
        self.assertAlmostEqual(recording.started_at, recording.launched_at, delta=2)
        # Readable while it's still being written.
        self.assertGreater(float(self.probe(recording.path)['format']['duration']), 1)
        self.recorder.stop()
        self.wait_for(lambda: 'finished' in self.events)
        self.assertFalse(self.recorder.running())
        self.assertIsNone(recording.error)
        info = self.probe(recording.path)
        self.assertEqual(
            [(s['codec_name'], s.get('width')) for s in info['streams']],
            [('h264', 320), ('aac', None)],
        )
        self.assertGreater(float(info['format']['duration']), 2.5)
        self.assertTrue(self.recorder.status()['file'].startswith('incoming-'))

    def test_file_survives_ffmpeg_being_killed(self):
        recording = self.recorder.start(self.source)
        self.wait_for(lambda: recording.seconds >= 3)
        self.recorder.process.kill()
        self.wait_for(lambda: 'finished' in self.events)
        self.assertGreater(float(self.probe(recording.path)['format']['duration']), 2)

    def test_does_not_restart_at_once(self):
        self.assertIsNotNone(self.recorder.start(self.source))
        self.recorder.stop()
        self.wait_for(lambda: not self.recorder.running())
        self.assertIsNone(self.recorder.start(self.source))


if __name__ == '__main__':
    unittest.main()
