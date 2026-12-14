# Wiring auto-zoom into the app

> **Status:** done. This was the plan; the code (`src/autozoom/live.py` and
> the auto-zoom functions in `src/app.py`) and AGENTS.md describe what was
> built. Differences from the plan: crop commands go to FFmpeg's `zmq` filter
> (stdin only takes about ten commands a second, too few for the exact crop),
> timed by when each analysis frame was read rather than by PTS; there's no
> `auto_zoom.enabled` (the per-phase settings decide) or `overlay_lead_sec`;
> run-time phases have no whistle/puck-drop controls yet, so play state is
> unknown there; and turning auto-zoom off eases out to the full frame at
> once rather than after the delay.

How to connect `src/autozoom/` (detector, auto-zoom logic, look-ahead
planner) to the live stream in `src/app.py`. This assumes the app runs
natively, without Docker (MediaMTX and FFmpeg on the host, started by
`src/launcher.py`). Function names and line references are from `app.py` as
of the `auto-zoom` branch after rebasing onto the Docker removal; line
numbers drift, so search for the function names.

## Diagrams (as built)

Orange boxes are neural networks; blue is a person. Everything else is
ordinary code.

### Training (offline, on the Mac)

```mermaid
flowchart TD
    subgraph Inputs
        RAW["Raw phone recordings<br/>(no overlay)"]
        STREAM["Stream recordings<br/>(with overlay, e.g. from YouTube)"]
        HAI_DATA["HockeyAI broadcast frames"]
    end

    STREAM --> TIMELINE["timeline.py<br/>Read clock + phase from the overlay<br/>(Tesseract OCR)"]
    RAW --> ALIGN["align.py<br/>Map stream time to raw time<br/>(motion-energy cross-correlation)"]
    STREAM --> ALIGN

    TIMELINE --> FRAMES["frames.py<br/>Pick frames from game periods<br/>~40% stoppages / faceoffs, rest play"]
    ALIGN --> FRAMES
    RAW --> FRAMES

    FRAMES --> PRELABEL["prelabel.py<br/>Draft boxes: player / goalie / referee"]
    TEACHER["HockeyAI teacher<br/>YOLOv8m"]:::nn --> PRELABEL
    PRELABEL --> SORT["Rules sort each box:<br/>kept / uncertain / dropped<br/>+ doubt score per frame"]

    SORT -->|most doubtful frames| REVIEW["review.py export"]
    REVIEW --> LS["Label Studio<br/>(a person corrects the boxes)"]:::human
    LS --> IMPORT["review.py import<br/>corrected labels"]

    SORT -->|draft labels| DATASET
    IMPORT --> DATASET["dataset.py<br/>Build YOLO dataset<br/>uncertain boxes greyed out<br/>train = your games x2 + broadcast<br/>val = test game"]
    HAI_DATA --> DATASET

    DATASET --> TRAIN["train.py<br/>Fine-tune small YOLO<br/>(COCO-pretrained, Ultralytics, MPS GPU, imgsz 960)"]:::nn
    TRAIN --> ONNX["Export ONNX 960x544"]
    ONNX --> RELEASE["GitHub Release detector-vN<br/>pinned by SHA-256 in model.py"]

    RELEASE -.-> CHECK["Offline checks:<br/>render.py / clips.py / demo.py<br/>(same Detector + AutoZoom + look-ahead)"]
    CHECK -.->|feedback| LS

    classDef nn fill:#f6c177,stroke:#b4637a,color:#000
    classDef human fill:#9ccfd8,stroke:#286983,color:#000
```

### During a game (live, in the app)

