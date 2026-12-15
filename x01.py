"""
x01.py - checkout suggestions for X01 (the game rules themselves live in modes.X01Mode).

Self test:  python x01.py
"""
from board import Hit

# ----------------------------------------------------------------------------
# Checkout suggestions
# ----------------------------------------------------------------------------
_SETUP = ([Hit(n, 3, f"T{n}") for n in range(20, 0, -1)] + [Hit(25, 1, "25")]
          + [Hit(n, 1, str(n)) for n in range(20, 0, -1)]
          + [Hit(n, 2, f"D{n}") for n in range(20, 0, -1)] + [Hit(25, 2, "BULL")])
_FINISH = ([Hit(n, 2, f"D{n}") for n in (20, 16, 18, 12, 10, 8, 19, 17, 15, 14, 13, 11, 9, 7, 6, 5, 4, 3, 2, 1)]
           + [Hit(25, 2, "BULL")])
_BY_POINTS = {}
for _h in _SETUP:
    _BY_POINTS.setdefault(_h.points, _h)          # first (= favourite) hit for each score
_checkout_cache = {}


def checkout(remaining, darts_left, double_out=True):
    """Suggested way to finish, e.g. ['T20', 'T20', 'BULL'], or None."""
    key = (remaining, darts_left, double_out)
    if key in _checkout_cache:
        return _checkout_cache[key]
    result = None
    finishers = _FINISH if double_out else _SETUP
    if (double_out and 2 <= remaining <= 170) or (not double_out and 1 <= remaining <= 180):
        # fewest darts first; then the favourite finishing double; then the favourite set-up
        for n in range(1, darts_left + 1):
            for f in finishers:
                rest = remaining - f.points
                if n == 1 and rest == 0:
                    result = [f.label]
                elif n == 2 and rest in _BY_POINTS:
                    result = [_BY_POINTS[rest].label, f.label]
                elif n == 3:
                    for a in _SETUP:
                        b = _BY_POINTS.get(rest - a.points)
                        if b:
                            result = [a.label, b.label, f.label]
                            break
                if result:
                    break
            if result:
                break
    _checkout_cache[key] = result
    return result


# ----------------------------------------------------------------------------
# Self test
# ----------------------------------------------------------------------------
def _selftest():
    assert checkout(170, 3) == ["T20", "T20", "BULL"]
    assert checkout(100, 2) == ["T20", "D20"]
    assert checkout(40, 1) == ["D20"]
    assert checkout(169, 3) is None and checkout(1, 3) is None
    assert checkout(7, 1, double_out=False) == ["7"]
    print("x01 self test OK")


if __name__ == "__main__":
    _selftest()
