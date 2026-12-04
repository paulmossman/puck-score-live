"""Draft labels for the extracted frames with the HockeyAI model, and flag doubts.

HockeyAI (SimulaMet-HOST/HockeyAI, MIT licence, YOLOv8m trained on broadcast
footage) finds players and referees well from the rinkside view, but also
labels spectators in front of the glass, signs on the glass, and so on. Its
detections are sorted into:

  - kept:      confident, and plausible (on or near the ice, not a spectator);
  - uncertain: low confidence, or a goalie that isn't confident (signs on the
               glass get called goalies). These are greyed out of the training
               image by dataset.py, so they teach the model nothing either way;
  - dropped:   spectators cut off by the bottom of the frame; boxes wider than
               tall (signs); huge unsure boxes (pillars); unsure boxes nowhere
               near the ice. These become background, so the model learns them.

Each frame gets a doubt score (uncertain + dropped boxes, weighted). The most
doubtful frames are listed in work/labels/review.csv for a human to check.

Classes: 0 player, 1 goalie, 2 referee. The puck is left out for now: the
teacher finds too few to learn from.

Frames that already have a draft keep it (delete work/labels/draft/ to redo
them all). Writes work/labels/draft/<frame>.json (kept and uncertain boxes, normalised
x, y, w, h of the box centre/size, with confidence).
"""

import csv
import json
import os
import urllib.request

import cv2
import numpy as np

CLASSES = ['player', 'goalie', 'referee']
TEACHER_MAP = {'player': 0, 'goalie': 1, 'goalkeeper': 1, 'goaltender': 1, 'referee': 2}
WEIGHTS_URL = 'https://huggingface.co/SimulaMet-HOST/HockeyAI/resolve/main/HockeyAI_model_weight.pt'

KEEP_CONF = {0: 0.40, 1: 0.65, 2: 0.40}
MIN_CONF = 0.20


def ice_mask(image):
    """Bright, unsaturated pixels (ice and white boards), at 1/4 size."""
    small = cv2.resize(image, (image.shape[1] // 4, image.shape[0] // 4), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    ice = ((hsv[:, :, 2] > 140) & (hsv[:, :, 1] < 60)).astype(np.uint8)
    return cv2.morphologyEx(ice, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))


def near_ice(ice, box):
    """Is there ice around the bottom of this (normalised xywh) box?"""
    h, w = ice.shape
    cx, cy, bw, bh = box
    x0 = int((cx - bw / 2) * w)
    x1 = int((cx + bw / 2) * w) + 1
    y0 = int((cy + bh / 2 - bh * 0.25) * h)
    y1 = int((cy + bh / 2 + bh * 0.15) * h) + 1
    region = ice[max(y0, 0):min(y1, h), max(x0, 0):min(x1, w)]
    return region.size > 0 and region.mean() > 0.15


def classify(cls, conf, box, ice, aspect=16 / 9):
    cx, cy, bw, bh = box
    if cy + bh / 2 > 0.98 and bh > 0.22:
        return 'dropped'     # cut off by the bottom of the frame: a spectator in front
    if bh < 0.9 * bw * aspect:
        return 'dropped'     # wider than tall: a sign or logo, not a person
    if bh > 0.45 and conf < 0.5:
        return 'dropped'     # huge and unsure: a pillar, a wall
    if conf >= KEEP_CONF[cls]:
        # Confident: keep, unless it's not by the ice and only just confident.
        # (Players at the near boards have their skates hidden, so "by the ice"
        # can't be required of confident boxes.)
        return 'kept' if conf >= 0.6 or near_ice(ice, box) else 'uncertain'
    return 'uncertain' if near_ice(ice, box) else 'dropped'


def run(args, log):
    from ultralytics import YOLO

    work = os.path.join(args.data, 'work')
    frames_dir = os.path.join(work, 'frames')
    out_dir = os.path.join(work, 'labels', 'draft')
    os.makedirs(out_dir, exist_ok=True)
    weights = args.weights or os.path.join(work, 'models', 'HockeyAI_model_weight.pt')
    if not os.path.exists(weights):
        os.makedirs(os.path.dirname(weights), exist_ok=True)
        log('Downloading HockeyAI weights...')
        urllib.request.urlretrieve(WEIGHTS_URL, weights)
    teacher = YOLO(weights)
    names = {i: n.lower() for i, n in teacher.names.items()}

    with open(os.path.join(frames_dir, 'manifest.csv')) as f:
        manifest = list(csv.DictReader(f))
    review = []
    for i, row in enumerate(manifest):
        draft = os.path.join(out_dir, os.path.splitext(row['frame'])[0] + '.json')
        if os.path.exists(draft):   # already labelled: keep it (Label Studio tasks may show it)
            with open(draft) as f:
                old = json.load(f)
            review.append({'frame': row['frame'], 'game': row['game'], 'kind': row['kind'],
                           'kept': len(old['kept']), 'uncertain': len(old['uncertain']),
                           'dropped': len(old['dropped']), 'doubt': old['doubt']})
            continue
        path = os.path.join(frames_dir, row['frame'])
        image = cv2.imread(path)
        result = teacher.predict(image, imgsz=1280, conf=MIN_CONF, device='mps', verbose=False)[0]
        ice = ice_mask(image)
        boxes = {'kept': [], 'uncertain': [], 'dropped': []}
        for cls_id, conf, xywhn in zip(result.boxes.cls.tolist(), result.boxes.conf.tolist(),
                                       result.boxes.xywhn.tolist()):
            cls = TEACHER_MAP.get(names[int(cls_id)])
            if cls is None:
                continue
            verdict = classify(cls, conf, xywhn, ice)
            boxes[verdict].append({'cls': cls, 'conf': round(conf, 3),
                                   'xywh': [round(v, 5) for v in xywhn]})
        goalies = [b for b in boxes['kept'] if b['cls'] == 1]
        if len(goalies) > 2:   # at most two goalies; keep the most confident
            goalies.sort(key=lambda b: -b['conf'])
            for b in goalies[2:]:
                boxes['kept'].remove(b)
                boxes['uncertain'].append(b)
        doubt = len(boxes['uncertain']) + 0.5 * len(boxes['dropped'])
        with open(draft, 'w') as f:
            json.dump({'frame': row['frame'], 'kept': boxes['kept'], 'uncertain': boxes['uncertain'],
                       'dropped': boxes['dropped'], 'doubt': doubt}, f)
        review.append({'frame': row['frame'], 'game': row['game'], 'kind': row['kind'],
                       'kept': len(boxes['kept']), 'uncertain': len(boxes['uncertain']),
                       'dropped': len(boxes['dropped']), 'doubt': doubt})
        if i % 50 == 0:
            log('prelabel: %d/%d' % (i, len(manifest)))
    review.sort(key=lambda r: -r['doubt'])
    with open(os.path.join(work, 'labels', 'review.csv'), 'w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(review[0]))
        writer.writeheader()
        writer.writerows(review)
    log('Draft labels for %d frames; most doubtful listed in labels/review.csv' % len(review))
