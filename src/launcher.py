"""Starts, stops and watches MediaMTX and the app, on macOS, Linux or Windows.

Run from the repository root with the venv's Python (ops.yml does this):

    python src/launcher.py start [config-file]
    python src/launcher.py stop
    python src/launcher.py restart [config-file]
    python src/launcher.py status
    python src/launcher.py logs
    python src/launcher.py ips
    python src/launcher.py sample-stream <video-file> [start-time]

While sample-stream runs, the left and right arrow keys jump back and ahead
10 minutes, and q quits.

MediaMTX and the app run in the background, detached from the terminal, each
with a PID file in data/ and a log in the run's data directory
(data/<YYYY-MM-DD>-<config file name>/).
"""

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional, Sequence

import psutil

repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
data_dir = os.path.join(repo_dir, 'data')
app_port = 5001
stop_timeout_seconds = 10
# How long a process must survive after starting to count as started. It
# catches immediate failures, such as a port that's already in use.
startup_check_seconds = 2
# Where Homebrew puts ffmpeg-full, which is keg-only (not on PATH). Plain
# Homebrew ffmpeg has no drawtext filter, which the overlay needs.
homebrew_ffmpeg_full_dirs = ('/opt/homebrew/opt/ffmpeg-full/bin', '/usr/local/opt/ffmpeg-full/bin')


class LaunchError(Exception):
    """Something the user has to fix, e.g. a missing program."""


@dataclass(frozen=True)
class Service:
    name: str
    # Builds the command line, given the programs found by find_programs().
    command: Callable[[Dict[str, str]], List[str]]

    # What its command line looks like, for finding it without its PID file:
    # the start of the program's name, and the repository file it's given.
    program: str = ''
    argument: str = ''

    @property
    def pid_file(self) -> str:
        # In data/ itself, not the run's data directory: it's about what's
        # running now, and deleting a run's data mustn't lose track of it.
        return os.path.join(data_dir, f'{self.name}.pid')

    def log_file_in(self, run_data_dir: str) -> str:
        return os.path.join(run_data_dir, f'{self.name}.log')

    def current_log_file(self) -> Optional[str]:
        """The log of the running process, or else of the latest run."""
        log_file = (read_pid_file(self) or {}).get('log_file')
        if log_file:
            return log_file
        logs = [os.path.join(data_dir, entry, f'{self.name}.log') for entry in os.listdir(data_dir)] \
            if os.path.isdir(data_dir) else []
        logs = [log for log in logs if os.path.isfile(log)]
        return max(logs, key=os.path.getmtime) if logs else None


services = (
    Service('mediamtx', lambda programs: [programs['mediamtx'], os.path.join(repo_dir, 'mediamtx.yml')],
            'mediamtx', os.path.join(repo_dir, 'mediamtx.yml')),
    Service('app', lambda programs: [sys.executable, os.path.join(repo_dir, 'src', 'app.py')],
            'python', os.path.join(repo_dir, 'src', 'app.py')),
)


# --- Network ---------------------------------------------------------------

def lan_ipv4_addresses(interface_addresses=None, interface_stats=None) -> List[str]:
    """The IPv4 addresses of the interfaces that are up, except loopback.

    MediaMTX offers these to WebRTC clients, so a browser on another device
    can reach the preview.
    """
    interface_addresses = psutil.net_if_addrs() if interface_addresses is None else interface_addresses
    interface_stats = psutil.net_if_stats() if interface_stats is None else interface_stats
    addresses = []
    for interface, entries in interface_addresses.items():
        stats = interface_stats.get(interface)
        if stats is None or not stats.isup:
            continue
        for entry in entries:
            if entry.family == socket.AF_INET and not entry.address.startswith('127.') and entry.address not in addresses:
                addresses.append(entry.address)
    return addresses


