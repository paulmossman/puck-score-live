"""Records the incoming stream to a .mov file, as it arrives.

The video and audio are copied, not re-encoded: the file has the phone's
resolution, codec and bitrate, and costs next to no CPU. It's fragmented
(a self-contained piece at each keyframe), so it plays in QuickTime up to the
last keyframe even if FFmpeg is killed or the app crashes, and can be read
while it's still being written.

Each start is a new file, named for its start time. `started_at` is the
wall-clock time of the file's time 0, so events logged with wall-clock
timestamps can be lined up with the video.
"""
import os
import subprocess
import threading
import time
from datetime import datetime

# How long a stop waits for FFmpeg to finish after 'q', before terminating it.
stop_timeout_seconds = 5
# FFmpeg's time-0 estimate (started_at) is refined over this many seconds of
# progress reports.
start_estimate_seconds = 30
# Least time between starts, so a stream that FFmpeg keeps failing on doesn't
# start a new file every second.
restart_interval_seconds = 5


def recording_file_name(start_time, extension='.mov'):
    # incoming-2026-12-13-190503.mov, local time.
    return f"incoming-{datetime.fromtimestamp(start_time).strftime('%Y-%m-%d-%H%M%S')}{extension}"


def unused_path(directory, name):
    path = os.path.join(directory, name)
    stem, extension = os.path.splitext(name)
    number = 2
    while os.path.exists(path):
        path = os.path.join(directory, f'{stem}-{number}{extension}')
        number += 1
    return path


def is_hevc(tracks):
    # tracks: MediaMTX's codec names for the stream, such as ["H265", "MPEG-4 Audio"].
    return any(str(track).upper() in ('H265', 'HEVC') for track in tracks or ())


def record_command(input_url, path, hevc=False, start_time=None, ffmpeg='ffmpeg'):
    command = [
        ffmpeg, '-hide_banner', '-nostats', '-loglevel', 'warning',
        '-rtmp_live', 'live',
        '-i', input_url,
        # Every video and audio stream the phone sends, but not data.
        '-map', '0:v?', '-map', '0:a?',
        '-c', 'copy',
    ]
    if hevc:
        # QuickTime only opens HEVC tagged hvc1; FFmpeg's default is hev1.
        command += ['-tag:v', 'hvc1']
    if start_time is not None:
        command += ['-metadata', f"creation_time={datetime.fromtimestamp(start_time).astimezone().isoformat(timespec='seconds')}"]
    command += [
        # A fragment at each keyframe, each playable without the end of the
        # file, which a crash never writes; each written out at once, so the
        # file is always complete to the last keyframe.
        '-movflags', '+frag_keyframe+empty_moov+default_base_moof',
        '-flush_packets', '1',
        '-stats_period', '1', '-progress', 'pipe:1',
        '-f', 'mov', path,
    ]
    return command


def progress_seconds(line):
    # Seconds of the file written, from FFmpeg's "out_time_us=..." progress
    # line, or None for any other line.
    key, _, value = line.strip().partition('=')
    if key != 'out_time_us':
        return None
    try:
        microseconds = int(value)
    except ValueError:
        return None
    return microseconds / 1_000_000 if microseconds >= 0 else None


class Recording:
    def __init__(self, path, input_url, launched_at):
        self.path = path
        self.input_url = input_url
        self.launched_at = launched_at
        # Wall-clock time of the file's time 0: None until FFmpeg reports
        # progress. Each report gives now minus the seconds written; the least
        # is the one with the least delay, so it's kept.
        self.started_at = None
        self.ended_at = None
        self.seconds = 0.0
        self.error = None

    def note_progress(self, seconds, now):
        self.seconds = seconds
        estimate = now - seconds
        if self.started_at is None or (now - self.launched_at < start_estimate_seconds and estimate < self.started_at):
            self.started_at = estimate
            return True
        return False


