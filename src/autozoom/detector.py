"""Player/goalie/referee detector: an ONNX model run with ONNX Runtime.

Works on any OS. Hardware acceleration is picked automatically from what this
ONNX Runtime build offers (CoreML on macOS, CUDA, DirectML on Windows), with
the CPU as the fallback; pass providers=['CPUExecutionProvider'] (or set
AUTOZOOM_PROVIDERS=cpu) to force the CPU.

Handles both Ultralytics ONNX output layouts: (1, 4 + classes, N) boxes that
need non-maximum suppression (YOLOv8/11), and (1, N, 6) final detections
(end-to-end models such as YOLO26).

By default it loads the pinned model release (model.py), downloading it from
GitHub the first time.
"""

import os

import cv2
import numpy as np

CLASSES = ['player', 'goalie', 'referee']
PREFERRED = ['CoreMLExecutionProvider', 'CUDAExecutionProvider', 'DmlExecutionProvider',
             'CPUExecutionProvider']


def pick_providers(available, override=None):
    override = override or os.environ.get('AUTOZOOM_PROVIDERS')
    if override in ('cpu', ['cpu']):
        return ['CPUExecutionProvider']
    if isinstance(override, (list, tuple)):
        return [p for p in override if p in available] or ['CPUExecutionProvider']
    return [p for p in PREFERRED if p in available] or ['CPUExecutionProvider']


class Detection(object):
    __slots__ = ('cls', 'conf', 'x', 'y', 'w', 'h')

    def __init__(self, cls, conf, x, y, w, h):
        # x, y = box centre; all normalised to 0..1 of the frame.
        self.cls, self.conf, self.x, self.y, self.w, self.h = cls, conf, x, y, w, h

    @property
    def name(self):
        return CLASSES[self.cls]

    @property
    def bottom(self):
        return self.y + self.h / 2

    def __repr__(self):
        return '%s(%.2f @ %.3f,%.3f %.3fx%.3f)' % (self.name, self.conf, self.x, self.y, self.w, self.h)


class Detector(object):
    def __init__(self, model=None, providers=None, conf=0.35, iou=0.5, log=None):
        """model: an .onnx path; by default the pinned release (model.py), downloaded if missing."""
        import onnxruntime as ort

        if model is None:
            from .model import ensure_model
            model = ensure_model(log=log)

        self.conf, self.iou = conf, iou
        options = ort.SessionOptions()
        options.log_severity_level = 3
        # Don't busy-wait between detections: same results, far less CPU and heat.
        options.add_session_config_entry('session.intra_op.allow_spinning', '0')
        chosen = pick_providers(ort.get_available_providers(), providers)
        self.session = ort.InferenceSession(model, sess_options=options, providers=chosen)
        self.providers = self.session.get_providers()
        inp = self.session.get_inputs()[0]
        self.input_name = inp.name
        self.in_h, self.in_w = int(inp.shape[2]), int(inp.shape[3])

    def _letterbox(self, image):
        h, w = image.shape[:2]
        scale = min(self.in_w / w, self.in_h / h)
        nw, nh = int(round(w * scale)), int(round(h * scale))
        resized = cv2.resize(image, (nw, nh), interpolation=cv2.INTER_LINEAR)
        canvas = np.full((self.in_h, self.in_w, 3), 114, dtype=np.uint8)
        top, left = (self.in_h - nh) // 2, (self.in_w - nw) // 2
        canvas[top:top + nh, left:left + nw] = resized
        return canvas, scale, left, top

    def __call__(self, image_bgr):
        """Detections in a BGR frame (any size)."""
        h, w = image_bgr.shape[:2]
        canvas, scale, left, top = self._letterbox(image_bgr)
        blob = canvas[:, :, ::-1].transpose(2, 0, 1)[None].astype(np.float32) / 255.0
        out = self.session.run(None, {self.input_name: np.ascontiguousarray(blob)})[0]
        if out.ndim == 3 and out.shape[2] == 6:
            rows = out[0]
            rows = rows[rows[:, 4] >= self.conf]
            boxes = [(r[0], r[1], r[2] - r[0], r[3] - r[1]) for r in rows]
            scores = rows[:, 4].tolist()
            classes = rows[:, 5].astype(int).tolist()
        else:
            pred = out[0].T                      # N x (4 + classes)
            class_scores = pred[:, 4:]
            classes_all = class_scores.argmax(1)
            scores_all = class_scores.max(1)
            keep = scores_all >= self.conf
            pred, classes_all, scores_all = pred[keep], classes_all[keep], scores_all[keep]
            boxes_all = [(cx - bw / 2, cy - bh / 2, bw, bh) for cx, cy, bw, bh in pred[:, :4]]
            idx = cv2.dnn.NMSBoxesBatched(boxes_all, scores_all.tolist(), classes_all.tolist(),
                                          self.conf, self.iou) if len(boxes_all) else []
            idx = np.array(idx).reshape(-1)
            boxes = [boxes_all[i] for i in idx]
            scores = [float(scores_all[i]) for i in idx]
            classes = [int(classes_all[i]) for i in idx]
        dets = []
        for (x0, y0, bw, bh), score, cls in zip(boxes, scores, classes):
            if cls >= len(CLASSES):
                continue
            x0 = (x0 - left) / scale
            y0 = (y0 - top) / scale
            bw, bh = bw / scale, bh / scale
            dets.append(Detection(cls, float(score), (x0 + bw / 2) / w, (y0 + bh / 2) / h, bw / w, bh / h))
        return dets