```mermaid
flowchart TD
    PHONE["Phone (PRISM)"] -->|RTMP| MTX["MediaMTX"]
    MTX --> TAP["Tap FFmpeg<br/>-c copy to MPEG-TS"]
    TAP --> DELAY["DelayLine<br/>holds the stream for delay_sec (default 5 s)"]

    DELAY -->|now| DEC["Analysis FFmpeg<br/>960x540, 10 fps, BGR"]
    DELAY -->|"delay_sec later, via TCP"| OVERLAY

    RELEASE["Pinned ONNX model<br/>(downloaded once by model.py)"] --> DET
    DEC --> DET["Detector<br/>ONNX Runtime: CoreML / CUDA / DirectML / CPU<br/>every 2nd frame, ~15 ms"]:::nn
    DEC -->|every frame| AZ

    APP["App state<br/>phase, clock running, checkbox"] --> AZ
    DET -->|"player / goalie / referee boxes"| AZ["AutoZoom (zoom.py)<br/>track players, weight moving & grouped<br/>modes: play / whistle / faceoff / locked / drop<br/>detect phone panning"]

    AZ --> LA["LookAhead (lookahead.py)<br/>plan smooth moves using the<br/>next (delay - 0.5 s) of footage"]
    LA --> SENDER["CropSender<br/>interpolates, ~30 commands/s"]
    SENDER -->|ZeroMQ| OVERLAY

    subgraph OVERLAY ["Overlay FFmpeg"]
        direction TB
        ZMQ["zmq filter"] --> CROP["crop@zoom, scale, crop@fine<br/>(exact sub-pixel crop, back to camera resolution)"]
        CROP --> TEXT["Overlay text<br/>(score, clock, penalties, captions)"]
    end

    INSTREAM["in_stream() scheduler<br/>delays overlay, volume, audio changes<br/>by the same delay_sec"] --> TEXT
    APP --> INSTREAM

    TEXT --> PROGRAM["Program feed"] --> RELAY["Relay FFmpeg"] --> YT["YouTube"]
    TEXT --> PREVIEW["Preview (HLS / WebRTC)"]

    SAFE["Safeguards<br/>detection > 150 ms for 10 s<br/>analysis lag > 1 s<br/>memory > 75%"] -.->|switch auto-zoom off| APP
    DET -.-> SAFE
    LA -.-> SAFE

    classDef nn fill:#f6c177,stroke:#b4637a,color:#000
```

## What it should do

- **Delay:** the outgoing stream (YouTube and the preview) is delayed by a
  fixed few seconds, 5 by default (`auto_zoom.delay_sec`). The auto-zoom
  runs on the undelayed picture, so it knows what happens next when it frames
  each moment.
- **Same picture everywhere:** the preview shows exactly what goes to
  YouTube (same zoom, same overlay, same delay), but at the camera's
  resolution, not the YouTube output resolution.
- **Overlay stays put:** the overlay (scores, clock, penalties, captions,
  messages) is drawn after the crop, so it never zooms. The overlay and audio
  changes (mute, celebrate) are delayed with the video, so they stay in sync
  with it.
- **When it's active:** only in game periods (Periods 1–3 and OT by
  default). It's never on in Warmup, and Shootout is manual. It goes back to
  the full frame when the phone pans.
- **Fallbacks:** if the model is missing, or the laptop can't keep up
  (overheating), auto-zoom turns itself off and the stream
  carries on at full frame. The stream must never stop because of auto-zoom.

## Current pipeline (for reference)

```
phone --RTMP--> MediaMTX --> overlay FFmpeg (run_ffmpeg) --+--> program feed (RTMP/AAC, scaled) --> relay FFmpeg --> YouTube
                                                           +--> WebRTC preview (RTSP/Opus, full resolution)
```

- `run_ffmpeg()` (~line 1919) builds the graph:
  `overlay_video_filters('0:v', 'v_composited', ...)`, then
  `[v_composited]split=2[v_program_full][v_webrtc]`, then
  `program_scale_filter(...)` on the program branch only.
- Live changes go over FFmpeg's stdin with `send_ffmpeg_stdin_command()`
  (~line 1130): the `c` keystroke, then `target time command arg`. This
  covers volume (mute), penalty-box `x`, message options and celebrate `y`.
- Overlay text is written to `/tmp/overlay-*.txt` by `write_overlay_text()`
  and picked up by `drawtext ... reload=1`.
- `monitor_stream()` starts and stops the overlay FFmpeg as the incoming
  stream comes and goes. `tick_game_clock()` runs the clock.
  `state['clock_running']`, `state['clock_mode']` (`stop_time` or
  `run_time`) and `state['phase']` hold the game state.

