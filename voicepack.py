"""
voicepack.py - makes a caller voice pack for sound.py: every score 0-180 and the phrases
("Game shot and the leg", "you require", ...) as audio files in sounds/<pack>/.

Two engines:
  edge   Microsoft's neural voices (pip install edge-tts, needs the internet while making the
         pack - afterwards everything is offline). Natural, commentator-like voices, e.g.
         en-GB-RyanNeural (British), en-IE-ConnorNeural (Irish), de-DE-ChristophNeural (German).
  sapi   the voices built into Windows (offline, more robotic). Always available on Windows.

    python voicepack.py                                    the default pack (British male, edge)
    python voicepack.py --voice en-IE-ConnorNeural --name Connor
    python voicepack.py --engine sapi                      offline Windows voice
    python voicepack.py --voices                           list the voices
    python voicepack.py --names Anna Ben                   (only) the names of these players

Any clip can afterwards be replaced by your own recording with the same file name.
"""
import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time

import sound

DEFAULT_VOICE = "en-GB-RyanNeural"

# voices offered on the Sound screen when the online list cannot be loaded
EDGE_VOICES = [
    ("en-GB-RyanNeural", "Ryan – British"),
    ("en-GB-ThomasNeural", "Thomas – British"),
    ("en-IE-ConnorNeural", "Connor – Irish"),
    ("en-AU-WilliamMultilingualNeural", "William – Australian"),
    ("en-US-GuyNeural", "Guy – American"),
    ("en-US-ChristopherNeural", "Christopher – American"),
    ("en-US-AndrewNeural", "Andrew – American"),
    ("de-DE-ChristophNeural", "Christoph – Deutsch"),
    ("de-AT-JonasNeural", "Jonas – Österreich"),
    ("de-CH-JanNeural", "Jan – Schweiz"),
    ("de-DE-TanjaNeural", "Tanja – Deutsch (female)"),
]

ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
        "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]


