"""
stats.py - statistics and heatmaps of a training session (numpy + OpenCV, no matplotlib).

A "throw" is a dict like modes.Mode.throws() returns:
    {"player": "Anna", "x": 0.02, "y": -0.61, "label": "T20", "target": "T20"}
x, y are board coordinates (board.py: r = 1 at the outer edge of the double ring, y down);
darts typed in by hand have x = y = None and only count for hit rate / per_segment.

    session_stats(throws, target=None) -> dict      grouping, offset, hit rate, per segment
    density(throws, size=200, sigma_mm=8)  -> (size, size) float32 0..1
    heatmap_rgba(throws, size=600)         -> (size, size, 4) uint8, transparent where nothing is
    heatmap_png(throws, size=600, with_board=False) -> PNG bytes
    board_rgba(size=600)                   -> a plain dartboard picture (same frame as the heatmap)

All pictures cover the square board area [-EXTENT, EXTENT] x [-EXTENT, EXTENT] (EXTENT = 1.22,
the same as the web view's SVG viewBox "-1.22 -1.22 2.44 2.44"): pixel column j is at
x = -EXTENT + (j + 0.5) * 2 * EXTENT / size, row i at y = -EXTENT + (i + 0.5) * 2 * EXTENT / size.

    python stats.py      self test (writes nothing)
"""
import math

import cv2 as cv
import numpy as np

import board

EXTENT = 1.22
MM = board.BOARD_RADIUS_MM


# ----------------------------------------------------------------------------- fields
def field_center(label):
    """Board coordinates of the middle of a field ("T20", "D16", "7", "25", "BULL"), or None."""
    if not label:
        return None
    t = str(label).strip().upper()
    if t in ("BULL", "25", "DB", "SB", "D25"):
        return 0.0, 0.0
    R = board.RINGS
    if t[0] in "TDS" and t[1:].isdigit():
        mult, n = {"T": 3, "D": 2, "S": 1}[t[0]], int(t[1:])
    elif t.isdigit():
        mult, n = 1, int(t)
    else:
        return None
    if n not in board.SECTORS:
        return None
    r = {3: (R["triple_in"] + R["triple_out"]) / 2, 2: (R["double_in"] + R["double_out"]) / 2,
         1: (R["triple_out"] + R["double_in"]) / 2}[mult]          # single: the big outer single
    dx, dy = board.direction(18.0 * board.SECTORS.index(n))
    return dx * r, dy * r


def is_hit(label, target, segment_counts=True):
    """Does the dart (label) hit the target? A plain number target ("20") counts the whole
    segment (single, double, treble) when segment_counts; "25" counts both bulls."""
    if not target or not label:
        return False
    lab, tgt = str(label).upper(), str(target).upper()
    if lab == tgt:
        return True
    if tgt == "25":
        return lab in ("25", "BULL")
    if segment_counts and tgt.isdigit():
        num = lab[1:] if lab[:1] in "TDS" else lab
        return num == tgt
    return False


# ----------------------------------------------------------------------------- statistics
def _xy(throws):
    pts = [(t["x"], t["y"]) for t in throws if t.get("x") is not None and t.get("y") is not None]
    return np.array(pts, np.float64).reshape(-1, 2)


