"""
tuning.py - all tuning numbers of the detection in one place: tuning.json

tuning.json only holds what you CHANGE; everything else keeps the default from the code:

    {
      "detector": {"min_threshold": 18},
      "watcher":  {"settle": 1.0},
      "tip_ai":   {"min_conf": 0.4}
    }

    python DartCamHannes/tuning.py           lists every setting with its default (and your value)

Speed of the watcher (29.11.: faster defaults - settle 0.5 s + 3 still frames per camera,
takeout_settle 0.8 s, an empty-looking board is a takeout at once). The old, slower timing:
    "watcher": {"settle": 0.8, "settle_frames": 0, "takeout_settle": 1.5, "takeout_fast": false}

Test a change before you play with it:
    python DartCamHannes/evaluate.py --round DartCamHannes/throwlog/reports/<folder> --noise 3
The game and evaluate.py both read tuning.json.
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
TUNING_FILE = os.path.join(HERE, "tuning.json")
TEMPLATE = {
    "_help": "Only put here the settings you want to change. 'python tuning.py' lists them all with "
             "their defaults. Test a change first: python evaluate.py --round throwlog/reports/<folder> --noise 3",
    "detector": {},
    "watcher": {},
    "tip_ai": {},
}
# live state of the objects, not settings
RUNTIME = {"motion", "turn_complete", "turn_darts", "state", "TUNED_BOARD_RADIUS"}


def _classes():
    from dart_ai import TipAI
    from detection import DartDetector
    from watcher import ThrowWatcher
    return {"detector": DartDetector, "watcher": ThrowWatcher, "tip_ai": TipAI}


def settings_of(obj_or_cls):
    """Every public number / switch of an object (or class): name -> value."""
    names = set(n for n in dir(obj_or_cls) if not n.startswith("_") and n not in RUNTIME)
    out = {}
    for n in sorted(names):
        try:
            v = getattr(obj_or_cls, n)
        except Exception:
            continue
        if isinstance(v, bool) or (isinstance(v, (int, float)) and not callable(v)):
            out[n] = v
        elif isinstance(v, tuple) and all(isinstance(x, (int, float)) for x in v):
            out[n] = v
    return out


def load(path=TUNING_FILE):
    """The overrides from tuning.json ({} sections if there is no file). Creates the file
    with the empty template the first time, so it is easy to find."""
    if not os.path.exists(path):
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(TEMPLATE, f, indent=2)
        except OSError:
            pass
        return {k: {} for k in ("detector", "watcher", "tip_ai")}
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return {k: dict(data.get(k) or {}) for k in ("detector", "watcher", "tip_ai")}


def apply(obj, overrides):
    """Set the overrides on obj. Returns (changes, problems) as lists of text lines."""
    known = settings_of(obj)
    changes, problems = [], []
    for k, v in overrides.items():
        if k not in known:
            problems.append(f"unknown setting '{k}' (ignored) - see 'python tuning.py'")
            continue
        old = known[k]
        if isinstance(old, bool) != isinstance(v, bool) or \
                (isinstance(old, (int, float)) and not isinstance(v, (int, float))):
            problems.append(f"'{k}' must be like {old!r}, not {v!r} (ignored)")
            continue
        if isinstance(old, tuple):
            v = tuple(v)
        setattr(obj, k, v)
        if v != old:
            changes.append(f"{k}: {old!r} -> {v!r}")
    return changes, problems


def main():
    over = load()
    from detection import DartDetector
    examples = {"detector": DartDetector(), "watcher": None, "tip_ai": None}
    for sec, cls in _classes().items():
        print(f"[{sec}]  ({cls.__name__})")
        if sec == "watcher":
            obj = cls(examples["detector"])
        elif sec == "tip_ai":
            obj = cls                                   # settings are class values
        else:
            obj = examples[sec]
        for k, v in settings_of(obj).items():
            mine = over[sec].get(k)
            print(f"    {k:22s} {v!r:<14}" + (f"  -> tuning.json: {mine!r}" if mine is not None else ""))
        print()


if __name__ == "__main__":
    main()
