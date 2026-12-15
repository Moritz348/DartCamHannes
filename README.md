# DartCamHannes – automatic dart scorer

## Quick start (copy & paste)

Every grey box has a copy button on the right (on GitHub). `<ID>` = the number of your DartCam container
on Proxmox (e.g. `103`).

### 1. Install DartCam on a Windows PC

Open **PowerShell** (Windows key → type `PowerShell` → Enter) and paste:

```powershell
irm https://raw.githubusercontent.com/Moritz348/DartCamHannes/main/install.ps1 | iex
```

It installs Python if needed, the game into `%LOCALAPPDATA%\DartCamHannes`, its packages (a few minutes – PyTorch
is big) and a **DartCam** shortcut on the desktop. Running it again repairs / updates the installation.

If PowerShell says *running scripts is disabled*, paste this once and then the line above again:

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

### 2. Storage server on Proxmox (once)

In the Proxmox web page: your node → **Shell**, paste and answer the questions (Enter = default):

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/Moritz348/DartCamHannes/main/proxmox/dartcam-lxc.sh)"
```

It creates a container with Tailscale and the DartCam server and prints the **address** and the **access key**.
Tailscale: paste an auth key (login.tailscale.com → Settings → Keys) or open the printed link – and wait until the
script is finished.

Show the address and the access key again later:

```bash
pct exec <ID> -- sh -c '. /etc/dartcam/server.env; echo "Address(es): $(tailscale ip -4), $(hostname -I | cut -d" " -f1)"; echo "Access key:  $DARTCAM_TOKEN"; echo "Server: $(systemctl is-active dartcam)"'
```

### 3. Connect each PC to the server

In DartCam: **Settings → Server (Proxmox)** → paste the address(es) and the access key → *Test connection* →
**Save**. Leave *This PC* empty. Away from home the PC also needs [Tailscale](https://tailscale.com/download)
(same account).

### Server web page

Open `http://<server address>:8765` in any browser (phone too) – or in DartCam: Settings → Server →
*Open server page* (puts the access key in the clipboard for the one-time login). It shows the status, every PC
(last sync, game version, games, photos, space), the free disk space, a **Check GitHub now** button, the
statistics of all PCs together (click a player; `#player=Name` links straight to one), the last games, the
problem reports with their pictures and a backup download of all games.

### 4. Cameras

Settings → Cameras: the camera address (e.g. `http://192.168.0.126:8080/video`). In a game press **F12** and
click the 20 once.

### Handy commands

| what | where | command |
|---|---|---|
| update the game | DartCam | Settings → Updates → *Check for updates* → *Install update* → *Restart* |
| is Tailscale logged in? | Proxmox shell | `pct exec <ID> -- tailscale status` |
| log Tailscale in again | Proxmox shell | `pct exec <ID> -- tailscale up --hostname=dartcam` |
| server log | Proxmox shell | `pct exec <ID> -- journalctl -u dartcam -n 50` |
| update the server by hand | Proxmox shell | `pct exec <ID> -- /usr/local/bin/dartcam-update` |
| list the problem reports of all PCs | PC, in the game folder | `py reports.py` |
| download problem reports | PC, in the game folder | `py reports.py get all` |
| get deleted photos back from the server | PC, in the game folder | `py cloudsync.py restore` (or `restore 20261201` for one day) |
| run from the source code | PC, in the game folder | `pip install -r requirements.txt` then `py game.py` |

## How it works

* **Updates.** The newest commit on `main` is the newest version. With a server the PCs update from it (it keeps a
  copy of the newest GitHub commit, checked every 30 min and on every *Check for updates*); GitHub is only the
  fallback. Only program files are replaced: settings, calibration, `tuning.json`, `history.db`, `throwlog/`,
  `samples/` and the photos are never uploaded to GitHub (`.gitignore`) and never touched by an update
  (`updater.py`). A git checkout (developer copy) is updated with `git pull` instead.
* **The server updates itself:** when a new version changes `proxmox/dartcam_server.py`, the server installs it
  (only if it compiles; the old one stays as `dartcam_server.py.bak`) and restarts.
* **Games + photos.** Every 2 minutes each PC sends its games (`history.db`) and new photos (`throwlog/`) to
  `/opt/dartcam/data/<PC name>/` in the container (plus one copy of `history.db` per day in `versions/`).
  Everything also stays on the PC; without the server the game works the same.
