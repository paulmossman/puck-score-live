# Design: how PuckScoreLive runs

How the app and MediaMTX are started, where they find things, and what to keep in mind for Windows. For the commands, see [QuickStart.md](QuickStart.md).

## Processes

Two programs run in the background on the laptop, started by `src/launcher.py`:

- **MediaMTX** (`mediamtx mediamtx.yml`): receives the phone's RTMP stream and serves the program feed, the HLS preview and the WebRTC preview.
- **The app** (`src/app.py`): the Flask control interface. It starts its own FFmpeg processes: the overlay, the relay to YouTube, and short-lived ones such as the incoming-audio check and the overlay preview image.

The app reaches MediaMTX at `localhost` (`mediamtx_host` in `app.py`): its API on port 9997, RTMP on 1935, and RTSP on 8554.

Docker was removed because the laptop is always at the rink, so running the app remotely is no longer a goal. Running natively avoids Docker's networking layer between the phone, MediaMTX and the browser.

## The launcher

`ops.yml` is the control point, but each action is one line calling `src/launcher.py`. Its logic is in Python, not shell scripts, so it works the same on macOS, Linux and Windows. Keep OS-specific logic out of `ops.yml`.

- **start**:
  - Refuses to start if either program is already running.
  - Finds `mediamtx`, and an `ffmpeg` with the `drawtext` filter, trying Homebrew's `ffmpeg-full` first. It says so clearly if there isn't one, instead of the overlay failing later.
  - Sets the environment for both programs:
    - `MTX_WEBRTCADDITIONALHOSTS`: the IPv4 addresses of the network interfaces that are up, except loopback, found with `psutil`. MediaMTX offers them to WebRTC clients, so a browser on another device can play the preview. The app shows them on the page too.
    - `PATH`: the FFmpeg it found goes first.
    - `APP_CONFIG_FILE`: when a config file is given.
    - `APP_SESSION_DATA_DIR`: this run's data directory, `data/<YYYY-MM-DD>-<config file name>/`, which it also prints. Without it (`python src/app.py`), the app works out the same name itself.
    - `PYTHONUNBUFFERED`: so the app's log is written as it happens.
  - Starts both detached from the terminal: a new session on POSIX, a detached process group on Windows. Closing the terminal, or pressing Ctrl-C in it, doesn't stop them.
  - Checks after 2 seconds that both are still running, which catches immediate failures such as a port already in use. If one isn't, it shows the end of that one's log and stops the other.
- **PID files**: `data/app.pid` and `data/mediamtx.pid` are JSON with the PID and the process's start time, so a PID that another program has reused isn't mistaken for ours. The app's also records its config file, which `restart` reuses when it isn't given one. Without a usable PID file, the launcher looks for the process by its command line, so `start` still refuses to start a second copy, and `stop` and `status` still work. `restart` then doesn't know the config file, and uses the default unless it's given one.
- **Logs**: `app.log` and `mediamtx.log` in the run's data directory, `data/<YYYY-MM-DD>-<config file name>/`, beside everything else the run writes. Each start appends to them, after a `=== Started <time> ===` line, so restarting with the same config on the same day adds to the same logs. Each PID file records its log's path, which `ops logs` follows; when nothing is running, it follows the most recently changed logs.
- **stop**: terminates each process and its descendants (the app's FFmpeg processes don't stop with it), app first. After 10 seconds it kills whatever is left.

`MTX_WEBRTCLOCALTCPADDRESS` isn't set: `mediamtx.yml` sets `webrtcLocalTCPAddress: :8189`. `mediamtx.yml` also turns off MediaMTX's MoQ server, which would otherwise write a certificate (`auto.crt`, `auto.key`) into the repository.

## Stream metrics

The run's data directory has `stream-metrics.sqlite3`, for finding out after a game why the stream struggled:

