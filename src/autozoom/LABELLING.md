# Correcting the detector's labels in Label Studio

The detector learns from boxes drawn around the people in frames from your
recordings. The first boxes are drafts from another model (HockeyAI), and some
are wrong or missing. Label Studio shows the drafts so you can correct them.
Your corrections are used in every training run from then on.

All of this stays on your computer. Label Studio runs in Docker, reachable only
from this machine, and reads the frames from `src/autozoom/training/data/work/`, which is
never committed: the frames show players, who are often minors.

## Start Label Studio

1. Start **Docker Desktop**, and wait until it says it's running.
2. In a terminal, from the repo root, run:

   ```
   docker compose -f src/autozoom/training/label-studio.compose.yml run --rm --service-ports label-studio
   ```

   It runs in that terminal. Leave the terminal open while you work.
3. Open **http://localhost:8080** once the terminal shows it's listening
   (about 20 seconds).

To stop it, press **Ctrl+C** in that terminal. The container is deleted when
it stops, but nothing is lost: the frames are read from `src/autozoom/training/data/work/`,
and the project, logins and corrections are kept in
`src/autozoom/training/data/work/review/ls-data/`. Run the same command next time.

## Log in

- Email: `labeller@example.com`
- Password: in `src/autozoom/training/data/work/review/ls-login.txt`

Open the **Auto-zoom labels** project and click **Label All Tasks**.

## What you'll see

250 frames from the games, the ones the draft model was least sure about:
150 from the first three games, then 100 from 11-29 and 12-02, each group
most doubtful first. Each opens with the draft boxes already drawn:

| Box | Meaning |
|---|---|
| Blue | player |
| Green | goalie |
| Red | referee or linesman |
| Grey ("unsure") | the draft model couldn't decide |

## What to do on each frame

1. **Every grey box:** change it to player, goalie or referee (select the
   box, then pick the label), or delete it if it isn't a person on the ice: a
   bench player, coach, spectator, sign, glass post or reflection.
2. **Check the coloured boxes.** Fix any wrong class, for example a player
   marked as a referee. Delete boxes on people who aren't on the ice.

   On the ice means skates on the ice. During line changes, a player on the
   bench or still climbing over the boards gets no box; one who has stepped
   onto the ice does. The same goes for anyone standing at the bench door.
   Many frames are from stoppages, not faceoffs: they matter just as much,
   because the auto-zoom watches who gathers where during a stoppage to frame
   the faceoff, and these crowded scenes are where on-ice and off-ice people
   get mixed up.
3. **Draw any missing boxes:** pick the label, then drag around the person.
   These are often missed:
   - far goalies in the net;
   - players hidden behind glass posts or each other, especially in corners;
   - players cut off by the edge of the frame.
4. **Box size:** helmet to skates, without the stick. If someone is partly
   hidden, box the part you can see.

   Many draft boxes stop a little short of the top of the helmet. Fix a box
   when it clearly cuts off the helmet or more; leave small gaps alone. The
   auto-zoom adds half a body height of margin around the players it frames,
   so a slightly short box makes no visible difference. Consistency matters
   more than precision: most of the training boxes are drafts that nobody
   reviews, so pixel-perfect adjustments here would mostly make these boxes
   differ from the rest. Fix a missing box or a wrong class before worrying
   about a box's edges.
5. Click **Submit** to save the frame and go to the next one. A frame isn't
   saved until you submit it.

| Key | Action |
|---|---|
| 1, 2, 3, 4 | pick player, goalie, referee, unsure |
| Backspace | delete the selected box |
| Cmd+Enter | submit |
| Scroll | zoom in (useful in crowded corners) |

You can stop at any time and carry on later. Even 30–50 frames help. A grey
box left in by mistake is harmless: it's left out of training.

## When you're done (or stopping for a while)

1. In the project, click **Export**, choose **JSON**, and export. The file
   usually goes to `~/Downloads`.
2. Bring the corrections in, rebuild the dataset and train (the training
   takes many hours, so run it overnight):

   ```
   M=".venv-autozoom/bin/python -m src.autozoom.training"
   $M review-import ~/Downloads/<exported file>.json
   $M dataset
   $M train
   ```

   `review-import` writes `src/autozoom/training/data/work/labels/corrected/<frame>.json`
   (the drafts are kept). `dataset` uses the corrected labels in place of the
   drafts from then on.
3. Re-render the feedback clips with the new model to compare:

   ```
   $M clips --model src/autozoom/training/data/work/models/autozoom-detector.onnx --tag <new name>
   ```

   To ship it, publish it as the next `detector-v<N>` Release and update the
   pin in `src/autozoom/model.py` (see the README).

4. Optional next round: `$M review-export --count 150` lists the frames the
   new model is least sure about. Import `src/autozoom/training/data/work/review/tasks.json`
   into the project (Import), then correct those the same way.

## Adding a new game

Put the recordings in `src/autozoom/training/data/raw/<game>.MOV` and
`.../youtube/<game>.mp4`, and add the game to `TRAIN_GAMES` in
`src/autozoom/training/__main__.py`. Then:

```
$M timeline <game>
$M align <game>
$M frames
$M prelabel
$M review-export --count 50 --games <game> --out tasks-<game>.json
```

`frames` and `prelabel` leave the existing frames and drafts as they are, so
the tasks already in the project still match. Import
`src/autozoom/training/data/work/review/tasks-<game>.json` into the project
(Import); the new frames go after the existing ones.

## Setting up Label Studio from scratch (only if `ls-data/` is lost)

Start it with a password for the login `labeller@localhost` (it's only used
when `ls-data/` is empty):

```
LABEL_STUDIO_PASSWORD='<choose one>' docker compose -f src/autozoom/training/label-studio.compose.yml run --rm --service-ports label-studio
```

Log in with that, then:

1. **Create Project**, named "Auto-zoom labels".
2. **Labeling Setup → Code:** paste the contents of
   `src/autozoom/training/data/work/review/label-config.xml`.
3. **Settings → Cloud Storage → Add Source Storage → Local files**, path
   `/label-studio/files/frames`. Save it, but don't sync it.
4. **Settings → Annotation:** turn on "Use predictions to prelabel tasks"
   and choose the `draft` predictions.
5. **Import** `src/autozoom/training/data/work/review/tasks.json`, then
   each `tasks-<games>.json` beside it (games added later).
