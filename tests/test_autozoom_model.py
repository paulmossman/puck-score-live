import hashlib
import io
import os
import tempfile
import unittest

from src.autozoom import model

CONTENT = b'not really a model' * 1000
SHA = hashlib.sha256(CONTENT).hexdigest()


class FakeDownload(object):
    def __init__(self, content=CONTENT, fail=False):
        self.content, self.fail, self.urls = content, fail, []

    def __call__(self, url, timeout=None):
        self.urls.append(url)
        if self.fail:
            raise OSError('no network')
        return io.BytesIO(self.content)


class EnsureModelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.join(self.tmp.name, 'models')

    def tearDown(self):
        self.tmp.cleanup()

    def test_downloads_the_pinned_release_when_missing(self):
        fake = FakeDownload()
        path = model.ensure_model('detector-v9', SHA, self.dir, urlopen=fake)
        self.assertEqual(path, os.path.join(self.dir, 'detector-v9.onnx'))
        self.assertEqual(fake.urls, ['https://github.com/paulmossman/puck-score-live/releases/download/'
                                     'detector-v9/autozoom-detector.onnx'])
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), CONTENT)

    def test_uses_an_existing_good_file_without_downloading(self):
        model.ensure_model('detector-v9', SHA, self.dir, urlopen=FakeDownload())
        fake = FakeDownload(fail=True)
        model.ensure_model('detector-v9', SHA, self.dir, urlopen=fake)
        self.assertEqual(fake.urls, [])

    def test_replaces_a_damaged_file(self):
        os.makedirs(self.dir)
        with open(os.path.join(self.dir, 'detector-v9.onnx'), 'wb') as f:
            f.write(CONTENT[:100])
        fake = FakeDownload()
        path = model.ensure_model('detector-v9', SHA, self.dir, urlopen=fake)
        self.assertEqual(len(fake.urls), 1)
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), CONTENT)

    def test_rejects_a_download_with_the_wrong_checksum_and_leaves_nothing(self):
        with self.assertRaises(model.ModelError):
            model.ensure_model('detector-v9', SHA, self.dir, urlopen=FakeDownload(content=b'tampered'))
        self.assertEqual(os.listdir(self.dir), [])

    def test_a_failed_download_is_a_model_error(self):
        with self.assertRaises(model.ModelError):
            model.ensure_model('detector-v9', SHA, self.dir, urlopen=FakeDownload(fail=True))
        self.assertEqual(os.listdir(self.dir), [])

    def test_the_pin_is_a_detector_release_with_a_full_checksum(self):
        self.assertRegex(model.MODEL_TAG, r'^detector-v\d+$')
        self.assertRegex(model.MODEL_SHA256, r'^[0-9a-f]{64}$')


if __name__ == '__main__':
    unittest.main()
