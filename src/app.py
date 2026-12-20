import os
import subprocess
import json
import re
import sqlite3
import threading
import wave
import time
import tempfile
import uuid
import importlib.util
from datetime import datetime, timezone
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import parse_qs
import yaml
from PIL import ImageFont
from flask import Flask, Response, render_template, request, jsonify, redirect, session, url_for
from flask_socketio import SocketIO, emit
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request as GoogleAuthRequest
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from penalties import PenaltyStateMachine, PenaltyType, Team
from scoresheets import GoalOverrides, GameNotStarted, GoalChangeKind, ManualGoals, ScoresheetError, is_mock_game, open_feed, player_text
from goal_captions import Teams
from upload_speed_test import AlreadyRunning, UnknownServer, UploadSpeedTest
from recorder import IncomingRecorder, is_hevc
from game_events import EventLog, GameSnapshot, PenaltySnapshot
from autozoom import live as autozoom_live
from cpu_metrics import CpuSampler, battery, cpu_per_video_second_by_source, relay_rates, system_load, thermal_pressure

# config/ and data/ are in the repository, beside src/.
repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
config_dir = os.path.join(repo_dir, 'config')

# Load config
config_filename = os.getenv('APP_CONFIG_FILE') or 'config.yml'
config_path = os.path.join(config_dir, config_filename)
default_config_path = os.path.join(config_dir, 'default_config.yml')
load_config_path = config_path if os.path.exists(config_path) else default_config_path
if os.path.exists(load_config_path):
    with open(load_config_path, encoding='utf-8') as f:
        config = yaml.safe_load(f) or {}
else:
    config = {}

phase_configurations = [
    phase for phase in config.get('phases', [])
    if isinstance(phase, dict) and isinstance(phase.get('name'), str) and phase['name']
]
initial_phase_configuration = phase_configurations[0] if phase_configurations else {}
initial_phase_name = initial_phase_configuration.get('name', '')

def phase_configuration(phase_name):
    return next(
        (phase for phase in phase_configurations if phase['name'] == phase_name),
        None,
    )

def phase_has_duration(phase_name):
    phase = phase_configuration(phase_name)
    return bool(phase and phase.get('duration') not in (None, ''))

def phase_duration(phase_name):
    phase = phase_configuration(phase_name)
    if not phase or not phase_has_duration(phase_name):
        return ''
    return normalize_clock_value(phase['duration'])

# Auto-zoom (src/autozoom/) is on in the phases with `auto_zoom: true`, and
# the UI can turn it on or off at any time; each phase change sets it back to
# the phase's setting. With no phase set, nothing about the stream changes.
# With any, the outgoing stream is delayed by delay_sec, so the auto-zoom can
# look ahead, and auto-zoom is available in every phase.
auto_zoom_config = config.get('auto_zoom') if isinstance(config.get('auto_zoom'), dict) else {}

def auto_zoom_number(key, default, low, high):
    try:
        return min(max(float(auto_zoom_config.get(key, default)), low), high)
    except (TypeError, ValueError):
        return default

auto_zoom_delay_sec = auto_zoom_number('delay_sec', 5.0, 1.5, 10.0)
auto_zoom_providers = str(auto_zoom_config.get('providers') or 'auto').lower()
auto_zoom_phase_names = [phase['name'] for phase in phase_configurations if phase.get('auto_zoom') is True]

def phase_auto_zoom(phase_name):
    return (phase_configuration(phase_name) or {}).get('auto_zoom') is True

def apply_phase_defaults(phase_name):
    phase = phase_configuration(phase_name) or {}
    state['phase'] = phase_name
    state['auto_zoom_active'] = phase_auto_zoom(phase_name)
    if state['auto_zoom_active']:
        auto_zoom_status['reason'] = None
    state['time'] = phase_duration(phase_name)
    state['clock_mode'] = 'run_time' if phase.get('run_time', False) else 'stop_time'
    state['mute_on_stop'] = phase.get('mute_on_stop', True)
    state['mute'] = phase.get('start_muted', False)
    state['clock_running'] = False

def next_phase_name():
    phase_names = [phase['name'] for phase in phase_configurations]
    try:
        next_index = phase_names.index(state['phase']) + 1
    except ValueError:
        return None
    if next_index >= len(phase_names):
        return None

    if normalize_score_value(state['left_score']) == normalize_score_value(state['right_score']):
        tied_phase_name = (phase_configuration(state['phase']) or {}).get('next_phase_if_tied')
        if tied_phase_name in phase_names:
            return tied_phase_name
    return phase_names[next_index]

os.environ.setdefault('OAUTHLIB_INSECURE_TRANSPORT', '1')

goal_teams = Teams(config.get('teams'))
for warning in goal_teams.warnings:
    print(f"Config teams: {warning}", flush=True)
state = {
    'left_team': goal_teams.overlay_name('left') or 'Left',
    'left_score': '0',
    'left_pp': False,
    'left_pp_time': '',
    'left_en': False,
    'right_team': goal_teams.overlay_name('right') or 'Right',
    'right_score': '0',
    'right_pp': False,
    'right_pp_time': '',
    'right_en': False,
    'clock_mode': 'run_time' if initial_phase_configuration.get('run_time', False) else 'stop_time',
    'clock_running': False,
    'phase': initial_phase_name,
    'time': str(initial_phase_configuration.get('duration') or ''),
    'mute': initial_phase_configuration.get('start_muted', False),
    'mute_on_stop': initial_phase_configuration.get('mute_on_stop', True),
    # Whether auto-zoom is turned on (the UI checkbox), from the phase config.
    # It only zooms if it's also available (auto_zoom_status).
    'auto_zoom_active': phase_auto_zoom(initial_phase_name),
    # Whether to record the incoming stream (the UI checkbox), from
    # record_incoming in the config. Records whenever there's a stream.
    'record_incoming': config.get('record_incoming', False) is True,
    'incoming_audio_db': None,
    'incoming_audio_label': 'Waiting for stream',
    'incoming_audio_active': False,
    'incoming_stream_ready': False,
    'message_text': '',
    'message_show': False,
    'message_bold': True,
    'message_centered': True,
    'message_background': True,
    'goal_auto_show': bool(config.get('goal_auto_show', True)),
    # The side ('left', 'right') whose period scoring summary is on the
    # overlay, or None, and the period it's for. Chosen in the team's
    # Scoring section.
    'period_summary_side': None,
    'period_summary_period': None,
}
# Each side's Celebrate checkbox starts from the config for its startup team
# name, then is only changed in the UI, not by renaming the team.
state['left_celebrate'] = goal_teams.celebrate(state['left_team'])
state['right_celebrate'] = goal_teams.celebrate(state['right_team'])
celebrate_positions = ('top', 'middle', 'bottom')
state['celebrate_position'] = str(config.get('celebrate_position') or 'top').lower()
if state['celebrate_position'] not in celebrate_positions:
    state['celebrate_position'] = 'top'
# The celebrate audio's volume, in percent, to match it to the game audio.
celebrate_volume_max = 1000

def normalize_mute_on_stop_delay(value, default=0.0):
    # Seconds, which may have decimals, from stopping the clock to muting.
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return default
    if seconds != seconds or seconds in (float('inf'), float('-inf')):
        return default
    return max(0.0, seconds)

state['mute_on_stop_delay_sec'] = normalize_mute_on_stop_delay(config.get('mute_on_stop_delay_sec', 0))

def normalize_celebrate_volume(value, default=100):
    try:
        return min(celebrate_volume_max, max(0, int(round(float(value)))))
    except (TypeError, ValueError):
        return default

state['celebrate_volume'] = normalize_celebrate_volume(config.get('celebrate_volume', 100))
penalty_game = PenaltyStateMachine()
# Scoresheet goals, for the UI's goal list and the goal caption on the
# overlay. Guarded by state_lock. Holds players' names, so don't save or log
# it.
scoresheet_poll_seconds = float(config.get('scoresheet_poll_seconds', 5))
# Right after a new goal, check often so the assists show up quickly.
scoresheet_new_goal_poll_seconds = 1
scoresheet_new_goal_fast_seconds = 15
scoresheet_finished_poll_seconds = 60
goal_overlay_seconds = float(config.get('goal_overlay_seconds', 10))
scoresheet = {
    # The goals with any corrections entered by hand; 'feed_goals' as the
    # scoresheet has them.
    'goals': [],
    'feed_goals': [],
    'settled': set(),
    'game_over': False,
    'error': '',
    # The scoresheet doesn't exist yet. Not an error: polling carries on.
    'not_started': False,
    'checked_at': None,
    'showing': None,
    'showing_until': 0.0,
    'queue': [],
    # Goals already queued automatically, so each is only auto-shown once.
    'auto_shown': set(),
    # Poll every scoresheet_new_goal_poll_seconds until then (monotonic).
    'fast_poll_until': 0.0,
}
# Goals entered in the UI, for when the scoresheet isn't being updated (an
# arena with no WiFi). Listed and captioned like scoresheet goals; a
# scoresheet goal that turns up later replaces its manual goal. Guarded by
# state_lock. Holds players' names too, so don't save or log it.
manual_goals = ManualGoals()
# Corrections entered in the UI for scoresheet goals (e.g. missing assists),
# used until the scoresheet changes the goal. Guarded by state_lock.
goal_overrides = GoalOverrides()
# The goal-entry form's defaults for each side (period, time, strength, EN),
# taken when its score "+" is pressed, as the penalty and EN state change
# right after. None means use the current game state.
manual_goal_defaults = {'left': None, 'right': None}
ffmpeg_process = None
relay_ffmpeg_process = None
relay_metrics_session_id = None
process_lock = threading.Lock()
relay_metrics_lock = threading.Lock()
# The database file (device, inode) that has had its tables created.
metrics_database_initialized = None
metrics_database_lock = threading.Lock()
publish_start_generation = 0
ffmpeg_ready = False
muted_volume_level = '0.001'
normal_volume_level = '1.0'
stream_monitor_interval_seconds = float(config.get('stream_monitor_interval_seconds', 1.0))
# Probed from the incoming stream just before the overlay FFmpeg starts; None
# when there is no stream. Overlay sizes scale with it (see overlay_layout).
incoming_video_resolution = None
incoming_video_frame_rate = None
# The incoming stream's bitrate, from the byte count MediaMTX reports for its
# path (incoming_bitrate_kbps); recent (time, bytes) readings, for the rate.
incoming_byte_samples = []
incoming_bitrate_window_seconds = 5.0
default_video_resolution = '1280x720'
overlay_preview_background = '0x1b262d'
# MediaMTX runs on the same machine as the app.
mediamtx_host = 'localhost'
mediamtx_api_url = config.get('mediamtx_api_url', f'http://{mediamtx_host}:9997/v3/paths/list')
last_stream_ready_state = None
# The MediaMTX path the incoming stream is published to, found by
# find_incoming_stream_path(); None when nothing is publishing.
incoming_stream_path = None
# MediaMTX's codec names for the incoming stream's tracks, such as
# ["H264", "MPEG-4 Audio"].
incoming_stream_tracks = []
audio_control_target = 'volume@audio_gain'
# A goal for a team with Celebrate on plays this file into the program audio.
# It's looked for at each goal, so it can be added or changed at any time.
celebrate_audio_path = os.path.join(config_dir, 'celebrate.m4a')
# FFmpeg can't open a new source while running, so its audio graph always reads
# this buffer, and each goal decodes the file into it.
celebrate_audio_buffer_path = '/tmp/celebrate-audio.wav'
celebrate_audio_buffer_seconds = 60
celebrate_audio_rate = 48000
celebrate_audio_channels = 2
celebrate_audio_sample_bytes = 2
celebrate_audio_bytes_per_second = celebrate_audio_rate * celebrate_audio_channels * celebrate_audio_sample_bytes
# Silence around the clip, so the time taken by the stdin commands that turn
# the audio up and down doesn't cut it.
celebrate_audio_lead_seconds = 0.2
celebrate_audio_tail_seconds = 0.5
celebrate_audio_source = 'amovie@celebrate_audio'
celebrate_audio_gain = 'volume@celebrate_gain'
celebrate_audio_lock = threading.Lock()
celebrate_audio_buffer_data_offset = 0
celebrate_text_seconds = 12
celebrate_text = ''
# Bumped by each celebration, so a newer one keeps its text and audio when an
# older one's timers run out.
celebrate_generation = 0
state_lock = threading.Lock()
incoming_audio_monitor_interval_seconds = float(config.get('incoming_audio_monitor_interval_seconds', 15.0))
volume_pattern = re.compile(r'max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB')
google_oauth_scopes = [
    'https://www.googleapis.com/auth/youtube',
    'https://www.googleapis.com/auth/youtube.force-ssl',
]
google_oauth_state_key = 'youtube_oauth_state'
# Everything the app writes, except the YouTube sign-in, goes in this run's
# data directory, data/<YYYY-MM-DD>-<config file name>/, chosen at start and
# kept afterwards. Restarting with the same config on the same day reuses it
# as-is. The launcher chooses it (session_data_dir() in
# launcher.py), so the directory it prints is the one used here.
session_data_dir = os.getenv('APP_SESSION_DATA_DIR') or os.path.join(
    repo_dir, 'data',
    f"{time.strftime('%Y-%m-%d')}-{os.path.splitext(os.path.basename(config_filename))[0]}",
)
# The YouTube sign-in is in data/ itself, so every day and config shares it.
google_token_path = os.path.join(repo_dir, 'data', 'youtube-oauth-token.json')
runtime_youtube_destination_path = os.path.join(session_data_dir, 'youtube-active-destination.json')
metrics_database_path = os.path.join(session_data_dir, 'stream-metrics.sqlite3')
recordings_dir = os.path.join(session_data_dir, 'recordings')
game_events_csv_path = os.path.join(session_data_dir, 'game-events.csv')
cpu_metrics_interval_seconds = 10
# Thermal pressure is read less often than the CPU: it changes slowly. The
# CPU rows in between have none.
thermal_pressure_interval_seconds = 30
thermal_pressure_read_at = 0.0
# The main FFmpeg's CPU % per second of video (cpu_metrics.cpu_per_video_second),
# coloured in the UI's relay chart: good below marginal, then marginal, then bad
# from bad up. From the M2 Air at 1080p: ~200 kept up (Dec 5 test), ~250 fell
# behind (Dec 4 game). Another machine or output resolution will differ.
cpu_per_video_second_marginal = 220
cpu_per_video_second_bad = 250
# The relay rate in the UI's chart is over this many seconds: long enough to
# smooth out the relay's bursts, short enough to show falling behind at once.
relay_rate_window_seconds = 30
google_client_secret_paths = [
    os.path.join(config_dir, 'google_oauth_client_secret.json'),
    os.path.join(config_dir, 'client_secret.json'),
]
runtime_youtube_destination = {
    'broadcast_id': None,
    'broadcast_title': None,
    'broadcast_status': None,
    'broadcast_url': None,
    'channel_id': None,
    'channel_title': None,
    'stream_id': None,
    'stream_key': None,
    'ingestion_address': None,
}
# No 1440p or 2160p: the broadcast's ultraLow latency preference doesn't
# support them.
youtube_resolutions = ('144p', '240p', '360p', '480p', '720p', '1080p')

default_youtube_height = 1080

def parse_youtube_height(value):
    # "1080p" -> 1080, or None if it isn't one of youtube_resolutions.
    return int(value[:-1]) if value in youtube_resolutions else None

def parse_youtube_max_bitrate_kbps(value):
    # "3000k" or "2.5M" -> kbps, as FFmpeg reads them. A bare number is bits
    # per second. FFmpeg reads a lowercase m as milli, so only K and M are
    # allowed. Returns None if the value isn't valid.
    match = re.fullmatch(r'([0-9]+(?:\.[0-9]+)?)([kKM]?)', str(value).strip())
    if not match:
        return None
    kbps = round(float(match.group(1)) * {'': 0.001, 'k': 1, 'K': 1, 'M': 1000}[match.group(2)])
    return kbps if kbps > 0 else None

# docs/bitrate-table.md is the one copy of the minimum and recommended
# bitrate for each resolution; the output settings dialog shows it.
bitrate_guide_file = os.path.join(repo_dir, 'docs', 'bitrate-table.md')
bitrate_guide_row = re.compile(r'^\s*\|\s*`([0-9]+p)`\s*\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|\s*$')

def load_bitrate_guide():
    # [{'resolution': '720p', 'recommended': 8000, 'minimum': 3000}] in kbps,
    # in the file's order, or [] if the file can't be read.
    path = bitrate_guide_file
    try:
        with open(path, encoding='utf-8') as guide_file:
            lines = guide_file.read().splitlines()
    except OSError:
        print(f"{bitrate_guide_file} not found; the output settings dialog has no bitrate guide", flush=True)
        return []
    guide = []
    for line in lines:
        match = bitrate_guide_row.match(line)
        if not match:
            continue
        resolution, recommended, minimum = match.groups()
        recommended_kbps = parse_youtube_max_bitrate_kbps(recommended)
        minimum_kbps = parse_youtube_max_bitrate_kbps(minimum)
        if resolution in youtube_resolutions and recommended_kbps and minimum_kbps:
            guide.append({'resolution': resolution, 'recommended': recommended_kbps, 'minimum': minimum_kbps})
    if not guide:
        print(f"No bitrate table found in {path}", flush=True)
    return guide

bitrate_guide = load_bitrate_guide()

def youtube_output_config(key, old_key):
    # (key, value): the setting under its name, or under the name it had
    # before (youtube_max_...), which older config files still use.
    if key not in config and old_key in config:
        print(f"Config: {old_key} is now called {key}", flush=True)
        return old_key, config[old_key]
    return key, config.get(key)

def configured_youtube_height():
    key, value = youtube_output_config('youtube_resolution', 'youtube_max_resolution')
    height = parse_youtube_height(value)
    if height is None and value is not None:
        print(f"Ignoring invalid {key}: {value!r}", flush=True)
    return height or default_youtube_height

def configured_youtube_max_bitrate_kbps():
    key, value = youtube_output_config('youtube_bitrate', 'youtube_max_bitrate')
    if value is None or not str(value).strip():
        return None
    kbps = parse_youtube_max_bitrate_kbps(value)
    if kbps is None:
        print(f"Ignoring invalid {key}: {value!r}", flush=True)
    return kbps

# The YouTube output settings for the program feed, which the relay copies to
# YouTube. The resolution is the one sent, except that a lower-resolution
# incoming stream is sent as it is, not scaled up: the incoming resolution is
# the real maximum. The bitrate is a cap: x264 uses up to it. They start
# from the config and can be changed from the UI (set_youtube_output_settings),
# which restarts the overlay FFmpeg. Changed under process_lock.
youtube_height = configured_youtube_height()
youtube_max_bitrate_kbps = configured_youtube_max_bitrate_kbps()
# "Create New Stream" lets YouTube detect the resolution and frame rate,
# because the API can't change them once the stream exists, and they change
# with the settings above and the incoming stream.
youtube_stream_resolution = 'variable'
youtube_stream_frame_rate = 'variable'
inactive_youtube_broadcast_statuses = {'complete', 'deleted'}
deletable_youtube_broadcast_statuses = {'created', 'ready'}
# DejaVu: on macOS from Homebrew's font-dejavu cask (ops up), on Linux from
# the distribution's package.
font_directories = (
    os.path.expanduser('~/Library/Fonts'),
    '/Library/Fonts',
    '/usr/share/fonts/truetype/dejavu',
    '/usr/share/fonts/TTF',
)

