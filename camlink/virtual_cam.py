"""Virtual webcam bridge exposing any CamLink source (such as a remote phone) as a system webcam."""

from __future__ import annotations

import platform
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any

import cv2
import numpy as np


@dataclass
class VirtualWebcamStatus:
    enabled: bool = True
    available: bool = False
    running: bool = False
    device_name: str | None = None
    source_mode: str = "auto_phone"  # auto_phone | follow_active | manual:<id>
    active_source_id: str | None = None
    width: int = 0
    height: int = 0
    fps: int = 30
    frames_sent: int = 0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _even_dim(val: int, minimum: int = 16) -> int:
    v = max(minimum, int(val))
    return v if v % 2 == 0 else v - 1


def _make_standby_frame(width: int = 1280, height: int = 720, text: str = "CamLink Virtual Webcam Ready") -> np.ndarray:
    img = np.zeros((height, width, 3), dtype=np.uint8)
    img[:] = (22, 16, 12)
    cv2.putText(
        img,
        text,
        (max(40, width // 10), height // 2 - 10),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.1,
        (235, 240, 250),
        2,
        cv2.LINE_AA,
    )
    cv2.putText(
        img,
        "Open /publish on your phone to stream camera here",
        (max(40, width // 10), height // 2 + 36),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.7,
        (160, 180, 210),
        1,
        cv2.LINE_AA,
    )
    return img


class VirtualWebcamBridge:
    """Streams decoded BGR frames from a phone or local camera into a system virtual webcam."""

    def __init__(self, enabled: bool = True, default_fps: int = 30) -> None:
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._enabled = enabled
        self._source_mode = "auto_phone"
        self._latest_bgr: np.ndarray | None = None
        self._latest_source_id: str | None = None
        self._latest_seq: int = 0
        self._last_pushed_ts: float = 0.0
        self._target_fps: int = max(15, min(60, default_fps))

        self._status = VirtualWebcamStatus(enabled=enabled, fps=self._target_fps)
        self._probe_availability()

    def _probe_availability(self) -> None:
        try:
            import pyvirtualcam  # noqa: F401

            self._status.available = True
            if platform.system() == "Windows":
                import winreg

                try:
                    with winreg.OpenKey(
                        winreg.HKEY_CLASSES_ROOT,
                        r"CLSID\{860BB310-5D01-11d0-BD3B-00A0C911CE86}\Instance\{A3FCE0F5-3493-419F-958A-ABA1250EC20B}",
                    ):
                        self._status.device_name = "OBS Virtual Camera"
                except OSError:
                    self._status.device_name = "Virtual Camera (OBS / Unity)"
            else:
                self._status.device_name = "Virtual Camera"
        except Exception as exc:
            self._status.available = False
            self._status.error = f"pyvirtualcam unavailable: {exc}"

    def start(self) -> None:
        with self._lock:
            if not self._enabled or not self._status.available:
                return
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run_loop, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._enabled = False
            self._status.enabled = False
            self._stop_event.set()
            self._wake.set()
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        with self._lock:
            self._status.running = False

    def set_enabled(self, enabled: bool) -> VirtualWebcamStatus:
        with self._lock:
            self._enabled = bool(enabled)
            self._status.enabled = self._enabled
        if enabled:
            self.start()
        else:
            self.stop()
        return self.get_status()

    def set_source_mode(self, mode: str) -> VirtualWebcamStatus:
        with self._lock:
            self._source_mode = mode
            self._status.source_mode = mode
            if mode == "auto_phone":
                self._latest_source_id = None
            return self.get_status()

    def get_source_mode(self) -> str:
        with self._lock:
            return self._source_mode

    def clear_source(self, source_id: str) -> None:
        with self._lock:
            if self._latest_source_id == source_id:
                self._latest_source_id = None
                self._latest_bgr = None
                self._status.active_source_id = None

    def push_jpeg(self, source_id: str, jpeg_bytes: bytes, fps: int = 30) -> None:
        if not self._enabled or not self._status.available:
            return
        arr = np.frombuffer(jpeg_bytes, dtype=np.uint8)
        bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if bgr is None or bgr.size == 0:
            return
        self.push_bgr(source_id, bgr, fps=fps)

    def push_bgr(self, source_id: str, bgr_frame: np.ndarray, fps: int = 30) -> None:
        if not self._enabled or not self._status.available:
            return
        h, w = bgr_frame.shape[:2]
        ew, eh = _even_dim(w), _even_dim(h)
        if ew != w or eh != h:
            bgr_frame = bgr_frame[:eh, :ew]

        with self._lock:
            self._latest_source_id = source_id
            self._latest_bgr = bgr_frame
            self._latest_seq += 1
            self._last_pushed_ts = time.monotonic()
            self._target_fps = max(15, min(60, int(fps or 30)))
            self._status.active_source_id = source_id
            if self._thread is None or not self._thread.is_alive():
                self.start()
            self._wake.set()

    def _run_loop(self) -> None:
        import pyvirtualcam

        cam = None
        cur_w = 0
        cur_h = 0
        cur_fps = 0
        standby_cache: tuple[int, int, np.ndarray] | None = None

        try:
            while not self._stop_event.is_set():
                with self._lock:
                    if not self._enabled:
                        break
                    frame = self._latest_bgr
                    fps = self._target_fps
                    stale = (time.monotonic() - self._last_pushed_ts) > 4.0 if self._last_pushed_ts else True

                if frame is None or stale:
                    # Wait briefly until a phone streams, or keep standby frame if camera already open
                    if cam is None:
                        self._wake.wait(timeout=0.5)
                        self._wake.clear()
                        continue
                    if standby_cache is None or standby_cache[:2] != (cur_w, cur_h):
                        standby_cache = (cur_w, cur_h, _make_standby_frame(cur_w, cur_h))
                    frame_to_send = standby_cache[2]
                else:
                    frame_to_send = frame

                fh, fw = frame_to_send.shape[:2]
                if cam is None or fw != cur_w or fh != cur_h or fps != cur_fps:
                    if cam is not None:
                        try:
                            cam.close()
                        except Exception:
                            pass
                        cam = None

                    backend_kwargs: dict[str, Any] = {}
                    if platform.system() == "Windows":
                        backend_kwargs["backend"] = "obs"

                    try:
                        cam = pyvirtualcam.Camera(
                            width=fw,
                            height=fh,
                            fps=fps,
                            fmt=pyvirtualcam.PixelFormat.BGR,
                            **backend_kwargs,
                        )
                    except Exception:
                        # Retry auto backend if explicit backend failed
                        cam = pyvirtualcam.Camera(
                            width=fw,
                            height=fh,
                            fps=fps,
                            fmt=pyvirtualcam.PixelFormat.BGR,
                        )

                    cur_w, cur_h, cur_fps = fw, fh, fps
                    with self._lock:
                        self._status.running = True
                        self._status.device_name = cam.device
                        self._status.width = cur_w
                        self._status.height = cur_h
                        self._status.fps = cur_fps
                        self._status.error = None

                if not frame_to_send.flags["C_CONTIGUOUS"]:
                    frame_to_send = np.ascontiguousarray(frame_to_send)

                cam.send(frame_to_send)
                with self._lock:
                    self._status.frames_sent += 1
                cam.sleep_until_next_frame()
        except Exception as exc:
            with self._lock:
                self._status.error = str(exc)
                self._status.running = False
        finally:
            if cam is not None:
                try:
                    cam.close()
                except Exception:
                    pass
            with self._lock:
                self._status.running = False

    def get_status(self) -> VirtualWebcamStatus:
        with self._lock:
            return VirtualWebcamStatus(**asdict(self._status))
