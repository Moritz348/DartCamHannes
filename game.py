"""
game.py - automatic dart scoring with one or more cameras.

    python game.py                       (cameras from the settings screen)
    python game.py --source 0            (USB webcam 0)
    python game.py --source "http://192.168.0.126:8080/video,1"   (two cameras)
    python game.py --source samples/replay                         (replay a folder of photos)
    python game.py --players "Anna,Ben" --start 501               (skips the menu: X01 right away)

The window
----------
* Main menu: Play (X01, Around the Clock, Shanghai), Training (doubles, Bob's 27, 100 darts at a
  target, checkout trainer), Statistics (every game ever played - history.py / history.db), Players,
  Settings (cameras, sound & caller, debug mode, web view). Keys: 1-5 / arrows + Enter, Esc = back.
* Sound: a caller voice (sound.py, voice packs in sounds/ made by voicepack.py) - F9 / 🔊 = mute.
* Mode screens are built from modes.MODES (title, description, OPTIONS of every mode).
* Game screen: big dartboard with the darts of the turn and the current target field glowing,
  player cards, the 3 dart boxes, the hint line (checkout / "Hit 14"), Undo / Miss / Next.
* After a training session: a summary with a heatmap over the board and the stats.

Throwing
--------
1. The first time a camera is used you click once on the 20 in its picture.
2. Throw. Every dart is detected and scored when the board is still again.
3. After the turn pull the darts out - the next player is up automatically.

If something is detected wrong:
    * click on the dart box to select it, then click the right field on the dartboard
    * click on the dartboard (or, in debug mode, into a camera picture) to add a dart by hand
    * Undo (Ctrl+Z) takes back one step, Miss (Ctrl+M) adds a 0, Next player (Ctrl+N)

Debugging (F12)
---------------
    * every camera check gets an id (#014): in the log, under the dart boxes and in "Turns";
      the pictures are in throwlog/ (camera 1) and throwlog/cam2, cam3, ... (other cameras)
    * click an id -> Inspector: before / after / difference / mask of every camera
    * "Report problem" saves everything into throwlog/reports/<time>/ and copies the path
    * the full log of every session is in throwlog/app.log
"""
import argparse
import contextlib
import collections
import copy
import json
import math
import os
import platform
import queue
import subprocess
import sys
import textwrap
import threading
import time
import traceback
import tkinter as tk
from tkinter import filedialog
from urllib.parse import quote

import cv2 as cv
import customtkinter as ctk
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageTk

import board
from board import Hit, RINGS, SECTORS
import tuning
from detection import DartDetector
from engine import DartEngine, MAX_CAMERAS
from webview import WebView

try:                                   # game modes (modes.py) and heatmap maths (stats.py)
    import modes
    MODES_ERROR = None
except Exception:                      # the window still opens and says what is wrong
    modes = None
    MODES_ERROR = traceback.format_exc()
try:
    import stats
    STATS_ERROR = None
except Exception:
    stats = None
    STATS_ERROR = traceback.format_exc()
try:                                   # the database of all games (history.py) - the window works without it
    import history
    HISTORY_ERROR = None
except Exception:
    history = None
    HISTORY_ERROR = traceback.format_exc()
try:                                   # updates from GitHub (updater.py) - Settings → Updates
    import updater
except Exception:
    updater = None
try:                                   # games + photos to the Proxmox server (cloudsync.py) - Settings → Server
    import cloudsync
except Exception:
    cloudsync = None
try:                                   # caller voice + effects (sound.py, voicepack.py) - silent without them
    import sound
    import voicepack
    SOUND_ERROR = None
except Exception:
    sound = voicepack = None
    SOUND_ERROR = traceback.format_exc()

HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(HERE, "settings.json")
LOG_DIR = os.path.join(HERE, "throwlog")
APP_LOG = os.path.join(LOG_DIR, "app.log")
REPORT_DIR = os.path.join(LOG_DIR, "reports")
DEFAULT_SETTINGS = {"sources": ["http://192.168.0.126:8080/video"], "players": ["Player 1", "Player 2"],
                    "start": 501, "double_out": True, "debug": False, "web": True, "web_port": 8000,
                    "mode_options": {}, "chosen": {}, "last_mode": {}, "sound": {}}
WEB_COLORS = {"info": "#f2f2f2", "ok": "#8bd17c", "warn": "#ffb74d", "error": "#ff6b6b", "dim": "#b3b3b3"}

# Settings → Server: how long photos stay on this PC once they are on the server (cloudsync.prune_photos)
KEEP_PHOTOS = [("Keep all photos on this PC", 0), ("Delete from this PC after 7 days (on the server)", 7),
               ("Delete from this PC after 30 days (on the server)", 30),
               ("Delete from this PC after 90 days (on the server)", 90)]
CLOSE_CALL_MM = 2.0      # a dart closer than this to a wire is marked as a close call
KEEP_FRAMES = 6           # the newest checks keep their pictures in memory (older: from the files)
STALL_SECONDS = 2.0       # no new camera frame for this long -> "camera stalled"
MAX_PLAYERS = 8           # players in one game
MAX_ROSTER = 500          # saved names
HEAT_EXTENT = getattr(stats, "EXTENT", 1.22)   # heatmap pictures: the board from -EXTENT .. EXTENT

# ---- the look (the web page in web/ uses the same colours)
BG = "#111318"
PANEL = "#181b21"
CARD = "#21252c"
CARD_HI = "#2a2f38"
LINE = "#2f3540"
TEXT = "#eef1f5"
DIM = "#8b93a1"
FAINT = "#5b626e"
ACCENT = "#4caf50"
ACCENT_HI = "#8be08f"
ACCENT_DARK = "#2e7d32"
ACCENT_BG = "#1b2a1f"
BLUE = "#3d8bfd"
BLUE_DARK = "#1f5fbf"
GOLD = "#ffd400"
GOLD_DIM = "#6e5f10"
RED = "#ef5350"
RED_DARK = "#8e2b2b"
ORANGE = "#ffb74d"
BOX = "#353b45"           # a dart box with a dart
BOX_EMPTY = "#262a31"     # an empty dart box
CYAN = "#7fd6ff"
LOG_COLORS = {"info": "#d0d0d0", "ok": "#8bd17c", "warn": "#ffb74d", "error": "#ff6b6b",
              "detect": "#7fd6ff", "game": "#c9a0ff", "dim": "#8a8a8a", "detail": "#b0b0b0"}
STATUS_COLORS = {"info": TEXT, "ok": "#8bd17c", "warn": "#ffb74d", "error": "#ff6b6b",
                 "dim": "gray70"}
SOURCE_NAMES = {"typed": "typed", "board": "board click", "camera": "camera click",
                "miss": "miss button", "auto": "auto"}
FONT = "Segoe UI"
TOAST_EVENTS = {"180": GOLD, "leg_won": ACCENT, "set_won": ACCENT, "game_won": GOLD, "checkout": ACCENT,
                "finished": ACCENT, "high_score": CYAN}


# ============================================================================
# Small helpers
# ============================================================================

def calib_is_weak(cal):
    q = (cal.quality or {}) if cal is not None else {}
    return q.get("rings_found", 6) < 6 or q.get("ring_error_mm", 0) > 1.5 or q.get("match", 1) < 0.35


def dart_record(d):
    """Everything known about one detected dart, as plain data (for the log / inspector / report)."""
    bx, by = d.board_xy if d.board_xy is not None else (None, None)
    return {"label": d.hit.label if d.hit is not None else "?",
            "tip": tuple(d.tip), "flight": tuple(d.flight),
            "tip_detector": d.tip_detector, "ai_tip": d.ai_tip, "ai_conf": d.ai_conf,
            "ai_p_none": d.ai_p_none, "ai_used": d.ai_used,
            "board": None if bx is None else (bx, by),
            "edge_mm": None if bx is None else board.boundary_distance_mm(bx, by),
            "strength": d.strength, "length": d.length, "has_flight": d.has_flight,
            "ai_searched": d.ai_searched, "ai_found_by_search": d.ai_found_by_search, "weak": d.weak,
            "cam": getattr(d, "cam", 0),
            "views": [(c, lab) for c, lab, _ in getattr(d, "views", None) or []]}


def describe_dart(r):
    parts = [f"{r['label']:>4}"]
    if len(r.get("views") or []) > 1:
        parts.append("cameras " + " ".join(f"{c + 1}:{lab}" for c, lab in r["views"]) + " -> combined")
    parts.append(f"tip (cam {r.get('cam', 0) + 1}) ({r['tip'][0]:.0f},{r['tip'][1]:.0f})")
    if r["board"] is not None:
        bx, by = r["board"]
        parts.append(f"r={math.hypot(bx, by) * board.BOARD_RADIUS_MM:.0f} mm, "
                     f"angle {board.angle_of(bx, by):.1f} deg")
    if r["edge_mm"] is not None:
        parts.append(f"{r['edge_mm']:.1f} mm from a wire" + ("  <-- CLOSE CALL" if r["edge_mm"] < CLOSE_CALL_MM
                                                              else ""))
    if r["ai_conf"] is not None:
        moved = math.dist(r["ai_tip"], r["tip_detector"]) if r["ai_tip"] and r["tip_detector"] else 0.0
        parts.append(f"AI {'moved the tip %.1f px' % moved if r['ai_used'] else 'NOT used (unsure)'}"
                     f" (conf {r['ai_conf']:.2f}, no-tip {r['ai_p_none']:.2f})")
    else:
        parts.append("no AI")
    if r.get("ai_found_by_search"):
        parts.append("tip FOUND BY AI SEARCH along the dart (the detector's tip was rejected)")
    elif r.get("ai_searched"):
        parts.append("AI searched along the dart, found nothing")
    if r.get("weak"):
        parts.append("weak trace, kept because the AI confirmed it")
    parts.append("flight seen" if r["has_flight"] else "NO flight seen (shaft only)")
    parts.append(f"strength {r['strength']:.0f}, length {r['length']:.0f} px")
    return " | ".join(parts)


def fmt_hit(h):
    s = f"{h.fixed_from}->{h.label}" if h.fixed_from else h.label
    tag = h.det_id or SOURCE_NAMES.get(h.source, h.source or "?")
    if h.det_id and h.source not in ("auto", ""):
        tag += " " + SOURCE_NAMES.get(h.source, h.source)
    return f"{s} [{tag}]"


def open_in_explorer(path):
    try:
        if sys.platform.startswith("win"):
            if os.path.isfile(path):
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
            else:
                os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception:
        pass


def fit_image(img, w, h):
    """Resize img to fit into w x h (keeps the aspect ratio). Returns (img, scale)."""
    ih, iw = img.shape[:2]
    s = min(w / iw, h / ih)
    out = cv.resize(img, (max(1, int(iw * s)), max(1, int(ih * s))),
                    interpolation=cv.INTER_AREA if s < 1 else cv.INTER_LINEAR)
    return out, s


def text_box(master, height):
    """Dark read-only tk.Text with a scrollbar (tk.Text: tags / clickable links work reliably)."""
    frame = ctk.CTkFrame(master, fg_color="transparent")
    t = tk.Text(frame, height=height, bg="#141414", fg="#d0d0d0", insertbackground="white",
                font=("Consolas", 10), wrap="word", relief="flat", padx=6, pady=4,
                state="disabled", cursor="arrow")
    sb = ctk.CTkScrollbar(frame, command=t.yview)
    t.configure(yscrollcommand=sb.set)
    sb.pack(side="right", fill="y")
    t.pack(side="left", fill="both", expand=True)
    for k, c in LOG_COLORS.items():
        t.tag_configure(k, foreground=c)
    t.tag_configure("link", foreground="#4fc3f7", underline=True)
    t.tag_configure("bold", font=("Consolas", 10, "bold"))
    return frame, t


def load_settings():
    s = copy.deepcopy(DEFAULT_SETTINGS)
    problem = None
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            s.update(json.load(f))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        problem = f"settings.json could not be read ({e}) - using the defaults"
    # older settings files: one camera in "source", the debug panel in "debug_panel"
    if "source" in s:
        old = s.pop("source")
        if old and not s.get("sources_set"):
            s["sources"] = [old]
    s.pop("sources_set", None)
    if "debug_panel" in s:
        s["debug"] = bool(s.pop("debug_panel"))
    s["sources"] = [str(x) for x in (s.get("sources") or []) if str(x).strip()] or list(DEFAULT_SETTINGS["sources"])
    return s, problem



def mix(c1, c2, t):
    """Colour between two '#rrggbb' colours (t = 0 -> c1, 1 -> c2)."""
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    t = max(0.0, min(1.0, t))
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(a, b))


def ease(t):
    """Ease-out (fast start, soft end) for the small animations."""
    return 1.0 - (1.0 - t) ** 3


def stop_animation(widget, key):
    job = widget.__dict__.get("_anim_jobs", {}).pop(key, None)
    if job is not None:
        try:
            widget.after_cancel(job)
        except (tk.TclError, ValueError):
            pass


def animate(widget, key, fn, steps=6, interval=30, done=None):
    """Call fn(t) for t = 0 .. 1 in `steps` frames with after() - a newer animation with the same
    key on the same widget replaces the old one. Cheap: a handful of frames, no threads."""
    jobs = widget.__dict__.setdefault("_anim_jobs", {})
    old = jobs.pop(key, None)
    if old is not None:
        try:
            widget.after_cancel(old)
        except (tk.TclError, ValueError):
            pass

    def step(i):
        jobs.pop(key, None)
        try:
            if not widget.winfo_exists():
                return
            fn(ease(i / steps))
        except tk.TclError:
            return
        if i < steps:
            jobs[key] = widget.after(interval, step, i + 1)
        elif done is not None:
            done()
    step(0)


def fmt_value(v):
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, float):
        return f"{v:.1f}" if abs(v) < 1000 else f"{v:.0f}"
    if isinstance(v, (list, tuple)):
        return " ".join(fmt_value(x) for x in v)
    return str(v)


def nice_key(k):
    k = str(k).replace("_", " ")
    return k[:1].upper() + k[1:]


def name_of(x):
    """A player given as a name, an index or an object with .name -> the name (or None)."""
    if x is None:
        return None
    if isinstance(x, str):
        return x
    return getattr(x, "name", None) or str(x)


def field_parts(label):
    """The board areas of a field label ("D16", "T20", "7", "S7", "25", "BULL") as a list of
    (r0, r1, a0, a1) in board units / degrees; a0 = a1 = None is a full ring. [] if unknown.
    A plain number ("7") is the whole number (single, double and triple)."""
    if not label:
        return []
    t = str(label).strip().upper()
    if t in ("BULL", "DB", "D25", "50", "BULLSEYE", "INNER BULL"):
        return [(0.0, RINGS["bull"], None, None)]
    if t in ("25", "SB", "OB", "S25", "OUTER BULL"):
        return [(RINGS["bull"], RINGS["outer_bull"], None, None)]
    m = t[0] if t[0] in "TDS" else ""
    try:
        n = int(t[1:] if m else t)
    except ValueError:
        return []
    if n not in SECTORS:
        return []
    k = SECTORS.index(n)
    a0, a1 = 18 * k - 9, 18 * k + 9
    if m == "T":
        return [(RINGS["triple_in"], RINGS["triple_out"], a0, a1)]
    if m == "D":
        return [(RINGS["double_in"], RINGS["double_out"], a0, a1)]
    if m == "S":
        return [(RINGS["outer_bull"], RINGS["triple_in"], a0, a1), (RINGS["triple_out"], RINGS["double_in"], a0, a1)]
    return [(RINGS["outer_bull"], RINGS["double_out"], a0, a1)]


def target_point(label):
    """Middle of a target field in board units (for the offset arrow), or None."""
    parts = field_parts(label)
    if not parts:
        return None
    r0, r1, a0, a1 = parts[0]
    if a0 is None:
        return 0.0, 0.0
    if len(parts) > 1 or (r1 - r0) > 0.5:            # a whole number: the outer single field
        r0, r1 = RINGS["triple_out"], RINGS["double_in"]
    dx, dy = board.direction((a0 + a1) / 2)
    r = (r0 + r1) / 2
    return dx * r, dy * r


def field_point(label):
    """A board point inside a field (where a typed-in correction is drawn), or (None, None)."""
    t = str(label).strip().upper()
    if t in ("25", "SB", "OB", "S25"):
        return 0.0, -(RINGS["bull"] + RINGS["outer_bull"]) / 2
    parts = field_parts(t)
    if not parts:
        return None, None
    r0, r1, a0, a1 = parts[-1] if t[:1] == "S" else parts[0]
    if a0 is None:
        return 0.0, 0.0
    if r1 - r0 > 0.5:                                  # a whole number: the outer single
        r0, r1 = RINGS["triple_out"], RINGS["double_in"]
    dx, dy = board.direction((a0 + a1) / 2)
    return dx * (r0 + r1) / 2, dy * (r0 + r1) / 2


def part_at(bx, by):
    """The single field under a board point as (r0, r1, a0, a1), or None outside the board."""
    r = math.hypot(bx, by)
    if r > RINGS["double_out"]:
        return None
    if r <= RINGS["bull"]:
        return 0.0, RINGS["bull"], None, None
    if r <= RINGS["outer_bull"]:
        return RINGS["bull"], RINGS["outer_bull"], None, None
    k = SECTORS.index(board.sector_at(bx, by))
    edges = [RINGS[k_] for k_ in ("outer_bull", "triple_in", "triple_out", "double_in", "double_out")]
    for r0, r1 in zip(edges, edges[1:]):
        if r <= r1:
            return r0, r1, 18 * k - 9, 18 * k + 9
    return None


def _pil_font(size, bold=True):
    for name in (("segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf") if bold else
                 ("segoeui.ttf", "arial.ttf", "DejaVuSans.ttf")):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


_BOARD_IMAGES = {}
_BOARD_LOCK = threading.Lock()


def board_image(size, dim=0.0, extent=HEAT_EXTENT):
    """The dartboard as a PIL RGBA picture (size x size, board units -extent..extent),
    drawn 2x and scaled down (smooth edges). Cached - it is drawn once per size."""
    key = (size, round(dim, 2), extent)
    with _BOARD_LOCK:
        if key in _BOARD_IMAGES:
            return _BOARD_IMAGES[key]
    S = size * 2
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))          # transparent around the board
    d = ImageDraw.Draw(img)

    def P(x, y):
        return (x / extent + 1) * S / 2, (y / extent + 1) * S / 2

    def poly(r0, r1, a0, a1, fill):
        pts = [P(*(v * r1 for v in board.direction(a))) for a in np.linspace(a0, a1, 10)]
        pts += [P(*(v * r0 for v in board.direction(a))) for a in np.linspace(a1, a0, 10)]
        d.polygon(pts, fill=fill, outline="#7a7a7a")

    def circle(r, fill):
        d.ellipse([*P(-r, -r), *P(r, r)], fill=fill, outline="#7a7a7a")

    C = BoardCanvas.COLORS
    d.ellipse([*P(-1.19, -1.19), *P(1.19, 1.19)], fill="#0c0d0f", outline="#30343b", width=4)
    font = _pil_font(max(10, int(S / 22)))
    for k in range(20):
        a0, a1 = 18 * k - 9, 18 * k + 9
        single = C["black"] if k % 2 == 0 else C["cream"]
        ring = C["red"] if k % 2 == 0 else C["green"]
        poly(RINGS["double_in"], RINGS["double_out"], a0, a1, ring)
        poly(RINGS["triple_out"], RINGS["double_in"], a0, a1, single)
        poly(RINGS["triple_in"], RINGS["triple_out"], a0, a1, ring)
        poly(RINGS["outer_bull"], RINGS["triple_in"], a0, a1, single)
        dx, dy = board.direction(18 * k)
        d.text(P(dx * 1.095, dy * 1.095), str(SECTORS[k]), fill="white", font=font, anchor="mm")
    circle(RINGS["outer_bull"], C["green"])
    circle(RINGS["bull"], C["red"])
    if dim > 0:                      # darker board: a heatmap on top reads better
        arr = np.asarray(img).copy()
        arr[..., :3] = (arr[..., :3].astype(np.float32) * (1.0 - dim)).astype(np.uint8)
        img = Image.fromarray(arr, "RGBA")
    img = img.resize((size, size), Image.LANCZOS)
    with _BOARD_LOCK:
        _BOARD_IMAGES[key] = img
    return img


