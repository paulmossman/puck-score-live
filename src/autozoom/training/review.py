"""Hand the doubtful frames to Label Studio, and bring the corrections back.

export: the N most doubtful frames (work/labels/review.csv) become Label Studio
        tasks with the draft boxes pre-filled: kept boxes as their class,
        uncertain ones as "unsure" so they stand out. Writes
        work/review/tasks.json and work/review/label-config.xml.
import: a Label Studio JSON export -> work/labels/corrected/<frame>.json.
        "unsure" boxes left in are treated as uncertain (greyed out in training).

Label Studio serves the images from work/frames as local files: start it with
    LABEL_STUDIO_LOCAL_FILES_SERVING_ENABLED=true \
    LABEL_STUDIO_LOCAL_FILES_DOCUMENT_ROOT=<absolute path to training-data/work> label-studio
and add a "Local files" storage with path <...>/work/frames (don't sync it:
the tasks file already points at the images).
"""

import csv
import json
import os

from .prelabel import CLASSES

UNSURE = 'unsure'
CONFIG = '''<View>
  <Image name="image" value="$image" zoom="true" zoomControl="true"/>
  <RectangleLabels name="label" toName="image">
    <Label value="player" background="#2563eb"/>
    <Label value="goalie" background="#16a34a"/>
    <Label value="referee" background="#dc2626"/>
    <Label value="unsure" background="#9ca3af"/>
  </RectangleLabels>
</View>
'''


def _region(box, label, width=1920, height=1080):
    cx, cy, w, h = box['xywh']
    return {'type': 'rectanglelabels', 'from_name': 'label', 'to_name': 'image',
            'original_width': width, 'original_height': height,
            'value': {'x': (cx - w / 2) * 100, 'y': (cy - h / 2) * 100, 'width': w * 100,
                      'height': h * 100, 'rotation': 0, 'rectanglelabels': [label]}}


def export(data, count, log):
    work = os.path.join(data, 'work')
    with open(os.path.join(work, 'labels', 'review.csv')) as f:
        rows = list(csv.DictReader(f))[:count]
    tasks = []
    for row in rows:
        stem = os.path.splitext(row['frame'])[0]
        with open(os.path.join(work, 'labels', 'draft', stem + '.json')) as f:
            labels = json.load(f)
        result = [_region(b, CLASSES[b['cls']]) for b in labels['kept']]
        result += [_region(b, UNSURE) for b in labels['uncertain']]
        tasks.append({'data': {'image': '/data/local-files/?d=frames/' + row['frame'], 'frame': row['frame']},
                      'predictions': [{'model_version': 'draft', 'result': result}]})
    out = os.path.join(work, 'review')
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, 'tasks.json'), 'w') as f:
        json.dump(tasks, f)
    with open(os.path.join(out, 'label-config.xml'), 'w') as f:
        f.write(CONFIG)
    log('Wrote %d tasks to %s' % (len(tasks), out))


def import_export(data, export_path, log):
    work = os.path.join(data, 'work')
    out = os.path.join(work, 'labels', 'corrected')
    os.makedirs(out, exist_ok=True)
    with open(export_path) as f:
        tasks = json.load(f)
    written = 0
    for task in tasks:
        frame = task['data'].get('frame') or os.path.basename(task['data']['image'].split('d=')[-1])
        annotations = [a for a in task.get('annotations', []) if not a.get('was_cancelled')]
        if not annotations:
            continue
        kept, uncertain = [], []
        for region in annotations[-1]['result']:
            v = region.get('value', {})
            if not v.get('rectanglelabels'):
                continue
            label = v['rectanglelabels'][0]
            box = {'xywh': [(v['x'] + v['width'] / 2) / 100, (v['y'] + v['height'] / 2) / 100,
                            v['width'] / 100, v['height'] / 100], 'conf': 1.0}
            if label == UNSURE:
                box['cls'] = 0
                uncertain.append(box)
            else:
                box['cls'] = CLASSES.index(label)
                kept.append(box)
        with open(os.path.join(out, os.path.splitext(frame)[0] + '.json'), 'w') as f:
            json.dump({'frame': frame, 'kept': kept, 'uncertain': uncertain, 'dropped': [], 'doubt': 0}, f)
        written += 1
    log('Wrote %d corrected label files to %s' % (written, out))
