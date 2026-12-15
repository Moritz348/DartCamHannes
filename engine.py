"""
engine.py - everything of the dart scorer except the window. Works with 1..4 cameras.

    engine = DartEngine(log_dir)
    engine.set_sources(["http://.../video", "1"])    connect the cameras (in the background)
    engine.calibrate(cam, frame, manual)            calibration of one camera (in the background)
    engine.set_calibration(cam, cal)                use this calibration for that camera
    engine.watch_enabled = True                     look for darts
    engine.reset(empty=True) / engine.check_now() / engine.set_turn(darts, complete)
    engine.events                                   queue with the results (read it in the GUI thread):
        ("watch", kind, payload, info)               from the throw watcher (see watcher.py)
        ("camera_ok", cam, camera, source) / ("camera_failed", cam, source, message, traceback)
        ("calibrated", cam, cal, frame, manual, log lines)
        ("calibration_failed", cam, message, traceback, log lines, frame)
        ("log", level, text) / ("error", where, traceback)

Every camera has a Slot: its source, the open camera, its calibration (calibration.json for the
first camera, calibration_cam2.json, ... for the others) and its own DartDetector. The tip AI is
loaded once and shared.

Only the engine's own thread touches the watcher and the live detectors, so the GUI never
changes them while a frame is being analysed.
"""
import queue
import threading
import time
import traceback

import tuning
from calibration import Calibration, calibrate, calibration_file, camera_moved
from camera import open_source
from detection import DartDetector
from watcher import ThrowWatcher

MAX_CAMERAS = 4


class Slot:
    """One camera."""

    def __init__(self, cam, source):
        self.cam = cam                       # 0, 1, 2, ...
        self.source = source
        self.camera = None                   # the open camera (camera.py) or None
        self.connecting = False
        self.error = None                    # why the camera could not be opened
        self.busy_calibrating = False
        self.calib_frame = None              # the picture of the last calibration (for reports)
        self.calib_file = calibration_file(cam)
        self.calib = None
        self.load_error = None
        try:
            self.calib = Calibration.load(self.calib_file)
        except Exception:
            self.load_error = traceback.format_exc()
        self.detector = DartDetector(self.calib)
        self.problem = "connecting"          # why this camera does not watch right now (or None)

    @property
    def name(self):
        return f"Cam {self.cam + 1}"

    def get_frame(self):
        return self.camera.get_frame() if self.camera is not None else (None, None)

    def latest(self):
        """(frame_id, frame) for the processing thread. The camera copies the full picture on
        every get_frame (~1.5 ms at 1920x1080); when no new frame came, the last copy is given
        again - the SAME object, which tells the watcher that it is not a new frame."""
        cam = self.camera
        if cam is None:
            self._latest = (None, None)
            return self._latest
        fid = getattr(cam, "frame_id", None)                 # Camera: an int, read without the lock
        last = getattr(self, "_latest", (None, None))
        if fid is not None and last[1] is not None and last[0] == fid and getattr(self, "_latest_cam", None) is cam:
            return last
        self._latest, self._latest_cam = cam.get_frame(), cam
        return self._latest

    def peek(self):
        """(frame_id, frame) for the GUI thread: the last frame the processing thread fetched.
        Never fetches itself, so it cannot race with latest() (shared - never draw on it)."""
        last = getattr(self, "_latest", (None, None))
        return last if getattr(self, "_latest_cam", None) is self.camera else (None, None)

    def why_not_ready(self, frame):
        cal = self.detector.calib
        if self.camera is None:
            return "connecting…" if self.connecting else (self.error or "not connected")
        if frame is None:
            return "no picture yet"
        if self.busy_calibrating:
            return "calibrating…"
        if cal is None:
            return "not calibrated"
        if not cal.oriented:
            return "20 not set"
        h, w = frame.shape[:2]
        if tuple(cal.image_size) != (w, h):
            return f"picture {w}x{h} != calibration {cal.image_size[0]}x{cal.image_size[1]}"
        return None