def session_stats(throws, target=None):
    """
    throws: list of throw dicts. target: one target for all darts (else every throw's own "target").
    Returns (all lengths in mm, x right / y down like the board):
        count, located (darts with a board position), hit_rate (0..1, None: no darts with a target
        rule - e.g. X01), hits (a throw's own "hit" flag from modes.py wins over stats.is_hit),
        centroid (x, y board units) or None,
        offset_mm (dx, dy): mean position relative to the target centre (None without targets)
        offset_text: e.g. "6 mm high, 2 mm left",
        spread_mm: RMS distance of the darts from their mean point (grouping, 1 sigma radius),
        r50_mm / r90_mm: radius that holds 50% / 90% of the darts around the mean point,
        mean_dist_mm: mean distance from the target centre,
        per_segment: {label: count}, per_target: {target: {"hits", "darts", "rate"}}
    """
    throws = list(throws or [])
    out = {"count": len(throws), "located": 0, "hits": 0, "hit_rate": None, "centroid": None,
           "offset_mm": None, "offset_text": "", "spread_mm": None, "r50_mm": None, "r90_mm": None,
           "mean_dist_mm": None, "per_segment": {}, "per_target": {}}
    if not throws:
        return out
    # modes.py stores the mode's own verdict as "hit" (True / False / None = no target rule,
    # e.g. X01); without it (old data, a target given here) stats.is_hit decides
    own = target is None and any("hit" in t for t in throws)
    for t in throws:
        lab = t.get("label") or "?"
        out["per_segment"][lab] = out["per_segment"].get(lab, 0) + 1
        tg = target or t.get("target")
        ok = t.get("hit") if own else (is_hit(lab, tg) if tg else None)
        if ok is None:
            continue
        rec = out["per_target"].setdefault(tg or "?", {"hits": 0, "darts": 0, "rate": 0.0})
        rec["darts"] += 1
        rec["hits"] += bool(ok)
        out["hits"] += bool(ok)
    for rec in out["per_target"].values():
        rec["rate"] = rec["hits"] / rec["darts"] if rec["darts"] else 0.0
    with_target = sum(r["darts"] for r in out["per_target"].values())
    out["hit_rate"] = out["hits"] / with_target if with_target else None

    located = [t for t in throws if t.get("x") is not None and t.get("y") is not None]
    out["located"] = len(located)
    if not located:
        return out
    pts = _xy(located)
    out["centroid"] = tuple(float(v) for v in pts.mean(axis=0))
    # offsets from each dart's own target centre (works for drills with changing targets too)
    offs = []
    for t, p in zip(located, pts):
        c = field_center(target or t.get("target"))
        if c is not None:
            offs.append((p[0] - c[0], p[1] - c[1]))
    if offs:
        o = np.array(offs) * MM
        dx, dy = o.mean(axis=0)
        out["offset_mm"] = (round(float(dx), 1), round(float(dy), 1))
        out["mean_dist_mm"] = round(float(np.hypot(o[:, 0], o[:, 1]).mean()), 1)
        words = []
        if abs(dy) >= 1:
            words.append(f"{abs(dy):.0f} mm {'low' if dy > 0 else 'high'}")
        if abs(dx) >= 1:
            words.append(f"{abs(dx):.0f} mm {'right' if dx > 0 else 'left'}")
        out["offset_text"] = ", ".join(words) or "centred"
        rel = o                                            # grouping around the mean aim point
    else:
        rel = pts * MM
    d = np.hypot(*(rel - rel.mean(axis=0)).T)
    out["spread_mm"] = round(float(math.sqrt((d ** 2).mean())), 1)
    out["r50_mm"] = round(float(np.percentile(d, 50)), 1)
    out["r90_mm"] = round(float(np.percentile(d, 90)), 1)
    return out


def _mult(label):
    """(multiplier, number) of a dart label: T20 -> (3, 20), D16 -> (2, 16), 7 -> (1, 7), BULL -> (2, 25), MISS -> (0, 0)."""
    t = str(label or "").strip().upper()
    if t in ("BULL", "DB", "D25"):
        return 2, 25
    if t in ("25", "SB"):
        return 1, 25
    if t[:1] in "TDS" and t[1:].isdigit():
        return {"T": 3, "D": 2, "S": 1}[t[0]], int(t[1:])
    if t.isdigit():
        return 1, int(t)
    return 0, 0