def find_font(file_name):
    for directory in font_directories:
        path = os.path.join(directory, file_name)
        if os.path.exists(path):
            return path
    print(f"Font {file_name} not found in {', '.join(font_directories)}; run ops up", flush=True)
    return os.path.join(font_directories[0], file_name)

primary_font_path = find_font('DejaVuSans-Bold.ttf')
regular_font_path = find_font('DejaVuSans.ttf')
overlay_left_text_path = '/tmp/overlay-left.txt'
overlay_right_text_path = '/tmp/overlay-right.txt'
overlay_phase_text_path = '/tmp/overlay-phase.txt'
overlay_time_text_path = '/tmp/overlay-time.txt'
overlay_mute_text_path = '/tmp/overlay-mute.txt'
overlay_left_penalty_text_path = '/tmp/overlay-left-penalty.txt'
overlay_right_penalty_text_path = '/tmp/overlay-right-penalty.txt'
overlay_message_text_path = '/tmp/overlay-message.txt'
overlay_message_bold_text_path = '/tmp/overlay-message-bold.txt'
overlay_celebrate_text_path = '/tmp/overlay-celebrate.txt'
overlay_goal_text_path = '/tmp/overlay-goal.txt'
last_overlay_signature = None
# Overlay sizes in pixels at 1280x720. overlay_layout() scales them to the
# actual video so the overlay is the same size relative to the frame.
overlay_base_layout = {
    'margin': 18,
    'box_border': 18,
    'team_font': 38,
    'time_font': 44,
    'small_font': 32,
    'message_font': 44,
    'message_line_spacing': 10,
    'message_outline': 3,
    'goal_font': 30,
    'goal_line_spacing': 8,
}
overlay_penalty_filters = {'left': 'drawtext@left_penalty', 'right': 'drawtext@right_penalty'}
sent_penalty_x_expressions = {}
# fontfile can't change at runtime, so the message has a regular and a bold
# drawtext stage and only the selected one gets text. Alignment and background
# can change, so they are sent over stdin (see message_filter_options).
overlay_message_filters = ('drawtext@message', 'drawtext@message_bold')
sent_message_options = {}
overlay_celebrate_filter = 'drawtext@celebrate'
# The goal caption is shown where the Caption setting puts the celebrate text.
overlay_goal_filter = 'drawtext@goal'
sent_celebrate_y = None
overlay_fonts = {}
ffmpeg_stdin_lock = threading.Lock()
overlay_text_paths = {
    'left': overlay_left_text_path,
    'right': overlay_right_text_path,
    'left_penalty': overlay_left_penalty_text_path,
    'right_penalty': overlay_right_penalty_text_path,
    'phase': overlay_phase_text_path,
    'time': overlay_time_text_path,
    'mute': overlay_mute_text_path,
    'celebrate': overlay_celebrate_text_path,
    'message': overlay_message_text_path,
    'message_bold': overlay_message_bold_text_path,
    'goal': overlay_goal_text_path,
}
# The "Show video" off preview has its own files: it shows the overlay as it is
# now, while the stream's files may be a few seconds behind (stream_delay_sec).
overlay_preview_text_paths = {
    key: path.replace('/tmp/overlay-', '/tmp/overlay-preview-') for key, path in overlay_text_paths.items()
}

# Auto-zoom (see auto_zoom_config, and src/autozoom/live.py for the pipeline).
auto_zoom_status = {
    'supported': False,   # the Python packages and FFmpeg's zmq filter are there (checked at startup)
    'loading': False,     # the model is loading
    'available': False,   # ... and has loaded: auto-zoom can run
    'problem': None,      # why it can't run at all
    'reason': None,       # why it turned itself off
    'mode': None,         # what it's doing (live.MODE_LABELS), while the analysis runs
    'detect_ms': None,    # how long a detection takes
    'provider': None,     # the hardware the detector runs on
}
auto_zoom_detector = None
# The running stream's tap, delay line, crop sender and analysis, or None.
auto_zoom_pipeline = None
# Overlay and audio changes reach the stream this much later, with the picture
# they go with: the auto-zoom delay while its pipeline runs, else 0. Changes
# still waiting when the stream stops are dropped (stream_generation).
stream_delay_sec = 0.0
stream_generation = 0
stream_scheduler = autozoom_live.StreamScheduler(log=lambda message: print(message, flush=True))

def ensure_session_data_dir():
    os.makedirs(session_data_dir, exist_ok=True)

def cleanup_ffmpeg():
    global ffmpeg_process, ffmpeg_ready
    stop_auto_zoom_pipeline()
    ffmpeg_process = None
    ffmpeg_ready = False
    set_incoming_video_format(None, None)

def is_ffmpeg_running():
    return ffmpeg_process is not None and ffmpeg_process.poll() is None

def is_relay_ffmpeg_running():
    return relay_ffmpeg_process is not None and relay_ffmpeg_process.poll() is None

def stop_process(process):
    if process:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()

def stop_ffmpeg():
    global ffmpeg_process, relay_ffmpeg_process
    stop_auto_zoom_pipeline()
    stop_process(relay_ffmpeg_process)
    relay_ffmpeg_process = None
    stop_process(ffmpeg_process)
    ffmpeg_process = None

def set_incoming_video_format(resolution, frame_rate):
    global incoming_video_resolution, incoming_video_frame_rate
    if (resolution, frame_rate) == (incoming_video_resolution, incoming_video_frame_rate):
        return
    incoming_video_resolution = resolution
    incoming_video_frame_rate = frame_rate
    print(f"Incoming video: {resolution or 'none'} at {frame_rate or 'unknown'} fps", flush=True)
    socketio.emit('state_updated', current_state_payload())

def format_frame_rate(rate):
    # ffprobe gives a fraction such as "30/1" or "30000/1001".
    match = re.fullmatch(r'(\d+)/(\d+)', rate or '')
    if not match or int(match.group(2)) == 0:
        return None
    return f'{int(match.group(1)) / int(match.group(2)):.2f}'.rstrip('0').rstrip('.')

def resolution_label(resolution, max_height=None):
    # "1280x720" -> "720p". Uses the shorter side, so a portrait stream
    # (720x1280) is also "720p".
    if not resolution:
        return None
    height = min(int(value) for value in resolution.split('x'))
    return f'{min(height, max_height) if max_height else height}p'

def probe_video_format(url):
    # Returns (resolution, frame rate), or (None, None) if the probe fails.
    try:
        result = subprocess.run(
            ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
             '-show_entries', 'stream=width,height,r_frame_rate', '-of', 'json', url],
            capture_output=True,
            text=True,
            timeout=15,
        )
        stream = (json.loads(result.stdout or '{}').get('streams') or [{}])[0]
    except (OSError, subprocess.TimeoutExpired, ValueError) as e:
        print(f"Could not probe incoming video: {e}", flush=True)
        return None, None
    if not stream.get('width') or not stream.get('height'):
        print(f"Could not probe incoming video: {result.stderr.strip()}", flush=True)
        return None, None
    return f"{stream['width']}x{stream['height']}", format_frame_rate(stream.get('r_frame_rate'))

def overlay_layout(resolution=None):
    width, height = (int(value) for value in (resolution or default_video_resolution).split('x'))
    scale = min(width / 1280, height / 720)
    return {key: max(1, round(value * scale)) for key, value in overlay_base_layout.items()}

def watch_ffmpeg(process):
    global ffmpeg_process, ffmpeg_ready
    for line in process.stderr:
        # Filter out FFmpeg progress messages
        if "Press [q] to stop" in line or "Output #0, flv, to" in line:
            ffmpeg_ready = True
        if not any(keyword in line for keyword in ["frame=", "fps=", "size=", "time=", "bitrate=", "speed="]):
            print("FFmpeg stderr:", line.strip(), flush=True)

    return_code = process.wait()
    with process_lock:
        if ffmpeg_process is process:
            print(f"FFmpeg exited with code {return_code}", flush=True)
            cleanup_ffmpeg()

def watch_relay_ffmpeg(process):
    global relay_ffmpeg_process
    for line in process.stderr:
        if not any(keyword in line for keyword in ["frame=", "fps=", "size=", "time=", "bitrate=", "speed="]):
            print("Relay FFmpeg stderr:", line.strip(), flush=True)

    return_code = process.wait()
    with process_lock:
        if relay_ffmpeg_process is process:
            print(f"Relay FFmpeg exited with code {return_code}", flush=True)
            relay_ffmpeg_process = None
    socketio.emit('state_updated', current_state_payload())

def parse_ffmpeg_time(value):
    try:
        hours, minutes, seconds = value.split(':', 2)
        return (int(hours) * 3600) + (int(minutes) * 60) + float(seconds)
    except (AttributeError, TypeError, ValueError):
        return None

def parse_ffmpeg_progress_value(progress, key):
    value = progress.get(key)
    if not value or value == 'N/A':
        return None
    try:
        if key == 'speed':
            return float(value.rstrip('x'))
        if key == 'bitrate':
            match = re.match(r'(-?\d+(?:\.\d+)?)', value)
            return float(match.group(1)) if match else None
        return float(value)
    except (ValueError, IndexError):
        return None

def metrics_database_file():
    try:
        status = os.stat(metrics_database_path)
    except OSError:
        return None
    return status.st_dev, status.st_ino

def initialize_metrics_database():
    global metrics_database_initialized
    with metrics_database_lock:
        # Again if the file has gone or been replaced: the run's data
        # directory may be deleted while the app is running.
        if metrics_database_initialized and metrics_database_initialized == metrics_database_file():
            return
        ensure_session_data_dir()
        with sqlite3.connect(metrics_database_path, timeout=5) as connection:
            connection.execute('''
                CREATE TABLE IF NOT EXISTS relay_metrics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL NOT NULL,
                    session_id TEXT NOT NULL,
                    broadcast_id TEXT,
                    out_time_seconds REAL,
                    total_size_bytes INTEGER,
                    speed REAL,
                    ffmpeg_bitrate_kbps REAL,
                    send_mbps REAL
                )
            ''')
            connection.execute(
                'CREATE INDEX IF NOT EXISTS relay_metrics_session_time ON relay_metrics(session_id, timestamp)'
            )
            # The overlay FFmpeg's own progress, about once a second, so its
            # rate (and the CPU per second of video) is known before going
            # live on YouTube. Each FFmpeg start is a new session.
            connection.execute('''
                CREATE TABLE IF NOT EXISTS encoder_metrics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL NOT NULL,
                    session_id TEXT NOT NULL,
                    out_time_seconds REAL
                )
            ''')
            connection.execute('CREATE INDEX IF NOT EXISTS encoder_metrics_time ON encoder_metrics(timestamp)')
            # YouTube's stream health, from the UI's regular status poll
            # (about every 30 s) while a broadcast is set up, so the chart
            # still has it after a restart.
            connection.execute('''
                CREATE TABLE IF NOT EXISTS youtube_health (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL NOT NULL,
                    broadcast_id TEXT,
                    status TEXT NOT NULL,
                    issues TEXT
                )
            ''')
            # Added later; a run's existing database gets it too.
            health_columns = {row[1] for row in connection.execute('PRAGMA table_info(youtube_health)')}
            if 'issues' not in health_columns:
                connection.execute('ALTER TABLE youtube_health ADD COLUMN issues TEXT')
            connection.execute('CREATE INDEX IF NOT EXISTS youtube_health_time ON youtube_health(timestamp)')
            # CPU use, every cpu_metrics_interval_seconds (cpu_metrics.py).
            connection.execute('''
                CREATE TABLE IF NOT EXISTS cpu_metrics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL NOT NULL,
                    load_1m REAL,
                    system_cpu_percent REAL,
                    app_cpu REAL,
                    overlay_ffmpeg_cpu REAL,
                    relay_ffmpeg_cpu REAL,
                    autozoom_tap_cpu REAL,
                    autozoom_decoder_cpu REAL,
                    other_processes TEXT,
                    auto_zoom_active INTEGER,
                    auto_zoom_mode TEXT,
                    auto_zoom_detect_ms REAL,
                    phase TEXT,
                    battery_percent REAL,
                    power_plugged INTEGER,
                    thermal_pressure INTEGER,
                    recorder_ffmpeg_cpu REAL
                )
            ''')
            # Columns added later; a run's existing database gets them too.
            cpu_columns = {row[1] for row in connection.execute('PRAGMA table_info(cpu_metrics)')}
            for column, column_type in (('battery_percent', 'REAL'), ('power_plugged', 'INTEGER'),
                                        ('thermal_pressure', 'INTEGER'), ('recorder_ffmpeg_cpu', 'REAL')):
                if column not in cpu_columns:
                    connection.execute(f'ALTER TABLE cpu_metrics ADD COLUMN {column} {column_type}')
            connection.execute('CREATE INDEX IF NOT EXISTS cpu_metrics_time ON cpu_metrics(timestamp)')
            # The incoming stream's recordings (recorder.py). started_at is
            # the wall-clock time of the file's time 0, so anything else
            # stored with a timestamp can be found in the video at
            # timestamp - started_at seconds.
            connection.execute('''
                CREATE TABLE IF NOT EXISTS recordings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL UNIQUE,
                    started_at REAL,
                    ended_at REAL,
                    seconds REAL,
                    error TEXT
                )
            ''')
        metrics_database_initialized = metrics_database_file()

def store_relay_metric(session_id, progress, previous_sample):
    now = time.time()
    out_time_seconds = progress_out_time(progress)

    total_size = parse_ffmpeg_progress_value(progress, 'total_size')
    total_size_bytes = int(total_size) if total_size is not None else None
    speed = parse_ffmpeg_progress_value(progress, 'speed')
    bitrate_kbps = parse_ffmpeg_progress_value(progress, 'bitrate')
    send_mbps = None
    if (
        total_size_bytes is not None
        and previous_sample is not None
        and previous_sample['total_size_bytes'] is not None
        and total_size_bytes >= previous_sample['total_size_bytes']
        and now > previous_sample['timestamp']
    ):
        send_mbps = ((total_size_bytes - previous_sample['total_size_bytes']) * 8) / (
            (now - previous_sample['timestamp']) * 1_000_000
        )

    with relay_metrics_lock:
        broadcast_id = runtime_youtube_destination.get('broadcast_id')
    initialize_metrics_database()
    with sqlite3.connect(metrics_database_path, timeout=5) as connection:
        connection.execute(
            '''INSERT INTO relay_metrics
               (timestamp, session_id, broadcast_id, out_time_seconds, total_size_bytes, speed, ffmpeg_bitrate_kbps, send_mbps)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
            (now, session_id, broadcast_id, out_time_seconds, total_size_bytes, speed, bitrate_kbps, send_mbps),
        )

    return {
        'timestamp': now,
        'total_size_bytes': total_size_bytes,
    }

def process_pid(process):
    return process.pid if process is not None and process.poll() is None else None

def store_cpu_metric(sampler):
    global thermal_pressure_read_at
    pipeline = auto_zoom_pipeline
    cpu = sampler.sample({
        'app': os.getpid(),
        'overlay_ffmpeg': process_pid(ffmpeg_process),
        'relay_ffmpeg': process_pid(relay_ffmpeg_process),
        'autozoom_tap': process_pid(pipeline['tap']) if pipeline else None,
        'autozoom_decoder': process_pid(pipeline['decoder']) if pipeline else None,
        'recorder_ffmpeg': incoming_recorder.pid(),
    })
    load, system_cpu = system_load()
    battery_percent, power_plugged = battery()
    thermal = None
    if time.monotonic() - thermal_pressure_read_at >= thermal_pressure_interval_seconds - 1:
        thermal_pressure_read_at = time.monotonic()
        thermal = thermal_pressure()
    with state_lock:
        auto_zoom_active = bool(state['auto_zoom_active'])
        phase = state['phase']
    initialize_metrics_database()
    with sqlite3.connect(metrics_database_path, timeout=5) as connection:
        connection.execute(
            '''INSERT INTO cpu_metrics
               (timestamp, load_1m, system_cpu_percent, app_cpu, overlay_ffmpeg_cpu, relay_ffmpeg_cpu,
                autozoom_tap_cpu, autozoom_decoder_cpu, other_processes, auto_zoom_active, auto_zoom_mode,
                auto_zoom_detect_ms, phase, battery_percent, power_plugged, thermal_pressure, recorder_ffmpeg_cpu)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (time.time(), load, system_cpu, cpu['app'], cpu['overlay_ffmpeg'], cpu['relay_ffmpeg'],
             cpu['autozoom_tap'], cpu['autozoom_decoder'], cpu['others'], int(auto_zoom_active),
             auto_zoom_status['mode'], auto_zoom_status['detect_ms'], phase, battery_percent,
             None if power_plugged is None else int(power_plugged), thermal, cpu['recorder_ffmpeg']),
        )

def monitor_cpu():
    # For finding out afterwards why a stream fell behind. Never stops the app.
    sampler = CpuSampler()
    while True:
        try:
            store_cpu_metric(sampler)
        except Exception as e:
            print(f"Could not record CPU use: {e}", flush=True)
        time.sleep(cpu_metrics_interval_seconds)

def watch_relay_progress(process, session_id):
    progress = {}
    previous_sample = None
    for line in process.stdout:
        key, separator, value = line.strip().partition('=')
        if not separator:
            continue
        progress[key] = value
        if key == 'progress':
            try:
                previous_sample = store_relay_metric(session_id, progress, previous_sample)
            except sqlite3.Error as e:
                print(f"Could not store relay metrics: {e}", flush=True)
            progress = {}

def progress_out_time(progress):
    out_time = parse_ffmpeg_time(progress.get('out_time'))
    if out_time is None:
        out_time = parse_ffmpeg_progress_value(progress, 'out_time_us')
        if out_time is not None:
            out_time /= 1_000_000
    return out_time

def watch_encoder_progress(process, session_id):
    # The overlay FFmpeg reports progress every stats period (0.05 s, for its
    # stdin commands); store about one a second. Must keep reading until it
    # exits, or FFmpeg blocks on a full pipe.
    progress = {}
    last_stored = 0.0
    for line in process.stdout:
        key, separator, value = line.strip().partition('=')
        if not separator:
            continue
        progress[key] = value
        if key != 'progress':
            continue
        now = time.time()
        out_time = progress_out_time(progress)
        progress = {}
        if out_time is None or now - last_stored < 1.0:
            continue
        last_stored = now
        try:
            initialize_metrics_database()
            with sqlite3.connect(metrics_database_path, timeout=5) as connection:
                connection.execute(
                    'INSERT INTO encoder_metrics (timestamp, session_id, out_time_seconds) VALUES (?, ?, ?)',
                    (now, session_id, out_time),
                )
        except sqlite3.Error as e:
            print(f"Could not store encoder metrics: {e}", flush=True)

