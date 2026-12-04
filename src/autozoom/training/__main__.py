"""Auto-zoom training tools.

Run from the repo root with the training venv:
    .venv-autozoom/bin/python -m src.autozoom.training <command> ...

Commands:
    timeline GAME...   read clock/phase from the stream recordings
    align GAME...      find each stream recording's offset into its raw recording
    frames             pick and extract training frames from the raw recordings
    prelabel           draft labels for those frames with the HockeyAI model
    dataset            build the YOLO dataset (draft/corrected labels + HockeyAI's)
    train              train the detector and export it to ONNX
    render GAME...     render auto-zoom debug videos
    clips              re-render the feedback clips (work/clips.csv), before vs after
    demo VIDEO EVENTS  raw video above auto-zoom, play stop/start from EVENTS
    review-export      hand the most doubtful frames to Label Studio
    review-import FILE bring Label Studio's corrections back

Data lives under --data (default: src/autozoom/training/data/), which has raw/<game>.MOV,
youtube/<game>.mp4, and work/ for everything generated. Generated files can
show people (players, spectators): keep them out of git.
"""

import argparse
import os
import sys

DEFAULT_DATA = os.path.relpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data'))
TRAIN_GAMES = ['11-21', '11-23', '11-29', '12-02']
TEST_GAMES = ['11-15']


def paths(data, game):
    return {
        'raw': _find(os.path.join(data, 'raw'), game),
        'stream': _find(os.path.join(data, 'youtube'), game),
        'timeline': os.path.join(data, 'work', 'timeline', game + '.json'),
        'align': os.path.join(data, 'work', 'align', game + '.json'),
    }


def _find(folder, game):
    if not os.path.isdir(folder):
        return None
    for name in sorted(os.listdir(folder)):
        if os.path.splitext(name)[0] == game:
            return os.path.join(folder, name)
    return None


def az_default_faceoff_zoom():
    from ..zoom import Settings
    return Settings.faceoff_zoom


def az_default_smoothing():
    from ..lookahead import SMOOTHING
    return SMOOTHING


def log(message):
    print(message, file=sys.stderr, flush=True)


def main():
    p = argparse.ArgumentParser(prog='python -m src.autozoom.training',
                                description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--data', default=DEFAULT_DATA)
    sub = p.add_subparsers(dest='command', required=True)
    for name in ('timeline', 'align', 'render'):
        s = sub.add_parser(name)
        s.add_argument('games', nargs='*', default=TRAIN_GAMES + TEST_GAMES)
        if name == 'render':
            s.add_argument('--model', default=None, help='ONNX model (default: the pinned release, see src/autozoom/model.py)')
            s.add_argument('--start', type=float, default=None, help='raw seconds; default: Period 1')
            s.add_argument('--duration', type=float, default=None)
            s.add_argument('--suffix', default='')
            s.add_argument('--lookahead', type=float, default=0.0,
                           help='seconds the auto-zoom may look ahead (the stream delay); 0: none')
            s.add_argument('--preroll', type=float, default=0.0,
                           help='seconds analysed before --start but not rendered (to warm up tracking)')
    s = sub.add_parser('frames')
    s.add_argument('--per-game', type=int, default=250)
    s = sub.add_parser('prelabel')
    s.add_argument('--weights', default=None, help='HockeyAI .pt (downloaded if missing)')
    sub.add_parser('dataset')
    s = sub.add_parser('train')
    s.add_argument('--model', default='yolo11n.pt')
    s.add_argument('--epochs', type=int, default=60)
    s.add_argument('--imgsz', type=int, default=960)
    s.add_argument('--batch', type=int, default=8)
    s = sub.add_parser('clips')
    s.add_argument('--model', default=None, help='ONNX model (default: the pinned release, see src/autozoom/model.py)')
    s.add_argument('--lookahead', type=float, default=3.0)
    s.add_argument('--tag', default='new', help='names this round in the output files')
    s.add_argument('--only', type=int, nargs='*', help='clip numbers (default: all)')
    s.add_argument('--replan', action='store_true',
                   help="reuse the saved auto-zoom steps; only re-run the look-ahead plan (after lookahead.py changes)")
    s = sub.add_parser('demo', help='raw video above auto-zoom, with play stop/start from a file')
    s.add_argument('video')
    s.add_argument('events', help='text file of "m:ss: Play starts" / "m:ss: Play stops" lines')
    s.add_argument('--model', default=None, help='ONNX model (default: the pinned release, see src/autozoom/model.py)')
    s.add_argument('--lookahead', type=float, default=3.0)
    s.add_argument('--faceoff-zoom', choices=['confident', 'gradual'], default=az_default_faceoff_zoom(),
                   help="in a stoppage: 'confident' stays zoomed out until the faceoff is clearly about to "
                        "happen; 'gradual' (earlier behaviour) zooms in as players gather")
    s.add_argument('--smoothing', choices=['steady', 'responsive'], default=az_default_smoothing(),
                   help="how smoothly to follow: 'steady' or 'responsive' (the earlier smoothing)")
    s.add_argument('--replan', action='store_true',
                   help="reuse the saved auto-zoom steps; only re-run the smoothing and the render")
    s = sub.add_parser('review-export')
    s.add_argument('--count', type=int, default=150)
    s.add_argument('--games', nargs='*', help='only frames from these games (default: all)')
    s.add_argument('--out', default='tasks.json', help='file name in work/review/ (another name adds tasks to a project)')
    s = sub.add_parser('review-import')
    s.add_argument('export_file')
    args = p.parse_args()

    if args.command == 'timeline':
        from . import timeline
        for game in args.games:
            pth = paths(args.data, game)
            os.makedirs(os.path.dirname(pth['timeline']), exist_ok=True)
            tl = timeline.extract(pth['stream'], progress=log)
            timeline.save(tl, pth['timeline'])
            log('%s: %d clock-running segments, phases %s' % (
                game, len(tl['clock_running']), [ph[2] for ph in tl['phases']]))
    elif args.command == 'align':
        from . import align
        for game in args.games:
            pth = paths(args.data, game)
            os.makedirs(os.path.dirname(pth['align']), exist_ok=True)
            result = align.align(pth['raw'], pth['stream'], progress=log,
                                 cache_prefix=os.path.splitext(pth['align'])[0])
            align.save(result, pth['align'])
            log('%s: offsets %s' % (game, result['offsets']))
    elif args.command == 'frames':
        from . import frames
        frames.run(args, paths, TRAIN_GAMES + TEST_GAMES, log)
    elif args.command == 'prelabel':
        from . import prelabel
        prelabel.run(args, log)
    elif args.command == 'dataset':
        from . import dataset
        dataset.run(args, TRAIN_GAMES, TEST_GAMES, log)
    elif args.command == 'train':
        from . import train
        train.run(args, log)
    elif args.command == 'review-export':
        from . import review
        review.export(args.data, args.count, log, games=args.games, out_name=args.out)
    elif args.command == 'review-import':
        from . import review
        review.import_export(args.data, args.export_file, log)
    elif args.command == 'demo':
        from . import demo
        demo.run(args, log)
    elif args.command == 'clips':
        from . import clips
        clips.run(args, paths, log)
    elif args.command == 'render':
        from . import render
        for game in args.games:
            render.run(args, game, paths(args.data, game), log)


if __name__ == '__main__':
    main()
