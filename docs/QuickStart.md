# Quick start (development)

How to set up, run and test PuckScoreLive from a checkout. For using the app at a game (PRISM, YouTube, the config file), see the [README](../README.md).

Everything runs natively on the laptop: no Docker.

## Set up

```sh
ops up
```

This installs, with Homebrew:

- `mediamtx`
- `ffmpeg-full`: Homebrew's plain `ffmpeg` has no `drawtext` filter, which the overlay needs. `ffmpeg-full` is keg-only (not on `PATH`); the launcher finds it.
- the `font-dejavu` cask: the overlay's font.

It then creates `.venv` and installs `requirements.txt` into it. Run it again after `requirements.txt` changes.

## Run

| Command | What it does |
|---|---|
| `ops start [config-file]` | Starts MediaMTX and the app in the background. `config-file` is a file in `config/`, instead of `config.yml`. |
| `ops stop` | Stops the app (and its FFmpeg processes) and MediaMTX. |
| `ops restart [config-file]` | Stop, then start. Without `config-file`, uses the last start's. |
| `ops status` | Whether each is running. |
| `ops logs` | Follows `app.log` and `mediamtx.log` in the current run's data directory (`data/<YYYY-MM-DD>-<config file name>/`), or the latest run's when nothing is running. Ctrl-C stops following, not the app. |
| `ops ips` | The laptop's IPv4 addresses; `(default)` marks the one used for the internet. |
| `ops sample-stream <video>` | Loops an H.264 video file in as the phone's stream, for testing without a phone. |

The control interface is at http://localhost:5001.

Each of these runs `src/launcher.py`, so without `ops` the same commands are:

```sh
.venv/bin/python3 src/launcher.py start [config-file]
```

(On Windows, `.venv\Scripts\python.exe src\launcher.py start`.)

To run just the app in the terminal, with MediaMTX already running:

```sh
PATH="$(brew --prefix ffmpeg-full)/bin:$PATH" .venv/bin/python3 src/app.py
```

## Test

```sh
ops test
```

Or one test:

```sh
.venv/bin/python3 -m unittest tests.test_penalties.PenaltyStateMachineTests.test_one_penalty_each_side_is_four_on_four
```

Run tests from the repository root: they import `src.<module>`.