- **`relay_metrics`**: the relay to YouTube, from its FFmpeg's progress, every second. `speed` is FFmpeg's, the average since that relay started, so a sudden drop shows only as a slow slide. The rate in a given minute is the change in `out_time_seconds` divided by the change in `timestamp`.
- **`cpu_metrics`**: every 10 seconds (`src/cpu_metrics.py`). CPU use of the app, the overlay FFmpeg, the relay FFmpeg, and auto-zoom's tap and decoder, as % of one core (as in `top`), plus the 1-minute load average, the whole machine's CPU %, the three busiest other processes, the phase, and auto-zoom's state, mode and detection time. A process's first reading is empty: its CPU use is measured between readings.

Per minute, for example:

```sh
sqlite3 -header -column data/<run>/stream-metrics.sqlite3 "
  SELECT strftime('%H:%M', timestamp, 'unixepoch', 'localtime') AS minute,
         round(avg(load_1m), 1) AS load, round(avg(overlay_ffmpeg_cpu)) AS overlay,
         round(avg(app_cpu)) AS app, max(auto_zoom_active) AS zoom, max(phase) AS phase
  FROM cpu_metrics GROUP BY minute"
```

## Paths

- `app.py` finds `config/` and `data/` relative to itself (`repo_dir`), so it runs from any checkout.
- Config is `config/$APP_CONFIG_FILE` (default `config.yml`), falling back to `config/default_config.yml`.
- The overlay's text files (`overlay-*.txt`) and the celebrate audio buffer are in `/tmp`.
- `docs/bitrate-table.md` is read at startup for the output settings dialog.
- Fonts: DejaVu Sans (Bold), looked up in `~/Library/Fonts`, `/Library/Fonts` (macOS, from the `font-dejavu` cask), then `/usr/share/fonts/truetype/dejavu` and `/usr/share/fonts/TTF` (Linux).

## Ports

| Port | What |
|---|---|
| 5001 | The app (control interface). Not 5000, which macOS's AirPlay Receiver uses. Google OAuth's redirect URI (`http://localhost:5001/api/youtube/oauth/callback`) depends on it. |
| 1935 | MediaMTX RTMP: the phone publishes here. |
| 8554 | MediaMTX RTSP: the WebRTC preview feed. |
| 8888 | MediaMTX HLS preview. |
| 8889 | MediaMTX WebRTC preview page. |
| 8189 (UDP and TCP) | WebRTC media. Must be reachable from the browser's device. |
| 9997 | MediaMTX API, polled by the app. |

## Python

The runtime is the host's Python: Homebrew's, 3.14 at the time of writing, in `.venv`. The Docker image pinned 3.9, which no longer applies. `requirements.txt` pins versions that have wheels for it (for example Pillow 12.3.0).

`app.py` imports its siblings directly (`from penalties import ...`), because `src/` is its script directory. Tests import `from src.penalties import ...` and run from the repository root.

## Windows (not done yet)

crops (`ops`) has no Windows build: its releases are macOS and Linux binaries, and actions run through `sh`. On Windows the plan is:

- An `ops.ps1` in the repository that sends each action to `src/launcher.py` (already cross-platform), and an `up` that installs FFmpeg (a full build with `drawtext`, e.g. gyan.dev's) and MediaMTX with Chocolatey, then creates `.venv` and installs `requirements.txt`.
- In `app.py`:
  - **Fonts**: bundle the DejaVu fonts in the repository. Windows doesn't have them.
  - **Temp files**: move the `/tmp` files to `tempfile.gettempdir()` or under `data/`.
  - **Paths in the filter graph**: escape them. In `fontfile=`, `textfile=` and the celebrate audio file, `C:\...` breaks it, because `:` and `\` are special there. Paths relative to the repository, with forward slashes, avoid most of this.
  - **Overlay file writes**: `write_text_file()` uses `os.replace`, which can fail on Windows while FFmpeg has the file open, so it needs a short retry.
- WSL isn't a good substitute: FFmpeg and MediaMTX would run inside WSL2's NAT, needing port forwarding for RTMP and WebRTC's UDP, the same problems Docker had.