def default_route_ipv4_address() -> Optional[str]:
    """The local IPv4 address used to reach the internet, or None if offline."""
    # Connecting a UDP socket sends nothing; it only picks the route.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(('8.8.8.8', 53))
        except OSError:
            return None
        return probe.getsockname()[0]


# --- Programs --------------------------------------------------------------

def find_ffmpeg_dir() -> str:
    """The directory with an ffmpeg that has the drawtext filter."""
    candidates = [*homebrew_ffmpeg_full_dirs]
    on_path = shutil.which('ffmpeg')
    if on_path:
        candidates.append(os.path.dirname(on_path))
    checked = []
    for directory in candidates:
        ffmpeg = shutil.which('ffmpeg', path=directory)
        if not ffmpeg or directory in checked:
            continue
        checked.append(directory)
        if ffmpeg_has_drawtext(ffmpeg):
            return directory
    if checked:
        raise LaunchError(
            f"The ffmpeg in {', '.join(checked)} has no drawtext filter, which the overlay needs. "
            'Install a full build (on macOS: brew install ffmpeg-full).'
        )
    raise LaunchError('ffmpeg not found. Run ops up.')


def ffmpeg_has_drawtext(ffmpeg: str) -> bool:
    try:
        result = subprocess.run([ffmpeg, '-hide_banner', '-filters'], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return any(line.split()[1:2] == ['drawtext'] for line in result.stdout.splitlines())


def find_programs() -> Dict[str, str]:
    mediamtx = shutil.which('mediamtx')
    if not mediamtx:
        raise LaunchError('mediamtx not found. Run ops up.')
    return {'mediamtx': mediamtx, 'ffmpeg_dir': find_ffmpeg_dir()}


# --- PID files -------------------------------------------------------------
# A PID file holds the process's PID and start time, so a PID that has since
# been reused by another program isn't mistaken for ours.

def write_pid_file(service: Service, process: psutil.Process, extra: Optional[dict] = None):
    record = {'pid': process.pid, 'create_time': process.create_time(), **(extra or {})}
    with open(service.pid_file, 'w', encoding='utf-8') as pid_file:
        json.dump(record, pid_file)


def read_pid_file(service: Service) -> Optional[dict]:
    try:
        with open(service.pid_file, encoding='utf-8') as pid_file:
            record = json.load(pid_file)
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def running_process(service: Service) -> Optional[psutil.Process]:
    return recorded_process(service) or find_process(service)


def find_process(service: Service) -> Optional[psutil.Process]:
    """The service's process, found by its command line: its PID file may have
    been deleted, or it may have been started without the launcher."""
    if not service.argument:
        return None
    for process in psutil.process_iter():
        try:
            command = process.cmdline()
            if (len(command) == 2 and command[1] == service.argument
                    and os.path.basename(command[0]).lower().startswith(service.program)):
                return process
        except (psutil.Error, OSError):
            continue
    return None


def recorded_process(service: Service) -> Optional[psutil.Process]:
    record = read_pid_file(service)
    if not record:
        return None
    try:
        process = psutil.Process(int(record['pid']))
        if abs(process.create_time() - float(record['create_time'])) > 1:
            return None
        if process.status() == psutil.STATUS_ZOMBIE:
            return None
        return process
    except (psutil.Error, KeyError, TypeError, ValueError):
        return None


def remove_pid_file(service: Service):
    try:
        os.remove(service.pid_file)
    except FileNotFoundError:
        pass


# --- Starting and stopping -------------------------------------------------

def detached_process_options() -> dict:
    # Detached from the terminal, so closing it or pressing Ctrl-C there
    # doesn't stop the process.
    if os.name == 'nt':
        return {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS}
    return {'start_new_session': True}


def start_service(service: Service, programs: Dict[str, str], env: Dict[str, str], log_file: str, extra: Optional[dict] = None):
    with open(log_file, 'a', encoding='utf-8') as log:
        log.write(f"=== Started {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")
        log.flush()
        popen = subprocess.Popen(
            service.command(programs),
            cwd=repo_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            **detached_process_options(),
        )
    # The log's path is recorded so ops logs can find it.
    write_pid_file(service, psutil.Process(popen.pid), {'log_file': log_file, **(extra or {})})


def stop_process_tree(process: psutil.Process, timeout: float = stop_timeout_seconds) -> bool:
    """Stops process and its descendants (the app's FFmpeg processes, which
    don't stop with it). Returns False if any had to be killed."""
    try:
        tree = process.children(recursive=True) + [process]
    except psutil.NoSuchProcess:
        return True
    for member in tree:
        try:
            member.terminate()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(tree, timeout=timeout)
    for member in alive:
        try:
            member.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(alive, timeout=timeout)
    return not alive


def session_data_dir(config_file: Optional[str]) -> str:
    """This run's data directory, data/<YYYY-MM-DD>-<config file name>/.
    app.py uses the same name when it's run without the launcher."""
    name = os.path.splitext(os.path.basename(config_file or 'config.yml'))[0]
    return os.path.join(data_dir, f"{time.strftime('%Y-%m-%d')}-{name}")


def start(config_file: Optional[str] = None) -> int:
    for service in services:
        process = running_process(service)
        if process:
            print(f"{service.name} is already running (PID {process.pid}). Run ops stop or ops restart.", file=sys.stderr)
            return 1

    programs = find_programs()
    lan_ips = ','.join(lan_ipv4_addresses())
    print(f"MediaMTX WebRTC additional hosts: {lan_ips or 'none detected'}")

    env = dict(os.environ)
    env['MTX_WEBRTCADDITIONALHOSTS'] = lan_ips
    env['PATH'] = programs['ffmpeg_dir'] + os.pathsep + env.get('PATH', '')
    # Write the app's log as it happens, not when Python's buffer fills.
    env['PYTHONUNBUFFERED'] = '1'
    config_file = config_file or env.get('APP_CONFIG_FILE') or None
    if config_file:
        env['APP_CONFIG_FILE'] = config_file
    # Chosen here, so what's printed is what the app uses, and the logs go
    # in it too.
    run_data_dir = session_data_dir(config_file)
    env['APP_SESSION_DATA_DIR'] = run_data_dir

    os.makedirs(run_data_dir, exist_ok=True)
    for service in services:
        # restart uses the app's config_file when it isn't given one.
        start_service(service, programs, env, service.log_file_in(run_data_dir),
                      {'config_file': config_file} if service.name == 'app' else None)

    time.sleep(startup_check_seconds)
    failed = [service for service in services if not running_process(service)]
    if failed:
        for service in failed:
            log_file = service.log_file_in(run_data_dir)
            print(f"{service.name} stopped right after starting. The end of {relative(log_file)}:", file=sys.stderr)
            print(''.join(last_lines(log_file, 20)), file=sys.stderr, end='')
        stop()
        return 1

    print(f"Started. Control interface: http://localhost:{app_port}")
    print(f"Data directory (and logs): {relative(run_data_dir)}")
    print('Logs: ops logs. Stop: ops stop.')
    return 0


def stop() -> int:
    # The app first, so it doesn't log MediaMTX disappearing.
    for service in reversed(services):
        process = running_process(service)
        if not process:
            print(f"{service.name} isn't running")
        elif stop_process_tree(process):
            print(f"Stopped {service.name}")
        else:
            print(f"{service.name} didn't stop within {stop_timeout_seconds} seconds, so it was killed")
        remove_pid_file(service)
    return 0


def restart(config_file: Optional[str] = None) -> int:
    if config_file is None:
        app = next(service for service in services if service.name == 'app')
        config_file = (read_pid_file(app) or {}).get('config_file')
    stop()
    return start(config_file)


def status() -> int:
    for service in services:
        process = running_process(service)
        print(f"{service.name}: running (PID {process.pid})" if process else f"{service.name}: not running")
    return 0


# --- Logs ------------------------------------------------------------------

def relative(path: str) -> str:
    return os.path.relpath(path, repo_dir)


def last_lines(path: str, count: int) -> List[str]:
    try:
        with open(path, encoding='utf-8', errors='replace') as log:
            return log.readlines()[-count:]
    except OSError:
        return []


def follow_logs(paths: Sequence[str], initial_lines: int = 50, poll_seconds: float = 0.5) -> int:
    """Like tail -f for several files: each line is prefixed with its file."""
    names = {path: os.path.splitext(os.path.basename(path))[0] for path in paths}
    width = max(len(name) for name in names.values())
    positions = {}
    for path in paths:
        for line in last_lines(path, initial_lines):
            print(f"{names[path]:<{width}} | {line}", end='', flush=True)
        positions[path] = os.path.getsize(path) if os.path.exists(path) else 0
    try:
        while True:
            for path in paths:
                if not os.path.exists(path):
                    continue
                size = os.path.getsize(path)
                if size < positions[path]:
                    positions[path] = 0
                if size == positions[path]:
                    continue
                with open(path, encoding='utf-8', errors='replace') as log:
                    log.seek(positions[path])
                    for line in log:
                        print(f"{names[path]:<{width}} | {line}", end='', flush=True)
                    positions[path] = log.tell()
            time.sleep(poll_seconds)
    except KeyboardInterrupt:
        return 0


# --- Other commands --------------------------------------------------------

def ips() -> int:
    stats = psutil.net_if_stats()
    default_address = default_route_ipv4_address()
    for interface, entries in psutil.net_if_addrs().items():
        if interface not in stats or not stats[interface].isup:
            continue
        for entry in entries:
            if entry.family == socket.AF_INET:
                marker = '  (default)' if entry.address == default_address else ''
                print(f"{interface}: {entry.address}{marker}")
    return 0


def parse_start_time(text: Optional[str]) -> int:
    """Seconds into the video for a start time like 4:05, 1:05:32 or 90.

    Anything else (or nothing) is 0, the beginning. Minutes and seconds after
    the first part must be 0-59.
    """
    if not text:
        return 0
    parts = text.strip().split(':')
    if len(parts) > 3 or not all(part.isdigit() for part in parts):
        return 0
    numbers = [int(part) for part in parts]
    if any(number > 59 for number in numbers[1:]):
        return 0
    seconds = 0
    for number in numbers:
        seconds = seconds * 60 + number
    return seconds


# How many full passes of the video follow the first, partial one when
# sample-stream starts part-way in; -stream_loop repeats them all after that.
sample_stream_full_passes = 1000


def concat_list(video_file: str, start_seconds: int, full_passes: int = sample_stream_full_passes) -> str:
    """An ffmpeg concat list: the video from start_seconds, then full passes."""
    quoted = "'" + os.path.abspath(video_file).replace("'", "'\\''") + "'"
    lines = [f"file {quoted}", f"inpoint {start_seconds}"]
    lines += [f"file {quoted}"] * full_passes
    return '\n'.join(lines) + '\n'


def sample_stream_command(ffmpeg: str, video_file: str, list_file: Optional[str] = None) -> List[str]:
    """The ffmpeg command for sample_stream(); list_file is a concat_list().

    Starting part-way in uses a concat list rather than -ss with
    -stream_loop: with -ss, ffmpeg subtracts the seek from every loop's
    timestamps, not just the first, so later loops start with a few
    seconds of frames bunched up on one timestamp. The concat demuxer times
    each entry from where it starts. With the video copied, the first pass
    starts at the keyframe at or before the start time.
    """
    source = ['-f', 'concat', '-safe', '0', '-i', list_file] if list_file else ['-i', video_file]
    return [ffmpeg, '-hide_banner', '-nostdin', '-re', '-stream_loop', '-1', *source,
            '-c:v', 'copy', '-c:a', 'aac', '-b:a', '128k', '-f', 'flv', 'rtmp://localhost:1935/psl']


# How far the arrow keys jump in sample-stream. Each jump restarts ffmpeg, so
# the stream drops for a few seconds; big jumps keep that to a few.
sample_stream_jump_seconds = 10 * 60


def format_position(seconds: float) -> str:
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def video_duration(ffprobe: Optional[str], video_file: str) -> Optional[float]:
    """The video's length in seconds, or None if ffprobe can't tell."""
    if not ffprobe:
        return None
    try:
        result = subprocess.run(
            [ffprobe, '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', video_file],
            capture_output=True, text=True, timeout=30,
        )
        duration = float(result.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return duration if duration > 0 else None


def playback_position(start_seconds: float, elapsed_seconds: float, duration: Optional[float]) -> float:
    """Where the looping video is, elapsed_seconds after starting at start_seconds."""
    position = start_seconds + elapsed_seconds
    return position % duration if duration else position


def jump_position(position: float, jump_seconds: float, duration: Optional[float]) -> int:
    """Where a jump from position lands: back stops at the beginning, ahead
    past the end wraps around, as the loop would."""
    target = max(0.0, position + jump_seconds)
    if duration:
        target %= duration
    return int(target)


def decode_key(text: str) -> Optional[str]:
    """'left', 'right' or 'quit' for the keys sample-stream reads, else None.

    POSIX terminals send ESC [ C / ESC O C for the arrows; Windows' msvcrt
    sends a prefix of \\xe0 or \\x00 and then M (right) or K (left).
    """
    if text in ('\x1b[C', '\x1bOC', '\xe0M', '\x00M'):
        return 'right'
    if text in ('\x1b[D', '\x1bOD', '\xe0K', '\x00K'):
        return 'left'
    if text in ('q', 'Q'):
        return 'quit'
    return None


class KeyReader:
    """Reads single key presses from the terminal without waiting for Enter.

    Does nothing (read() just waits) when stdin isn't a terminal.
    """

    def __init__(self) -> None:
        self.enabled = sys.stdin.isatty()
        self._saved_attributes = None

    def __enter__(self) -> 'KeyReader':
        if self.enabled and os.name != 'nt':
            import termios
            import tty
            fd = sys.stdin.fileno()
            self._saved_attributes = termios.tcgetattr(fd)
            tty.setcbreak(fd)
        return self

    def __exit__(self, *exc_info) -> None:
        if self._saved_attributes is not None:
            import termios
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._saved_attributes)

    def read(self, timeout: float) -> Optional[str]:
        """The next key ('left', 'right' or 'quit') within timeout seconds, else None."""
        if not self.enabled:
            time.sleep(timeout)
            return None
        if os.name == 'nt':
            return self._read_windows(timeout)
        return self._read_posix(timeout)

    def _read_posix(self, timeout: float) -> Optional[str]:
        import select
        fd = sys.stdin.fileno()
        if not select.select([fd], [], [], timeout)[0]:
            return None
        text = os.read(fd, 1).decode(errors='replace')
        # The rest of an escape sequence arrives right behind the ESC.
        while text.startswith('\x1b') and len(text) < 3 and select.select([fd], [], [], 0.05)[0]:
            text += os.read(fd, 1).decode(errors='replace')
        return decode_key(text)

    def _read_windows(self, timeout: float) -> Optional[str]:
        import msvcrt
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if msvcrt.kbhit():
                text = msvcrt.getwch()
                if text in ('\xe0', '\x00'):
                    text += msvcrt.getwch()
                return decode_key(text)
            time.sleep(0.05)
        return None


def stop_subprocess(process: subprocess.Popen, timeout: float = 5) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def sample_stream(video_file: str, start_time: Optional[str] = None) -> int:
    """Loops a video file into MediaMTX as if it were the phone's RTMP stream.

    The video must be H.264; it is copied, not re-encoded. The audio is
    re-encoded because some files have AAC with no codec config (no
    AudioSpecificConfig), and MediaMTX drops an RTMP publisher whose audio
    track it can't set up.

    The arrow keys jump back or ahead by restarting ffmpeg at the new
    position. The stream drops for a few seconds each time, so the app sees
    it go away and come back, as when the phone's connection drops. The
    position is worked out from the time elapsed (ffmpeg runs at real speed
    with -re), so it can be a second or two off.
    """
    start_seconds = parse_start_time(start_time)
    if start_time and not start_seconds and start_time.strip().strip(':0'):
        print(f"Start time {start_time!r} not recognized (use e.g. 4:05 or 1:05:32); starting at the beginning.",
              file=sys.stderr)
    ffmpeg_dir = find_ffmpeg_dir()
    ffmpeg = shutil.which('ffmpeg', path=ffmpeg_dir)
    duration = video_duration(shutil.which('ffprobe', path=ffmpeg_dir), video_file)
    if duration and start_seconds >= duration:
        print(f"Start time {format_position(start_seconds)} is past the end of the video "
              f"({format_position(duration)}); starting at the beginning.", file=sys.stderr)
        start_seconds = 0

    try:
        with KeyReader() as keys:
            if keys.enabled:
                jump = format_position(sample_stream_jump_seconds)
                print(f"Left/right arrow: jump back/ahead {jump}. q: quit.", flush=True)
            while True:
                print(f"\nStreaming {os.path.basename(video_file)} from {format_position(start_seconds)}"
                      + (f" of {format_position(duration)}" if duration else '') + '.', flush=True)
                list_file = None
                if start_seconds:
                    with tempfile.NamedTemporaryFile('w', suffix='.txt', prefix='sample-stream-', delete=False) as handle:
                        handle.write(concat_list(video_file, start_seconds))
                        list_file = handle.name
                process = subprocess.Popen(sample_stream_command(ffmpeg, video_file, list_file),
                                           stdin=subprocess.DEVNULL)
                started_at = time.monotonic()
                try:
                    key = None
                    while process.poll() is None and key not in ('left', 'right', 'quit'):
                        key = keys.read(0.2)
                    if process.poll() is not None and key is None:
                        return process.returncode
                    if key == 'quit':
                        return 0
                    position = playback_position(start_seconds, time.monotonic() - started_at, duration)
                    direction = 1 if key == 'right' else -1
                    start_seconds = jump_position(position, direction * sample_stream_jump_seconds, duration)
                finally:
                    stop_subprocess(process)
                    if list_file:
                        os.remove(list_file)
    except KeyboardInterrupt:
        return 0


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(description='Runs MediaMTX and the app in the background.')
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('start', 'restart'):
        command = commands.add_parser(name)
        command.add_argument('config_file', nargs='?', help='a file in config/, instead of config.yml')
    commands.add_parser('stop')
    commands.add_parser('status')
    commands.add_parser('logs')
    commands.add_parser('ips', help='list the IPv4 addresses of the interfaces that are up')
    sample = commands.add_parser('sample-stream', help='loop an H.264 video file in as the incoming stream; the arrow keys jump back/ahead 10 minutes')
    sample.add_argument('video_file')
    sample.add_argument('start_time', nargs='?',
                        help='where in the video to start, e.g. 0:20, 4:05 or 1:05:32 (default: the beginning)')
    args = parser.parse_args(argv)

    try:
        if args.command == 'start':
            return start(args.config_file)
        if args.command == 'restart':
            return restart(args.config_file)
        if args.command == 'stop':
            return stop()
        if args.command == 'status':
            return status()
        if args.command == 'logs':
            log_files = [log for log in (service.current_log_file() for service in services) if log]
            if not log_files:
                print('No logs yet. Run ops start.', file=sys.stderr)
                return 1
            return follow_logs(log_files)
        if args.command == 'ips':
            return ips()
        return sample_stream(args.video_file, args.start_time)
    except LaunchError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