def words_en(n):
    """140 -> 'one hundred and forty' (the British way callers say it)."""
    if n < 20:
        return ONES[n]
    if n < 100:
        return TENS[n // 10] + ("-" + ONES[n % 10] if n % 10 else "")
    rest = n % 100
    return ONES[n // 100] + " hundred" + (" and " + words_en(rest) if rest else "")


PHRASES = {
    "en": {"bust": "Bust!", "game_shot": "Game shot", "and_the_leg": "and the leg!", "and_the_set": "and the set!",
           "and_the_match": "and the match!", "you_require": "you require", "game_on": "Game on!",
           "to_throw_first": "to throw first.", "single": "single", "double": "double", "treble": "treble",
           "bull": "Bull!", "bullseye": "Bullseye!", "miss": "Miss", "well_done": "Well done!",
           "checkout": "Checkout!", "shanghai": "Shanghai!", "0": "No score!"},
    "de": {"bust": "Überworfen!", "game_shot": "Game Shot", "and_the_leg": "und das Leg!",
           "and_the_set": "und das Set!", "and_the_match": "und das Match!", "you_require": "du brauchst",
           "game_on": "Game on!", "to_throw_first": "beginnt.", "single": "Single", "double": "Doppel",
           "treble": "Triple", "bull": "Bull!", "bullseye": "Bullseye!", "miss": "Daneben",
           "well_done": "Gut gemacht!", "checkout": "Checkout!", "shanghai": "Shanghai!", "0": "Kein Score!"},
}


def clip_texts(lang):
    """{clip key: (text, prosody)} for a whole pack. prosody: dict(rate, pitch, volume) for edge."""
    ph = PHRASES.get(lang, PHRASES["en"])
    out = {}
    for n in range(0, 181):
        if n == 0:
            out["0"] = (ph["0"], {"rate": "-5%"})
            continue
        if lang == "en":
            text = words_en(n)
            text = text[0].upper() + text[1:]
        else:
            text = str(n)
        if n == 180:
            text = "One hundred and eighty!" if lang == "en" else "Hundertachtzig!"
            out["180"] = (text, {"rate": "-28%", "pitch": "+10Hz", "volume": "+20%"})
        elif n >= 100:
            out[str(n)] = (text + "!", {"rate": "-8%", "pitch": "+3Hz", "volume": "+10%"})
        else:
            out[str(n)] = (text, {"rate": "-3%"})
    for k, v in ph.items():
        if k != "0":
            loud = k in ("game_shot", "and_the_leg", "and_the_set", "and_the_match", "game_on", "bullseye",
                         "shanghai", "bust")
            out[k] = (v, {"rate": "-8%", "volume": "+10%"} if loud else {})
    return out


def lang_of(voice):
    return "de" if str(voice).lower().startswith("de") else "en"


# ----------------------------------------------------------------------------- edge-tts
def edge_available():
    try:
        import edge_tts  # noqa: F401
        return True
    except Exception:
        return False


def edge_voices(timeout=15):
    """[(short name, label)] of the online voice list (English + German), or EDGE_VOICES."""
    try:
        import edge_tts

        async def get():
            return await asyncio.wait_for(edge_tts.list_voices(), timeout)
        vs = asyncio.run(get())
        out = []
        for v in vs:
            if v["Locale"].split("-")[0] in ("en", "de"):
                nm = v["ShortName"].split("-")[-1].replace("Neural", "").replace("Multilingual", "")
                g = "" if v["Gender"] == "Male" else " (female)"
                out.append((v["ShortName"], f"{nm} – {v['Locale']}{g}"))
        known = [k for k, _ in EDGE_VOICES]
        out.sort(key=lambda kv: (kv[0] not in known, known.index(kv[0]) if kv[0] in known else 0, kv[0]))
        return out or list(EDGE_VOICES)
    except Exception:
        return list(EDGE_VOICES)


def _edge_make(jobs, voice, progress=None, stop=None, parallel=6):
    """jobs: [(file, text, prosody)]. Returns [(file, error)] of the ones that failed."""
    import edge_tts
    failed, done = [], [0]

    async def one(sem, f, text, pros):
        async with sem:
            if stop is not None and stop.is_set():
                return
            err = None
            for attempt in range(3):
                try:
                    c = edge_tts.Communicate(text, voice, rate=pros.get("rate", "+0%"),
                                             pitch=pros.get("pitch", "+0Hz"), volume=pros.get("volume", "+0%"))
                    tmp = f + ".part"
                    await c.save(tmp)
                    os.replace(tmp, f)
                    err = None
                    break
                except Exception as e:                       # network hiccup: try again
                    err = f"{e.__class__.__name__}: {e}"
                    await asyncio.sleep(0.6 * (attempt + 1))
            if err:
                failed.append((f, err))
            done[0] += 1
            if progress:
                progress(done[0], len(jobs))

    async def main():
        sem = asyncio.Semaphore(parallel)
        await asyncio.gather(*(one(sem, f, t, p) for f, t, p in jobs))
    asyncio.run(main())
    return failed


# ----------------------------------------------------------------------------- Windows voices (SAPI)
def sapi_voices():
    """[(name, label)] of the installed Windows voices."""
    if os.name != "nt":
        return []
    ps = ("Add-Type -AssemblyName System.Speech; $s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
          "$s.GetInstalledVoices() | % { $_.VoiceInfo.Name + '|' + $_.VoiceInfo.Culture.Name }")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = []
        for line in r.stdout.splitlines():
            if "|" in line:
                n, c = line.strip().split("|", 1)
                out.append((n, f"{n} ({c}, Windows)"))
        return out
    except Exception:
        return []


def _sapi_make(jobs, voice, progress=None, stop=None):
    """Windows voices: one PowerShell for all clips (WAV). jobs: [(file without ext, text, prosody)]."""
    failed = []
    lines = ["Add-Type -AssemblyName System.Speech",
             "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer"]
    if voice:
        lines.append(f"try {{ $s.SelectVoice('{voice.replace(chr(39), '')}') }} catch {{}}")
    with tempfile.TemporaryDirectory() as td:
        listing = os.path.join(td, "jobs.txt")
        with open(listing, "w", encoding="utf-8") as fh:
            for f, text, pros in jobs:
                rate = -2 if pros.get("rate", "").startswith("-2") else (-1 if pros.get("rate", "").startswith("-") else 0)
                fh.write(f"{f}\t{rate}\t{text}\n")
        lines += [f"Get-Content -Encoding UTF8 '{listing}' | ForEach-Object {{",
                  "  $p = $_ -split \"`t\", 3",
                  "  $s.Rate = [int]$p[1]; $s.SetOutputToWaveFile($p[0]); $s.Speak($p[2]); $s.SetOutputToNull()",
                  "  Write-Output ('done ' + $p[0]) }"]
        script = os.path.join(td, "make.ps1")
        with open(script, "w", encoding="utf-8-sig") as fh:
            fh.write("\n".join(lines))
        p = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        n = 0
        for line in p.stdout:
            if line.startswith("done"):
                n += 1
                if progress:
                    progress(n, len(jobs))
            if stop is not None and stop.is_set():
                p.kill()
                break
        p.wait()
        err = p.stderr.read().strip()
    for f, _, _ in jobs:
        if not os.path.exists(f):
            failed.append((f, err or "not made"))
    return failed


# ----------------------------------------------------------------------------- the pack
def make_pack(name, voice=DEFAULT_VOICE, engine="edge", lang=None, progress=None, stop=None, only_missing=False):
    """Make sounds/<name>/ with all clips. progress(done, total). Returns (path, failed list)."""
    lang = lang or lang_of(voice)
    path = os.path.join(sound.SOUND_DIR, sound.safe_file_name(name))
    os.makedirs(path, exist_ok=True)
    ext = ".mp3" if engine == "edge" else ".wav"
    jobs = []
    for key, (text, pros) in clip_texts(lang).items():
        f = os.path.join(path, key + ext)
        if only_missing and any(os.path.exists(os.path.join(path, key + e)) for e in sound.AUDIO_EXT):
            continue
        jobs.append((f, text, pros))
    meta = {"name": name, "engine": engine, "voice": voice, "lang": lang,
            "created": time.strftime("%Y-%m-%d %H:%M:%S")}
    with open(os.path.join(path, "pack.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)
    if not jobs:
        return path, []
    failed = (_edge_make if engine == "edge" else _sapi_make)(jobs, voice, progress, stop)
    return path, failed


def make_names(pack_path, names, progress=None):
    """The players' names as clips in <pack>/names/ (only the missing ones). Returns the failed ones."""
    meta = sound.pack_meta(pack_path)
    engine, voice = meta.get("engine", "edge"), meta.get("voice", DEFAULT_VOICE)
    if engine == "edge" and not edge_available():
        return [(n, "edge-tts is not installed") for n in names]
    d = os.path.join(pack_path, "names")
    os.makedirs(d, exist_ok=True)
    ext = ".mp3" if engine == "edge" else ".wav"
    jobs = []
    for n in names:
        n = str(n).strip()
        if not n:
            continue
        base = os.path.join(d, sound.safe_file_name(n))
        if any(os.path.exists(base + e) for e in sound.AUDIO_EXT):
            continue
        jobs.append((base + ext, n, {"rate": "-5%", "volume": "+10%"}))
    if not jobs:
        return []
    return (_edge_make if engine == "edge" else _sapi_make)(jobs, voice, progress)


class Maker(threading.Thread):
    """make_pack in the background (the Sound screen): .progress (done, total), .result, .error."""

    def __init__(self, name, voice, engine, on_done=None):
        super().__init__(name="voicepack", daemon=True)
        self.args = (name, voice, engine)
        self.progress = (0, 0)
        self.result, self.error = None, None
        self.stop_event = threading.Event()
        self.on_done = on_done

    def run(self):
        name, voice, engine = self.args
        try:
            self.result = make_pack(name, voice, engine, progress=self._prog, stop=self.stop_event)
        except Exception as e:
            self.error = f"{e.__class__.__name__}: {e}"
        if self.on_done:
            self.on_done(self)

    def _prog(self, done, total):
        self.progress = (done, total)


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(description="Make a caller voice pack for the dart game")
    ap.add_argument("--voice", default=DEFAULT_VOICE)
    ap.add_argument("--engine", choices=("edge", "sapi"), default="edge")
    ap.add_argument("--name", help="folder name in sounds/ (default: from the voice)")
    ap.add_argument("--voices", action="store_true", help="list the voices")
    ap.add_argument("--names", nargs="*", help="make the clips of these player names in the pack")
    ap.add_argument("--missing", action="store_true", help="only make the clips that are not there yet")
    a = ap.parse_args()
    if a.voices:
        for k, lab in (edge_voices() if a.engine == "edge" else sapi_voices()):
            print(f"{k:40s} {lab}")
        return
    voice = a.voice
    if a.engine == "sapi" and voice == DEFAULT_VOICE:
        voice = ""
    name = a.name or (voice.split("-")[-1].replace("Neural", "").replace("Multilingual", "") if voice else "Windows")
    if a.names is not None:
        path = os.path.join(sound.SOUND_DIR, name)
        failed = make_names(path, a.names)
        print("names done" + (f", failed: {failed}" if failed else ""))
        return

    def prog(d, t):
        sys.stdout.write(f"\r{name}: {d}/{t}")
        sys.stdout.flush()
    path, failed = make_pack(name, voice, a.engine, progress=prog, only_missing=a.missing)
    print(f"\n{path}: {'OK' if not failed else f'{len(failed)} clips failed, e.g. {failed[0]}'}")


if __name__ == "__main__":
    main()