def current_overlay_text():
    left_team = state['left_team'] or 'Left'
    right_team = state['right_team'] or 'Right'
    left_display = f"{left_team}: {state['left_score']}" + (" PP" if state['left_pp'] else '')
    right_display = ("PP " if state['right_pp'] else '') + f"{right_team}: {state['right_score']}"
    penalty_text = current_penalty_overlay_text()
    phase_text = state['phase']
    time_text = state['time']
    message_text = state['message_text'] if state['message_show'] else ''

    if not phase_has_duration(state['phase']):
        time_text = phase_text
        phase_text = ''
    else:
        time_text = format_overlay_clock(time_text)

    goal_caption = current_goal_caption()
    # The period summary is in the same place, so a goal caption or
    # "<Team> Goal!" replaces it while it's showing.
    goal_text = goal_caption or ('' if celebrate_text else current_period_summary())
    return {
        'left': left_display,
        'right': right_display,
        'left_penalty': penalty_text['left'],
        'right_penalty': penalty_text['right'],
        'phase': phase_text,
        'time': time_text,
        'mute': 'MUTED' if state['mute'] else '',
        # The goal caption is in the same place and says who scored, so it
        # replaces the "<Team> Goal!" text.
        'celebrate': '' if goal_caption else celebrate_text,
        'message': message_text if not state['message_bold'] else '',
        'message_bold': message_text if state['message_bold'] else '',
        'goal': goal_text,
    }

def scoresheet_team_name(goal, side_teams):
    if is_manual_goal(goal):
        return goal.team_name
    return side_teams.get(goal.team) or goal.team.capitalize()

def goal_caption(goal, side_teams, settled=True):
    return goal_teams.caption(goal, scoresheet_team_name(goal, side_teams), settled=settled)

def goal_summary_line(goal, side_teams):
    # A goal's settled caption without the "<Team> Goal: " the summary's
    # heading already says.
    return goal_teams.goal_text(goal, scoresheet_team_name(goal, side_teams))

def current_goal_caption():
    goal = scoresheet_goal(scoresheet['showing'])
    if goal is None:
        return ''
    return goal_caption(goal, scoresheet_side_teams(), settled=goal_is_settled(goal.id))

def ordinal(number):
    suffix = 'th' if 10 <= number % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(number % 10, 'th')
    return f'{number}{suffix}'

def period_name(period):
    # "2nd period" for a period with a numbered phase ("Period 2"); after
    # those, it's overtime: "OT".
    numbered = {int(number) for phase in phase_configurations for number in re.findall(r'\d+', phase['name'])}
    if numbered and period > max(numbered):
        return 'OT'
    return f'{ordinal(period)} period'

def current_period_summary():
    # "<Team> 2nd period scoring:" (or "<Team> OT scoring:") then a line per
    # goal, each the goal's settled caption without the team. Only while the
    # side's Celebrate is on.
    side = state['period_summary_side']
    period = state['period_summary_period']
    if side not in ('left', 'right') or not period or not state[f'{side}_celebrate']:
        return ''
    side_teams = scoresheet_side_teams()
    lines = [
        goal_summary_line(goal, side_teams)
        for goal in all_goals()
        if goal.period == period and scoring_side(goal, side_teams) == side
    ]
    return '\n'.join([f'{overlay_team_name(side)} {period_name(period)} scoring:'] + (lines or ['No goals']))

def summary_periods():
    # The periods a summary can be for: each timed phase's (Period 1-3, OT)
    # and any other period with a goal.
    periods = {phase_period(phase['name']) for phase in phase_configurations if phase_has_duration(phase['name'])}
    periods.update(goal.period for goal in all_goals())
    return sorted(periods)

def scoresheet_goal(goal_id):
    # A scoresheet goal or a manual one.
    manual = manual_goals.get(goal_id) if goal_id is not None else None
    return manual or next((goal for goal in scoresheet['goals'] if goal.id == goal_id), None)

def is_manual_goal(goal):
    return manual_goals.get(goal.id) is goal

def goal_is_settled(goal_id):
    # A manual goal is finished as soon as it's entered.
    return goal_id in scoresheet['settled'] or manual_goals.get(goal_id) is not None

def format_overlay_clock(value):
    total_seconds = parse_clock(value)
    if total_seconds is None:
        return value
    minutes, seconds = divmod(total_seconds, 60)
    return f"{minutes:02d}:{seconds:02d}"

def current_penalty_overlay():
    if penalty_game.strength == f"{penalty_game.base_skaters}-on-{penalty_game.base_skaters}":
        return {'side': None, 'label': '', 'time': ''}
    next_change = penalty_game.next_manpower_change
    if next_change is None:
        return {'side': None, 'label': '', 'time': ''}
    home_skaters = penalty_game.skaters_for(Team.HOME)
    away_skaters = penalty_game.skaters_for(Team.AWAY)
    if max(home_skaters, away_skaters) == penalty_game.base_skaters:
        advantage = abs(home_skaters - away_skaters)
        label = 'PP' if advantage == 1 else f'{advantage}+PP'
    else:
        label = penalty_game.strength
    next_home, next_away, remaining_seconds = next_change
    if home_skaters != away_skaters:
        display_team = Team.HOME if home_skaters > away_skaters else Team.AWAY
    elif state['left_en'] != state['right_en']:
        # EN goes on the pulled-goalie team's side, so show the even
        # strength on the other side.
        display_team = Team.AWAY if state['left_en'] else Team.HOME
    elif next_home != next_away:
        display_team = Team.HOME if next_home < next_away else Team.AWAY
    else:
        display_team = Team.HOME
    return {
        'side': 'left' if display_team is Team.HOME else 'right',
        'label': label,
        'time': format_clock(remaining_seconds),
    }

def current_penalty_overlay_text():
    # Each side's penalty box combines the manpower state and EN. EN sits
    # toward the centre: "2:00 PP - EN" on the left, "EN - PP 2:00" on the right.
    penalty_overlay = current_penalty_overlay()
    texts = {}
    for side in ('left', 'right'):
        parts = []
        if penalty_overlay['side'] == side:
            if side == 'left':
                parts.append(f"{penalty_overlay['time']} {penalty_overlay['label']}")
            else:
                parts.append(f"{penalty_overlay['label']} {penalty_overlay['time']}")
        if state[f'{side}_en']:
            parts.append('EN')
        if side == 'right':
            parts.reverse()
        texts[side] = ' - '.join(parts)
    return texts

def write_text_file(path, text):
    directory = os.path.dirname(path) or '.'
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=directory, delete=False) as text_file:
        text_file.write(text)
        temp_path = text_file.name
    # FFmpeg reloads these overlay files while it is running. Replace them
    # atomically so it never sees a truncated file mid-read.
    os.replace(temp_path, path)

def overlay_signature(overlay_text):
    return (
        overlay_text['left'],
        overlay_text['right'],
        overlay_text['celebrate'],
        overlay_text['left_penalty'],
        overlay_text['right_penalty'],
        overlay_text['phase'],
        overlay_text['time'],
        overlay_text['mute'],
        overlay_text['message'],
        overlay_text['message_bold'],
        overlay_text['goal'],
    )

def overlay_text_width(text, font_size):
    if font_size not in overlay_fonts:
        overlay_fonts[font_size] = ImageFont.truetype(primary_font_path, font_size)
    return overlay_fonts[font_size].getlength(text)

def penalty_x_expressions(overlay_text, layout):
    # Centre each penalty box in the gap between its team's box and the
    # centred time box. drawtext boxes extend the same border on every side,
    # so the borders cancel out of the midpoint. `tw` is the penalty text's
    # own width, which FFmpeg evaluates per frame.
    left_width = round(overlay_text_width(overlay_text['left'], layout['team_font']))
    right_width = round(overlay_text_width(overlay_text['right'], layout['team_font']))
    time_width = round(overlay_text_width(overlay_text['time'], layout['time_font']))
    return {
        'left': f"({layout['margin'] + left_width}+(w-{time_width})/2)/2-tw/2",
        'right': f"(w-{layout['margin'] + right_width}+(w+{time_width})/2)/2-tw/2",
    }

def sync_penalty_overlay_positions(expressions):
    if not is_ffmpeg_running() or not ffmpeg_ready:
        return
    for side, expression in expressions.items():
        if sent_penalty_x_expressions.get(side) == expression:
            continue
        if send_ffmpeg_stdin_command(f'{overlay_penalty_filters[side]} -1 x {expression}'):
            sent_penalty_x_expressions[side] = expression

def program_video_rate_options():
    # Caps the program feed, which the relay copies to YouTube. Without a cap
    # x264 aims for quality, and busy pictures spike the bitrate. A buffer of
    # one second's worth keeps it near the cap even over short spans.
    if not youtube_max_bitrate_kbps:
        return []
    max_bitrate = f'{youtube_max_bitrate_kbps}k'
    return ['-maxrate', max_bitrate, '-bufsize', max_bitrate]

# The WebRTC preview's H.264 encoder: the Mac's media engine (VideoToolbox)
# where FFmpeg has it and it works, otherwise x264 on the CPU. The preview is
# only seen locally, so it's the safe place to save CPU: on an M2 Air a 1080p
# x264 encode takes roughly half a core, and much more once heat throttles the
# CPU. Checked once, at the first stream.
preview_hardware_encoder = None    # None: not checked yet