class DartEngine:
    def __init__(self, log_dir):
        self.events = queue.Queue()
        self._cmds = queue.Queue()
        self.slots = []
        self.watcher = ThrowWatcher()
        self.watcher.log_dir = log_dir
        self.watch_enabled = False
        self.problem = "no camera"           # why no darts are looked for right now (or None)
        self.tip_ai = None                   # shared by all detectors (None: not loaded yet)
        self.ai_status = "not loaded yet"
        self._stop = threading.Event()
        self.tuning = {"detector": {}, "watcher": {}, "tip_ai": {}}
        self._apply_tuning(self.watcher, "watcher")
        self._thread = threading.Thread(target=self._loop, name="processing", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------------ tuning.json
    def _apply_tuning(self, obj, sec, quiet=False):
        if obj is self.watcher:
            try:
                self.tuning = tuning.load()
            except Exception as e:
                self._log("warn", f"tuning.json could not be read ({e}) - using the defaults")
                return
        changes, problems = tuning.apply(obj, self.tuning.get(sec) or {})
        if not quiet:
            for c in changes:
                self._log("info", f"tuning.json {sec}: {c}")
            for p in problems:
                self._log("warn", f"tuning.json {sec}: {p}")

    def _log(self, level, text):
        self.events.put(("log", level, text))

    # ------------------------------------------------------------------ cameras
    def set_sources(self, sources):
        """Connect these cameras (list of sources). Cameras whose source did not change stay open."""
        sources = [str(s).strip() for s in sources if str(s).strip()][:MAX_CAMERAS]
        old = self.slots
        new = []
        for i, src in enumerate(sources):
            if i < len(old) and old[i].source == src and (old[i].camera is not None or old[i].connecting):
                new.append(old[i])
                continue
            s = Slot(i, src)
            self._apply_tuning(s.detector, "detector", quiet=i > 0)
            if self.tip_ai is not None:
                s.detector.tip_ai = self.tip_ai
                s.detector.ai_status = self.ai_status
            if s.load_error:
                self._log("warn", f"{s.name}: {s.calib_file} is broken - ignored\n{s.load_error}")
            new.append(s)
        for s in old:
            if s not in new and s.camera is not None:
                threading.Thread(target=s.camera.stop, name="camera-stop", daemon=True).start()
                s.camera = None
        self.slots = new
        for s in new:
            if s.camera is None and not s.connecting:
                self._connect(s)

    def _connect(self, slot):
        slot.connecting, slot.error = True, None

        def work():
            try:
                self.events.put(("camera_ok", slot.cam, open_source(slot.source), slot.source))
            except Exception as e:
                self.events.put(("camera_failed", slot.cam, slot.source, str(e), traceback.format_exc()))
        threading.Thread(target=work, name=f"camera-connect-{slot.cam + 1}", daemon=True).start()

    def slot(self, cam):
        return self.slots[cam] if 0 <= cam < len(self.slots) and self.slots[cam].cam == cam else None

    def accept_camera(self, cam, camera, source):
        """Called by the GUI for a camera_ok event. False: that camera was removed or changed
        in the meantime (the camera is closed again)."""
        s = self.slot(cam)
        if s is None or s.source != source:
            camera.stop()
            return False
        s.camera, s.connecting = camera, False
        return True

    def camera_failed(self, cam, source, message):
        s = self.slot(cam)
        if s is None or s.source != source:
            return False
        s.connecting, s.error = False, f"failed: {message}"
        return True

    def retry(self, cam):
        s = self.slot(cam)
        if s is not None and s.camera is None and not s.connecting:
            self._connect(s)

    def get_frame(self, cam):
        s = self.slot(cam)
        return s.get_frame()[1] if s is not None else None

    @property
    def connected(self):
        return [s for s in self.slots if s.camera is not None]

    # ------------------------------------------------------------------ calibration
    def calibrate(self, cam, frame, manual):
        s = self.slot(cam)
        if s is None or s.busy_calibrating:
            return False
        s.busy_calibrating = True
        previous = s.calib

        def work():
            lines = []
            try:
                cal = calibrate(frame, previous=previous, log=lines.append, path=s.calib_file)
                self.events.put(("calibrated", cam, cal, frame, manual, lines))
            except Exception as e:
                self.events.put(("calibration_failed", cam, f"{type(e).__name__}: {e}", traceback.format_exc(),
                                 lines, frame))
            finally:
                s.busy_calibrating = False
        threading.Thread(target=work, name=f"calibration-{cam + 1}", daemon=True).start()
        return True

    def set_calibration(self, cam, cal):
        s = self.slot(cam)
        if s is not None:
            s.calib = cal
            self._cmds.put(("calib", cam, cal))

    @property
    def busy_calibrating(self):
        return any(s.busy_calibrating for s in self.slots)

    # ------------------------------------------------------------------ watcher commands
    def reset(self, empty=False):
        """The current pictures become the reference (empty=True: and the empty board)."""
        self._cmds.put(("reset", empty))

    def check_now(self):
        self._cmds.put(("check",))

    def set_turn(self, darts, complete):
        """The watcher needs the state of the turn to tell a takeout from a missed dart."""
        self.watcher.turn_darts = darts
        self.watcher.turn_complete = complete

    def stop(self):
        self._stop.set()
        for s in self.slots:
            if s.camera is not None:
                s.camera.stop()
        try:
            self.watcher.flush(timeout=5.0)      # the last check pictures are written in the background
        except Exception:
            pass

    # ------------------------------------------------------------------ the processing thread
    def _load_ai(self):
        det = DartDetector()
        self.ai_status = det.load_tip_ai()
        self.tip_ai = det.tip_ai
        self._log("info", f"Tip AI: {self.ai_status}")
        if self.tip_ai and self.tuning.get("tip_ai"):
            for c in tuning.apply(self.tip_ai, self.tuning["tip_ai"])[0]:
                self._log("info", f"tuning.json tip_ai: {c}")
        for s in self.slots:
            s.detector.tip_ai = self.tip_ai
            s.detector.ai_status = self.ai_status

    def _run_command(self, cmd, frames):
        if cmd[0] == "calib":
            _, cam, cal = cmd
            s = self.slot(cam)
            if s is not None:
                old = s.detector.calib
                s.detector.calib = cal
                if cam in self.watcher.views and frames.get(cam) is not None:
                    moved = camera_moved(old, cal)
                    if moved:
                        # the empty-board picture shows the old view: every "vs. empty board"
                        # would be huge, a takeout could be scored as a dart (laptop 15.12. #006).
                        # No dart of this turn on the board -> this picture is the empty board;
                        # else forget it, the next takeout learns it again.
                        empty = self.watcher.turn_darts == 0     # None = unknown
                        self.watcher.reset({cam: frames[cam]}, empty=empty)
                        if not empty:       # after reset(), which fills a missing one with this picture
                            self.watcher.views[cam].empty = None
                        self._log("info", f"Cam {cam + 1}: the camera moved {moved:.0f} px since the last "
                                          f"calibration - empty-board picture "
                                          f"{'taken new' if empty else 'forgotten until the next takeout'}")
                    else:
                        self.watcher.reset({cam: frames[cam]})
        elif cmd[0] == "reset":
            self.watcher.reset(frames, empty=cmd[1])
        elif cmd[0] == "check":
            self.watcher.force_check()

    def _fix_lag(self, note, last_fix):
        """The watcher found that a camera's stream runs late (watcher.lag_note): reconnect it,
        which throws away the frames piled up in its buffer (30.11.: cam 2 ~1 s late, darts
        were scored twice)."""
        cam = note["cam"]
        s = self.slot(cam)
        late = "late" if note.get("seconds") is None else f"~{note['seconds']:.1f} s late"
        text = f"Cam {cam + 1}: picture runs {late} ({note['why']})"
        if s is None or s.camera is None or not hasattr(s.camera, "reconnect"):
            self._log("warn", text)
            return
        if time.time() - last_fix.get(cam, 0.0) < 30.0:
            self._log("warn", text + " - reconnected less than 30 s ago, not again yet")
            return
        last_fix[cam] = time.time()
        self._log("warn", text + " - reconnecting the stream")
        s.camera.reconnect("the picture ran late")

    def _loop(self):
        self._load_ai()
        last_ids, last_t = {}, 0.0
        epochs = {}                          # cam -> (camera, epoch) seen last (camera.py Camera.epoch)
        last_lag_fix = {}                    # cam -> time of the last reconnect because of a late stream
        while not self._stop.is_set():
            try:
                slots = list(self.slots)
                frames, new, jumped = {}, False, []
                for s in slots:
                    ep = getattr(s.camera, "epoch", 0)       # read BEFORE the frame: the frame is at least that new
                    if s.cam in epochs and epochs[s.cam][0] is s.camera and epochs[s.cam][1] != ep:
                        jumped.append(s.cam)
                    epochs[s.cam] = (s.camera, ep)
                    fid, f = s.latest()
                    frames[s.cam] = f
                    if f is not None and last_ids.get(s.cam) != fid:
                        new = True
                        last_ids[s.cam] = fid
                ready = {}
                for s in slots:
                    s.problem = s.why_not_ready(frames.get(s.cam))
                    if s.problem is None:
                        ready[s.cam] = frames[s.cam]
                if self.watch_enabled and not self.busy_calibrating:
                    self.watcher.set_views({c: self.slot(c).detector for c in ready})
                while True:
                    try:
                        cmd = self._cmds.get_nowait()
                    except queue.Empty:
                        break
                    self._run_command(cmd, ready)
                for c in jumped:
                    if c in ready and c in self.watcher.views:
                        # the stream was reconnected: its picture may jump - not a throw
                        self.watcher.resync(c, ready[c])
                        self._log("info", f"Cam {c + 1}: stream reconnected - live again")
                # The watcher sees "the board is still" from frames without change. A camera that
                # delivers slowly (or stutters) must still get there: the newest frames are given
                # again every 0.1 s when no new one came.
                if not new and time.time() - last_t < 0.1:
                    time.sleep(0.02)
                    continue
                last_t = time.time()
                if not self.watch_enabled:
                    self.problem = "paused (setup screen)"
                elif self.busy_calibrating:
                    self.problem = "paused while calibrating"
                elif not slots:
                    self.problem = "no camera"
                elif not ready:
                    self.problem = "; ".join(f"{s.name}: {s.problem}" for s in slots)
                else:
                    self.problem = None
                if self.problem:
                    time.sleep(0.03)
                    continue
                for ev in self.watcher.update(ready, time.time()):
                    self.events.put(("watch",) + tuple(ev))
                if self.watcher.log_error:
                    self._log("warn", self.watcher.log_error)
                    self.watcher.log_error = None
                if self.watcher.fusion_log:
                    self._log("dim", self.watcher.fusion_log)
                    self.watcher.fusion_log = None
                if self.watcher.lag_note:
                    self._fix_lag(self.watcher.lag_note, last_lag_fix)
                    self.watcher.lag_note = None
            except Exception:
                self.events.put(("error", "the detection thread", traceback.format_exc()))
                time.sleep(0.5)
            time.sleep(0.01)