def extra_stats(throws):
    """More numbers over a list of throws: total points, points per dart, doubles / triples / bulls /
    misses, the most hit fields and the best / worst dart."""
    throws = list(throws or [])
    n = len(throws)
    out = {"points": 0, "per_dart": None, "doubles": 0, "triples": 0, "bulls": 0, "misses": 0, "top_fields": [],
           "best_dart": None}
    if not n:
        return out
    seg = {}
    for t in throws:
        pts = t.get("points") or 0
        m, num = _mult(t.get("label"))
        out["points"] += pts
        out["doubles"] += m == 2 and num != 25
        out["triples"] += m == 3
        out["bulls"] += num == 25
        out["misses"] += m == 0
        lab = t.get("label") or "?"
        seg[lab] = seg.get(lab, 0) + 1
        if out["best_dart"] is None or pts > out["best_dart"][1]:
            out["best_dart"] = [lab, pts]
    out["per_dart"] = round(out["points"] / n, 2)
    out["top_fields"] = sorted(seg.items(), key=lambda kv: -kv[1])[:5]
    return out


TIPS = {                                   # caption (start of it) -> explanation, for the PC window's hover tips
    "darts thrown": "Every dart thrown in the selected games and time span.",
    "hit rate": "Share of darts that hit their target field (a plain number such as 20 counts single, double "
                "and triple). Only counts modes with a target, not plain X01.",
    "spread": "Grouping: the average distance of the darts from their own mean landing point (RMS, 1 sigma). "
              "Smaller means tighter, more consistent throws, whatever the aim.",
    "average offset": "Systematic aim error: how far, and in which direction, the average dart lands from the "
                      "centre of its target. Needs a target.",
    "won–lost": "Finished games against other players that you won / lost. Solo games and training are not counted.",
    "finished": "Games played to the end. The rest were stopped early.",
    "3-dart average": "Average points per 3 darts over all X01 legs (busts count as 0). The most common measure "
                      "of X01 strength.",
    "first 9": "Average of the first 3 visits (9 darts) of each leg - your scoring power before the checkout phase.",
    "best game average": "Highest 3-dart average you reached in a single X01 game (at least 3 visits).",
    "checkouts": "How often you finished a leg when a one-dart finish was on (hits/attempts).",
    "180s": "Visits with the maximum score of 180 (three triple 20s).",
    "highest finish": "Biggest score you ever checked out with.",
    "best leg": "Fewest darts needed to win a leg.",
    "highest visit": "Best score of a single visit of three darts.",
    "points scored": "All points of the selected darts added up (a bust scores 0 in X01).",
    "points per dart": "Average points of one dart. Multiply by 3 for the classic 3-dart average.",
    "triples": "Darts that landed in the triple ring (T1-T20).",
    "doubles": "Darts that landed in a double ring (D1-D20), not counting the bullseye.",
    "bulls": "Darts in the bull: the outer 25 and the bullseye (50).",
    "misses": "Darts that scored nothing: off the board or no field recognised.",
    "best dart": "Highest scoring single dart.",
    "avg distance": "Mean distance of the darts from the centre of their target. Lower is more accurate.",
    "r50": "Radius around your mean landing point that contains half of your darts - your typical grouping.",
    "r90": "Radius around your mean landing point that contains 90% of your darts - shows how bad the wild ones are.",
    "rounds": "A round (visit) is up to 3 darts of one player in a row.",
    "points per round": "Average score of a round of 3 darts (busts count as 0).",
    "best round": "Highest score of a single round.",
    "140+": "Rounds scoring 140 to 179.", "100+": "Rounds scoring 100 to 139 (a 'ton').",
    "60": "Solid rounds scoring 60 to 99.",
    "busts": "Rounds where the player scored too much (or left 1 / no double) and the score did not count.",
}


def tip_for(caption):
    c = str(caption or "").lower()
    for k, v in TIPS.items():
        if c.startswith(k):
            return v
    return ""


def dart_tip(d, target=None):
    """Hover text of one dart: 'T20: triple 20 = 60 points - aimed at 20 - hit'."""
    lab = str(d.get("label") or "")
    m, num = _mult(lab)
    what = {3: f"triple {num}", 2: f"double {num}" if num != 25 else "bullseye (double 25)",
            1: f"single {num}" if num != 25 else "single bull (25)", 0: "missed the board / no score"}[m]
    t = f"{lab or 'miss'}: {what} = {d.get('points') or 0} points"
    if target:
        t += f" - aimed at {target}"
    if d.get("hit") is True:
        t += " - hit"
    elif d.get("hit") is False:
        t += " - missed the target"
    return t


