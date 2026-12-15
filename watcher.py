"""
watcher.py - decides WHEN to look for darts and what a change of the board means.

Works with one or more cameras ("views"). Feed the newest frame of every camera to
ThrowWatcher.update({cam: frame}, now). It waits until ALL cameras have been still after a
movement, compares every picture with its reference (the board after the last event), lets
every camera look for new darts, combines them (fusion.py) and reports one event:
darts / takeout / missed / blocked / nothing.
The image analysis itself (where is the new dart?) is DartDetector.find_darts in detection.py.
"""
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor

import cv2 as cv

import fusion


class View:
    """The state of one camera inside the watcher."""

    def __init__(self, cam, detector):
        self.cam = cam
        self.det = detector
        self.ref = None              # full picture of the board after the last event
        self.empty = None            # small picture of the board without darts
        self.prev = None             # small picture of the previous frame
        self.last = None             # newest full frame
        self.motion = 0.0
        self.still = 0               # NEW frames in a row without movement (stutter-proof settle)
        self.new_t = 0.0             # update time of the newest NEW frame
        self.motion_t = 0.0          # update time of the last frame of THIS camera with movement
        self.blind = 0               # throw checks in a row in which this camera showed no change while another did
        self.late = 0                # darts checks in a row in which this camera's movement ended late
        self.unseen_t = []           # times of throws the other cameras saw and this one did not
        self.ref_small = None        # small copy of ref (cache, see ThrowWatcher._ref_small)
        self.ref_small_of = None
        self.region_key = None       # cache of the small dart region (it only changes with the calibration)
        self.region = None


