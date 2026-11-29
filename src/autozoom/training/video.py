"""Small FFmpeg helpers: probe a video and stream raw frames out of it."""

import json
import subprocess

import numpy as np


def probe(path):
    """(width, height, fps, duration_seconds) of the first video stream."""
    out = subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
         '-show_entries', 'stream=width,height,r_frame_rate:format=duration',
         '-of', 'json', path],
        check=True, capture_output=True, text=True).stdout
    info = json.loads(out)
    stream = info['streams'][0]
    num, den = stream['r_frame_rate'].split('/')
    return (int(stream['width']), int(stream['height']),
            float(num) / float(den), float(info['format']['duration']))


def frames(path, width, height, filters, pix_fmt='gray', start=None, duration=None):
    """Yield numpy frames of width x height after the given -vf/-filter_complex chain.

    `filters` must end with frames of exactly width x height in pix_fmt.
    """
    channels = {'gray': 1, 'bgr24': 3, 'rgb24': 3}[pix_fmt]
    cmd = ['ffmpeg', '-v', 'error', '-nostdin']
    if start:
        cmd += ['-ss', str(start)]
    if duration:
        cmd += ['-t', str(duration)]
    cmd += ['-i', path, '-an', '-filter_complex', filters + ',format=' + pix_fmt,
            '-f', 'rawvideo', '-']
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    size = width * height * channels
    shape = (height, width) if channels == 1 else (height, width, channels)
    try:
        while True:
            data = proc.stdout.read(size)
            if len(data) < size:
                break
            yield np.frombuffer(data, dtype=np.uint8).reshape(shape)
    finally:
        proc.stdout.close()
        proc.kill()
        proc.wait()
