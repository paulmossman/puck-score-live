"""The pinned detector model: which GitHub Release it comes from, and getting it.

The model isn't in git. ensure_model() returns the local path of the pinned
version (models/<tag>.onnx), downloading it from the repo's GitHub Release
the first time. The download is checked against the pinned SHA-256, so a
partial or altered file is never used. Everything in models/ is gitignored.

To move to a new model: publish it as a Release (tag detector-v<N>, asset
autozoom-detector.onnx), then update MODEL_TAG and MODEL_SHA256 here.
"""

import hashlib
import os
import urllib.request

MODEL_TAG = 'detector-v2'
MODEL_SHA256 = '0eedde94cacdfa1e8f49b2a95f22a9273e17643d6815e239ff15de4dcfcac7e3'
MODELS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'models')
URL = 'https://github.com/paulmossman/puck-score-live/releases/download/%s/autozoom-detector.onnx'


class ModelError(Exception):
    pass


def model_path(tag=MODEL_TAG, models_dir=MODELS_DIR):
    return os.path.join(models_dir, tag + '.onnx')


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_model(tag=MODEL_TAG, sha256=MODEL_SHA256, models_dir=MODELS_DIR, log=None, urlopen=None):
    """Path to the pinned model, downloading it first if it isn't here (or is damaged)."""
    path = model_path(tag, models_dir)
    if os.path.exists(path):
        if _sha256(path) == sha256:
            return path
        if log:
            log('%s does not match the pinned checksum; downloading it again' % path)
    os.makedirs(models_dir, exist_ok=True)
    url = URL % tag
    if log:
        log('Downloading the auto-zoom model %s from %s' % (tag, url))
    partial = path + '.part'
    try:
        with (urlopen or urllib.request.urlopen)(url, timeout=60) as response, open(partial, 'wb') as f:
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
        got = _sha256(partial)
        if got != sha256:
            raise ModelError('Downloaded %s has SHA-256 %s, expected %s' % (tag, got, sha256))
        os.replace(partial, path)
    except ModelError:
        raise
    except Exception as e:
        raise ModelError('Could not download the auto-zoom model %s from %s: %s' % (tag, url, e))
    finally:
        if os.path.exists(partial):
            os.remove(partial)
    return path