def heat_picture(throws, size, offset=None, target=None):
    """Board + heatmap (+ offset arrow) as a PIL RGBA picture. Runs in a worker thread."""
    base = board_image(size, dim=0.45)
    img = base.copy()
    pts = [t for t in throws if t.get("x") is not None and t.get("y") is not None]
    if stats is not None and pts:
        heat = np.asarray(stats.heatmap_rgba(pts, size=size), dtype=np.uint8)
        if heat.shape[:2] != (size, size):
            heat = np.asarray(Image.fromarray(heat, "RGBA").resize((size, size), Image.BILINEAR))
        img = Image.alpha_composite(img, Image.fromarray(heat, "RGBA"))
    d = ImageDraw.Draw(img)

    def P(x, y):
        return (x / HEAT_EXTENT + 1) * size / 2, (y / HEAT_EXTENT + 1) * size / 2
    r = max(2, size // 160)
    for t in pts:                                     # every dart as a small white dot
        x, y = P(t["x"], t["y"])
        d.ellipse([x - r, y - r, x + r, y + r], fill=(255, 255, 255, 200), outline=(0, 0, 0, 160))
    if target:
        for r0, r1, a0, a1 in field_parts(target):
            if a0 is None:
                d.ellipse([*P(-r1, -r1), *P(r1, r1)], outline=GOLD, width=max(2, size // 250))
            else:
                pts_ = [P(*(v * r1 for v in board.direction(a))) for a in np.linspace(a0, a1, 10)]
                pts_ += [P(*(v * r0 for v in board.direction(a))) for a in np.linspace(a1, a0, 10)]
                d.polygon(pts_, outline=GOLD, width=max(2, size // 250))
    if offset is not None and target_point(target) is not None:
        draw_arrow(d, P, target_point(target), offset, size)
    return img


def draw_arrow(d, P, start, offset_mm, size, color=(127, 214, 255, 255)):
    """The average offset as an arrow from the target (scaled 2x so small offsets are visible)."""
    dx, dy = offset_mm
    if math.hypot(dx, dy) < 0.5:
        return
    sx, sy = start
    ex, ey = sx + 2 * dx / board.BOARD_RADIUS_MM, sy + 2 * dy / board.BOARD_RADIUS_MM
    (x0, y0), (x1, y1) = P(sx, sy), P(ex, ey)
    w = max(3, size // 150)
    d.line([x0, y0, x1, y1], fill=(0, 0, 0, 200), width=w + 3)
    d.line([x0, y0, x1, y1], fill=color, width=w)
    a = math.atan2(y1 - y0, x1 - x0)
    h = w * 4
    tip = [(x1, y1), (x1 - h * math.cos(a - 0.45), y1 - h * math.sin(a - 0.45)),
           (x1 - h * math.cos(a + 0.45), y1 - h * math.sin(a + 0.45))]
    d.polygon(tip, fill=color, outline=(0, 0, 0, 200))


# ============================================================================
# The dartboard (big in normal mode, small in debug mode) - shows the darts, takes clicks
# ============================================================================
class BoardCanvas(tk.Canvas):
    COLORS = {"black": "#1b1b1b", "cream": "#ecdfc2", "red": "#d0342c", "green": "#1d8a43"}
    DROP = ((2.1, 0.0), (1.6, 0.35), (1.25, 0.7), (1.05, 0.9), (1.0, 1.0))   # (scale, opacity) per frame

    def __init__(self, master, on_click, size=300, big=False):
        super().__init__(master, width=size, height=size, bg=BG if big else PANEL, highlightthickness=0,
                         cursor="crosshair" if big else "")
        self.on_click = on_click
        self.big = big
        self.hits, self.faded, self.selected = [], [], None
        self.target = None
        self._drop = None                 # (index, frame) of the dart that is dropping in
        self._drop_job = self._pulse_job = self._resize_job = None
        self._pulse = 0
        self._hover = None
        self._layout(size, size)
        self.bind("<Configure>", self._resize)
        self.bind("<Map>", self._on_map)
        self.bind("<Button-1>", self._click)
        if big:
            self.bind("<Motion>", self._motion)
            self.bind("<Leave>", lambda e: self._set_hover(None))
        self.draw_board()

    def _layout(self, w, h):
        self.w, self.h = w, h
        self.size = max(50, min(w, h))
        self.R = self.size / 2 / 1.2
        self.cx, self.cy = w / 2, h / 2

    def _resize(self, e):
        if abs(e.width - self.w) > 2 or abs(e.height - self.h) > 2:
            if self._resize_job:
                self.after_cancel(self._resize_job)
            self._resize_job = self.after(30, lambda: self._do_resize(e.width, e.height))

    def _do_resize(self, w, h):
        self._resize_job = None
        self._layout(w, h)
        if self.winfo_ismapped():
            self.draw_board()
        else:
            self._stale = True                     # redrawn on <Map>

    def _on_map(self, _e=None):
        if getattr(self, "_stale", False):
            self._stale = False
            self.draw_board()

    def _xy(self, bx, by):
        return self.cx + bx * self.R, self.cy + by * self.R

    def _part_points(self, r0, r1, a0, a1, n=10):
        pts = []
        for a in np.linspace(a0, a1, n):
            dx, dy = board.direction(a)
            pts += self._xy(dx * r1, dy * r1)
        for a in np.linspace(a1, a0, n):
            dx, dy = board.direction(a)
            pts += self._xy(dx * r0, dy * r0)
        return pts

    def _ring_sector(self, r0, r1, a0, a1, color):
        self.create_polygon(self._part_points(r0, r1, a0, a1, 8), fill=color, outline="#8a8a8a", width=0.6)

    def draw_board(self):
        self.delete("all")
        C = self.COLORS
        if self.big:                                       # a soft halo around the board
            for i, r in enumerate((1.20, 1.195)):
                self.create_oval(*self._xy(-r, -r), *self._xy(r, r), fill=mix(BG, "#000000", 0.4 + 0.3 * i),
                                 outline="")
        self.create_oval(*self._xy(-1.19, -1.19), *self._xy(1.19, 1.19), fill="#0e0e0e", outline="#333333",
                         width=2)
        for k in range(20):
            a0, a1 = 18 * k - 9, 18 * k + 9
            single = C["black"] if k % 2 == 0 else C["cream"]
            ring = C["red"] if k % 2 == 0 else C["green"]
            self._ring_sector(RINGS["double_in"], RINGS["double_out"], a0, a1, ring)
            self._ring_sector(RINGS["triple_out"], RINGS["double_in"], a0, a1, single)
            self._ring_sector(RINGS["triple_in"], RINGS["triple_out"], a0, a1, ring)
            self._ring_sector(RINGS["outer_bull"], RINGS["triple_in"], a0, a1, single)
            dx, dy = board.direction(18 * k)
            self.create_text(*self._xy(dx * 1.095, dy * 1.095), text=str(SECTORS[k]), fill="white",
                             font=(FONT, max(8, int(self.size / 24)), "bold"), tags=("num", f"num{SECTORS[k]}"))
        self.create_oval(*self._xy(-RINGS["outer_bull"], -RINGS["outer_bull"]),
                         *self._xy(RINGS["outer_bull"], RINGS["outer_bull"]), fill=C["green"], outline="#8a8a8a")
        self.create_oval(*self._xy(-RINGS["bull"], -RINGS["bull"]),
                         *self._xy(RINGS["bull"], RINGS["bull"]), fill=C["red"], outline="#8a8a8a")
        self._draw_target()
        hover, self._hover = self._hover, None
        self._set_hover(hover)
        self._draw_darts()

    # ---- the target field (glowing outline, slowly breathing)
    def set_target(self, label):
        label = label or None
        if label == self.target:
            return
        self.target = label
        self._draw_target()
        self._draw_darts()

    def _outline(self, part, color, width, tags):
        r0, r1, a0, a1 = part
        if a0 is None:
            for r in (r1, r0):
                if r > 0:
                    self.create_oval(*self._xy(-r, -r), *self._xy(r, r), outline=color, width=width, tags=tags)
        else:
            self.create_polygon(self._part_points(r0, r1, a0, a1), fill="", outline=color, width=width,
                                joinstyle="round", tags=tags)

    def _draw_target(self):
        self.delete("target")
        self.itemconfigure("num", fill="white")
        parts = field_parts(self.target)
        if not parts:
            return
        glow, core = max(5.0, self.size / 85), max(2.0, self.size / 280)
        for p in parts:
            self._outline(p, GOLD_DIM, glow, ("target", "tglow"))
        for p in parts:
            self._outline(p, GOLD, core, ("target",))
        num = parts[0][2]
        if num is not None:                                  # the number of the target in gold
            self.itemconfigure(f"num{SECTORS[int(round((num + 9) / 18)) % 20]}", fill=GOLD)
        if self.big and self._pulse_job is None:
            self._pulse_job = self.after(120, self._pulse_tick)

    def _pulse_tick(self):
        self._pulse_job = None
        if not self.target or not self.winfo_exists():
            return
        if self.winfo_ismapped():
            self._pulse = (self._pulse + 1) % 24
            t = 0.5 - 0.5 * math.cos(self._pulse / 24 * 2 * math.pi)
            self.itemconfigure("tglow", outline=mix(GOLD_DIM, "#c9a90a", t))
        self._pulse_job = self.after(120 if self.winfo_ismapped() else 600, self._pulse_tick)

    # ---- hover: the field under the mouse gets a thin white outline
    def _motion(self, e):
        self._set_hover(part_at((e.x - self.cx) / self.R, (e.y - self.cy) / self.R))

    def _set_hover(self, part):
        if part == self._hover:
            return
        self._hover = part
        self.delete("hover")
        if part is not None:
            self._outline(part, "#ffffff", 2, ("hover",))
            self.tag_raise("dart")

    # ---- the darts
    def show_darts(self, hits, faded=(), selected=None):
        """hits: the darts of the turn (numbered), faded: darts of the previous turn (grey)."""
        hits = list(hits)
        old = [(h.label, h.x, h.y) for h in self.hits]
        new = [(h.label, h.x, h.y) for h in hits]
        drop = self.big and len(new) == len(old) + 1 and new[:-1] == old and hits[-1].x is not None
        self.hits, self.faded, self.selected = hits, list(faded), selected
        if drop:
            self._drop = (len(hits) - 1, 0)
            if self._drop_job:
                self.after_cancel(self._drop_job)
            self._drop_step()
        else:
            self._draw_darts()

    def _drop_step(self):
        self._drop_job = None
        self._draw_darts()
        i, f = self._drop
        if f + 1 < len(self.DROP):
            self._drop = (i, f + 1)
            self._drop_job = self.after(40, self._drop_step)
        else:
            self._drop = None

    def _draw_darts(self):
        self.delete("dart")
        r = max(5.0, self.size / (34 if self.big else 50))
        for h in self.faded:
            if h.x is not None:
                x, y = self._xy(h.x, h.y)
                self.create_oval(x - r * 0.7, y - r * 0.7, x + r * 0.7, y + r * 0.7, fill="#9e9e9e",
                                 outline="#333333", width=1, tags="dart", stipple="gray50")
        for i, h in enumerate(self.hits):
            if h.x is None:
                continue
            x, y = self._xy(h.x, h.y)
            s, op = 1.0, 1.0
            if self._drop is not None and self._drop[0] == i:
                s, op = self.DROP[self._drop[1]]
            edge = board.boundary_distance_mm(h.x, h.y) if h.source == "auto" else None
            ring = "#2196f3" if self.selected == i else ("#ff9800" if edge is not None and edge < CLOSE_CALL_MM
                                                          else "black")
            self.create_oval(x - r * 1.6 * s, y - r * 1.6 * s, x + r * 1.6 * s, y + r * 1.6 * s,
                             outline=mix(BG, GOLD, op), width=2, tags="dart")
            rr = r * (1 + (s - 1) * 0.3)
            self.create_oval(x - rr, y - rr, x + rr, y + rr, fill=mix("#5a4c00", GOLD, op), outline=ring,
                             width=3 if ring != "black" else 2, tags="dart")
            self.create_text(x, y, text=str(i + 1), fill="black", font=(FONT, int(r * 1.1), "bold"), tags="dart")
            if self.big and op >= 0.7:
                fs = max(10, int(self.size / 32))
                lx, ly = x + r * 1.9, y - r * 1.6
                self.create_text(lx + 2, ly + 2, text=h.label, fill="black", anchor="w",
                                 font=(FONT, fs, "bold"), tags="dart")
                self.create_text(lx, ly, text=h.label, fill="white", anchor="w", font=(FONT, fs, "bold"),
                                 tags="dart")

    def _click(self, e):
        bx, by = (e.x - self.cx) / self.R, (e.y - self.cy) / self.R
        if math.hypot(bx, by) <= 1.2:
            self.on_click(board.score(bx, by))


# ============================================================================
# Menu tiles, chips and cards
# ============================================================================
class Tile(ctk.CTkFrame):
    """A big clickable menu tile with hover / focus / press feedback."""

    def __init__(self, master, icon, title, text, command, width=300, height=180, accent=ACCENT, big=False):
        super().__init__(master, width=width, height=height, corner_radius=20, fg_color=CARD,
                         border_width=2, border_color=LINE, cursor="hand2")
        self.pack_propagate(False)
        self.grid_propagate(False)
        self.command, self.accent = command, accent
        self._hover = self._focus = self._pressed = False
        self._colors = (CARD, LINE)
        box = ctk.CTkFrame(self, fg_color="transparent")
        box.place(x=24, rely=0.5, anchor="w")
        if icon:
            self.icon = ctk.CTkLabel(box, text=icon, font=(FONT, 44 if big else 32), text_color=accent, anchor="w")
            self.icon.pack(anchor="w")
        self.title_label = ctk.CTkLabel(box, text=title, font=(FONT, 30 if big else 21, "bold"), text_color=TEXT,
                                        anchor="w")
        self.title_label.pack(anchor="w", pady=(4 if icon else 0, 0))
        self.text_label = ctk.CTkLabel(box, text=text, font=(FONT, 15 if big else 13), text_color=DIM, anchor="w",
                                       justify="left", wraplength=width - 60)
        self.text_label.pack(anchor="w")
        self._bind_all(self)

    def _bind_all(self, w):
        w.bind("<Enter>", lambda e: self._set(hover=True), add="+")
        w.bind("<Leave>", lambda e: self._set(hover=self._inside()), add="+")
        w.bind("<ButtonPress-1>", lambda e: self._set(pressed=True), add="+")
        w.bind("<ButtonRelease-1>", self._release, add="+")
        for c in w.winfo_children():
            self._bind_all(c)

    def _inside(self):
        try:
            x, y = self.winfo_pointerxy()
            return self.winfo_containing(x, y) is not None and str(self.winfo_containing(x, y)).startswith(str(self))
        except (tk.TclError, KeyError):
            return False

    def _release(self, _e):
        was = self._pressed
        self._set(pressed=False)
        if was and self._inside():
            self.after(10, self.command)

    def set_focus(self, on):
        self._set(focus=on)

    def _set(self, hover=None, focus=None, pressed=None):
        if hover is not None:
            self._hover = hover
        if focus is not None:
            self._focus = focus
        if pressed is not None:
            self._pressed = pressed
        hot = self._hover or self._focus
        fg = mix(CARD_HI, self.accent, 0.16) if self._pressed else (CARD_HI if hot else CARD)
        border = self.accent if hot else LINE
        c0 = self._colors
        if (fg, border) == c0:
            return
        self._colors = (fg, border)

        def paint(t):
            self.configure(fg_color=mix(c0[0], fg, t), border_color=mix(c0[1], border, t))
        animate(self, "hover", paint, steps=3, interval=25)


def ghost_button(master, text, command, width=110, **kw):
    kw.setdefault("height", 34)
    return ctk.CTkButton(master, text=text, width=width, fg_color=CARD, hover_color=CARD_HI,
                         border_width=1, border_color=LINE, text_color=TEXT, font=(FONT, 14),
                         command=command, **kw)


def primary_button(master, text, command, height=56, **kw):
    kw.setdefault("font", (FONT, 22, "bold"))
    return ctk.CTkButton(master, text=text, height=height, fg_color=ACCENT_DARK, hover_color="#388e3c",
                         corner_radius=14, command=command, **kw)


def section_label(master, text):
    return ctk.CTkLabel(master, text=text.upper(), font=(FONT, 12, "bold"), text_color=FAINT, anchor="w")


class Tip:
    """A hover explanation: shows `text` in a small window next to the mouse after a short pause.
    Tip(widget, text) - or add_tip(text, w1, w2 ...) for several widgets; set .text to change it."""

    def __init__(self, widget, text):
        self.w, self.text, self.win, self.job = widget, text, None, None
        try:
            widget.bind("<Enter>", self._enter, add="+")
            widget.bind("<Leave>", self._hide, add="+")
            widget.bind("<ButtonPress>", self._hide, add="+")
            widget.bind("<Destroy>", self._hide, add="+")
        except NotImplementedError:             # some customtkinter widgets cannot be bound
            pass

    def _enter(self, _e=None):
        self._hide()
        if self.text:
            self.job = self.w.after(350, self._show)

    def _show(self):
        self.job = None
        try:
            t = tk.Toplevel(self.w)
            t.wm_overrideredirect(True)
            t.attributes("-topmost", True)
            tk.Label(t, text=self.text, justify="left", wraplength=340, bg="#0b0d11", fg=TEXT, font=(FONT, 11),
                     padx=10, pady=6, bd=1, relief="solid").pack()
            t.update_idletasks()
            x = min(self.w.winfo_pointerx() + 14, self.w.winfo_screenwidth() - t.winfo_reqwidth() - 8)
            y = self.w.winfo_pointery() + 20
            if y + t.winfo_reqheight() > self.w.winfo_screenheight() - 8:
                y = self.w.winfo_pointery() - t.winfo_reqheight() - 12
            t.wm_geometry(f"+{max(0, x)}+{max(0, y)}")
            self.win = t
        except Exception:
            self.win = None

    def _hide(self, _e=None):
        if self.job is not None:
            try:
                self.w.after_cancel(self.job)
            except Exception:
                pass
            self.job = None
        if self.win is not None:
            try:
                self.win.destroy()
            except Exception:
                pass
            self.win = None


def add_tip(text, *widgets):
    return [Tip(w, text) for w in widgets if text]


def tip_text(caption):
    return stats.tip_for(caption) if stats is not None else ""


class StatCard(ctk.CTkFrame):
    """A small card: big value, small caption (summary screen). Hover: what the number means."""

    def __init__(self, master, caption, tip=None):
        super().__init__(master, corner_radius=16, fg_color=CARD, border_width=1, border_color=LINE)
        self.value = ctk.CTkLabel(self, text="–", font=(FONT, 34, "bold"), text_color=TEXT, anchor="w")
        self.value.pack(anchor="w", padx=18, pady=(14, 0))
        self.caption = ctk.CTkLabel(self, text=caption, font=(FONT, 13), text_color=DIM, anchor="w")
        self.caption.pack(anchor="w", padx=18, pady=(0, 14))
        add_tip(tip if tip is not None else tip_text(caption), self, self.value, self.caption)

    def set(self, value, caption=None, color=TEXT):
        self.value.configure(text=value, text_color=color)
        if caption is not None:
            self.caption.configure(text=caption)

# ============================================================================
# Inspector: look at one camera check in detail
# ============================================================================
class Inspector(ctk.CTkToplevel):
    VIEWS = ["Result", "After", "Before", "Difference", "Mask"]

    def __init__(self, app, rec):
        super().__init__(app.root)
        self.app, self.rec = app, rec
        self.title(f"Inspector – check {rec['id']}  ({rec['kind']}, {rec['time']})")
        self.geometry("1150x880")
        self.after(150, self.lift)
        self._photo = None
        self._redraw_job = None

        self.info = ctk.CTkTextbox(self, height=170, font=("Consolas", 12), wrap="word")
        self.info.pack(fill="x", padx=10, pady=(10, 4))
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.pack(fill="x", padx=10)
        views = rec["views"]
        self.cam_var = ctk.StringVar(value=f"Cam {views[0]['cam'] + 1}" if views else "")
        if len(views) > 1:
            ctk.CTkSegmentedButton(bar, values=[f"Cam {v['cam'] + 1}" for v in views], variable=self.cam_var,
                                   command=lambda _v: self.select_view()).pack(side="left", padx=(0, 12))
        self.view = ctk.StringVar(value="Result")
        ctk.CTkSegmentedButton(bar, values=self.VIEWS, variable=self.view,
                               command=lambda _v: self.redraw()).pack(side="left")
        self.zoom = ctk.StringVar(value="All")
        self.zoom_bar = ctk.CTkFrame(bar, fg_color="transparent")
        self.zoom_bar.pack(side="left", padx=12)
        ctk.CTkButton(bar, text="Show files", width=100, fg_color="gray30",
                      command=self._open_files).pack(side="right", padx=4)
        self.rerun_btn = ctk.CTkButton(bar, text="Re-run detection", width=140, command=self.start_rerun)
        self.rerun_btn.pack(side="right", padx=4)
        self.img_label = tk.Label(self, bg="#111111")
        self.img_label.pack(fill="both", expand=True, padx=10, pady=10)
        self.img_label.bind("<Configure>", lambda e: self._schedule_redraw())
        self.select_view()

    def select_view(self):
        cam = self.cam_var.get()
        self.vrec = next((v for v in self.rec["views"] if f"Cam {v['cam'] + 1}" == cam),
                         self.rec["views"][0] if self.rec["views"] else None)
        self.before, self.after_img = self.app.record_frames(self.vrec) if self.vrec else (None, None)
        self.rerun = None
        for w in self.zoom_bar.winfo_children():
            w.destroy()
        n = len(self.vrec["darts"]) if self.vrec else 0
        self.zoom.set("All")
        if n:
            ctk.CTkSegmentedButton(self.zoom_bar, values=["All"] + [f"Dart {i + 1}" for i in range(n)],
                                   variable=self.zoom, command=lambda _v: self.redraw()).pack()
        self._write_info()
        if self.before is not None:
            self.start_rerun()             # needed for the difference / mask views
        self.redraw()

    def _open_files(self):
        v = self.vrec or {}
        stem, folder = v.get("stem"), v.get("dir") or LOG_DIR
        p = os.path.join(folder, stem + "_after.jpg") if stem else folder
        open_in_explorer(p if os.path.exists(p) else folder)

    def start_rerun(self):
        if self.before is None:
            return
        self.rerun_btn.configure(state="disabled", text="running…")
        calib, ai = self.vrec.get("calib"), self.app.engine.tip_ai
        before, after, vrec = self.before, self.after_img, self.vrec

        def work():
            try:
                det = DartDetector(calib)        # own detector: the live ones are busy in their thread
                det.tip_ai = ai if ai else False
                dbg = {}
                t0 = time.time()
                darts = det.find_darts(before, after, debug=dbg)
                self.app.events.put(("inspector", self, vrec, darts, dbg, time.time() - t0, None))
            except Exception:
                self.app.events.put(("inspector", self, vrec, [], {}, 0.0, traceback.format_exc()))
        threading.Thread(target=work, name="inspector", daemon=True).start()

    def rerun_done(self, vrec, darts, dbg, seconds, error):
        if not self.winfo_exists() or vrec is not self.vrec:
            return
        self.rerun_btn.configure(state="normal", text="Re-run detection")
        if error:
            self.rerun = ([], {})
            self.rerun_text = "Re-run FAILED:\n" + error
        else:
            for d in darts:
                d.cam = vrec["cam"]
            self.rerun = ([dart_record(d) for d in darts], dbg)
            old = [d["label"] for d in vrec["darts"]]
            new = [d["label"] for d in self.rerun[0]]
            same = "same result" if old == new else "DIFFERENT from the live result"
            lines = [f"Re-run now ({seconds:.2f} s, threshold {dbg.get('threshold', 0):.1f}): "
                     f"{len(darts)} dart(s) -> {same}"]
            lines += [f"  re-run {i + 1}: {describe_dart(r)}" for i, r in enumerate(self.rerun[0])]
            self.rerun_text = "\n".join(lines)
        self._write_info()
        self.redraw()

    def _write_info(self):
        r, v = self.rec, self.vrec or {}
        lines = [f"Check {r['id']}  kind: {r['kind']}  at {r['time']}   largest change {r['change']:.4f}"
                 + (f", vs. empty board {r['vs_empty']:.4f}" if r.get("vs_empty") is not None else "")
                 + f"   detection {r['seconds']:.2f} s" + ("   (forced check)" if r.get("forced") else "")]
        if r["darts"]:
            lines.append("RESULT: " + "  ".join(d["label"] for d in r["darts"])
                         + (f"   (from {len(r['views'])} cameras)" if len(r["views"]) > 1 else ""))
            for i, d in enumerate(r["darts"]):
                lines.append(f"  dart {i + 1}: {describe_dart(d)}")
        cal = v.get("calib")
        lines.append(f"--- Cam {v.get('cam', 0) + 1}: change {v.get('change', 0):.4f}"
                     + (f", vs. empty {v['vs_empty']:.4f}" if v.get("vs_empty") is not None else "")
                     + f"   files: {v['stem'] + '_before/_after.jpg' if v.get('stem') else 'not saved'}"
                     + f"   calibration: {cal.summary() if cal else 'none'}")
        if not v.get("darts"):
            if not v.get("ran"):
                lines.append(f"This camera's dart detector did NOT run (change bigger than one throw can make: "
                             f"max_throw_change {self.app.engine.watcher.max_throw_change}, or too small).")
            else:
                lines.append("This camera found no dart.")
        for i, d in enumerate(v.get("darts") or []):
            lines.append(f"  Cam {v['cam'] + 1} dart {i + 1}: {describe_dart(d)}")
        if self.before is None:
            lines.append("The pictures of this check are not available any more.")
        if self.rerun is not None:
            lines.append(self.rerun_text)
        elif self.before is not None:
            lines.append("Re-run: running…")
        lines.append("Legend: red circle = this camera's tip · orange = classic detector tip · magenta + = AI tip"
                     " · yellow line = traced dart · green = re-run result · cyan + = combined result")
        self.info.configure(state="normal")
        self.info.delete("1.0", "end")
        self.info.insert("end", "\n".join(lines))
        self.info.configure(state="disabled")

    def _schedule_redraw(self):
        if self._redraw_job:
            self.after_cancel(self._redraw_job)
        self._redraw_job = self.after(60, self.redraw)

    @staticmethod
    def _draw_dart(img, d, rerun=False):
        P = lambda p: (int(round(p[0])), int(round(p[1])))
        if rerun:
            cv.circle(img, P(d["tip"]), 13, (0, 255, 0), 2, cv.LINE_AA)
            return
        cv.line(img, P(d["flight"]), P(d["tip"]), (0, 255, 255), 1, cv.LINE_AA)
        if d["tip_detector"] is not None:
            cv.circle(img, P(d["tip_detector"]), 7, (0, 140, 255), 2, cv.LINE_AA)
        if d["ai_tip"] is not None:
            cv.drawMarker(img, P(d["ai_tip"]), (255, 0, 255), cv.MARKER_CROSS, 14, 2, cv.LINE_AA)
        cv.circle(img, P(d["tip"]), 9, (0, 0, 255), 2, cv.LINE_AA)
        x, y = P(d["tip"])
        cv.putText(img, d["label"], (x + 12, y + 26), cv.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 0), 5, cv.LINE_AA)
        cv.putText(img, d["label"], (x + 12, y + 26), cv.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2,
                   cv.LINE_AA)

    def _base(self, view):
        b, a = self.before, self.after_img
        dbg = self.rerun[1] if self.rerun else {}
        if view == "Before":
            return b.copy()
        if view == "After":
            return a.copy()
        if view == "Difference":
            diff = dbg.get("diff")
            if diff is None:
                diff = DartDetector().difference(b, a)
            return cv.applyColorMap(np.clip(diff.astype(np.float32) * 4, 0, 255).astype(np.uint8),
                                    cv.COLORMAP_INFERNO)
        if view == "Mask":
            out = (a * 0.35).astype(np.uint8)
            if "shadow" in dbg:
                out[dbg["shadow"]] = (140, 60, 0)
            if "mask" in dbg:
                out[dbg["mask"] > 0] = (255, 255, 255)
            else:
                cv.putText(out, "computing...", (30, 60), cv.FONT_HERSHEY_SIMPLEX, 1.5, (255, 255, 255), 3)
            return out
        cal = self.vrec.get("calib")
        out = cal.draw_overlay(a, numbers=True) if cal is not None and \
            tuple(cal.image_size) == (a.shape[1], a.shape[0]) else a.copy()
        return out

    def redraw(self):
        self._redraw_job = None
        if not self.winfo_exists():
            return
        if self.before is None:
            self.img_label.configure(image="", text="no pictures", fg="gray60")
            return
        img = self._base(self.view.get())
        for d in self.vrec["darts"]:
            self._draw_dart(img, d)
        cal = self.vrec.get("calib")
        if cal is not None and len(self.rec["views"]) > 1:
            for d in self.rec["darts"]:           # the combined result, seen in this camera
                if d["board"] is not None:
                    p = cal.to_image([d["board"]])[0]
                    cv.drawMarker(img, (int(p[0]), int(p[1])), (255, 255, 0), cv.MARKER_TILTED_CROSS, 16, 2,
                                  cv.LINE_AA)
        if self.rerun:
            for d in self.rerun[0]:
                self._draw_dart(img, d, rerun=True)
        z = self.zoom.get()
        if z.startswith("Dart") and int(z.split()[1]) <= len(self.vrec["darts"]):
            d = self.vrec["darts"][int(z.split()[1]) - 1]
            x, y = map(int, d["tip"])
            h, w = img.shape[:2]
            R = 140
            x0, y0 = max(0, min(w - 2 * R, x - R)), max(0, min(h - 2 * R, y - R))
            img = img[y0:y0 + 2 * R, x0:x0 + 2 * R]
        lw, lh = max(self.img_label.winfo_width(), 100), max(self.img_label.winfo_height(), 100)
        img, _ = fit_image(img, lw, lh)
        self._photo = ImageTk.PhotoImage(Image.fromarray(cv.cvtColor(img, cv.COLOR_BGR2RGB)))
        self.img_label.configure(image=self._photo, text="")


# ============================================================================
# The application
# ============================================================================
class DartApp:
    def __init__(self, root, args):
        self.root = root
        self.args = args
        self.log_text = None
        self.log_lines = collections.deque(maxlen=3000)
        self.error_count = 0
        self._last_loop_error = {}
        self._log_session_start()
        self.settings, problem = load_settings()
        if problem:
            self.log(problem, "warn")
        if args.source:
            self.settings["sources"] = [s.strip() for s in args.source.split(",") if s.strip()]
        if MODES_ERROR:
            self.log("modes.py could not be loaded - no games can be started", "error", detail=MODES_ERROR)
        if STATS_ERROR:
            self.log("stats.py could not be loaded - no heatmaps", "warn", detail=STATS_ERROR)

        # cameras, detectors, watcher and the detection thread (everything except the window)
        self.engine = DartEngine(LOG_DIR)
        self.engine_events_log = lambda level, msg: self.engine.events.put(("log", level, msg))
        # every game ever played (history.db) and the caller voice
        self.history = None
        if history is not None:
            try:
                self.history = history.History()
            except Exception:
                self.log("history.db could not be opened - games are not saved", "error",
                         detail=traceback.format_exc())
            else:
                try:                                # once: everybody who ever played is searchable
                    if not self.settings.get("history_merged"):
                        have = {n.casefold() for n in self.settings.get("players") or []}
                        old = [p["name"] for p in self.history.players() if p["name"].casefold() not in have]
                        self.settings.setdefault("players", []).extend(old[:MAX_ROSTER])
                        self.settings["history_merged"] = True
                        self._save_settings()
                except Exception:
                    pass
        elif HISTORY_ERROR:
            self.log("history.py could not be loaded - games are not saved", "error", detail=HISTORY_ERROR)
        self.sound = None
        if sound is not None:
            self.sound = sound.Sound(self.settings.get("sound") or {},
                                     log=lambda m, level="warn": self.engine_events_log(level, m))
            if not self.sound.ok:
                self.log(f"Sound off: {self.sound.error}  (pip install pygame-ce)", "warn")
                self.sound = None
            elif not self.sound.pack_name:
                self.log("No caller voice yet - Settings → Sound & caller → make a voice pack", "warn")
        elif SOUND_ERROR:
            self.log("sound.py could not be loaded - no sound", "warn", detail=SOUND_ERROR)
        self._said_target = None             # training: the last target the caller said
        self._history_rev = 0                # +1 on every change of history.db (the web page reloads its stats)
        self._voice_status = {"text": "", "level": "info", "running": False}
        self._packs = sound.packs() if sound is not None else []
        self._web_voices = None              # the long voice list, once loaded
        self._voice_maker = None             # a voice pack being made (Sound screen)
        # the game in a browser on another device (webview.py); its actions come as ("web", ..) events
        self.web = None
        if self.settings.get("web", True):
            self._start_web()
        # games (history.db) + photos (throwlog/) to the Proxmox server, in the background (cloudsync.py)
        self.cloud = None
        if cloudsync is not None:
            self.cloud = cloudsync.CloudSync(lambda: self.settings,
                                             log=lambda m, level="info": self.engine_events_log(level, m),
                                             history=self.history,
                                             on_import=lambda r: self.events.put(("call", self._cloud_imported, r)))
        self.game = None                     # the running mode (modes.py)
        self.mode_key, self.mode_opts, self.names = None, {}, []
        self.records = collections.OrderedDict()   # check id -> what happened in that check
        self.pending = []                    # darts found while the turn was over (see next_player)
        self.prev_turn = []                  # darts of the turn before (grey on the board)
        self.waiting_for_twenty = None       # camera whose 20 is clicked next
        self.selected = None                 # index of the dart in the turn that is being corrected
        self.overlay_on = True
        self._overlay_cache = {}
        self.cam_tiles = []                  # debug mode: one picture per camera
        self.sessions = []                   # the sessions of this run (Statistics screen)
        self._session = None                 # the entry of the running game in self.sessions
        self._summary = None                 # what the summary screen shows
        self._summary_token = 0
        self._summary_photo = None
        self._summary_back = "menu"
        self._finish_job = None
        self._status = ("", "info")
        self._last_state = None
        self._cards = []
        self.score_rows = []
        self._active_card = None
        self._shown_turn = []
        self._flash = None
        self.screen = None
        self._st_now = None                  # mode.state() while refresh()/publish runs (see _frozen_state)
        self._publish_job = None
        self._turns_text = None
        self._stop = threading.Event()

        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("dark-blue")
        root.title("Dart Scorer")
        root.configure(fg_color=BG)
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry(f"{min(1500, sw - 40)}x{min(900, sh - 100)}+10+10")
        root.minsize(1000, 650)

        def zoom():
            try:
                root.state("zoomed")         # full screen size on Windows
            except tk.TclError:
                pass
        root.after(50, zoom)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.report_callback_exception = self._tk_error
        threading.excepthook = self._thread_error
        for key, fn in (("z", self.undo), ("m", self.miss), ("n", self.next_player)):
            root.bind(f"<Control-{key}>", lambda e, fn=fn: self._game_key(fn))
            root.bind(f"<Control-{key.upper()}>", lambda e, fn=fn: self._game_key(fn))
        root.bind("<Control-i>", lambda e: self.inspect_last())
        root.bind("<Control-I>", lambda e: self.inspect_last())
        root.bind("<F12>", lambda e: self.set_debug(not self.debug))
        root.bind("<F9>", lambda e: self.toggle_sound())
        root.bind("<KeyPress>", self._on_key, add="+")

        self.frames = {}
        self.frames["menu"] = self._build_menu()
        self.frames["modes"] = self._build_modes()
        self.frames["players"] = self._build_players()
        self.frames["settings"] = self._build_settings()
        self.frames["stats"] = self._build_stats()
        self.frames["sound"] = self._build_sound()
        self.frames["summary"] = self._build_summary()
        self.game_frame = self.frames["game"] = self._build_game()
        self.show("menu")
        self.root.after(40, self._display_loop)
        self.root.after(100, self._event_loop)
        self.root.after(500, self._live_loop)
        if args.players and modes is not None:
            names = [n.strip() for n in args.players.split(",") if n.strip()]
            opts = {"start": args.start or self.settings["start"], "double_out": self.settings["double_out"]}
            self.start_game("x01", names, opts)

    # read-only shortcuts into the engine
    events = property(lambda self: self.engine.events)
    watcher = property(lambda self: self.engine.watcher)
    debug = property(lambda self: bool(self.settings.get("debug")))
    developer = property(lambda self: bool(self.settings.get("developer")))     # Settings: shows the test mode

    def slot(self, cam):
        return self.engine.slot(cam)

    # ------------------------------------------------------------------ logging / errors
    def _log_session_start(self):
        self._log_fh = None
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            # one line-buffered handle for the whole session (not an open() per log line)
            self._log_fh = open(APP_LOG, "a", encoding="utf-8", buffering=1)
        except OSError:
            self._log_fh = None                        # log() falls back to opening the file per line
        try:
            with contextlib.nullcontext(self._log_fh) if self._log_fh is not None else \
                    open(APP_LOG, "a", encoding="utf-8") as f:
                f.write(f"\n===== session {time.strftime('%Y-%m-%d %H:%M:%S')} =====  python "
                        f"{platform.python_version()}, opencv {cv.__version__}, numpy {np.__version__}, "
                        f"customtkinter {ctk.__version__}, {platform.platform()}\n")
        except OSError:
            pass

    def log(self, msg, level="info", rec=None, detail=None):
        """One line in the debug log (GUI + throwlog/app.log). Only call from the GUI thread;
        other threads put ("log", level, msg) into self.events."""
        t = time.strftime("%H:%M:%S")
        prefix = f"{rec} " if rec else ""
        self.log_lines.append(f"{t}  {level:6s} {prefix}{msg}" + (f"\n{detail}" if detail else ""))
        text = f"{t}  {level:6s} {prefix}{msg}\n" + (textwrap.indent(detail.rstrip(), "        ") + "\n"
                                                     if detail else "")
        written = False
        if self._log_fh is not None:
            try:
                self._log_fh.write(text)
                written = True
            except (OSError, ValueError):              # closed / broken handle: back to open() per line
                self._log_fh = None
        if not written:
            try:
                with open(APP_LOG, "a", encoding="utf-8") as f:
                    f.write(text)
            except OSError:
                pass
        w = self.log_text
        if w is None:
            return
        at_end = w.yview()[1] > 0.98
        w.configure(state="normal")
        w.insert("end", f"{t}  ", ("dim",))
        if rec and rec in self.records:
            w.insert("end", rec, ("link", "rec:" + rec))
            w.insert("end", " ")
        elif rec:
            w.insert("end", rec + " ", (level,))
        w.insert("end", msg + "\n", (level,))
        if detail:
            w.insert("end", textwrap.indent(detail.rstrip(), "    ") + "\n", ("detail",))
        if int(w.index("end-1c").split(".")[0]) > 4000:
            w.delete("1.0", "800.0")
        w.configure(state="disabled")
        if at_end:
            w.see("end")

    def _error(self, where, tb_text):
        last = tb_text.strip().splitlines()[-1] if tb_text.strip() else "unknown error"
        self.error_count += 1
        self.log(f"ERROR in {where}: {last}", "error", detail=tb_text)
        self.set_status(f"Error in {where}: {last}   (details: F12 → log)", "error")

    def _tk_error(self, exc, val, tb):
        self._error("GUI", "".join(traceback.format_exception(exc, val, tb)))

    def _thread_error(self, a):
        name = a.thread.name if a.thread is not None else "?"
        self.events.put(("error", f"thread '{name}'",
                         "".join(traceback.format_exception(a.exc_type, a.exc_value, a.exc_traceback))))

    def _loop_error(self, where):
        """An exception inside a repeating loop: log it once (not 20 times a second)."""
        tb_text = traceback.format_exc()
        key = tb_text.strip().splitlines()[-1]
        if self._last_loop_error.get(where) != key:
            self._last_loop_error[where] = key
            self._error(where, tb_text)

    def _save_settings(self):
        try:
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(self.settings, f, indent=2)
        except OSError as e:
            self.log(f"settings.json could not be saved: {e}", "warn")


    # ------------------------------------------------------------------ screens / navigation
    def show(self, name):
        for n, f in self.frames.items():
            if n != name:
                f.pack_forget()
        self.frames[name].pack(fill="both", expand=True)
        self.screen = name
        if name not in ("game", "summary"):
            self.engine.watch_enabled = False        # no darts are scored while in the menus
        if name == "menu":
            self._refresh_menu()
        self._publish()

    def _typing(self, e):
        return isinstance(e.widget, (tk.Entry, tk.Text, tk.Spinbox))

    def _game_key(self, fn):
        if self.screen == "game":
            fn()

    def _on_key(self, e):
        """Keyboard navigation of the menu screens (the game keys are Ctrl+.. and F12)."""
        k = e.keysym
        if e.state & 0x4:                    # Ctrl is held: the game shortcuts
            return
        if self._typing(e) and k != "Escape":
            return
        s = self.screen
        if k == "Escape":
            if s in ("modes", "players", "settings", "stats"):
                self.show("menu")
            elif s == "sound":
                self.show_settings()
            elif s == "summary":
                self._summary_go_back()
        elif s == "menu":
            if k in "12345" and len(k) == 1:
                self.tiles[int(k) - 1].command()
            elif k in ("Left", "Right", "Up", "Down", "Tab"):
                self._menu_move(k)
            elif k in ("Return", "KP_Enter", "space") and self.menu_focus is not None:
                self.tiles[self.menu_focus].command()
            elif k in ("Return", "KP_Enter") and self.game is not None and not self.game.finished:
                self.resume_game()
        elif s == "modes":
            if k in ("Up", "Down") and self.mode_keys:
                i = self.mode_keys.index(self.mode_sel) if self.mode_sel in self.mode_keys else 0
                self.select_mode(self.mode_keys[(i + (1 if k == "Down" else -1)) % len(self.mode_keys)])
            elif k in ("Return", "KP_Enter"):
                self._start_from_modes()
        elif s == "summary":
            if k in ("Return", "KP_Enter"):
                self.again()

    # ------------------------------------------------------------------ main menu
    def _build_menu(self):
        f = ctk.CTkFrame(self.root, fg_color=BG)
        wrap = ctk.CTkFrame(f, fg_color="transparent")
        wrap.place(relx=0.5, rely=0.47, anchor="center")
        head = ctk.CTkFrame(wrap, fg_color="transparent")
        head.pack(fill="x", pady=(0, 24))
        ctk.CTkLabel(head, text="🎯  Dart Scorer", font=(FONT, 46, "bold"), text_color=TEXT).pack(anchor="w")
        ctk.CTkLabel(head, text="Throw – the cameras do the counting.", font=(FONT, 17), text_color=DIM
                     ).pack(anchor="w", padx=4)
        grid = ctk.CTkFrame(wrap, fg_color="transparent")
        grid.pack()
        self.resume_bar = ctk.CTkFrame(wrap, corner_radius=16, fg_color=ACCENT_BG, border_width=1,
                                       border_color=ACCENT_DARK)
        self._resume_before = grid
        self.resume_text = ctk.CTkLabel(self.resume_bar, text="", font=(FONT, 16), text_color=TEXT, anchor="w")
        self.resume_text.pack(side="left", padx=20, pady=14)
        ctk.CTkButton(self.resume_bar, text="Continue  ▶", width=150, height=40, corner_radius=12,
                      fg_color=ACCENT_DARK, hover_color="#388e3c", font=(FONT, 16, "bold"),
                      command=self.resume_game).pack(side="right", padx=14)
        gap, small_w = 16, 250
        big_w = (3 * small_w + 2 * gap - gap) // 2
        row1 = ctk.CTkFrame(grid, fg_color="transparent")
        row1.pack(anchor="w")
        row2 = ctk.CTkFrame(grid, fg_color="transparent")
        row2.pack(anchor="w", pady=(gap, 0))
        self.tiles = []
        for parent, icon, title, text, cmd, accent, w, h, big in (
                (row1, "🎯", "Play", "X01 · Cricket · Around the Clock · Shanghai", lambda: self.show_modes("game"),
                 ACCENT, big_w, 230, True),
                (row1, "🏹", "Training", "Doubles · Bob's 27 · 100 darts · Checkouts",
                 lambda: self.show_modes("training"), BLUE, big_w, 230, True),
                (row2, "📊", "Statistics", "Every game · players · records", self.show_stats, GOLD, small_w, 170, False),
                (row2, "👥", "Players", "Names and throwing order", self.show_players, CYAN, small_w, 170, False),
                (row2, "⚙", "Settings", "Cameras · sound & caller · web", self.show_settings, "#b39ddb", small_w,
                 170, False)):
            t = Tile(parent, icon, title, text, cmd, width=w, height=h, accent=accent, big=big)
            t.pack(side="left", padx=(0 if parent.winfo_children()[0] is t else gap, 0))
            self.tiles.append(t)
        self.menu_focus = None
        self.menu_footer = ctk.CTkLabel(wrap, text="", font=(FONT, 13), text_color=FAINT, anchor="w")
        self.menu_footer.pack(fill="x", pady=(22, 0), padx=4)
        return f

    def _menu_move(self, k):
        nxt = {"Right": [1, 2, 3, 4, 0], "Left": [4, 0, 1, 2, 3], "Tab": [1, 2, 3, 4, 0],
               "Down": [2, 4, 0, 1, 1], "Up": [2, 4, 0, 0, 1]}[k]
        i = 0 if self.menu_focus is None else nxt[self.menu_focus]
        if self.menu_focus is not None:
            self.tiles[self.menu_focus].set_focus(False)
        self.menu_focus = i
        self.tiles[i].set_focus(True)

    def _refresh_menu(self):
        g = self.game
        if g is not None and not g.finished:
            st = self._state()
            names = " vs ".join(self.names) if len(self.names) > 1 else (self.names[0] if self.names else "")
            self.resume_text.configure(text=f"Running:  {st.get('title', '')}  ·  {names}")
            self.resume_bar.pack(fill="x", pady=(0, 16), before=self._resume_before)
        else:
            self.resume_bar.pack_forget()
        parts = ["1–5 or arrow keys + Enter", "Esc back", "F12 debug view"]
        if self.web is not None:
            parts.append(f"📱 {self._web_url}")
        if MODES_ERROR:
            parts.append("⚠ modes.py could not be loaded (see throwlog/app.log)")
        self.menu_footer.configure(text="   ·   ".join(parts), text_color=RED if MODES_ERROR else FAINT)

    def resume_game(self):
        if self.game is None:
            return
        self.engine.watch_enabled = True
        self.engine.reset(empty=False)
        self.show("game")
        self.refresh()

    # ------------------------------------------------------------------ mode select (Play / Training)
    def _screen_head(self, f, title, back_text="←  Menu", back=None):
        head = ctk.CTkFrame(f, fg_color="transparent")
        head.grid(row=0, column=0, columnspan=2, sticky="ew", padx=28, pady=(22, 14))
        btn = ghost_button(head, back_text, back or (lambda: self.show("menu")))
        btn.pack(side="left")
        lab = ctk.CTkLabel(head, text=title, font=(FONT, 30, "bold"), text_color=TEXT)
        lab.pack(side="left", padx=18)
        sub = ctk.CTkLabel(head, text="", font=(FONT, 15), text_color=DIM)
        sub.pack(side="left", padx=4, pady=(8, 0))
        return head, btn, lab, sub

    def _build_modes(self):
        f = ctk.CTkFrame(self.root, fg_color=BG)
        f.grid_columnconfigure(1, weight=1)
        f.grid_rowconfigure(1, weight=1)
        _, _, self.modes_title, self.modes_sub = self._screen_head(f, "Play")
        self.modes_list = ctk.CTkScrollableFrame(f, width=400, fg_color="transparent")
        self.modes_list.grid(row=1, column=0, sticky="ns", padx=(22, 8), pady=(0, 24))
        self.mode_panel = ctk.CTkFrame(f, corner_radius=20, fg_color=PANEL)
        self.mode_panel.grid(row=1, column=1, sticky="nsew", padx=(8, 28), pady=(0, 24))
        self.mode_keys, self.mode_sel, self.mode_tiles = [], None, {}
        self.modes_kind = "game"
        self.opt_vars, self.sel_players = {}, []
        return f

    def mode_catalog(self):
        """All modes as plain data (menu screens, web page)."""
        if modes is None:
            return []
        out = []
        for key, cls in modes.MODES.items():
            if getattr(cls, "developer", False) and not self.developer:
                continue                          # test mode: only in developer mode (Settings)
            out.append({"key": getattr(cls, "key", key) or key, "title": getattr(cls, "title", key),
                        "kind": getattr(cls, "kind", "game"), "description": getattr(cls, "description", ""),
                        "counts": getattr(cls, "counts", True), "developer": getattr(cls, "developer", False),
                        "options": [dict(o) for o in getattr(cls, "OPTIONS", [])]})
        return out

    def show_modes(self, kind):
        self.modes_kind = kind
        self.modes_title.configure(text="Play" if kind == "game" else "Training")
        self.modes_sub.configure(text="Pick a game" if kind == "game" else "Pick a drill")
        for w in self.modes_list.winfo_children():
            w.destroy()
        self.mode_tiles = {}
        self.mode_keys = [m["key"] for m in self.mode_catalog() if m["kind"] == kind]
        if modes is None:
            for w in self.mode_panel.winfo_children():
                w.destroy()
            ctk.CTkLabel(self.mode_panel, text="modes.py could not be loaded:\n\n" + (MODES_ERROR or "")[-900:],
                         font=("Consolas", 12), text_color=RED, justify="left", anchor="nw"
                         ).pack(fill="both", expand=True, padx=24, pady=24)
            self.show("modes")
            return
        accent = ACCENT if kind == "game" else BLUE
        for m in self.mode_catalog():
            if m["kind"] != kind:
                continue
            t = Tile(self.modes_list, None, m["title"], m["description"], lambda k=m["key"]: self.select_mode(k),
                     width=380, height=112, accent=accent)
            t.pack(pady=(0, 12), padx=(4, 8))
            self.mode_tiles[m["key"]] = t
        last = self.settings.get("last_mode", {}).get(kind)
        self.mode_sel = None
        self.show("modes")
        if self.mode_keys:
            self.select_mode(last if last in self.mode_keys else self.mode_keys[0])

    def select_mode(self, key):
        if key == self.mode_sel:
            return
        for k, t in self.mode_tiles.items():
            t.set_focus(k == key)
        self.mode_sel = key
        cls = modes.MODES[key]
        kind = getattr(cls, "kind", "game")
        p = self.mode_panel
        for w in p.winfo_children():
            w.destroy()
        p.grid_columnconfigure(0, weight=1)
        p.grid_rowconfigure(0, weight=1)
        inner = ctk.CTkScrollableFrame(p, fg_color="transparent")
        inner.grid(row=0, column=0, sticky="nsew", padx=18, pady=(18, 0))
        inner.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(inner, text=getattr(cls, "title", key), font=(FONT, 32, "bold"), text_color=TEXT, anchor="w"
                     ).grid(row=0, column=0, columnspan=2, sticky="w", padx=8)
        ctk.CTkLabel(inner, text=getattr(cls, "description", ""), font=(FONT, 15), text_color=DIM, anchor="w",
                     justify="left", wraplength=620).grid(row=1, column=0, columnspan=2, sticky="w", padx=8,
                                                          pady=(2, 18))
        # players: the ones who throw (in this order) + a search box over every saved name
        section_label(inner, "Players").grid(row=2, column=0, columnspan=2, sticky="w", padx=8)
        roster = list(self.settings.get("players") or [])
        chosen = [n for n in (self.settings.get("chosen", {}).get(kind) or []) if n in roster]
        self.sel_players = chosen or (roster[:2] if kind == "game" else roster[:1])
        self.sel_box = ctk.CTkFrame(inner, fg_color="transparent")
        self.sel_box.grid(row=3, column=0, columnspan=2, sticky="w", padx=4, pady=(6, 2))
        self.search_entry = ctk.CTkEntry(inner, width=360, height=40, font=(FONT, 16), fg_color=CARD,
                                         border_color=LINE, placeholder_text="🔍  Type a name to search or add a player")
        self.search_entry.grid(row=4, column=0, columnspan=2, sticky="w", padx=8, pady=(6, 2))
        self.search_entry.bind("<KeyRelease>", self._on_search_key)
        self.search_entry.bind("<Return>", lambda e: self._pick_first_match())
        self.suggest_box = ctk.CTkFrame(inner, fg_color="transparent")
        self.suggest_box.grid(row=5, column=0, columnspan=2, sticky="w", padx=4)
        ghost_button(inner, "Manage players…", self.show_players, width=150, height=32
                     ).grid(row=6, column=0, columnspan=2, sticky="w", padx=8, pady=(4, 10))
        self._paint_players()
        # the options of the mode
        opts = list(getattr(cls, "OPTIONS", []))
        saved = self.settings.get("mode_options", {}).get(key)
        if saved is None:
            saved = {"start": self.settings.get("start"), "double_out": self.settings.get("double_out")} \
                if key == "x01" else {}
        self.opt_vars = {}
        if opts:
            section_label(inner, "Options").grid(row=7, column=0, columnspan=2, sticky="w", padx=8)
        for r, o in enumerate(opts, start=8):
            ctk.CTkLabel(inner, text=o.get("label", o["key"]), font=(FONT, 16), text_color=TEXT, anchor="w"
                         ).grid(row=r, column=0, sticky="w", padx=(8, 24), pady=8)
            val = saved.get(o["key"], o.get("default"))
            self.opt_vars[o["key"]] = (o, self._option_widget(inner, o, val, r))
        self.mode_error = ctk.CTkLabel(p, text="", font=(FONT, 14), text_color=RED, anchor="w")
        self.mode_error.grid(row=1, column=0, sticky="ew", padx=28, pady=(6, 0))
        primary_button(p, "Start  ▶" if kind == "game" else "Start training  ▶", self._start_from_modes
                       ).grid(row=2, column=0, sticky="ew", padx=24, pady=(6, 22))

    def _option_widget(self, parent, o, val, row):
        typ = o.get("type", "choice")
        if typ == "bool":
            var = ctk.BooleanVar(value=bool(val))
            ctk.CTkSwitch(parent, text="", variable=var, progress_color=ACCENT).grid(row=row, column=1, sticky="w")
            return var
        choices = list(o.get("choices") or [])
        if typ == "int" and not choices:
            lo, hi = o.get("min", 0), o.get("max", 999)
            var = ctk.IntVar(value=int(val if val is not None else lo))
            box = ctk.CTkFrame(parent, fg_color="transparent")
            box.grid(row=row, column=1, sticky="w")
            lab = ctk.CTkLabel(box, textvariable=var, width=60, font=(FONT, 20, "bold"))

            def step(d):
                var.set(max(lo, min(hi, var.get() + d)))
            big = hi - lo > 30
            if big:
                ghost_button(box, "−10", lambda: step(-10), width=48).pack(side="left", padx=(0, 4))
            ghost_button(box, "−", lambda: step(-1), width=40).pack(side="left")
            lab.pack(side="left")
            ghost_button(box, "+", lambda: step(1), width=40).pack(side="left")
            if big:
                ghost_button(box, "+10", lambda: step(10), width=48).pack(side="left", padx=(4, 0))
            return var
        names = [self._choice_text(c) for c in choices]
        cur = self._choice_text(val) if val is not None else (names[0] if names else "")
        var = ctk.StringVar(value=cur if cur in names else (names[0] if names else ""))
        if len(names) <= 6 and sum(len(n) for n in names) < 48:
            ctk.CTkSegmentedButton(parent, values=names, variable=var, font=(FONT, 15), height=36,
                                   selected_color=ACCENT_DARK, selected_hover_color="#388e3c"
                                   ).grid(row=row, column=1, sticky="w")
        else:
            ctk.CTkOptionMenu(parent, values=names, variable=var, font=(FONT, 15), height=36, fg_color=CARD_HI,
                              button_color=LINE).grid(row=row, column=1, sticky="w")
        return var

    @staticmethod
    def _choice_text(c):
        if isinstance(c, bool):
            return "Yes" if c else "No"
        return str(c)

    # ---- player picker: the chosen players + search over all saved names
    def _paint_players(self):
        for w in self.sel_box.winfo_children():
            w.destroy()
        for i, n in enumerate(self.sel_players):
            ctk.CTkButton(self.sel_box, text=f"{i + 1}.  {n}   ✕", height=38, corner_radius=19, font=(FONT, 15, "bold"),
                          fg_color=ACCENT_DARK, hover_color=RED_DARK, border_width=1, border_color=ACCENT,
                          command=lambda n=n: self._unpick_player(n)).pack(side="left", padx=4, pady=2)
        if not self.sel_players:
            ctk.CTkLabel(self.sel_box, text="Nobody yet - search a name below.", font=(FONT, 13),
                         text_color=FAINT).pack(side="left", padx=6)
        self._update_suggestions()

    def _matches(self, query):
        """Saved names that match the search text: names starting with it first, then names containing it."""
        q = query.strip().casefold()
        left = [n for n in (self.settings.get("players") or []) if n not in self.sel_players]
        if not q:
            return left[:8]
        return ([n for n in left if n.casefold().startswith(q)]
                + [n for n in left if q in n.casefold() and not n.casefold().startswith(q)])[:8]

    def _on_search_key(self, e=None):
        if e is not None and e.keysym in ("Return", "Tab"):
            return
        self._update_suggestions()

    def _update_suggestions(self):
        for w in self.suggest_box.winfo_children():
            w.destroy()
        q = self.search_entry.get().strip()
        found = self._matches(q)
        for n in found:
            ctk.CTkButton(self.suggest_box, text=n, height=34, corner_radius=17, font=(FONT, 15), fg_color=CARD,
                          hover_color=CARD_HI, border_width=1, border_color=LINE, text_color=TEXT,
                          command=lambda n=n: self._pick_player(n)).pack(side="left", padx=4, pady=3)
        known = {n.casefold() for n in self.settings.get("players") or []}
        if q and q.casefold() not in known:
            ctk.CTkButton(self.suggest_box, text=f"＋  Add “{q}”", height=34, corner_radius=17, font=(FONT, 15, "bold"),
                          fg_color=BLUE_DARK, hover_color=BLUE, command=lambda: self._pick_player(q)
                          ).pack(side="left", padx=4, pady=3)
        elif not q and len(self.settings.get("players") or []) > len(found) + len(self.sel_players):
            ctk.CTkLabel(self.suggest_box, text=f"… {len(self.settings.get('players') or [])} saved names - type to search",
                         font=(FONT, 12), text_color=FAINT).pack(side="left", padx=6)

    def _pick_first_match(self):
        q = self.search_entry.get().strip()
        if not q:
            return
        found = self._matches(q)
        exact = [n for n in found if n.casefold() == q.casefold()]
        self._pick_player((exact or found or [q])[0])

    def _pick_player(self, name):
        name = self.remember_player(name)
        if name is None:
            return
        if name in self.sel_players:
            pass
        elif len(self.sel_players) >= MAX_PLAYERS:
            self.mode_error.configure(text=f"At most {MAX_PLAYERS} players.")
            return
        else:
            self.sel_players.append(name)
        self.mode_error.configure(text="")
        self.search_entry.delete(0, "end")
        self._paint_players()
        self.search_entry.focus_set()

    def _unpick_player(self, name):
        if name in self.sel_players:
            self.sel_players.remove(name)
        self._paint_players()

    def remember_player(self, name):
        """Save a name for good (settings.json) and return it as saved: a name that exists in another
        spelling (anna / Anna) gives the saved one. None for an empty name."""
        name = " ".join(str(name).split())[:24]
        if not name:
            return None
        roster = self.settings.setdefault("players", [])
        for n in roster:
            if n.casefold() == name.casefold():
                return n
        if len(roster) >= MAX_ROSTER:
            return name
        roster.append(name)
        self._save_settings()
        self._make_name_clips([name])
        return name

    def coerce_options(self, key, given):
        """Option values (from the screen or the web page) -> the right types, unknown keys dropped."""
        cls = modes.MODES[key]
        out = {}
        for o in getattr(cls, "OPTIONS", []):
            k, typ = o["key"], o.get("type", "choice")
            v = given.get(k, o.get("default"))
            if typ == "bool":
                out[k] = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")
            elif o.get("choices"):
                match = [c for c in o["choices"] if self._choice_text(c) == self._choice_text(v) or c == v]
                if match:
                    out[k] = match[0]
                elif all(isinstance(c, int) and not isinstance(c, bool) for c in o["choices"]) and \
                        str(v).strip().lstrip("-").isdigit():
                    out[k] = int(v)
                else:
                    out[k] = o.get("default", o["choices"][0])
            elif typ == "int":
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    v = int(o.get("default", 0) or 0)
                out[k] = max(o.get("min", v), min(o.get("max", v), v))
            else:
                out[k] = v
        return out

    def _start_from_modes(self):
        if self.mode_sel is None or modes is None:
            return
        key, kind = self.mode_sel, self.modes_kind
        names = list(self.sel_players)
        if not names:
            self.mode_error.configure(text="Pick at least one player.")
            return
        given = {k: var.get() for k, (o, var) in self.opt_vars.items()}
        opts = self.coerce_options(key, given)
        self.settings.setdefault("chosen", {})[kind] = names
        self.settings.setdefault("mode_options", {})[key] = opts
        self.settings.setdefault("last_mode", {})[kind] = key
        self._save_settings()
        self.start_game(key, names, opts)

    # ------------------------------------------------------------------ players
    def _build_players(self):
        f = ctk.CTkFrame(self.root, fg_color=BG)
        f.grid_columnconfigure(0, weight=1)
        f.grid_rowconfigure(1, weight=1)
        self._screen_head(f, "Players")
        panel = ctk.CTkFrame(f, corner_radius=20, fg_color=PANEL)
        panel.grid(row=1, column=0, sticky="n", pady=(10, 24))
        section_label(panel, "Saved players").pack(anchor="w", padx=32, pady=(26, 6))
        self.roster_box = ctk.CTkScrollableFrame(panel, fg_color="transparent", width=470, height=360)
        self.roster_box.pack(anchor="w", padx=20)
        self.roster_entries = []
        ghost_button(panel, "+  Add player", lambda: self._add_entry(self.roster_box, self.roster_entries, "", "Name",
                                                                     MAX_ROSTER, width=380, numbered="#"),
                     width=160).pack(anchor="w", padx=32, pady=(8, 0))
        ctk.CTkLabel(panel, text="Names are saved for good. On the mode screen you search them by typing; new names are added there too.",
                     font=(FONT, 13), text_color=FAINT).pack(anchor="w", padx=32, pady=(14, 0))
        self.players_error = ctk.CTkLabel(panel, text="", text_color=RED, font=(FONT, 14))
        self.players_error.pack(anchor="w", padx=32)
        primary_button(panel, "Save", self._save_players, height=50, width=480).pack(padx=32, pady=(6, 28))
        return f

    def show_players(self):
        for w in self.roster_box.winfo_children():
            w.destroy()
        self.roster_entries = []
        for n in self.settings.get("players") or [""]:
            self._add_entry(self.roster_box, self.roster_entries, n, "Name", MAX_ROSTER, width=380, numbered="#")
        self.players_error.configure(text="")
        self.show("players")

    def _save_players(self):
        names = [e.get().strip() for e in self.roster_entries if e.get().strip()]
        if not names:
            self.players_error.configure(text="Enter at least one player name.")
            return
        if len({n.casefold() for n in names}) != len(names):
            self.players_error.configure(text="Every player needs a different name.")
            return
        self.settings["players"] = names
        self._save_settings()
        self.show("menu")
        self.toast("Players saved", ACCENT)
        self._make_name_clips(names)              # the caller learns the new names in the background

    def _add_entry(self, box, entries, text, placeholder, limit, width=260, numbered=None):
        if len(entries) >= limit:
            return
        row = ctk.CTkFrame(box, fg_color="transparent")
        row.pack(anchor="w", pady=4)
        tag = None
        if numbered:
            tag = ctk.CTkLabel(row, text="", width=52, font=(FONT, 15), text_color=DIM)
            tag.pack(side="left")
        e = ctk.CTkEntry(row, width=width, height=38, font=(FONT, 17), placeholder_text=placeholder,
                         fg_color=CARD, border_color=LINE)
        if text:
            e.insert(0, text)
        e.pack(side="left")
        e._row, e._tag = row, tag

        def renumber():
            for i, x in enumerate(entries):
                if x._tag is not None:
                    x._tag.configure(text=f"{numbered} {i + 1}" if numbered != "#" else f"{i + 1}.")

        def remove():
            if len(entries) > 1:
                entries.remove(e)
                row.destroy()
                renumber()
        ctk.CTkButton(row, text="✕", width=38, height=38, fg_color=CARD, hover_color=RED_DARK, text_color=DIM,
                      command=remove).pack(side="left", padx=6)
        entries.append(e)
        renumber()

    # ------------------------------------------------------------------ settings
    def _build_settings(self):
        f = ctk.CTkFrame(self.root, fg_color=BG)
        f.grid_columnconfigure(0, weight=1)
        f.grid_rowconfigure(1, weight=1)
        self._screen_head(f, "Settings")
        panel = ctk.CTkScrollableFrame(f, corner_radius=20, fg_color=PANEL, width=760)
        panel.grid(row=1, column=0, sticky="ns", pady=(10, 24))
        section_label(panel, "Cameras").pack(anchor="w", padx=24, pady=(20, 6))
        self.cams_box = ctk.CTkFrame(panel, fg_color="transparent")
        self.cams_box.pack(anchor="w", padx=20)
        self.cam_entries = []
        ghost_button(panel, "+  Add camera",
                     lambda: self._add_entry(self.cams_box, self.cam_entries, "", "IP Webcam URL, webcam number or "
                                             "folder", MAX_CAMERAS, width=520, numbered="Cam"),
                     width=160).pack(anchor="w", padx=24, pady=(6, 0))
        ctk.CTkLabel(panel, text="More cameras from different sides = better scores.  "
                                 "e.g. http://192.168.0.126:8080/video  ·  0  ·  samples/replay\n"
                                 "Calibrate / Set 20 per camera: F12 during a game.",
                     font=(FONT, 13), text_color=FAINT, justify="left").pack(anchor="w", padx=24, pady=(8, 0))

        section_label(panel, "Display").pack(anchor="w", padx=24, pady=(24, 6))
        self.debug_var = ctk.BooleanVar(value=self.debug)
        ctk.CTkSwitch(panel, text="Debug view (camera pictures, log, tools – F12 switches during the game)",
                      variable=self.debug_var, font=(FONT, 15), progress_color=ACCENT).pack(anchor="w", padx=24)
        self.dev_var = ctk.BooleanVar(value=self.developer)
        ctk.CTkSwitch(panel, text="Developer mode (shows the test mode under Play)",
                      variable=self.dev_var, font=(FONT, 15), progress_color=ACCENT).pack(anchor="w", padx=24,
                                                                                           pady=(8, 0))

        section_label(panel, "Web view (phone / tablet)").pack(anchor="w", padx=24, pady=(24, 6))
        row = ctk.CTkFrame(panel, fg_color="transparent")
        row.pack(anchor="w", padx=24)
        self.web_var = ctk.BooleanVar(value=bool(self.settings.get("web", True)))
        ctk.CTkSwitch(row, text="Serve the game in the local network   port", variable=self.web_var,
                      font=(FONT, 15), progress_color=ACCENT).pack(side="left")
        self.port_entry = ctk.CTkEntry(row, width=90, height=34, font=(FONT, 15), fg_color=CARD, border_color=LINE)
        self.port_entry.pack(side="left", padx=8)
        self.web_info = ctk.CTkLabel(panel, text="", font=(FONT, 13), text_color=CYAN, anchor="w")
        self.web_info.pack(anchor="w", padx=24, pady=(6, 0))

        section_label(panel, "Sound & caller").pack(anchor="w", padx=24, pady=(24, 6))
        row = ctk.CTkFrame(panel, fg_color="transparent")
        row.pack(anchor="w", padx=24, fill="x")
        ctk.CTkButton(row, text="🔊  Sound & caller settings…", height=40, corner_radius=12, fg_color=BLUE_DARK,
                      hover_color=BLUE, font=(FONT, 15, "bold"), command=self.show_sound).pack(side="left")
        self.sound_info = ctk.CTkLabel(row, text="", font=(FONT, 13), text_color=DIM, anchor="w")
        self.sound_info.pack(side="left", padx=14)

        section_label(panel, "Files").pack(anchor="w", padx=24, pady=(24, 6))
        row = ctk.CTkFrame(panel, fg_color="transparent")
        row.pack(anchor="w", padx=24)
        ghost_button(row, "Open log folder", lambda: open_in_explorer(LOG_DIR), width=160).pack(side="left")
        ghost_button(row, "Open game database folder", lambda: open_in_explorer(HERE), width=220).pack(side="left",
                                                                                                    padx=8)

        section_label(panel, "Server (Proxmox) – games + photos").pack(anchor="w", padx=24, pady=(24, 6))
        self.server_entries = {}
        for key, label, hint, show in (("server_url", "Address(es)", "dartcam, 192.168.0.50", ""),
                                       ("server_token", "Access key", "printed by the setup script", "•"),
                                       ("pc_name", "This PC", cloudsync.default_pc_name() if cloudsync else "", "")):
            row = ctk.CTkFrame(panel, fg_color="transparent")
            row.pack(anchor="w", padx=24, pady=2)
            ctk.CTkLabel(row, text=label, width=100, anchor="w", font=(FONT, 15)).pack(side="left")
            e = ctk.CTkEntry(row, width=420, height=34, font=(FONT, 15), fg_color=CARD, border_color=LINE,
                             placeholder_text=hint, show=show)
            e.pack(side="left")
            self.server_entries[key] = e
        row = ctk.CTkFrame(panel, fg_color="transparent")
        row.pack(anchor="w", padx=24, pady=2)
        ctk.CTkLabel(row, text="Photos", width=100, anchor="w", font=(FONT, 15)).pack(side="left")
        self.keep_var = ctk.StringVar(value=KEEP_PHOTOS[0][0])
        ctk.CTkOptionMenu(row, values=[t for t, _ in KEEP_PHOTOS], variable=self.keep_var, width=420, height=34,
                          font=(FONT, 15), fg_color=CARD, button_color=CARD_HI, button_hover_color=LINE
                          ).pack(side="left")
        row = ctk.CTkFrame(panel, fg_color="transparent")
        row.pack(anchor="w", padx=24, pady=(6, 0), fill="x")
        ghost_button(row, "Test connection", self._server_test, width=150).pack(side="left")
        ghost_button(row, "Open server page", self._server_page, width=150).pack(side="left", padx=(8, 0))
        self.server_info = ctk.CTkLabel(row, text="", font=(FONT, 13), text_color=DIM, anchor="w", justify="left",
                                        wraplength=480)
        self.server_info.pack(side="left", padx=14)
        ctk.CTkLabel(panel, text="Several addresses with commas – the Tailscale name and the IP at home; the one "
                                 "that answers is used. Set up the server: proxmox/dartcam-lxc.sh on the Proxmox "
                                 "host (see README). Updates come from the server too. Empty = no server; "
                                 "everything also stays on this PC.",
                     font=(FONT, 13), text_color=FAINT, justify="left", wraplength=700).pack(anchor="w", padx=24,
                                                                                               pady=(6, 0))

        section_label(panel, "Updates (Proxmox server / GitHub)").pack(anchor="w", padx=24, pady=(24, 6))
        row = ctk.CTkFrame(panel, fg_color="transparent")
        row.pack(anchor="w", padx=24, fill="x")
        self.update_btn = ctk.CTkButton(row, text="Check for updates", height=40, width=200, corner_radius=12,
                                        fg_color=BLUE_DARK, hover_color=BLUE, font=(FONT, 15, "bold"),
                                        command=self._update_click)
        self.update_btn.pack(side="left")
        self.update_info = ctk.CTkLabel(row, text=self._update_installed_text(), font=(FONT, 13), text_color=DIM,
                                        anchor="w", justify="left", wraplength=480)
        self.update_info.pack(side="left", padx=14)
        self._update_state = None             # None / ("available", info) / ("restart",)

        self.settings_error = ctk.CTkLabel(panel, text="", text_color=RED, font=(FONT, 14), wraplength=680,
                                           justify="left")
        self.settings_error.pack(anchor="w", padx=24, pady=(14, 0))
        primary_button(panel, "Save", self._save_settings_screen, height=50).pack(fill="x", padx=24, pady=(6, 24))
        return f

    # ------------------------------------------------------------------ updates (updater.py)
    def _update_installed_text(self):
        if updater is None:
            return "updater.py could not be loaded"
        if updater.is_git_checkout():
            return "Developer copy (git) – update with git pull"
        i = updater.installed()
        if not i.get("version"):
            return "Installed version unknown"
        return f"Installed: {i['version'][:7]} from {i.get('date', '?')}"

    def _update_click(self):
        if updater is None:
            return
        state = self._update_state
        if state and state[0] == "restart":
            self._restart_after_close = True
            self.close()
            return
        self.update_btn.configure(state="disabled")
        if state and state[0] == "available":
            info = state[1]
            self.update_info.configure(text="downloading …", text_color=CYAN)

            def work():
                try:
                    changed = updater.update(info, progress=lambda t: self.events.put(
                        ("call", self._update_msg, t, CYAN)))
                    self.events.put(("call", self._update_done, changed, None))
                except Exception as e:
                    self.events.put(("call", self._update_done, None, str(e)))
        else:
            self.update_info.configure(text="checking GitHub …", text_color=CYAN)

            def work():
                try:
                    self.events.put(("call", self._update_checked, updater.check(), None))
                except Exception as e:
                    self.events.put(("call", self._update_checked, None, str(e)))
        threading.Thread(target=work, name="update", daemon=True).start()

    # ------------------------------------------------------------------ server sync (cloudsync.py)
    def _server_values(self):
        return {k: e.get().strip() for k, e in self.server_entries.items()}

    def _server_status_text(self):
        if cloudsync is None:
            return "cloudsync.py could not be loaded", RED
        if self.cloud is None or not self.settings.get("server_url"):
            return "not set up", DIM
        st = self.cloud.status()
        color = {True: ACCENT, False: RED}.get(st.get("ok"), DIM)
        text = ("⏳ " if st.get("busy") else "") + st.get("text", "")
        if st.get("shared"):                     # the games of the other PCs could not be read
            text, color = text + "\n⚠ " + st["shared"], ORANGE if st.get("ok") else color
        return text, color

    def _cloud_imported(self, res):
        """Games / names of other PCs arrived (cloudsync.import_others) - GUI thread."""
        roster = self.settings.setdefault("players", [])
        have = {n.casefold() for n in roster}
        new = [n for n in res.get("names") or [] if n.casefold() not in have]
        if new:
            roster.extend(new[:max(0, MAX_ROSTER - len(roster))])
            self._save_settings()
        self._history_rev += 1                   # the statistics (window + web page) read history.db again
        parts = [f"{res['games']} game(s) of {', '.join(res['pcs'])}"]
        if new:
            parts.append(f"new players: {', '.join(new[:8])}" + (" …" if len(new) > 8 else ""))
        if res.get("deleted"):
            parts.append(f"{res['deleted']} game(s) deleted on another PC")
        self.log("Server: " + " · ".join(parts), "ok")

    def _server_page(self):
        """The server's web page in the browser; the access key goes into the clipboard for its login."""
        if cloudsync is None:
            return
        v = self._server_values()
        cl = cloudsync.Client(v["server_url"], v["server_token"], v["pc_name"])
        if not cl.urls:
            self.server_info.configure(text="Enter the address first.", text_color=ORANGE)
            return
        import webbrowser
        webbrowser.open(cl.url + "/")
        if v["server_token"]:
            self.root.clipboard_clear()
            self.root.clipboard_append(v["server_token"])
            self.server_info.configure(text="Opened in the browser – the access key is in the clipboard "
                                            "(paste it to log in once).", text_color=CYAN)

    def _server_test(self):
        if cloudsync is None:
            return
        v = self._server_values()
        if not v["server_url"]:
            self.server_info.configure(text="Enter the address first.", text_color=ORANGE)
            return
        self.server_info.configure(text="connecting …", text_color=CYAN)

        def work():
            try:
                cl = cloudsync.Client(v["server_url"], v["server_token"], v["pc_name"])
                r = cl.ping()
                text, color = f"✓ connected via {cl.url} – {r.get('free_gb', '?')} GB free on the server", ACCENT
            except Exception as e:
                text, color = f"⚠ {e}", RED
            self.events.put(("call", lambda: self.server_info.configure(text=text, text_color=color)))
        threading.Thread(target=work, name="server-test", daemon=True).start()

    def _update_msg(self, text, color=DIM):
        self.update_info.configure(text=text, text_color=color)

    def _update_checked(self, info, error):
        self.update_btn.configure(state="normal")
        if error:
            self._update_msg(f"⚠ {error}", RED)
            return
        src = "the Proxmox server" if info.get("source") == "server" else "GitHub"
        if info["git"]:
            self._update_msg(f"{src} has {info['short']} ({info['date']}). This is a git copy – use git pull.", DIM)
        elif info["available"]:
            self._update_state = ("available", info)
            self.update_btn.configure(text="⬇  Install update", fg_color=ACCENT_DARK, hover_color=ACCENT)
            self._update_msg(f"New from {src}: {info['short']} from {info['date']} – {info['message']}", CYAN)
        else:
            self._update_msg(f"Up to date ({info['short']} from {info['date']}, checked on {src})", DIM)

    def _update_done(self, changed, error):
        self.update_btn.configure(state="normal")
        if error:
            self._update_msg(f"⚠ {error}", RED)
            self.log(f"Update failed: {error}", "warn")
            return
        self.log(f"Update installed: {len(changed)} file(s) – " + ", ".join(changed[:12]))
        self._update_state = ("restart",)
        self.update_btn.configure(text="↻  Restart now")
        self._update_msg(f"Installed ({len(changed)} files changed). Restart to use it – "
                         f"the running game is saved.", CYAN)

    def show_settings(self, error=""):
        for w in self.cams_box.winfo_children():
            w.destroy()
        self.cam_entries = []
        for src in self.settings["sources"]:
            self._add_entry(self.cams_box, self.cam_entries, src, "IP Webcam URL, webcam number or folder",
                            MAX_CAMERAS, width=520, numbered="Cam")
        self.debug_var.set(self.debug)
        self.dev_var.set(self.developer)
        for k, e in self.server_entries.items():
            e.delete(0, "end")
            if self.settings.get(k):
                e.insert(0, str(self.settings[k]))
        days = self.settings.get("photo_keep_days") or 0
        self.keep_var.set(next((t for t, d in KEEP_PHOTOS if d == days), KEEP_PHOTOS[0][0]))
        text, color = self._server_status_text()
        self.server_info.configure(text=text, text_color=color)
        self.web_var.set(bool(self.settings.get("web", True)))
        self.port_entry.delete(0, "end")
        self.port_entry.insert(0, str(self.settings.get("web_port", 8000)))
        self.web_info.configure(text=f"📱 open {self._web_url} on a phone / tablet in the same Wi-Fi"
                                if self.web is not None else "Web view is off.")
        self.settings_error.configure(text=error)
        if self.sound is None:
            self.sound_info.configure(text="No sound: " + ("pip install pygame-ce" if sound is not None
                                                           else "sound.py could not be loaded"))
        else:
            cfg = self.sound.settings
            self.sound_info.configure(text=("on" if cfg.get("enabled") else "off") +
                                      f"   ·   voice: {self.sound.pack_name or 'none yet'}")
        self.show("settings")

    def _save_settings_screen(self):
        sources = [e.get().strip() for e in self.cam_entries if e.get().strip()]
        try:
            port = int(self.port_entry.get().strip())
        except ValueError:
            port = -1
        server = self._server_values()
        if server["server_url"] and cloudsync is not None:
            server["server_url"] = ", ".join(cloudsync.addresses(server["server_url"]))
        self.settings.update(server)            # saved by apply_settings below
        self.settings["photo_keep_days"] = dict(KEEP_PHOTOS).get(self.keep_var.get(), 0)
        self.settings["developer"] = bool(self.dev_var.get())        # saved by apply_settings below
        err = self.apply_settings(sources, bool(self.web_var.get()), port, debug=bool(self.debug_var.get()))
        if err:
            self.settings_error.configure(text=err)
            return
        if self.cloud is not None and server["server_url"]:
            self.cloud.sync_now()
        self.show("menu")
        self.toast("Settings saved", ACCENT)

    def apply_settings(self, sources, web_on, port, debug=None):
        """Cameras + web view (Settings screen and web page). Returns an error text or None."""
        if not sources:
            return "Enter at least one camera."
        if len(set(sources)) != len(sources):
            return "The same camera is entered twice."
        if not 1024 <= port <= 65535:
            return "The port must be a number between 1024 and 65535."
        restart_web = web_on and (self.web is None or port != self.settings.get("web_port"))
        changed_cams = sources != self.settings["sources"]
        self.settings.update(sources=sources, web=web_on, web_port=port)
        if debug is not None:
            self.settings["debug"] = debug
        self._save_settings()
        if self.web is not None and (not web_on or restart_web):
            self.web.stop()
            self.web = None
            self.log("Web view stopped")
        if restart_web:
            self._start_web()
        self._update_web_labels()
        self._apply_mode()
        if changed_cams and self.game is not None:
            self._connect_cameras()
        return None

    def _start_web(self):
        self.web = WebView(self.engine.events, int(self.settings.get("web_port", 8000)))
        self.web.history = self.history                 # /api/stats reads history.db (thread-safe)
        if self.web.start():
            self._web_url = self.web.url              # (finding the LAN address opens a socket: once)
            self.log(f"Web view: open {self._web_url} on a phone / tablet in the same network", "ok")
            if hasattr(self.web, "set_catalog"):
                self.web.set_catalog(self.mode_catalog())
        else:
            self.log(self.web.error, "warn")
            self.web = None
        self._published_summary = None
        if hasattr(self, "frames"):
            self._publish()

    def _update_web_labels(self):
        if hasattr(self, "web_label"):
            self.web_label.configure(text=f"📱 {self._web_url}" if self.web is not None else "")

    # ------------------------------------------------------------------ sound & caller screen
    SOUND_SWITCHES = [
        ("call_scores", "Call the score of every visit (X01)"),
        ("call_bust", "Call \"Bust\""),
        ("call_require", "Call \"you require …\" when a player can check out"),
        ("call_names", "Say the players' names (\"Anna, you require 40\", \"… to throw first\")"),
        ("call_game_shot", "Call \"Game shot and the leg / set / match\""),
        ("call_game_on", "Call \"Game on\" at the start of a game and of every leg"),
        ("call_target", "Training: call the next target (\"Double sixteen\")"),
    ]
    EFFECT_SWITCHES = [
        ("effects", "Sound effects (hit / miss tones, bust)"),
        ("dart_click", "A click when a dart is detected"),
        ("fanfare_180", "Fanfare after 180 and game shot"),
        ("interrupt", "A new call cuts off the one that is still running"),
    ]
    GRID_COLS, CELL_W, CELL_H = 19, 40, 28

    def _build_sound(self):
        f = ctk.CTkFrame(self.root, fg_color=BG)
        f.grid_columnconfigure(0, weight=1)
        f.grid_rowconfigure(1, weight=1)
        _, _, _, sub = self._screen_head(f, "Sound & caller", back_text="←  Settings", back=self.show_settings)
        sub.configure(text="every change is used and saved right away")
        panel = ctk.CTkScrollableFrame(f, corner_radius=20, fg_color=PANEL, width=860)
        panel.grid(row=1, column=0, sticky="ns", pady=(10, 24))
        self.snd_vars = {}
        P = dict(anchor="w", padx=24)

        if self.sound is None:
            box = ctk.CTkFrame(panel, fg_color="transparent")
            box.pack(fill="x", pady=40)
            ctk.CTkLabel(box, text="🔇", font=(FONT, 48)).pack()
            why = ("pygame-ce is missing or there is no audio device:  pip install pygame-ce"
                   if sound is not None else "sound.py could not be loaded (see throwlog/app.log)")
            ctk.CTkLabel(box, text="No sound", font=(FONT, 24, "bold"), text_color=TEXT).pack()
            ctk.CTkLabel(box, text=why, font=(FONT, 15), text_color=DIM).pack(pady=(4, 0))
            return f

        # -- master
        section_label(panel, "Sound").pack(**P, pady=(20, 6))
        row = ctk.CTkFrame(panel, fg_color="transparent")
        row.pack(**P, fill="x")
        v = self.snd_vars["enabled"] = ctk.BooleanVar()
        ctk.CTkSwitch(row, text="Sound on  (F9 / 🔊 in the game)", variable=v, font=(FONT, 15, "bold"),
                      progress_color=ACCENT, command=self._sound_changed).pack(side="left")
        for key, label in (("volume", "Caller volume"), ("effects_volume", "Effects volume"),
                           ("gap_ms", "Pause between words (ms)")):
            row = ctk.CTkFrame(panel, fg_color="transparent")
            row.pack(**P, fill="x", pady=(8, 0))
            ctk.CTkLabel(row, text=label, width=210, anchor="w", font=(FONT, 15), text_color=TEXT).pack(side="left")
            v = self.snd_vars[key] = ctk.IntVar()
            hi = 400 if key == "gap_ms" else 100
            val = ctk.CTkLabel(row, text="", width=50, font=(FONT, 15, "bold"), text_color=CYAN)
            ctk.CTkSlider(row, from_=0, to=hi, number_of_steps=hi // (20 if key == "gap_ms" else 5), variable=v,
                          width=380, progress_color=ACCENT,
                          command=lambda _v, lab=val, var=v: (lab.configure(text=str(var.get())),
                                                               self._sound_changed())).pack(side="left", padx=8)
            val.pack(side="left")
            v._label = val

        # -- voice packs
        section_label(panel, "Caller voice").pack(**P, pady=(26, 6))
        row = ctk.CTkFrame(panel, fg_color="transparent")
        row.pack(**P, fill="x")
        self.pack_menu = ctk.CTkOptionMenu(row, values=["–"], width=260, height=36, font=(FONT, 15),
                                           fg_color=CARD_HI, button_color=LINE, command=self._pick_pack)
        self.pack_menu.pack(side="left")
        ghost_button(row, "▶  Hear it", lambda: self._sound_demo(), width=110).pack(side="left", padx=8)
        ghost_button(row, "Open sounds folder", lambda: open_in_explorer(sound.SOUND_DIR), width=170
                     ).pack(side="left")
        self.pack_info = ctk.CTkLabel(panel, text="", font=(FONT, 13), text_color=FAINT, anchor="w", justify="left")
        self.pack_info.pack(**P, pady=(6, 0))

        make = ctk.CTkFrame(panel, corner_radius=14, fg_color=CARD)
        make.pack(**P, fill="x", pady=(12, 0))
        ctk.CTkLabel(make, text="Make a new voice", font=(FONT, 15, "bold"), text_color=TEXT
                     ).pack(anchor="w", padx=16, pady=(12, 2))
        ctk.CTkLabel(make, text="Every score 0–180 and all phrases in one voice (about 1 minute, needs the internet "
                                "for the natural voices – afterwards it works offline).\nYou can also replace any "
                                "file in the pack folder by your own recording (e.g. 180.mp3).",
                     font=(FONT, 12), text_color=DIM, justify="left").pack(anchor="w", padx=16)
        row = ctk.CTkFrame(make, fg_color="transparent")
        row.pack(anchor="w", padx=16, pady=(8, 14), fill="x")
        self._voice_choices = self._voice_list()
        self.voice_menu = ctk.CTkOptionMenu(row, values=[lab for _, lab, _ in self._voice_choices] or ["–"],
                                            width=300, height=36, font=(FONT, 14), fg_color=CARD_HI,
                                            button_color=LINE, dynamic_resizing=False)
        self.voice_menu.pack(side="left")
        ghost_button(row, "More voices", self._load_more_voices, width=110).pack(side="left", padx=6)
        self.voice_btn = ctk.CTkButton(row, text="Make voice pack", height=36, width=160, corner_radius=10,
                                       fg_color=ACCENT_DARK, hover_color="#388e3c", font=(FONT, 14, "bold"),
                                       command=self._make_voice)
        self.voice_btn.pack(side="left", padx=6)
        self.voice_progress = ctk.CTkLabel(make, text="", font=(FONT, 13), text_color=CYAN, anchor="w")
        self.voice_progress.pack(anchor="w", padx=16, pady=(0, 10))

        # -- what is said
        section_label(panel, "What the caller says").pack(**P, pady=(26, 6))
        for key, label in self.SOUND_SWITCHES:
            v = self.snd_vars[key] = ctk.BooleanVar()
            ctk.CTkSwitch(panel, text=label, variable=v, font=(FONT, 15), progress_color=ACCENT,
                          command=self._sound_changed).pack(**P, pady=3)
            if key == "call_require":
                row = ctk.CTkFrame(panel, fg_color="transparent")
                row.pack(anchor="w", padx=72, pady=(0, 4))
                ctk.CTkLabel(row, text="only when the rest is at most", font=(FONT, 14), text_color=DIM
                             ).pack(side="left")
                rv = self.snd_vars["require_max"] = ctk.IntVar()
                lab = ctk.CTkLabel(row, text="", width=44, font=(FONT, 14, "bold"), text_color=CYAN)
                ctk.CTkSlider(row, from_=2, to=170, number_of_steps=168, variable=rv, width=260,
                              progress_color=ACCENT,
                              command=lambda _v, lab=lab, var=rv: (lab.configure(text=str(var.get())),
                                                                    self._sound_changed())).pack(side="left", padx=8)
                lab.pack(side="left")
                rv._label = lab
        row = ctk.CTkFrame(panel, fg_color="transparent")
        row.pack(**P, pady=(8, 0))
        ctk.CTkLabel(row, text="Call every single dart (\"Treble twenty\"):", font=(FONT, 15), text_color=TEXT
                     ).pack(side="left")
        self.darts_seg = ctk.CTkSegmentedButton(row, values=["Off", "Training", "Always"], font=(FONT, 14),
                                                selected_color=ACCENT_DARK, selected_hover_color="#388e3c",
                                                command=lambda _v: self._sound_changed())
        self.darts_seg.pack(side="left", padx=10)

        # -- the numbers
        section_label(panel, "Which scores are called").pack(**P, pady=(26, 4))
        ctk.CTkLabel(panel, text="Click a number to switch it on / off (drag to paint several).  Right-click: "
                                 "hear it.  Green = called.", font=(FONT, 12), text_color=DIM).pack(**P)
        row = ctk.CTkFrame(panel, fg_color="transparent")
        row.pack(**P, pady=(6, 4))
        for name, text in sound.NUMBER_PRESETS.items():
            ghost_button(row, name, lambda t=text: self._set_numbers(sound.parse_numbers(t)), width=96,
                         height=30).pack(side="left", padx=(0, 6))
        rows = (181 + self.GRID_COLS - 1) // self.GRID_COLS
        self.num_canvas = tk.Canvas(panel, width=self.GRID_COLS * self.CELL_W + 2, height=rows * self.CELL_H + 2,
                                    bg=PANEL, highlightthickness=0, cursor="hand2")
        self.num_canvas.pack(**P, pady=(4, 4))
        self.num_canvas.bind("<Button-1>", self._num_press)
        self.num_canvas.bind("<B1-Motion>", self._num_drag)
        self.num_canvas.bind("<ButtonRelease-1>", lambda e: self._sound_changed())
        self.num_canvas.bind("<Button-3>", self._num_hear)
        row = ctk.CTkFrame(panel, fg_color="transparent")
        row.pack(**P, fill="x", pady=(2, 0))
        ctk.CTkLabel(row, text="as text:", font=(FONT, 13), text_color=DIM).pack(side="left")
        self.num_entry = ctk.CTkEntry(row, width=560, height=32, font=(FONT, 14), fg_color=CARD, border_color=LINE)
        self.num_entry.pack(side="left", padx=8)
        self.num_entry.bind("<Return>", lambda e: self._set_numbers(sound.parse_numbers(self.num_entry.get())))
        self.num_entry.bind("<FocusOut>", lambda e: self._set_numbers(sound.parse_numbers(self.num_entry.get())))
        self._numbers = set(range(181))
        self._paint_mode = True

        # -- effects
        section_label(panel, "Effects").pack(**P, pady=(26, 6))
        for key, label in self.EFFECT_SWITCHES:
            v = self.snd_vars[key] = ctk.BooleanVar()
            ctk.CTkSwitch(panel, text=label, variable=v, font=(FONT, 15), progress_color=ACCENT,
                          command=self._sound_changed).pack(**P, pady=3)
        row = ctk.CTkFrame(panel, fg_color="transparent")
        row.pack(**P, pady=(8, 0))
        ctk.CTkLabel(row, text="Listen:", font=(FONT, 14), text_color=DIM).pack(side="left", padx=(0, 6))
        for e in sound.EFFECTS:
            ghost_button(row, e, lambda e=e: self.sound.effect(e, force=True), width=78, height=30
                         ).pack(side="left", padx=(0, 6))
        ctk.CTkLabel(panel, text="Own effect sounds: put e.g. hit.wav or fanfare.mp3 into sounds/effects/.",
                     font=(FONT, 12), text_color=FAINT).pack(**P, pady=(6, 0))

        # -- try it
        section_label(panel, "Try it").pack(**P, pady=(26, 6))
        row = ctk.CTkFrame(panel, fg_color="transparent")
        row.pack(**P, pady=(0, 28))
        for text, parts in (("26", ["26"]), ("100", ["100"]), ("140", ["140"]), ("180", ["180"]),
                            ("No score", ["0"]), ("Bust", ["bust"]),
                            ("You require 32", ["name:" + (self.settings.get("players") or ["?"])[0],
                                                "you_require", "32"]),
                            ("Game shot", ["game_shot", "and_the_match"])):
            ghost_button(row, text, lambda p=parts: self._sound_try(p), width=max(60, 12 * len(text)), height=32
                         ).pack(side="left", padx=(0, 6))
        return f

    def _voice_list(self, more=None):
        """[(voice id, label, engine)] for the "make a voice" menu."""
        out = []
        if voicepack is not None:
            if voicepack.edge_available():
                out += [(k, lab, "edge") for k, lab in (more or voicepack.EDGE_VOICES)]
            out += [(k, lab, "sapi") for k, lab in getattr(self, "_sapi_voices", [])]
        return out

    def _load_more_voices(self):
        if voicepack is None:
            return
        self._voice_msg("loading the voice list…")

        def work():
            more = voicepack.edge_voices() if voicepack.edge_available() else None
            sapi = voicepack.sapi_voices()
            self.events.put(("call", self._more_voices_ready, more, sapi))
        threading.Thread(target=work, name="voices", daemon=True).start()

    def _more_voices_ready(self, more, sapi):
        self._sapi_voices = sapi
        self._voice_choices = self._voice_list(more)
        self.voice_menu.configure(values=[lab for _, lab, _ in self._voice_choices] or ["–"])
        self._voice_msg(f"{len(self._voice_choices)} voices (Windows voices work offline)")

    def _make_voice(self):
        if voicepack is None or (self._voice_maker is not None and self._voice_maker.is_alive()):
            return
        lab = self.voice_menu.get()
        choice = next((c for c in self._voice_choices if c[1] == lab), None)
        if choice is None:
            self.voice_progress.configure(text="Pick a voice first (More voices loads the list).")
            return
        self.start_voice_maker(*choice)

    def start_voice_maker(self, vid, label, engine):
        if voicepack is None or self.sound is None or (self._voice_maker is not None and self._voice_maker.is_alive()):
            return False
        name = sound.safe_file_name(label.split("–")[0].split("(")[0].strip() or vid)
        if engine == "sapi":
            name += " (Windows)"
        self._voice_maker = m = voicepack.Maker(name, vid, engine)
        m.start()
        self.voice_btn.configure(state="disabled")
        self._poll_voice_maker()
        return True

    def _voice_msg(self, text, color=CYAN):
        self.voice_progress.configure(text=text, text_color=color)
        self._voice_status = {"text": text, "level": {RED: "error", ORANGE: "warn", ACCENT_HI: "ok"}.get(color, "info"),
                              "running": self._voice_maker is not None and self._voice_maker.is_alive()}
        self._publish()

    def _poll_voice_maker(self):
        m = self._voice_maker
        if m is None:
            return
        done, total = m.progress
        if m.is_alive():
            self._voice_msg(f"making '{m.args[0]}' …  {done} / {total or '?'} clips")
            self.root.after(300, self._poll_voice_maker)
            return
        self.voice_btn.configure(state="normal")
        if m.error:
            self._voice_msg(f"failed: {m.error}", RED)
            return
        path, failed = m.result
        name = os.path.basename(path)
        msg = f"'{name}' is ready" + (f" – {len(failed)} clips failed ({failed[0][1][:80]})" if failed else "")
        self._voice_msg(msg, ORANGE if failed else ACCENT_HI)
        self.settings.setdefault("sound", {})["pack"] = name
        self.sound.configure(self.settings["sound"])
        self.sound.load_pack(name)
        self._save_settings()
        self._fill_pack_menu()
        self._make_name_clips(self.settings.get("players") or [])
        self.sound.say(["game_on"], force=True)

    def _fill_pack_menu(self):
        ps = self._packs = sound.packs()
        names = [p["name"] for p in ps]
        self.pack_menu.configure(values=names or ["(no voice yet – make one below)"])
        cur = self.sound.pack_name
        self.pack_menu.set(cur or (names[0] if names else "(no voice yet – make one below)"))
        p = next((x for x in ps if x["name"] == cur), None)
        if p:
            eng = {"edge": "neural voice", "sapi": "Windows voice"}.get(p["engine"], p["engine"] or "own recordings")
            self.pack_info.configure(text=f"{p['clips']} clips  ·  {p['voice'] or '–'}  ·  "
                                          f"{'German' if p['lang'] == 'de' else 'English'}  ·  {eng}\n{p['path']}")
        else:
            self.pack_info.configure(text="No voice pack yet: make one below (or put your own recordings into "
                                          "sounds/<name>/0.mp3 … 180.mp3).")

    def _pick_pack(self, name):
        if self.sound is None or name not in [p["name"] for p in sound.packs()]:
            return
        self.settings.setdefault("sound", {})["pack"] = name
        self.sound.configure(self.settings["sound"])
        self.sound.load_pack(name)
        self._save_settings()
        self._fill_pack_menu()
        self._make_name_clips(self.settings.get("players") or [])
        self.root.after(250, lambda: self._sound_demo())

    def _sound_demo(self):
        if self.sound is not None:
            self.sound.say(["game_on", 400, "180"], force=True)

    def _sound_try(self, parts):
        if self.sound is None:
            return
        if parts[0].startswith("name:"):
            self._make_name_clips([parts[0][5:]])
        if parts == ["180"] and self.sound.settings.get("fanfare_180", True):
            self.sound.effect("fanfare", force=True)
        self.sound.say(parts, force=True)

    def show_sound(self):
        if self.sound is not None:
            cfg = dict(sound.DEFAULTS, **(self.settings.get("sound") or {}))
            for k, v in self.snd_vars.items():
                v.set(cfg[k])
                if hasattr(v, "_label"):
                    v._label.configure(text=str(cfg[k]))
            self.darts_seg.set({"off": "Off", "always": "Always"}.get(cfg["call_darts"], "Training"))
            self._numbers = sound.parse_numbers(cfg["numbers"])
            self._draw_numbers()
            self._fill_pack_menu()
            self.voice_progress.configure(text_color=CYAN)
        self.show("sound")

    def _sound_changed(self):
        if self.sound is None:
            return
        cfg = self.settings.setdefault("sound", {})
        for k, v in self.snd_vars.items():
            cfg[k] = v.get()
        cfg["call_darts"] = {"Off": "off", "Always": "always"}.get(self.darts_seg.get(), "training")
        cfg["numbers"] = sound.format_numbers(self._numbers)
        cfg["pack"] = self.sound.pack_name
        self.sound.configure(cfg)
        self._paint_sound_btn()
        self._publish()
        if getattr(self, "_sound_save_job", None) is not None:
            self.root.after_cancel(self._sound_save_job)
        self._sound_save_job = self.root.after(500, self._sound_save)

    def _sound_save(self):
        self._sound_save_job = None
        self._save_settings()

    # the 0..180 grid
    def _num_at(self, e):
        c, r = int(e.x // self.CELL_W), int(e.y // self.CELL_H)
        n = r * self.GRID_COLS + c
        return n if 0 <= c < self.GRID_COLS and 0 <= n <= 180 else None

    def _draw_numbers(self):
        cv_ = self.num_canvas
        cv_.delete("all")
        for n in range(181):
            r, c = divmod(n, self.GRID_COLS)
            x, y = c * self.CELL_W + 1, r * self.CELL_H + 1
            on = n in self._numbers
            cv_.create_rectangle(x + 1, y + 1, x + self.CELL_W - 2, y + self.CELL_H - 2, width=0,
                                 fill=(GOLD_DIM if n == 180 else ACCENT_DARK) if on else CARD, tags=f"n{n}")
            cv_.create_text(x + self.CELL_W / 2, y + self.CELL_H / 2, text=str(n), font=(FONT, 10, "bold"),
                            fill=TEXT if on else FAINT)
        self.num_entry.delete(0, "end")
        self.num_entry.insert(0, sound.format_numbers(self._numbers))

    def _num_press(self, e):
        n = self._num_at(e)
        if n is None:
            return
        self._paint_mode = n not in self._numbers
        self._num_set(n)

    def _num_drag(self, e):
        n = self._num_at(e)
        if n is not None and (n in self._numbers) != self._paint_mode:
            self._num_set(n)

    def _num_set(self, n):
        if self._paint_mode:
            self._numbers.add(n)
        else:
            self._numbers.discard(n)
        self._draw_numbers()

    def _num_hear(self, e):
        n = self._num_at(e)
        if n is not None and self.sound is not None:
            self.sound.say([str(n)], force=True)

    def _set_numbers(self, nums):
        self._numbers = set(nums)
        self._draw_numbers()
        self._sound_changed()

    # ------------------------------------------------------------------ statistics (history.db)
    def _build_stats(self):
        f = ctk.CTkFrame(self.root, fg_color=BG)
        f.grid_columnconfigure(0, weight=1)
        f.grid_rowconfigure(2, weight=1)
        _, _, _, self.stats_sub = self._screen_head(f, "Statistics")
        bar = ctk.CTkFrame(f, fg_color="transparent", width=980, height=40)
        bar.grid(row=1, column=0, pady=(0, 8))
        bar.pack_propagate(False)
        menu = dict(height=36, font=(FONT, 15), fg_color=CARD_HI, button_color=LINE, dynamic_resizing=False)
        ctk.CTkLabel(bar, text="Player", font=(FONT, 14), text_color=DIM).pack(side="left", padx=(0, 6))
        self.st_player = ctk.CTkOptionMenu(bar, values=["Overview"], width=200,
                                           command=lambda _v: self._stats_filter(), **menu)
        self.st_player.pack(side="left")
        ctk.CTkLabel(bar, text="Games", font=(FONT, 14), text_color=DIM).pack(side="left", padx=(18, 6))
        self.st_scope = ctk.CTkOptionMenu(bar, values=[v[0] for v in history.SCOPES.values()] if history else ["All"],
                                          width=170, command=lambda _v: self._stats_filter(), **menu)
        self.st_scope.pack(side="left")
        ctk.CTkLabel(bar, text="Mode", font=(FONT, 14), text_color=DIM).pack(side="left", padx=(18, 6))
        self.st_mode = ctk.CTkOptionMenu(bar, values=["All modes"], width=190,
                                         command=lambda _v: self._stats_filter(), **menu)
        self.st_mode.pack(side="left")
        self.stats_list = ctk.CTkScrollableFrame(f, fg_color="transparent", width=980)
        self.stats_list.grid(row=2, column=0, sticky="ns", pady=(0, 20))
        self._st_modes = {}
        return f

    def _scope_key(self):
        lab = self.st_scope.get()
        return next((k for k, v in history.SCOPES.items() if v[0] == lab), "all") if history else "all"

    def _mode_filter(self):
        return self._st_modes.get(self.st_mode.get())

    def show_stats(self, player=None):
        self._record_session()                     # the running game is in the database too
        if player is not None:
            self.st_player.set(player)
        self._stats_filter()
        self.show("stats")

    def _stats_filter(self):
        box = self.stats_list
        for w in box.winfo_children():
            w.destroy()
        db = self.history
        if db is None:
            self._stats_empty("The game database could not be opened", "See throwlog/app.log (F12 → log).")
            return
        try:
            players = db.players()
            names = [p["name"] for p in players]
            self.st_player.configure(values=["Overview"] + names)
            if self.st_player.get() not in names:
                self.st_player.set("Overview")
            player = self.st_player.get() if self.st_player.get() in names else None
            modes_ = db.modes_played(player)
            self._st_modes = {"All modes": None}
            for key, title in modes_:
                lab = self._mode_title(key, title)
                self._st_modes[lab] = key
            self.st_mode.configure(values=list(self._st_modes))
            if self.st_mode.get() not in self._st_modes:
                self.st_mode.set("All modes")
            total = len(db.games())
            self.stats_sub.configure(text=f"{total} game{'s' if total != 1 else ''} saved · {len(names)} players")
            if not players:
                self._stats_empty("No games yet", "Play or train – every game is saved here for good, with "
                                                  "every dart.")
                return
            if player is None:
                self._stats_overview(db)
            else:
                self._stats_player(db, player)
        except Exception:
            self._error("the statistics", traceback.format_exc())

    def _mode_title(self, key, title=None):
        if modes is not None and key in modes.MODES:
            return modes.MODES[key].title if key != "x01" else "X01"
        return title or str(key)

    def _stats_empty(self, title, text):
        box = ctk.CTkFrame(self.stats_list, corner_radius=20, fg_color=PANEL)
        box.pack(fill="x", pady=40, padx=8)
        ctk.CTkLabel(box, text="📊", font=(FONT, 48)).pack(pady=(30, 0))
        ctk.CTkLabel(box, text=title, font=(FONT, 24, "bold"), text_color=TEXT).pack()
        ctk.CTkLabel(box, text=text, font=(FONT, 15), text_color=DIM).pack(pady=(4, 30), padx=30)

    def _table(self, parent, head, rows, widths, on_click=None, accent=None, tips=None):
        """A simple table: head [str], rows [[str]], on_click(i) per row, tips [str] hover text per column."""
        t = ctk.CTkFrame(parent, corner_radius=16, fg_color=PANEL)
        t.grid_columnconfigure(0, weight=1)                 # the name column takes the spare width
        for c, (h, w) in enumerate(zip(head, widths)):
            hl = ctk.CTkLabel(t, text=h, width=w, anchor="w" if c == 0 else "e", font=(FONT, 12),
                              text_color=FAINT, padx=16 if c in (0, len(head) - 1) else 6)
            hl.grid(row=0, column=c, pady=(10, 2), sticky="ew")
            if tips and c < len(tips):
                add_tip(tips[c], hl)
        for r, row in enumerate(rows):
            bg = CARD if r % 2 == 0 else PANEL
            cells = []
            for c, (v, w) in enumerate(zip(row, widths)):
                lab = ctk.CTkLabel(t, text=v, width=w, anchor="w" if c == 0 else "e", fg_color=bg, corner_radius=0,
                                   font=(FONT, 15, "bold") if c == 0 else (FONT, 15),
                                   text_color=(accent or TEXT) if c == 0 else TEXT,
                                   padx=16 if c in (0, len(row) - 1) else 6)
                lab.grid(row=r + 1, column=c, sticky="ew", ipady=5)
                cells.append(lab)
            if on_click is not None:
                for lab in cells:
                    lab.configure(cursor="hand2")
                    lab.bind("<Button-1>", lambda e, i=r: on_click(i))
                    lab.bind("<Enter>", lambda e, cs=cells: [x.configure(fg_color=CARD_HI) for x in cs])
                    lab.bind("<Leave>", lambda e, cs=cells, bg=bg: [x.configure(fg_color=bg) for x in cs])
        ctk.CTkFrame(t, fg_color="transparent", height=8).grid(row=len(rows) + 2, column=0)
        return t

    @staticmethod
    def _f(v, digits=1, pct=False, none="–"):
        if v is None:
            return none
        if isinstance(v, float):
            v = f"{v:.{digits}f}"
        return f"{v}%" if pct else str(v)

    def _stats_overview(self, db):
        scope, mode = self._scope_key(), self._mode_filter()
        section_label(self.stats_list, "Players").pack(anchor="w", padx=12, pady=(6, 6))
        board_ = db.leaderboard(scope=scope, mode=mode)
        rows = []
        for st in board_:
            x = st["x01"] or {}
            rows.append([st["name"], str(st["games"]), f"{st['won']}–{st['lost']}",
                         self._f(st["win_rate"], 0, pct=True), str(st["darts"]),
                         self._f(x.get("avg"), 1), self._f(x.get("best_avg"), 1), self._f(x.get("n180")),
                         self._f(x.get("highest_finish") or None), self._f(x.get("best_leg")),
                         self._f(st["hit_rate"], 0, pct=True)])
        if rows:
            self._table(self.stats_list, ["Player", "Games", "W–L", "Win %", "Darts", "Ø 3-dart", "Best Ø", "180s",
                                          "Hi finish", "Best leg", "Hit %"],
                        rows, [120, 52, 52, 52, 56, 66, 60, 44, 64, 62, 56],
                        on_click=lambda i: self.show_stats(board_[i]["name"]), accent=GOLD,
                        tips=["Click a row to open the player", "Games played in this selection",
                              "Finished games against other players: won – lost",
                              "Share of those games that were won", "Every dart thrown",
                              "3-dart average over all X01 games", "Best 3-dart average of a single game",
                              "Visits of 180 (three triple 20s)", "Highest finish (checkout) ever",
                              "Fewest darts needed to win a leg",
                              "Share of darts that hit their target (training modes)"]
                        ).pack(fill="x", padx=8)
            ctk.CTkLabel(self.stats_list, text="Click a player for everything about them.  W–L counts finished "
                                               "games against others; Ø 3-dart and 180s are X01.",
                         font=(FONT, 12), text_color=FAINT).pack(anchor="w", padx=14, pady=(4, 0))
        else:
            ctk.CTkLabel(self.stats_list, text="No games in this selection.", font=(FONT, 15), text_color=DIM
                         ).pack(anchor="w", padx=14)
        self._games_list(db.games(mode=mode, scope=scope, limit=60), "Games", me=None)

    def _stats_player(self, db, name):
        scope, mode = self._scope_key(), self._mode_filter()
        st = db.player_stats(name, mode=mode, scope=scope)
        L = self.stats_list
        if not st["games"]:
            self._stats_empty(f"No games of {name} here", "Choose another time span or mode above.")
            return
        when = st["first"][:10] if st["first"][:10] == st["last"][:10] else f"{st['first'][:10]} – {st['last'][:10]}"
        top = ctk.CTkFrame(L, fg_color="transparent")
        top.pack(fill="x", padx=8, pady=(4, 4))
        ctk.CTkLabel(top, text=name, font=(FONT, 28, "bold"), text_color=GOLD).pack(side="left", padx=4)
        ctk.CTkLabel(top, text=f"{st['games']} games  ·  {when}", font=(FONT, 15), text_color=DIM
                     ).pack(side="left", padx=12, pady=(6, 0))
        if st["throws"]:
            primary_button(top, "🎯  Heatmap of these darts", lambda: self._open_db_summary({
                "id": f"dbp:{name}:{scope}:{mode or ''}", "title": f"{name} – {self.st_scope.get()}",
                "names": [name], "kind": "all", "throws": st["throws"],
                "subtitle": f"{len(st['throws'])} darts in {st['games']} games" +
                            (f" · {self.st_mode.get()}" if mode else "")}), height=40, width=240
                           ).pack(side="right")

        def cards(items, cols=4):
            g = ctk.CTkFrame(L, fg_color="transparent")
            g.pack(fill="x", padx=2, pady=(2, 2))
            g.grid_columnconfigure(tuple(range(cols)), weight=1, uniform="c")
            for i, (val, cap, color) in enumerate(items):
                c = StatCard(g, cap)
                c.value.configure(font=(FONT, 28, "bold"))
                c.set(val, color=color)
                c.grid(row=i // cols, column=i % cols, sticky="nsew", padx=6, pady=6)

        wl = f"{st['won']}–{st['lost']}" if st["multi"] else "–"
        cards([(wl, f"won–lost  ({self._f(st['win_rate'], 0, pct=True)} wins)" if st["multi"]
                else "won–lost (no games vs others)", GOLD if st["won"] else TEXT),
               (str(st["darts"]), "darts thrown", TEXT),
               (self._f(st["hit_rate"], 0, pct=True), f"hit rate ({st['hits']} of {st['target_darts']} darts "
                                                      "with a target)" if st["target_darts"] else "hit rate", CYAN),
               (str(st["finished"]), f"finished games ({st['games'] - st['finished']} not finished)", TEXT)])
        x = st["x01"]
        if x:
            section_label(L, "X01").pack(anchor="w", padx=12, pady=(16, 2))
            cards([(self._f(x["avg"], 2), "3-dart average", ACCENT_HI),
                   (self._f(x["first9"], 2), "first 9 average", TEXT),
                   (self._f(x["best_avg"], 2), "best game average", TEXT),
                   (self._f(x["checkout_pct"], 1, pct=True), f"checkouts ({x['co_hits']}/{x['co_attempts']})", CYAN),
                   (str(x["n180"]), "180s", GOLD if x["n180"] else TEXT),
                   (str(x["highest_finish"] or "–"), "highest finish", TEXT),
                   (self._f(x["best_leg"]), f"best leg (darts) · Ø {self._f(x['avg_leg'])}", TEXT),
                   (str(x["highest_visit"]), "highest visit", TEXT)])
            line = ctk.CTkFrame(L, fg_color="transparent")
            line.pack(anchor="w", padx=14, pady=(2, 0))
            for k, v, t in (("140+", x["n140"], "Visits scoring 140-179"), ("100+", x["n100"], "Visits scoring 100-139"),
                            ("60+", x["n60"], "Visits scoring 60-99"),
                            ("26s", x["n26"], "Visits of exactly 26 (the classic 'bed and breakfast' score)"),
                            ("busts", x["busts"], "Visits where the score did not count (too much, or left 1 / no double)"),
                            ("visits", x["visits"], "Number of 3-dart visits thrown"),
                            ("legs won", x["legs_won"], "Legs you won")):
                lb = ctk.CTkLabel(line, text=f"{k}: {v}", font=(FONT, 15), text_color=DIM)
                lb.pack(side="left", padx=(0, 18))
                add_tip(t, lb)
            if x["finishes"]:
                top_f = sorted(x["finishes"].items(), key=lambda kv: (-kv[0]))[:12]
                ctk.CTkLabel(L, text="Finishes:  " + "  ·  ".join(f"{k}" + (f" ×{v}" if v > 1 else "")
                                                                  for k, v in top_f),
                             font=(FONT, 14), text_color=DIM).pack(anchor="w", padx=14, pady=(2, 0))

        # trend
        if len(st["trend"]) >= 2:
            only = {t["mode"] for t in st["trend"]}
            what = "3-dart average per game" if only == {"x01"} else "per game: X01 average / training hit %"
            section_label(L, f"Trend – {what}").pack(anchor="w", padx=12, pady=(18, 4))
            self._trend_chart(L, st["trend"])

        # per mode + opponents side by side
        row = ctk.CTkFrame(L, fg_color="transparent")
        row.pack(fill="x", padx=2, pady=(14, 0))
        left = ctk.CTkFrame(row, fg_color="transparent")
        left.pack(side="left", fill="both", expand=True, padx=6)
        section_label(left, "Modes").pack(anchor="w", padx=6, pady=(0, 4))
        pm = st["per_mode"]
        self._table(left, ["Mode", "Games", "Won", "Best", "Average"],
                    [[self._mode_title(m["mode"], m["title"]), str(m["games"]), str(m["won"]), m["best_text"] or "–",
                      m["avg_text"] or "–"] for m in pm], [120, 50, 44, 90, 84],
                    on_click=lambda i: (self.st_mode.set(self._mode_title(pm[i]["mode"], pm[i]["title"])),
                                        self._stats_filter())).pack(fill="x")
        right = ctk.CTkFrame(row, fg_color="transparent")
        right.pack(side="left", fill="both", expand=True, padx=6)
        section_label(right, "Head to head").pack(anchor="w", padx=6, pady=(0, 4))
        if st["opponents"]:
            ops = st["opponents"]
            self._table(right, ["Against", "Games", "Won", "Lost"],
                        [[o["name"], str(o["games"]), str(o["won"]), str(o["lost"])] for o in ops],
                        [120, 54, 44, 44], on_click=lambda i: self.show_stats(ops[i]["name"])).pack(fill="x")
        else:
            ctk.CTkLabel(right, text="No finished games against others.", font=(FONT, 14), text_color=DIM
                         ).pack(anchor="w", padx=8)
        if st["top_fields"]:
            ctk.CTkLabel(L, text="Most hit:  " + "   ".join(f"{lab} ×{n}" for lab, n in st["top_fields"]),
                         font=(FONT, 14), text_color=DIM).pack(anchor="w", padx=14, pady=(12, 0))
        self._games_list(st["recent"], f"Games of {name}", me=name)

    def _trend_chart(self, parent, trend):
        W, H, pad = 940, 190, 34
        rpad = 64                                   # room for the "Ø 64.2" label
        c = tk.Canvas(parent, width=W, height=H, bg=PANEL, highlightthickness=0)
        c.pack(anchor="w", padx=8)
        vals = [t["value"] for t in trend]
        lo, hi = min(vals), max(vals)
        if hi - lo < 1:
            lo, hi = lo - 1, hi + 1
        span = hi - lo
        lo, hi = lo - span * 0.12, hi + span * 0.12

        def X(i):
            return pad + 10 + i * (W - pad - rpad - 20) / max(1, len(vals) - 1)

        def Y(v):
            return H - pad + 8 - (v - lo) / (hi - lo) * (H - 2 * pad)
        mean = sum(vals) / len(vals)
        c.create_line(pad, Y(mean), W - rpad, Y(mean), fill=FAINT, dash=(4, 4))
        c.create_text(W - rpad + 6, Y(mean), text=f"Ø {mean:.1f}", anchor="w", fill=DIM, font=(FONT, 10))
        pts = [(X(i), Y(v)) for i, v in enumerate(vals)]
        # rolling mean of 5 games: the real trend under the noise
        if len(vals) >= 6:
            roll = [sum(vals[max(0, i - 4):i + 1]) / len(vals[max(0, i - 4):i + 1]) for i in range(len(vals))]
            c.create_line(*[q for i, v in enumerate(roll) for q in (X(i), Y(v))], fill=GOLD, width=2, smooth=True)
        c.create_line(*[q for pt in pts for q in pt], fill=ACCENT, width=2)
        best = max(range(len(vals)), key=lambda i: vals[i])
        for i, (x, y) in enumerate(pts):
            r = 5 if i == best else 3
            c.create_oval(x - r, y - r, x + r, y + r, fill=GOLD if i == best else ACCENT_HI, outline="")
        c.create_text(pts[best][0], pts[best][1] - 12, text=f"{vals[best]:.1f}", fill=GOLD, font=(FONT, 10, "bold"))
        c.create_text(pad, H - 10, text=trend[0]["date"][:10], anchor="w", fill=FAINT, font=(FONT, 10))
        c.create_text(W - rpad, H - 10, text=trend[-1]["date"][:10], anchor="e", fill=FAINT, font=(FONT, 10))
        c.create_text(pad - 4, Y(hi - span * 0.12), text=f"{max(vals):.0f}", anchor="e", fill=FAINT, font=(FONT, 10))
        c.create_text(pad - 4, Y(lo + span * 0.12), text=f"{min(vals):.0f}", anchor="e", fill=FAINT, font=(FONT, 10))
        if len(vals) >= 6:
            c.create_text(pad + 6, 12, text="— each game   — Ø of 5 games", anchor="w", fill=DIM, font=(FONT, 10))

    def _games_list(self, games, title, me=None):
        L = self.stats_list
        section_label(L, f"{title}  ({len(games)})").pack(anchor="w", padx=12, pady=(20, 6))
        if not games:
            ctk.CTkLabel(L, text="No games.", font=(FONT, 14), text_color=DIM).pack(anchor="w", padx=14)
            return
        for g in games:
            row = ctk.CTkFrame(L, corner_radius=14, fg_color=PANEL, border_width=1, border_color=LINE)
            row.pack(fill="x", padx=8, pady=3)
            icon = "🏹" if g["kind"] == "training" else "🎯"
            names = [p["name"] for p in g["players"]]
            if g["finished"] and g["winner"] and len(names) > 1:
                res = f"🏆 {g['winner']}"
            elif g["finished"]:
                res = "finished"
            else:
                res = "not finished"
            mine = next((p for p in g["players"] if me and p["name"].lower() == me.lower()), None)
            detail = ""
            if mine is not None:
                ms = mine["stats"] or {}
                if g["mode"] == "x01" and ms.get("avg") is not None:
                    detail = f"Ø {ms['avg']:.1f}"
                    if ms.get("n180"):
                        detail += f" · {ms['n180']}×180"
                    if ms.get("highest_finish"):
                        detail += f" · out {ms['highest_finish']}"
                elif ms.get("score") is not None:
                    detail = f"score {ms['score']}"
                elif ms.get("success_rate") is not None:
                    detail = f"{ms['success_rate']:.0f}% checked out"
                elif ms.get("hit_rate") is not None:
                    detail = f"{ms['hit_rate']:.0f}% hits"
            color = GOLD if (mine is not None and mine["won"] and len(names) > 1) else TEXT
            txt = ctk.CTkLabel(row, text=f"{icon}  {g['title']}", font=(FONT, 16, "bold"), text_color=color,
                               width=200, anchor="w")
            txt.pack(side="left", padx=(16, 6), pady=10)
            info = ctk.CTkLabel(row, text=f"{g['started'][:16]}   ·   {', '.join(names)}   ·   {g['darts']} darts"
                                          f"   ·   {res}" + (f"   ·   {detail}" if detail else ""),
                                font=(FONT, 14), text_color=DIM, anchor="w")
            info.pack(side="left", fill="x", expand=True)
            ctk.CTkButton(row, text="✕", width=34, height=30, fg_color=CARD, hover_color=RED_DARK, text_color=FAINT,
                          command=lambda gid=g["id"], t=g["title"], d=g["started"]: self._delete_game(gid, t, d)
                          ).pack(side="right", padx=(4, 10))
            ghost_button(row, "Open", lambda gid=g["id"]: self._open_game(gid), width=70, height=30
                         ).pack(side="right")
            for w in (row, txt, info):
                w.configure(cursor="hand2")
                w.bind("<Button-1>", lambda e, gid=g["id"]: self._open_game(gid))

    def _open_game(self, gid):
        g = self.history.game(gid) if self.history else None
        if g is None:
            self.toast("This game is not in the database any more", ORANGE)
            return
        names = [p["name"] for p in g["players"]]
        parts = [g["started"][:16]]
        if g["finished"] and g["winner"] and len(names) > 1:
            parts.append(f"🏆 {g['winner']}")
        for p in g["players"]:
            ms = p["stats"] or {}
            if g["mode"] == "x01" and ms.get("avg") is not None:
                parts.append(f"{p['name']} Ø {ms['avg']:.1f}")
        self._open_db_summary({"id": f"db{gid}", "key": g["mode"], "title": g["title"], "kind": g["kind"],
                               "names": names, "options": g["options"], "throws": g["throws"],
                               "visits": g.get("visits") or [],
                               "subtitle": "   ·   ".join(parts)})

    def _open_db_summary(self, entry):
        """A game / a player's darts from the database on the summary screen (heatmap + stats)."""
        if self.web is not None and hasattr(self.web, "set_throws"):
            try:
                self.web.set_throws(entry["id"], entry["throws"])
            except Exception:
                pass
        self.open_summary(entry, back="stats")

    def _delete_game(self, gid, title, started, ask=True):
        from tkinter import messagebox
        g = self.history.game(gid)
        if g is not None and self._session is not None and g.get("uid") == self._session.get("uid") \
                and self.game is not None and not self.game.finished:
            self.toast("That is the running game – finish it first", ORANGE)   # the next dart would save it again
            return
        if ask and not messagebox.askyesno("Delete game", f"Delete {title} of {started[:16]} with all its darts?\n"
                                                          "This cannot be undone.", parent=self.root):
            return
        self.history.delete_game(gid)
        self._history_rev += 1
        self.toast("Game deleted", DIM)
        if self.screen == "stats":
            self._stats_filter()
        self._publish()

    def _record_session(self):
        """Keep the running game's darts in self.sessions (Statistics screen)."""
        g = self.game
        if g is None:
            return None
        try:
            throws = [dict(t) for t in g.throws()]
        except Exception:
            self._loop_error("reading the darts of the game")
            return None
        st = self._state()
        if self._session is None:              # made at the start of every game (the web view needs the id)
            self._session = {"id": f"s{len(self.sessions) + 1}", "key": self.mode_key,
                             "uid": time.strftime("%Y%m%d-%H%M%S-") + os.urandom(3).hex(),
                             "started": time.strftime("%Y-%m-%d %H:%M:%S"),
                             "title": st.get("title") or self.mode_key, "kind": st.get("kind", "game"),
                             "names": list(self.names), "options": dict(self.mode_opts),
                             "counts": getattr(g, "counts", True),
                             "subtitle": self._options_text(), "time": time.strftime("%H:%M"), "throws": []}
            self.sessions.append(self._session)
        s = self._session
        s.update(finished=bool(g.finished), state=st, winner=name_of(st.get("winner")))
        if throws != s["throws"]:              # new darts / a correction / an undo: new list, new pictures
            s["throws"] = throws
            s["rev"] = s.get("rev", 0) + 1     # the web page reloads its heatmap picture on a new rev
            s.pop("_pic", None)
            s.pop("_stats", None)
        self._save_history(s)
        return s

    def _save_history(self, s):
        """The running game into history.db - again after every change (darts, corrections, undo, the end)."""
        g = self.game
        if self.history is None or g is None or s is not self._session:
            return
        if not getattr(g, "counts", True):     # test mode: never goes to the statistics
            return
        try:
            visits = g.visits() if hasattr(g, "visits") else []
        except Exception:
            visits = []
        sig = (s.get("rev", 0), bool(s.get("finished")), len(visits), s.get("winner"))
        if s.get("_saved") == sig:
            return
        st = s.get("state") or {}
        try:
            self.history.save_game(s["uid"], {
                "mode": s.get("key"), "title": s.get("title"), "kind": s.get("kind"), "options": s.get("options"),
                "started": s.get("started"), "finished": s.get("finished"), "winner": s.get("winner"),
                "names": s.get("names"), "players": st.get("players") or [], "throws": s.get("throws") or [],
                "visits": visits, "state": st})
            s["_saved"] = sig
            self._history_rev += 1
        except Exception:
            self._loop_error("saving the game to history.db")

    # ------------------------------------------------------------------ summary (heatmap + stats)
    def _build_summary(self):
        f = ctk.CTkFrame(self.root, fg_color=BG)
        f.grid_columnconfigure(0, weight=1)
        f.grid_rowconfigure(1, weight=1)
        _, self.summary_back_btn, self.summary_title, self.summary_sub = self._screen_head(
            f, "Summary", back=self._summary_go_back)
        body = ctk.CTkFrame(f, fg_color="transparent")
        body.grid(row=1, column=0, sticky="nsew", padx=28, pady=(0, 10))
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(0, weight=1)
        sh = self.root.winfo_screenheight()
        self.heat_size = int(max(360, min(640, sh - 340)))
        left = ctk.CTkFrame(body, corner_radius=20, fg_color=PANEL)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 16))
        left.grid_columnconfigure(0, weight=1)
        left.grid_rowconfigure(1, weight=1)
        # whose darts the heatmap shows (only for games with several players)
        self.heat_sel = ctk.CTkSegmentedButton(left, values=["Both players"], command=self._summary_player,
                                               font=(FONT, 14))
        self.heat_sel.grid(row=0, column=0, pady=(12, 0))
        self.heat_sel.grid_remove()
        self.heat_canvas = tk.Canvas(left, width=self.heat_size, height=self.heat_size, bg=PANEL,
                                     highlightthickness=0)
        self.heat_canvas.grid(row=1, column=0)
        right = ctk.CTkFrame(body, fg_color="transparent", width=540)
        right.grid(row=0, column=1, sticky="ns")
        right.grid_propagate(False)
        right.grid_columnconfigure((0, 1), weight=1, uniform="c")
        right.grid_rowconfigure(3, weight=1)
        self.card_darts = StatCard(right, "darts thrown")
        self.card_rate = StatCard(right, "hit rate")
        self.card_spread = StatCard(right, "spread (grouping)")
        self.card_offset = StatCard(right, "average offset from the target")
        for i, c in enumerate((self.card_darts, self.card_rate, self.card_spread, self.card_offset)):
            c.grid(row=i // 2, column=i % 2, sticky="nsew", padx=6, pady=6)
        self.compass = tk.Canvas(self.card_offset, width=64, height=64, bg=CARD, highlightthickness=0)
        self.compass.place(relx=1.0, x=-14, y=14, anchor="ne")
        self.summary_tab = ctk.CTkSegmentedButton(right, values=["Per target", "More stats", "Rounds"],
                                                  command=lambda _v: self._render_summary_tab(), font=(FONT, 14))
        self.summary_tab.set("Per target")
        self.summary_tab.grid(row=2, column=0, columnspan=2, sticky="w", padx=8, pady=(14, 4))
        self.target_rows = ctk.CTkScrollableFrame(right, fg_color=PANEL, corner_radius=16)
        self.target_rows.grid(row=3, column=0, columnspan=2, sticky="nsew", padx=6, pady=(0, 6))
        self.target_rows.grid_columnconfigure(1, weight=1)
        btns = ctk.CTkFrame(f, fg_color="transparent")
        btns.grid(row=2, column=0, sticky="ew", padx=28, pady=(4, 22))
        self.again_btn = primary_button(btns, "↻  Again", self.again, height=52, width=220)
        self.again_btn.pack(side="left")
        ghost_button(btns, "Back to menu", lambda: self.show("menu"), width=160, height=52).pack(side="left",
                                                                                               padx=12)
        ghost_button(btns, "Save PNG", self.save_png, width=140, height=52).pack(side="left")
        self.summary_note = ctk.CTkLabel(btns, text="", font=(FONT, 14), text_color=DIM)
        self.summary_note.pack(side="left", padx=16)
        return f

    def _summary_go_back(self):
        back = self._summary_back
        if back == "game" and self.game is not None:
            self.resume_game()
        elif back == "stats":
            self.show_stats()
        else:
            self.show("menu")

    def open_summary(self, session, back="menu"):
        self._summary, self._summary_back = session, back
        self.summary_back_btn.configure(text={"game": "←  Back to the game", "stats": "←  Statistics"}.get(
            back, "←  Menu"))
        self.summary_title.configure(text=session.get("title", "Summary"))
        sub = session.get("subtitle") or ""
        names = ", ".join(session.get("names") or [])
        self.summary_sub.configure(text="   ·   ".join(x for x in (names, sub) if x))
        self.again_btn.configure(state="normal" if session.get("key") else "disabled")
        self.summary_note.configure(text="")
        # the rounds of the game (not for "all darts of a player": those are many games in one)
        if "rounds" not in session and stats is not None and session.get("throws") \
                and not str(session.get("id") or "").startswith(("dbp:", "all")):
            try:
                visits = session.get("visits")
                if visits is None and session is self._session and self.game is not None:
                    visits = self.game.visits()
                start = (session.get("options") or {}).get("start") if session.get("key") == "x01" else None
                session["rounds"] = stats.build_rounds(session["throws"], visits,
                                                       start if isinstance(start, int) else None)
            except Exception:
                session["rounds"] = []
        if session.get("_player") is not None:      # the cached picture was of one player only
            session.pop("_pic", None)
        session["_player"] = None
        names = session.get("names") or []
        if session.get("rounds") and len(names) > 1:
            self.heat_sel.configure(values=["Both players"] + list(names))
            self.heat_sel.set("Both players")
            self.heat_sel.grid()
            add_tip("Choose whose darts the heatmap and the numbers show: everybody together, or one player.",
                    *getattr(self.heat_sel, "_buttons_dict", {}).values())
        else:
            self.heat_sel.grid_remove()
        tabs = ["Per target", "More stats"] + (["Rounds"] if session.get("rounds") else [])
        self.summary_tab.configure(values=tabs)
        self.summary_tab.set("Rounds" if session.get("rounds") else "Per target")
        self._start_summary(session)
        self.show("summary")

    def _summary_player(self, label):
        s = self._summary
        if s is None:
            return
        s["_player"] = None if label == "Both players" else label
        s.pop("_pic", None)
        self._start_summary(s)
        self._publish()

    def _summary_throws(self, s):
        p = s.get("_player")
        return [t for t in s.get("throws") or [] if p is None or t.get("player") == p]

    def _summary_rounds(self, s):
        p = s.get("_player")
        return [r for r in s.get("rounds") or [] if p is None or r.get("player") == p]

    def _start_summary(self, session):
        for c in (self.card_darts, self.card_rate, self.card_spread, self.card_offset):
            c.set("…")
        self.compass.delete("all")
        for w in self.target_rows.winfo_children():
            w.destroy()
        size = self.heat_size
        hc = self.heat_canvas
        hc.delete("all")
        hc.create_text(size / 2, size / 2, text="drawing the heatmap…", fill=DIM, font=(FONT, 16))
        self._summary_token += 1
        token, throws = self._summary_token, self._summary_throws(session)
        if session.get("_pic") is not None:
            self.events.put(("summary", token, [session["_pic"]], session.get("_stats"), None))
        else:
            def work():
                try:
                    st = self._session_stats(throws)
                    targets = {t.get("target") for t in throws if t.get("target")}
                    target = targets.pop() if len(targets) == 1 else None
                    off = (st or {}).get("offset_mm")
                    pic = heat_picture(throws, size, offset=off if target else None, target=target)
                    base = board_image(size, dim=0.45)
                    frames = [Image.blend(base, pic, 0.5), pic]
                    self.events.put(("summary", token, frames, st, None))
                except Exception:
                    self.events.put(("summary", token, None, None, traceback.format_exc()))
            threading.Thread(target=work, name="summary", daemon=True).start()

    @staticmethod
    def _session_stats(throws):
        if stats is None:
            return {"count": len(throws)}
        return {**stats.session_stats(throws), **stats.extra_stats(throws)}

    def _summary_ready(self, token, frames, st, error):
        if token != self._summary_token or self._summary is None:
            return
        s = self._summary
        hc = self.heat_canvas
        if error or not frames:
            hc.delete("all")
            hc.create_text(self.heat_size / 2, self.heat_size / 2, text="The heatmap could not be drawn\n(F12 → log)",
                           fill=RED, font=(FONT, 15), justify="center")
            if error:
                self._error("drawing the heatmap", error)
            return
        s["_pic"], s["_stats"] = frames[-1], st
        photos = [ImageTk.PhotoImage(fr) for fr in frames]      # a soft fade-in of the heatmap
        self._summary_photo = photos

        def show(i):
            if token != self._summary_token:
                return
            hc.delete("all")
            hc.create_image(self.heat_size / 2, self.heat_size / 2, image=photos[i])
            if i + 1 < len(photos):
                hc.after(60, show, i + 1)
            else:
                self._summary_photo = photos[-1]
        show(0)
        self._fill_summary_cards(s, st or {})
        self._publish()

    def _fill_summary_cards(self, s, st):
        throws = s.get("throws") or []
        n = st.get("count", len(throws))
        self.card_darts.set(str(n))
        rate = st.get("hit_rate") if st.get("per_target", True) else None     # no targets: no hit rate
        if rate is None:
            self.card_rate.set("–", "hit rate (no targets)")
        else:
            pct = rate * 100 if rate <= 1.0 else rate
            self.card_rate.set(f"{pct:.0f} %", "hit rate", ACCENT if pct >= 50 else (ORANGE if pct >= 20 else TEXT))
        sp = st.get("spread_mm")
        self.card_spread.set("–" if sp is None else f"{sp:.0f} mm", "spread (grouping)")
        off = st.get("offset_mm")
        self.compass.delete("all")
        c = self.compass
        c.create_oval(4, 4, 60, 60, outline=LINE, width=2)
        c.create_line(32, 8, 32, 56, fill=LINE)
        c.create_line(8, 32, 56, 32, fill=LINE)
        if off is None or any(v is None for v in off):
            self.card_offset.set("–", "average offset (no targets)")
        else:
            dx, dy = float(off[0]), float(off[1])
            mag = math.hypot(dx, dy)
            words = []
            if abs(dy) >= 1.5:
                words.append("high" if dy < 0 else "low")
            if abs(dx) >= 1.5:
                words.append("left" if dx < 0 else "right")
            self.card_offset.set(f"{mag:.0f} mm", "average offset: " + (st.get("offset_text") or
                                                                         ("-".join(words) if words else "centred")))
            if mag >= 0.5:
                k = 24 / max(mag, 20.0)
                c.create_line(32, 32, 32 + dx * k, 32 + dy * k, fill=CYAN, width=3, arrow="last",
                              arrowshape=(8, 9, 4))
        c.create_oval(29, 29, 35, 35, fill=GOLD, outline="")
        self._render_summary_tab()

    def _render_summary_tab(self):
        s = self._summary
        if s is None:
            return
        st = s.get("_stats") or {}
        for w in self.target_rows.winfo_children():
            w.destroy()
        tab = self.summary_tab.get()
        if tab == "More stats":
            return self._more_stats_tab(s, st)
        if tab == "Rounds" and s.get("rounds"):
            return self._rounds_tab(s)
        rows = self._target_rows(st)
        if not rows:
            ctk.CTkLabel(self.target_rows, text="No per-target numbers for this session.", font=(FONT, 14),
                         text_color=DIM).grid(row=0, column=0, columnspan=3, padx=12, pady=12, sticky="w")
        for i, (label, hits, count, extra) in enumerate(rows[:40]):
            if label.startswith("§"):
                section_label(self.target_rows, label[1:]).grid(row=i, column=0, columnspan=3, sticky="w",
                                                               padx=12, pady=(12, 2))
                continue
            ctk.CTkLabel(self.target_rows, text=label, font=(FONT, 16, "bold"), text_color=TEXT, width=64,
                         anchor="w").grid(row=i, column=0, padx=(12, 6), pady=5, sticky="w")
            bar = ctk.CTkProgressBar(self.target_rows, height=10, progress_color=ACCENT, fg_color=CARD_HI)
            bar.set(hits / count if count else 0)
            bar.grid(row=i, column=1, sticky="ew", padx=6)
            ctk.CTkLabel(self.target_rows, text=extra or f"{hits}/{count}", font=(FONT, 14), text_color=DIM,
                         anchor="e").grid(row=i, column=2, padx=(6, 12), sticky="e")

    def _target_rows(self, st):
        """Per target (drills) - or, without targets, the most hit fields (share of all darts)."""
        rows = sorted(self._per_target_rows(st.get("per_target")), key=self._field_order)
        if len(rows) > 2:
            return rows
        seg = st.get("per_segment") or {}
        total = sum(v for v in seg.values() if isinstance(v, (int, float))) or 0
        fields = sorted([(str(k), v, total, f"{v}  ·  {100 * v / total:.0f}%") for k, v in seg.items()
                         if isinstance(v, (int, float)) and total], key=lambda r: -r[1])
        if rows and fields:
            fields = [("§Fields hit", 0, 0, "")] + fields
        return rows + fields

    def _more_stats_tab(self, s, st):
        items = []
        if st.get("points"):
            items.append((f"{st['points']}", "points scored"))
        if st.get("per_dart") is not None:
            items.append((f"{st['per_dart']:.2f}", "points per dart"))
        if st.get("count"):
            items += [(str(st.get("triples", 0)), "triples"), (str(st.get("doubles", 0)), "doubles"),
                      (str(st.get("bulls", 0)), "bulls"), (str(st.get("misses", 0)), "misses")]
        bd = st.get("best_dart")
        if bd and bd[1]:
            items.append((str(bd[0]), f"best dart ({bd[1]} points)"))
        if st.get("mean_dist_mm") is not None:
            items.append((f"{st['mean_dist_mm']:.0f} mm", "avg distance to the target"))
        if st.get("r50_mm") is not None:
            items.append((f"{st['r50_mm']:.0f} mm", "r50 (half of the darts)"))
        if st.get("r90_mm") is not None:
            items.append((f"{st['r90_mm']:.0f} mm", "r90 (90% of the darts)"))
        items += stats.round_stats(self._summary_rounds(s)) if stats is not None else []
        if not items:
            ctk.CTkLabel(self.target_rows, text="Nothing to show yet.", font=(FONT, 14), text_color=DIM
                         ).grid(row=0, column=0, padx=12, pady=12, sticky="w")
            return
        for i, (val, cap) in enumerate(items):
            v = ctk.CTkLabel(self.target_rows, text=val, font=(FONT, 18, "bold"), text_color=TEXT, width=110, anchor="w")
            v.grid(row=i, column=0, padx=(12, 6), pady=5, sticky="w")
            c = ctk.CTkLabel(self.target_rows, text=cap, font=(FONT, 14), text_color=DIM, anchor="w")
            c.grid(row=i, column=1, padx=6, sticky="w")
            add_tip(tip_text(cap), v, c)

    def _rounds_tab(self, s):
        rounds = self._summary_rounds(s)
        multi = len({r["player"] for r in rounds}) > 1
        legs = len({r["leg"] for r in rounds}) > 1
        has_rem = any(r.get("remaining") is not None for r in rounds)
        heads = (["Leg"] if legs else []) + ["#"] + (["Player"] if multi else []) + ["Darts", "Score"] + (
            ["Left"] if has_rem else [])
        tips = {"Leg": "Leg of the game", "#": "Round number of that player in the leg",
                "Player": "Who threw", "Darts": "The darts of the round in order. Gold = triple, blue = double, "
                                                "green = bull, red = miss. Hover a dart for details.",
                "Score": "Points scored in the round", "Left": "Points left after the round"}
        T = self.target_rows
        for c, h in enumerate(heads):
            lb = ctk.CTkLabel(T, text=h, font=(FONT, 12, "bold"), text_color=FAINT, anchor="w")
            lb.grid(row=0, column=c, padx=(12 if c == 0 else 6, 6), pady=(6, 2), sticky="w")
            add_tip(tips[h], lb)
        kinds = {"t": ("#5a4d0b", GOLD), "d": ("#1f4a6b", CYAN), "bull": (ACCENT_DARK, "#ffffff"),
                 "miss": (RED_DARK, "#ffd2d0"), "s": (CARD_HI, TEXT)}

        def kind(lab):
            m, n = stats._mult(lab)
            return "bull" if n == 25 and m else "t" if m == 3 else "d" if m == 2 else "miss" if m == 0 else "s"
        for i, r in enumerate(rounds, start=1):
            c = 0
            if legs:
                ctk.CTkLabel(T, text=str(r["leg"] + 1), font=(FONT, 14), text_color=DIM).grid(
                    row=i, column=c, padx=(12, 6), sticky="w")
                c += 1
            ctk.CTkLabel(T, text=str(r["n"]), font=(FONT, 14), text_color=DIM).grid(
                row=i, column=c, padx=(12 if c == 0 else 6, 6), sticky="w")
            c += 1
            if multi:
                ctk.CTkLabel(T, text=r["player"], font=(FONT, 14, "bold"), text_color=TEXT).grid(
                    row=i, column=c, padx=6, sticky="w")
                c += 1
            cell = ctk.CTkFrame(T, fg_color="transparent")
            cell.grid(row=i, column=c, padx=6, pady=3, sticky="w")
            for d in r["darts"]:
                bg, fg = kinds[kind(d.get("label"))]
                chip = ctk.CTkLabel(cell, text=d.get("label") or "–", font=(FONT, 13, "bold"), fg_color=bg,
                                    text_color=fg, corner_radius=8, width=40, height=24)
                chip.pack(side="left", padx=2)
                add_tip(stats.dart_tip(d, d.get("target")), chip)
            if r.get("finish"):
                f = ctk.CTkLabel(cell, text=f"OUT {r['finish']}", font=(FONT, 13, "bold"), fg_color=GOLD,
                                 text_color="#000000", corner_radius=8, height=24)
                f.pack(side="left", padx=2)
                add_tip(f"Checkout! This round finished the leg from {r['finish']}.", f)
            elif r.get("bust"):
                b = ctk.CTkLabel(cell, text="BUST", font=(FONT, 13, "bold"), fg_color=RED_DARK, text_color="#ffd2d0",
                                 corner_radius=8, height=24)
                b.pack(side="left", padx=2)
                add_tip("Bust: the score did not count.", b)
            c += 1
            ctk.CTkLabel(T, text=str(r["points"]), font=(FONT, 15, "bold"),
                         text_color=GOLD if r["points"] >= 100 else TEXT).grid(row=i, column=c, padx=6, sticky="w")
            c += 1
            if has_rem:
                ctk.CTkLabel(T, text="–" if r.get("remaining") is None else str(r["remaining"]), font=(FONT, 14),
                             text_color=DIM).grid(row=i, column=c, padx=6, sticky="w")

    @staticmethod
    def _field_order(row):
        lab = row[0].upper()
        num = lab[1:] if lab[:1] in "TDS" else lab
        if lab in ("BULL", "25"):
            return (99, lab)
        return (int(num), lab) if num.isdigit() else (100, lab)

    @staticmethod
    def _per_target_rows(per):
        """stats.per_segment -> [(label, hits, count, text)] - accepts a dict or a list of dicts."""
        rows = []
        if isinstance(per, dict):
            items = list(per.items())
        elif isinstance(per, (list, tuple)):
            items = [(d.get("target") or d.get("label") or d.get("segment") or "?", d) for d in per
                     if isinstance(d, dict)]
        else:
            return rows
        for label, v in items:
            if isinstance(v, dict):
                hits = v.get("hits", v.get("hit", 0)) or 0
                count = v.get("count", v.get("darts", v.get("thrown", 0))) or 0
                extra = f"{hits}/{count}  ·  {100 * hits / count:.0f}%" if count else ", ".join(f"{nice_key(k)} {fmt_value(x)}" for k, x in v.items())
                if count and v.get("spread_mm") is not None:
                    extra += f"   ·   {v['spread_mm']:.0f} mm"
            elif isinstance(v, (int, float)):
                hits, count, extra = v, 0, fmt_value(v)
            else:
                hits, count, extra = 0, 0, fmt_value(v)
            rows.append((str(label), hits, count, extra))
        return rows

    def again(self):
        s = self._summary
        if s and s.get("key") and modes is not None and s["key"] in modes.MODES:
            self.start_game(s["key"], s["names"], s.get("options") or {})

    def save_png(self):
        s = self._summary
        if not s or s.get("_pic") is None:
            self.summary_note.configure(text="The heatmap is not ready yet.", text_color=ORANGE)
            return
        name = f"heatmap_{time.strftime('%Y%m%d_%H%M%S')}.png"
        path = filedialog.asksaveasfilename(parent=self.root, initialdir=LOG_DIR, initialfile=name,
                                            defaultextension=".png", filetypes=[("PNG picture", "*.png")])
        if not path:
            return
        try:
            self.summary_png(s).save(path)
        except Exception as e:
            self.summary_note.configure(text=f"Could not save: {e}", text_color=RED)
            return
        self.summary_note.configure(text=f"Saved {os.path.basename(path)}", text_color=ACCENT)
        self.log(f"heatmap saved: {path}", "ok")

    def summary_png(self, s):
        """The heatmap with a title band (Save PNG / web view)."""
        pic = s["_pic"]
        w, h = pic.size
        out = Image.new("RGBA", (w, h + 96), BG)
        out.alpha_composite(pic, (0, 96))
        d = ImageDraw.Draw(out)
        d.text((24, 16), s.get("title", ""), fill=TEXT, font=_pil_font(30))
        st = s.get("_stats") or {}
        bits = [", ".join(s.get("names") or []), f"{st.get('count', len(s.get('throws') or []))} darts"]
        if st.get("hit_rate") is not None:
            r = st["hit_rate"]
            bits.append(f"hit rate {r * 100 if r <= 1 else r:.0f} %")
        if st.get("spread_mm") is not None:
            bits.append(f"spread {st['spread_mm']:.0f} mm")
        d.text((24, 58), "   ·   ".join(b for b in bits if b), fill=DIM, font=_pil_font(17, bold=False))
        return out

    # ------------------------------------------------------------------ toast (small, quiet)
    def toast(self, text, color=ACCENT, ms=1700):
        if not hasattr(self, "_toast"):
            self._toast = ctk.CTkFrame(self.root, corner_radius=18, fg_color=CARD_HI, border_width=2)
            self._toast_label = ctk.CTkLabel(self._toast, text="", font=(FONT, 20, "bold"), text_color=TEXT)
            self._toast_label.pack(padx=26, pady=10)
            self._toast_job = None
        t = self._toast
        if self._toast_job:
            self.root.after_cancel(self._toast_job)
            self._toast_job = None
        t.configure(border_color=color)
        self._toast_label.configure(text=text, text_color=color if color != ACCENT else TEXT)
        rw = max(self.root.winfo_width(), 400)
        x = (rw - 490) / 2 if self.screen == "game" else rw / 2
        t.lift()

        y0 = 66 if self.screen == "game" else 26          # below the top bar

        def slide_in(p):
            t.place(x=x, y=y0 - 24 + 24 * p, anchor="n")

        def slide_out(p):
            t.place(x=x, y=y0 - 24 * p, anchor="n")
            if p >= 1:
                t.place_forget()

        def hide():
            t.place_forget()

        def later():
            self._toast_job = None
            animate(t, "slide", slide_out, steps=5, interval=25, done=hide)
        animate(t, "slide", slide_in, steps=6, interval=25,
                done=lambda: setattr(self, "_toast_job", self.root.after(ms, later)))

    # ------------------------------------------------------------------ game screen
    def _build_game(self):
        f = ctk.CTkFrame(self.root, fg_color=BG)
        f.grid_columnconfigure(0, weight=1)
        f.grid_rowconfigure(1, weight=1)

        # top bar: menu, the mode, camera lights + buttons
        top = ctk.CTkFrame(f, fg_color="transparent")
        top.grid(row=0, column=0, columnspan=2, sticky="ew", padx=14, pady=(10, 0))
        ghost_button(top, "←  Menu", self.leave_game, width=96).pack(side="left")
        self.game_title = ctk.CTkLabel(top, text="", font=(FONT, 20, "bold"), text_color=TEXT)
        self.game_title.pack(side="left", padx=(16, 8))
        self.game_sub = ctk.CTkLabel(top, text="", font=(FONT, 14), text_color=DIM)
        self.game_sub.pack(side="left")
        self.cam_lights = ctk.CTkFrame(top, fg_color="transparent")
        self.cam_lights.pack(side="left", padx=20)
        self.error_light = ctk.CTkLabel(top, text="", font=(FONT, 14), text_color="#ff6b6b", cursor="hand2")
        self.error_light.pack(side="left", padx=8)
        self.error_light.bind("<Button-1>", lambda e: self.set_debug(True))
        self.web_label = ctk.CTkLabel(top, text="", font=(FONT, 13), text_color=CYAN)
        self.web_label.pack(side="left", padx=8)
        self._update_web_labels()
        self.debug_btn = ghost_button(top, "Debug (F12)", lambda: self.set_debug(not self.debug), width=120)
        self.debug_btn.pack(side="right", padx=4)
        self.sound_btn = ghost_button(top, "🔊", self.toggle_sound, width=44)
        self.sound_btn.pack(side="right", padx=4)
        self._paint_sound_btn()
        self.rematch_btn = ctk.CTkButton(top, text="↻  Rematch", width=110, height=34, fg_color=ACCENT_DARK,
                                         hover_color="#388e3c", font=(FONT, 14, "bold"), command=self.rematch)
        self.summary_btn = ctk.CTkButton(top, text="📊  Summary", width=120, height=34, fg_color=BLUE_DARK,
                                         hover_color=BLUE, font=(FONT, 14, "bold"),
                                         command=lambda: self.show_session_summary())

        # the left area: big board (normal) or cameras + tools (debug)
        self.normal_area = ctk.CTkFrame(f, fg_color=BG)
        self.normal_area.grid_rowconfigure(0, weight=1)
        self.normal_area.grid_columnconfigure(0, weight=1)
        self.big_board = BoardCanvas(self.normal_area, self._board_click, size=700, big=True)
        self.big_board.grid(row=0, column=0, sticky="nsew", padx=10, pady=10)
        # Cricket: the marks table sits in the middle, between the board and the players (hidden otherwise)
        self.cricket_box = ctk.CTkFrame(self.normal_area, fg_color="transparent")
        self.cricket_box.grid(row=0, column=1, sticky="ns", padx=(0, 6), pady=10)
        self.cricket_box.grid_remove()
        self._cricket = None
        self.debug_area = self._build_debug_area(f)

        # right: players, turn, buttons
        right = ctk.CTkFrame(f, corner_radius=18, width=470, fg_color=PANEL)
        right.grid(row=1, column=1, sticky="ns", padx=(6, 14), pady=12)
        right.grid_propagate(False)
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(0, weight=1)
        self.score_box = ctk.CTkScrollableFrame(right, fg_color="transparent")
        self.score_box.grid(row=0, column=0, sticky="nsew", padx=8, pady=(8, 0))
        self.score_rows = []

        turn = ctk.CTkFrame(right, corner_radius=16, fg_color=CARD, border_width=1, border_color=LINE)
        turn.grid(row=1, column=0, sticky="ew", padx=10, pady=8)
        turn.grid_columnconfigure((0, 1, 2), weight=1)
        self.turn_title = ctk.CTkLabel(turn, text="", font=(FONT, 20, "bold"), text_color=TEXT)
        self.turn_title.grid(row=0, column=0, columnspan=3, pady=(10, 2))
        self.dart_boxes, self.dart_details = [], []
        for i in range(3):
            b = ctk.CTkButton(turn, text="–", height=70, corner_radius=12, font=(FONT, 30, "bold"),
                              fg_color=BOX_EMPTY, hover_color="#454b56", command=lambda i=i: self.select_dart(i))
            b.grid(row=1, column=i, sticky="ew", padx=5, pady=(5, 0))
            self.dart_boxes.append(b)
            d = ctk.CTkLabel(turn, text="", font=(FONT, 11), text_color="gray60", height=16, cursor="hand2")
            d.grid(row=2, column=i, sticky="ew", padx=5)
            d.bind("<Button-1>", lambda e, i=i: self.inspect_dart(i))
            self.dart_details.append(d)
        self.turn_total = ctk.CTkLabel(turn, text="", font=(FONT, 22, "bold"), text_color=TEXT)
        self.turn_total.grid(row=3, column=0, columnspan=3)
        self.checkout_label = ctk.CTkLabel(turn, text="", font=(FONT, 18), text_color=CYAN, wraplength=420)
        self.checkout_label.grid(row=4, column=0, columnspan=3, pady=(0, 10))

        # debug mode only: small board + typing a dart
        self.side_debug = ctk.CTkFrame(right, fg_color="transparent")
        self.small_board = BoardCanvas(self.side_debug, self._board_click, size=230)
        self.small_board.pack(pady=(2, 4))
        self.entry = ctk.CTkEntry(self.side_debug, placeholder_text="type e.g. T20, D16, 25, BULL, 0 + Enter",
                                  font=(FONT, 15))
        self.entry.pack(fill="x", padx=10)
        self.entry.bind("<Return>", self._typed)

        btns = ctk.CTkFrame(right, fg_color="transparent")
        btns.grid(row=3, column=0, sticky="ew", padx=10, pady=(6, 4))
        btns.grid_columnconfigure((0, 1, 2), weight=1)
        ctk.CTkButton(btns, text="↶ Undo", height=44, corner_radius=12, fg_color=CARD_HI, hover_color=LINE,
                      font=(FONT, 15), command=self.undo).grid(row=0, column=0, sticky="ew", padx=3)
        ctk.CTkButton(btns, text="Miss", height=44, corner_radius=12, fg_color=CARD_HI, hover_color=LINE,
                      font=(FONT, 15), command=self.miss).grid(row=0, column=1, sticky="ew", padx=3)
        ctk.CTkButton(btns, text="Next player ▶", height=44, corner_radius=12, fg_color=BLUE_DARK, hover_color=BLUE,
                      font=(FONT, 15, "bold"), command=self.next_player).grid(row=0, column=2, sticky="ew", padx=3)
        self.status = ctk.CTkLabel(right, text="", font=(FONT, 15), anchor="w", justify="left", wraplength=430)
        self.status.grid(row=4, column=0, sticky="ew", padx=14, pady=(2, 10))
        self._apply_mode()
        return f

    def _build_debug_area(self, master):
        a = ctk.CTkFrame(master, corner_radius=12, fg_color=PANEL)
        a.grid_rowconfigure(0, weight=1)
        a.grid_columnconfigure(0, weight=1)
        self.cam_grid = ctk.CTkFrame(a, fg_color="transparent")
        self.cam_grid.grid(row=0, column=0, sticky="nsew", padx=6, pady=6)
        self.live = ctk.CTkLabel(a, text="", font=("Consolas", 12), anchor="w", text_color="gray60")
        self.live.grid(row=1, column=0, sticky="ew", padx=14)

        p = ctk.CTkFrame(a, corner_radius=10, fg_color="#1a1a1a")
        p.grid(row=2, column=0, sticky="nsew", padx=8, pady=(4, 8))
        head = ctk.CTkFrame(p, fg_color="transparent")
        head.pack(fill="x", padx=6, pady=(6, 0))
        for text, cmd in (("Inspect last check", self.inspect_last), ("Check now", self.check_now),
                          ("Board is empty now", self.board_empty), ("Overlay", self.toggle_overlay),
                          ("Open log folder", lambda: open_in_explorer(LOG_DIR))):
            ctk.CTkButton(head, text=text, width=10, height=26, fg_color="gray30", command=cmd).pack(
                side="left", padx=3)
        ctk.CTkButton(head, text="⚠ Report problem", width=10, height=26, fg_color="#8e2b2b",
                      hover_color="#a33", command=self.report_problem).pack(side="right", padx=3)
        tabs = ctk.CTkTabview(p, height=200)
        tabs.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        tabs.add("Log")
        tabs.add("Turns")
        lf, self.log_text = text_box(tabs.tab("Log"), 9)
        lf.pack(fill="both", expand=True)
        self.log_text.tag_bind("link", "<Button-1>", self._log_link_click)
        self.log_text.tag_bind("link", "<Enter>", lambda e: self.log_text.configure(cursor="hand2"))
        self.log_text.tag_bind("link", "<Leave>", lambda e: self.log_text.configure(cursor="arrow"))
        tf, self.turns_text = text_box(tabs.tab("Turns"), 9)
        tf.pack(fill="both", expand=True)
        for line in list(self.log_lines):          # what was logged before the panel existed
            self.log_text.configure(state="normal")
            self.log_text.insert("end", line + "\n", ("dim",))
            self.log_text.configure(state="disabled")
        return a

    def _build_cam_tiles(self):
        """One tile per camera: name, buttons, picture (clickable)."""
        for w in self.cam_grid.winfo_children():
            w.destroy()
        self.cam_tiles = []
        n = len(self.engine.slots)
        cols = 1 if n == 1 else 2
        rows = max(1, (n + cols - 1) // cols)
        for c in range(2):
            self.cam_grid.grid_columnconfigure(c, weight=1 if c < cols else 0, uniform="cam" if c < cols else "")
        for r in range(2):
            self.cam_grid.grid_rowconfigure(r, weight=1 if r < rows else 0, uniform="camr" if r < rows else "")
        for s in self.engine.slots:
            tile = ctk.CTkFrame(self.cam_grid, corner_radius=10, fg_color="#181818")
            tile.grid(row=s.cam // cols, column=s.cam % cols, sticky="nsew", padx=4, pady=4)
            tile.grid_rowconfigure(1, weight=1)
            tile.grid_columnconfigure(0, weight=1)
            head = ctk.CTkFrame(tile, fg_color="transparent")
            head.grid(row=0, column=0, sticky="ew", padx=6, pady=(4, 0))
            ctk.CTkLabel(head, text=s.name, font=(FONT, 14, "bold")).pack(side="left", padx=(2, 8))
            info = ctk.CTkLabel(head, text="", font=(FONT, 12), text_color="gray65", anchor="w")
            info.pack(side="left", fill="x", expand=True)
            ctk.CTkButton(head, text="Set 20", width=64, height=24, fg_color="gray30",
                          command=lambda c=s.cam: self.ask_twenty(c)).pack(side="right", padx=2)
            ctk.CTkButton(head, text="Calibrate", width=84, height=24,
                          command=lambda c=s.cam: self.start_calibration(c, manual=True)).pack(side="right", padx=2)
            lab = tk.Label(tile, bg="#111111", cursor="crosshair", fg="gray60", font=(FONT, 13))
            lab.grid(row=1, column=0, sticky="nsew", padx=6, pady=6)
            lab.bind("<Button-1>", lambda e, c=s.cam: self._camera_click(c, e))
            self.cam_tiles.append({"cam": s.cam, "label": lab, "info": info, "view": None, "photo": None})

    def set_debug(self, on):
        self.settings["debug"] = bool(on)
        self._save_settings()
        self._apply_mode()
        self.refresh()

    def _apply_mode(self):
        if self.debug:
            self.normal_area.grid_remove()
            self.debug_area.grid(row=1, column=0, sticky="nsew", padx=(14, 6), pady=12)
            self.side_debug.grid(row=2, column=0, sticky="ew", pady=(0, 4))
            self.debug_btn.configure(text="Normal view (F12)", fg_color=BLUE_DARK, border_color=BLUE)
        else:
            self.debug_area.grid_remove()
            self.side_debug.grid_remove()
            self.normal_area.grid(row=1, column=0, sticky="nsew", padx=(14, 6), pady=6)
            self.debug_btn.configure(text="Debug (F12)", fg_color=CARD, border_color=LINE)

    def _log_link_click(self, _e):
        for tag in self.log_text.tag_names("current"):
            if tag.startswith("rec:"):
                self.inspect(tag[4:])
                return

    # ------------------------------------------------------------------ start / stop
    def _connect_cameras(self):
        sources = self.settings["sources"]
        if [s.source for s in self.engine.slots] != sources or not self.engine.connected:
            self.set_status(f"Connecting to {len(sources)} camera(s) …", "dim")
            self.log(f"Cameras: {', '.join(sources)}")
            self.engine.set_sources(sources)
            self._overlay_cache = {}
        self._build_cam_tiles()
        self._build_cam_lights()

    def start_game(self, key, names, options):
        """Start a mode of modes.MODES with these players and options (the menu, the web page, --players)."""
        if modes is None or key not in modes.MODES:
            self.log(f"cannot start '{key}': " + ("modes.py is missing" if modes is None else "unknown mode"), "error")
            return False
        try:
            game = modes.MODES[key](list(names), **options)
        except ValueError as e:                  # e.g. "X01 start score must be at least 2"
            self.log(f"cannot start {key}: {e}", "warn")
            self.set_status(f"Cannot start: {e}", "warn")
            if self.screen == "modes":
                self.mode_error.configure(text=f"Cannot start: {e}")
            return False
        except Exception:
            tb = traceback.format_exc()
            self._error(f"starting {key}", tb)
            if self.screen == "modes":
                self.mode_error.configure(text="This mode could not start: " + tb.strip().splitlines()[-1])
            return False
        self._record_session()                  # the old game goes to the statistics
        self._cancel_finish()
        self.game = game
        self.mode_key, self.mode_opts, self.names = key, dict(options), list(names)
        self._session = None
        self.selected = None
        self.pending = []
        self.prev_turn = []
        self._connect_cameras()
        self.show("game")
        self._apply_mode()
        self._build_scoreboard()
        self.refresh()
        self.engine.watch_enabled = True
        self.engine.reset(empty=True)        # the board is taken as empty at the start
        st = self._state()
        self.log(f"New game: {st.get('title', key)} ({self._options_text() or 'default options'}) - "
                 f"{', '.join(names)}", "game")
        self._sound_start(list(names))
        return True

    def rematch(self):
        g = self.game
        if g is None:
            return
        self._record_session()
        try:
            self.game = g.rematch()
        except Exception:
            self._error("starting the rematch", traceback.format_exc())
            return
        self._session = None
        self._cancel_finish()
        self.selected = None
        self.pending = []
        self.prev_turn = []
        if self.screen != "game":
            self.show("game")
        self.engine.watch_enabled = True
        self._build_scoreboard()
        self.refresh()
        self.engine.reset(empty=False)
        self.log("Rematch", "game")
        self.set_status(f"Rematch – {self._cur_name()} starts.")
        self._sound_start(list(self.names))

    def leave_game(self):
        """Back to the menu; the game stays and can be continued from there."""
        self._record_session()
        self.selected = None
        self.show("menu")

    def _cancel_finish(self):
        if self._finish_job is not None:
            self.root.after_cancel(self._finish_job)
            self._finish_job = None

    def close(self):
        try:
            self._record_session()              # the last state of the running game into history.db
        except Exception:
            pass
        self._stop.set()
        self.log("Program closed")
        if self.sound is not None:
            self.sound.stop()
        if self.history is not None:
            try:
                self.history.close()
            except Exception:
                pass
        if self._publish_job is not None:
            try:
                self.root.after_cancel(self._publish_job)
            except tk.TclError:
                pass
            self._publish_job = None
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except OSError:
                pass
            self._log_fh = None
        if self.web is not None:
            self.web.stop()
        if self.cloud is not None:
            self.cloud.stop()
        self.engine.stop()
        self.root.destroy()

    # ------------------------------------------------------------------ the mode (modes.py) - small helpers
    def _state(self):
        g = self.game
        if g is None:
            return {}
        if self._st_now is not None:           # inside refresh() / a publish: built once, used by everybody
            return self._st_now
        try:
            return g.state() or {}
        except Exception:
            self._loop_error("reading the game state")
            return {}

    @contextlib.contextmanager
    def _frozen_state(self):
        """mode.state() is built once for everything inside (refresh, turns, session, web state).
        Only for code that does not change the game."""
        if self._st_now is not None or self.game is None:
            yield
            return
        self._st_now = self._state()
        try:
            yield
        finally:
            self._st_now = None

    def _active(self, st=None):
        st = st if st is not None else self._state()
        for p in st.get("players") or []:
            if p.get("active"):
                return p
        g = self.game
        try:
            return {"name": name_of(g.players[g.current]), "main": ""}
        except Exception:
            return {"name": "?", "main": ""}

    def _cur_name(self, st=None):
        return self._active(st).get("name") or "?"

    def _kind(self):
        if self.game is None:
            return "game"
        return getattr(self.game, "kind", None) or self._state().get("kind", "game")

    def _options_text(self):
        if modes is None or self.mode_key not in modes.MODES:
            return ""
        parts = []
        for o in getattr(modes.MODES[self.mode_key], "OPTIONS", []):
            v = self.mode_opts.get(o["key"], o.get("default"))
            label = o.get("label", o["key"]).split("(")[0].split(":")[0].strip()
            if isinstance(v, bool):
                if v and len(label) <= 24:
                    parts.append(label)
            elif o.get("type") == "int" and v == o.get("default") and v in (0, 1):
                continue                                 # "Sets to win 1" says nothing
            elif v is not None:
                parts.append(f"{label} {self._choice_text(v)}")
        return "  ·  ".join(parts)

    # ------------------------------------------------------------------ calibration
    def _first_calibration(self, cam, tries=0):
        s = self.slot(cam)
        if s is None or s.camera is None:
            return
        frame = self.engine.get_frame(cam)
        if frame is None:
            if tries == 50:
                self.log(f"{s.name}: no picture after 15 s - is the stream running?", "warn")
                self.set_status(f"{s.name}: no picture from the camera yet…", "warn")
            self.root.after(300, lambda: self._first_calibration(cam, tries + 1))
            return
        h, w = frame.shape[:2]
        self.log(f"{s.name}: first picture {w}x{h}")
        if s.calib is not None:
            if tuple(s.calib.image_size) == (w, h):
                self._set_calibration(cam, s.calib, saved=True)
            else:
                self.log(f"{s.name}: the saved calibration is for {s.calib.image_size[0]}x{s.calib.image_size[1]}, "
                         f"the camera gives {w}x{h} - it cannot be used", "warn")
                self.engine.set_calibration(cam, None)
        self.start_calibration(cam, manual=False)

    def start_calibration(self, cam, manual=True):
        s = self.slot(cam)
        if s is None:
            return
        if s.busy_calibrating:
            self.set_status(f"{s.name}: calibration is already running…", "dim")
            return
        if s.camera is None:
            self.set_status(f"{s.name} is not connected.", "warn")
            self.engine.retry(cam)
            return
        frame = self.engine.get_frame(cam)
        if frame is None:
            self.set_status(f"{s.name}: no picture yet – cannot calibrate.", "warn")
            return
        if self.engine.calibrate(cam, frame, manual):
            self.set_status(f"{s.name}: calibrating… (best with no darts in the board)", "dim")
            self.log(f"{s.name}: calibrating ({'button' if manual else 'automatic at start'}) on a "
                     f"{frame.shape[1]}x{frame.shape[0]} picture")

    def _calibrated(self, cam, cal, frame, manual, lines):
        s = self.slot(cam)
        if s is None:
            return
        s.calib_frame = frame
        for line in lines:
            self.log(f"  {s.name} calibration: " + line, "dim")
        old = s.calib
        if not manual and old is not None and old.oriented and tuple(old.image_size) == cal.image_size \
                and calib_is_weak(cal) and not calib_is_weak(old):
            self.log(f"{s.name}: the new calibration is weak ({cal.summary()}) - the saved one ({old.summary()}) "
                     "is kept. Press Calibrate with an empty board to force a new one.", "warn")
            self.set_status("Ready – throw!")
            return
        if cal.oriented:
            try:
                cal.save(s.calib_file)
            except OSError as e:
                self.log(f"{s.calib_file} could not be saved: {e}", "warn")
        self._set_calibration(cam, cal)

    def _set_calibration(self, cam, cal, saved=False):
        s = self.slot(cam)
        self.engine.set_calibration(cam, cal)
        self._overlay_cache.pop(cam, None)
        self._mark_tiles_dirty()
        weak = calib_is_weak(cal)
        q = cal.quality or {}
        self.log(f"{s.name}: calibration {'loaded' if saved else 'in use'}: {cal.summary()}, match {q.get('match', '?')}, "
                 f"20 {'set' if cal.oriented else 'NOT set'}" + ("  -> WEAK" if weak else ""),
                 "warn" if weak else "ok")
        if not cal.oriented:
            self.ask_twenty(cam)
        elif weak and not saved:
            self.set_status(f"{s.name}: calibration looks weak – pull the darts out and press Calibrate (F12).",
                            "warn")
        elif saved:
            self.set_status("Saved calibration loaded – checking it again in the background…", "dim")
        elif self.waiting_for_twenty is None:
            self.set_status("Ready – throw!", "ok")

    def ask_twenty(self, cam):
        s = self.slot(cam)
        if s is None or s.calib is None:
            self.set_status("Calibrate first, then set the 20.", "warn")
            return
        self.waiting_for_twenty = cam
        self._mark_tiles_dirty()
        if not self.debug:
            self.set_debug(True)             # the 20 is clicked in the camera picture
        self.set_status(f"{s.name}: click into the 20 in its camera picture.", "warn")

    def toggle_overlay(self):
        self.overlay_on = not self.overlay_on
        self._mark_tiles_dirty()

    # ------------------------------------------------------------------ events from the engine
    def _event_loop(self):
        try:
            for _ in range(50):
                try:
                    ev = self.events.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._handle(ev)
                except Exception:
                    self._error(f"handling '{ev[0]}'", traceback.format_exc())
        finally:
            if not self._stop.is_set():
                self.root.after(20, self._event_loop)

    def _handle(self, ev):
        kind = ev[0]
        if kind == "watch":
            self._handle_watch(*ev[1:])
        elif kind == "calibrated":
            self._calibrated(*ev[1:])
        elif kind == "calibration_failed":
            cam, msg, tb_text, lines, frame = ev[1:]
            s = self.slot(cam)
            if s is None:
                return
            s.calib_frame = frame
            for line in lines:
                self.log(f"  {s.name} calibration: " + line, "dim")
            self.log(f"{s.name}: calibration failed: {msg}", "error", detail=tb_text)
            if s.calib is not None and s.calib.oriented:
                self.set_status(f"{s.name}: new calibration failed – still using the old one.", "warn")
            else:
                self.set_status(f"{s.name}: calibration failed: {msg}", "error")
        elif kind == "camera_ok":
            cam, camera, source = ev[1:]
            if not self.engine.accept_camera(cam, camera, source):
                return
            self.log(f"Cam {cam + 1} '{source}' connected", "ok")
            self._first_calibration(cam)
        elif kind == "camera_failed":
            cam, source, msg, tb_text = ev[1:]
            if not self.engine.camera_failed(cam, source, msg):
                return
            self.log(f"Cam {cam + 1} '{source}' failed: {msg}", "error", detail=tb_text)
            if not self.engine.connected and not any(s.connecting for s in self.engine.slots):
                self.leave_game()
                self.show_settings(error=f"Cam {cam + 1} could not be opened: {msg}")
            else:
                self.set_status(f"Cam {cam + 1} failed: {msg}  – playing with the other camera(s).", "warn")
        elif kind == "inspector":
            insp, vrec, darts, dbg, seconds, error = ev[1:]
            insp.rerun_done(vrec, darts, dbg, seconds, error)
        elif kind == "summary":
            self._summary_ready(*ev[1:])
        elif kind == "web":
            try:
                self._web_action(ev[1])
            except (ValueError, KeyError, TypeError) as e:     # a broken request, not a game error
                self.log(f"web view: ignored action {ev[1]!r} ({e})", "dim")
        elif kind == "log":
            self.log(ev[2], ev[1])
        elif kind == "call":                   # a function from another thread, run here in the GUI thread
            ev[1](*ev[2:])
        elif kind == "error":
            self._error(ev[1], ev[2])

    # ------------------------------------------------------------------ camera checks
    def _make_record(self, kind, info, darts):
        views = []
        for v in info.get("views") or []:
            s = self.slot(v["cam"])
            views.append({"cam": v["cam"], "stem": v.get("stem"), "dir": v.get("dir"), "change": v["change"],
                          "vs_empty": v.get("vs_empty"), "ran": v.get("ran", False),
                          "darts": [dart_record(d) for d in v.get("darts") or []],
                          "before": v.get("before"), "after": v.get("after"),
                          "calib": s.detector.calib if s is not None else None})
        rec = {"id": info["id"], "kind": kind, "time": time.strftime("%H:%M:%S"), "stem": info.get("stem"),
               "change": info["change"], "vs_empty": info.get("vs_empty"), "seconds": info.get("seconds", 0.0),
               "forced": info.get("forced", False), "detector_ran": info.get("detector_ran"),
               "darts": [dart_record(d) for d in darts], "views": views}
        self.records[rec["id"]] = rec
        with_frames = [r for r in self.records.values() if r["views"] and r["views"][0]["before"] is not None]
        for r in with_frames[:-KEEP_FRAMES]:        # older checks: pictures come from the files
            for v in r["views"]:
                v["before"] = v["after"] = None
        while len(self.records) > 500:
            self.records.popitem(last=False)
        return rec

    @staticmethod
    def record_frames(vrec):
        if vrec.get("before") is not None:
            return vrec["before"], vrec["after"]
        stem, folder = vrec.get("stem"), vrec.get("dir") or LOG_DIR
        if stem:
            b = cv.imread(os.path.join(folder, stem + "_before.jpg"))
            a = cv.imread(os.path.join(folder, stem + "_after.jpg"))
            if b is not None and a is not None:
                return b, a
        return None, None

    def _handle_watch(self, kind, payload, info):
        g = self.game
        rid = info.get("id")
        change = f"change {info['change']:.4f}"
        if rid:
            self._make_record(kind, info, payload if kind == "darts" else [])
        if kind == "darts":
            ncam = len(info.get("views") or [])
            self.log(f"{len(payload)} new dart(s)  ({change}, {info['seconds']:.2f} s"
                     + (f", {ncam} cameras" if ncam > 1 else "")
                     + (", forced check" if info.get("forced") else "") + ")", "detect", rec=rid)
            for i, d in enumerate(payload):
                self.log(f"    dart {i + 1}: {describe_dart(dart_record(d))}", "detect")
            ai_on = bool(self.engine.tip_ai)
            for d in payload:
                if d.hit is not None:
                    d.hit.ai_ok = d.ai_used if ai_on else None
                    if len(getattr(d, "views", None) or []) > 1:
                        d.hit.cams = [(c, lab) for c, lab, _ in d.views]
                    self.add_dart(d.hit, "auto", img=d.tip, det_id=rid, cam=getattr(d, "cam", 0))
                else:
                    self.log("    a dart without a score (no calibration?) - ignored", "warn", rec=rid)
        elif kind == "takeout":
            vs = info.get("vs_empty")
            self.log(f"takeout: darts pulled out ({change}" + (f", vs. empty board {vs:.4f})" if vs is not None
                                                               else ")"), "detect", rec=rid)
            if info.get("ghosts"):
                self.log(f"    ignored {' '.join(info['ghosts'])}: the board looks exactly like the empty board, "
                         "so these are traces of the pulled darts, not new ones", "dim")
            if self.pending:
                self.log(f"    {len(self.pending)} waiting dart(s) dropped (the darts were pulled out)", "dim")
                self.pending = []
            if g is None or g.finished:
                return
            if g.turn:
                n, was_over = len(g.turn), g.turn_over
                if not self._advance():
                    return
                self.refresh()
                name = self._cur_name()
                self.log(f"-> next player: {name}", "game")
                if not was_over:
                    self.set_status(f"Darts pulled out after only {n} dart(s) – {name} is up. "
                                    "If a dart was not detected: Undo, then add it by hand.", "warn")
                else:
                    self.set_status(f"{name}, you're up!", "ok")
            else:
                self.set_status(f"Board is empty – {self._cur_name()}, throw!", "dim")
        elif kind == "missed":
            vs = info.get("vs_empty")
            self.log(f"the board changed but NO dart was found, and it does not look empty "
                     f"({change}, vs. empty board {vs:.4f}) - a dart that was not detected?", "warn", rec=rid)
            if g is not None and not g.finished:
                self.set_status("Something changed but no dart was found. If a dart was thrown, "
                                "click where it is on the dartboard.", "warn")
        elif kind == "nothing":
            if rid:
                self.log(f"small change, no dart found ({change})", "dim", rec=rid)
                if g is not None and not g.turn_over:
                    self.set_status("Small change seen but no dart found – if you threw, click it on the board.",
                                    "dim")
        elif kind == "blocked":
            self.log(f"something is in front of the board ({change}) - waiting", "dim")
            self.set_status("Something is in front of the board…", "dim")

    def check_now(self):
        self.engine.check_now()
        self.log("Manual check requested")
        if self.engine.problem:
            self.set_status(f"Cannot check: {self.engine.problem}", "warn")

    def board_empty(self):
        self.engine.reset(empty=True)
        self.log("Reference reset: the current pictures are the empty board now")
        self.set_status("OK – the current pictures are the empty board now.", "dim")

    def _flush_pictures(self, timeout=5.0):
        """The watcher saves the check pictures in the background: wait until they are on disk."""
        fl = getattr(self.engine.watcher, "flush", None)
        if fl is not None:
            before = getattr(self, "_status", None)
            self.status.configure(text="Saving check pictures…", text_color=STATUS_COLORS["dim"])
            self.status.update_idletasks()        # show it before a possible short wait
            try:
                fl(timeout=timeout)
            except Exception:
                self._loop_error("waiting for the check pictures")
                return
            if before is not None:
                self.status.configure(text=before[0], text_color=STATUS_COLORS.get(before[1], TEXT))

    def inspect(self, rid):
        self._flush_pictures(3.0)
        rec = self.records.get(rid)
        if rec is None:
            self.set_status(f"No data for check {rid}.", "warn")
            return
        Inspector(self, rec)

    def inspect_last(self):
        if not self.records:
            self.set_status("No camera check yet.", "dim")
            return
        self.inspect(next(reversed(self.records)))

    def inspect_dart(self, i):
        if self.debug and self.game and i < len(self.game.turn) and self.game.turn[i].det_id:
            self.inspect(self.game.turn[i].det_id)

    # ------------------------------------------------------------------ actions
    def _log_fix(self, text):
        """Write a correction into the throw log, next to the pictures of the detections."""
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            with open(os.path.join(LOG_DIR, "log.txt"), "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y%m%d_%H%M%S')}  FIX       {text}\n")
        except OSError as e:
            self.log(f"throwlog/log.txt could not be written: {e}", "warn")

    def _stem_of(self, det_id):
        rec = self.records.get(det_id) if det_id else None
        return (rec or {}).get("stem") or "-"

    def add_dart(self, hit, source, img=None, det_id=None, cam=None):
        g = self.game
        if g is None:
            return
        hit.source = source
        if img is not None:
            hit.img = (float(img[0]), float(img[1]))
            hit.cam = cam
        hit.det_id = det_id
        if self.selected is not None and source != "auto":
            self._correct(self.selected, hit)
            return
        if g.finished:
            what = "game" if self._kind() == "game" else "session"
            self.set_status(f"{hit.label} ignored – the {what} is over (Undo, Rematch or Menu).", "warn")
            self.log(f"dart {hit.label} ignored: {what} over", "warn", rec=det_id)
            return
        ev, accepted = None, False
        if not g.turn_over:
            n0 = len(g.turn)
            ev = g.add(hit)
            accepted = ev is not False and \
                not (isinstance(ev, dict) and ev.get("type") in ("refused", "rejected", "ignored")) \
                and (ev is not None or len(g.turn) > n0)
        if not accepted:
            why = "bust" if getattr(g, "bust", False) else f"{len(g.turn)} darts thrown"
            if source == "auto":
                # most likely the takeout was not seen and the next player is already throwing
                # (game of 28.11.: 4 darts in a row were lost like this) - keep them waiting
                self.pending.append((hit, img, det_id, cam))
                names = " ".join(h.label for h, *_ in self.pending)
                self.set_status(f"Turn is over ({why}) but new dart(s) were found: {names}. If the next player "
                                "is throwing, press Next player – they will count for them.", "warn")
                self.log(f"dart {hit.label} is waiting: turn already over ({why}) - Next player adds it", "warn",
                         rec=det_id)
            else:
                self.set_status(f"{hit.label} ignored – the turn is over ({why}). Pull the darts out "
                                "(or press Next player).", "warn")
                self.log(f"dart {hit.label} ignored: turn already over ({why})", "warn", rec=det_id)
            return
        if source != "auto":
            where = f" clicked=({hit.img[0]:.0f},{hit.img[1]:.0f}) cam{(cam or 0) + 1}" \
                if source == "camera" and hit.img else ""
            self._log_fix(f"added by hand ({SOURCE_NAMES.get(source, source)}): {hit.label}{where} "
                          "(a dart that was not detected)")
        ev = ev if isinstance(ev, dict) else {}
        typ, text = ev.get("type", ""), ev.get("text") or ""
        if text.strip() == hit.label:
            text = ""
        st = self._state()
        p = self._active(st)
        bust = typ == "bust" or getattr(g, "bust", False)
        self.log(f"{p.get('name')}: dart {len(g.turn)} = {hit.label} ({SOURCE_NAMES.get(source, source)}) -> "
                 f"{p.get('main')}" + (f"  [{typ}{': ' + text if text else ''}]" if typ not in ("", "score") else ""),
                 "game", rec=det_id)
        self._flash = {"hit_target": "#2f6b3a", "bust": RED_DARK, "miss_target": "#3a3f4a"}.get(
            typ, "#2f6b3a" if hit.points else "#3a3f4a")
        self.refresh()
        if g.finished:
            winner = name_of(st.get("winner"))
            if self._kind() == "game" and winner:
                self.set_status(f"🏆  {winner} wins with {hit.label}!", "ok")
            else:
                self.set_status(text or "Session complete.", "ok")
            self._on_finished()
        elif bust:
            self.set_status(f"BUST! ({hit.label}) – pull the darts out.", "warn")
        elif g.turn_over:
            sep = " " if text.endswith(("!", ".", "?")) else ". "
            self.set_status(f"{hit.label}  –  {text + sep if text else ''}Pull the darts out.")
        else:
            self.set_status(f"{hit.label}" + (f"  –  {text}" if text else ""))
        self._flair(ev, st)
        self._sound_dart(hit, ev, st)

    # ------------------------------------------------------------------ the caller (sound.py)
    def _snd_settings(self):
        return self.sound.settings if self.sound is not None else {}

    def _say(self, parts, fx=None):
        if self.sound is None:
            return
        try:
            if fx:
                self.sound.effect(fx)
            if parts:
                self.sound.say(parts)
        except Exception:
            self._loop_error("playing a sound")

    def _target_call(self, st, pause=True):
        """Training: the new target ("Double sixteen"), once per change."""
        s = self._snd_settings()
        tgt = None if st.get("finished") else st.get("target")
        if self._kind() != "training" or not s.get("call_target") or not tgt or tgt == self._said_target:
            return []
        self._said_target = tgt
        return ([350] if pause else []) + sound.phrase_field(tgt)

    def _sound_dart(self, hit, ev, st):
        """What the caller says / plays after an accepted dart."""
        if self.sound is None:
            return
        g, s = self.game, self._snd_settings()
        typ = ev.get("type", "")
        types = {typ} | {e.get("type") for e in ev.get("events") or [] if isinstance(e, dict)}
        text = str(ev.get("text") or "")
        kind = self._kind()
        fx = {"hit_target": "hit", "miss_target": "miss", "bust": "bust"}.get(typ)
        if fx is None and s.get("dart_click", True):
            fx = "dart"
        parts = list(sound.phrase_dart(s, hit.label, kind))
        gap = [250] if parts else []
        if self.mode_key == "x01":
            p = g.player
            if types & {"leg_won", "set_won", "game_won"}:
                what = "match" if "game_won" in types else "set" if "set_won" in types else "leg"
                parts += gap + sound.phrase_game_shot(s, what, p.name)
                fx = "fanfare" if s.get("fanfare_180", True) else fx
            elif typ == "bust" or getattr(g, "bust", False):
                parts += gap + sound.phrase_turn(s, 0, bust=True)
            elif g.turn_over:
                pts = getattr(p, "turn_start", 0) - getattr(p, "remaining", 0)
                parts += gap + sound.phrase_turn(s, pts)
                if pts == 180 and s.get("fanfare_180", True):
                    fx = "fanfare"
        else:
            if "game_won" in types and kind == "game":
                if "SHANGHAI" in text.upper():
                    parts += gap + ["shanghai"]
                parts += sound.phrase_game_shot(s, "match", name_of(st.get("winner")))
                fx = "fanfare" if s.get("fanfare_180", True) else fx
            elif g.finished:
                parts += [300, "well_done"]
            else:
                if typ == "hit_target" and "checked out" in text.lower():
                    parts += [200, "checkout"]
                parts += self._target_call(st)
        self._say(parts, fx)

    def _sound_next(self, short_turn_points, leg_before):
        """The next player is up: the score of a short turn, "Anna, you require 40" / a new leg."""
        if self.sound is None or self.game is None:
            return
        g, s = self.game, self._snd_settings()
        parts = []
        if self.mode_key == "x01":
            if short_turn_points is not None:
                parts += sound.phrase_turn(s, short_turn_points)
            st = self._state()
            p = g.player
            if getattr(g, "leg_no", 0) != leg_before:
                parts += ([300] if parts else []) + sound.phrase_game_on(s, p.name)
            else:
                req = sound.phrase_require(s, p.name, getattr(p, "remaining", 0), bool(st.get("checkout")))
                parts += ([300] if parts and req else []) + req
        else:
            parts += self._target_call(self._state(), pause=False)
        self._say(parts, None)

    def _sound_start(self, names):
        if self.sound is None:
            return
        self._said_target = None
        self._make_name_clips(names)
        st = self._state()
        active = next((p for p in st.get("players") or [] if p.get("active")), None) or {}
        first = name_of(active.get("name"))
        parts = []
        if self._kind() == "game":
            parts = sound.phrase_game_on(self._snd_settings(), first if len(names) > 1 else None)
        parts += self._target_call(st, pause=bool(parts))
        self._say(parts)

    def _make_name_clips(self, names):
        """The players' names in the voice of the pack (once per name, in the background)."""
        snd = self.sound
        if snd is None or voicepack is None or not snd.pack_path or not self._snd_settings().get("call_names", True):
            return
        missing = [n for n in names if not snd.has(sound.name_key(n))]
        if not missing:
            return
        path = snd.pack_path

        def work():
            try:
                failed = voicepack.make_names(path, missing)
                snd.reload_names()
                if failed:
                    self.events.put(("log", "dim", f"caller: names not made ({failed[0][1]}) - "
                                                   "the caller leaves them out"))
            except Exception:
                self.events.put(("log", "dim", "caller: names not made: " + traceback.format_exc().splitlines()[-1]))
        threading.Thread(target=work, name="voice-names", daemon=True).start()

    def toggle_sound(self):
        if self.sound is None:
            self.toast("No sound (see Settings → Sound & caller)", ORANGE)
            return
        cfg = self.settings.setdefault("sound", {})
        cfg["enabled"] = not self.sound.settings.get("enabled", True)
        self.sound.configure(cfg)
        if not cfg["enabled"]:
            self.sound.stop()
        self._save_settings()
        self._paint_sound_btn()
        if self.screen == "sound":
            self.show_sound()
        self._publish()
        self.toast("🔊  Sound on" if cfg["enabled"] else "🔇  Sound off", ACCENT if cfg["enabled"] else DIM)

    def _paint_sound_btn(self):
        if hasattr(self, "sound_btn"):
            on = self.sound is not None and self.sound.settings.get("enabled", True)
            self.sound_btn.configure(text="🔊" if on else "🔇")

    def _flair(self, ev, st):
        """A small, quiet toast for the big moments (180, checkout, leg / set / game won)."""
        for e in [ev] + [x for x in ev.get("events") or [] if isinstance(x, dict)]:
            typ = e.get("type", "")
            if typ == "hit_target" and self.mode_key == "checkout" and "checked out" in str(e.get("text")).lower():
                typ = "checkout"
            if typ not in TOAST_EVENTS or (typ == "finished" and self._kind() == "training"):
                continue
            text = e.get("text") or {"180": "180", "game_won": f"🏆  {name_of(st.get('winner')) or ''} wins",
                                     "leg_won": "Leg won", "set_won": "Set won", "checkout": "Checkout",
                                     "finished": "Finished"}.get(typ, typ)
            if typ == "game_won" and not text.startswith("🏆"):
                text = "🏆  " + text
            self.toast(text, TOAST_EVENTS[typ])
            return

    def _on_finished(self):
        self._record_session()
        self._cancel_finish()
        self._publish()                       # the phone gets the finished session (its Summary button) now
        if self._kind() == "training":
            self.toast("Session complete", BLUE)
            self._finish_job = self.root.after(1400, self._auto_summary)

    def _auto_summary(self):
        self._finish_job = None
        if self.game is not None and self.game.finished and self.screen == "game":
            self.show_session_summary()

    def show_session_summary(self):
        s = self._record_session()
        if s is None or not s.get("throws"):
            self.set_status("No darts in this session yet.", "dim")
            return
        self.open_summary(s, back="game")

    def _correct(self, i, hit):
        g = self.game
        self.selected = None
        if i >= len(g.turn):
            self.refresh()
            return
        old = g.turn[i]
        # where the user clicked = where the tip really is (training / test material)
        where = f" clicked=({hit.img[0]:.0f},{hit.img[1]:.0f}) cam{(hit.cam or 0) + 1}" \
            if hit.source == "camera" and hit.img else ""
        found = f" found=({old.img[0]:.0f},{old.img[1]:.0f}) cam{(old.cam or 0) + 1}" if old.img else ""
        if hit.img is None:
            hit.img, hit.cam = old.img, old.cam
        hit.det_id = old.det_id
        hit.fixed_from = old.fixed_from or old.label
        if hit.x is None and hit.label != "MISS":   # typed / web: keep the dart on the board (heatmap)
            if old.x is not None and board.score(old.x, old.y).label == hit.label:
                hit.x, hit.y = old.x, old.y
            else:
                hit.x, hit.y = field_point(hit.label)
        hit.ai_ok = None
        was_finished = g.finished
        g.replace(i, hit)
        self._log_fix(f"dart {i + 1} of the turn: detected {old.label} -> correct is {hit.label}  "
                      f"(check {old.det_id or '-'}, files {self._stem_of(old.det_id)}, "
                      f"was {SOURCE_NAMES.get(old.source, old.source)}){found}{where}")
        self.log(f"correction: dart {i + 1} {old.label} -> {hit.label} "
                 f"({SOURCE_NAMES.get(hit.source, hit.source)})", "game", rec=old.det_id)
        if was_finished and not g.finished:
            self._cancel_finish()
        self.refresh()
        self.set_status(f"Corrected to {hit.label}", "ok")
        if g.finished and not was_finished:
            self._on_finished()

    def undo(self):
        g = self.game
        if g is None:
            return
        if self.pending:                              # the newest thing is a waiting dart
            hit, _, det_id, _ = self.pending.pop()
            self.log(f"undo: waiting dart {hit.label} dropped", "game", rec=det_id)
            self.set_status(f"Waiting dart {hit.label} dropped.")
            return
        before, cur = list(g.turn), g.current
        ev = g.undo()
        self.selected = None
        self._cancel_finish()
        if (ev is None or ev is False) and list(g.turn) == before and g.current == cur:
            self.set_status("Nothing to undo.", "dim")
        elif g.current == cur and len(g.turn) == len(before) - 1 and before:
            h = before[-1]
            self._log_fix(f"undo: removed {h.label} (check {h.det_id or '-'}, files {self._stem_of(h.det_id)}, "
                          f"{SOURCE_NAMES.get(h.source, h.source)})")
            self.log(f"undo: removed {h.label}", "game", rec=h.det_id)
            self.set_status(f"Removed {h.label}.")
        else:
            self.prev_turn = []
            name = self._cur_name()
            self.log(f"undo: change of player taken back - {name} again", "game")
            self.set_status(f"Back to {name}'s turn (the change of player was undone).")
        self.refresh()

    def miss(self):
        self.add_dart(Hit(0, 0, "MISS"), "miss")

    def _advance(self):
        """The next player's turn (button, takeout). False if the game does not allow it."""
        g = self.game
        if g is None or g.finished:
            return False
        before = list(g.turn)
        short = None
        if self.mode_key == "x01" and g.turn and not g.turn_over:     # pulled out after 1 or 2 darts
            p = g.player
            short = getattr(p, "turn_start", 0) - getattr(p, "remaining", 0)
        leg_before = getattr(g, "leg_no", 0)
        if g.next_player() is False:
            return False
        self.prev_turn = before
        self.selected = None
        self._sound_next(short, leg_before)
        return True

    def next_player(self):
        g = self.game
        if g and self._advance():
            self.refresh()
            name = self._cur_name()
            self.log(f"next player (button): {name}", "game")
            self.set_status(f"{name}, you're up!")
            self.engine.reset(empty=False)
            waiting, self.pending = self.pending, []
            for hit, img, det_id, cam in waiting:     # darts found while the old turn was over
                self.log(f"waiting dart {hit.label} now counts for {name}", "game", rec=det_id)
                self.add_dart(hit, "auto", img=img, det_id=det_id, cam=cam)

    def select_dart(self, i):
        if self.game is None or i >= len(self.game.turn):
            return
        self.selected = None if self.selected == i else i
        self.refresh()
        if self.selected is not None:
            self.set_status(f"Correct dart {i + 1}: click the right field on the dartboard"
                            + (", in a camera picture or type it." if self.debug else "."))

    def _typed(self, _e=None):
        text = self.entry.get()
        self.entry.delete(0, "end")
        try:
            hit = board.hit_from_label(text)
        except (ValueError, IndexError):
            self.set_status(f"Can't read '{text}'. Use e.g. T20, D16, 5, 25, BULL, 0.", "warn")
            return
        self.add_dart(hit, "typed")

    def _board_click(self, hit):
        self.add_dart(hit, "board")

    def _camera_click(self, cam, e):
        tile = next((t for t in self.cam_tiles if t["cam"] == cam), None)
        s = self.slot(cam)
        if tile is None or tile["view"] is None or s is None:
            return
        sc, ox, oy, fw, fh = tile["view"]
        x, y = (e.x - ox) / sc, (e.y - oy) / sc
        if not (0 <= x < fw and 0 <= y < fh):
            return                                   # clicked beside the picture
        if s.calib is None:
            self.set_status(f"{s.name}: no calibration yet.", "warn")
            return
        if self.waiting_for_twenty == cam:
            cal = copy.deepcopy(s.calib)             # the detection thread may still use the old one
            cal.set_twenty((x, y))
            try:
                cal.save(s.calib_file)
            except OSError as ex:
                self.log(f"{s.calib_file} could not be saved: {ex}", "warn")
            self.waiting_for_twenty = None
            self._mark_tiles_dirty()
            self.log(f"{s.name}: 20 set by click at ({x:.0f}, {y:.0f})", "ok")
            self._set_calibration(cam, cal)
            nxt = next((o.cam for o in self.engine.slots if o.calib is not None and not o.calib.oriented), None)
            if nxt is not None:
                self.ask_twenty(nxt)
            else:
                self.set_status("20 set – ready, throw!  (F12 = back to the normal view)", "ok")
            return
        if not s.calib.oriented:
            self.ask_twenty(cam)
            return
        self.add_dart(s.calib.score_pixel(x, y), "camera", img=(x, y), cam=cam)

    # ------------------------------------------------------------------ problem report
    def report_problem(self):
        dlg = ctk.CTkInputDialog(text="What went wrong?\n(e.g. 'dart 2 was T20 but shown as 20', "
                                      "'dart not detected', 'next player came too early')",
                                 title="Report a problem")
        note = dlg.get_input()
        if note is None:
            return
        self._flush_pictures()
        try:
            folder = self._write_report(note)
        except Exception:
            self._error("writing the problem report", traceback.format_exc())
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(f"Problem report: {folder}\nNote: {note}")
        self.log(f"Problem report saved: {folder}  (path copied to the clipboard)", "ok")
        on_server = self.cloud is not None and bool(self.settings.get("server_url"))
        if on_server:                    # to the Proxmox server right away (files settle for cloudsync.SETTLE s)
            self.root.after(int((cloudsync.SETTLE + 3) * 1000), self.cloud.sync_now)
        self.set_status("Problem report saved" + (" (and sent to the server)" if on_server else "") +
                        " – the folder path is in the clipboard, paste it to Claude.", "ok")

    def _write_report(self, note):
        stamp = time.strftime("%Y%m%d_%H%M%S")
        folder = os.path.join(REPORT_DIR, stamp)
        os.makedirs(folder, exist_ok=True)
        saved = []

        def img(name, image):
            if image is not None:
                cv.imwrite(os.path.join(folder, name), image, [cv.IMWRITE_JPEG_QUALITY, 95])
                saved.append(name)

        def sfx(cam):                                  # camera 1 keeps the old file names
            return "" if cam == 0 else f"_cam{cam + 1}"

        for s in self.engine.slots:
            frame = self.engine.get_frame(s.cam)
            img(f"current{sfx(s.cam)}.jpg", frame)
            if frame is not None and s.calib is not None and \
                    tuple(s.calib.image_size) == (frame.shape[1], frame.shape[0]):
                img(f"current_overlay{sfx(s.cam)}.jpg", s.calib.draw_overlay(frame))
            v = self.watcher.views.get(s.cam)
            img(f"watcher_reference{sfx(s.cam)}.jpg", v.ref if v is not None else None)
            img(f"calibration_picture{sfx(s.cam)}.jpg", s.calib_frame)
        for r in list(self.records.values())[-6:]:
            n = r["id"].lstrip("#")
            for v in r["views"]:
                b, a = self.record_frames(v)
                img(f"check_{n}_{r['kind']}{sfx(v['cam'])}_before.jpg", b)
                img(f"check_{n}_{r['kind']}{sfx(v['cam'])}_after.jpg", a)

        def jdump(o):
            return json.dumps(o, indent=2, default=lambda v: v.tolist() if hasattr(v, "tolist") else str(v))

        pc = (self.settings.get("pc_name") or (cloudsync.default_pc_name() if cloudsync else "")) or "?"
        L = [f"PROBLEM REPORT {time.strftime('%Y-%m-%d %H:%M:%S')}", f"PC: {pc}", "", f"Note: {note}", ""]
        L += ["== Versions", f"python {platform.python_version()}, opencv {cv.__version__}, numpy {np.__version__}, "
              f"customtkinter {ctk.__version__}, {platform.platform()}", ""]
        L += ["== Settings", jdump({k: ("(hidden)" if k == "server_token" and v else v)    # never the access key
                                    for k, v in self.settings.items()}), ""]
        L += ["== Cameras"]
        for s in self.engine.slots:
            L.append(f"{s.name}: source {s.source}, stats "
                     f"{s.camera.stats() if s.camera is not None else 'not connected'}, problem {s.problem}")
        L += ["", "== Status", f"status line: {self.status.cget('text')}", f"live line: {self.live.cget('text')}",
              f"processing problem: {self.engine.problem}", f"errors this session: {self.error_count}", ""]
        L += ["== Calibration"]
        for s in self.engine.slots:
            c = s.calib
            L.append(f"{s.name}: " + ("none" if c is None else
                                      f"{c.summary()}, size {c.image_size}, oriented {c.oriented}, "
                                      f"20 at {c.twenty_point}"))
            if c is not None:
                L.append(jdump(c.quality))
        L += ["", "== tuning.json", jdump(self.engine.tuning), ""]
        w = self.watcher
        if self.engine.slots:
            d = self.engine.slots[0].detector
            L += ["== Detector", f"tip AI: {self.engine.ai_status}"]
            L += [f"{k} = {v!r}" for k, v in tuning.settings_of(d).items()]
            if d.tip_ai:
                L += [f"tip_ai.{k} = {v!r}" for k, v in tuning.settings_of(d.tip_ai).items()]
        L += ["", "== Watcher", f"state {w.state}, motion {w.motion:.5f}, turn darts {w.turn_darts}, "
                                f"turn complete {w.turn_complete}, cameras {list(c + 1 for c in w.views)}"]
        L += [f"{k} = {v!r}" for k, v in tuning.settings_of(w).items()]
        L += ["", "== Game"]
        if self.pending:
            L.append("waiting darts (found while the turn was over): "
                     + " ".join(f"{h.label}[{i}]" for h, _, i, _ in self.pending))
        g = self.game
        if g is None:
            L.append("no game")
        else:
            st = self._state()
            L.append(f"{st.get('title', self.mode_key)} ({self.mode_key}; {self._options_text() or 'default options'})"
                     f", finished {bool(g.finished)}, winner {name_of(st.get('winner')) or '-'}")
            L += [f"{p.get('name')}: {p.get('main')}  {p.get('sub') or ''}  {p.get('stats') or ''}"
                  for p in st.get("players") or []]
            if st.get("target") or st.get("hint"):
                L.append(f"target {st.get('target')}, hint {st.get('hint')!r}")
            L.append("turns:")
            L += ["  " + line for line in self._turn_lines()]
        L += ["", "== Recent checks (newest last)"]
        for r in list(self.records.values())[-15:]:
            L.append(f"{r['id']} {r['time']} {r['kind']} change {r['change']:.4f} vs_empty {r.get('vs_empty')} "
                     f"files {r.get('stem')}")
            L += [f"    {describe_dart(x)}" for x in r["darts"]]
            if len(r["views"]) > 1:
                for v in r["views"]:
                    L.append(f"    cam {v['cam'] + 1}: change {v['change']:.4f}, ran {v['ran']}, "
                             f"darts {' '.join(x['label'] for x in v['darts']) or '-'}, files {v['dir']}/{v['stem']}")
        L += ["", "== Saved pictures", ", ".join(saved), "", "== Log (newest last)"]
        L += list(self.log_lines)[-400:]
        with open(os.path.join(folder, "report.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(L) + "\n")
        for s in self.engine.slots:
            if s.calib is not None:
                name = "calibration.json" if s.cam == 0 else f"calibration_cam{s.cam + 1}.json"
                with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
                    json.dump(s.calib.to_dict(), f, indent=2, default=str)
        return folder

    # ------------------------------------------------------------------ drawing
    def set_status(self, text, level="info"):
        self.status.configure(text=text, text_color=STATUS_COLORS.get(level, TEXT))
        self._status = (text, level)
        self._publish()

    # ------------------------------------------------------------------ web view
    def _web_action(self, act):
        """An action from the browser (webview.py checked it) - the same as the buttons / clicks here.
        The page does its own menu navigation; only what changes the game comes here."""
        do = act.get("do")
        if do == "undo":
            self.undo()
        elif do == "miss":
            self.miss()
        elif do == "next":
            self.next_player()
        elif do == "check":
            self.check_now()
        elif do == "select":
            self.select_dart(int(act.get("i", -1)))
        elif do == "board":
            x, y = float(act["x"]), float(act["y"])
            if math.isfinite(x) and math.isfinite(y) and math.hypot(x, y) <= 1.25:
                self._board_click(board.score(x, y))
        elif do == "correct":                     # dart i of the turn is really <label>
            i = int(act["i"])
            if self.game is not None and i < len(self.game.turn):
                self.selected = i
                self.add_dart(board.hit_from_label(act["label"]), "typed")
        elif do == "dart":                        # a dart typed in by its field
            self.add_dart(board.hit_from_label(act["label"]), "typed")
        elif do == "setup":
            key = act["mode"]
            if getattr(modes.MODES[key], "developer", False) and not self.developer:
                raise ValueError("the test mode needs developer mode (Settings)")
            self.show_modes(getattr(modes.MODES[key], "kind", "game"))
            self.select_mode(key)
        elif do == "start":
            key = str(act.get("mode") or "")
            if modes is None or key not in modes.MODES:
                raise ValueError(f"unknown mode {key!r}")
            if getattr(modes.MODES[key], "developer", False) and not self.developer:
                raise ValueError("the test mode needs developer mode (Settings)")
            kind = getattr(modes.MODES[key], "kind", "game")
            roster = self.settings.get("players") or []
            names = [self.remember_player(n) for n in act.get("players") or []][:MAX_PLAYERS]   # new names are saved
            names = [n for n in names if n]
            if not names:                         # no players given: the last ones of this kind
                names = [n for n in self.settings.get("chosen", {}).get(kind) or [] if n in roster] or roster[:1]
            if not names or len(set(names)) != len(names):
                raise ValueError("players must be given and different")
            opts = self.coerce_options(key, act.get("options") or {})
            self.settings.setdefault("chosen", {})[kind] = names
            self.settings.setdefault("mode_options", {})[key] = opts
            self.settings.setdefault("last_mode", {})[kind] = key
            self._save_settings()
            self.start_game(key, names, opts)
        elif do == "rematch":
            if self.game is not None:
                self.rematch()
        elif do == "menu":
            if self.screen == "game":
                self.leave_game()
            else:
                self.show("menu")
        elif do == "add_player":                  # a new name from the web page: saved for good
            if self.remember_player(act.get("name")) is None:
                raise ValueError("no name")
            self._publish()
        elif do == "players":
            names = [str(n).strip() for n in act.get("players") or [] if str(n).strip()][:MAX_ROSTER]
            if not names or len({n.casefold() for n in names}) != len(names):
                raise ValueError("player names must be given and different")
            self.settings["players"] = names
            self._save_settings()
            self._make_name_clips(names)
            if self.screen == "players":
                self.show_players()
            self._publish()
        elif do == "mute":
            self.toggle_sound()
        elif do == "sound":
            self._web_sound(act["settings"])
        elif do == "say":
            if self.sound is not None:
                names = [p[5:] for p in act["parts"] if isinstance(p, str) and p.startswith("name:")]
                if names:
                    self._make_name_clips(names)
                if act["parts"] == ["180"] and self.sound.settings.get("fanfare_180", True):
                    self.sound.effect("fanfare", force=True)
                self.sound.say(act["parts"], force=True)
        elif do == "effect":
            if self.sound is not None:
                self.sound.effect(act["name"], force=True)
        elif do == "voices":
            if self.sound is not None:
                self._load_more_voices()
        elif do == "make_voice":
            choice = next((c for c in getattr(self, "_voice_choices", []) if c[0] == act["voice"] and c[2] == act["engine"]), None)
            if choice is None:
                raise ValueError("unknown voice")
            if not self.start_voice_maker(*choice):
                raise ValueError("a voice pack is being made already")
        elif do == "settings":
            err = self.apply_settings(act["sources"], act["web"], act["web_port"])
            if err:
                raise ValueError(err)
            if self.screen == "settings":
                self.show_settings()
            self.toast("Settings saved (web)", ACCENT)
            self._publish()
        elif do == "developer":                   # Settings on the web page
            self.settings["developer"] = bool(act["on"])
            self._save_settings()
            if self.screen == "settings":
                self.show_settings()
            elif self.screen == "modes":
                self.show_modes(self.modes_kind)
            self.toast("Developer mode " + ("on" if self.developer else "off") + " (web)", ACCENT)
            self._publish()
        elif do == "delete_game":
            if self.history is not None:
                g = self.history.game(act["id"])
                if g is not None:
                    self._delete_game(g["id"], g["title"], g["started"], ask=False)
        else:
            raise ValueError(f"unknown action {do!r}")

    def _web_sound(self, given):
        """Sound settings from the web page (already checked by sound.clean_settings)."""
        if self.sound is None:
            raise ValueError("no sound on the PC")
        cfg = self.settings.setdefault("sound", {})
        new_pack = given.get("pack") not in (None, self.sound.pack_name)
        cfg.update(given)
        cfg["pack"] = given.get("pack") or self.sound.pack_name
        self.sound.configure(cfg)
        if new_pack:
            self.sound.load_pack(cfg["pack"])
            self._make_name_clips(self.settings.get("players") or [])
            self.root.after(250, self._sound_demo)
        if not cfg.get("enabled", True):
            self.sound.stop()
        self._save_settings()
        self._paint_sound_btn()
        if self.screen == "sound":
            self.show_sound()
        self._publish()

    def _web_settings(self):
        """Everything the web page's Settings screen shows (no debug things)."""
        out = {"sources": list(self.settings.get("sources") or []), "web": bool(self.settings.get("web", True)),
               "web_port": int(self.settings.get("web_port", 8000)), "max_cameras": MAX_CAMERAS,
               "sound_ok": self.sound is not None, "history_rev": self._history_rev,
               "developer": self.developer}
        if self.sound is None:
            out["sound_error"] = ("pygame-ce is missing or there is no audio device (pip install pygame-ce)"
                                  if sound is not None else "sound.py could not be loaded")
            return out
        out.update(sound=dict(sound.DEFAULTS, **self.sound.settings), pack=self.sound.pack_name,
                   packs=[{k: p[k] for k in ("name", "lang", "voice", "engine", "clips")} for p in self._packs],
                   voices=[list(v) for v in getattr(self, "_voice_choices", [])],
                   voice_status=dict(self._voice_status),
                   switches=[[k, lab] for k, lab in self.SOUND_SWITCHES],
                   effect_switches=[[k, lab] for k, lab in self.EFFECT_SWITCHES],
                   effects=list(sound.EFFECTS), presets=[[k, v] for k, v in sound.NUMBER_PRESETS.items()],
                   first_player=(self.settings.get("players") or ["Player 1"])[0])
        return out

    def _web_throws(self):
        """Every session's darts to the web view (for /heatmap.png and /session), plus "all"."""
        if self.web is None or not hasattr(self.web, "set_throws"):
            return
        try:
            # _record_session makes a new throws list on every change (also corrections / undo)
            for s in self.sessions:
                if s.get("throws") and s.get("_web_ref") is not s["throws"]:
                    self.web.set_throws(s["id"], s["throws"])
                    s["_web_ref"] = s["throws"]
            counted = [s for s in self.sessions if s.get("throws") and s.get("counts", True)]   # no test mode
            refs = tuple(id(s["throws"]) for s in counted)
            if refs and getattr(self, "_web_all_ref", None) != refs:
                self.web.set_throws("all", [t for s in counted for t in s["throws"]])
                self._web_all_ref = refs
        except Exception:
            self._loop_error("giving the darts to the web view")

    def _web_summary(self):
        s = self._summary
        if s is None or self.screen != "summary":
            return None
        st = s.get("_stats") or {}
        sid = str(s.get("id") or "")
        player = s.get("_player")                 # the PC window's "whose heatmap" choice
        if sid.startswith("all:"):                # "all darts of a player": the "all" session, one player
            sid, player = "all", sid[4:]
        url = f"/heatmap.png?session={quote(sid)}" + (f"&player={quote(player)}" if player else "")
        targets = {t.get("target") for t in s.get("throws") or [] if t.get("target")}
        return {"id": s.get("id"), "session": sid, "player": player, "title": s.get("title"),
                "subtitle": s.get("subtitle"), "names": s.get("names"), "kind": s.get("kind"),
                "key": s.get("key"), "options": s.get("options"), "ready": s.get("_pic") is not None,
                "target": targets.pop() if len(targets) == 1 else None,
                "heatmap": url + f"&v={self._rev_of(s)}",
                "rounds": self._summary_rounds(s),
                "stats": {**{k: st.get(k) for k in ("points", "per_dart", "doubles", "triples", "bulls", "misses",
                                                    "best_dart", "mean_dist_mm", "r50_mm", "r90_mm")},
                          "count": st.get("count", len(s.get("throws") or [])),
                          "hit_rate": st.get("hit_rate") if st.get("per_target", True) else None,
                          "spread_mm": st.get("spread_mm"), "offset_mm": st.get("offset_mm"),
                          "offset_text": st.get("offset_text"),
                          "per_target": [{"label": lab, "hits": h, "count": c, "text": t}
                                         for lab, h, c, t in self._target_rows(st)][:40]}}

    def _publish(self):
        """Give the browser the current state - called after every change, but the state is built
        only once per GUI event: one after_idle job collects all the calls of that event."""
        if getattr(self, "web", None) is None or getattr(self, "_publish_job", None) is not None:
            return
        try:
            self._publish_job = self.root.after_idle(self._publish_idle)
        except tk.TclError:                                # the window is closing
            self._publish_job = None

    def _publish_idle(self):
        self._publish_job = None
        if self.web is None or self._stop.is_set() or getattr(self, "_publishing", False):
            return
        self._publishing = True                            # an error while publishing logs + publishes again
        try:
            with self._frozen_state():
                self._publish_now()
        except Exception:
            self._loop_error("publishing the web view")
        finally:
            self._publishing = False

    def _rev_of(self, s):
        if str(s.get("id", "")).startswith("all:"):
            return sum(x.get("rev", 0) for x in self.sessions)
        return s.get("rev", 0)

    def _publish_now(self):
        text, level = getattr(self, "_status", ("", "info"))
        if getattr(self, "_catalog_dev", None) is not self.developer:     # again when developer mode changes
            self._catalog, self._catalog_dev = self.mode_catalog(), self.developer
        if self.game is not None:
            self._record_session()                    # live darts for the heatmaps / statistics
        self._web_throws()
        roster = list(self.settings.get("players") or [])
        state = {"status": {"text": text, "color": WEB_COLORS.get(level, "#f2f2f2")}, "screen": self.screen,
                 "game": None, "turn": [], "faded": [], "selected": self.selected,
                 "modes": self._catalog, "players": roster, "roster": roster,
                 "chosen": copy.deepcopy(self.settings.get("chosen") or {}),
                 "mode_options": copy.deepcopy(self.settings.get("mode_options") or {}),
                 "last_mode": dict(self.settings.get("last_mode") or {}),
                 "session": self._session["id"] if self._session else None,
                 "sessions": [{"id": s["id"], "title": s["title"], "subtitle": s.get("subtitle", ""), "kind": s["kind"],
                               "key": s.get("key"), "options": s.get("options"), "names": s["names"],
                               "time": s["time"], "count": len(s["throws"]), "finished": s.get("finished", False),
                               "winner": s.get("winner"), "rev": s.get("rev", 0)}
                              for s in self.sessions if s.get("throws")],
                 "summary": self._web_summary(), "url": self._web_url,
                 "all_rev": sum(s.get("rev", 0) for s in self.sessions),
                 "settings": self._web_settings(), "history_rev": self._history_rev}
        g = self.game
        if g is not None:
            def dart(h):
                edge = board.boundary_distance_mm(h.x, h.y) if h.x is not None and h.source == "auto" else None
                close = edge is not None and edge < CLOSE_CALL_MM
                note = f"was {h.fixed_from}" if h.fixed_from else ("close call?" if close else "")
                return {"label": h.label, "x": h.x, "y": h.y, "close": close, "note": note}
            st = dict(self._state())
            st.update(key=self.mode_key, subtitle=self._options_text(), finished=bool(g.finished),
                      winner=name_of(st.get("winner")), bust=bool(getattr(g, "bust", False)),
                      turn_total=self._turn_total(st), selected=self.selected, pending=len(self.pending),
                      darts=[dart(h) for h in g.turn], faded=[dart(h) for h in (self.prev_turn if not g.turn else [])])
            st["target"] = st.get("target") if not g.finished else None
            state["game"] = st
            state["turn"], state["faded"] = st["darts"], st["faded"]
        self.web.publish(state)                # (WebView handles numpy values; state is not changed after this)

    def _build_cam_lights(self):
        for w in self.cam_lights.winfo_children():
            w.destroy()
        self.cam_light_labels = []
        for s in self.engine.slots:
            lab = ctk.CTkLabel(self.cam_lights, text=f"● {s.name}", font=(FONT, 14), text_color="gray50")
            lab.pack(side="left", padx=6)
            self.cam_light_labels.append(lab)

    # ---- the player cards
    LOOKS = {"normal": (CARD, LINE, CARD), "active": (ACCENT_BG, ACCENT, ACCENT), "winner": ("#29260f", GOLD, GOLD)}

    def _build_scoreboard(self):
        for w in self.score_box.winfo_children():
            w.destroy()
        self._cards = []
        players = self._state().get("players") or []
        many = len(players) > 4
        for p in players:
            card = ctk.CTkFrame(self.score_box, corner_radius=16, border_width=2, border_color=LINE, fg_color=CARD)
            card.pack(fill="x", pady=5, padx=2)
            card.grid_columnconfigure(1, weight=1)
            bar = ctk.CTkFrame(card, width=5, corner_radius=3, fg_color=CARD)
            bar.grid(row=0, column=0, rowspan=3, sticky="ns", padx=(10, 0), pady=14)
            name = ctk.CTkLabel(card, text=p.get("name", ""), font=(FONT, 20 if many else 24, "bold"),
                                text_color=TEXT, anchor="w")
            name.grid(row=0, column=1, sticky="sw", padx=12, pady=(10, 0))
            sub = ctk.CTkLabel(card, text="", font=(FONT, 13), text_color=DIM, anchor="w", justify="left", height=18)
            sub.grid(row=1, column=1, sticky="w", padx=12)
            statbox = ctk.CTkFrame(card, fg_color="transparent")
            statbox.grid(row=2, column=1, sticky="w", padx=8, pady=(2, 10))
            fs = 44 if many else 56
            main = ctk.CTkLabel(card, text="", font=(FONT, fs, "bold"), text_color=TEXT, height=int(fs * 1.7))
            main.grid(row=0, column=2, rowspan=3, padx=(6, 18))
            self._cards.append({"card": card, "bar": bar, "name": name, "sub": sub, "statbox": statbox,
                                "stat_keys": None, "stat_labels": [], "main": main, "main_text": None, "fs": fs,
                                "colors": None, "win": False})
        self.score_rows = self._cards
        self._active_card = None
        self._shown_turn = []
        self._build_cricket_table(self._state().get("cricket"), players)

    CRICKET_SYMBOLS = {0: "·", 1: "/", 2: "✕", 3: "✓"}

    def _build_cricket_table(self, cr, players):
        """Cricket: a big table in the middle of the window (rows = numbers, columns = players)."""
        if getattr(self, "_cricket", None):
            self._cricket["frame"].destroy()
        self._cricket = None
        if not cr:
            self.cricket_box.grid_remove()
            return
        n = len(cr["numbers"])
        num_fs, mark_fs = (44, 50) if n <= 8 else (32, 36) if n <= 12 else (24, 28) if n <= 16 else (19, 23)
        wide = max(150, min(230, 640 // (len(players) + 1)))
        frame = ctk.CTkFrame(self.cricket_box, corner_radius=16, border_width=1, border_color=LINE, fg_color=CARD)
        frame.pack(fill="both", expand=True)
        for col in range(len(players) + 1):
            frame.grid_columnconfigure(col, weight=1, minsize=wide if col else 90)
        heads = []
        for pi, p in enumerate(players):
            lab = ctk.CTkLabel(frame, text=p.get("name", ""), font=(FONT, 20, "bold"), text_color=TEXT)
            lab.grid(row=0, column=pi + 1, sticky="ew", padx=6, pady=(12, 6))
            heads.append(lab)
        nums, cells = [], []
        for r, num in enumerate(cr["numbers"]):
            frame.grid_rowconfigure(r + 1, weight=1)
            nl = ctk.CTkLabel(frame, text=num, font=(FONT, num_fs, "bold"), text_color=TEXT)
            nl.grid(row=r + 1, column=0, sticky="nsew", padx=6, pady=1)
            nums.append(nl)
            row = []
            for pi in range(len(players)):
                cl = ctk.CTkLabel(frame, text="·", font=(FONT, mark_fs, "bold"), text_color=FAINT,
                                  fg_color=CARD_HI, corner_radius=8)
                cl.grid(row=r + 1, column=pi + 1, sticky="nsew", padx=4, pady=2)
                row.append(cl)
            cells.append(row)
        ctk.CTkLabel(frame, text="", height=8).grid(row=n + 1, column=0)
        self._cricket = {"frame": frame, "heads": heads, "nums": nums, "cells": cells}
        self.cricket_box.grid()

    def _refresh_cricket_table(self, st, players):
        t, cr = getattr(self, "_cricket", None), st.get("cricket")
        if not cr:
            if t:
                self._build_cricket_table(None, players)
            return
        if not t or len(t["heads"]) != len(players) or len(t["nums"]) != len(cr["numbers"]):
            self._build_cricket_table(cr, players)
            t = self._cricket
        finished = bool(st.get("finished"))
        for h, p in zip(t["heads"], players):
            on = bool(p.get("active")) and not finished
            self._set(h, text=p.get("name", ""), text_color=ACCENT_HI if on else TEXT)
        for r, (nl, row) in enumerate(zip(t["nums"], t["cells"])):
            marks = [cr["marks"][pi][r] for pi in range(len(row))]
            dead = all(m >= 3 for m in marks)                 # closed by everybody: nobody scores on it any more
            self._set(nl, text_color=FAINT if dead else TEXT)
            for cell, m in zip(row, marks):
                self._set(cell, text=self.CRICKET_SYMBOLS[min(m, 3)],
                          text_color=FAINT if (dead or m == 0) else (ACCENT_HI if m >= 3 else GOLD))

    def _paint_card(self, c, look):
        target = self.LOOKS[look]
        start = c["colors"]
        if start == target:
            return
        c["colors"] = target
        if start is None:
            start = target

        def paint(t):
            fg, bd, bar = (mix(a, b, t) for a, b in zip(start, target))
            c["card"].configure(fg_color=fg, border_color=bd)
            c["bar"].configure(fg_color=bar)
        if start is None:
            paint(1.0)
        else:
            animate(c["card"], "look", paint, steps=6, interval=30)   # ~200 ms colour slide

    def _set_main(self, c, text, winner):
        color = GOLD if winner else TEXT
        if c["main_text"] == text and c["win"] == winner:
            return
        first = c["main_text"] is None
        c["main_text"], c["win"] = text, winner
        if first:
            c["main"].configure(text=text, text_color=color)
            return
        fs = c["fs"]

        def pop(t):                     # a short pop: slightly bigger + green, back to normal
            c["main"].configure(text=text, font=(FONT, int(round(fs * (1.1 - 0.1 * t))), "bold"),
                                text_color=mix(ACCENT_HI, color, t))
        animate(c["main"], "pop", pop, steps=7, interval=40)

    STAT_NAMES = {"avg": "Ø avg", "first9": "First 9", "checkout_pct": "Checkout", "highest_finish": "Best out",
                  "n180": "180s", "n140": "140+", "n100": "100+", "hit_rate": "Hit rate", "success_rate": "Success",
                  "score": "Score", "hits": "Hits", "points": "Points", "attempts": "Attempts",
                  "successes": "Checked out", "best": "Best", "darts": "Darts", "last": "Last"}
    STAT_HIDE = {"remaining", "legs", "sets", "of", "progress", "out", "checkouts"}

    def _pick_stats(self, stats_):
        """The (up to 6) most useful scalar stats of a player, in a fixed order."""
        st = {k: v for k, v in (stats_ or {}).items()
              if k not in self.STAT_HIDE and (isinstance(v, (int, float, str)) or v is None)}
        order = [k for k in self.STAT_NAMES if k in st] + [k for k in st if k not in self.STAT_NAMES]
        out = []
        for k in order[:6]:
            v = st[k]
            if v is None:
                txt = "–"
            elif k.endswith(("pct", "rate")) and isinstance(v, (int, float)):
                txt = f"{v:.0f}%"
            else:
                txt = fmt_value(v)
            out.append((self.STAT_NAMES.get(k, nice_key(k)), txt))
        return out

    def _set_stats(self, c, stats_):
        items = self._pick_stats(stats_)
        keys = [k for k, _ in items]
        if keys != c["stat_keys"]:
            for w in c["statbox"].winfo_children():
                w.destroy()
            c["stat_labels"] = []
            for i, k in enumerate(keys):
                col = ctk.CTkFrame(c["statbox"], fg_color="transparent", width=76, height=36)
                col.grid(row=i // 3, column=i % 3, sticky="w", padx=(4, 6), pady=(0, 2))
                col.pack_propagate(False)
                v = ctk.CTkLabel(col, text="", font=(FONT, 15, "bold"), text_color=TEXT, height=18, anchor="w")
                v.pack(anchor="w")
                ctk.CTkLabel(col, text=k, font=(FONT, 11), text_color=FAINT, height=14, anchor="w").pack(anchor="w")
                c["stat_labels"].append(v)
            c["stat_keys"] = keys
        for lab, (_, txt) in zip(c["stat_labels"], items):
            if lab.cget("text") != txt:
                lab.configure(text=txt)

    def _turn_total(self, st):
        g = self.game
        if not g.turn:
            return ""
        if st.get("turn_points") is not None:
            return f"{st['turn_points']} points"
        if self.mode_key == "x01":
            return f"{0 if getattr(g, 'bust', False) else sum(h.points for h in g.turn)} points"
        return ""

    def _turn_lines(self):
        """One line per turn with the check ids (#014), points and BUST - rebuilt from the mode's events
        (("dart", Hit) / ("next",)); the player of each dart comes from g.throws() (same order)."""
        g = self.game
        try:
            events = list(getattr(g, "events", None) or [])
            throws = list(g.throws())
        except Exception:
            events, throws = [], []
        turns, cur, k = [], [], 0
        for ev in events:
            if ev and ev[0] == "dart":
                cur.append((throws[k].get("player") if k < len(throws) else None, ev[1]))
                k += 1
            elif ev and ev[0] == "next":
                turns.append(cur)
                cur = []
        # X01 keeps every finished visit per player (with "bust") in the same order
        recs = {name_of(p): list(getattr(p, "records", None) or []) for p in getattr(g, "players", [])}
        seen = collections.Counter()
        out = []
        for t in turns:
            name = t[0][0] if t else "–"
            hits = [h for _, h in t]
            r = recs.get(name) or []
            rec = r[seen[name]] if seen[name] < len(r) else {}
            seen[name] += 1
            bust = bool(rec.get("bust")) if isinstance(rec, dict) else False
            pts = 0 if bust else sum(h.points for h in hits)
            out.append(f"{str(name):<12} {'  '.join(fmt_hit(h) for h in hits) or '(no darts)'}"
                       f"  = {'BUST' if bust else pts}")
        c = self._active(self._state())
        bust = bool(getattr(g, "bust", False))
        out.append(f"{'> ' + str(c.get('name')):<12} {'  '.join(fmt_hit(h) for _, h in cur) or '…'}"
                   f"  = {'BUST' if bust else sum(h.points for _, h in cur)}  -> {c.get('main')}"
                   + ("  FINISHED" if g.finished else ""))
        return out

    def refresh(self):
        if self.game is None or not self._cards:
            return
        with self._frozen_state():
            self._refresh()
            self._record_session()           # every change goes into history.db right away (crash-safe)

    def _set(self, w, **kw):
        """configure() only what changed - CTk widgets repaint on every configure. Returns True if
        something was set. (Animations that set colours themselves update the cache via _remember.)"""
        cache = w.__dict__.setdefault("_set_cache", {})
        changed = {k: v for k, v in kw.items() if k not in cache or cache[k] != v}
        if changed:
            w.configure(**changed)
            cache.update(changed)
        return bool(changed)

    @staticmethod
    def _remember(w, **kw):
        w.__dict__.setdefault("_set_cache", {}).update(kw)

    @staticmethod
    def _show_packed(w, on, **pack):
        if on and not w.winfo_manager():
            w.pack(**pack)
        elif not on and w.winfo_manager():
            w.pack_forget()

    def _mark_tiles_dirty(self):
        for t in self.cam_tiles:
            t["dirty"] = True

    def _refresh(self):
        g = self.game
        # the watcher needs this to tell a takeout from a dart that was not detected
        self.engine.set_turn(len(g.turn), g.turn_over)
        st = self._state()
        players = st.get("players") or []
        if len(players) != len(self._cards):
            self._build_scoreboard()
        finished = bool(g.finished)
        winner = name_of(st.get("winner"))
        kind = st.get("kind", self._kind())
        active_i = None
        for i, (p, c) in enumerate(zip(players, self._cards)):
            is_win = finished and winner is not None and p.get("name") in winner.split(" & ")
            active = bool(p.get("active")) and not finished
            if active:
                active_i = i
            self._paint_card(c, "winner" if is_win else ("active" if active else "normal"))
            sub = "" if st.get("cricket") else str(p.get("sub") or "")      # Cricket: the table shows the marks
            if c["sub"].cget("text") != sub:
                c["sub"].configure(text=sub)
            self._set_main(c, fmt_value(p.get("main", "")), is_win)
            self._set_stats(c, p.get("stats"))
        if active_i is not None and active_i != self._active_card and len(self._cards) > 3:
            try:
                self.score_box._parent_canvas.yview_moveto(max(0.0, (active_i - 1) / len(self._cards)))
            except (AttributeError, tk.TclError):
                pass
        self._active_card = active_i
        self._refresh_cricket_table(st, players)
        # the turn card
        bust = bool(getattr(g, "bust", False))
        title = self._cur_name(st)
        rnd = st.get("round")
        if rnd not in (None, "", 0):
            title += f"   ·   Round {rnd}" if isinstance(rnd, int) else f"   ·   {rnd}"
        if bust:
            title += "  –  BUST"
        if finished:
            title = f"🏆  {winner} wins!" if winner and kind == "game" else "Session complete"
        self._set(self.turn_title, text=title)
        labels = [h.label for h in g.turn]
        new_i = len(labels) - 1 if len(labels) == len(self._shown_turn) + 1 and \
            labels[:-1] == self._shown_turn else None
        self._shown_turn = labels
        for i, (b, det) in enumerate(zip(self.dart_boxes, self.dart_details)):
            if i < len(g.turn):
                h = g.turn[i]
                edge = board.boundary_distance_mm(h.x, h.y) if h.x is not None and h.source == "auto" else None
                close = edge is not None and edge < CLOSE_CALL_MM
                unsure = h.source == "auto" and h.ai_ok is False and not h.fixed_from
                color = BLUE_DARK if self.selected == i else (RED_DARK if bust else
                                                              ("#7a5a12" if close or unsure else BOX))
                if i == new_i and self.selected != i:
                    flash = self._flash or "#2f6b3a"
                    self._set(b, text=h.label)
                    self._remember(b, fg_color=color)          # where the fade ends
                    animate(b, "flash", lambda t, b=b, c0=flash, c1=color: b.configure(fg_color=mix(c0, c1, t)),
                            steps=8, interval=40)
                else:
                    if self._set(b, text=h.label, fg_color=color):
                        stop_animation(b, "flash")   # a new colour stops a running fade
                if self.debug:
                    parts = [h.det_id or SOURCE_NAMES.get(h.source, h.source)]
                    if h.cams:
                        parts.append("/".join(lab for _, lab in h.cams))
                    if h.fixed_from:
                        parts.append(f"was {h.fixed_from}")
                    if unsure:
                        parts.append("⚠ AI unsure")
                    if close:
                        parts.append(f"⚠ {edge:.1f} mm to wire")
                else:
                    parts = ([f"was {h.fixed_from}"] if h.fixed_from else []) + (["close call?"] if close else [])
                self._set(det, text=" · ".join(parts), text_color="#ffb74d" if close or unsure else
                          ("#4fc3f7" if h.det_id and self.debug else "gray60"))
            else:
                if self._set(b, text="–", fg_color=BOX_EMPTY):
                    stop_animation(b, "flash")
                self._set(det, text="")
        self._flash = None
        self._set(self.turn_total, text=self._turn_total(st))
        hint = "" if finished else str(st.get("hint") or "")
        self._set(self.checkout_label, text=hint)
        target = None if finished else st.get("target")
        self.big_board.set_target(target)
        self.small_board.set_target(target)
        faded = self.prev_turn if not g.turn else []
        self.big_board.show_darts(g.turn, faded, self.selected)
        self.small_board.show_darts(g.turn, (), self.selected)
        self._set(self.game_title, text=st.get("title") or "")
        self._set(self.game_sub, text=self._options_text())
        self._show_packed(self.rematch_btn, finished, side="right", padx=4)
        self._show_packed(self.summary_btn, finished and kind == "training", side="right", padx=4)
        text = "\n".join(self._turn_lines()) + "\n"
        if text != self._turns_text:                       # the Turns tab only when it changed
            self._turns_text = text
            t = self.turns_text
            t.configure(state="normal")
            t.delete("1.0", "end")
            t.insert("end", text)
            t.configure(state="disabled")
            t.see("end")
        self._mark_tiles_dirty()                           # the darts are drawn in the camera pictures
        self._publish()

    def _overlay(self, cam, cal):
        """Rings and wires of a camera's calibration as image polylines (computed once)."""
        key = id(cal)
        hit = self._overlay_cache.get(cam)
        if hit is None or hit[0] != key:
            lines = [cal.to_image(board.circle_points(r, 240)) for r in RINGS.values()]
            rr = np.linspace(RINGS["outer_bull"], 1.0, 12)
            for a in board.sector_boundary_angles():
                dx, dy = board.direction(a)
                lines.append(cal.to_image(np.column_stack([dx * rr, dy * rr])))
            hit = self._overlay_cache[cam] = (key, lines)
        return hit[1]

    def _display_loop(self):
        try:
            if self.debug and self.game_frame.winfo_ismapped():
                for tile in self.cam_tiles:
                    self._draw_tile(tile)
        except Exception:
            self._loop_error("the camera display")
        finally:
            if not self._stop.is_set():
                self.root.after(60 if len(self.cam_tiles) <= 1 else 90, self._display_loop)

    def _draw_tile(self, tile):
        s = self.slot(tile["cam"])
        lab = tile["label"]
        if not lab.winfo_ismapped():
            return
        # peek(): the frame the processing thread already copied (shared - never drawn on)
        fid, frame = s.peek() if s is not None else (None, None)
        if frame is None or s is None:
            msg = (s.problem if s is not None else "") or "no picture"
            if tile.get("key") != msg:
                lab.configure(image="", text=msg)
                tile["photo"], tile["key"] = None, msg
            return
        lw, lh = max(lab.winfo_width(), 50), max(lab.winfo_height(), 50)
        key = (fid if fid is not None else id(frame), lw, lh)
        if key == tile.get("key") and not tile.get("dirty"):
            return                                   # same picture, same size, nothing new to draw
        tile["key"], tile["dirty"] = key, False
        h, w = frame.shape[:2]
        img, sc = fit_image(frame, lw, lh)           # a new (small) array: drawing on it is safe
        tile["view"] = (sc, (lw - img.shape[1]) // 2, (lh - img.shape[0]) // 2, w, h)
        cal = s.calib
        if cal is not None and tuple(cal.image_size) == (w, h):
            if self.overlay_on:
                for i, pts in enumerate(self._overlay(s.cam, cal)):
                    closed = i < len(RINGS)
                    cv.polylines(img, [np.round(pts * sc * 16).astype(np.int32)], closed,
                                 (0, 220, 255) if closed else (255, 200, 0), 1, cv.LINE_AA, 4)
            if self.game is not None:
                for hit in self.game.turn:
                    if hit.x is not None:
                        px = cal.to_image([[hit.x, hit.y]])[0]
                    elif hit.img is not None and hit.cam == s.cam:
                        px = hit.img
                    else:
                        continue
                    x, y = int(px[0] * sc), int(px[1] * sc)
                    cv.circle(img, (x, y), 9, (0, 0, 255), 2, cv.LINE_AA)
                    for col, th in (((0, 0, 0), 5), ((255, 255, 255), 2)):
                        cv.putText(img, hit.label, (x + 12, y + 8), cv.FONT_HERSHEY_SIMPLEX, 0.8, col, th,
                                   cv.LINE_AA)
        if self.waiting_for_twenty == s.cam:
            for col, th in (((0, 0, 0), 6), ((0, 200, 255), 2)):
                cv.putText(img, "click into the 20", (12, 34), cv.FONT_HERSHEY_SIMPLEX, 1.0, col, th, cv.LINE_AA)
        pil = Image.fromarray(cv.cvtColor(img, cv.COLOR_BGR2RGB))
        ph = tile.get("photo")
        if ph is not None and (ph.width(), ph.height()) == pil.size:
            ph.paste(pil)                            # same size: reuse the Tk image (no new label image)
        else:
            tile["photo"] = ImageTk.PhotoImage(pil)
            lab.configure(image=tile["photo"], text="")

    def _live_loop(self):
        """Camera lights (top bar) and, in debug mode, one line with the live state."""
        try:
            parts, color = [], "gray60"
            for s, lab in zip(self.engine.slots, getattr(self, "cam_light_labels", [])):
                st = s.camera.stats() if s.camera is not None else None
                stalled = st is not None and st["age"] is not None and st["age"] > STALL_SECONDS
                if s.camera is None:
                    c, txt = ("#ffb74d", "connecting…") if s.connecting else ("#ff6b6b", s.error or "not connected")
                elif stalled:
                    c, txt = "#ff6b6b", f"STALLED ({st['age']:.0f} s)"
                elif s.problem:
                    c, txt = "#ffb74d", s.problem
                else:
                    c, txt = ACCENT, (f"{st['fps']:.1f} fps" if st["fps"] < 5 else f"{st['fps']:.0f} fps")
                self._set(lab, text_color=c, text=f"● {s.name}" + (f" – {s.problem}" if s.problem and not stalled
                                                                   and s.camera is not None else ""))
                parts.append(f"{s.name}: {txt}" + (f", {st['reconnects']} reconnects" if st and st["reconnects"]
                                                   else ""))
                if c == "#ff6b6b":
                    color = "#ff6b6b"
                for t in self.cam_tiles:
                    if t["cam"] == s.cam:
                        cal = s.calib
                        self._set(t["info"], text=(cal.summary() if cal is not None else "no calibration")
                                  + (f"   ⚠ {s.problem}" if s.problem else ""),
                                  text_color="#ffb74d" if s.problem or calib_is_weak(cal) else "gray65")
            if self.engine.problem:
                parts.append(f"watcher: {self.engine.problem}")
                if color == "gray60" and self.engine.watch_enabled and not self.engine.busy_calibrating:
                    color = "#ffb74d"
            else:
                parts.append(f"watcher: {self.watcher.state}, motion {self.watcher.motion:.4f}, "
                             f"cameras {'+'.join(str(c + 1) for c in self.watcher.views)}")
            parts.append(f"AI: {self.engine.ai_status.split(':')[0]}")
            if self.records:
                r = next(reversed(self.records.values()))
                parts.append(f"last check {r['id']} {r['kind']} ({r['time']})")
            if self.error_count:
                parts.append(f"{self.error_count} error(s) - see log")
                color = "#ff6b6b"
            self._set(self.error_light, text=f"⚠ {self.error_count} error(s) – F12" if self.error_count else "")
            self._set(self.live, text="  |  ".join(parts), text_color=color)
        except Exception:
            self._loop_error("the live status line")
        finally:
            if not self._stop.is_set():
                self.root.after(400, self._live_loop)



def main():
    ap = argparse.ArgumentParser(description="Automatic dart scorer")
    ap.add_argument("--source", help="camera(s): URL, webcam number or folder with photos; several with commas")
    ap.add_argument("--players", help="comma separated names - skips the menu and starts X01")
    ap.add_argument("--start", type=int, help="start score of that X01 game (301/501/701)")
    args = ap.parse_args()
    root = ctk.CTk()
    app = DartApp(root, args)
    root.mainloop()
    if getattr(app, "_restart_after_close", False) and updater is not None:
        updater.restart()                       # after an update (Settings → Updates → Restart now)


if __name__ == "__main__":
    main()
