# Networking

[TOC]

## Firewall

Some (e.g. ESET) has "Application Rules" that allow configuration of this applications are allowed to have inbound connections.
MediaMTX needs an inbound connection from the phone for the RTMP stream on port 1935.
MediaMTX installed by Homebrew will have a version in the path, e.g. `/opt/homebrew/Cellar/mediamtx/1.21.4/bin/mediamtx`.
Use `brew pin mediamtx` to prevent this from changing during updates.
Update MediaMTX and the Firewall configuration at the same time.
