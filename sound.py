"""
sound.py - the caller (a commentator voice: scores 0-180, "you require", "game shot", ...) and
small sound effects. Playback with pygame-ce (pip install pygame-ce); without it the game simply
stays silent.

Voice packs are folders in sounds/ (make them with voicepack.py or the Sound screen, or record
your own): one file per clip, any of .wav / .mp3 / .ogg

    0 ... 180             the scores ("0" is said as "No score")
    bust, game_shot, and_the_leg, and_the_set, and_the_match, you_require, game_on, to_throw_first,
    single, double, treble, bull, bullseye, miss, well_done, checkout, shanghai
    names/<name>.mp3      player names (made when a player plays for the first time)
    pack.json             {"engine", "voice", "lang", ...} - how the pack was made (for new names)

Replace any file by your own recording and that clip is yours. Effects (dart, hit, miss, bust,
fanfare) are made in code; a file sounds/effects/<name>.wav|mp3|ogg replaces one.

    snd = Sound(settings_dict)             # settings: DEFAULTS + what the Sound screen saved
    snd.say(["140"]); snd.effect("hit")
    phrase_turn(settings, 140, bust=False) -> ["140"]        (what the caller says - no sound needed)

    python sound.py           self test (no sound is played)
    python sound.py --play    plays a short demo with the selected pack
"""
import json
import os
import re
import threading

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
SOUND_DIR = os.path.join(HERE, "sounds")
EFFECT_DIR = os.path.join(SOUND_DIR, "effects")
AUDIO_EXT = (".wav", ".mp3", ".ogg", ".flac")
RATE = 44100

DEFAULTS = {
    "enabled": True,          # master switch (also the 🔊 button in the game)
    "volume": 85,             # caller 0..100
    "pack": "Ryan",           # folder in sounds/ (missing: the first one there is)
    "call_scores": True,      # the score of every visit (X01)
    "numbers": "0-180",       # which scores are called (see parse_numbers)
    "call_bust": True,
    "call_require": True,     # "Anna, you require 40"
    "require_max": 170,       # ... only when the rest is at most this
    "call_names": True,       # player names in "you require" / "game shot" / "game on"
    "call_game_shot": True,   # "Game shot and the leg / set / match"
    "call_game_on": True,     # "Anna to throw first. Game on!" at the start
    "call_darts": "training", # every single dart ("Treble twenty"): "off" | "training" | "always"
    "call_target": True,      # training: the new target ("Double sixteen")
    "effects": True,          # small sounds: dart detected, hit / miss, bust, fanfare
    "effects_volume": 45,
    "dart_click": True,       # the "dart detected" click (part of the effects)
    "fanfare_180": True,      # a fanfare after 180 and game shot
    "interrupt": True,        # a new call stops the one that is still running
    "gap_ms": 90,             # pause between the words of a call
}

DART_MODES = ("off", "training", "always")
RANGES = {"volume": (0, 100), "effects_volume": (0, 100), "gap_ms": (0, 1000), "require_max": (2, 170)}


def clean_settings(given):
    """Only the known keys, with the right types and ranges (settings from the web page).
    Raises ValueError for something that is not a dict / a bad value."""
    if not isinstance(given, dict):
        raise ValueError("sound settings must be an object")
    out = {}
    for k, v in given.items():
        if k not in DEFAULTS:
            raise ValueError(f"unknown sound setting {k!r}")
        d = DEFAULTS[k]
        if isinstance(d, bool):
            out[k] = v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")
        elif isinstance(d, int):
            lo, hi = RANGES.get(k, (0, 100))
            out[k] = max(lo, min(hi, int(float(v))))
        elif k == "numbers":
            out[k] = format_numbers(parse_numbers(v))
        elif k == "call_darts":
            if v not in DART_MODES:
                raise ValueError(f"call_darts must be one of {DART_MODES}")
            out[k] = v
        elif k == "pack":
            v = str(v)
            if v not in [p["name"] for p in packs()]:
                raise ValueError(f"no voice pack {v!r}")
            out[k] = v
    return out


CLIP_RE = re.compile(r"^(name:[^/\\]{1,24}|[a-z_]{1,20}|\d{1,3})$")


def clean_parts(parts):
    """A list of clip keys / pauses for a test call from the web page."""
    if not isinstance(parts, list) or not 0 < len(parts) <= 12:
        raise ValueError("parts must be a list of 1..12 clips")
    out = []
    for p in parts:
        if isinstance(p, int) and not isinstance(p, bool) and 0 <= p <= 2000:
            out.append(p)
        elif isinstance(p, str) and CLIP_RE.match(p):
            out.append(p)
        else:
            raise ValueError(f"bad clip {p!r}")
    return out