* **Old photos off the PC:** Settings → Server → *Photos*: keep all, or delete them from this PC after 7 / 30 /
  90 days. Only photos the server has (same size, checked in the same sync) are deleted – never the problem
  reports or the logs. `py cloudsync.py restore` brings them back (e.g. to label old throws).
* **Several addresses** (commas): the Tailscale IP / name and the IP at home, e.g. `dartcam, 192.168.0.50` – the
  one that answers is used (`http://` and port 8765 are added).
* **All devices together:** every PC also gets the games and player names of the other PCs (each PC uploads only
  its own games). So the statistics, heatmaps and the player list are the same everywhere. A game of another PC
  that is deleted here is deleted on that PC too.
* **Problem reports** (F12 → ⚠ Report problem) go to the server right away. `py reports.py get <PC>/<time>`
  puts one into `throwlog/reports/<PC>_<time>/` – ready for `py evaluate.py --round …`.

## Using the game

Setup screen: players (every name is saved for good; type a few letters to search them, a new name is added with one tap), 301/501/701, double out, the cameras (1–4) and debug mode on/off.
A camera is an IP Webcam URL (`http://…:8080/video`), a webcam number (`0`) or a folder of
photos (`samples/replay`, for testing without a camera).

* **Normal view** – a big dartboard with the darts of the turn, the players and their scores.
  Click a dart box and then the right field on the board to correct a dart; click the board to
  add a dart that was not seen. Ctrl+Z undo, Ctrl+M miss, Ctrl+N next player.
* **Debug view (F12)** – every camera picture with its calibration, Calibrate / Set 20 per camera,
  the log, the turns, the Inspector (click a check id like `#014`) and *Report problem*.

* **Web view (phone / tablet / second screen)** – the game also serves itself in the local
  network. The address is shown at the top of the window (📱 `http://<this PC>:8000`); open it
  in any browser in the same Wi-Fi. It shows the board, the darts and the players and takes the
  same corrections (tap a dart box, then the field; Undo, Miss, Next player). It controls
  everything except the debug view: starting games and training, players, the statistics of all
  saved games (open / delete games, heatmaps; `#stats:Anna` opens a player directly), the cameras,
  the web view itself and all of Sound & caller (voices, which scores, test sounds – played on the
  PC) and 🔊 mute. Off:
  `"web": false` in settings.json, other port: `"web_port"`. The first time Windows asks
  whether Python may use the network – allow it for *private* networks.

* **Statistics** – every game and training session is saved for good in `history.db` (SQLite):
  every dart with its board position, every X01 visit, the final scores and stats. Saved again
  after every dart / correction / undo, so nothing is lost on a crash. The Statistics screen has an
  overview of all players (W–L, Ø 3-dart, best Ø, 180s, highest finish, best leg, hit rate) and,
  per player: X01 averages (3-dart, first 9, best game), checkout %, 180s / 140+ / 100+ / 60+,
  busts, best leg, finishes, a trend chart, results per mode, head to head and a heatmap of all
  their darts. Filters: all time, last 10 / 25 / 50 games, today, 7 / 30 / 365 days, per mode.
  Every old game can be opened again (heatmap + stats, "Again" replays it) or deleted.
* **Sound & caller** (Settings → Sound & caller, F9 or 🔊 in the game = mute) – a commentator
  calls the scores 0–180, "Bust", "Anna, you require 40", "Game shot and the leg / match",
  "Game on", in training every dart ("Treble twenty") and the next target. Everything can be
  switched on / off; which scores are called is a clickable 0–180 grid (presets: all, 100+, only
  180, …). Volume, pause between words, sound effects (dart click, hit / miss, bust, fanfare).
  Voices: `sounds/<name>/` – *Ryan* (British) and *Christoph* (German) are included; more are made
  on the Sound screen or with `python voicepack.py --voice en-IE-ConnorNeural --name Connor`
  (natural voices need the internet once; `--engine sapi` uses the offline Windows voices). Any
  clip can be replaced by your own recording with the same file name (e.g. `sounds/Ryan/180.mp3`).
  Needs `pip install pygame-ce edge-tts`.

