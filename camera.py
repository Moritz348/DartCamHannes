"""
camera.py - frame sources for the dart scorer.

    open_source("http://.../video")   IP Webcam stream
    open_source("0")                  USB webcam 0
    open_source("some/folder")        plays the photos of a folder (testing without a camera)

Every source has get_frame() -> (frame_id, frame) or (None, None), stats() and stop().
"""
import os
import threading
import time

import cv2 as cv


def _capture_arg(source):
    s = str(source).strip()
    return int(s) if s.isdigit() else s


# USB webcams (a webcam number as source) are asked for compressed MJPG at 1280x720. Uncompressed
# video needs ~40 MB/s per camera at 720p, so several cameras on one USB port / hub would not
# open; with MJPG four of them fit. Stream URLs (IP Webcam) and folders are not touched.
USB_WIDTH, USB_HEIGHT, USB_FPS = 1280, 720, 30


def _open_usb(index):
    """Opens webcam `index` with MJPG. On Windows DirectShow is tried first (it takes the MJPG
    request reliably); if that does not open, the default backend is used as before."""
    backends = [cv.CAP_DSHOW, None] if os.name == "nt" else [None]
    for backend in backends:
        cap = cv.VideoCapture(index) if backend is None else cv.VideoCapture(index, backend)
        if not cap.isOpened():
            cap.release()
            continue
        # FOURCC first, then size: some drivers ignore the format once the size is set
        cap.set(cv.CAP_PROP_FOURCC, cv.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv.CAP_PROP_FRAME_WIDTH, USB_WIDTH)
        cap.set(cv.CAP_PROP_FRAME_HEIGHT, USB_HEIGHT)
        cap.set(cv.CAP_PROP_FPS, USB_FPS)
        ok, f = cap.read()                       # the camera must really deliver with these settings
        if ok and f is not None:
            return cap
        cap.release()
    return cv.VideoCapture(index)                # last resort: exactly the old behaviour


def _open_capture(source):
    arg = _capture_arg(source)
    if isinstance(arg, int):
        return _open_usb(arg)
    return cv.VideoCapture(arg)                  # stream URL: unchanged


def _describe(cap):
    """'1280x720 MJPG 30fps' - what the camera actually runs with (for the log / stats)."""
    try:
        code = int(cap.get(cv.CAP_PROP_FOURCC))
        fourcc = "".join(chr((code >> 8 * i) & 0xFF) for i in range(4)).strip("\x00 ") or "?"
        return (f"{int(cap.get(cv.CAP_PROP_FRAME_WIDTH))}x{int(cap.get(cv.CAP_PROP_FRAME_HEIGHT))} "
                f"{fourcc} {cap.get(cv.CAP_PROP_FPS):.0f}fps")
    except Exception:
        return ""


class Camera:
    """Reads frames in the background and always keeps the latest one."""

    def __init__(self, source):
        self.source = str(source)
        self.cap = _open_capture(source)
        if not self.cap.isOpened():
            raise RuntimeError(f"Could not open the camera '{source}'. "
                               "Check the URL / the network / the webcam number.")
        self.mode = _describe(self.cap) if isinstance(_capture_arg(source), int) else ""  # USB only
        self.frame = None
        self.frame_id = 0
        self.frame_time = 0.0            # time.time() of the newest frame
        self.reconnects = 0
        self.last_error = ""
        # +1 with the first frame of a new connection (the picture may jump: the watcher must
        # take it as the new reference, see ThrowWatcher.resync)
        self.epoch = 0
        self._reopen = False             # reconnect() asked for a new connection
        self._fresh = False              # the next frame is the first one of a new connection
        self._fps_t, self._fps_n, self.fps = time.time(), 0, 0.0
        self.lock = threading.Lock()
        self.running = True
        self.thread = threading.Thread(target=self._reader, name="camera", daemon=True)
        self.thread.start()

    def _reader(self):
        fails = 0
        while self.running:
            if self._reopen:
                self._reopen = False
                self.cap.release()
                self.cap = _open_capture(self.source)
                self.reconnects += 1
                self._fresh = True
                fails = 0
            ok, f = self.cap.read()
            if ok and f is not None:
                fails = 0
                now = time.time()
                with self.lock:
                    self.frame = f
                    self.frame_id += 1
                    self.frame_time = now
                    if self._fresh:
                        self._fresh = False
                        self.epoch += 1
                        if self.last_error.startswith("reconnecting ("):
                            self.last_error = ""
                self._fps_n += 1
                if now - self._fps_t >= 1.0:
                    self.fps = self._fps_n / (now - self._fps_t)
                    self._fps_t, self._fps_n = now, 0
            else:
                fails += 1
                time.sleep(0.05)
                if fails > 100 and self.running:     # ~5 s without a frame: reconnect
                    self.last_error = f"no frames for ~5 s - reconnecting ({time.strftime('%H:%M:%S')})"
                    self.cap.release()
                    self.cap = _open_capture(self.source)
                    self.reconnects += 1
                    self._fresh = True
                    fails = 0
        self.cap.release()

    def reconnect(self, why=""):
        """Open the stream again (in the reader thread). Throws away frames that piled up in the
        stream buffer - a stream that runs late (30.11.: ~1 s) is live again afterwards. Until
        the first new frame the last old one is kept."""
        self.last_error = f"reconnecting ({time.strftime('%H:%M:%S')}){': ' + why if why else ''}"
        self._reopen = True

    def get_frame(self):
        with self.lock:
            if self.frame is None:
                return None, None
            return self.frame_id, self.frame.copy()

    def stats(self):
        age = time.time() - self.frame_time if self.frame_time else None
        return {"fps": self.fps, "age": age, "reconnects": self.reconnects, "error": self.last_error,
                "frames": self.frame_id, "mode": self.mode}

    def stop(self):
        self.running = False                     # the reader thread releases the capture
        self.thread.join(timeout=3)


class FolderCamera:
    """Plays the photos of a folder like a camera (for testing without the real camera)."""

    def __init__(self, folder, interval=3.0):
        self.source = folder
        names = sorted(f for f in os.listdir(folder) if f.lower().endswith((".jpg", ".jpeg", ".png")))
        self.files, self.frames = [], []
        for n in names:
            img = cv.imread(os.path.join(folder, n))
            if img is not None:                  # skip unreadable files instead of crashing later
                self.files.append(n)
                self.frames.append(img)
        if not self.frames:
            raise RuntimeError(f"No readable images in {folder}")
        self.interval = interval
        self.t0 = time.time()
        self.last_error = ""

    def _index(self):
        return min(int((time.time() - self.t0) / self.interval), len(self.frames) - 1)

    def get_frame(self):
        i = self._index()
        return i + 1, self.frames[i].copy()

    def stats(self):
        i = self._index()
        return {"fps": 1.0 / self.interval, "age": 0.0, "reconnects": 0,
                "error": f"photo {i + 1}/{len(self.frames)}: {self.files[i]}", "frames": i + 1}

    def stop(self):
        pass


def open_source(source):
    source = str(source).strip()
    if not source:
        raise RuntimeError("No camera given. Enter an IP Webcam URL, a webcam number or a folder.")
    if os.path.isdir(source):
        return FolderCamera(source)
    return Camera(source)