def preview_uses_hardware_encoder():
    global preview_hardware_encoder
    if preview_hardware_encoder is None:
        try:
            # A tenth of a second of a tiny picture: fails quickly where the
            # encoder isn't built in or the hardware isn't there.
            result = subprocess.run(
                ['ffmpeg', '-hide_banner', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=256x144:r=30:d=0.1',
                 '-pix_fmt', 'yuv420p', '-c:v', 'h264_videotoolbox', '-f', 'null', '-'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
            )
            preview_hardware_encoder = result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            preview_hardware_encoder = False
        print(f"Preview encoder: {'h264_videotoolbox (hardware)' if preview_hardware_encoder else 'libx264'}", flush=True)
    return preview_hardware_encoder

def preview_video_encoder_options():
    if preview_uses_hardware_encoder():
        # VideoToolbox has no quality-based mode like x264's default, so it
        # needs a bitrate; the preview goes over the LAN, so be generous.
        return ['-c:v', 'h264_videotoolbox', '-pix_fmt', 'yuv420p', '-realtime', '1', '-prio_speed', '1',
                '-b:v', '6M']
    return ['-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-preset', 'veryfast', '-tune', 'zerolatency']

def set_youtube_output_settings(height, max_bitrate_kbps):
    # Restarts the overlay FFmpeg (and with it the relay) when the stream is
    # running, since the caps are part of its x264 encode and filter graph.
    # Returns whether it's restarting.
    global youtube_height, youtube_max_bitrate_kbps
    with process_lock:
        if (height, max_bitrate_kbps) == (youtube_height, youtube_max_bitrate_kbps):
            return False
        youtube_height = height
        youtube_max_bitrate_kbps = max_bitrate_kbps
        bitrate_text = f'{max_bitrate_kbps}k' if max_bitrate_kbps else 'uncapped'
        print(f"YouTube output settings: {height}p, {bitrate_text}", flush=True)
        restarting = is_ffmpeg_running()
    if restarting:
        threading.Thread(target=restart_ffmpeg_for_output_settings, daemon=True).start()
    socketio.emit('state_updated', current_state_payload())
    return restarting

def restart_ffmpeg_for_output_settings():
    # run_ffmpeg stops the running FFmpeg and relay first. The incoming
    # stream hasn't changed, so it isn't probed again.
    with process_lock:
        if not is_ffmpeg_running():
            return
        print("Restarting FFmpeg for the new YouTube output settings", flush=True)
        run_ffmpeg(probe=False)
    socketio.emit('state_updated', current_state_payload())

def program_scale_filter(input_label, output_label):
    # Caps the shorter side of the program feed, like resolution_label, and
    # keeps the aspect ratio. Scaling after the overlay keeps it the same size
    # relative to the frame. -2 keeps the other side even, as x264 requires.
    width = f"if(lt(iw,ih),min(iw,{youtube_height}),-2)"
    height = f"if(lt(iw,ih),-2,min(ih,{youtube_height}))"
    return f"[{input_label}]scale=w='{width}':h='{height}'[{output_label}]"

def message_filter_options(layout):
    # Without a background the text gets a black outline instead, so it
    # stays readable over the video.
    background = state['message_background']
    return {
        'text_align': 'center' if state['message_centered'] else 'left',
        'box': '1' if background else '0',
        'borderw': str(0 if background else layout['message_outline']),
    }

def sync_message_options(options):
    if not is_ffmpeg_running() or not ffmpeg_ready:
        return
    for option, value in options.items():
        if sent_message_options.get(option) == value:
            continue
        if all(send_ffmpeg_stdin_command(f'{target} -1 {option} {value}') for target in overlay_message_filters):
            sent_message_options[option] = value

def celebrate_y_expression(layout):
    # Top sits just under the top row and Bottom just over the bottom row;
    # Middle shares the centre with the message.
    position = state['celebrate_position']
    if position == 'middle':
        return '(h-th)/2'
    if position == 'bottom':
        return f"h-th-{layout['margin'] + layout['small_font'] + 3 * layout['box_border']}"
    return str(layout['margin'] + layout['time_font'] + 3 * layout['box_border'])

def sync_celebrate_position(expression):
    global sent_celebrate_y
    if not is_ffmpeg_running() or not ffmpeg_ready:
        return
    if sent_celebrate_y == expression:
        return
    if all(send_ffmpeg_stdin_command(f'{target} -1 y {expression}')
           for target in (overlay_celebrate_filter, overlay_goal_filter)):
        sent_celebrate_y = expression

def in_stream(action, *args):
    # Runs an overlay or audio change when the picture it goes with reaches
    # the stream: now, or stream_delay_sec later while auto-zoom delays it.
    if stream_delay_sec > 0:
        stream_scheduler.call_later(stream_delay_sec, run_in_stream, stream_generation, action, args)
    else:
        action(*args)

def run_in_stream(generation, action, args):
    if generation == stream_generation:
        action(*args)

def write_overlay_files(paths, overlay_text):
    for key, path in paths.items():
        write_text_file(path, overlay_text[key])

def write_overlay_text(force=False):
    # Updates the stream's overlay to the current state (in_stream). Returns
    # whether the text changed.
    global last_overlay_signature
    overlay_text = current_overlay_text()
    current_signature = overlay_signature(overlay_text)
    layout = overlay_layout(incoming_video_resolution)
    changed = force or current_signature != last_overlay_signature
    last_overlay_signature = current_signature
    in_stream(
        apply_overlay,
        overlay_text if changed else None,
        penalty_x_expressions(overlay_text, layout),
        message_filter_options(layout),
        celebrate_y_expression(layout),
    )
    return changed

def apply_overlay(overlay_text, penalty_x, message_options, celebrate_y):
    sync_penalty_overlay_positions(penalty_x)
    sync_message_options(message_options)
    sync_celebrate_position(celebrate_y)
    if overlay_text is not None:
        write_overlay_files(overlay_text_paths, overlay_text)
        print("Overlay text updated", flush=True)

def current_state_payload():
    payload = dict(state)
    payload['left_pp'] = state['left_pp']
    payload['right_pp'] = state['right_pp']
    payload['manpower'] = penalty_game.strength
    payload['penalty_overlay'] = current_penalty_overlay()
    payload['penalty_overlay_text'] = current_penalty_overlay_text()
    payload['penalties'] = [
        {
            'id': penalty.id,
            'team': penalty.team.value,
            'player': penalty.player,
            'kind': penalty.kind.value,
            'remaining_seconds': penalty.remaining_seconds,
            'status': penalty.status.value,
            'segments_remaining': penalty.segments_remaining,
        }
        for penalty in penalty_game.active_penalties()
    ]
    payload['phase_has_duration'] = phase_has_duration(state['phase'])
    payload['auto_zoom'] = current_auto_zoom_payload()
    payload['recording'] = incoming_recorder.status()
    payload['scoresheet'] = current_scoresheet_payload()
    relay_running = is_relay_ffmpeg_running()
    payload['stream_quality'] = {
        'incoming': {'resolution': resolution_label(incoming_video_resolution), 'fps': incoming_video_frame_rate},
        # What YouTube gets while the relay runs (live), otherwise what it
        # would get if it started now: the incoming stream within the
        # settings, or just the settings while there's no incoming stream.
        'outgoing': {
            'live': relay_running,
            'resolution': (resolution_label(incoming_video_resolution, youtube_height)
                           if incoming_video_resolution else f'{youtube_height}p'),
            # The relay copies the video, so its frame rate is the incoming one.
            'fps': incoming_video_frame_rate,
            'bitrate_kbps': youtube_max_bitrate_kbps,
        },
        'settings': {
            'resolution': f'{youtube_height}p',
            'bitrate_kbps': youtube_max_bitrate_kbps,
        },
    }
    return payload

def normalize_score_value(value):
    try:
        return str(max(0, int(value)))
    except (TypeError, ValueError):
        return '0'

def normalize_clock_value(value):
    text = str(value or '').strip()
    if not text:
        return ''
    try:
        if ':' in text:
            minutes_text, seconds_text = text.split(':', 1)
        else:
            minutes_text, seconds_text = text, '00'
        minutes = int(minutes_text or '0')
        seconds = int(seconds_text or '0')
        if minutes < 0 or seconds < 0 or seconds > 59:
            raise ValueError
        return f"{minutes}:{seconds:02d}"
    except (TypeError, ValueError):
        return text

def parse_clock(clock_text):
    normalized_clock = normalize_clock_value(clock_text)
    if not normalized_clock:
        return None
    try:
        minutes_text, seconds_text = normalized_clock.split(':', 1)
        return (int(minutes_text) * 60) + int(seconds_text)
    except (ValueError, AttributeError):
        return None

def format_clock(total_seconds):
    total_seconds = max(0, int(total_seconds))
    minutes, seconds = divmod(total_seconds, 60)
    return f"{minutes}:{seconds:02d}"

def adjust_pp_times(seconds_delta):
    for team in ('left', 'right'):
        if not state[f'{team}_pp']:
            continue
        remaining_seconds = parse_clock(state[f'{team}_pp_time'])
        if remaining_seconds is None:
            continue
        adjusted_seconds = max(0, remaining_seconds + seconds_delta)
        if adjusted_seconds == 0:
            state[f'{team}_pp_time'] = ''
            state[f'{team}_pp'] = False
        else:
            state[f'{team}_pp_time'] = format_clock(adjusted_seconds)

def current_volume_level():
    return muted_volume_level if state['mute'] else normal_volume_level

def silent_audio(seconds):
    return bytes(int(seconds * celebrate_audio_bytes_per_second))

def create_celebrate_audio_buffer():
    global celebrate_audio_buffer_data_offset
    with wave.open(celebrate_audio_buffer_path, 'wb') as buffer:
        buffer.setnchannels(celebrate_audio_channels)
        buffer.setsampwidth(celebrate_audio_sample_bytes)
        buffer.setframerate(celebrate_audio_rate)
        buffer.writeframes(silent_audio(celebrate_audio_buffer_seconds))
    data_bytes = int(celebrate_audio_buffer_seconds * celebrate_audio_bytes_per_second)
    celebrate_audio_buffer_data_offset = os.path.getsize(celebrate_audio_buffer_path) - data_bytes

def load_celebrate_audio():
    # Decodes the file into the buffer FFmpeg is reading, in place so that
    # FFmpeg sees it. Returns the seconds to play, or None if there's no audio.
    if not os.path.isfile(celebrate_audio_path):
        print(f"No celebrate audio at {celebrate_audio_path}", flush=True)
        return None
    longest_clip = celebrate_audio_buffer_seconds - celebrate_audio_lead_seconds - celebrate_audio_tail_seconds
    try:
        result = subprocess.run(
            ['ffmpeg', '-nostdin', '-v', 'error', '-i', celebrate_audio_path,
             '-t', str(longest_clip), '-f', 's16le',
             '-ar', str(celebrate_audio_rate), '-ac', str(celebrate_audio_channels), 'pipe:1'],
            capture_output=True,
            timeout=10,
        )
        if result.returncode != 0 or not result.stdout:
            print(f"Could not decode {celebrate_audio_path}: {result.stderr[-300:]!r}", flush=True)
            return None
        audio = silent_audio(celebrate_audio_lead_seconds) + result.stdout + silent_audio(celebrate_audio_tail_seconds)
        with open(celebrate_audio_buffer_path, 'r+b') as buffer:
            buffer.seek(celebrate_audio_buffer_data_offset)
            # The whole buffer, so nothing of a longer previous clip is left.
            buffer.write(audio.ljust(len(silent_audio(celebrate_audio_buffer_seconds)), b'\0'))
    except (subprocess.SubprocessError, OSError) as e:
        print(f"Could not load {celebrate_audio_path}: {e}", flush=True)
        return None
    return len(audio) / celebrate_audio_bytes_per_second

def program_audio_filters():
    # The celebrate audio is mixed in after the mute stage, so it plays even
    # while the game audio is muted. The buffer loops here, silenced, until
    # play_celebrate_audio() rewinds it and turns it up.
    audio_format = f'aformat=sample_rates={celebrate_audio_rate}:channel_layouts=stereo'
    return [
        f'[0:a]{audio_control_target}=volume={current_volume_level()},{audio_format}[a_game]',
        f'{celebrate_audio_source}=filename={celebrate_audio_buffer_path}:loop=0,{audio_format},{celebrate_audio_gain}=volume=0[a_celebrate]',
        '[a_game][a_celebrate]amix=inputs=2:duration=first:normalize=0,asplit=2[a_program][a_webrtc]',
    ]

def play_celebrate_audio(generation):
    if not is_ffmpeg_running():
        return
    with celebrate_audio_lock:
        duration = load_celebrate_audio()
        if duration is None:
            return
        send_ffmpeg_stdin_command(f'{celebrate_audio_source} -1 seek 0|0|1')
        send_ffmpeg_stdin_command(f'{celebrate_audio_gain} -1 volume {state["celebrate_volume"] / 100}')
    time.sleep(duration)
    if generation == celebrate_generation:
        send_ffmpeg_stdin_command(f'{celebrate_audio_gain} -1 volume 0')

def clear_celebrate_text(generation):
    global celebrate_text
    with state_lock:
        if generation != celebrate_generation:
            return
        celebrate_text = ''
    write_overlay_text()

def start_celebrate_audio(generation):
    threading.Thread(target=play_celebrate_audio, args=(generation,), daemon=True).start()

def celebrate_goal(team_name):
    global celebrate_text, celebrate_generation
    with state_lock:
        celebrate_generation += 1
        generation = celebrate_generation
        celebrate_text = f'{team_name} Goal!'
    write_overlay_text()
    in_stream(start_celebrate_audio, generation)
    timer = threading.Timer(celebrate_text_seconds, clear_celebrate_text, args=(generation,))
    timer.daemon = True
    timer.start()

def send_ffmpeg_stdin_command(command):
    if not is_ffmpeg_running() or ffmpeg_process.stdin is None:
        print("FFmpeg stdin command skipped because FFmpeg is not ready", flush=True)
        return False

    try:
        # FFmpeg expects `c` as a single interactive keystroke, then the
        # command line separately after it prints the prompt.
        with ffmpeg_stdin_lock:
            ffmpeg_process.stdin.write('c')
            ffmpeg_process.stdin.flush()
            time.sleep(0.05)
            ffmpeg_process.stdin.write(f'{command}\n')
            ffmpeg_process.stdin.flush()
        print(f"Sent FFmpeg stdin command: {command}", flush=True)
        return True
    except (BrokenPipeError, OSError) as e:
        print(f"FFmpeg stdin command failed: {e}", flush=True)
        return False

def update_live_volume():
    command = f'{audio_control_target} -1 volume {current_volume_level()}'
    if stream_delay_sec > 0:
        in_stream(send_ffmpeg_stdin_command, command)
        return True
    return send_ffmpeg_stdin_command(command)

def sync_mute_state(previous_mute):
    if state['mute'] == previous_mute:
        return True

    with process_lock:
        if is_ffmpeg_running() and ffmpeg_ready:
            if update_live_volume():
                return True
            print("Live volume update failed; reverting mute state", flush=True)
            with state_lock:
                state['mute'] = previous_mute
            return False

        print("FFmpeg not ready; mute state will apply on next FFmpeg start", flush=True)
        return True

# A mute on stop waits mute_on_stop_delay_sec. Each schedule or cancel moves
# the generation on, so only the latest timer may mute. mute_on_stop_timer is
# None unless a delayed mute is under way.
mute_on_stop_generation = 0
mute_on_stop_timer = None

def mute_on_stop_applies():
    return (
        phase_has_duration(state['phase'])
        and state['clock_mode'] == 'stop_time'
        and state['mute_on_stop']
        and not state['clock_running']
    )

def cancel_mute_on_stop():
    # Called with state_lock held.
    global mute_on_stop_generation, mute_on_stop_timer
    mute_on_stop_generation += 1
    if mute_on_stop_timer:
        mute_on_stop_timer.cancel()
        mute_on_stop_timer = None

def mute_on_stop():
    # Called with state_lock held, when the clock stops with Mute on Stop on.
    # Mutes now with no delay; else leaves the audio on until the delay ends.
    global mute_on_stop_timer
    cancel_mute_on_stop()
    delay = state['mute_on_stop_delay_sec']
    if delay <= 0:
        state['mute'] = True
        return
    mute_on_stop_timer = threading.Timer(delay, finish_mute_on_stop, args=(mute_on_stop_generation,))
    mute_on_stop_timer.daemon = True
    mute_on_stop_timer.start()

def finish_mute_on_stop(generation):
    global mute_on_stop_timer
    with state_lock:
        if generation != mute_on_stop_generation:
            return
        mute_on_stop_timer = None
        if not mute_on_stop_applies():
            return
        previous_mute = state['mute']
        state['mute'] = True
    sync_mute_state(previous_mute)
    write_overlay_text()
    socketio.emit('state_updated', current_state_payload())

def tick_game_clock():
    while True:
        time.sleep(1)
        previous_mute = None
        with state_lock:
            if not state['clock_running']:
                continue
            previous_mute = state['mute']
            remaining_seconds = parse_clock(state['time'])
            if remaining_seconds is None:
                continue
            if remaining_seconds <= 0:
                state['clock_running'] = False
                log_game_events()
                next_phase = next_phase_name() if phase_has_duration(state['phase']) else None
                if next_phase:
                    apply_phase_defaults(next_phase)
                elif state['clock_mode'] == 'stop_time' and state['mute_on_stop']:
                    mute_on_stop()
                updated_state = current_state_payload()
            else:
                state['time'] = format_clock(remaining_seconds - 1)
                adjust_pp_times(-1)
                penalty_game.advance(1)
                if parse_clock(state['time']) == 0:
                    state['clock_running'] = False
                    # Play stopped at 0:00, before the next phase's time is set.
                    log_game_events()
                    next_phase = next_phase_name() if phase_has_duration(state['phase']) else None
                    if next_phase:
                        apply_phase_defaults(next_phase)
                    elif state['clock_mode'] == 'stop_time' and state['mute_on_stop']:
                        mute_on_stop()
                updated_state = current_state_payload()
            log_game_events()
            sync_mute_state(previous_mute)
        write_overlay_text()
        socketio.emit('state_updated', current_state_payload())

def current_input_url():
    # None when nothing is publishing.
    return f'rtmp://{mediamtx_host}/{incoming_stream_path}' if incoming_stream_path else None

def build_rtmp_url(base_url, stream_key):
    if not stream_key:
        return base_url
    if base_url.endswith('/'):
        return f"{base_url}{stream_key}"
    return f"{base_url}/{stream_key}"

def current_program_output_url():
    # The overlaid program feed: what the relay sends to YouTube, also served
    # as the HLS preview. preview_* and output_* are older names for the keys.
    output_base = config.get('program_output_url') or config.get('preview_output_url') or config.get('output_url') or f'rtmp://{mediamtx_host}/internal/puck-score-livestream/'
    output_key = config.get('program_stream_key') or config.get('preview_stream_key') or config.get('output_stream_key') or 'preview_hls'
    return build_rtmp_url(output_base, output_key)

def current_webrtc_preview_output_url():
    output_base = config.get('webrtc_preview_output_url') or f'rtsp://{mediamtx_host}:8554/internal/puck-score-livestream/'
    output_key = config.get('webrtc_preview_stream_key') or 'preview'
    return build_rtmp_url(output_base, output_key)

def current_upstream_output_url():
    # Only a broadcast made with Create New Stream is relayed to YouTube.
    if not runtime_youtube_destination.get('broadcast_id'):
        return ''
    if runtime_youtube_destination.get('broadcast_status') in inactive_youtube_broadcast_statuses:
        return ''
    output_base = runtime_youtube_destination.get('ingestion_address') or ''
    if not output_base:
        return ''
    return build_rtmp_url(output_base, runtime_youtube_destination.get('stream_key') or '')

def save_runtime_youtube_destination():
    ensure_session_data_dir()
    with open(runtime_youtube_destination_path, 'w', encoding='utf-8') as f:
        json.dump(runtime_youtube_destination, f, indent=4)
        f.write('\n')

def load_runtime_youtube_destination():
    if not os.path.exists(runtime_youtube_destination_path):
        return

    try:
        with open(runtime_youtube_destination_path, encoding='utf-8') as f:
            payload = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        print(f"Could not load saved YouTube destination: {e}", flush=True)
        return

    if not isinstance(payload, dict):
        return

    for key in runtime_youtube_destination:
        runtime_youtube_destination[key] = payload.get(key)

def youtube_title_for_today(left_team=None, right_team=None):
    if left_team is None or right_team is None:
        with state_lock:
            left_team = left_team or state.get('left_team') or 'Left'
            right_team = right_team or state.get('right_team') or 'Right'
    # A team in the config with a full_name gets it in the title.
    left_team = goal_teams.full_name(left_team)
    right_team = goal_teams.full_name(right_team)
    return f"{left_team} vs {right_team} - {datetime.now().date().isoformat()}"

def youtube_status_snapshot():
    active_destination = (
        dict(runtime_youtube_destination)
        if runtime_youtube_destination.get('broadcast_id') and runtime_youtube_destination.get('broadcast_status') not in inactive_youtube_broadcast_statuses
        else {}
    )
    active_destination.pop('stream_key', None)
    return {
        'authorized': os.path.exists(google_token_path),
        'oauth_configured': google_client_config() is not None,
        'channel_choices': [],
        'active_destination': active_destination,
        'can_stop': bool(runtime_youtube_destination.get('broadcast_id') and runtime_youtube_destination.get('broadcast_status') not in inactive_youtube_broadcast_statuses),
    }

def active_youtube_broadcast_runtime_status(service):
    broadcast_id = runtime_youtube_destination.get('broadcast_id')
    if not broadcast_id or runtime_youtube_destination.get('broadcast_status') in inactive_youtube_broadcast_statuses:
        return {}

    broadcast_response = service.liveBroadcasts().list(
        part='status',
        id=broadcast_id,
    ).execute()
    broadcast_items = broadcast_response.get('items') or []
    if not broadcast_items:
        return {
            'life_cycle_status': 'missing',
            'is_live': False,
            'concurrent_viewers': None,
        }

    life_cycle_status = ((broadcast_items[0].get('status') or {}).get('lifeCycleStatus')) or runtime_youtube_destination.get('broadcast_status')

    video_response = service.videos().list(
        part='liveStreamingDetails,status',
        id=broadcast_id,
    ).execute()
    video_items = video_response.get('items') or []
    live_streaming_details = (video_items[0].get('liveStreamingDetails') or {}) if video_items else {}
    video_status = (video_items[0].get('status') or {}) if video_items else {}
    concurrent_viewers = live_streaming_details.get('concurrentViewers')

    stream_status = {}
    stream_id = runtime_youtube_destination.get('stream_id')
    if stream_id:
        stream_response = service.liveStreams().list(
            part='status',
            id=stream_id,
        ).execute()
        stream_items = stream_response.get('items') or []
        stream_status = (stream_items[0].get('status') or {}) if stream_items else {}

    try:
        concurrent_viewers = int(concurrent_viewers) if concurrent_viewers is not None else None
    except (TypeError, ValueError):
        concurrent_viewers = None

    runtime_youtube_destination['broadcast_status'] = life_cycle_status
    save_runtime_youtube_destination()

    return {
        'life_cycle_status': life_cycle_status,
        'is_live': life_cycle_status == 'live',
        'concurrent_viewers': concurrent_viewers,
        'public_stats_viewable': video_status.get('publicStatsViewable'),
        'stream_status': stream_status,
    }

def google_client_config():
    config_client_id = config.get('google_oauth_client_id')
    config_client_secret = config.get('google_oauth_client_secret')
    if config_client_id and config_client_secret:
        return {
            'web': {
                'client_id': config_client_id,
                'client_secret': config_client_secret,
                'auth_uri': 'https://accounts.google.com/o/oauth2/auth',
                'token_uri': 'https://oauth2.googleapis.com/token',
                'redirect_uris': [config.get('google_oauth_redirect_uri', '')],
            }
        }

    for client_secret_path in google_client_secret_paths:
        if os.path.exists(client_secret_path):
            with open(client_secret_path, encoding='utf-8') as f:
                return json.load(f)

    return None

def google_redirect_uri():
    configured = config.get('google_oauth_redirect_uri')
    if configured:
        return configured
    return url_for('youtube_oauth_callback', _external=True)

def load_google_credentials():
    if not os.path.exists(google_token_path):
        return None
    credentials = Credentials.from_authorized_user_file(google_token_path, google_oauth_scopes)
    if not credentials.valid and credentials.refresh_token:
        credentials.refresh(GoogleAuthRequest())
        save_google_credentials(credentials)
    if not credentials.valid:
        return None
    return credentials

def save_google_credentials(credentials):
    os.makedirs(os.path.dirname(google_token_path), exist_ok=True)
    with open(google_token_path, 'w', encoding='utf-8') as f:
        f.write(credentials.to_json())

def youtube_service(credentials=None):
    credentials = credentials or load_google_credentials()
    if credentials is None:
        raise RuntimeError('YouTube is not authorized')
    return build('youtube', 'v3', credentials=credentials, cache_discovery=False)

def youtube_channel_choices(service):
    response = service.channels().list(
        part='id,snippet',
        mine=True,
        maxResults=50,
    ).execute()
    choices = []
    for item in response.get('items', []):
        snippet = item.get('snippet') or {}
        choices.append({
            'id': item.get('id'),
            'title': snippet.get('title') or 'Untitled channel',
            'thumbnail_url': (((snippet.get('thumbnails') or {}).get('default') or {}).get('url')),
        })
    return choices

def restart_relay_ffmpeg():
    global relay_ffmpeg_process
    with process_lock:
        if relay_ffmpeg_process is not None:
            stop_process(relay_ffmpeg_process)
            relay_ffmpeg_process = None
        if is_ffmpeg_running():
            start_relay_ffmpeg()

def create_youtube_broadcast_for_channel(channel_id, left_team=None, right_team=None):
    service = youtube_service()
    channels = youtube_channel_choices(service)
    selected_channel = next((item for item in channels if item['id'] == channel_id), None)
    if selected_channel is None:
        raise ValueError('Selected YouTube channel is no longer available')

    now = datetime.now(timezone.utc).replace(microsecond=0)
    title = youtube_title_for_today(left_team=left_team, right_team=right_team)
    latency = config.get('youtube_latency_preference', 'ultraLow')
    privacy = config.get('youtube_privacy_status', 'public')
    scoresheet_url = scoresheet_page_url()
    description = 'Powered by: https://github.com/paulmossman/puck-score-live#puckscorelive'
    if scoresheet_url:
        description = f'Scoresheet: {scoresheet_url}\n\n{description}'

    stream_response = service.liveStreams().insert(
        part='snippet,cdn,contentDetails,status',
        body={
            'snippet': {
                'title': title,
                'description': f'Created by PuckScoreLive for {selected_channel["title"]}',
            },
            'cdn': {
                'frameRate': youtube_stream_frame_rate,
                'ingestionType': 'rtmp',
                'resolution': youtube_stream_resolution,
            },
            'contentDetails': {
                'isReusable': False,
            },
        },
    ).execute()

    broadcast_response = service.liveBroadcasts().insert(
        part='snippet,status,contentDetails',
        body={
            'snippet': {
                'title': title,
                'description': description,
                'scheduledStartTime': now.isoformat().replace('+00:00', 'Z'),
            },
            'status': {
                'privacyStatus': privacy,
                'selfDeclaredMadeForKids': False,
            },
            'contentDetails': {
                'enableAutoStart': True,
                # Not auto-stopped, so the stream can drop out (phone, network
                # or an app restart) and reconnect without YouTube ending the
                # broadcast. End it with the Stop Stream page.
                'enableAutoStop': False,
                'latencyPreference': latency,
            },
        },
    ).execute()

    service.liveBroadcasts().bind(
        part='id,contentDetails',
        id=broadcast_response['id'],
        streamId=stream_response['id'],
    ).execute()

    ingestion_info = ((stream_response.get('cdn') or {}).get('ingestionInfo') or {})
    runtime_youtube_destination.update({
        'broadcast_id': broadcast_response.get('id'),
        'broadcast_title': title,
        'broadcast_status': ((broadcast_response.get('status') or {}).get('lifeCycleStatus')) or 'created',
        'broadcast_url': f"https://www.youtube.com/watch?v={broadcast_response.get('id')}",
        'channel_id': selected_channel['id'],
        'channel_title': selected_channel['title'],
        'stream_id': stream_response.get('id'),
        'stream_key': ingestion_info.get('streamName'),
        'ingestion_address': ingestion_info.get('ingestionAddress'),
    })

    if runtime_youtube_destination['stream_key']:
        # Saved to data/, not config.yml: rewriting config.yml would drop its comments.
        save_runtime_youtube_destination()
        restart_relay_ffmpeg()

    return {
        'title': title,
        'broadcast_id': runtime_youtube_destination['broadcast_id'],
        'broadcast_url': runtime_youtube_destination['broadcast_url'],
        'channel_id': runtime_youtube_destination['channel_id'],
        'channel_title': runtime_youtube_destination['channel_title'],
    }

def update_active_youtube_broadcast_title(left_team=None, right_team=None):
    broadcast_id = runtime_youtube_destination.get('broadcast_id')
    if not broadcast_id or runtime_youtube_destination.get('broadcast_status') in inactive_youtube_broadcast_statuses:
        return None

    service = youtube_service()
    response = service.liveBroadcasts().list(
        part='snippet,status,contentDetails',
        id=broadcast_id,
    ).execute()
    items = response.get('items') or []
    if not items:
        raise ValueError('Active YouTube broadcast could not be found')

    item = items[0]
    title = youtube_title_for_today(left_team=left_team, right_team=right_team)
    snippet = dict(item.get('snippet') or {})
    snippet['title'] = title

    updated = service.liveBroadcasts().update(
        part='snippet,status,contentDetails',
        body={
            'id': broadcast_id,
            'snippet': snippet,
            'status': item.get('status') or {},
            'contentDetails': item.get('contentDetails') or {},
        },
    ).execute()

    runtime_youtube_destination['broadcast_title'] = title
    runtime_youtube_destination['broadcast_status'] = ((updated.get('status') or {}).get('lifeCycleStatus')) or runtime_youtube_destination.get('broadcast_status')
    save_runtime_youtube_destination()
    return title

def stop_relay_ffmpeg():
    global relay_ffmpeg_process
    with process_lock:
        if relay_ffmpeg_process is not None:
            stop_process(relay_ffmpeg_process)
            relay_ffmpeg_process = None
    socketio.emit('state_updated', current_state_payload())

def current_youtube_broadcast_status(service, broadcast_id):
    response = service.liveBroadcasts().list(
        part='status',
        id=broadcast_id,
    ).execute()
    items = response.get('items') or []
    if not items:
        return 'deleted'
    return ((items[0].get('status') or {}).get('lifeCycleStatus')) or runtime_youtube_destination.get('broadcast_status')

def stop_active_youtube_broadcast():
    broadcast_id = runtime_youtube_destination.get('broadcast_id')
    if not broadcast_id:
        raise ValueError('No active YouTube broadcast is available to stop')
    if runtime_youtube_destination.get('broadcast_status') in inactive_youtube_broadcast_statuses:
        return dict(runtime_youtube_destination)

    service = youtube_service()
    current_status = current_youtube_broadcast_status(service, broadcast_id)

    if current_status in deletable_youtube_broadcast_statuses:
        service.liveBroadcasts().delete(
            id=broadcast_id,
        ).execute()
        runtime_youtube_destination['broadcast_status'] = 'deleted'
        save_runtime_youtube_destination()
        stop_relay_ffmpeg()
        return dict(runtime_youtube_destination)

    if current_status in inactive_youtube_broadcast_statuses:
        runtime_youtube_destination['broadcast_status'] = current_status
        save_runtime_youtube_destination()
        stop_relay_ffmpeg()
        return dict(runtime_youtube_destination)

    transitioned = service.liveBroadcasts().transition(
        part='status',
        id=broadcast_id,
        broadcastStatus='complete',
    ).execute()

    runtime_youtube_destination['broadcast_status'] = ((transitioned.get('status') or {}).get('lifeCycleStatus')) or 'complete'
    save_runtime_youtube_destination()
    stop_relay_ffmpeg()

    return dict(runtime_youtube_destination)

def measure_input_audio_level():
    input_url = current_input_url()
    if not input_url:
        return None
    cmd = [
        'ffmpeg',
        '-nostats',
        '-t', '2',
        '-i', input_url,
        '-af', 'volumedetect',
        '-vn',
        '-sn',
        '-dn',
        '-f', 'null',
        '-',
    ]
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=6,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None

    match = volume_pattern.search(result.stderr or '')
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None

def audio_level_status(audio_db):
    if audio_db is None:
        return ('Waiting for stream', False)
    if audio_db <= -80:
        return (f'Silent ({audio_db:.0f} dB)', False)
    return (f'Active ({audio_db:.0f} dB)', True)

def monitor_input_audio():
    last_snapshot = (None, None, None)
    while True:
        ready = incoming_stream_path is not None
        audio_db = measure_input_audio_level() if ready else None
        label, is_active = audio_level_status(audio_db)
        snapshot = (audio_db, label, is_active)
        if snapshot != last_snapshot:
            with state_lock:
                state['incoming_audio_db'] = audio_db
                state['incoming_audio_label'] = label
                state['incoming_audio_active'] = is_active
            socketio.emit('state_updated', current_state_payload())
            last_snapshot = snapshot
        time.sleep(incoming_audio_monitor_interval_seconds)

def stream_path_from_url(url):
    parsed = urllib.parse.urlparse(url)
    return parsed.path.strip('/')

def mediamtx_path_ready(stream_path):
    global last_stream_ready_state
    if not stream_path:
        return False

    try:
        with urllib.request.urlopen(mediamtx_api_url, timeout=2) as response:
            payload = json.load(response)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        if last_stream_ready_state is not False:
            print(f"MediaMTX API unavailable: {e}", flush=True)
            last_stream_ready_state = False
        return False

    for item in payload.get('items', []):
        if not item:
            continue
        if item.get('name') != stream_path:
            continue
        ready = bool(item.get('ready'))
        if ready != last_stream_ready_state:
            print(f"MediaMTX path {stream_path} ready={ready}", flush=True)
            last_stream_ready_state = ready
        return ready

    if last_stream_ready_state is not False:
        print(f"MediaMTX path {stream_path} is not present", flush=True)
        last_stream_ready_state = False
    return False

def mediamtx_ready_source_id(stream_path):
    # The id of the connection publishing to stream_path, or None if the path
    # isn't ready. Doesn't log, unlike mediamtx_path_ready.
    try:
        with urllib.request.urlopen(mediamtx_api_url, timeout=2) as response:
            payload = json.load(response)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        return None
    for item in payload.get('items') or []:
        if item and item.get('name') == stream_path and item.get('ready'):
            return (item.get('source') or {}).get('id') or ''
    return None

def app_output_paths():
    # The MediaMTX paths the overlay FFmpeg publishes to, which aren't the
    # incoming stream.
    return {
        stream_path_from_url(url)
        for url in (current_program_output_url(), current_webrtc_preview_output_url())
    }

def find_incoming_stream_path():
    # The incoming stream can be published to any MediaMTX path (MediaMTX
    # itself refuses an empty one), so it's whichever ready path isn't one
    # of the app's own outputs. With more than one, the one already in use
    # stays; otherwise the first to start publishing. Sets and returns
    # incoming_stream_path.
    global incoming_stream_path, incoming_stream_tracks
    try:
        with urllib.request.urlopen(mediamtx_api_url, timeout=2) as response:
            items = json.load(response).get('items') or []
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        if incoming_stream_path is not None:
            print(f"MediaMTX API unavailable: {e}", flush=True)
        items = []
    own_paths = app_output_paths()
    ready = {
        item['name']: item for item in items
        if item and item.get('ready') and item.get('name') and item['name'] not in own_paths
    }
    if incoming_stream_path in ready:
        path = incoming_stream_path
    elif ready:
        path = min(ready, key=lambda name: ready[name].get('readyTime') or '')
    else:
        path = None
    record_incoming_bytes(path, ready.get(path))
    if path != incoming_stream_path:
        print(f"Incoming stream path: {path}", flush=True)
        if len(ready) > 1:
            print(f"Ignoring other incoming stream paths: {', '.join(sorted(set(ready) - {path}))}", flush=True)
        incoming_stream_path = path
    incoming_stream_tracks = (ready[path].get('tracks') or []) if path else []
    return path

def record_incoming_bytes(path, item):
    # MediaMTX counts the bytes received on each path (inboundBytes;
    # bytesReceived in older versions). A new path, or the count going back
    # (the phone reconnecting), starts the readings again.
    global incoming_byte_samples
    received = (item or {}).get('inboundBytes', (item or {}).get('bytesReceived'))
    if path != incoming_stream_path or not isinstance(received, int):
        incoming_byte_samples = []
    if not isinstance(received, int):
        return
    now = time.monotonic()
    samples = [sample for sample in incoming_byte_samples
               if now - sample[0] <= incoming_bitrate_window_seconds and sample[1] <= received]
    samples.append((now, received))
    incoming_byte_samples = samples

def incoming_bitrate_kbps():
    # Over the last few seconds; None without a stream or two readings.
    samples = incoming_byte_samples
    if len(samples) < 2 or samples[-1][0] <= samples[0][0]:
        return None
    return (samples[-1][1] - samples[0][1]) * 8 / (samples[-1][0] - samples[0][0]) / 1000

def start_relay_ffmpeg():
    global relay_ffmpeg_process, relay_metrics_session_id
    upstream_url = current_upstream_output_url()
    if not upstream_url:
        return
    if is_relay_ffmpeg_running():
        return

    input_url = current_program_output_url()
    if not mediamtx_path_ready(stream_path_from_url(input_url)):
        return

    session_id = uuid.uuid4().hex
    try:
        relay_cmd = [
            'ffmpeg',
            '-rtmp_live', 'live',
            '-i', input_url,
            '-c', 'copy',
            '-f', 'flv',
            '-stats_period', '1',
            '-progress', 'pipe:1',
            upstream_url,
        ]
        print("Starting relay FFmpeg:", ' '.join(relay_cmd), flush=True)
        relay_ffmpeg_process = subprocess.Popen(
            relay_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        with relay_metrics_lock:
            relay_metrics_session_id = session_id
        threading.Thread(target=watch_relay_ffmpeg, args=(relay_ffmpeg_process,), daemon=True).start()
        threading.Thread(
            target=watch_relay_progress,
            args=(relay_ffmpeg_process, session_id),
            daemon=True,
        ).start()
        socketio.emit('state_updated', current_state_payload())
    except Exception as e:
        print(f"Error starting relay FFmpeg: {e}", flush=True)
        relay_ffmpeg_process = None
        with relay_metrics_lock:
            relay_metrics_session_id = None

def overlay_video_filters(input_label, output_label, penalty_x, message_options, celebrate_y, layout, text_paths=None):
    # The single definition of the overlay. Used for the live stream and for
    # the UI's "Show video" off preview (render_overlay_preview_jpeg), so the
    # two always look identical.
    paths = text_paths or overlay_text_paths
    box = f"box=1:boxcolor=black@0.69:boxborderw={layout['box_border']}"
    margin = layout['margin']
    # expansion=none so a typed "%" is shown as-is rather than parsed.
    message = ':'.join(
        [f"reload=1:expansion=none:fontcolor=white:fontsize={layout['message_font']}:line_spacing={layout['message_line_spacing']}:boxcolor=black@0.69:boxborderw={layout['box_border']}:bordercolor=black:x=(w-tw)/2:y=(h-th)/2"]
        + [f'{option}={value}' for option, value in message_options.items()]
    )
    return [
        f"[{input_label}]drawtext=fontfile={primary_font_path}:textfile={paths['left']}:reload=1:fontcolor=white:fontsize={layout['team_font']}:{box}:x={margin}:y={margin}[v_left]",
        f"[v_left]drawtext=fontfile={primary_font_path}:textfile={paths['right']}:reload=1:fontcolor=white:fontsize={layout['team_font']}:{box}:x=w-tw-{margin}:y={margin}[v_right]",
        f"[v_right]drawtext=fontfile={primary_font_path}:textfile={paths['time']}:reload=1:fontcolor=white:fontsize={layout['time_font']}:{box}:x=(w-tw)/2:y={margin}[v_time]",
        f"[v_time]drawtext=fontfile={primary_font_path}:textfile={paths['phase']}:reload=1:fontcolor=white:fontsize={layout['small_font']}:{box}:x={margin}:y=h-th-{margin}[v_phase]",
        f"[v_phase]{overlay_penalty_filters['left']}=fontfile={primary_font_path}:textfile={paths['left_penalty']}:reload=1:fontcolor=white:fontsize={layout['small_font']}:{box}:x={penalty_x['left']}:y={margin}[v_left_penalty]",
        f"[v_left_penalty]{overlay_penalty_filters['right']}=fontfile={primary_font_path}:textfile={paths['right_penalty']}:reload=1:fontcolor=white:fontsize={layout['small_font']}:{box}:x={penalty_x['right']}:y={margin}[v_right_penalty]",
        f"[v_right_penalty]drawtext=fontfile={primary_font_path}:textfile={paths['mute']}:reload=1:fontcolor=white:fontsize={layout['small_font']}:{box}:x=(w-tw)/2:y=h-th-{margin}[v_mute]",
        f"[v_mute]{overlay_celebrate_filter}=fontfile={primary_font_path}:textfile={paths['celebrate']}:reload=1:expansion=none:fontcolor=white:fontsize={layout['time_font']}:{box}:x=(w-tw)/2:y={celebrate_y}[v_celebrate]",
        f"[v_celebrate]{overlay_goal_filter}=fontfile={primary_font_path}:textfile={paths['goal']}:reload=1:expansion=none:fontcolor=white:fontsize={layout['goal_font']}:line_spacing={layout['goal_line_spacing']}:text_align=center:{box}:x=(w-tw)/2:y={celebrate_y}[v_goal]",
        f"[v_goal]{overlay_message_filters[0]}=fontfile={regular_font_path}:textfile={paths['message']}:{message}[v_message]",
        f"[v_message]{overlay_message_filters[1]}=fontfile={primary_font_path}:textfile={paths['message_bold']}:{message}[{output_label}]",
    ]

def render_overlay_preview_jpeg():
    overlay_text = current_overlay_text()
    write_overlay_files(overlay_preview_text_paths, overlay_text)
    resolution = incoming_video_resolution or default_video_resolution
    layout = overlay_layout(resolution)
    penalty_x = penalty_x_expressions(overlay_text, layout)
    filter_complex = ';'.join(overlay_video_filters('0:v', 'v_out', penalty_x, message_filter_options(layout), celebrate_y_expression(layout), layout, overlay_preview_text_paths))
    result = subprocess.run(
        [
            'ffmpeg', '-v', 'error',
            '-f', 'lavfi', '-i', f'color=c={overlay_preview_background}:s={resolution}',
            '-filter_complex', filter_complex,
            '-map', '[v_out]', '-frames:v', '1',
            '-f', 'image2pipe', '-c:v', 'mjpeg', '-q:v', '4', '-',
        ],
        capture_output=True,
        timeout=10,
    )
    if result.returncode != 0 or not result.stdout:
        raise RuntimeError(result.stderr.decode('utf-8', errors='replace').strip() or 'no output')
    return result.stdout

def mediamtx_output_path(output_url):
    # The MediaMTX path FFmpeg publishes output_url to, or None if it isn't
    # published to MediaMTX (a custom program_output_url).
    return stream_path_from_url(output_url) if output_url.startswith(f'rtmp://{mediamtx_host}/') else None

def wait_for_ffmpeg_output(process, output_url, previous_source_id, timeout_seconds=10):
    # Returns once this FFmpeg is publishing to output_url in MediaMTX, so
    # the relay can start straight away, or after timeout_seconds. A ready
    # path with previous_source_id is the FFmpeg that was just stopped, not
    # yet cleared. Without a MediaMTX path to watch, waits the whole timeout,
    # as a fixed wait did. Returns False if FFmpeg exited first.
    stream_path = mediamtx_output_path(output_url)
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        if stream_path:
            source_id = mediamtx_ready_source_id(stream_path)
            if source_id is not None and source_id != previous_source_id:
                return True
        time.sleep(0.2)
    return process.poll() is None

def log_message(message):
    print(message, flush=True)

def ffmpeg_has_filter(name):
    try:
        result = subprocess.run(['ffmpeg', '-hide_banner', '-filters'], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return any(line.split()[1:2] == [name] for line in result.stdout.splitlines())

def check_auto_zoom_support():
    # Quick checks at startup, so the first stream knows whether to set up
    # auto-zoom. The model loads afterwards (load_auto_zoom_model).
    if not auto_zoom_phase_names:
        return
    missing = [name for name in ('numpy', 'cv2', 'onnxruntime', 'zmq') if importlib.util.find_spec(name) is None]
    if missing:
        auto_zoom_status['problem'] = f"Missing Python packages ({', '.join(missing)}): run ops up"
    elif not ffmpeg_has_filter('zmq'):
        auto_zoom_status['problem'] = 'This FFmpeg has no zmq filter: install a full build (on macOS: brew install ffmpeg-full)'
    else:
        auto_zoom_status['supported'] = True
    if auto_zoom_status['problem']:
        print(f"Auto-zoom unavailable: {auto_zoom_status['problem']}", flush=True)

def provider_label(providers):
    name = (providers or ['CPUExecutionProvider'])[0].replace('ExecutionProvider', '')
    return {'Dml': 'DirectML'}.get(name, name)

def load_auto_zoom_model():
    # Downloads the pinned model the first time (src/autozoom/model.py).
    global auto_zoom_detector
    try:
        import numpy
        from autozoom.detector import Detector
        detector = Detector(providers='cpu' if auto_zoom_providers == 'cpu' else None, log=log_message)
        # CoreML compiles the model on the first run, which can take a while.
        detector(numpy.zeros((autozoom_live.ANALYSIS_HEIGHT, autozoom_live.ANALYSIS_WIDTH, 3), numpy.uint8))
        auto_zoom_detector = detector
        auto_zoom_status.update(available=True, problem=None, provider=provider_label(detector.providers))
        print(f"Auto-zoom model loaded ({auto_zoom_status['provider']})", flush=True)
    except Exception as e:
        auto_zoom_status['problem'] = f'The model could not be loaded: {e}'
        print(f"Auto-zoom unavailable: {auto_zoom_status['problem']}", flush=True)
    finally:
        auto_zoom_status['loading'] = False
    socketio.emit('state_updated', current_state_payload())

def start_loading_auto_zoom_model():
    # At startup, and again at each stream start if it failed (no internet).
    if not auto_zoom_status['supported'] or auto_zoom_detector is not None or auto_zoom_status['loading']:
        return
    auto_zoom_status['loading'] = True
    threading.Thread(target=load_auto_zoom_model, daemon=True).start()

def auto_zoom_on():
    return bool(state['auto_zoom_active']) and auto_zoom_status['available']

def auto_zoom_inputs(sender):
    # Asked by the analysis for each frame: whether to zoom, and whether play
    # is running. In stop time, the clock running is play running; in run
    # time the clock doesn't stop for whistles, so it's unknown (None).
    active = auto_zoom_on()
    sender.enabled = active
    clock_running = None
    if state['clock_mode'] == 'stop_time' and phase_has_duration(state['phase']):
        clock_running = bool(state['clock_running'])
    return active, clock_running

def sync_auto_zoom_sender():
    # Switching off eases out to the full frame at once, not after the delay.
    pipeline = auto_zoom_pipeline
    if pipeline:
        pipeline['sender'].enabled = auto_zoom_on()

def report_auto_zoom_status(mode, detect_ms):
    previous = (auto_zoom_status['mode'], auto_zoom_status['detect_ms'])
    auto_zoom_status['mode'] = mode
    auto_zoom_status['detect_ms'] = None if detect_ms is None else int(round(detect_ms / 5.0) * 5)
    if (auto_zoom_status['mode'], auto_zoom_status['detect_ms']) != previous:
        socketio.emit('state_updated', current_state_payload())

def trip_auto_zoom(reason):
    # A safeguard turned auto-zoom off. It stays off until it's turned on in
    # the UI or the next phase starts.
    with state_lock:
        state['auto_zoom_active'] = False
        auto_zoom_status['reason'] = reason
        payload = current_state_payload()
    sync_auto_zoom_sender()
    socketio.emit('state_updated', payload)

def start_auto_zoom_pipeline(input_url, video_port, zmq_port, width, height):
    # Called with process_lock held, once the overlay FFmpeg is listening on
    # video_port. The tap copies the incoming stream; the delay line passes it
    # to the overlay FFmpeg stream_delay_sec later, and to the analysis now.
    global auto_zoom_pipeline, stream_delay_sec
    tap = subprocess.Popen(
        ['ffmpeg', '-nostdin', '-hide_banner', '-v', 'error', '-rtmp_live', 'live', '-i', input_url,
         '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy', '-f', 'mpegts', 'pipe:1'],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
    )
    delay_line = autozoom_live.DelayLine(tap.stdout, auto_zoom_delay_sec, video_port, log=log_message).start()
    commands = autozoom_live.ZmqCommands(zmq_port, log=log_message)
    fps = float(incoming_video_frame_rate or 30)
    sender = autozoom_live.CropSender(commands.send, width, height, fps=fps, log=log_message).start()
    auto_zoom_pipeline = {
        'tap': tap, 'delay_line': delay_line, 'commands': commands, 'sender': sender,
        'decoder': None, 'feed': None, 'analysis_stopped': False,
    }
    stream_delay_sec = auto_zoom_delay_sec
    print(f"Auto-zoom: the stream is delayed {auto_zoom_delay_sec:g} s", flush=True)
    start_auto_zoom_analysis()

def start_auto_zoom_analysis():
    # Called with process_lock held: when the pipeline starts, and from
    # monitor_stream once the model has loaded.
    pipeline = auto_zoom_pipeline
    if not pipeline or pipeline['decoder'] or pipeline['analysis_stopped'] or auto_zoom_detector is None:
        return
    decoder = subprocess.Popen(autozoom_live.analysis_decoder_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def feed_decoder(chunk):
        decoder.stdin.write(chunk)
        decoder.stdin.flush()

    feed = autozoom_live.LiveFeed(feed_decoder, log=log_message)
    sender = pipeline['sender']
    runner = autozoom_live.AnalysisRunner(
        auto_zoom_detector, sender, auto_zoom_delay_sec, lambda: auto_zoom_inputs(sender),
        on_status=report_auto_zoom_status, on_trip=trip_auto_zoom, lag=feed.lag,
        log=log_message,
    )
    pipeline.update(decoder=decoder, feed=feed)
    pipeline['delay_line'].live = feed.put
    threading.Thread(target=run_auto_zoom_analysis, args=(pipeline, runner, decoder), daemon=True).start()
    print("Auto-zoom analysis started", flush=True)

def run_auto_zoom_analysis(pipeline, runner, decoder):
    error = None
    try:
        runner.run(autozoom_live.read_frames(decoder.stdout))
    except Exception as e:
        error = e
    pipeline['sender'].enabled = False
    if auto_zoom_pipeline is not pipeline:
        return    # the stream stopped
    # Not restarted: something is wrong, and the stream carries on at full frame.
    pipeline['analysis_stopped'] = True
    reason = f'The analysis stopped: {error}' if error else 'The analysis stopped'
    print(f"Auto-zoom: {reason}", flush=True)
    auto_zoom_status.update(mode=None, detect_ms=None)
    trip_auto_zoom(reason)

def stop_auto_zoom_pipeline():
    # Called with process_lock held, when the overlay FFmpeg stops.
    global auto_zoom_pipeline, stream_delay_sec, stream_generation
    pipeline, auto_zoom_pipeline = auto_zoom_pipeline, None
    stream_delay_sec = 0.0
    stream_generation += 1
    auto_zoom_status.update(mode=None, detect_ms=None)
    if not pipeline:
        return
    pipeline['sender'].stop()
    pipeline['commands'].close()
    pipeline['delay_line'].stop()
    if pipeline['feed']:
        pipeline['feed'].close()
    stop_process(pipeline['tap'])
    stop_process(pipeline['decoder'])

def current_auto_zoom_payload():
    pipeline = auto_zoom_pipeline
    running = bool(pipeline and pipeline['decoder'] and not pipeline['analysis_stopped'])
    return {
        'configured': bool(auto_zoom_phase_names),
        'phases': auto_zoom_phase_names,
        'supported': auto_zoom_status['supported'],
        'loading': auto_zoom_status['loading'],
        'available': auto_zoom_status['available'],
        'problem': auto_zoom_status['problem'],
        'reason': auto_zoom_status['reason'],
        'running': running,
        'mode': autozoom_live.MODE_LABELS.get(auto_zoom_status['mode']) if running else None,
        'detect_ms': auto_zoom_status['detect_ms'] if running else None,
        'provider': auto_zoom_status['provider'],
        'delay_sec': auto_zoom_delay_sec,
        'stream_delay_sec': stream_delay_sec,
    }

def run_ffmpeg(probe=True):
    # probe=False reuses the incoming resolution from the last start, when
    # only the YouTube output settings changed, which saves ~2 s of ffprobe.
    global ffmpeg_process, ffmpeg_ready, sent_celebrate_y
    input_url = current_input_url()
    if not input_url:
        # The stream went away (e.g. just before an output-settings restart);
        # monitor_stream starts FFmpeg again when one appears.
        return
    program_output_url = current_program_output_url()
    webrtc_output_url = current_webrtc_preview_output_url()
    
    try:
        program_path = mediamtx_output_path(program_output_url)
        previous_source_id = mediamtx_ready_source_id(program_path) if program_path else None
        stop_ffmpeg()
        ffmpeg_ready = False
        if probe or incoming_video_resolution is None:
            set_incoming_video_format(*probe_video_format(input_url))
        layout = overlay_layout(incoming_video_resolution)
        write_overlay_text(force=True)
        sent_penalty_x_expressions.clear()
        sent_penalty_x_expressions.update(penalty_x_expressions(current_overlay_text(), layout))
        sent_message_options.clear()
        sent_message_options.update(message_filter_options(layout))
        sent_celebrate_y = celebrate_y_expression(layout)
        create_celebrate_audio_buffer()
        # With auto-zoom, the video comes from the delay line, through the crop.
        start_loading_auto_zoom_model()
        auto_zoom = auto_zoom_status['supported'] and incoming_video_resolution is not None
        if auto_zoom:
            width, height = (int(value) for value in incoming_video_resolution.split('x'))
            video_port = autozoom_live.free_port()
            zmq_port = autozoom_live.free_port()
            while zmq_port == video_port:
                zmq_port = autozoom_live.free_port()
            video_input = ['-f', 'mpegts', '-i', f'tcp://127.0.0.1:{video_port}?listen=1']
            video_filters = [autozoom_live.crop_chain('0:v', 'v_cropped', width, height, zmq_port)]
            overlay_input = 'v_cropped'
        else:
            video_input = ['-rtmp_live', 'live', '-i', input_url]
            video_filters = []
            overlay_input = '0:v'
        filter_complex = ';'.join(video_filters + overlay_video_filters(overlay_input, 'v_composited', sent_penalty_x_expressions, sent_message_options, sent_celebrate_y, layout) + [
            '[v_composited]split=2[v_program_full][v_webrtc]',
            program_scale_filter('v_program_full', 'v_program'),
        ] + program_audio_filters())
        cmd = [
            'ffmpeg',
            # FFmpeg only reads stdin commands once per stats period (default
            # 0.5s), which is too slow for the rewind and turn-up of
            # play_celebrate_audio to land together.
            '-nostats',
            '-stats_period', '0.05',
            '-progress', 'pipe:1',
            *video_input,
            '-filter_complex', filter_complex,
            '-map', '[v_program]',
            '-map', '[a_program]',
            '-c:v', 'libx264',
            '-pix_fmt', 'yuv420p',
            '-preset', 'veryfast',
            '-tune', 'zerolatency',
            '-g', '30',
            '-keyint_min', '30',
            '-sc_threshold', '0',
            '-bf', '0',
            *program_video_rate_options(),
            '-c:a', 'aac',
            '-b:a', '128k',
            '-f', 'flv',
            program_output_url,
            '-map', '[v_webrtc]',
            '-map', '[a_webrtc]',
            *preview_video_encoder_options(),
            '-g', '30',
            '-keyint_min', '30',
            '-sc_threshold', '0',
            '-bf', '0',
            '-c:a', 'libopus',
            '-b:a', '96k',
            '-application', 'lowdelay',
            '-f', 'rtsp',
            '-rtsp_transport', 'tcp',
            webrtc_output_url,
        ]
        print("Starting ffmpeg:", ' '.join(cmd), flush=True)
        ffmpeg_process = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        threading.Thread(
            target=watch_encoder_progress, args=(ffmpeg_process, uuid.uuid4().hex), daemon=True,
        ).start()
        
        started_at = time.monotonic()
        if auto_zoom:
            start_auto_zoom_pipeline(input_url, video_port, zmq_port, width, height)
        wait_for_ffmpeg_output(ffmpeg_process, program_output_url, previous_source_id, timeout_seconds=10 + stream_delay_sec)
        if ffmpeg_process.poll() is not None:
            print(f"FFmpeg exited early with code {ffmpeg_process.returncode}", flush=True)
            cleanup_ffmpeg()
            return

        print(f"FFmpeg program feed ready after {time.monotonic() - started_at:.1f} s", flush=True)
        threading.Thread(target=watch_ffmpeg, args=(ffmpeg_process,), daemon=True).start()
        start_relay_ffmpeg()
    except Exception as e:
        print(f"Error starting ffmpeg: {e}", flush=True)
        cleanup_ffmpeg()

def monitor_stream():
    last_ready = None
    ffmpeg_input_path = None
    while True:
        ready = find_incoming_stream_path() is not None
        if ready != last_ready:
            with state_lock:
                state['incoming_stream_ready'] = ready
            socketio.emit('state_updated', current_state_payload())
            last_ready = ready
        sync_recorder(ready)
        with process_lock:
            running = is_ffmpeg_running()
            if ready and running and incoming_stream_path != ffmpeg_input_path:
                print("Incoming stream moved to another path; restarting FFmpeg", flush=True)
                running = False
            if ready and not running:
                print("MediaMTX stream is ready; starting FFmpeg", flush=True)
                ffmpeg_input_path = incoming_stream_path
                run_ffmpeg()
            elif not ready and running:
                print("MediaMTX stream is not ready; stopping FFmpeg", flush=True)
                stop_ffmpeg()
                set_incoming_video_format(None, None)
            elif running and not is_relay_ffmpeg_running():
                start_relay_ffmpeg()
            if is_ffmpeg_running():
                start_auto_zoom_analysis()
        time.sleep(stream_monitor_interval_seconds)

def store_recording(recording):
    # Called from the recorder's threads as the recording starts, its start
    # time is refined, and it ends.
    try:
        initialize_metrics_database()
        with sqlite3.connect(metrics_database_path, timeout=5) as connection:
            connection.execute(
                '''INSERT INTO recordings (path, started_at, ended_at, seconds, error) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(path) DO UPDATE SET started_at = excluded.started_at, ended_at = excluded.ended_at,
                   seconds = excluded.seconds, error = excluded.error''',
                (os.path.relpath(recording.path, session_data_dir), recording.started_at, recording.ended_at,
                 recording.seconds, recording.error),
            )
    except sqlite3.Error as e:
        print(f"Could not store the recording's details: {e}", flush=True)

def recording_start_refined(recording):
    store_recording(recording)
    event_log.refresh()

def recording_changed(recording):
    store_recording(recording)
    event_log.refresh()
    socketio.emit('state_updated', current_state_payload())

incoming_recorder = IncomingRecorder(
    recordings_dir,
    log=lambda message: print(message, flush=True),
    on_started=recording_changed,
    on_updated=recording_start_refined,
    on_finished=recording_changed,
)

event_log = EventLog(
    metrics_database_path,
    game_events_csv_path,
    prepare_database=initialize_metrics_database,
    log=lambda message: print(message, flush=True),
)

def current_recording_path():
    # As in the recordings table: relative to the run's data directory.
    path = incoming_recorder.path()
    return os.path.relpath(path, session_data_dir) if path else None

def game_snapshot():
    sides = {Team.HOME: 'left', Team.AWAY: 'right'}
    return GameSnapshot(
        phase=state['phase'],
        clock=state['time'] if phase_has_duration(state['phase']) else '',
        running=bool(state['clock_running']),
        teams={side: overlay_team_name(side) for side in ('left', 'right')},
        scores={side: int(normalize_score_value(state[f'{side}_score'])) for side in ('left', 'right')},
        strength=penalty_game.strength,
        penalties={
            penalty.id: PenaltySnapshot(sides[penalty.team], penalty.kind.value, penalty.status.value, penalty.remaining_seconds)
            for penalty in penalty_game.penalties
        },
    )

def log_game_events(reason=''):
    # Call with state_lock held, after anything that changes the phase, clock,
    # score or penalties: what changed since the last call is logged.
    event_log.observe(game_snapshot(), reason, current_recording_path())

recording_status_interval_seconds = 10
recording_status_sent_at = 0.0

def sync_recorder(stream_ready):
    global recording_status_sent_at
    # Records while there's an incoming stream and Record is on; a stream on
    # a new path is a new file. If FFmpeg stops by itself, the next call
    # starts a new file (at most every few seconds).
    input_url = current_input_url() if stream_ready else None
    wanted = bool(state['record_incoming']) and input_url is not None
    changed = False
    if incoming_recorder.running() and (not wanted or incoming_recorder.input_url() != input_url):
        incoming_recorder.stop()
        changed = True
    if wanted and not incoming_recorder.running():
        changed = incoming_recorder.start(input_url, hevc=is_hevc(incoming_stream_tracks)) is not None or changed
    # While recording, also every so often, for the UI's size and length.
    if changed or (incoming_recorder.running() and time.monotonic() - recording_status_sent_at >= recording_status_interval_seconds):
        recording_status_sent_at = time.monotonic()
        socketio.emit('state_updated', current_state_payload())

def scoresheet_side_teams():
    return goal_teams.side_teams(scoresheet['goals'], state['left_team'], state['right_team'])

def overlay_team_name(side):
    # The name a goal entered on this side is recorded under, as in
    # record_goal.
    return state[f'{side}_team'] or side.capitalize()

def goal_team(goal, side_teams):
    # The scoring team's name: a manual goal's own, or the scoresheet side's
    # team, which is None until the rosters show which team it is.
    return goal.team_name if is_manual_goal(goal) else side_teams.get(goal.team)

def goal_celebrates(goal, side_teams):
    # A goal is celebrated only once its side's team is known from the
    # rosters, so an opponent's goal isn't celebrated by mistake while both
    # overlay teams still have the same name.
    # When both overlay sides have that name, either side's Celebrate will do.
    return scoring_side(goal, side_teams) is not None

def scoring_side(goal, side_teams):
    # The overlay side ('left' or 'right') whose team panel lists the goal in
    # its Scoring section: the side with the scoring team's name and Celebrate
    # on. None until the rosters show which team scored it. When both sides
    # have that name, the left one.
    team_name = goal_team(goal, side_teams)
    if not team_name:
        return None
    for side in ('left', 'right'):
        if overlay_team_name(side) == team_name and state[f'{side}_celebrate']:
            return side
    return None

manual_strength_values = {'even': 'even', 'power_play': 'pp', 'shorthanded': 'shg'}

def goal_entry_player(player, team_name, manual):
    # A player as the entry form shows them. A manual goal's players are as
    # they were typed. A scoresheet goal's are named as in its caption (the
    # roster's text), after the number, like the form's roster suggestions:
    # "17 MacTestface".
    if manual:
        return player_text(player)
    name = goal_teams.player_name(player, team_name)
    if not player.jersey or name == f'#{player.jersey}':
        return name or player.jersey
    return f'{player.jersey} {name}'

def manual_goal_entry(goal, team_name=None, manual=True):
    # The goal as the entry form's fields, for editing it.
    return {
        'period': goal.period,
        'clock': goal.clock,
        'scorer': goal_entry_player(goal.scorer, team_name, manual),
        'assists': [goal_entry_player(assist, team_name, manual) for assist in goal.assists],
        'assists_unknown': bool(getattr(goal, 'assists_unknown', False)),
        'strength': manual_strength_values[goal.strength.value],
        'empty_net': goal.empty_net,
    }

def phase_period(phase_name):
    # The period number for a goal entered during a phase: the number in its
    # name ("Period 2"), else the period it follows (a Flood after Period 2
    # is 2), or the next one for a timed phase such as OT.
    match = re.search(r'\d+', phase_name or '')
    if match:
        return int(match.group(0))
    period = 0
    for phase in phase_configurations:
        if phase['name'] == phase_name:
            break
        match = re.search(r'\d+', phase['name'])
        if match:
            period = int(match.group(0))
    return max(1, period + 1 if phase_has_duration(phase_name) else period)

def goal_entry_defaults(side):
    team = Team.HOME if side == 'left' else Team.AWAY
    opponent = Team.AWAY if team is Team.HOME else Team.HOME
    skaters = penalty_game.skaters_for(team)
    opponent_skaters = penalty_game.skaters_for(opponent)
    timed = phase_has_duration(state['phase'])
    return {
        'period': phase_period(state['phase']),
        'clock': format_overlay_clock(state['time']) if timed else '00:00',
        'strength': 'pp' if skaters > opponent_skaters else 'shg' if skaters < opponent_skaters else 'even',
        # The other side pulled its goalie.
        'empty_net': bool(state['right_en' if side == 'left' else 'left_en']),
    }

def goal_order(goal):
    return goal.period, -(parse_clock(goal.clock) or 0)

def all_goals():
    # Scoresheet and manual goals, in game order.
    return sorted(scoresheet['goals'] + manual_goals.goals, key=goal_order)

def current_scoresheet_payload():
    side_teams = scoresheet_side_teams()
    goals = []
    for goal in all_goals():
        manual = is_manual_goal(goal)
        entry = dict(
            goal_teams.describe(goal, goal_team(goal, side_teams)),
            id=goal.id,
            period=goal.period,
            clock=goal.clock,
            settled=goal_is_settled(goal.id),
            side=scoring_side(goal, side_teams),
            manual=manual,
            # A scoresheet goal corrected by hand.
            edited=not manual and goal_overrides.has(goal.id),
            # The entry form's fields, for editing it.
            entry=manual_goal_entry(goal, goal_team(goal, side_teams), manual),
        )
        goals.append(entry)
    rosters = {}
    entry_defaults = {}
    for side in ('left', 'right'):
        roster = goal_teams.roster(overlay_team_name(side))
        rosters[side] = [
            {'jersey': jersey, 'name': name}
            for jersey, name in sorted(roster.items(), key=lambda item: (not item[0].isdigit(), int(item[0]) if item[0].isdigit() else 0, item[0]))
        ]
        entry_defaults[side] = manual_goal_defaults[side] or goal_entry_defaults(side)
    return {
        'enabled': bool(scoresheet_source()),
        'goals': goals,
        'rosters': rosters,
        'entry_defaults': entry_defaults,
        # The periods the summary drop-downs offer, and the current one.
        'periods': [{'period': period, 'name': period_name(period)} for period in summary_periods()],
        'current_period': phase_period(state['phase']),
        'game_over': scoresheet['game_over'],
        'error': scoresheet['error'],
        'not_started': scoresheet['not_started'],
        'checked_at': scoresheet['checked_at'],
        'showing': scoresheet['showing'],
    }

def show_goal_caption(goal_id):
    scoresheet['showing'] = goal_id
    scoresheet['showing_until'] = time.monotonic() + goal_overlay_seconds
    if goal_id in scoresheet['queue']:
        scoresheet['queue'].remove(goal_id)

def advance_goal_caption():
    # Clears the caption once its time is up and shows the next queued goal.
    # A goal still being entered stays up until it settles and its time is
    # up. Returns whether the caption changed.
    showing = scoresheet['showing']
    if (showing is not None and goal_is_settled(showing)
            and time.monotonic() >= scoresheet['showing_until']):
        scoresheet['showing'] = None
    if scoresheet['showing'] is None and scoresheet['queue']:
        show_goal_caption(scoresheet['queue'][0])
    return scoresheet['showing'] != showing

def poll_scoresheet(feed):
    # Returns whether the overlay or anything in current_state_payload changed.
    error = ''
    not_started = False
    try:
        changes = feed.poll()
    except GameNotStarted:
        changes = None
        not_started = True
    except ScoresheetError as e:
        changes = None
        error = str(e)
    with state_lock:
        changed = error != scoresheet['error'] or not_started != scoresheet['not_started']
        scoresheet['error'] = error
        scoresheet['not_started'] = not_started
        # Epoch seconds; the UI shows it in the browser's time zone.
        scoresheet['checked_at'] = time.time()
        if changes is not None:
            scoresheet['feed_goals'] = feed.goals
            scoresheet['goals'] = goal_overrides.apply(feed.goals)
            scoresheet['settled'] = {goal.id for goal in feed.goals if feed.is_settled(goal.id)}
            changed = changed or bool(changes) or feed.game_over != scoresheet['game_over']
            scoresheet['game_over'] = feed.game_over
            side_teams = scoresheet_side_teams()
            for change in changes:
                goal = change.goal
                # Goal IDs and times only: the names stay out of the logs.
                print(f"Scoresheet goal {change.kind.value}: {goal.id} P{goal.period} {goal.clock} {goal.team}", flush=True)
                if change.kind is GoalChangeKind.REMOVED:
                    # A goal that comes back is new again. Mock goal IDs are
                    # positions in the file, so they come back after a goal
                    # is deleted and added again.
                    scoresheet['auto_shown'].discard(goal.id)
                    if goal.id in scoresheet['queue']:
                        scoresheet['queue'].remove(goal.id)
                    if scoresheet['showing'] == goal.id:
                        scoresheet['showing'] = None
                    continue
                if change.kind in (GoalChangeKind.ADDED, GoalChangeKind.UPDATED):
                    replace_manual_goal(goal, side_teams)
                # Goals on the scoresheet when the app starts are already
                # settled; only new ones are shown and sped up for.
                new_goal = not feed.is_settled(goal.id)
                if change.kind is GoalChangeKind.ADDED and new_goal:
                    scoresheet['fast_poll_until'] = time.monotonic() + scoresheet_new_goal_fast_seconds
                if change.kind is GoalChangeKind.SETTLED and scoresheet['showing'] == goal.id:
                    # Keep the finished caption up for the full time.
                    scoresheet['showing_until'] = max(
                        scoresheet['showing_until'], time.monotonic() + goal_overlay_seconds)
                # Shown as soon as it's reported, and filled in as the
                # scorekeeper adds the assists. Checked on updates too, in
                # case the team was only known once the goal was filled in.
                if (change.kind in (GoalChangeKind.ADDED, GoalChangeKind.UPDATED) and new_goal
                        and state['goal_auto_show'] and goal.id not in scoresheet['auto_shown']
                        and goal_celebrates(goal, side_teams)):
                    scoresheet['auto_shown'].add(goal.id)
                    scoresheet['queue'].append(goal.id)
        # A caption that comes or goes here changes the overlay too.
        changed = advance_goal_caption() or changed
    if error and changed:
        print(f"Scoresheet poll failed: {error}", flush=True)
    return changed

def replace_manual_goal(goal, side_teams):
    # The scoresheet has caught up with a goal entered by hand: list the
    # scoresheet's goal instead, and don't show its caption again.
    team_name = side_teams.get(goal.team)
    replaced = manual_goals.take_match(team_name, goal) if team_name else None
    if replaced is None:
        return
    print(f"Scoresheet goal {goal.id} replaces manual goal {replaced.id}", flush=True)
    scoresheet['auto_shown'].add(goal.id)
    scoresheet['queue'] = [goal.id if queued == replaced.id else queued for queued in scoresheet['queue']]
    if scoresheet['showing'] == replaced.id:
        scoresheet['showing'] = goal.id

def monitor_scoresheet():
    try:
        feed = open_feed(scoresheet_source())
    except (ScoresheetError, ValueError) as e:
        print(f"Scoresheet goals are off: {e}", flush=True)
        with state_lock:
            scoresheet['error'] = str(e)
        return
    last_poll = None
    while True:
        changed = False
        # Worked out on every pass, so a goal ("+" button or a new
        # scoresheet goal) speeds up a slow wait that's already under way.
        with state_lock:
            fast = time.monotonic() < scoresheet['fast_poll_until']
        if fast:
            interval = scoresheet_new_goal_poll_seconds
        elif feed.game_over and feed.all_settled:
            # Keep checking slowly after the game, for late corrections.
            interval = scoresheet_finished_poll_seconds
        else:
            interval = scoresheet_poll_seconds
        if last_poll is None or time.monotonic() >= last_poll + interval:
            last_poll = time.monotonic()
            changed = poll_scoresheet(feed)
            with state_lock:
                scoresheet_status = current_scoresheet_payload()
            # Just the goal list, so the UI's "checked at" time stays current
            # without a full state update on every poll.
            socketio.emit('scoresheet_updated', scoresheet_status)
        with state_lock:
            changed = advance_goal_caption() or changed
            updated_state = current_state_payload() if changed else None
        if updated_state is not None:
            write_overlay_text()
            socketio.emit('state_updated', updated_state)
        time.sleep(0.5)

app = Flask(__name__)
app.secret_key = os.getenv('FLASK_SECRET_KEY') or config.get('flask_secret_key') or 'easy-game-livestream-dev-secret'
socketio = SocketIO(app, cors_allowed_origins="*")

def apply_overlay_update(data):
    global state
    with state_lock:
        clock_adjustment_seconds = data.pop('clock_adjustment_seconds', 0)
        try:
            clock_adjustment_seconds = int(clock_adjustment_seconds)
        except (TypeError, ValueError):
            clock_adjustment_seconds = 0
        if clock_adjustment_seconds not in (-1, 0, 1):
            clock_adjustment_seconds = 0
        previous_mute = state['mute']
        previous_time = state['time']
        previous_clock_running = state['clock_running']
        previous_phase = state['phase']
        phase_changed = 'phase' in data and phase_configuration(data['phase']) is not None and data['phase'] != previous_phase
        previous_left_team = state['left_team']
        previous_right_team = state['right_team']
        if 'phase' in data and phase_configuration(data['phase']) is None:
            data.pop('phase')
        if 'left_score' in data:
            data['left_score'] = normalize_score_value(data['left_score'])
        if 'right_score' in data:
            data['right_score'] = normalize_score_value(data['right_score'])
        if 'time' in data:
            data['time'] = normalize_clock_value(data['time'])
        for key in ('left_pp_time', 'right_pp_time'):
            if key in data:
                data[key] = normalize_clock_value(data[key])
        if 'message_text' in data:
            data['message_text'] = str(data['message_text']).replace('\r\n', '\n').replace('\r', '\n').strip()
        if 'celebrate_position' in data and data['celebrate_position'] not in celebrate_positions:
            data.pop('celebrate_position')
        if 'celebrate_volume' in data:
            data['celebrate_volume'] = normalize_celebrate_volume(data['celebrate_volume'], state['celebrate_volume'])
        if 'mute_on_stop_delay_sec' in data:
            data['mute_on_stop_delay_sec'] = normalize_mute_on_stop_delay(data['mute_on_stop_delay_sec'], state['mute_on_stop_delay_sec'])
        if 'period_summary_side' in data and data['period_summary_side'] not in ('left', 'right'):
            data['period_summary_side'] = None
        if 'period_summary_period' in data:
            try:
                data['period_summary_period'] = max(1, int(data['period_summary_period']))
            except (TypeError, ValueError):
                data['period_summary_period'] = None
        if 'clock_mode' in data and data['clock_mode'] not in ('stop_time', 'run_time'):
            data['clock_mode'] = 'stop_time'
        if 'record_incoming' in data:
            data['record_incoming'] = bool(data['record_incoming'])
        if 'auto_zoom_active' in data:
            data['auto_zoom_active'] = bool(data['auto_zoom_active'])
            if data['auto_zoom_active']:
                auto_zoom_status['reason'] = None
        state.update(data)
        if phase_changed:
            apply_phase_defaults(state['phase'])
        if clock_adjustment_seconds:
            adjust_pp_times(clock_adjustment_seconds)
            penalty_game.adjust_remaining_seconds(clock_adjustment_seconds)
        # The UI posts the full form for mute/unmute actions, so `time` can be
        # present even when the operator did not edit the clock. Also, changing
        # clock mode or phase should not stop or start the clock by itself.
        # Only stop a running run-time clock when the time value changed.
        if state['clock_mode'] == 'run_time' and (
            'time' in data and data['time'] != previous_time
        ):
            state['clock_running'] = False
        # The UI posts mute_on_stop with every update. While stopped, that keeps
        # the audio muted, except during a delayed mute; and a Stop is handled
        # below.
        if (
            phase_has_duration(state['phase']) and not phase_changed and 'mute_on_stop' in data
            and 'clock_running' not in data and mute_on_stop_timer is None
            and state['clock_mode'] == 'stop_time' and state['mute_on_stop'] and not state['clock_running']
        ):
            state['mute'] = True
        if 'clock_running' in data:
            state['clock_running'] = bool(data['clock_running'])
            if phase_has_duration(state['phase']) and state['clock_mode'] == 'stop_time' and state['mute_on_stop']:
                if state['clock_running']:
                    cancel_mute_on_stop()
                    state['mute'] = False
                elif previous_clock_running:
                    mute_on_stop()
                elif mute_on_stop_timer is None:
                    # Already stopped: a repeat Stop mutes, but doesn't restart
                    # a delay that's under way.
                    state['mute'] = True
        # A delayed mute only waits while the clock stays stopped with Mute on
        # Stop on; also an explicit mute or un-mute replaces it.
        if 'mute' in data or phase_changed or not mute_on_stop_applies():
            cancel_mute_on_stop()
        log_game_events()
        updated_state = current_state_payload()
    print("Updating overlay with data:", data, flush=True)
    sync_auto_zoom_sender()
    if updated_state['mute'] != previous_mute:
        sync_mute_state(previous_mute)
    if (
        runtime_youtube_destination.get('broadcast_id')
        and runtime_youtube_destination.get('broadcast_status') not in inactive_youtube_broadcast_statuses
        and (
            updated_state['left_team'] != previous_left_team
            or updated_state['right_team'] != previous_right_team
        )
    ):
        try:
            updated_title = update_active_youtube_broadcast_title(
                left_team=updated_state['left_team'],
                right_team=updated_state['right_team'],
            )
            if updated_title:
                print(f"Updated active YouTube broadcast title to: {updated_title}", flush=True)
        except Exception as e:
            print(f"Could not update active YouTube broadcast title: {e}", flush=True)
    write_overlay_text()
    updated_state = current_state_payload()
    socketio.emit('state_updated', updated_state)
    return updated_state

def scoresheet_source():
    # scoresheet_url is a game's scoresheet URL, or a mock game file (see
    # scoresheets/mock.py). A mock file without a directory is in the config
    # directory.
    url = str(config.get('scoresheet_url') or '')
    if is_mock_game(url) and not os.path.isabs(url):
        return os.path.join(os.path.dirname(load_config_path), url)
    return url

def scoresheet_page_url():
    # The game's web page, or '' for a mock game.
    url = str(config.get('scoresheet_url') or '')
    return '' if is_mock_game(url) else url

def scoresheet_embed_url():
    # The game's score sheet page, shown in the UI in an iframe. For a
    # gamesheetstats.com page, hide its navigation and links unless the URL
    # already sets them.
    url = scoresheet_page_url()
    if not url:
        return ''
    parts = urllib.parse.urlsplit(url)
    if not parts.hostname or not parts.hostname.endswith('gamesheetstats.com'):
        return url
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    existing_keys = {key for key, _ in query}
    for key in ('configuration[navigation]', 'configuration[links]'):
        if key not in existing_keys:
            query.append((key, 'false'))
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))

@app.route('/')
def index():
    toggle_buffer_ms = config.get('toggle_buffer_ms', 400)
    start_show_video = config.get('start_show_video', True)
    return render_template(
        'index.html',
        webrtc_additional_hosts=os.getenv('MTX_WEBRTCADDITIONALHOSTS', ''),
        toggle_buffer_ms=toggle_buffer_ms,
        bitrate_guide=bitrate_guide,
        start_show_video=start_show_video,
        scoresheet_url=scoresheet_embed_url(),
        scoresheet_enabled=bool(scoresheet_source()),
        phases=phase_configurations,
        initial_phase=initial_phase_name,
    )

@app.route('/api/overlay-preview.jpg')
def overlay_preview():
    try:
        jpeg = render_overlay_preview_jpeg()
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"Overlay preview render failed: {error}", flush=True)
        return jsonify({'error': 'overlay preview render failed'}), 500
    return Response(jpeg, mimetype='image/jpeg', headers={'Cache-Control': 'no-store'})

@app.route('/youtube-stop')
def youtube_stop_page():
    return render_template('youtube-stop.html')

@app.route('/api/state', methods=['GET'])
def get_state():
    return jsonify(current_state_payload())

@app.route('/api/state', methods=['POST'])
def update_state():
    data = request.get_json(silent=True) or request.form.to_dict()
    if 'mute' in data and not isinstance(data['mute'], bool):
        data['mute'] = str(data['mute']).lower() in ('1', 'true', 'yes', 'on')
    for key in ('left_pp', 'left_en', 'right_pp', 'right_en', 'mute_on_stop', 'message_show', 'message_bold', 'message_centered', 'message_background', 'goal_auto_show', 'left_celebrate', 'right_celebrate', 'auto_zoom_active', 'record_incoming'):
        if key in data and not isinstance(data[key], bool):
            data[key] = str(data[key]).lower() in ('1', 'true', 'yes', 'on')
    if 'clock_running' in data and not isinstance(data['clock_running'], bool):
        data['clock_running'] = str(data['clock_running']).lower() in ('1', 'true', 'yes', 'on')
    updated_state = apply_overlay_update(data)
    return jsonify(updated_state)

@app.route('/api/penalties', methods=['POST'])
def add_penalty():
    data = request.get_json(silent=True) or {}
    player = str(data.get('player', 'Player')).strip()
    try:
        team = Team(data.get('team'))
        kind = PenaltyType(data.get('kind', PenaltyType.MINOR.value))
        if not player:
            raise ValueError('player is required')
        with state_lock:
            penalty_game.assess_penalty(team, player, kind)
            log_game_events()
            updated_state = current_state_payload()
    except (TypeError, ValueError) as error:
        return jsonify({'error': str(error)}), 400
    write_overlay_text()
    socketio.emit('state_updated', updated_state)
    return jsonify(updated_state)

@app.route('/api/penalties/<int:penalty_id>', methods=['DELETE', 'PATCH'])
def update_penalty(penalty_id):
    with state_lock:
        if request.method == 'DELETE':
            penalty = penalty_game.cancel_penalty(penalty_id)
        else:
            data = request.get_json(silent=True) or {}
            try:
                if 'kind' in data:
                    penalty = penalty_game.set_penalty_kind(penalty_id, PenaltyType(data['kind']))
                elif 'remaining_time' in data:
                    seconds = parse_clock(data['remaining_time'])
                    if seconds is None:
                        return jsonify({'error': 'remaining_time must be a valid M:SS value'}), 400
                    penalty = penalty_game.set_remaining_seconds(penalty_id, seconds)
                else:
                    return jsonify({'error': 'kind or remaining_time is required'}), 400
            except (TypeError, ValueError) as error:
                return jsonify({'error': str(error)}), 400
        if penalty is None:
            return jsonify({'error': 'active penalty not found'}), 404
        log_game_events('penalty edit')
        updated_state = current_state_payload()
    write_overlay_text()
    socketio.emit('state_updated', updated_state)
    return jsonify(updated_state)

@app.route('/api/goals/<team>', methods=['POST'])
def record_goal(team):
    try:
        scoring_team = Team(team)
    except ValueError:
        return jsonify({'error': 'team must be home or away'}), 400
    with state_lock:
        score_key = 'left_score' if scoring_team is Team.HOME else 'right_score'
        state[score_key] = str(int(normalize_score_value(state[score_key])) + 1)
        side = 'left' if scoring_team is Team.HOME else 'right'
        manual_goal_defaults[side] = goal_entry_defaults(side)
        penalty_game.record_goal(scoring_team)
        log_game_events('goal')
        celebrating_team = (state[f'{side}_team'] or side.capitalize()) if state[f'{side}_celebrate'] else None
        # The goal should reach the scoresheet soon, so check it often.
        scoresheet['fast_poll_until'] = time.monotonic() + scoresheet_new_goal_fast_seconds
        updated_state = current_state_payload()
    if celebrating_team:
        celebrate_goal(celebrating_team)
    write_overlay_text()
    socketio.emit('state_updated', updated_state)
    return jsonify(updated_state)

@app.route('/api/scoresheet/goals/<goal_id>/show', methods=['POST'])
def show_scoresheet_goal(goal_id):
    with state_lock:
        if scoresheet_goal(goal_id) is None:
            return jsonify({'error': 'no such goal'}), 404
        show_goal_caption(goal_id)
        updated_state = current_state_payload()
    write_overlay_text()
    socketio.emit('state_updated', updated_state)
    return jsonify(updated_state)

@app.route('/api/scoresheet/goals/<goal_id>', methods=['PUT', 'DELETE'])
def edit_scoresheet_goal(goal_id):
    # PUT corrects a scoresheet goal by hand; DELETE goes back to the
    # scoresheet's version of it.
    data = request.get_json(silent=True) or {}
    with state_lock:
        goal = next((goal for goal in scoresheet['feed_goals'] if goal.id == goal_id), None)
        if goal is None:
            return jsonify({'error': 'no such scoresheet goal'}), 404
        if request.method == 'DELETE':
            goal_overrides.remove(goal_id)
        else:
            try:
                goal_overrides.set(goal, data)
            except ValueError as e:
                return jsonify({'error': str(e)}), 400
        scoresheet['goals'] = goal_overrides.apply(scoresheet['feed_goals'])
        action = 'reverted' if request.method == 'DELETE' else 'corrected by hand'
        print(f"Scoresheet goal {action}: {goal_id}", flush=True)
        updated_state = current_state_payload()
    write_overlay_text()
    socketio.emit('state_updated', updated_state)
    return jsonify(updated_state)

@app.route('/api/scoresheet/manual-goals', methods=['POST'])
def add_manual_goal():
    data = request.get_json(silent=True) or {}
    side = data.get('side')
    if side not in ('left', 'right'):
        return jsonify({'error': 'side must be left or right'}), 400
    with state_lock:
        try:
            goal = manual_goals.add(overlay_team_name(side), data)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        # The next goal's defaults come from its own "+" press, or the clock.
        manual_goal_defaults[side] = None
        print(f"Manual goal added: {goal.id} P{goal.period} {goal.clock} {side}", flush=True)
        if state['goal_auto_show'] and goal_celebrates(goal, scoresheet_side_teams()):
            scoresheet['auto_shown'].add(goal.id)
            scoresheet['queue'].append(goal.id)
            advance_goal_caption()
        updated_state = current_state_payload()
    write_overlay_text()
    socketio.emit('state_updated', updated_state)
    return jsonify(updated_state)

@app.route('/api/scoresheet/manual-goals/<goal_id>', methods=['PUT'])
def update_manual_goal(goal_id):
    data = request.get_json(silent=True) or {}
    with state_lock:
        if manual_goals.get(goal_id) is None:
            return jsonify({'error': 'no such goal'}), 404
        try:
            manual_goals.update(goal_id, data)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        print(f"Manual goal updated: {goal_id}", flush=True)
        updated_state = current_state_payload()
    write_overlay_text()
    socketio.emit('state_updated', updated_state)
    return jsonify(updated_state)

@app.route('/api/scoresheet/manual-goals/<goal_id>', methods=['DELETE'])
def delete_manual_goal(goal_id):
    with state_lock:
        if manual_goals.remove(goal_id) is None:
            return jsonify({'error': 'no such goal'}), 404
        print(f"Manual goal deleted: {goal_id}", flush=True)
        if goal_id in scoresheet['queue']:
            scoresheet['queue'].remove(goal_id)
        if scoresheet['showing'] == goal_id:
            scoresheet['showing'] = None
            advance_goal_caption()
        updated_state = current_state_payload()
    write_overlay_text()
    socketio.emit('state_updated', updated_state)
    return jsonify(updated_state)

@app.route('/api/scoresheet/hide', methods=['POST'])
def hide_scoresheet_goal():
    # Hides the caption and drops any goals waiting to be shown.
    with state_lock:
        scoresheet['showing'] = None
        scoresheet['queue'].clear()
        updated_state = current_state_payload()
    write_overlay_text()
    socketio.emit('state_updated', updated_state)
    return jsonify(updated_state)

@app.route('/api/stream/metrics', methods=['GET'])
def stream_metrics():
    duration_text = request.args.get('minutes', '15')
    if not re.fullmatch(r'[0-9]+', duration_text):
        return jsonify({'error': 'minutes must be an integer'}), 400
    duration_minutes = int(duration_text)
    if not 1 <= duration_minutes <= 1440:
        return jsonify({'error': 'minutes must be between 1 and 1440'}), 400

    with relay_metrics_lock:
        session_id = relay_metrics_session_id

    # Shown whenever the app runs: the CPU, thermal and encoder measurements
    # don't need YouTube. The relay's lanes are empty until it's live.
    try:
        initialize_metrics_database()
        cutoff = time.time() - (duration_minutes * 60)
        # From one interval earlier, so the first CPU sample has a rate.
        progress_cutoff = cutoff - cpu_metrics_interval_seconds - 5
        with sqlite3.connect(metrics_database_path, timeout=5) as connection:
            # Every relay session in the window, so earlier ones (before an
            # app restart) still show; the chart breaks the line between them.
            rows = connection.execute(
                '''SELECT timestamp, out_time_seconds, total_size_bytes, speed,
                          ffmpeg_bitrate_kbps, send_mbps, session_id
                   FROM relay_metrics
                   WHERE timestamp >= ?
                   ORDER BY timestamp''',
                (cutoff,),
            ).fetchall()
            health_rows = connection.execute(
                '''SELECT timestamp, status, issues FROM youtube_health
                   WHERE timestamp >= ? ORDER BY timestamp''',
                (cutoff,),
            ).fetchall()
            relay_progress = connection.execute(
                '''SELECT session_id, timestamp, out_time_seconds FROM relay_metrics
                   WHERE timestamp >= ? ORDER BY timestamp''',
                (progress_cutoff,),
            ).fetchall()
            encoder_progress = connection.execute(
                '''SELECT session_id, timestamp, out_time_seconds FROM encoder_metrics
                   WHERE timestamp >= ? ORDER BY timestamp''',
                (progress_cutoff,),
            ).fetchall()
            cpu_rows = connection.execute(
                '''SELECT timestamp, overlay_ffmpeg_cpu, thermal_pressure FROM cpu_metrics
                   WHERE timestamp >= ? ORDER BY timestamp''',
                (cutoff,),
            ).fetchall()
    except sqlite3.Error as e:
        return jsonify({'session_id': session_id, 'samples': [], 'incoming_bitrate_kbps': incoming_bitrate_kbps(),
                        'error': str(e)}), 503

    def sessions(progress_rows):
        # Each FFmpeg's out_time starts again from 0.
        by_session = {}
        for row_session, timestamp, out_time in progress_rows:
            by_session.setdefault(row_session, []).append((timestamp, out_time))
        return list(by_session.values())

    # CPU per video second from the relay while it's live (what YouTube
    # receives), otherwise from the overlay FFmpeg's own progress.
    cpu_samples = [
        {'timestamp': timestamp, 'cpu_per_video_second': value, 'cpu_per_video_second_source': source,
         'thermal_pressure': row[2]}
        for (timestamp, value, source), row in zip(
            cpu_per_video_second_by_source(
                [(row[0], row[1]) for row in cpu_rows],
                [('relay', sessions(relay_progress)), ('encoder', sessions(encoder_progress))],
                cpu_metrics_interval_seconds,
            ),
            cpu_rows,
        )
    ]
    # Each relay session's out_time starts again from 0.
    rate_by_row = {}
    for relay_session in {row[6] for row in rows}:
        session_rows = [row for row in rows if row[6] == relay_session]
        for row, rate in zip(session_rows, relay_rates([(row[0], row[1]) for row in session_rows],
                                                       relay_rate_window_seconds)):
            rate_by_row[id(row)] = rate
    rates = [rate_by_row[id(row)] for row in rows]

    samples = [
        {
            'timestamp': row[0],
            'out_time_seconds': row[1],
            'total_size_bytes': row[2],
            'speed': row[3],
            'relay_rate': rate,
            'ffmpeg_bitrate_kbps': row[4],
            'send_mbps': row[5],
            'session_id': row[6],
        }
        for row, rate in zip(rows, rates)
    ]
    if len(samples) > 301:
        step = (len(samples) - 1) / 300
        samples = [samples[round(index * step)] for index in range(301)]
    return jsonify({
        'session_id': session_id,
        'samples': samples,
        'cpu_samples': cpu_samples,
        'incoming_bitrate_kbps': incoming_bitrate_kbps(),
        'health_samples': [
            {'timestamp': timestamp, 'status': status, 'issues': json.loads(issues) if issues else []}
            for timestamp, status, issues in health_rows
        ],
        'cpu_per_video_second_thresholds': {
            'marginal': cpu_per_video_second_marginal,
            'bad': cpu_per_video_second_bad,
        },
    })

# Several open UIs each poll every 30 s; store at most one health sample
# in this many seconds.
youtube_health_min_interval_seconds = 20
youtube_health_recorded_at = 0.0
youtube_health_lock = threading.Lock()

def store_youtube_health(destination):
    global youtube_health_recorded_at
    with youtube_health_lock:
        now = time.time()
        if now - youtube_health_recorded_at < youtube_health_min_interval_seconds:
            return
        youtube_health_recorded_at = now
    health = (destination.get('stream_status') or {}).get('healthStatus') or {}
    status = health.get('status') or 'noData'
    # What YouTube says is wrong, as JSON: [{type, severity, reason,
    # description}]. NULL when it lists nothing, as it does when all is well.
    # It can list the same message more than once; only the first is kept.
    issues = {}
    for issue in health.get('configurationIssues') or []:
        issues.setdefault((issue.get('severity'), issue.get('description') or issue.get('reason')), issue)
    issues = json.dumps(list(issues.values())) if issues else None
    try:
        initialize_metrics_database()
        with sqlite3.connect(metrics_database_path, timeout=5) as connection:
            connection.execute(
                'INSERT INTO youtube_health (timestamp, broadcast_id, status, issues) VALUES (?, ?, ?, ?)',
                (now, destination.get('broadcast_id'), status, issues),
            )
    except sqlite3.Error as e:
        print(f"Could not store YouTube health: {e}", flush=True)

@app.route('/api/youtube/status', methods=['GET'])
def youtube_status():
    snapshot = youtube_status_snapshot()
    try:
        service = youtube_service()
        snapshot['authorized'] = True
        snapshot['channel_choices'] = youtube_channel_choices(service)
        if snapshot['active_destination']:
            snapshot['active_destination'].update(active_youtube_broadcast_runtime_status(service))
    except Exception as e:
        snapshot['authorized'] = False
        snapshot['authorization_error'] = str(e)
    # The UI's regular poll asks for its health to be recorded for the chart.
    if request.args.get('record_health') == '1' and snapshot.get('active_destination'):
        store_youtube_health(snapshot['active_destination'])
    return jsonify(snapshot)

@app.route('/api/youtube/oauth/start', methods=['GET'])
def youtube_oauth_start():
    client_config = google_client_config()
    if client_config is None:
        return jsonify({
            'error': f'Missing Google OAuth client configuration. Add google_oauth_client_secret.json to config/ or set google_oauth_client_id/google_oauth_client_secret in {config_filename}.'
        }), 400

    flow = Flow.from_client_config(client_config, scopes=google_oauth_scopes)
    flow.redirect_uri = google_redirect_uri()
    authorization_url, state_value = flow.authorization_url(
        access_type='offline',
        include_granted_scopes='true',
        prompt='consent',
    )
    session[google_oauth_state_key] = state_value
    return redirect(authorization_url)

@app.route('/api/youtube/oauth/callback', methods=['GET'])
def youtube_oauth_callback():
    client_config = google_client_config()
    if client_config is None:
        return 'Google OAuth client configuration is missing.', 400

    stored_state = session.get(google_oauth_state_key)
    if not stored_state:
        return 'OAuth state was not found. Please try Create New Stream again.', 400

    flow = Flow.from_client_config(client_config, scopes=google_oauth_scopes, state=stored_state)
    flow.redirect_uri = google_redirect_uri()
    try:
        flow.fetch_token(authorization_response=request.url)
    except Exception as e:
        return f'Google OAuth failed: {e}', 400

    save_google_credentials(flow.credentials)
    session.pop(google_oauth_state_key, None)
    return '''
<!DOCTYPE html>
<html lang="en">
<body>
<script>
if (window.opener) {
  window.opener.postMessage({ type: 'youtube-oauth-complete' }, window.location.origin);
}
window.close();
</script>
YouTube login complete. You can close this window.
</body>
</html>
'''

@app.route('/api/youtube/create-stream', methods=['POST'])
def youtube_create_stream():
    data = request.get_json(silent=True) or {}
    channel_id = data.get('channel_id')
    if not channel_id:
        return jsonify({'error': 'channel_id is required'}), 400

    left_team = (data.get('left_team') or '').strip() or None
    right_team = (data.get('right_team') or '').strip() or None

    try:
        created = create_youtube_broadcast_for_channel(
            channel_id,
            left_team=left_team,
            right_team=right_team,
        )
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except HttpError as e:
        return jsonify({'error': f'YouTube API error: {e}'}), 502
    except Exception as e:
        return jsonify({'error': str(e)}), 500

    return jsonify(created)

@app.route('/api/youtube/stop-stream', methods=['POST'])
def youtube_stop_stream():
    try:
        stopped = stop_active_youtube_broadcast()
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except HttpError as e:
        return jsonify({'error': f'YouTube API error: {e}'}), 502
    except Exception as e:
        return jsonify({'error': str(e)}), 500

    return jsonify(stopped)

upload_speed_test = UploadSpeedTest()

def speedtest_payload():
    payload = upload_speed_test.status()
    payload['relay_running'] = is_relay_ffmpeg_running()
    return payload

@app.route('/api/speedtest', methods=['GET'])
def speedtest_status():
    return jsonify(speedtest_payload())

@app.route('/api/speedtest/servers', methods=['GET'])
def speedtest_servers():
    # ?search=<city or provider>; without it, the nearest servers.
    search = (request.args.get('search') or '').strip() or None
    try:
        servers = upload_speed_test.servers(search=search)
    except Exception as e:
        return jsonify({'error': f'Could not get the speedtest.net server list: {e}'}), 502
    return jsonify({'servers': servers})

@app.route('/api/speedtest', methods=['POST'])
def speedtest_start():
    # {"server_id": "<id from /api/speedtest/servers>"}, or no server_id for
    # the automatic choice.
    data = request.get_json(silent=True) or {}
    server_id = str(data.get('server_id') or '').strip() or None
    try:
        upload_speed_test.start(server_id)
    except UnknownServer:
        return jsonify({'error': 'Unknown server: search for it again'}), 400
    except AlreadyRunning:
        return jsonify({'error': 'A speed test is already running'}), 409
    return jsonify(speedtest_payload()), 202

@app.route('/api/stream/output-settings', methods=['POST'])
def update_stream_output_settings():
    # {"resolution": "720p", "bitrate_kbps": 3000}; a null or 0 bitrate is
    # uncapped. Lasts until the app restarts; the config isn't changed.
    data = request.get_json(silent=True) or {}
    height = parse_youtube_height(data.get('resolution'))
    if height is None:
        return jsonify({'error': f"resolution must be one of {', '.join(youtube_resolutions)}"}), 400
    bitrate = data.get('bitrate_kbps')
    if bitrate in (None, '', 0):
        max_bitrate_kbps = None
    elif isinstance(bitrate, int) and not isinstance(bitrate, bool) and bitrate > 0:
        max_bitrate_kbps = bitrate
    else:
        return jsonify({'error': 'bitrate_kbps must be a whole number of kbps, or empty for no cap'}), 400
    restarted = set_youtube_output_settings(height, max_bitrate_kbps)
    return jsonify({'restarted': restarted, 'stream_quality': current_state_payload()['stream_quality']})

@app.route('/on_publish', methods=['GET', 'POST'])
def on_publish():
    raw_data = request.get_data(as_text=True)
    parsed_body = parse_qs(raw_data)
    print(f"on_publish method: {request.method}", flush=True)
    print(f"on_publish args: {request.args}", flush=True)
    print(f"on_publish form: {request.form}", flush=True)
    print(f"on_publish raw_data: {raw_data}", flush=True)
    stream = (
        request.form.get('name')
        or request.args.get('name')
        or request.form.get('stream')
        or request.args.get('stream')
        or parsed_body.get('name', [None])[0]
        or parsed_body.get('stream', [None])[0]
    )
    print(f"Extracted stream: {stream}", flush=True)
    print("Ignoring legacy on_publish callback; MediaMTX API monitor handles stream readiness", flush=True)
    return 'OK'

@app.route('/on_publish_done', methods=['GET', 'POST'])
def on_publish_done():
    raw_data = request.get_data(as_text=True)
    print(f"on_publish_done method: {request.method}", flush=True)
    print(f"on_publish_done args: {request.args}", flush=True)
    print(f"on_publish_done form: {request.form}", flush=True)
    print(f"on_publish_done raw_data: {raw_data}", flush=True)
    print("Ignoring legacy on_publish_done callback; MediaMTX API monitor handles stream readiness", flush=True)
    return 'OK'

@socketio.on('update_overlay')
def handle_update_overlay(data):
    updated_state = apply_overlay_update(data)
    emit('state_updated', updated_state, broadcast=True)

if __name__ == '__main__':
    ensure_session_data_dir()
    print(f"Data directory: {session_data_dir}", flush=True)
    load_runtime_youtube_destination()
    event_log.start(game_snapshot())
    write_overlay_text()
    check_auto_zoom_support()
    start_loading_auto_zoom_model()
    threading.Thread(target=monitor_stream, daemon=True).start()
    threading.Thread(target=monitor_cpu, daemon=True).start()
    threading.Thread(target=tick_game_clock, daemon=True).start()
    threading.Thread(target=monitor_input_audio, daemon=True).start()
    if scoresheet_source():
        threading.Thread(target=monitor_scoresheet, daemon=True).start()
    # Not 5000: macOS's AirPlay Receiver listens there.
    socketio.run(app, host='0.0.0.0', port=5001, allow_unsafe_werkzeug=True)
