"""Build the YOLO training dataset.

  train: frames from the training games (labels: corrected if present, else
         draft), each twice so they outweigh the broadcast frames; plus the
         HockeyAI broadcast frames (players, goalies and referees only).
  val:   frames from the test game(s).

Uncertain boxes are painted grey in the image, so the model is taught neither
"that's a player" nor "that's background" there.

Corrected labels, if any, go in work/labels/corrected/<frame>.json in the same
format as the draft ones (only "kept" matters; "uncertain" boxes are greyed).
"""

import glob
import json
import os
import shutil

import cv2

from .prelabel import CLASSES

HOCKEYAI_MAP = {4: 0, 3: 1, 6: 2}  # HockeyAI class id -> ours
OWN_REPEAT = 2


def _write(image_path, label_path, image, boxes):
    cv2.imwrite(image_path, image, [cv2.IMWRITE_JPEG_QUALITY, 92])
    with open(label_path, 'w') as f:
        for b in boxes:
            f.write('%d %.6f %.6f %.6f %.6f\n' % (b['cls'], *b['xywh']))


def _grey_out(image, boxes):
    h, w = image.shape[:2]
    for b in boxes:
        cx, cy, bw, bh = b['xywh']
        x0, x1 = int((cx - bw / 2) * w), int((cx + bw / 2) * w)
        y0, y1 = int((cy - bh / 2) * h), int((cy + bh / 2) * h)
        image[max(y0, 0):y1, max(x0, 0):x1] = 114
    return image


def run(args, train_games, test_games, log):
    work = os.path.join(args.data, 'work')
    out = os.path.join(work, 'dataset')
    if os.path.exists(out):
        shutil.rmtree(out)
    for split in ('train', 'val'):
        os.makedirs(os.path.join(out, 'images', split))
        os.makedirs(os.path.join(out, 'labels', split))

    counts = {'train': 0, 'val': 0}
    for path in sorted(glob.glob(os.path.join(work, 'labels', 'draft', '*.json'))):
        name = os.path.basename(path)
        corrected = os.path.join(work, 'labels', 'corrected', name)
        with open(corrected if os.path.exists(corrected) else path) as f:
            labels = json.load(f)
        game = name.split('_')[0]
        split = 'train' if game in train_games else 'val' if game in test_games else None
        if split is None:
            continue
        image = cv2.imread(os.path.join(work, 'frames', labels['frame']))
        image = _grey_out(image, labels.get('uncertain', []))
        stem = os.path.splitext(name)[0]
        for k in range(OWN_REPEAT if split == 'train' else 1):
            suffix = '' if k == 0 else '_r%d' % k
            _write(os.path.join(out, 'images', split, stem + suffix + '.jpg'),
                   os.path.join(out, 'labels', split, stem + suffix + '.txt'), image, labels['kept'])
            counts[split] += 1

    shl = os.path.join(work, 'hockeyai', 'SHL')
    for label_path in sorted(glob.glob(os.path.join(shl, 'annotations', '*.txt'))):
        stem = os.path.splitext(os.path.basename(label_path))[0]
        image_path = os.path.join(shl, 'frames', stem + '.jpg')
        if not os.path.exists(image_path):
            continue
        lines = []
        with open(label_path) as f:
            for line in f:
                parts = line.split()
                if parts and int(parts[0]) in HOCKEYAI_MAP:
                    lines.append(' '.join([str(HOCKEYAI_MAP[int(parts[0])])] + parts[1:5]))
        link = os.path.join(out, 'images', 'train', 'shl_' + stem + '.jpg')
        # (relative, so the data folder can be moved without breaking the links)
        os.symlink(os.path.relpath(image_path, os.path.dirname(link)), link)
        with open(os.path.join(out, 'labels', 'train', 'shl_' + stem + '.txt'), 'w') as f:
            f.write('\n'.join(lines) + ('\n' if lines else ''))
        counts['train'] += 1

    with open(os.path.join(out, 'data.yaml'), 'w') as f:
        f.write('path: %s\ntrain: images/train\nval: images/val\nnames:\n' % os.path.abspath(out))
        for i, name in enumerate(CLASSES):
            f.write('  %d: %s\n' % (i, name))
    log('Dataset: %d train images, %d val images in %s' % (counts['train'], counts['val'], out))