class IncomingRecorder:
    """One FFmpeg recording at a time. on_started(recording) is called once
    started_at is first known, on_updated(recording) when it's refined, and
    on_finished(recording) when FFmpeg exits; all from FFmpeg's watcher threads."""

    def __init__(self, directory, log=print, on_started=None, on_updated=None, on_finished=None,
                 ffmpeg='ffmpeg', popen=subprocess.Popen, clock=time.time):
        self.directory = directory
        self.log = log
        self.on_started = on_started or (lambda recording: None)
        self.on_updated = on_updated or (lambda recording: None)
        self.on_finished = on_finished or (lambda recording: None)
        self.ffmpeg = ffmpeg
        self.popen = popen
        self.clock = clock
        self.lock = threading.Lock()
        self.process = None
        self.recording = None
        # The last recording, kept after it ends for the UI's status.
        self.last = None
        self.last_start_attempt = None

    def running(self):
        with self.lock:
            return self.process is not None and self.process.poll() is None

    def pid(self):
        # The recording FFmpeg's process ID, or None when not recording.
        with self.lock:
            running = self.process is not None and self.process.poll() is None
            return self.process.pid if running else None

    def path(self):
        # The file being recorded, or None when not recording.
        with self.lock:
            running = self.process is not None and self.process.poll() is None
            return self.recording.path if running else None

    def input_url(self):
        with self.lock:
            return self.recording.input_url if self.recording else None

    def start(self, input_url, hevc=False):
        now = self.clock()
        with self.lock:
            if self.process is not None and self.process.poll() is None:
                return None
            if self.last_start_attempt is not None and now - self.last_start_attempt < restart_interval_seconds:
                return None
            self.last_start_attempt = now
            os.makedirs(self.directory, exist_ok=True)
            path = unused_path(self.directory, recording_file_name(now))
            recording = Recording(path, input_url, now)
            command = record_command(input_url, path, hevc, now, self.ffmpeg)
            self.log(f"Recording the incoming stream to {path}")
            try:
                process = self.popen(
                    command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
            except OSError as error:
                recording.error = str(error)
                recording.ended_at = now
                self.last = recording
                self.log(f"Could not start recording: {error}")
                return None
            self.process = process
            self.recording = recording
            self.last = recording
        threading.Thread(target=self._watch_progress, args=(process, recording), daemon=True).start()
        threading.Thread(target=self._watch_errors, args=(process, recording), daemon=True).start()
        return recording

    def stop(self):
        with self.lock:
            process = self.process
        if process is None:
            return
        # 'q' lets FFmpeg finish the last fragment; on Windows terminate()
        # would kill it outright.
        try:
            process.stdin.write('q\n')
            process.stdin.flush()
        except (OSError, ValueError):
            pass
        try:
            process.wait(timeout=stop_timeout_seconds)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=stop_timeout_seconds)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def status(self):
        with self.lock:
            recording = self.last
            running = self.process is not None and self.process.poll() is None and recording is self.recording
        if recording is None:
            return {'recording': False, 'file': None, 'size_bytes': None, 'seconds': None, 'error': None}
        try:
            size = os.path.getsize(recording.path)
        except OSError:
            size = None
        return {
            'recording': running,
            'file': os.path.basename(recording.path),
            'size_bytes': size,
            'seconds': round(recording.seconds, 1),
            'error': recording.error,
        }

    def _watch_progress(self, process, recording):
        for line in process.stdout:
            seconds = progress_seconds(line)
            if seconds is None:
                continue
            first = recording.started_at is None
            if recording.note_progress(seconds, self.clock()):
                (self.on_started if first else self.on_updated)(recording)

    def _watch_errors(self, process, recording):
        last_line = None
        for line in process.stderr:
            line = line.strip()
            if line:
                last_line = line
                self.log(f"Recorder FFmpeg: {line}")
        return_code = process.wait()
        recording.ended_at = self.clock()
        if return_code != 0 and last_line:
            recording.error = last_line
        with self.lock:
            if self.process is process:
                self.process = None
                self.recording = None
        self.log(f"Recording ended ({recording.seconds:.0f} s, FFmpeg exit code {return_code}): {recording.path}")
        self.on_finished(recording)