## Target pipeline

```
phone --RTMP--> MediaMTX --> tap (FFmpeg, -c copy, MPEG-TS) --> Python delay line --+-- (live) --> analysis decoder --> auto-zoom thread
                                                                                    |                                         |
                                                                                    |                          crop commands, tagged with
                                                                                    |                          the frame timestamp they're for
                                                                                    |                                         v
                                                                                    +-- (N s later) --> overlay FFmpeg: crop@autozoom -> scale back to camera resolution
                                                                                                        -> overlay drawtexts -> split -> program (scaled) / WebRTC (full)
```

- **One copy of the stream, two readers.** The tap passes the phone's
  stream through, compressed. The delay line hands it to the analysis decoder
  straight away, and to the overlay FFmpeg N seconds later. Buffering
  compressed video is cheap: 5 s at 6 Mb/s is about 4 MB.
- **Identical timestamps.** Both readers see the same packets, so a frame's
  timestamp (PTS) is the same in both. The auto-zoom tags each crop command
  with the PTS of the frame it's for, and FFmpeg holds the command until that
  frame arrives.
- **Only one decode is new.** The analysis decoder works at 960×540 and
  10 fps, and the Mac's video hardware can do the decoding.

## Work, in order

Each milestone works and can be checked on its own. With
`auto_zoom.enabled: false`, the app should behave exactly as it does today.

### 1. Crop stage, driven by hand

1. In `run_ffmpeg()`, put `crop@autozoom=w=iw:h=ih:x=0:y=0,scale=W:H:flags=lanczos,setsar=1`
   in front of the overlay chain, where `W×H` is
   `incoming_video_resolution`. Do it with a new label rather than inside
   `overlay_video_filters()`: the "Show video" off preview
   (`render_overlay_preview_jpeg()`) shares that function and must not crop.
   The scale back to the camera's resolution keeps `overlay_layout()`, the
   Pillow penalty-box measurements and the preview resolution exactly as they
   are now.
2. Add a helper that turns a box `(cx, cy, w)` (frame fractions, as returned
   by the auto-zoom) into crop commands, clamped inside the frame, and send
   them over stdin. Update every frame (the planner's 10 steps a second,
   interpolated), not only when the plan changes: the commands are tiny, and
   this costs next to no CPU. Whole-pixel crops (as `_pixels()` in
   `training/render.py`) step visibly when the box drifts slowly, so crop
   exactly, as `write_commands()` in `training/demo.py` does: a whole-pixel
   `crop` just around the box, `scale` up so the box is the output size, then
   a second `crop` at the box's exact position (`exact=1`, so odd offsets
   are kept). It scales with `bicubic` in the camera's yuv420p: `lanczos` in
   yuv444p cost about three times the CPU, too much for a fanless laptop over
   a whole period, and the colour being up to a pixel off can't be seen.
3. Add a temporary debug route (for example `POST /api/autozoom/crop`) to set
   a box by hand.

Check:
- The crop moves.
- The overlay doesn't change size or position.
- The WebRTC preview is at the camera's resolution.
- The program feed is still scaled to the YouTube limit.

### 2. Delay line, and delayed overlay and audio changes

1. **The tap.** Start a "tap" FFmpeg: read the incoming RTMP stream with
   `-c copy` and write MPEG-TS to stdout.
2. **The delay line.** A Python thread reads the tap's output in chunks,
   stamps each chunk with its arrival time (`time.monotonic()`), and:
   - passes it to the analysis decoder at once (milestone 3);
   - after `delay_sec`, writes it to the overlay FFmpeg.
