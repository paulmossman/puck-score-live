# Auto-zoom

Follows the play by cropping and zooming the incoming picture while the phone
is held still (typically on an end zone), and returns to the full frame when
the phone pans.

## Runtime (what the live feature uses)

- `detector.py`: finds players, goalies and referees with the ONNX model,
  using ONNX Runtime. Hardware acceleration
  is picked automatically (CoreML on macOS, CUDA, DirectML on Windows), with
  the CPU as the fallback; `AUTOZOOM_PROVIDERS=cpu` forces the CPU.
- `zoom.py`: the auto-zoom logic: what to frame. Given a small frame (for
  pan detection and finding the end boards), the detections, whether it's a
  game period, and whether the game clock is running, it picks a mode and the
  framing it wants. It follows the play while the clock runs (pinning the
  edge at the end boards when the play is in a corner), zooms out at the
  whistle, and finds the faceoff framing as the faceoff gets ready (centred
  on the official).
- `lookahead.py`: when and how smoothly. The stream is delayed by a few
  seconds, and the auto-zoom runs on the undelayed picture, so the framing of
  each moment is planned knowing what happens next: no lag behind the play,
  an easy zoom-out before the phone pans, a zoom-in on the faceoff only in
  the last few seconds before the clock starts (never in a stoppage that
  doesn't end in a puck drop), and the faceoff framing held until
  the puck drops. Without a delay, `zoom.py` smooths on its own.

- `model.py`: which model version is used. It's pinned (`MODEL_TAG`, now
  `detector-v2`) to a GitHub Release of this repo, and downloaded into
  `models/<tag>.onnx` the first time it's needed, checked against the pinned
  SHA-256. `models/` is gitignored, so no version of the model is committed.

A new model (trained below) is tried with `--model` on `render` or `clips`.
To ship it, publish it as the next `detector-v<N>` Release (asset
`autozoom-detector.onnx`) and update `MODEL_TAG` and `MODEL_SHA256`.

- `live.py`: running it in the app (`src/app.py`): the delay line, the
  analysis loop (`AnalysisRunner`), the crop commands sent to FFmpeg's `zmq`
  filter (`CropSender`), the safeguards that turn it off, and the scheduler
  that delays overlay changes to match the stream. The crop comes before the
  overlay is drawn, so the scoreboard doesn't zoom. Setup and config: the
  `auto_zoom` entry in the main README.

Dependencies: the app's `requirements.txt` (numpy, opencv-python-headless,
onnxruntime, pyzmq).

## Training (offline)

`training/` builds the detector from your own recordings. It needs its own
environment, with Ultralytics (AGPL-3.0) and PyTorch:

    python3 -m venv .venv-autozoom
    .venv-autozoom/bin/python -m pip install -r src/autozoom/training/requirements.txt

and Tesseract (`brew install tesseract`) for reading the overlay clock.

Data goes in `src/autozoom/training/data/` (or `--data DIR`): `raw/<game>.MOV`
(the phone's own recording) and `youtube/<game>.mp4` (the same game's stream,
with the overlay), with matching names. Everything generated goes in
`data/work/`. Only the folders are in git; their contents are ignored, because
they show people (players are often minors, and spectators). Don't share them.

    M=".venv-autozoom/bin/python -m src.autozoom.training"
    $M timeline          # clock running/stopped and phase, from the overlay
    $M align             # stream time -> raw time
    $M frames            # pick training frames from game periods
    $M prelabel          # draft labels with the HockeyAI model, flag doubts
    $M dataset           # build the YOLO dataset
    $M train             # train and export work/models/autozoom-detector.onnx
    $M render 11-15      # render a debug video with the auto-zoom and detector
    $M clips             # re-render the feedback clips: before vs after

The training and test games are set at the top of `training/__main__.py`.

### Feedback clips

`work/clips.csv` lists moments from feedback on the full-game renders (game,
start, end, what), in the renders' video time. `clips` re-renders each with
the current auto-zoom (`--lookahead 5` by default) and writes
`work/renders/clips/<n>-<game>-<tag>.mp4`, with the full render's picture on
the left and the new one on the right. Add new feedback moments to the list,
so every change is checked against all of them.

### Demo video

`demo` shows a recording with auto-zoom: the raw video on top and the
auto-zoomed video below, with play stops and starts from a text file. See
[training/DEMO.md](training/DEMO.md).

### Correcting labels

Step by step, with Label Studio: [LABELLING.md](LABELLING.md).

`prelabel` writes draft labels to `work/labels/draft/` and lists the frames it
was least sure about in `work/labels/review.csv`. Corrected labels go in
`work/labels/corrected/<frame>.json` (same format); `dataset` prefers them.
Then re-run `dataset`, `train` and `render`.

### Pretrained model and data

The draft labels and part of the training data come from HockeyAI
(huggingface.co/SimulaMet-HOST/HockeyAI, MIT licence): a YOLOv8m model and
about 2,100 labelled frames from Swedish Hockey League broadcasts.