The first time a camera is used you click once on the 20 in its picture (the game switches to
the debug view for that by itself). It is remembered as long as the camera does not move.

## More cameras = better scores

Every camera finds the darts on its own; `fusion.py` matches them on the board and combines
the positions. One camera is sharp *across* a dart but unsure *along* it – a second camera from
another side has its sure direction exactly there. Two cameras also see darts that hide behind
other darts. Best: 2–3 cameras spread around the board (e.g. left, right, top).

A camera whose stream runs late (its picture shows the board a second ago) would make one dart
count twice. The watcher waits up to `lag_wait` (2 s) for a camera that shows no change while
another shows a throw (live line: "waiting for cam 2 (late picture?)"). When a camera keeps
being late, the log says "Cam 2: picture runs … late – reconnecting the stream" and the stream
is opened again, which makes it live. Settings: `lag_wait`, `lag_change`, `lag_limit`,
`lag_checks` in the `watcher` part of `tuning.json`.

## Files

| file | what |
|---|---|
| `game.py` | the window (setup, normal view, debug view, inspector, problem reports) |
| `engine.py` | cameras, calibration jobs and the detection thread |
| `watcher.py` | when to look for darts; takeout / missed dart decisions (all cameras) |
| `fusion.py` | combines the darts of several cameras |
| `detection.py` | where is the new dart in one camera (image analysis + tip AI) |
| `dart_ai.py` | the tip AI (model in `dataset/tipnet.pt`) |
| `calibration.py` | board ↔ camera mapping (`calibration.json`, `calibration_cam2.json`, …) |
| `board.py`, `x01.py`, `modes.py` | board geometry / scoring, checkout table (game rules are in `modes.py`) |
| `camera.py` | camera / photo-folder sources |
| `history.py` | the database of all games (`history.db`) and the player statistics |
| `sound.py` | caller + sound effects (what is said when, playback with pygame-ce) |
| `voicepack.py` | makes caller voice packs (`sounds/<name>/0.mp3 … 180.mp3`, phrases) |
| `tuning.py`, `tuning.json` | detection settings you changed (`python tuning.py` lists all) |
| `evaluate.py` | accuracy test (run before and after every change of the detection) |
| `label_tips.py`, `train_tips.py` | mark true tips in logged throws, train the tip AI |
| `updater.py` | updates the game (from the Proxmox server, else GitHub) |
| `cloudsync.py` | sends games + photos to the server, brings in the games and names of the other PCs |
| `reports.py` | lists / downloads the problem reports of all PCs from the server |
| `install.ps1` | installs the game on a Windows PC from GitHub |
| `proxmox/dartcam-lxc.sh` | creates the server container on Proxmox (Tailscale + server) |
| `proxmox/dartcam_server.py` | the storage + update server in that container |
| `proxmox/admin.html` | the server's web page (the server takes it from the game copy) |

## Data

* `throwlog/` – pictures of every camera check (camera 1; other cameras in `throwlog/cam2`, …),
  `log.txt`, `app.log`, and `reports/` (from *Report problem*). Training material – keep it.
* `dataset/` – labelled throws + the trained tip AI.
* `history.db` – every game ever played (back it up to keep your statistics).
* `sounds/` – the caller voices and (optional) own effect sounds in `sounds/effects/`.
* `samples/` – test pictures: `photos` (calibration test), `pairs` (detection test),
  `replay` (play without a camera).

## Improving the detection

    python evaluate.py                       labelled throws
    python evaluate.py --test-only           only throws the AI never trained on
    python evaluate.py --round throwlog/reports/<folder> --noise 3    one real game
    python evaluate.py --set name=value      try a setting without changing tuning.json
    python evaluate.py --cam 2               labelled throws of camera 2
    python evaluate.py --model dataset/tipnet_new.pt    test a newly trained tip AI

A game with several cameras (`--round` of a report with `calibration_cam2.json`) shows every
camera alone and every fusion method. A hand-made `truth.json` in the report folder
(`{"015": ["12"], ...}`) overrides the turns as the truth.

Training the tip AI: `python label_tips.py` (camera 1) / `python label_tips.py --cam 2`, then
`python train_tips.py --out dataset/tipnet_new.pt`, compare with `--model`, and only then
replace `dataset/tipnet.pt`.
