# PuckScoreLive

A free (open-source) platform for layering hockey game score, time, penalties, etc onto an RTMP livestream to YouTube.

Fairly stable, but a steep learing curve. It runs on macOS (Homebrew), and probably even Linux, and in theory Windows.

AI contribution [level 7](https://www.visidata.org/blog/2026/ai/#level-7%3A-human-specced%2C-bots-coded).

## Demo (old)

Demo of the console doing a simulated game livestream: https://www.youtube.com/watch?v=jjHv_qa3Pkk. It's very outdated. The YouTube livestream that the demo produced (with much audio muted): https://www.youtube.com/live/Agm8VVVv4U4

Actual 2026-27 season livestreams using this platform are on [this channel](https://www.youtube.com/channel/UCqLa68AAbE_eCs9IOX4Qddw).

## Prerequisites

1. [Crystal Ops (crops)](https://github.com/nickthecook/crops), which uses [`ops.yml`](./ops.yml).
2. [Homebrew](https://brew.sh/)

## Setup

1. Run `ops up` once, to install MediaMTX, FFmpeg (`ffmpeg-full`, because Homebrew's plain `ffmpeg` has no `drawtext` filter for the overlay), the DejaVu font, and the Python packages (in `.venv`).
2. Run `ops start [config-file]`. It starts MediaMTX and the app in the background, where they keep running after the terminal closes. `ops logs` follows their logs (`app.log` and `mediamtx.log`, in the run's data directory, `data/<YYYY-MM-DD>-<config file name>/`), `ops status` shows whether they're running, `ops stop` stops them, and `ops restart [config-file]` restarts them (with the last config file, if none is given). Each of these runs `src/launcher.py`, so without `ops` (e.g. on Windows) the same works as `python src/launcher.py start`, and so on, using the `.venv`'s Python.
3. Open http://localhost:5001 for control interface.
4. Configure PRISM Live Studio to stream to `rtmp://<Host>:1935` ( where `<Host>` is the computer running the app), and any non-blank stream key (e.g. `psl`).

For development (commands, tests) see [docs/QuickStart.md](docs/QuickStart.md), and for how the app runs, [docs/Design.md](docs/Design.md).

### Google Cloud Setup

1. Go to [Google Cloud Console](https://console.cloud.google.com/).
2. Create a new Google Cloud project, or select an existing one that you want to use for this app.
3. In that project, open `APIs & Services`, then `Library`.
4. Search for `YouTube Data API v3` and enable it.
5. From `APIs & Services`, got to `OAuth consent screen` and click `Get Started`.
6. If prompted, choose the app type that fits your account. For personal testing, the flow is usually easiest with an `External` app in testing mode.
7. Fill in the required consent screen fields:
   - App name: something like `PuckScoreLive`
   - User support email: your email
   - Developer contact email: your email
8. Save the consent screen settings.
10. If Google shows a `Test users` step and your app is still in testing mode, add the Google account(s) you will log in with.
11. Go to `APIs & Services`, then `Credentials`.
12. Click `Create Credentials`, then `OAuth client ID`.
13. Choose `Web application`.
14. Give the client a name, such as `PuckScoreLive.
15. Under `Authorized redirect URIs`, add this exact URL:
    - `http://localhost:5001/api/youtube/oauth/callback`
16. Create the client.
17. Download the OAuth client JSON file from Google Cloud.
18. Save that downloaded JSON file as:
    - `config/google_oauth_client_secret.json`
9. Under `Data Access` → `Manually add scopes`, add the following YouTube Scopes:
   - https://www.googleapis.com/auth/youtube
   - https://www.googleapis.com/auth/youtube.force-ssl
1. Under `Audience` → Test users → + Add users, add yourself.
19. Restart the app: `ops restart`.
20. Open `http://localhost:5001` and try `Create New Stream` again.

## Google Login Flow

The Web UI's `Create New Stream` button creates the YouTube broadcast and relays the stream to it. It's the only way the app publishes to YouTube, and it needs Google OAuth set up once (below).

### Notes

Create New Stream - each time
- "Choose your account or a brand account" --> Your channel.
- Your app is in test mode so you'll get a "Google hasn’t verified this app" warning. Click "Continue".
1st:
- The first time you try to create a new stream you'll be notified that your app wants to "wants access to your Google Account". Click "Select all" and click "Continue".
   - Afterwards: "PuckScoreLive already has some access ..." Click "Continue".


- A broadcast made by `Create New Stream` goes live when the stream arrives, but doesn't end when the stream stops, so the phone can reconnect or the app restart without ending it. End it with the `Stop Stream Page` link (`/youtube-stop`).
- The callback URL must match exactly: `http://localhost:5001/api/youtube/oauth/callback`
- If Google shows `redirect_uri_mismatch`, the redirect URI in Google Cloud does not exactly match the one above.
- The OAuth token (`youtube-oauth-token.json`) is kept in `data/` itself, so the sign-in carries over from day to day and between config files. Everything else the app writes goes in the run's data directory, `data/<YYYY-MM-DD>-<config file name>/`, including the created broadcast's stream key and ingest URL (`youtube-active-destination.json`), and the app never writes to `config/config.yml`. So a restart with the same config on the same day keeps the broadcast, but a new day or another config file starts without it.

## Quick Checklist

Before clicking `Create New Stream`, verify:

- The local preview has video and audio.
- The scoreboard text looks right.
- The app is un-muted if you want program audio on the stream.

## Features

- Accepts RTMP stream from iPhone
- Adds dynamic text overlay with score, game phase, and time
- Mutes/un-mutes audio
- Celebrates goals added with the `+` button for teams with Celebrate on: shows `<Team Name> Goal!` on the overlay for a few seconds, and plays `config/celebrate.m4a` (if present) into the program audio, even while muted. The file is read at each goal, so it can be added or replaced at any time. Clips are limited to about 59 seconds
- Web interface for real-time control
- Forwards to YouTube livestream
- Local browser preview through MediaMTX, including low-latency WebRTC audio
- Auto-zoom (optional): crops the picture to follow the play, using a player detector (see `auto_zoom` below)
- Game event log: play starting and stopping, phases, score changes and penalties, in `game-events.csv` in the run's data directory. Each has the phase, the clock and, while the incoming stream is being recorded, its time in that recording. It opens in Numbers or Excel; on Windows, it isn't updated while Excel has it open

## How It Works

The application uses MediaMTX to receive the RTMP stream from PRISM, and ffmpeg reads that stream, adds text overlays, and publishes both an AAC RTMP/HLS program feed and an Opus RTSP WebRTC preview feed.

Use `program_output_url` / `program_stream_key` for the local RTMP/HLS program feed (the feed that is relayed to YouTube), `webrtc_preview_output_url` / `webrtc_preview_stream_key` for the low-latency WebRTC preview target. The upstream YouTube destination comes from `Create New Stream`.

Set `youtube_privacy_status` in `config/config.yml` to control the visibility of broadcasts made with `Create New Stream`. Supported values are `public`, `unlisted`, and `private`. If you do not set it, the app defaults to `public`.

## Configuration File

- `scoresheet_url`: the game's online scoresheet. For now that's a game page on gamesheetstats.com, e.g. `https://gamesheetstats.com/seasons/15453/games/3117894`. It's shown in a Scoresheet panel under the video preview (with GameSheet's navigation and links hidden), and used as the description of YouTube broadcasts made with `Create New Stream`. Empty by default, which hides the panel and leaves the description empty.

  Each team with Celebrate on gets a Scoring section in its team panel listing its goals (click the Scoring heading to collapse it to just the heading and goal count, remembered by the browser), where a Show/Hide button shows or hides a goal's caption, e.g. `Testers Goal: MacTestface (Fakerson) PP`. While the scorekeeper is still entering a goal, its assists end in `...`; `unassisted` is only shown once it has settled (no changes for 10 seconds). For 15 seconds after a new goal appears, or after a press on a score's `+` button, the scoresheet is checked every second instead of every 5 seconds. For testing without a live game, `scoresheet_url` can instead be a mock game file in the config directory, e.g. `mock-game.yml` (format in `src/scoresheets/mock.py`); the panel then has no web page, and the YouTube description is left empty. `ops scoresheet <url or file>` prints a game's goals as they change, without the app.

  Goals can also be entered by hand, for when the scoresheet isn't being updated (e.g. an arena with no WiFi): the `+` in a team's Scoring section opens a form for the period, time left, scorer, assists, strength (Even/PP/SHG) and empty net. Assists unknown, ticked for a new goal until an assist is entered, is for a goal with assists you didn't catch: its caption then isn't `unassisted`, but "MacTestface" with no brackets. It doesn't need `scoresheet_url`. Players are a jersey number (`17`), and the roster's players are offered as you type; a number on no roster is shown as `#17`, and a name typed after the number (`22 McFake`) is shown as typed. The form starts with the period, time, strength and empty net from the last press of that team's score `+` button, since the goal ends a penalty right after. Hand-entered goals have an Edit button (with Delete), are captioned like scoresheet goals, and are auto-shown when saved. If the scoresheet catches up, its goal replaces the hand-entered one (same team and period, and the same scorer or within 30 seconds) without showing the caption again. Scoresheet goals have an Edit button too, for correcting a goal the scoresheet has wrong or incomplete (e.g. assists added on GameSheet only after the game, which don't reach the live data the app reads). The correction is used until the scoresheet changes that goal, or until Revert in the Edit form goes back to the scoresheet's version. Hand-entered goals and corrections are kept in memory only, so they're gone when the app restarts.

  Each Scoring section also has a Summary drop-down (Off, or a period: `1st period`, `2nd period`, ..., `OT`, with the current one marked `(now)`), which shows that team's scoring in that period on the overlay, where the Caption setting puts it: a `<Team> 2nd period scoring:` line, then a line per goal like its caption without the `<Team> Goal:` (e.g. `MacTestface (Fakerson) PP`), or `No goals`. The current period is the current phase's (`Period 2`), or the period before an untimed phase such as a Flood. A period after the numbered phases (e.g. the OT phase) is `OT`: `<Team> OT scoring:`. One team's summary shows at a time, and a goal caption or `<Team> Goal!` replaces it while showing. It stays on, for the chosen period, until set to Off.
- `goal_auto_show`: show each goal's caption automatically as soon as it appears on the scoresheet, for teams with Celebrate on. Goals already on the scoresheet when the app starts aren't shown. Default `true`; also the Auto-show checkbox in each team's Scoring section.
- `goal_overlay_seconds`: how long a goal caption stays on screen once the goal has settled. Default `10`.
- `teams`: a list of the game's two teams, each with these settings. `overlay_position` and `scoresheet` only need to be set for one team: the other team gets the other one. For example:

  ```yaml
  teams:
    - name: Testers
      overlay_position: left
      scoresheet: home
      roster:
        17: MacTestface
    - name: Fakes
  ```

  Mistakes (e.g. a team without a name, both teams on the same side, or a third team) are logged at startup and that part is ignored.
  - `name`: the team's name, which the overlay starts with. It can be changed in the UI.
  - `full_name`: the name used for the team in the YouTube broadcast title (`<left> vs <right> - <date>`), e.g. `Testville Junior Testers` for a team shown as `Testers`. Optional: without it, the title uses the overlay name. It applies while the overlay shows the team's `name`; a name typed in the UI is used as typed.
  - `overlay_position`: `left` or `right`, where the team is on the overlay. Optional: without it, the list order decides, the first team on the left.
  - `roster`: jersey numbers and the text to show for each player, e.g. `17: MacTestface` (or a list of them, `- 17: MacTestface`). In captions for the team's goals, players are looked up by number and shown as just that text. Everyone else gets their scoresheet name, capitalised from all-caps (so `Testy Macdonald`). The text must include the player's scoresheet surname: unless `scoresheet` is set, a goal's players are matched on number and surname to tell which team on the scoresheet (home or away) is yours.
  - `scoresheet`: `home` or `away`, which team the scoresheet lists this team as. Optional: without it, the rosters work it out. Set it when the roster doesn't match the game's players, or the team has no roster. Once one team's side is known, the other side is the other overlay team. Goals only go in a team panel's Scoring section, and are only celebrated, once the team's side is known.
  - `celebrate`: whether the team's goals get captions automatically. Default `true` if the team has a roster, else `false`. It sets the starting value of the Celebrate checkbox under each team name, for the team names the app starts with. After that the checkboxes decide, and renaming a team doesn't change its checkbox. Goals are only celebrated once the rosters show which team scored them, so an opponent's goal isn't celebrated while both team names are still the same.
- `celebrate_position`: the starting value of the Caption drop-down, which sets where the "<Team name> Goal!" text and the goal caption (which replaces it) are shown: `top` (just under the top row), `middle`, or `bottom` (just over the bottom row). Default `top`.
- `celebrate_volume`: the starting value of the Celebrate volume % box beside the Caption drop-down, which sets how loud `config/celebrate.m4a` plays, as a percent of the file's own volume (0 to 1000), to match it to the game audio. A change applies from the next goal. Default `100`.
- `mute_on_stop_delay_sec`: the starting value of the Delay box beside Mute on Stop (shown while Mute on Stop is checked): how many seconds, decimals allowed, the audio stays on after the clock stops before it's muted. Starting the clock again during the delay cancels the mute. Default `0`, which mutes at once.
- `auto_zoom` (per phase): `true` turns auto-zoom on when the phase starts. Default `false`. Auto-zoom crops the picture to frame the play: it follows the players, zooms out to the full frame after a whistle (in stop-time phases, stopping the clock is the whistle) and while the phone pans, and zooms in on a faceoff only in the last few seconds before the clock starts (so never in a stoppage that doesn't end in a faceoff, like the end of a period). Start the clock as the puck drops: that's what it zooms in for. The overlay is drawn after the crop, so it never zooms. The Auto-zoom checkbox (under Camera, beside the clock controls) turns it on or off at any time, for example if it's framing badly: off eases out to the full frame at once. Each phase change sets the checkbox back to the phase's setting. Beside the checkbox is what it's doing, the hardware the detector runs on and how long a detection takes, or why it's unavailable.

  If any phase has `auto_zoom: true`, the stream (YouTube and the previews) is **delayed** by `auto_zoom.delay_sec`, in every phase, so the auto-zoom can see what happens next before it frames each moment. With less than 5 s, the zoom-in on a faceoff may not be done by the time the puck drops. Overlay, mute and goal-horn changes are delayed by the same amount, so they stay in sync with the picture; the UI and the "Show video" off preview update at once. With no phase set, the stream isn't delayed and nothing changes.

  It needs the Python packages from `ops up`, an FFmpeg with the `zmq` filter (`brew install ffmpeg-full` has it), and the detector model, which is downloaded from this repository's GitHub Releases the first time the app starts (into `src/autozoom/models/`; after that it works offline). It turns itself off if the laptop can't keep up (detection over 150 ms a frame for 10 s, or the analysis over 1 s behind); it stays off until you turn it back on or the next phase starts. The stream never stops because of it.

  ```yaml
  auto_zoom:
    delay_sec: 5            # the stream delay, 1.5 to 10. Applies from the next stream start.
    providers: auto         # auto (CoreML, CUDA or DirectML if available) or cpu
  phases:
    - name: Period 1
      auto_zoom: true
  ```
- `youtube_bitrate`: the bitrate cap for the video sent to YouTube, e.g. `3000k` or `2.5M`: the encoder never goes over it, and uses less on simple pictures. See the [bitrate table](docs/bitrate-table.md) for what suits each resolution; on a slow upload, use about two thirds of a measured speed test. Unset by default, which leaves the bitrate uncapped. A bare number is bits per second, so `5000` is 5 kbps: include the `k` or `M`.
- `youtube_resolution`: the resolution sent to YouTube, from the [bitrate table](docs/bitrate-table.md). An incoming stream with a higher resolution is scaled down to it, keeping its aspect ratio; a lower one is sent as it is, not scaled up. Any other value is ignored. The local WebRTC preview isn't scaled. Default `1080p`. (1440p and 2160p aren't allowed, because the app creates YouTube broadcasts with the `ultraLow` latency preference, which doesn't support them.)

(They were called `youtube_max_bitrate` and `youtube_max_resolution`; those names still work.) Both are the defaults for each run. The YouTube panel's Quality table shows them in its Outgoing row: tagged Live, what YouTube is getting; tagged Not live, what it would get if the stream started now (the incoming stream's resolution and frame rate within the settings, once there is one). The Settings button at the end of that row opens a dialog that changes them while the app runs (until it restarts; the config file isn't changed). The dialog also lists the minimum and recommended bitrate for each resolution. Applying a change while streaming restarts the encoder, so the YouTube stream and the preview drop out for about 5 seconds. YouTube picks up a new resolution on its own, but only after a while; until then its player keeps offering the old quality options, with the new picture scaled to fit. `Create New Stream` switches at once, but gives the stream a new link.

The Incoming row's Bitrate is measured, from the bytes MediaMTX receives, over the last 5 seconds. The bitrate actually sent to YouTube is the Output line of the chart above the table.

When you change the resolution, change `youtube_bitrate` to match, because that isn't adjusted for you. Too low a bitrate for the resolution looks blocky, especially with fast motion.

A higher resolution takes more CPU. The YouTube stream is encoded on the CPU, and its work grows with the number of pixels: 1080p has 2.25 times as many as 720p. On a laptop that's short of CPU (a fanless one getting hot, especially while charging, or with auto-zoom on), the stream can fall behind and YouTube reports it isn't receiving enough video. Lowering the resolution to 720p is a quick fix mid-game. It only reduces the YouTube encode: the local WebRTC preview is encoded at the incoming resolution whatever this is set to.

The app's YouTube output settings dialog shows the [bitrate table](docs/bitrate-table.md): it reads that file at startup. Keep each row in the same form, with the values in backticks, or the dialog skips it.

YouTube's recommendations: https://support.google.com/youtube/answer/2853702 (see H.264.)

## Advanced

### Direct previews

Open a local preview of the overlaid stream at `http://localhost:8889/internal/puck-score-livestream/preview/?muted=no` for lower-latency WebRTC playback with audio. This requires UDP port `8189` to be reachable, and also the app to be configured with the IP(s) at which it's reachable (via `MTX_WEBRTCADDITIONALHOSTS` env var.).

Or `http://localhost:8888/internal/puck-score-livestream/preview_hls/index.m3u8` for HLS playback. This mirrors what is sent to YouTube, including the delay.

The HLS preview doesn't play in VS Code's built-in browser (Simple Browser); this applies to the control interface's HLS preview too. Use a regular web browser, or the WebRTC preview.

## License

Versions before `v2.0.0` are available under the MIT License, as stated in the license file in those versions.

Version `v2.0.0` and later are licensed under the GNU Affero General Public License v3.0 (AGPL-3.0). See [LICENSE](./LICENSE).

Copyright (C) 2026 Paul Mossman.