class ThrowWatcher:
    """
    Returns a list of events (kind, payload, info):
        ("darts", [Dart, ...], info)  new dart(s) in the board
        ("takeout", change, info)     a lot changed, no new dart, and either the turn is complete
                                      (or has no darts) or the board looks like the empty board
                                      again -> darts were pulled out
        ("missed", change, info)      a lot changed, no new dart, the turn has 1-2 darts and the
                                      board is NOT empty: most likely a dart that was not detected
        ("blocked", change, info)     something (a person) is still in front of the board
        ("nothing", change, info)     movement, but the board looks the same (or too little change)
    info = {"id": "#014", "stem": file name stem (first camera) or None, "change": .., "vs_empty": ..,
            "seconds": detection time, "before": frame, "after": frame (first camera),
            "views": [{"cam", "stem", "dir", "before", "after", "change", "vs_empty", "darts", "ran"}]}
    """

    def __init__(self, detectors=None, settle=0.5, scale=0.25):
        # Seconds without movement before the board is looked at (was 0.8 until 29.11.).
        # Shorter is only safe together with settle_frames: a camera stream that stutters
        # (no new frame for a moment) must not look "still" while a dart is still wobbling.
        self.settle = settle
        # ... AND every camera must have delivered this many NEW frames in a row without
        # movement. A camera that delivers no new frames at all (stalled stream, photo folder)
        # is looked at anyway after settle_max seconds without movement.
        self.settle_frames = 3
        self.settle_max = 1.0
        self.scale = scale
        # share of changed pixels between frames = movement. A dart whose flight is outside
        # the picture changes only ~0.002 of the region - it must still count as movement
        # (camera noise between still frames is ~0)
        self.motion_threshold = 0.001
        self.min_change = 0.0004         # less than this vs. the reference = nothing happened
        self.takeout_change = 0.004      # more than this without new darts = takeout
        self.blocked_change = 0.20       # more than this = somebody stands in front
        # One throw changes at most ~0.02 of the region. "Darts" found in a bigger change are
        # darts that were pulled out (or a hand that was in the reference picture) - a takeout.
        self.max_throw_change = 0.035
        self.group_change = 0.09          # ... up to this if the board is clearly not empty (see update)
        self.group_empty_factor = 0.8
        # A takeout picture becomes the new reference: it must be still for longer, so a hand
        # that pauses while pulling the darts out is not taken as the empty board.
        # (1.5 until 29.11.; a board that matches the empty-board picture is accepted at once,
        # see takeout_fast - a hand in front of the board cannot look like the empty board)
        self.takeout_settle = 0.8
        self.takeout_fast = True
        self.fast_empty_factor = 0.1     # "exactly empty": vs_empty below this share of the change
        self.fast_empty_max = 0.002      # ... and never above this (half the smallest single dart, 0.0041)
        # A takeout must leave the board looking like the empty board (the picture after the
        # last takeout): change against it below this share of the change against the
        # reference. Otherwise it is a dart that was not detected - the turn must not end.
        self.empty_factor = 0.5
        # Darts found in such a "looks empty again" picture that the tip AI rejects are traces
        # of pulled darts, not new ones.
        self.ai_takeout_check = True
        # Several cameras: when EVERY camera that saw a throw-sized change finds the board this
        # close to the empty board (vs_empty below this share of its change), the "darts" are
        # traces of pulled darts, even if the tip AI likes them - a new dart cannot make the board
        # look emptier (29.11. #024: a clean takeout became a 4th dart "8", the next turn was lost;
        # #265 the same). A camera with more change than one throw cannot judge and abstains.
        self.ghost_factor = 0.2
        # Several cameras, no dart left after fusion (only one camera saw it and was not sure),
        # but the board changed like one throw and does not look empty: keep that camera's dart
        # instead of calling it a takeout (29.11. #182: a MISS above the board, cam 1 saw nothing,
        # the dart was lost; #006 the same with a 25).
        self.rescue_single = True
        # Several cameras: a camera whose stream runs late (game of 30.11. from 21:09: cam 2 ~1 s
        # behind) still shows the old board when the others have settled. Checking then scores
        # the dart with the other cameras, and when the late camera shows it a second later it
        # is scored AGAIN (5 5, 12 12, 16 16 ...). So: when one camera shows a throw-sized change
        # (>= lag_change) and another shows no change at all (< min_change), wait for it - up to
        # lag_wait seconds after the last movement. A dart only one camera can see is scored
        # after lag_wait instead of settle.
        self.lag_wait = 2.0
        # A camera that showed no change at all in this many throw checks in a row (frozen stream /
        # cannot see the board) is not worth the full lag_wait any more: 1.12. cam 2 was frozen
        # (change=0.0000 in 200 checks) and EVERY dart and takeout waited 2.0 s. It only gets
        # lag_wait_blind seconds then (the dup_window check still catches a late repeat).
        self.lag_blind_checks = 2
        self.lag_wait_blind = 0.7
        self.lag_change = 0.003
        # A camera whose movement ends this many seconds after the others' in lag_checks throw
        # checks in a row (or that saw a dart alone right after another camera saw it alone)
        # runs late: lag_note asks the engine to reconnect it (that empties its stream buffer).
        self.lag_limit = 0.6
        self.lag_checks = 2
        self.lag_note = None             # {"cam", "seconds", "why"} for the engine (runtime, not a setting)
        self.dup_window = 3.0            # s: a "new" dart this soon after one, at the same spot ...
        self.dup_mm = 10.0               # ... mm, from cameras that did not see it = the late camera
        self._last_darts = None          # (time, [(cams that saw it, board_xy), ...]) of the last scored check
        self._split = None               # last check that only some cameras saw: (time, seen, unseen)
        self.max_darts = 3
        # Set by the game (GUI thread): the empty-board test is only needed when the turn is
        # neither empty nor complete - after 3 darts (or a bust) a takeout is always accepted,
        # so a wrong "empty" picture (game started with darts in the board) heals itself.
        self.turn_darts = None           # darts thrown in the current turn (None = unknown)
        self.turn_complete = False       # 3 darts / bust / game over
        self.views = {}
        self._hold_until = 0.0
        self._last_motion = 0.0
        self._pending = False
        self._force = False
        self._n = 0                      # number of checks (for the ids)
        self._pool = None
        self._held_motion = None         # _last_motion of a check that was put on hold (no darts found)
        self._saver = None               # background thread that writes the check pictures
        self._saves = 0
        self.log_dir = None              # folder: save before/after pictures of every check
        self.log_keep = 2000             # newest files kept per camera (training material)
        self.log_error = None            # last error while saving the pictures
        self.fusion_log = None           # last remark of the fusion (for the debug log)
        # live state for the GUI (only read there)
        self.state = "waiting"
        self.motion = 0.0                # change between the last two frames (largest camera)
        self.last_check = None           # info dict of the last check
        if detectors is not None:
            self.set_views(detectors if isinstance(detectors, dict) else {0: detectors})

    # ------------------------------------------------------------------ cameras
    def set_views(self, detectors):
        """{cam: DartDetector} of the cameras that are ready. A camera that is new gets a fresh
        reference with its next frame."""
        if set(detectors) == set(self.views) and all(self.views[c].det is d for c, d in detectors.items()):
            return
        self.views = {c: (self.views[c] if c in self.views and self.views[c].det is d else View(c, d))
                      for c, d in sorted(detectors.items())}

    @property
    def ref(self):
        """Reference picture of the first camera (for the problem report)."""
        v = next(iter(self.views.values()), None)
        return v.ref if v is not None else None

    def view_dir(self, cam):
        """Pictures of the first camera go straight into log_dir (the labelling / training tools
        read them there), the other cameras into log_dir/cam2, cam3, ..."""
        if not self.log_dir:
            return None
        first = min(self.views) if self.views else cam
        return self.log_dir if cam == first else os.path.join(self.log_dir, f"cam{cam + 1}")

    # ------------------------------------------------------------------ pictures
    def _save(self, folder, stamp, kind, before, after, info=""):
        """Save the pictures of one check, so missed or wrong darts can be looked at later.
        Returns the file name stem or None.
        The files are written by a background thread (in order), so the event is not delayed by
        JPEG encoding and disk / OneDrive access; the name is known at once."""
        if not folder:
            return None
        name = f"{stamp}_{kind}"
        self._saves += 1
        prune = self._saves % 25 == 1               # listing 2000+ files is not needed every time

        def work():
            try:
                os.makedirs(folder, exist_ok=True)
                for suffix, img in (("_before", before), ("_after", after)):
                    # write to a temp name, then rename: other tools / OneDrive never see half a jpg
                    final = os.path.join(folder, name + suffix + ".jpg")
                    tmp = os.path.join(folder, name + suffix + ".tmp.jpg")
                    if not cv.imwrite(tmp, img, [cv.IMWRITE_JPEG_QUALITY, 95]):
                        raise OSError("cv.imwrite failed")
                    os.replace(tmp, final)
                with open(os.path.join(folder, "log.txt"), "a", encoding="utf-8") as f:
                    f.write(f"{stamp}  {kind:8s}  {info}\n")
                if prune:
                    files = sorted(p for p in os.listdir(folder) if p.endswith(".jpg"))
                    for p in files[:-self.log_keep]:
                        os.remove(os.path.join(folder, p))
            except OSError as e:
                self.log_error = f"could not save check pictures in {folder}: {e}"

        if self._saver is None:
            self._saver = ThreadPoolExecutor(max_workers=1, thread_name_prefix="save-checks")
        self._saver.submit(work)
        return name

    def flush(self, timeout=10.0):
        """Wait until every check picture is written (tests, problem reports, shutdown)."""
        if self._saver is not None:
            self._saver.submit(lambda: None).result(timeout=timeout)

    def _small(self, frame):
        s = cv.resize(frame, None, fx=self.scale, fy=self.scale, interpolation=cv.INTER_AREA)
        return cv.GaussianBlur(s, (3, 3), 0)

    def _region(self, v, frame):
        if v.det.calib is None:
            return None
        r = v.det.dart_region(frame.shape)          # cached by the detector
        # the small copy only changes with the calibration (the detector then makes a new array;
        # keeping a reference to the old one means its identity can never be reused)
        if v.region_key is None or v.region_key[0] is not r or v.region_key[1] != self.scale:
            v.region = cv.resize(r, None, fx=self.scale, fy=self.scale, interpolation=cv.INTER_NEAREST) > 0
            v.region_key = (r, self.scale)
        return v.region

    @staticmethod
    def _ratio(a, b, region):
        m = cv.absdiff(a, b).max(axis=2) > 25
        if region is not None and region.shape == m.shape and region.any():
            return float(m[region].mean())
        return float(m.mean())

    def _reset_view(self, v, frame, empty):
        v.ref = frame.copy()
        v.last = frame
        v.prev = self._small(frame)
        v.still = 0
        if empty or v.empty is None:
            v.empty = v.prev.copy()

    def reset(self, frames, empty=False):
        """Take the current pictures ({cam: frame}) as the new reference (board state).
        empty=True: the board has no darts in it right now (used to tell a takeout from a
        dart that was not detected)."""
        for c, f in frames.items():
            if c in self.views and f is not None:
                self._reset_view(self.views[c], f, empty)
        self._pending = False
        self._hold_until = 0.0
        self._held_motion = None

    def resync(self, cam, frame):
        """The camera's stream was reconnected: its pictures jump from the (late) old stream to
        the live one. Its next frame becomes its reference, so that jump is not taken for a
        throw. A dart that landed meanwhile was scored by the other cameras (they did not wait
        for this one: it showed no change). The empty-board picture and a pending check of the
        other cameras are kept."""
        v = self.views.get(cam)
        if v is None or frame is None:
            return
        v.ref = frame.copy()
        v.last = frame
        v.prev = self._small(frame)
        v.still = 0
        v.late = 0
        v.unseen_t = []
        self._split = None

    def _ref_small(self, v):
        if v.ref_small_of is not v.ref:
            v.ref_small, v.ref_small_of = self._small(v.ref), v.ref
        return v.ref_small

    def _watch_lag(self, vinfo, now):
        """Is one camera's stream late? Sets lag_note (see __init__)."""
        if len(vinfo) < 2:
            return
        seen = {x["cam"] for x in vinfo if self.lag_change <= x["change"] <= self.max_throw_change}
        unseen = {x["cam"] for x in vinfo if x["change"] < self.min_change}
        for c in seen:
            self.views[c].blind = 0
        if seen:
            for c in unseen:
                self.views[c].blind += 1
        split = self._split
        if split and now - split[0] > 10.0:
            split = self._split = None
        if seen and unseen and len(seen) + len(unseen) == len(vinfo):
            # a throw that only some cameras saw - even after waiting lag_wait for the others
            if split and seen <= split[2]:
                # ... and a camera that saw nothing at an earlier such throw (a few seconds ago)
                # now sees a dart alone: it shows the board late (also when checks in between
                # mixed up the darts because the delay is about one throw)
                self._split = None
                self.lag_note = {"cam": min(seen), "seconds": None,
                                 "why": "it saw a dart alone a few seconds after missing one the "
                                        "other camera(s) saw"}
                return
            self._split = (now, seen, unseen)
            # a camera that shows NO change for a throw even after lag_wait: twice within a
            # minute is no hidden dart any more (30.11.: never in 113 checks while in sync)
            for c in unseen:
                v = self.views[c]
                v.unseen_t = [x for x in v.unseen_t if now - x < 60.0] + [now]
                if len(v.unseen_t) >= self.lag_checks:
                    v.unseen_t = []
                    self.lag_note = {"cam": c, "seconds": None,
                                     "why": f"it showed no change at all for {self.lag_checks} throws "
                                            f"the other camera(s) saw, even after waiting {self.lag_wait:.1f} s"}
            return
        if len(seen) < 2 or len(seen) != len(vinfo):
            return
        first = min(self.views[c].motion_t for c in seen)
        for c in seen:
            v = self.views[c]
            delay = v.motion_t - first
            v.late = v.late + 1 if delay >= self.lag_limit else 0
            if v.late >= self.lag_checks:
                v.late = 0
                self.lag_note = {"cam": c, "seconds": delay,
                                 "why": f"its picture settled {delay:.1f} s after the other camera(s) "
                                        f"in {self.lag_checks} throws in a row"}

    def force_check(self):
        """Compare with the reference at the next frame, even without movement."""
        self._force = True

    def _new_id(self):
        self._n += 1
        return f"#{self._n:03d}", time.strftime("%Y%m%d_%H%M%S") + f"_{self._n:03d}"

    # ------------------------------------------------------------------ the main step
    def update(self, frames, now):
        frames = {c: f for c, f in frames.items() if c in self.views and f is not None}
        if not frames or set(frames) != set(self.views):
            return []                    # wait until every camera has a picture
        fresh = False
        for c, f in frames.items():
            v = self.views[c]
            if v.ref is None or v.ref.shape != f.shape:
                self._reset_view(v, f, empty=True)
                fresh = True
        if fresh:
            return []
        smalls, regions = {}, {}
        for c, f in frames.items():
            v = self.views[c]
            regions[c] = self._region(v, f)
            if f is v.last and v.prev is not None:
                # the same frame again (the engine repeats the newest frame of a slow camera):
                # nothing to compute, and it does not count as a still frame
                smalls[c] = v.prev
                v.motion = 0.0
                continue
            small = smalls[c] = self._small(f)
            v.motion = self._ratio(small, v.prev, regions[c]) if v.prev is not None \
                and v.prev.shape == small.shape else 0.0
            v.still = 0 if v.motion > self.motion_threshold else v.still + 1
            if v.motion > self.motion_threshold:
                v.motion_t = now
            v.prev, v.last, v.new_t = small, f, now
        self.motion = max(v.motion for v in self.views.values())
        if self.motion > self.motion_threshold:
            self._last_motion = now
            self._pending = True
            for v in self.views.values():         # movement anywhere: every camera counts again
                v.still = 0
        forced = self._force
        quiet = now - self._last_motion
        # Every camera must have a NEW frame captured at least `settle` after the movement (a
        # stalled stream would otherwise show a picture from just after the throw - a dart that
        # still wobbles) and settle_frames still frames since; after settle_max it is checked anyway.
        stale = any(v.new_t - self._last_motion < self.settle or v.still < self.settle_frames
                    for v in self.views.values())
        if forced:
            self._force, self._pending, self._hold_until = False, True, 0.0
        elif not self._pending:
            self.state = "waiting"
            return []
        elif quiet < self.settle or (quiet < self.settle_max and stale):
            self.state = "moving" if quiet < 0.15 else "settling"
            return []
        elif now < self._hold_until:
            self.state = "holding (takeout?)"
            return []
        # every picture has been still long enough: what changed against the references?
        changes = {c: self._ratio(smalls[c], self._ref_small(self.views[c]), regions[c]) for c in frames}
        if not forced and len(changes) > 1 and quiet < self.lag_wait \
                and max(changes.values()) >= self.lag_change and min(changes.values()) < self.min_change:
            # a camera shows no change at all while another shows a throw: its stream may be late
            # - wait for it, or the dart is scored twice (see lag_wait)
            late = [c for c, ch in changes.items() if ch < self.min_change]
            self.state = "waiting for " + ", ".join(f"cam {c + 1}" for c in late) + " (late picture?)"
            return []
        self.state = "checking"
        self._pending = False
        vinfo = []
        for c, f in frames.items():
            v = self.views[c]
            ch = changes[c]
            ve = self._ratio(smalls[c], v.empty, regions[c]) if v.empty is not None \
                and v.empty.shape == smalls[c].shape else None
            vinfo.append({"cam": c, "stem": None, "dir": None, "before": v.ref, "after": f.copy(),
                          "change": ch, "vs_empty": ve, "darts": [], "ran": False, "small": smalls[c]})
        main = max(vinfo, key=lambda x: x["change"])
        change, vs_empty = main["change"], main["vs_empty"]
        first = vinfo[0]
        info = {"id": None, "stem": None, "kind": None, "change": change, "vs_empty": vs_empty,
                "seconds": 0.0, "forced": forced, "before": first["before"], "after": first["after"],
                "views": vinfo}

        def done(kind, payload, log_kind=None, text=""):
            info["kind"] = kind
            if log_kind:                                  # only saved checks get an id
                info["id"], stamp = self._new_id()
                for x in vinfo:
                    x["dir"] = self.view_dir(x["cam"])
                    darts = " ".join(f"{d.hit.label if d.hit else '?'} tip=({d.tip[0]:.0f},{d.tip[1]:.0f})"
                                     for d in x["darts"])
                    x["stem"] = self._save(x["dir"], stamp, log_kind, x["before"], x["after"],
                                           f"change={x['change']:.4f}  {text}  {darts}".rstrip())
                info["stem"] = first["stem"]
            for x in vinfo:
                x.pop("small", None)
            self.state = "waiting"
            self.last_check = info
            return [(kind, payload, info)]

        if change < self.min_change and not forced:
            return done("nothing", change)
        if change > self.blocked_change:
            return done("blocked", change)  # looked at again after the next movement
        if not forced:
            self._watch_lag(vinfo, now)
        t0 = time.time()
        # 3 darts thrown quickly are checked together and can change more than max_throw_change
        # (1.12. #009 0.0381, #163 0.0354: called a takeout, the 3 darts became the "empty board" and
        # had to be entered by hand). A picture that is clearly NOT the empty board (vs_empty about
        # as big as the change: nothing was pulled out) is therefore searched up to group_change.
        def _cap(x):
            if not self.turn_complete and x["vs_empty"] is not None \
                    and x["vs_empty"] >= self.group_empty_factor * x["change"]:
                return self.group_change
            return self.max_throw_change
        jobs = [x for x in vinfo if x["change"] <= _cap(x)
                and (forced or x["change"] >= self.min_change * 0.5)]
        # Detector runs that cannot change the result are skipped (~0.4 s each):
        #  - a re-check after a takeout hold without any movement since: the board is the same
        #    as at the held check, which found no dart
        #  - a camera whose picture is the empty board again: its darts are dropped below anyway
        held = not forced and self._held_motion is not None and self._held_motion == self._last_motion
        self._held_motion = None
        run = [x for x in jobs if not held and not (x["vs_empty"] is not None and x["vs_empty"] < self.min_change)]
        info["detector_ran"] = bool(run)
        if held:
            info["skipped"] = "re-check after a takeout hold, no movement since"
        self._detect(run)
        info["seconds"] = time.time() - t0
        for x in vinfo:
            if x["change"] > self.max_throw_change and x["darts"]:
                # bigger than one throw (see _cap): only darts the tip AI confirms count - a hand
                # or shadow in front of the board must not become a dart
                x["darts"] = [d for d in x["darts"] if d.ai_used]
        for x in vinfo:
            if x["darts"] and x["vs_empty"] is not None and x["vs_empty"] < self.min_change:
                # the picture is the empty board again: there cannot be a new dart in it. These
                # are traces of the darts that were just pulled out (game of 28.11.: a "25" was
                # found during a takeout, the turn never ended and 4 real darts were ignored)
                info.setdefault("ghosts", []).extend(d.hit.label if d.hit else "?" for d in x["darts"])
                x["darts"] = []
            elif x["darts"] and self.ai_takeout_check and x["vs_empty"] is not None \
                    and x["change"] > self.takeout_change and x["vs_empty"] < self.empty_factor * x["change"] \
                    and all(d.ai_conf is not None and not d.ai_used for d in x["darts"]):
                # a big change that leaves the board looking empty again, and the tip AI rejects
                # every "dart": darts were pulled out, the traces are no new darts
                # (report 29.11. #005: a "10" with AI no-tip 1.00 was found while pulling darts out)
                info.setdefault("ghosts", []).extend(d.hit.label if d.hit else "?" for d in x["darts"])
                x["darts"] = []
        if len(vinfo) > 1 and any(x["darts"] for x in vinfo):
            judging = [x for x in vinfo if self.takeout_change < x["change"] <= self.max_throw_change]
            if judging and all(x["vs_empty"] is not None and x["vs_empty"] < self.ghost_factor * x["change"]
                               for x in judging):
                for x in vinfo:
                    info.setdefault("ghosts", []).extend(d.hit.label if d.hit else "?" for d in x["darts"])
                    x["darts"] = []
        self.fusion_log = None
        darts = fusion.fuse({x["cam"]: x["darts"] for x in jobs},
                            {x["cam"]: self.views[x["cam"]].det.calib for x in jobs},
                            self.max_darts, log=self._fusion_note,
                            diffs={x["cam"]: x.get("diff") for x in jobs if x.get("diff") is not None})
        if not darts and self.rescue_single and len(jobs) > 1 and not self.turn_complete \
                and self.takeout_change < change <= self.max_throw_change \
                and not any(x["vs_empty"] is not None and x["vs_empty"] < self.empty_factor * x["change"]
                            for x in vinfo if x["change"] > self.takeout_change):
            found = [d for x in jobs for d in x["darts"]]
            if found:
                best = max(found, key=fusion.quality)
                best.how = "1 camera, kept: the board changed like a throw"
                darts = [best]
                self.fusion_log = (self.fusion_log or "") + \
                    f" -> kept {best.hit.label if best.hit else '?'} (cam {best.cam + 1}): the board changed like a throw"
        for x in vinfo:
            x.pop("diff", None)
        if darts and not forced and self._last_darts and now - self._last_darts[0] < self.dup_window:
            # A camera that showed the board late now shows the dart the other camera(s) scored a
            # moment ago (1.12.: dart 2 at 20:35:21 by cam 1, the same dart again by cam 2 at
            # :22). A new dart that only cameras which did not see the last one report, at the
            # same spot, is that dart - not a second throw.
            kept, dups = [], []
            for d in darts:
                cams = {v[0] for v in getattr(d, "views", [])} or {d.cam}
                same = d.board_xy is not None and any(
                    not (cams & prev_cams) and math.hypot(d.board_xy[0] - p[0], d.board_xy[1] - p[1]) < self.dup_mm
                    for prev_cams, p in self._last_darts[1])
                (dups if same else kept).append(d)
            if dups:
                info.setdefault("ghosts", []).extend(d.hit.label if d.hit else "?" for d in dups)
                self.fusion_log = "late camera showed the dart again, not counted: " \
                                  + " ".join(d.hit.label for d in dups if d.hit)
                darts = kept
                for x in vinfo:
                    self.views[x["cam"]].ref = x["after"].copy()
                if not darts:
                    return done("nothing", change, "nothing", "late camera, dart already counted")
        if darts:
            for x in vinfo:
                self.views[x["cam"]].ref = x["after"].copy()
            self._last_darts = (now, [({v[0] for v in getattr(d, "views", [])} or {d.cam}, d.board_xy)
                                      for d in darts if d.board_xy is not None])
            return done("darts", darts, "darts", "fused=" + " ".join(d.hit.label for d in darts if d.hit))
        # The board looks exactly like the empty board (every camera with a clear change): no hand
        # can be in front of it, so there is nothing to wait for (logs 29.11.: vs_empty after a
        # takeout 0.0000-0.0016, the smallest single dart 0.0041).
        fast = self.takeout_fast and all(
            x["vs_empty"] is not None
            and x["vs_empty"] < max(self.min_change, min(self.fast_empty_factor * x["change"], self.fast_empty_max))
            for x in vinfo if x["change"] > self.takeout_change)
        info["fast_takeout"] = fast
        if change > self.takeout_change and now - self._last_motion < self.takeout_settle and not forced \
                and not fast:
            # not still for long enough to trust it as the new empty board: look again later
            # (any movement in between starts the wait again)
            self._pending = True
            self._hold_until = self._last_motion + self.takeout_settle
            self._held_motion = self._last_motion
            self.state = "holding (takeout?)"
            return []
        if change > self.takeout_change:
            self._last_darts = None
            for x in vinfo:
                self.views[x["cam"]].ref = x["after"].copy()
            # 0 / unknown / complete turn - or more change than one (missed) dart can make
            sure = self.turn_complete or not self.turn_darts or change > self.max_throw_change
            # the cameras that saw a clear change vote: does the board look empty again?
            votes = [x["vs_empty"] is None or x["vs_empty"] < self.empty_factor * x["change"]
                     for x in vinfo if x["change"] > self.takeout_change]
            looks_empty = sum(votes) * 2 >= len(votes)
            info["looks_empty"] = looks_empty
            if sure or looks_empty:
                for x in vinfo:
                    self.views[x["cam"]].empty = x["small"].copy()
                vs_txt = "-" if vs_empty is None else f"{vs_empty:.4f}"
                return done("takeout", change, "takeout", f"vs_empty={vs_txt}  turn_darts={self.turn_darts}")
            # no dart found, but the board does not look empty again: a missed dart.
            # (logged as "nothing" so label_tips.py offers it for labelling)
            return done("missed", change, "nothing",
                        f"vs_empty={vs_empty:.4f}  turn_darts={self.turn_darts}  missed?")
        # something changed, but no dart was found - the interesting case for a missed dart
        return done("nothing", change, "nothing")

    def _fusion_note(self, text):
        self.fusion_log = text

    def _detect(self, jobs):
        """Every camera looks for new darts (at the same time when there are several)."""
        def run(x):
            v = self.views[x["cam"]]
            # the change picture is only needed by fusion "topview"
            dbg = {} if len(jobs) > 1 and fusion.S.method == "topview" else None
            x["darts"] = v.det.find_darts(x["before"], x["after"], debug=dbg)
            x["diff"] = dbg.get("diff") if dbg else None
            x["ran"] = True
        if len(jobs) == 1:
            run(jobs[0])
            return
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="detect")
        for fut in [self._pool.submit(run, x) for x in jobs]:
            fut.result()