def round_stats(rounds):
    """[(value, caption)] over a list of rounds (build_rounds): rounds, points per round, best round, 180s ..."""
    out = []
    if not rounds:
        return out
    pts = [r["points"] for r in rounds]
    tot = sum(pts)
    out.append((str(len(rounds)), "rounds"))
    if tot:
        out += [(f"{tot / len(rounds):.1f}", "points per round"), (str(max(pts)), "best round"),
                (str(sum(p == 180 for p in pts)), "180s"), (str(sum(140 <= p < 180 for p in pts)), "140+"),
                (str(sum(100 <= p < 140 for p in pts)), "100+"), (str(sum(60 <= p < 100 for p in pts)), "60-99")]
    if any(r.get("remaining") is not None for r in rounds):
        out.append((str(sum(bool(r["bust"]) for r in rounds)), "busts"))
    return out


def build_rounds(throws, visits=None, start=None):
    """The throws of a game grouped to rounds (one visit of one player: up to 3 darts), in the order
    they were thrown: [{"pi", "player", "leg", "n" (round of that player in the leg), "darts":
    [{"label", "points", "hit", "target"}], "points", "bust", "finish", "remaining"}].
    visits (X01) tells busts and finishes; start (X01 start score) gives the score left after the round."""
    rounds, index = [], {}
    for t in throws or []:
        key = (t.get("pi"), t.get("player"), t.get("leg") or 0, t.get("turn"))
        r = index.get(key)
        if r is None:
            r = index[key] = {"pi": t.get("pi"), "player": t.get("player"), "leg": t.get("leg") or 0,
                              "darts": [], "points": 0, "bust": False, "finish": 0, "remaining": None}
            rounds.append(r)
        r["darts"].append({"label": t.get("label"), "points": t.get("points") or 0, "hit": t.get("hit"),
                           "target": t.get("target")})
        r["points"] += t.get("points") or 0
    counter, vmap = {}, {}
    for v in visits or []:
        vmap[(v.get("pi"), v.get("leg") or 0, v.get("n"))] = v
    left = {}
    for r in rounds:
        k = (r["pi"], r["leg"])
        counter[k] = counter.get(k, 0) + 1
        r["n"] = counter[k]
        v = vmap.get((r["pi"], r["leg"], r["n"]))
        if v:
            r["bust"], r["finish"] = bool(v.get("bust")), v.get("finish") or 0
            r["points"] = 0 if r["bust"] else v.get("points", r["points"])
        if start:
            rem = left.get(k, start) - r["points"]
            left[k] = rem
            r["remaining"] = rem
    return rounds


# ----------------------------------------------------------------------------- pictures
def density(throws, size=200, sigma_mm=8.0):
    """Gaussian-smoothed dart density on a size x size grid over [-EXTENT, EXTENT]^2, max = 1.
    float32; all zeros without located darts."""
    grid = np.zeros((size, size), np.float32)
    pts = _xy(throws)
    if len(pts):
        ij = np.floor((pts + EXTENT) / (2 * EXTENT) * size).astype(int)
        ok = (ij >= 0).all(axis=1) & (ij < size).all(axis=1)
        np.add.at(grid, (ij[ok, 1], ij[ok, 0]), 1.0)
        sigma_px = max(0.5, sigma_mm / MM / (2 * EXTENT) * size)
        grid = cv.GaussianBlur(grid, (0, 0), sigma_px, borderType=cv.BORDER_CONSTANT)
        m = float(grid.max())
        if m > 0:
            grid /= m
    return grid


