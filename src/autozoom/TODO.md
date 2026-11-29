# TODO

## Explicit play stop/start indication

"Whistle (clock stopped in the UI)"

"Faceoff hold: it can last exactly until the puck drop."

In "Stop time" mode the user stops and starts the time, but is really telling the application when play stops (the whistle is blow) and when play re-starts (the puck drops). Expiration of period time also stops the play, but the app knows that on it's own without the uder giving indication.

In "Run time" mode the clock continues to run even when play stops/starts. So the autozoom feature must not use the clock overlay to determine whether play is stopped or started. The main app tracks this, and can send explicit "start" and "stop" indications to the auto-zoom feature.

Do use the YouTube clock stop/start as indication of play stop/start during training. I will have to remember to not use any games that had "Run time" for training. i.e. Assume all training videos are "Stop time".

