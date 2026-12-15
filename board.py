"""
board.py - dartboard geometry and scoring.

Board coordinates used everywhere in this project:
    unit   = outer edge of the double ring (170 mm)  ->  r = 1.0
    origin = centre of the bull
    x      = right, y = down (like an image), 20 at the top (negative y)
"""
import math

import numpy as np

BOARD_RADIUS_MM = 170.0

# Nominal edges of the scoring areas of a standard (WDF/PDC) board in mm
RING_MM = {
    "bull": 6.35,
    "outer_bull": 15.9,
    "triple_in": 99.0,
    "triple_out": 107.0,
    "double_in": 162.0,
    "double_out": 170.0,
}
RINGS = {k: v / BOARD_RADIUS_MM for k, v in RING_MM.items()}

# Clockwise starting at the top
SECTORS = [20, 1, 18, 4, 13, 6, 10, 15, 2, 17, 3, 19, 7, 16, 8, 11, 14, 9, 12, 5]


class Hit:
    """One scored dart."""

    def __init__(self, base, multiplier, label, x=None, y=None):
        self.base = base              # 0..20, 25 for the bull
        self.multiplier = multiplier  # 0 (miss), 1, 2, 3
        self.label = label            # "T20", "D16", "BULL", "25", "MISS", ...
        self.x, self.y = x, y         # board coordinates (None if typed in by hand)
        # where this dart came from (for debugging / the game history)
        self.img = None               # (x, y) camera pixel of the tip, if known
        self.cam = None               # the camera (0, 1, ..) that pixel belongs to
        self.cams = None              # what every camera saw: [(cam, label), ...] (several cameras)
        self.source = ""              # "auto", "typed", "board", "camera", "miss"
        self.det_id = None            # id of the camera detection ("#014") that found it
        self.fixed_from = None        # label before a manual correction
        self.ai_ok = None             # True: the tip AI confirmed the tip, False: it did not, None: no AI

    @property
    def points(self):
        return self.base * self.multiplier

    @property
    def is_double(self):
        return self.multiplier == 2

    def __repr__(self):
        return f"Hit({self.label}={self.points})"


def angle_of(x, y):
    """Angle in degrees, clockwise from the top (20), range [0, 360)."""
    return math.degrees(math.atan2(x, -y)) % 360.0


def sector_at(x, y):
    return SECTORS[int(((angle_of(x, y) + 9.0) % 360.0) // 18.0)]


def score(x, y):
    """Score a point given in board coordinates."""
    r = math.hypot(x, y)
    if r <= RINGS["bull"]:
        return Hit(25, 2, "BULL", x, y)
    if r <= RINGS["outer_bull"]:
        return Hit(25, 1, "25", x, y)
    if r > RINGS["double_out"]:
        return Hit(0, 0, "MISS", x, y)
    s = sector_at(x, y)
    if RINGS["triple_in"] <= r <= RINGS["triple_out"]:
        return Hit(s, 3, f"T{s}", x, y)
    if RINGS["double_in"] <= r:
        return Hit(s, 2, f"D{s}", x, y)
    return Hit(s, 1, str(s), x, y)


def boundary_distance_mm(x, y):
    """Distance (mm) from a board point to the nearest wire (ring or sector wire).
    Small values mean the score is a close call that a 1-2 mm error could change."""
    r = math.hypot(x, y)
    d = min(abs(r - R) for R in RINGS.values())
    if RINGS["outer_bull"] < r <= RINGS["double_out"]:
        off = (angle_of(x, y) - 9.0) % 18.0               # wires sit at 9 + 18k degrees
        d = min(d, math.radians(min(off, 18.0 - off)) * r)
    return d * BOARD_RADIUS_MM


def hit_from_label(label):
    """Build a Hit from typed text: 'T20', 'D16', '5', 'BULL', '25', 'MISS'/'0'."""
    t = label.strip().upper()
    if t in ("MISS", "M", "0", ""):
        return Hit(0, 0, "MISS")
    if t in ("BULL", "50", "DB", "D25"):
        return Hit(25, 2, "BULL")
    if t in ("25", "SB", "OB"):
        return Hit(25, 1, "25")
    mult = 1
    if t[0] in "TDS":
        mult = {"T": 3, "D": 2, "S": 1}[t[0]]
        t = t[1:]
    n = int(t)
    if not 1 <= n <= 20:
        raise ValueError(f"no such field: {label}")
    return Hit(n, mult, ("T" if mult == 3 else "D" if mult == 2 else "") + str(n))


def circle_points(r, n=360):
    t = np.linspace(0, 2 * np.pi, n, endpoint=False)
    return np.column_stack([r * np.cos(t), r * np.sin(t)])


def sector_boundary_angles():
    """Angles (deg, clockwise from top) of the 20 wires between the sectors."""
    return [(-9.0 + 18.0 * k) % 360.0 for k in range(20)]


def direction(angle_deg):
    """Unit vector in board coordinates for an angle clockwise from the top."""
    a = math.radians(angle_deg)
    return math.sin(a), -math.cos(a)