3. **Feeding the overlay FFmpeg.** Its stdin is already used for commands,
   so it can't read the video from stdin. Use a localhost socket instead,
   which also works on Windows (a named FIFO wouldn't): the overlay FFmpeg
   reads `-i tcp://127.0.0.1:<port>?listen=1`, and the delay line connects
   and writes. `monitor_stream()` then starts and stops the tap, delay line
   and overlay FFmpeg together.
4. **Delay the overlay and audio changes by the same amount.** These are
   all the side effects that currently act at once:
   - `write_overlay_text()`;
   - everything sent through `send_ffmpeg_stdin_command()`: volume/mute,
     penalty-box `x`, message options, celebrate `y`;
   - celebrate audio (`play_celebrate_audio()`, which seeks and raises the
     volume);
   - the Mute on Stop delay (`mute_on_stop_delay_sec`). Its delay adds to the
     stream delay.

   Prefer one scheduler (a heap of `(due_time, action)` with a worker
   thread) over sleeps scattered through the code. The UI and
   `current_state_payload()` still update immediately; only what goes into
   the stream is delayed.
5. **Optional: allow for operator reaction time.**
   `auto_zoom.overlay_lead_sec`, default 0, delays the overlay slightly less
   than the video. Clock starts and goal captions would then land on the
   actual puck drop or goal rather than a moment after.
6. **Keep the delay when auto-zoom is turned off.** Changing the delay in
   the middle of a stream makes a gap or a jump, so only restart with a new
   delay when the stream (re)starts.

Check, with `ops sample-stream <file>` and the delay at 3 s:
- The preview and YouTube are 3 s behind.
- Audio and video are in sync.
- A score change, clock start, mute and goal celebration each appear in the
  stream 3 s after the button press, in sync with the picture.

### 3. Analysis decoder and auto-zoom thread

1. **The analysis decoder** is an FFmpeg reading the delay line's live
   output from stdin and writing raw BGR frames at 960×540 and 10 fps to
   stdout. Each frame also needs its PTS. Options:
   - Use `-vf fps=10` with `-copyts`, and compute each PTS as the stream's
     start PTS plus `k/10`. Simple; check it against the overlay FFmpeg's
     timestamps.
   - Have the decoder print `showinfo` or `-progress` lines to stderr, and
     match them to frames.
2. **The auto-zoom thread** does this for each frame:
   ```python
   dets = detector(frame) if play_phase and i % 2 == 0 else None   # 5 detections/s
   box, mode = zoomer.step(t, detections=dets, play_phase=play_phase,
                           clock_running=play_running, bgr=frame)
   for t_out, mode_out, box_out in planner.push(t, mode, zoomer.raw, zoomer.level):
       send_crop(box_out, at_pts=t_out)
   ```
   - `zoomer = AutoZoom(fps=10)`.
   - `planner = LookAhead(delay_sec, fps=10, max_zoom=Settings.max_zoom)`.
   - `detector = Detector()`, which picks CoreML, CUDA, DirectML or the CPU
     by itself (`AUTOZOOM_PROVIDERS=cpu` forces the CPU).
   - `t` is the frame's stream time in seconds.

   `training/render.py` (`analyse()` and `plan_lookahead()`) is the working
   offline version of this loop. Copy its structure.
3. **Crop commands tagged with the time they're for.** Use
   `crop@autozoom <time> w …`, with the time as the stream time of the frame
   it's for, instead of `-1` ("now"). FFmpeg queues a command with a time
   until a frame at or after that time reaches the filter. Check early that:
   - the timestamps survive the tap and delay line unchanged;
   - commands sent about 3 s before their time are held, not applied at once.

   If they can't be lined up, fall back to sending each box at arrival time
   plus `delay_sec`. That's tens of milliseconds out, which the smoothing
   mostly hides.
4. **Send only changes.** `write_commands()` in `render.py` skips repeats.
   Send at most 10 commands a second, and only when the pixel box changes.
5. **Restarts.** Reset `AutoZoom` and `LookAhead` whenever the overlay
   FFmpeg restarts: a new stream path, new output settings, or the stream
   dropping out.

Check: stream a recording that has an offline render
(`src/autozoom/training/data/work/renders/<game>.mp4`). The live framing should match
the render, allowing for the start time.

### 4. Game state: phases, and play stopped or running

1. **Phases.** Add a per-phase setting, `auto_zoom: true|false`, in the
   `phases` config. It's on by default for Period 1, 2, 3 and OT, and off for
   Warmup, intermissions and Shootout. Pass
   `play_phase = auto_zoom_enabled and phase_configuration(state['phase']).get('auto_zoom')`.
2. **Play stopped or running.** The auto-zoom uses this for the whistle
   zoom-out, faceoff framing and puck-drop hold. See `src/autozoom/TODO.md`.
   - In stop-time mode, the operator stopping and starting the clock really
     means the whistle and the puck drop. So `play_running = state['clock_running']`.
     When period time runs out, the clock also stops; treat that as a
     whistle.
   - In run-time mode, the clock keeps running through stoppages, so it says
     nothing about play. Add explicit "whistle" and "puck drop" controls,
     with keyboard shortcuts like the existing ones, that set
     `state['play_running']` without touching the clock. Until there are
     such controls, pass `clock_running=None`: the auto-zoom then just
     follows play, with no faceoff behaviour.
   - Timestamp each change with the current analysis frame's stream time
     when it happens. The analysis runs on the live picture, so the press
     lines up with what the operator saw.
3. The training timeline reads play state from the YouTube clock. Use only
   stop-time games for training (`TODO.md`).

### 5. Safeguards, the model file, and the UI

1. **Overheat safeguard.** Watch the detection time per frame, and how far
   analysis lags behind the live stream. Turn auto-zoom off when either
   holds:
   - detection takes over about 150 ms per frame for 10 s;
   - analysis falls more than 1 s behind.

   There's no memory check: turning auto-zoom off wouldn't free much, since
   the model stays loaded and the delay line and decoder keep running.

   On turning off, ease out to the full frame through the planner, rather
   than cutting, and tell the UI. Don't turn back on by itself; the operator
   turns it on again.
2. **The model file isn't in git.** `src/autozoom/model.py` pins a GitHub
   Release (`detector-v2`) and its SHA-256; `ensure_model()` downloads it into
   the gitignored `src/autozoom/models/` if it isn't there. Call it at app
   startup in a background thread, so the first game doesn't wait on it. If
   the download fails (no internet at the rink), auto-zoom is unavailable,
   and the UI says so.
3. **UI** (`index.html`, `app.js`):
   - an auto-zoom on/off toggle with a keyboard shortcut;
   - the current mode (following play, faceoff, full frame, off);
   - the reason, when it has turned itself off (model missing, too slow);
   - the hardware in use (CoreML, CPU, …) and the detection time, so you can
     tell how hard the laptop is working.

   Add these to `current_state_payload()`.
4. **Config** (`config/default_config.yml`):
   ```yaml
   auto_zoom:
     enabled: true
     delay_sec: 5          # stream delay = look-ahead; change takes effect on the next stream start
     overlay_lead_sec: 0   # show overlay changes this much sooner than the video delay
     providers: auto       # or cpu
   ```
   plus `auto_zoom: true` on the game-period phases.

### 6. Dependencies and docs

- **App dependencies:** add `onnxruntime`, `numpy` and
  `opencv-python-headless` (`src/autozoom/requirements.txt`) to
  `requirements.txt`. `ops up` already installs them into `.venv` for the
  tests.
- **Training stays separate:** its venv (`.venv-autozoom`, with Ultralytics
  and PyTorch) is never loaded by the app.
- **FFmpeg on the host:** already handled by the Docker removal:
  `launcher.py` finds Homebrew's keg-only `ffmpeg-full` and checks for
  `drawtext`. The crop filter is in every build.
- **Docs:** update `AGENTS.md` (architecture: tap, delay line, auto-zoom
  thread, delayed side effects) and the README (the feature, the delay, the
  config, getting the model).

## Things to decide

- **Model distribution:** a GitHub Release download on first use, or
  copying it in by hand. This matters more once a larger model (the m size,
  about 82 MB) replaces the current 9.4 MB one.
- **Run-time mode:** explicit whistle and puck-drop controls, or no faceoff
  behaviour in run-time games.
- **Overlay lead:** whether to use `overlay_lead_sec` to allow for reaction
  time, and its default.
- **Delay length:** 3 s is the tested value. 5 s helped a little more with
  pans in the offline tests.

## Not part of this work

- Retraining the detector (label corrections in Label Studio, the larger
  model). The app loads the version pinned in `model.py`.
- Audio-file playback into the stream (the planned feature). It belongs in
  the same delayed-actions scheduler when it comes.
