# Auto-zoom demo video

`demo.py` shows what auto-zoom does to a recording: the raw video on top and
the auto-zoomed video below it, in one video file you can play anywhere. It
runs the same detector, auto-zoom logic and look-ahead as the live feature
would, with play stops and starts taken from a small text file, as the
operator would signal them in the app.

## What you need

- A recording from the phone, without the overlay (any resolution).
- An events file listing when play starts and stops (below).
- The repo set up with `ops up`. Its `.venv` has everything the demo needs;
  the training venv (`.venv-autozoom`) works too.
- `ffmpeg` on the PATH. Any build will do: the demo doesn't draw text with
  FFmpeg.
- Internet access the first time, if the pinned model isn't downloaded yet
  (see `src/autozoom/model.py`).

## The events file

One event per line, `m:ss: Play starts` or `m:ss: Play stops` (`h:mm:ss`
also works), with times from the start of the video:

```
# short-play-11-15-1080p-music.mov

0:00: Video starts with play stopped
0:10: Play starts
0:47: Play stops
1:20: Play starts
2:28: Play stops
3:03: Play starts
3:40: Video ends
```

Lines that aren't a "Play starts" or "Play stops" event are ignored, so notes
like the first and last lines above are fine. Play is stopped until the first
"Play starts". The whole video counts as a game period, so auto-zoom is on
throughout.

"Play stops" is the whistle: it zooms out. "Play starts" is the puck drop. It
doesn't need to be exact: as in the live app, the zoom-in on a faceoff comes
from what the players and officials are doing, not from the event.

## Run it

From the repo root:

```
.venv/bin/python -m src.autozoom.training demo <video> <events file>
```

For example:

```
.venv/bin/python -m src.autozoom.training demo short-play-11-15-1080p-music.mov short-play-11-15-1080p-music.mov.md
```

It takes about a third of the video's length on an M2 Mac (70 s for a 3:40
video). It prints the events it read, and how much time was spent in each
auto-zoom mode.

Options:

| Option | Default | |
|---|---|---|
| `--model FILE.onnx` | the pinned release | try another model, such as a newly trained one (`src/autozoom/training/data/work/models/autozoom-detector.onnx`) |
| `--lookahead SECONDS` | 3 | the stream delay that lets auto-zoom plan ahead; `0` shows it without look-ahead |
| `--smoothing MODE` | `steady` | how smoothly the framing follows. `steady`: each edge held at its widest for a moment (a player missed by one detection doesn't shrink the framing), and the zoom eased more slowly than the position. `responsive`: the earlier smoothing, which follows changes sooner but "breathes" (zooms in and out) more |
| `--replan` | | reuse the saved analysis (`<video name>-<faceoff zoom>.steps.json`) and only re-run the smoothing and the render: about 1 minute instead of 2, for trying `--smoothing` or `--lookahead` |
| `--faceoff-zoom MODE` | `confident` | how a stoppage zooms in. `confident`: stay zoomed out until the faceoff is clearly about to happen (the official crouches, or at least four players are gathered at the official and standing still for 2 s, at least 8 s after the whistle). `gradual`: the earlier behaviour, zooming in step by step as the players gather |

## The result

`src/autozoom/training/data/work/renders/demo/<video name>-<faceoff zoom>-<smoothing>.mp4`
(for example `short-play-11-15-1080p-music-confident-steady.mp4`): 1280x1440,
with the original audio.

- Top: the raw video, with a yellow outline showing where the auto-zoom is.
  When it isn't zoomed in, the outline is on the edges of the picture.
- Bottom: the auto-zoomed video, labelled with the model, look-ahead, faceoff
  zoom and smoothing used. It's cropped to the exact box (not rounded to whole
  pixels), so slow movements glide.

Running it again with the same options replaces it; other options get their
own files, for comparing.

The demo output is gitignored, but the source video is wherever you put it.
Recordings show players, who are often minors: keep them out of git, for
example in `src/autozoom/training/data/raw/`, which is ignored.