def heatmap_rgba(throws, size=600, sigma_mm=8.0, colormap=cv.COLORMAP_TURBO, alpha=0.85):
    """(size, size, 4) uint8 RGBA: the density in colours, transparent where there are no darts
    (meant to be drawn over a board picture of the same frame, see EXTENT)."""
    d = density(throws, size, sigma_mm)
    col = cv.applyColorMap((d * 255).astype(np.uint8), colormap)          # BGR
    rgba = np.empty((size, size, 4), np.uint8)
    rgba[..., :3] = col[..., ::-1]
    a = np.clip((d - 0.03) / 0.35, 0.0, 1.0) * (255 * alpha)               # soft edge, faint = transparent
    rgba[..., 3] = a.astype(np.uint8)
    return rgba


def _pix(xy, size):
    return (np.asarray(xy, np.float64) + EXTENT) / (2 * EXTENT) * size


def board_rgba(size=600):
    """A plain dartboard (RGBA, transparent outside) in the heatmap frame - for the Tk window or
    a PNG; drawn once per size and cached."""
    if size in _board_cache:
        return _board_cache[size]
    S = 4 if size <= 500 else 2 if size <= 1000 else 1      # draw bigger, then shrink = smooth edges
    big = size * S
    img = np.zeros((big, big, 4), np.uint8)
    R = board.RINGS
    c = big / 2.0
    k = big / (2 * EXTENT)

    def sector_poly(r0, r1, a0, a1):
        angs = np.linspace(a0, a1, 12)
        outer = [board.direction(a) for a in angs]
        inner = [board.direction(a) for a in angs[::-1]]
        pts = [(c + dx * r1 * k, c + dy * r1 * k) for dx, dy in outer] + \
              [(c + dx * r0 * k, c + dy * r0 * k) for dx, dy in inner]
        return np.round(np.array(pts)).astype(np.int32)

    cv.circle(img, (int(c), int(c)), int(1.19 * k), (14, 14, 14, 255), -1, cv.LINE_AA)
    for i in range(20):
        a0, a1 = 18 * i - 9, 18 * i + 9
        single = (236, 223, 194, 255) if i % 2 else (27, 27, 27, 255)      # RGB(A)
        ring = (29, 138, 67, 255) if i % 2 else (208, 52, 44, 255)
        for r0, r1, colr in ((R["double_in"], R["double_out"], ring), (R["triple_out"], R["double_in"], single),
                             (R["triple_in"], R["triple_out"], ring), (R["outer_bull"], R["triple_in"], single)):
            cv.fillPoly(img, [sector_poly(r0, r1, a0, a1)], colr, cv.LINE_AA)
    cv.circle(img, (int(c), int(c)), int(R["outer_bull"] * k), (29, 138, 67, 255), -1, cv.LINE_AA)
    cv.circle(img, (int(c), int(c)), int(R["bull"] * k), (208, 52, 44, 255), -1, cv.LINE_AA)
    for i, n in enumerate(board.SECTORS):
        dx, dy = board.direction(18 * i)
        txt = str(n)
        scale = big / 900.0
        (tw, th), _ = cv.getTextSize(txt, cv.FONT_HERSHEY_SIMPLEX, scale, max(1, int(scale * 2.2)))
        org = (int(c + dx * 1.095 * k - tw / 2), int(c + dy * 1.095 * k + th / 2))
        cv.putText(img, txt, org, cv.FONT_HERSHEY_SIMPLEX, scale, (255, 255, 255, 255),
                   max(1, int(scale * 2.2)), cv.LINE_AA)
    out = cv.resize(img, (size, size), interpolation=cv.INTER_AREA)
    while len(_board_cache) >= 3:                           # bounded: a few sizes only
        _board_cache.pop(next(iter(_board_cache)))
    _board_cache[size] = out
    return out


_board_cache = {}


def _over(dst, src):
    """Alpha-composite src over dst (both RGBA uint8)."""
    a = src[..., 3:4].astype(np.float32) / 255.0
    out = dst.astype(np.float32)
    out[..., :3] = src[..., :3] * a + out[..., :3] * (1 - a)
    out[..., 3:4] = 255 * a + out[..., 3:4] * (1 - a)
    return out.astype(np.uint8)


