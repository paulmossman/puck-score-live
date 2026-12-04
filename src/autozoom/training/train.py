"""Train the detector on work/dataset and export it to ONNX.

Starts from a small COCO-pretrained Ultralytics model, trains on the Mac's GPU
(MPS) when available, and exports a 16:9 ONNX model (544x960 input) to
work/models/autozoom-detector.onnx. To ship it, publish it as a Release and
update the pin in src/autozoom/model.py.
"""

import os
import shutil


def run(args, log):
    import torch
    from ultralytics import YOLO

    work = os.path.abspath(os.path.join(args.data, 'work'))
    device = 'mps' if torch.backends.mps.is_available() else 'cpu'
    model = YOLO(args.model)
    model.train(data=os.path.join(work, 'dataset', 'data.yaml'), epochs=args.epochs, imgsz=args.imgsz,
                batch=args.batch, device=device, project=os.path.join(work, 'runs'), name='detector',
                exist_ok=True, patience=20, workers=4, plots=True, verbose=False)
    best = os.path.join(work, 'runs', 'detector', 'weights', 'best.pt')
    trained = YOLO(best)
    metrics = trained.val(data=os.path.join(work, 'dataset', 'data.yaml'), imgsz=args.imgsz,
                          device=device, verbose=False, plots=False)
    log('Validation (test game, against draft labels): mAP50 %.3f, mAP50-95 %.3f' % (
        metrics.box.map50, metrics.box.map))
    exported = trained.export(format='onnx', imgsz=[544, 960], simplify=True, opset=17)
    target = os.path.join(work, 'models', 'autozoom-detector.onnx')
    os.makedirs(os.path.dirname(target), exist_ok=True)
    shutil.copy(exported, target)
    log('Exported %s' % target)