# ----------------------------------------------------------------------------- numbers to call
def parse_numbers(text):
    """'0, 26, 60-180' -> {0, 26, 60, ..., 180}. Unknown bits are ignored; only 0..180."""
    out = set()
    for part in re.split(r"[,;\s]+", str(text or "").strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", part)
        if m:
            a, b = sorted((int(m.group(1)), int(m.group(2))))
            out.update(range(max(0, a), min(180, b) + 1))
        elif part.isdigit() and int(part) <= 180:
            out.add(int(part))
    return out


def format_numbers(nums):
    """{0, 26, 60, ..., 180} -> '0, 26, 60-180' (ranges of 3 or more get a dash)."""
    nums = sorted(n for n in set(nums) if 0 <= n <= 180)
    parts, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        if j - i >= 2:
            parts.append(f"{nums[i]}-{nums[j]}")
        else:
            parts.extend(str(n) for n in nums[i:j + 1])
        i = j + 1
    return ", ".join(parts)


NUMBER_PRESETS = {
    "All": "0-180",
    "Only 100+": "100-180",
    "60+ and no score": "0, 60-180",
    "Only 180": "180",
    "Tons + 26": "26, 100-180",
    "None": "",
}


# ----------------------------------------------------------------------------- what is said (no sound here)
def _on(settings, key):
    return bool(settings.get(key, DEFAULTS[key]))


def name_key(name):
    return "name:" + str(name).strip()


def phrase_turn(settings, points, bust=False):
    """The score of a visit: ['140'] / ['bust'] / [] (not wanted)."""
    if bust:
        return ["bust"] if _on(settings, "call_bust") else []
    if not _on(settings, "call_scores"):
        return []
    if int(points) not in parse_numbers(settings.get("numbers", DEFAULTS["numbers"])):
        return []
    return [str(int(points))]


def phrase_require(settings, name, remaining, finishable=True):
    if not _on(settings, "call_require") or not finishable:
        return []
    if not 2 <= int(remaining) <= int(settings.get("require_max", DEFAULTS["require_max"])):
        return []
    who = [name_key(name)] if name and _on(settings, "call_names") else []
    return who + ["you_require", str(int(remaining))]


def phrase_game_shot(settings, what, name=None):
    """what: 'leg' | 'set' | 'match'."""
    if not _on(settings, "call_game_shot"):
        return []
    out = ["game_shot", {"leg": "and_the_leg", "set": "and_the_set"}.get(what, "and_the_match")]
    if name and _on(settings, "call_names"):
        out.append(name_key(name))
    return out


def phrase_game_on(settings, first=None):
    if not _on(settings, "call_game_on"):
        return []
    who = [name_key(first), "to_throw_first"] if first and _on(settings, "call_names") else []
    return who + ["game_on"]


def phrase_field(label):
    """A field as words: 'T20' -> ['treble', '20'], 'D16' -> ['double', '16'], 'BULL' -> ['bullseye'],
    '25' -> ['bull'], 'MISS' -> ['miss'], '7' -> ['7']."""
    t = str(label or "").strip().upper()
    if t in ("BULL", "DB", "D25", "50"):
        return ["bullseye"]
    if t in ("25", "SB"):
        return ["bull"]
    if t in ("MISS", "0", ""):
        return ["miss"]
    if t[0] in "TDS" and t[1:].isdigit():
        return [{"T": "treble", "D": "double", "S": "single"}[t[0]], t[1:]]
    if t.isdigit():
        return [t]
    return []


def phrase_dart(settings, label, kind):
    mode = settings.get("call_darts", DEFAULTS["call_darts"])
    if mode == "always" or (mode == "training" and kind == "training"):
        return phrase_field(label)
    return []


# ----------------------------------------------------------------------------- packs
def packs():
    """The voice packs: [{"name", "path", "lang", "voice", "engine", "clips"}], sorted by name."""
    out = []
    if not os.path.isdir(SOUND_DIR):
        return out
    for d in sorted(os.listdir(SOUND_DIR), key=str.lower):
        p = os.path.join(SOUND_DIR, d)
        if d == "effects" or not os.path.isdir(p):
            continue
        clips = [f for f in os.listdir(p) if f.lower().endswith(AUDIO_EXT)]
        if not clips:
            continue
        meta = pack_meta(p)
        out.append({"name": d, "path": p, "lang": meta.get("lang", "en"), "voice": meta.get("voice", ""),
                    "engine": meta.get("engine", ""), "clips": len(clips)})
    return out


def pack_meta(path):
    try:
        with open(os.path.join(path, "pack.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def safe_file_name(name):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name).strip())
    return s.strip(". ") or "_"


def _clip_files(path):
    """{clip key: file} of a pack folder (names/ -> 'name:<name>')."""
    out = {}
    for sub, prefix in (("", ""), ("names", "name:")):
        d = os.path.join(path, sub) if sub else path
        if not os.path.isdir(d):
            continue
        for f in os.listdir(d):
            stem, ext = os.path.splitext(f)
            if ext.lower() in AUDIO_EXT:
                key = prefix + stem
                if key not in out or ext.lower() == ".wav":       # a .wav beats an .mp3 of the same name
                    out[key] = os.path.join(d, f)
    return out


# ----------------------------------------------------------------------------- effects (made in code)
def _env(n, attack=0.005, release=0.08):
    t = np.arange(n) / RATE
    a = np.clip(t / max(attack, 1e-4), 0, 1)
    r = np.clip((n / RATE - t) / max(release, 1e-4), 0, 1)
    return a * r


def _tone(freq, sec, decay=8.0, harm=(1.0, 0.35, 0.12)):
    n = int(RATE * sec)
    t = np.arange(n) / RATE
    w = sum(a * np.sin(2 * np.pi * freq * (k + 1) * t) for k, a in enumerate(harm))
    return w * np.exp(-decay * t) * _env(n, 0.004, 0.03)


def synth(name):
    """Mono float32 -1..1 of an effect."""
    rng = np.random.default_rng(7)
    if name == "dart":                     # a short "tock": low thump + a little noise
        n = int(RATE * 0.09)
        t = np.arange(n) / RATE
        thump = np.sin(2 * np.pi * (180 - 600 * t) * t) * np.exp(-45 * t)
        noise = rng.normal(0, 1, n) * np.exp(-120 * t) * 0.35
        w = thump + noise
    elif name == "hit":                    # two bright notes
        w = np.concatenate([_tone(988, 0.09, 18), _tone(1319, 0.22, 10)])
    elif name == "miss":
        w = _tone(220, 0.22, 14, (1.0, 0.2))
    elif name == "bust":                   # falling buzz
        n = int(RATE * 0.45)
        t = np.arange(n) / RATE
        f = 320 - 220 * t / t[-1]
        ph = 2 * np.pi * np.cumsum(f) / RATE
        w = (np.sign(np.sin(ph)) * 0.35 + np.sin(ph) * 0.5) * _env(n, 0.01, 0.12)
    elif name == "fanfare":                # C E G C'
        notes = [(523, 0.12), (659, 0.12), (784, 0.12), (1047, 0.45)]
        w = np.concatenate([_tone(f, s, 4 if s > 0.2 else 10, (1.0, 0.5, 0.25, 0.1)) for f, s in notes])
    elif name == "turn":                   # soft "next player" blip
        w = _tone(660, 0.12, 20, (1.0, 0.1))
    else:
        return np.zeros(1, np.float32)
    w = w / max(1e-6, float(np.abs(w).max())) * 0.9
    return w.astype(np.float32)


EFFECTS = ("dart", "hit", "miss", "bust", "fanfare", "turn")


# ----------------------------------------------------------------------------- playback
class Sound:
    """The sound of the game. All methods are cheap and never raise (no pygame = silent)."""

    def __init__(self, settings=None, log=None):
        self.settings = dict(DEFAULTS, **(settings or {}))
        self.log = log or (lambda msg, level="info": None)
        self.ok, self.error = False, None
        self.lock = threading.RLock()
        self.clips = {}                    # key -> int16 array (n, channels), silence trimmed
        self.files = {}                    # key -> file (loaded on first use)
        self.pack_path = None
        self.fx = {}
        self.channels = 2
        self._loader = None
        try:
            os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
            import pygame
            pygame.mixer.pre_init(RATE, -16, 2, 512)
            pygame.mixer.init()
            pygame.mixer.set_num_channels(8)
            self.pg = pygame
            freq, _, self.channels = pygame.mixer.get_init()
            self.rate = freq
            self.voice = pygame.mixer.Channel(0)
            self.fxch = [pygame.mixer.Channel(i) for i in (1, 2, 3)]
            self.ok = True
        except Exception as e:             # no pygame / no audio device
            self.error = f"no sound: {e.__class__.__name__}: {e}"
            self.pg = None
        if self.ok:
            self.load_pack(self.settings.get("pack"))

    # ---------------------------------------------------------------- settings / pack
    def configure(self, settings):
        old = self.settings.get("pack")
        self.settings = dict(DEFAULTS, **(settings or {}))
        if not self.ok:
            return
        if self.settings.get("pack") != old or self.pack_path is None:
            self.load_pack(self.settings.get("pack"))
        self._apply_volume()

    def _apply_volume(self):
        if not self.ok:
            return
        self.voice.set_volume(max(0, min(100, int(self.settings["volume"]))) / 100.0)
        for c in self.fxch:
            c.set_volume(max(0, min(100, int(self.settings["effects_volume"]))) / 100.0)

    @property
    def pack_name(self):
        return os.path.basename(self.pack_path) if self.pack_path else ""

    def load_pack(self, name=None):
        """Use the pack sounds/<name> (or the first pack). The files are decoded in the background."""
        all_packs = packs()
        p = next((x for x in all_packs if x["name"] == name), None) or (all_packs[0] if all_packs else None)
        with self.lock:
            self.clips = {}
            self.files = _clip_files(p["path"]) if p else {}
            self.pack_path = p["path"] if p else None
        self._apply_volume()
        if p is None:
            return
        keys = list(self.files)

        def work(path=p["path"]):
            for k in keys:
                if self.pack_path != path:              # another pack was chosen meanwhile
                    return
                self._clip(k)
        self._loader = threading.Thread(target=work, name="sound-pack", daemon=True)
        self._loader.start()

    def reload_names(self):
        """New name files (voicepack made them): pick them up."""
        if self.pack_path:
            with self.lock:
                for k, f in _clip_files(self.pack_path).items():
                    if k not in self.files:
                        self.files[k] = f

    def has(self, key):
        return key in self.files

    def _clip(self, key):
        with self.lock:
            if key in self.clips:
                return self.clips[key]
            f = self.files.get(key)
        if f is None or not self.ok:
            return None
        try:
            arr = self.pg.sndarray.array(self.pg.mixer.Sound(f))
            arr = _trim(arr)
        except Exception as e:
            self.log(f"sound file {f} could not be read: {e}", "warn")
            arr = None
        with self.lock:
            self.clips[key] = arr
        return arr

    def _effect_array(self, name):
        if name in self.fx:
            return self.fx[name]
        arr = None
        for ext in AUDIO_EXT:
            f = os.path.join(EFFECT_DIR, name + ext)
            if os.path.exists(f):
                try:
                    arr = self.pg.sndarray.array(self.pg.mixer.Sound(f))
                except Exception:
                    arr = None
                break
        if arr is None:
            mono = synth(name)
            if self.rate != RATE:
                idx = np.linspace(0, len(mono) - 1, int(len(mono) * self.rate / RATE))
                mono = np.interp(idx, np.arange(len(mono)), mono).astype(np.float32)
            arr = (mono * 32767).astype(np.int16)
            arr = np.repeat(arr[:, None], self.channels, axis=1) if self.channels > 1 else arr
        self.fx[name] = arr
        return arr

    # ---------------------------------------------------------------- playing
    def say(self, parts, force=False):
        """Say clips one after the other (missing clips are skipped). parts: clip keys
        ("140", "you_require", "name:Anna") or ints (a pause in ms)."""
        if not self.ok or not parts or not (force or self.settings.get("enabled")):
            return False
        gap = np.zeros((int(self.rate * int(self.settings.get("gap_ms", 90)) / 1000),) +
                       ((self.channels,) if self.channels > 1 else ()), np.int16)
        pieces = []
        for p in parts:
            if isinstance(p, int):
                pieces.append(np.zeros((int(self.rate * p / 1000),) + gap.shape[1:], np.int16))
                continue
            a = self._clip(p)
            if a is None or not len(a):
                continue
            if pieces:
                pieces.append(gap)
            pieces.append(a)
        if not pieces:
            return False
        snd = self.pg.sndarray.make_sound(np.ascontiguousarray(np.concatenate(pieces)))
        if self.settings.get("interrupt", True) or not self.voice.get_busy():
            self.voice.play(snd)
        else:
            self.voice.queue(snd)
        return True

    def effect(self, name, force=False):
        if not self.ok or not (force or (self.settings.get("enabled") and self.settings.get("effects"))):
            return False
        try:
            snd = self.pg.sndarray.make_sound(np.ascontiguousarray(self._effect_array(name)))
        except Exception as e:
            self.log(f"effect {name} failed: {e}", "warn")
            return False
        ch = next((c for c in self.fxch if not c.get_busy()), self.fxch[0])
        ch.play(snd)
        return True

    def stop(self):
        if self.ok:
            self.voice.stop()
            for c in self.fxch:
                c.stop()

    def busy(self):
        return self.ok and self.voice.get_busy()


def _trim(arr, threshold=0.012, keep_ms=25, rate=RATE):
    """Cut the silence at the start and end of a clip (TTS clips have a lot of it)."""
    if arr is None or not len(arr):
        return arr
    a = np.abs(arr.astype(np.float32))
    level = a.max(axis=1) if a.ndim > 1 else a
    peak = float(level.max())
    if peak <= 0:
        return arr[:0]
    loud = np.nonzero(level > peak * threshold)[0]
    keep = int(rate * keep_ms / 1000)
    i0, i1 = max(0, loud[0] - keep), min(len(arr), loud[-1] + keep)
    return np.ascontiguousarray(arr[i0:i1])


# ----------------------------------------------------------------------------- self test
def _selftest():
    assert parse_numbers("0, 26, 60-62, 200, x, 180-170") == {0, 26, 60, 61, 62} | set(range(170, 181))
    assert format_numbers(parse_numbers("0, 26, 60-180")) == "0, 26, 60-180"
    assert format_numbers({1, 2, 4}) == "1, 2, 4" and format_numbers(set()) == ""
    s = dict(DEFAULTS)
    assert phrase_turn(s, 140) == ["140"] and phrase_turn(s, 0) == ["0"] and phrase_turn(s, 5, bust=True) == ["bust"]
    s["numbers"] = "100-180"
    assert phrase_turn(s, 99) == [] and phrase_turn(s, 100) == ["100"]
    assert phrase_require(s, "Anna", 40) == ["name:Anna", "you_require", "40"]
    assert phrase_require(s, "Anna", 171) == [] and phrase_require(s, "Anna", 1) == []
    assert phrase_require(dict(s, call_names=False), "Anna", 40) == ["you_require", "40"]
    assert phrase_game_shot(s, "match", "Anna") == ["game_shot", "and_the_match", "name:Anna"]
    assert phrase_game_on(s, "Ben") == ["name:Ben", "to_throw_first", "game_on"]
    assert phrase_field("T20") == ["treble", "20"] and phrase_field("BULL") == ["bullseye"]
    assert phrase_field("25") == ["bull"] and phrase_field("MISS") == ["miss"] and phrase_field("7") == ["7"]
    assert phrase_dart(s, "D16", "game") == [] and phrase_dart(s, "D16", "training") == ["double", "16"]
    assert phrase_dart(dict(s, call_darts="always"), "D16", "game") == ["double", "16"]
    for e in EFFECTS:
        w = synth(e)
        assert w.dtype == np.float32 and 0.5 < np.abs(w).max() <= 1.0 and len(w) > 1000, e
    x = np.concatenate([np.zeros((4410, 2)), np.ones((100, 2)) * 1000, np.zeros((4410, 2))]).astype(np.int16)
    assert len(_trim(x)) < 2500
    assert clean_settings({"volume": "300", "enabled": "false", "numbers": "180, 100-102"}) ==         {"volume": 100, "enabled": False, "numbers": "100-102, 180"}
    for bad in ({"nope": 1}, {"call_darts": "loud"}, {"volume": "x"}, "x"):
        try:
            clean_settings(bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    assert clean_parts(["name:Anna", 300, "180"]) == ["name:Anna", 300, "180"]
    for bad in (["../x"], [], [5000], ["a"] * 13):
        try:
            clean_parts(bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    print("sound self test OK")


def _demo():
    import time
    snd = Sound()
    if not snd.ok:
        print(snd.error)
        return
    print("pack:", snd.pack_name or "(none - make one with: python voicepack.py)")
    s = snd.settings
    for parts in (phrase_game_on(s, None), ["26"], ["100"], ["140"], ["180"], phrase_require(s, None, 32),
                  phrase_game_shot(s, "leg")):
        snd.say(parts)
        while snd.busy():
            time.sleep(0.05)
        time.sleep(0.3)
    for e in EFFECTS:
        snd.effect(e)
        time.sleep(0.6)


if __name__ == "__main__":
    import sys
    if "--play" in sys.argv:
        _demo()
    else:
        _selftest()