def heatmap_png(throws, size=600, with_board=False, sigma_mm=8.0, marks=True):
    """PNG bytes of the heatmap (transparent background), optionally over a board picture.
    marks: also a small dot for every dart."""
    img = heatmap_rgba(throws, size, sigma_mm)
    if marks:
        for x, y in _xy(throws):
            px, py = _pix((x, y), size)
            cv.circle(img, (int(px), int(py)), max(2, size // 200), (255, 255, 255, 230), -1, cv.LINE_AA)
    if with_board:
        img = _over(board_rgba(size).copy(), img)
    ok, buf = cv.imencode(".png", cv.cvtColor(img, cv.COLOR_RGBA2BGRA))
    if not ok:
        raise RuntimeError("PNG encoding failed")
    return buf.tobytes()


# ----------------------------------------------------------------------------- self test
def _selftest():
    rng = np.random.default_rng(0)
    tx, ty = field_center("T20")
    assert abs(tx) < 1e-9 and ty < -0.6, (tx, ty)
    assert field_center("BULL") == (0.0, 0.0) and field_center("MISS") is None
    x6, y6 = field_center("D6")
    assert x6 > 0.9 and abs(y6) < 1e-6                     # 6 is at 3 o'clock
    # 100 darts aimed at T20, grouped 10 mm (1 sigma per axis), 5 mm high
    throws = []
    for _ in range(100):
        x = tx + rng.normal(0, 10 / MM)
        y = ty - 5 / MM + rng.normal(0, 10 / MM)
        h = board.score(x, y)
        throws.append({"player": "A", "x": x, "y": y, "label": h.label, "target": "T20"})
    throws.append({"player": "A", "x": None, "y": None, "label": "MISS", "target": "T20"})
    s = session_stats(throws)
    assert s["count"] == 101 and s["located"] == 100
    assert 10 < s["spread_mm"] < 18, s["spread_mm"]            # sqrt(2) * 10 mm expected
    assert -8 < s["offset_mm"][1] < -2 and abs(s["offset_mm"][0]) < 3, s["offset_mm"]
    assert "high" in s["offset_text"]
    assert 0 < s["hit_rate"] < 0.6 and s["per_segment"].get("T20", 0) == s["hits"]
    assert session_stats([])["count"] == 0
    d = density(throws, 200)
    assert d.shape == (200, 200) and d.dtype == np.float32 and abs(float(d.max()) - 1) < 1e-5
    iy, ix = np.unravel_index(np.argmax(d), d.shape)
    cx = -EXTENT + (ix + 0.5) * 2 * EXTENT / 200
    cy = -EXTENT + (iy + 0.5) * 2 * EXTENT / 200
    assert math.hypot(cx - tx, cy - ty) < 0.08, (cx, cy)
    assert density([], 50).max() == 0
    rgba = heatmap_rgba(throws, 300)
    assert rgba.shape == (300, 300, 4) and rgba[0, 0, 3] == 0 and rgba[..., 3].max() > 150
    png = heatmap_png(throws, 300, with_board=True)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    back = cv.imdecode(np.frombuffer(png, np.uint8), cv.IMREAD_UNCHANGED)
    assert back.shape == (300, 300, 4)
    assert heatmap_png([], 100)[:4] == b"\x89PNG"
    # doubles drill: offsets relative to every dart's own target
    th = [{"x": field_center(t)[0], "y": field_center(t)[1] + 0.02, "label": t, "target": t}
          for t in ("D1", "D2", "D3", "D20")]
    s = session_stats(th)
    assert s["hit_rate"] == 1.0 and abs(s["offset_mm"][1] - 3.4) < 0.1 and s["spread_mm"] < 0.1
    assert is_hit("T20", "20") and is_hit("BULL", "25") and not is_hit("T20", "D20")
    print("stats self test OK")


if __name__ == "__main__":
    _selftest()
