"""Maximum-quality camera discovery, capability probing, exclusive capture, and remote camera slots."""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import platform
import time
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .virtual_cam import VirtualWebcamBridge

# Disable slow MSMF hardware transforms if MSMF is ever used as fallback.
os.environ.setdefault("OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS", "0")

import cv2
import numpy as np


# Standard resolution tiers populated cleanly for UI selection up to discovered max resolution.
STANDARD_TIERS: list[tuple[int, int]] = [
    (3840, 2160),
    (2560, 1440),
    (1920, 1080),
    (1600, 1200),
    (1280, 960),
    (1280, 720),
    (960, 540),
    (800, 600),
    (640, 480),
]


def _capture_backend() -> int:
    sys_name = platform.system()
    if sys_name == "Windows":
        return cv2.CAP_DSHOW
    if sys_name == "Linux":
        return cv2.CAP_V4L2
    if sys_name == "Darwin":
        return cv2.CAP_AVFOUNDATION
    return cv2.CAP_ANY


def _decode_fourcc(value: float) -> str:
    code = int(value)
    chars = []
    for i in range(4):
        ch = (code >> (8 * i)) & 0xFF
        chars.append(chr(ch) if 32 <= ch <= 126 else "?")
    return "".join(chars)


_VIRTUAL_CAM_EXCLUDE_SUBSTRINGS = (
    "obs virtual camera",
    "obs-camera",
)


def _list_dshow_devices_windows() -> list[str]:
    """Return exact DirectShow video input names in CAP_DSHOW index order."""
    try:
        import ctypes
        from ctypes import HRESULT, POINTER, byref, c_ulong, c_void_p, c_wchar_p
        import comtypes
        import comtypes.automation
        from comtypes import COMMETHOD, GUID, IUnknown

        clsid_sys_enum = GUID("{62BE5D10-60EB-11d0-BD3B-00A0C911CE86}")
        clsid_vid_cat = GUID("{860BB310-5D01-11d0-BD3B-00A0C911CE86}")

        class IPropertyBag(IUnknown):
            _iid_ = GUID("{55272A00-42CB-11CE-8135-00AA004BB851}")
            _methods_ = [
                COMMETHOD(
                    [],
                    HRESULT,
                    "Read",
                    (["in"], c_wchar_p, "pszPropName"),
                    (["in", "out"], POINTER(comtypes.automation.VARIANT), "pVar"),
                    (["in"], c_void_p, "pErrorLog"),
                )
            ]

        class IEnumMoniker(IUnknown):
            _iid_ = GUID("{00000102-0000-0000-C000-000000000046}")
            _methods_ = [
                COMMETHOD(
                    [],
                    HRESULT,
                    "Next",
                    (["in"], c_ulong, "celt"),
                    (["out"], POINTER(POINTER(IUnknown)), "rgelt"),
                    (["out"], POINTER(c_ulong), "pceltFetched"),
                )
            ]

        class ICreateDevEnum(IUnknown):
            _iid_ = GUID("{29840822-5B84-11D0-BD3B-00A0C911CE86}")
            _methods_ = [
                COMMETHOD(
                    [],
                    HRESULT,
                    "CreateClassEnumerator",
                    (["in"], POINTER(GUID), "clsidDeviceClass"),
                    (["out"], POINTER(POINTER(IEnumMoniker)), "ppEnumMoniker"),
                    (["in"], c_ulong, "dwFlags"),
                )
            ]

        class IPersist(IUnknown):
            _iid_ = GUID("{0000010c-0000-0000-C000-000000000046}")
            _methods_ = [COMMETHOD([], HRESULT, "GetClassID", (["out"], POINTER(GUID), "pClassID"))]

        class IPersistStream(IPersist):
            _iid_ = GUID("{00000109-0000-0000-C000-000000000046}")
            _methods_ = [
                COMMETHOD([], HRESULT, "IsDirty"),
                COMMETHOD([], HRESULT, "Load", (["in"], c_void_p, "pStm")),
                COMMETHOD([], HRESULT, "Save", (["in"], c_void_p, "pStm"), (["in"], ctypes.c_int, "fClearDirty")),
                COMMETHOD([], HRESULT, "GetSizeMax", (["out"], POINTER(ctypes.c_ulonglong), "pcbSize")),
            ]

        class IMoniker(IPersistStream):
            _iid_ = GUID("{0000000f-0000-0000-C000-000000000046}")
            _methods_ = [
                COMMETHOD(
                    [],
                    HRESULT,
                    "BindToObject",
                    (["in"], c_void_p, "pbc"),
                    (["in"], c_void_p, "pmkToLeft"),
                    (["in"], POINTER(GUID), "riidResult"),
                    (["out"], POINTER(POINTER(IUnknown)), "ppvResult"),
                ),
                COMMETHOD(
                    [],
                    HRESULT,
                    "BindToStorage",
                    (["in"], c_void_p, "pbc"),
                    (["in"], c_void_p, "pmkToLeft"),
                    (["in"], POINTER(GUID), "riid"),
                    (["out"], POINTER(POINTER(IUnknown)), "ppvObj"),
                ),
            ]

        comtypes.CoInitialize()
        try:
            dev_enum = comtypes.CoCreateInstance(clsid_sys_enum, interface=ICreateDevEnum)
            enum_moniker = dev_enum.CreateClassEnumerator(byref(clsid_vid_cat), 0)
            names: list[str] = []
            while enum_moniker:
                unk, fetched = enum_moniker.Next(1)
                if not fetched:
                    break
                moniker = unk.QueryInterface(IMoniker)
                bag_unk = moniker.BindToStorage(None, None, byref(IPropertyBag._iid_))
                bag = bag_unk.QueryInterface(IPropertyBag)
                var = comtypes.automation.VARIANT()
                val = bag.Read("FriendlyName", var, None)
                names.append(str(val or f"Camera {len(names) + 1}"))
            return names
        finally:
            comtypes.CoUninitialize()
    except Exception:
        return []


def _list_friendly_names() -> list[str]:
    sys_name = platform.system()
    if sys_name == "Windows":
        def _query() -> list[str]:
            dshow_names = _list_dshow_devices_windows()
            if dshow_names:
                return dshow_names
            try:
                import winrt.windows.devices.enumeration as wde  # type: ignore

                async def _run() -> list[str]:
                    devs = await wde.DeviceInformation.find_all_async_device_class(
                        wde.DeviceClass.VIDEO_CAPTURE
                    )
                    return [str(d.name) for d in devs if getattr(d, "is_enabled", True)]

                return asyncio.run(_run())
            except Exception:
                return []

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            try:
                return pool.submit(_query).result(timeout=4.0)
            except Exception:
                return []

    if sys_name == "Linux":
        names: list[str] = []
        v4l_dir = Path("/sys/class/video4linux")
        if v4l_dir.exists():
            for dev in sorted(v4l_dir.glob("video*")):
                name_file = dev / "name"
                if name_file.exists():
                    names.append(name_file.read_text(encoding="utf-8", errors="ignore").strip())
        return names

    return []


@dataclass
class CameraProfile:
    width: int
    height: int
    fps: int
    fourcc: str = "MJPG"

    @property
    def key(self) -> str:
        return f"{self.width}x{self.height}@{self.fps}"

    @property
    def pixels(self) -> int:
        return self.width * self.height


@dataclass
class CameraInfo:
    id: str
    name: str
    source_type: str  # "local" | "remote"
    index: int | None = None
    max_width: int = 0
    max_height: int = 0
    max_fps: int = 30
    preferred_fourcc: str = "MJPG"
    profiles: list[CameraProfile] = field(default_factory=list)
    active: bool = False
    connected_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "source_type": self.source_type,
            "index": self.index,
            "max_width": self.max_width,
            "max_height": self.max_height,
            "max_fps": self.max_fps,
            "preferred_fourcc": self.preferred_fourcc,
            "profiles": [asdict(p) for p in self.profiles],
            "active": self.active,
        }


@dataclass
class StreamTelemetry:
    camera_id: str | None = None
    camera_name: str = ""
    width: int = 0
    height: int = 0
    target_fps: int = 0
    measured_fps: float = 0.0
    fourcc: str = ""
    jpeg_quality: int = 96
    chroma_444: bool = True
    frame_seq: int = 0
    last_frame_bytes: int = 0
    bitrate_mbps: float = 0.0
    encode_ms: float = 0.0
    state: str = "idle"  # idle | opening | streaming | error
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class CameraManager:
    """Manages camera discovery, exclusive single-camera streaming, tuning, and remote cameras."""

    _CONTROL_MAP: dict[str, int] = {
        "brightness": cv2.CAP_PROP_BRIGHTNESS,
        "contrast": cv2.CAP_PROP_CONTRAST,
        "saturation": cv2.CAP_PROP_SATURATION,
        "sharpness": cv2.CAP_PROP_SHARPNESS,
        "gain": cv2.CAP_PROP_GAIN,
        "exposure": cv2.CAP_PROP_EXPOSURE,
        "auto_exposure": cv2.CAP_PROP_AUTO_EXPOSURE,
        "focus": cv2.CAP_PROP_FOCUS,
        "autofocus": cv2.CAP_PROP_AUTOFOCUS,
        "zoom": cv2.CAP_PROP_ZOOM,
    }

    def __init__(
        self,
        jpeg_quality: int = 96,
        chroma_444: bool = True,
        idle_release_sec: float = 12.0,
        virtual_webcam: VirtualWebcamBridge | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._frame_cond = threading.Condition(self._lock)
        self._virtual_webcam = virtual_webcam

        self._cameras: dict[str, CameraInfo] = {}
        self._active_id: str | None = None
        self._requested_profile: str = "auto_max"

        self._jpeg_quality: int = max(50, min(100, int(jpeg_quality)))
        self._chroma_444: bool = bool(chroma_444)
        self._mirror: bool = False
        self._flip: bool = False
        self._rotate: int = 0  # 0, 90, 180, 270
        self._idle_release_sec = idle_release_sec

        self._cap: cv2.VideoCapture | None = None
        self._capture_thread: threading.Thread | None = None
        self._stop_capture = threading.Event()
        self._switching: bool = False
        self._pending_hw_controls: dict[str, float] = {}

        self._latest_jpeg: bytes | None = None
        self._latest_raw: np.ndarray | None = None
        self._latest_seq: int = 0
        self._latest_ts: float = 0.0

        self._viewer_count: int = 0
        self._last_viewer_seen: float = 0.0
        self._telemetry = StreamTelemetry(jpeg_quality=self._jpeg_quality, chroma_444=self._chroma_444)

    def discover_cameras(self, force_rescan: bool = False) -> list[CameraInfo]:
        """Discover local hardware cameras (and preserve connected remote cameras)."""
        with self._lock:
            friendly_names = _list_friendly_names()
            backend = _capture_backend()

            # Preserve remote cameras
            remote_cams = {k: v for k, v in self._cameras.items() if v.source_type == "remote"}

            discovered: dict[str, CameraInfo] = {}
            consecutive_misses = 0
            max_probe = max(1, len(friendly_names)) if (platform.system() == "Windows" and friendly_names) else 6
            for idx in range(max_probe):
                if idx < len(friendly_names) and any(
                    ex in friendly_names[idx].lower() for ex in _VIRTUAL_CAM_EXCLUDE_SUBSTRINGS
                ):
                    continue
                cam_id = f"local:{idx}"
                if not force_rescan and cam_id in self._cameras:
                    discovered[cam_id] = self._cameras[cam_id]
                    consecutive_misses = 0
                    continue

                if cam_id == self._active_id and self._cap is not None and self._cap.isOpened():
                    if cam_id in self._cameras:
                        discovered[cam_id] = self._cameras[cam_id]
                    consecutive_misses = 0
                    continue

                cap = self._open_capture_fast(idx, backend, 7680, 4320, 60, "MJPG")
                if (cap is None or not cap.isOpened()) and backend != cv2.CAP_ANY and not discovered and idx == 0:
                    if cap is not None:
                        cap.release()
                    cap = self._open_capture_fast(idx, cv2.CAP_ANY, 7680, 4320, 60, "MJPG")

                if cap is None or not cap.isOpened():
                    if cap is not None:
                        cap.release()
                    consecutive_misses += 1
                    if discovered and consecutive_misses >= 2:
                        break
                    continue

                consecutive_misses = 0
                try:
                    profiles = self._probe_profiles(cap)
                finally:
                    cap.release()

                name = friendly_names[idx] if idx < len(friendly_names) else f"Camera {idx + 1}"
                best = profiles[0] if profiles else CameraProfile(1280, 720, 30, "MJPG")
                discovered[cam_id] = CameraInfo(
                    id=cam_id,
                    name=name,
                    source_type="local",
                    index=idx,
                    max_width=best.width,
                    max_height=best.height,
                    max_fps=best.fps,
                    preferred_fourcc=best.fourcc,
                    profiles=profiles,
                    active=(cam_id == self._active_id),
                )

            discovered.update(remote_cams)
            self._cameras = discovered

            if self._active_id not in self._cameras:
                # Prefer local camera if available, else first remote camera.
                local_ids = sorted(k for k, v in self._cameras.items() if v.source_type == "local")
                if local_ids:
                    self._active_id = local_ids[0]
                elif self._cameras:
                    self._active_id = next(iter(self._cameras))
                else:
                    self._active_id = None

            for cid, info in self._cameras.items():
                info.active = (cid == self._active_id)

            return list(self._cameras.values())

    @staticmethod
    def _open_capture_fast(
        index: int,
        backend: int,
        width: int,
        height: int,
        fps: int,
        fourcc: str = "MJPG",
    ) -> cv2.VideoCapture | None:
        """Open camera with constructor params in one graph build (~1s vs ~6s per set())."""
        fc_val = cv2.VideoWriter_fourcc(*fourcc[:4].ljust(4))
        params = [
            cv2.CAP_PROP_FOURCC, fc_val,
            cv2.CAP_PROP_FRAME_WIDTH, width,
            cv2.CAP_PROP_FRAME_HEIGHT, height,
            cv2.CAP_PROP_FPS, fps,
        ]
        try:
            cap = cv2.VideoCapture(index, backend, params)
        except Exception:
            cap = cv2.VideoCapture(index, backend)
            if cap.isOpened():
                cap.set(cv2.CAP_PROP_FOURCC, fc_val)
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
                cap.set(cv2.CAP_PROP_FPS, fps)
        if cap.isOpened():
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        return cap

    @staticmethod
    def _probe_profiles(cap: cv2.VideoCapture) -> list[CameraProfile]:
        """Read negotiated max resolution from an already-configured capture and populate standard tiers."""
        aw = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        ah = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        ok, frame = cap.read()
        if ok and frame is not None:
            ah, aw = frame.shape[:2]

        if aw <= 0 or ah <= 0:
            aw, ah = 1280, 720

        raw_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        fps = 60 if raw_fps >= 50 else 30
        fc = _decode_fourcc(cap.get(cv2.CAP_PROP_FOURCC))
        if not fc.strip() or "?" in fc:
            fc = "MJPG"

        found: dict[tuple[int, int], CameraProfile] = {
            (aw, ah): CameraProfile(width=aw, height=ah, fps=fps, fourcc=fc)
        }
        max_pixels = aw * ah
        for tw, th in STANDARD_TIERS:
            if tw <= aw and th <= ah and (tw * th) < max_pixels and (tw, th) not in found:
                found[(tw, th)] = CameraProfile(width=tw, height=th, fps=fps, fourcc="MJPG")

        return sorted(found.values(), key=lambda p: (p.pixels, p.fps), reverse=True)

    def list_cameras(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self._cameras:
                self.discover_cameras()
            return [c.to_dict() for c in self._cameras.values()]

    def get_active_camera_id(self) -> str | None:
        with self._lock:
            return self._active_id

    def register_remote_camera(self, remote_id: str, name: str, width: int = 0, height: int = 0, fps: int = 30) -> CameraInfo:
        cam_id = f"remote:{remote_id}"
        with self._lock:
            info = CameraInfo(
                id=cam_id,
                name=name or f"Remote Camera ({remote_id[:6]})",
                source_type="remote",
                max_width=width,
                max_height=height,
                max_fps=fps,
                preferred_fourcc="WSS-JPEG",
                profiles=[CameraProfile(width, height, fps, "WSS-JPEG")] if width and height else [],
                active=(self._active_id == cam_id),
                connected_at=time.time(),
            )
            self._cameras[cam_id] = info
            if self._active_id is None:
                self._active_id = cam_id
                info.active = True
            return info

    def unregister_remote_camera(self, remote_id: str) -> None:
        cam_id = f"remote:{remote_id}"
        if self._virtual_webcam is not None:
            self._virtual_webcam.clear_source(cam_id)
        with self._lock:
            self._cameras.pop(cam_id, None)
            if self._active_id == cam_id:
                local_ids = sorted(k for k, v in self._cameras.items() if v.source_type == "local")
                next_id = local_ids[0] if local_ids else (next(iter(self._cameras)) if self._cameras else None)
                self._active_id = next_id
                if self._active_id and self._active_id in self._cameras:
                    self._cameras[self._active_id].active = True
                if self._telemetry.camera_id == cam_id:
                    self._telemetry.state = "idle"
                    self._latest_jpeg = None
                    self._latest_raw = None

    def push_remote_frame(self, remote_id: str, jpeg_bytes: bytes, width: int = 0, height: int = 0) -> None:
        cam_id = f"remote:{remote_id}"
        now = time.monotonic()
        cam_fps = 30
        with self._frame_cond:
            cam = self._cameras.get(cam_id)
            if cam:
                cam_fps = cam.max_fps or 30
                if width and height and (cam.max_width != width or cam.max_height != height):
                    cam.max_width = width
                    cam.max_height = height
                    cam.profiles = [CameraProfile(width, height, cam_fps, "WSS-JPEG")]

            should_update_viewer = (self._active_id == cam_id)
            if should_update_viewer:
                self._latest_jpeg = jpeg_bytes
                self._latest_raw = None
                self._latest_seq += 1
                dt_prev = now - self._latest_ts if self._latest_ts else 0.033
                self._latest_ts = now

                inst_fps = 1.0 / max(0.001, dt_prev)
                prev_fps = self._telemetry.measured_fps or inst_fps
                smooth_fps = prev_fps * 0.8 + inst_fps * 0.2

                self._telemetry.camera_id = cam_id
                self._telemetry.camera_name = cam.name if cam else cam_id
                self._telemetry.width = width or (cam.max_width if cam else 0)
                self._telemetry.height = height or (cam.max_height if cam else 0)
                self._telemetry.target_fps = cam_fps
                self._telemetry.measured_fps = round(smooth_fps, 1)
                self._telemetry.fourcc = "REMOTE-HD"
                self._telemetry.frame_seq = self._latest_seq
                self._telemetry.last_frame_bytes = len(jpeg_bytes)
                self._telemetry.bitrate_mbps = round((len(jpeg_bytes) * 8 * smooth_fps) / 1_000_000, 2)
                self._telemetry.state = "streaming"
                self._telemetry.error = None
                self._frame_cond.notify_all()

        # Feed Virtual Webcam directly from phone stream even if no viewer browser tab is open.
        if self._virtual_webcam is not None:
            vmode = self._virtual_webcam.get_source_mode()
            if (
                vmode == "auto_phone"
                or vmode == f"manual:{cam_id}"
                or (vmode == "follow_active" and should_update_viewer)
            ):
                self._virtual_webcam.push_jpeg(cam_id, jpeg_bytes, fps=cam_fps)

    def select_camera(self, camera_id: str, profile: str = "auto_max") -> CameraInfo:
        """Switch exclusive access to a single camera (releasing any previously active camera)."""
        old_thread: threading.Thread | None = None
        with self._lock:
            if not self._cameras:
                self.discover_cameras()
            if camera_id not in self._cameras:
                self.discover_cameras(force_rescan=True)
            if camera_id not in self._cameras:
                raise KeyError(f"Camera {camera_id!r} not found")

            need_restart = (camera_id != self._active_id) or (profile != self._requested_profile)
            if need_restart:
                old_thread = self._begin_stop_capture_locked()
                self._switching = True
                self._active_id = camera_id
                self._requested_profile = profile
                self._latest_jpeg = None
                self._latest_raw = None
                for cid, info in self._cameras.items():
                    info.active = (cid == camera_id)

        try:
            if old_thread is not None and old_thread.is_alive() and old_thread is not threading.current_thread():
                old_thread.join(timeout=3.5)
        finally:
            with self._lock:
                if need_restart:
                    self._switching = False
                cam = self._cameras[camera_id]
                if cam.source_type == "local" and self._viewer_count > 0:
                    self._start_local_capture_locked()
                elif cam.source_type == "remote":
                    self._telemetry.camera_id = cam.id
                    self._telemetry.camera_name = cam.name
                    self._telemetry.state = "streaming" if self._latest_jpeg else "opening"
                return cam

    def ensure_streaming(self) -> None:
        with self._lock:
            self._last_viewer_seen = time.monotonic()
            if self._switching:
                return
            if not self._cameras:
                self.discover_cameras()
            if self._active_id is None:
                return
            cam = self._cameras.get(self._active_id)
            if cam and cam.source_type == "local":
                if self._capture_thread is None or not self._capture_thread.is_alive():
                    self._start_local_capture_locked()

    def register_viewer(self) -> None:
        with self._lock:
            self._viewer_count += 1
            self._last_viewer_seen = time.monotonic()
            self.ensure_streaming()

    def unregister_viewer(self) -> None:
        with self._lock:
            self._viewer_count = max(0, self._viewer_count - 1)
            self._last_viewer_seen = time.monotonic()

    def release_if_idle(self) -> None:
        old_thread: threading.Thread | None = None
        with self._lock:
            if (
                self._viewer_count == 0
                and self._capture_thread is not None
                and self._capture_thread.is_alive()
                and (time.monotonic() - self._last_viewer_seen) >= self._idle_release_sec
            ):
                old_thread = self._begin_stop_capture_locked()
        if old_thread is not None and old_thread.is_alive():
            old_thread.join(timeout=3.5)

    def _start_local_capture_locked(self) -> None:
        if self._active_id is None:
            return
        cam = self._cameras.get(self._active_id)
        if not cam or cam.source_type != "local" or cam.index is None:
            return
        if self._capture_thread is not None and self._capture_thread.is_alive():
            return

        self._stop_capture.clear()
        self._telemetry.camera_id = cam.id
        self._telemetry.camera_name = cam.name
        self._telemetry.state = "opening"
        self._telemetry.error = None

        self._capture_thread = threading.Thread(
            target=self._capture_loop,
            args=(cam, self._requested_profile),
            daemon=True,
        )
        self._capture_thread.start()

    def _begin_stop_capture_locked(self) -> threading.Thread | None:
        self._stop_capture.set()
        thread = self._capture_thread
        self._capture_thread = None
        if self._telemetry.state != "error":
            self._telemetry.state = "idle"
            self._telemetry.measured_fps = 0.0
            self._telemetry.bitrate_mbps = 0.0
        return thread

    def _apply_transform(self, frame: np.ndarray) -> np.ndarray:
        if self._mirror:
            frame = cv2.flip(frame, 1)
        if self._flip:
            frame = cv2.flip(frame, 0)
        if self._rotate == 90:
            frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
        elif self._rotate == 180:
            frame = cv2.rotate(frame, cv2.ROTATE_180)
        elif self._rotate == 270:
            frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
        return frame

    def _resolve_target_mode(self, cam: CameraInfo, profile_key: str) -> tuple[int, int, int, str]:
        target_w = cam.max_width or 7680
        target_h = cam.max_height or 4320
        target_fps = cam.max_fps or 60
        fourcc = "MJPG"
        if profile_key != "auto_max":
            for p in cam.profiles:
                if p.key == profile_key:
                    target_w, target_h, target_fps, fourcc = p.width, p.height, p.fps, p.fourcc
                    break
        return target_w, target_h, target_fps, fourcc

    def _capture_loop(self, cam: CameraInfo, profile_key: str) -> None:
        backend = _capture_backend()
        req_w, req_h, target_fps, req_fc = self._resolve_target_mode(cam, profile_key)
        cap = self._open_capture_fast(cam.index or 0, backend, req_w, req_h, target_fps, req_fc)
        if (cap is None or not cap.isOpened()) and backend != cv2.CAP_ANY:
            if cap is not None:
                cap.release()
            cap = self._open_capture_fast(cam.index or 0, cv2.CAP_ANY, req_w, req_h, target_fps, req_fc)

        if cap is None or not cap.isOpened():
            with self._frame_cond:
                self._telemetry.state = "error"
                self._telemetry.error = f"Could not open camera {cam.name} (index {cam.index})"
                self._frame_cond.notify_all()
            if cap is not None:
                cap.release()
            return

        try:
            with self._lock:
                self._cap = cap
                actual_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or req_w)
                actual_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or req_h)
                actual_fc = _decode_fourcc(cap.get(cv2.CAP_PROP_FOURCC))
                if not actual_fc.strip() or "?" in actual_fc:
                    actual_fc = req_fc
                self._telemetry.width = actual_w
                self._telemetry.height = actual_h
                self._telemetry.target_fps = target_fps
                self._telemetry.fourcc = actual_fc

            # Flush 2 warmup frames so auto-exposure initializes before timing.
            for _ in range(2):
                if self._stop_capture.is_set():
                    break
                cap.read()

            fps_counter = 0
            fps_window_start = time.perf_counter()
            measured_fps = float(target_fps)

            while not self._stop_capture.is_set():
                # Apply any queued hardware control updates inside capture thread (DirectShow thread-safe).
                with self._lock:
                    if self._pending_hw_controls:
                        for name, val in self._pending_hw_controls.items():
                            prop = self._CONTROL_MAP.get(name)
                            if prop is not None:
                                cap.set(prop, float(val))
                        self._pending_hw_controls.clear()
                    jpeg_q = self._jpeg_quality
                    chroma_444 = self._chroma_444

                ok, frame = cap.read()
                if not ok or frame is None:
                    time.sleep(0.02)
                    continue

                frame = self._apply_transform(frame)
                fh, fw = frame.shape[:2]

                t_enc0 = time.perf_counter()
                encode_params = [
                    cv2.IMWRITE_JPEG_QUALITY,
                    jpeg_q,
                    cv2.IMWRITE_JPEG_OPTIMIZE,
                    1,
                ]
                if chroma_444 and hasattr(cv2, "IMWRITE_JPEG_SAMPLING_FACTOR_444"):
                    encode_params.extend([cv2.IMWRITE_JPEG_SAMPLING_FACTOR, cv2.IMWRITE_JPEG_SAMPLING_FACTOR_444])

                ok_enc, buf = cv2.imencode(".jpg", frame, encode_params)
                encode_ms = (time.perf_counter() - t_enc0) * 1000.0
                if not ok_enc:
                    continue

                jpeg_bytes = buf.tobytes()
                fps_counter += 1
                now = time.perf_counter()
                dt_win = now - fps_window_start
                if dt_win >= 1.0:
                    measured_fps = fps_counter / dt_win
                    fps_counter = 0
                    fps_window_start = now

                with self._frame_cond:
                    self._latest_raw = frame
                    self._latest_jpeg = jpeg_bytes
                    self._latest_seq += 1
                    self._latest_ts = time.monotonic()

                    self._telemetry.camera_id = cam.id
                    self._telemetry.camera_name = cam.name
                    self._telemetry.width = fw
                    self._telemetry.height = fh
                    self._telemetry.measured_fps = round(measured_fps, 1)
                    self._telemetry.jpeg_quality = jpeg_q
                    self._telemetry.chroma_444 = chroma_444
                    self._telemetry.frame_seq = self._latest_seq
                    self._telemetry.last_frame_bytes = len(jpeg_bytes)
                    self._telemetry.bitrate_mbps = round((len(jpeg_bytes) * 8 * max(1.0, measured_fps)) / 1_000_000, 2)
                    self._telemetry.encode_ms = round(encode_ms, 1)
                    self._telemetry.state = "streaming"
                    self._telemetry.error = None
                    self._frame_cond.notify_all()

                if self._virtual_webcam is not None:
                    vmode = self._virtual_webcam.get_source_mode()
                    if vmode == "follow_active" or vmode == f"manual:{cam.id}":
                        self._virtual_webcam.push_bgr(cam.id, frame, fps=target_fps)
        finally:
            cap.release()
            with self._lock:
                if self._cap is cap:
                    self._cap = None

    def wait_for_frame(self, last_seq: int, timeout: float = 2.0) -> tuple[int, bytes] | None:
        deadline = time.monotonic() + timeout
        with self._frame_cond:
            while self._latest_seq == last_seq or self._latest_jpeg is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._frame_cond.wait(timeout=remaining)
            return self._latest_seq, self._latest_jpeg

    def capture_snapshot(self, fmt: str = "png") -> tuple[bytes, str]:
        """Return a maximum-quality snapshot (lossless PNG or 100% JPEG) of the active camera."""
        self.ensure_streaming()
        deadline = time.monotonic() + 4.0
        raw_frame: np.ndarray | None = None
        jpeg_frame: bytes | None = None

        with self._frame_cond:
            while self._latest_raw is None and self._latest_jpeg is None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._frame_cond.wait(timeout=rem)
            if self._latest_raw is not None:
                raw_frame = self._latest_raw.copy()
            jpeg_frame = self._latest_jpeg

        if raw_frame is not None:
            if fmt.lower() == "jpg" or fmt.lower() == "jpeg":
                params = [cv2.IMWRITE_JPEG_QUALITY, 100, cv2.IMWRITE_JPEG_OPTIMIZE, 1]
                if hasattr(cv2, "IMWRITE_JPEG_SAMPLING_FACTOR_444"):
                    params.extend([cv2.IMWRITE_JPEG_SAMPLING_FACTOR, cv2.IMWRITE_JPEG_SAMPLING_FACTOR_444])
                ok, buf = cv2.imencode(".jpg", raw_frame, params)
                if ok:
                    return buf.tobytes(), "image/jpeg"
            ok, buf = cv2.imencode(".png", raw_frame, [cv2.IMWRITE_PNG_COMPRESSION, 3])
            if ok:
                return buf.tobytes(), "image/png"

        if jpeg_frame is not None:
            return jpeg_frame, "image/jpeg"

        raise RuntimeError("No frame available from active camera")

    def update_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        switch_target: tuple[str, str] | None = None
        with self._lock:
            if "jpeg_quality" in settings:
                self._jpeg_quality = max(50, min(100, int(settings["jpeg_quality"])))
                self._telemetry.jpeg_quality = self._jpeg_quality
            if "chroma_444" in settings:
                self._chroma_444 = bool(settings["chroma_444"])
                self._telemetry.chroma_444 = self._chroma_444
            if "mirror" in settings:
                self._mirror = bool(settings["mirror"])
            if "flip" in settings:
                self._flip = bool(settings["flip"])
            if "rotate" in settings:
                rot = int(settings["rotate"])
                if rot in (0, 90, 180, 270):
                    self._rotate = rot

            if "profile" in settings and self._active_id:
                new_prof = str(settings["profile"])
                if new_prof != self._requested_profile:
                    switch_target = (self._active_id, new_prof)

            hw = settings.get("hardware")
            if isinstance(hw, dict):
                for k, v in hw.items():
                    if k in self._CONTROL_MAP:
                        self._pending_hw_controls[k] = float(v)

        if switch_target is not None:
            self.select_camera(switch_target[0], profile=switch_target[1])

        return self.get_status()

    def get_hardware_controls(self) -> dict[str, float | None]:
        with self._lock:
            if self._cap is None or not self._cap.isOpened():
                return {}
            out: dict[str, float | None] = {}
            for name, prop in self._CONTROL_MAP.items():
                try:
                    val = float(self._cap.get(prop))
                    out[name] = round(val, 2) if val == val else None
                except Exception:
                    out[name] = None
            return out

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active_camera_id": self._active_id,
                "requested_profile": self._requested_profile,
                "jpeg_quality": self._jpeg_quality,
                "chroma_444": self._chroma_444,
                "mirror": self._mirror,
                "flip": self._flip,
                "rotate": self._rotate,
                "viewer_count": self._viewer_count,
                "telemetry": self._telemetry.to_dict(),
                "cameras": [c.to_dict() for c in self._cameras.values()],
                "virtual_webcam": self._virtual_webcam.get_status().to_dict() if self._virtual_webcam else None,
            }

    def shutdown(self) -> None:
        old_thread: threading.Thread | None = None
        with self._lock:
            old_thread = self._begin_stop_capture_locked()
        if old_thread is not None and old_thread.is_alive():
            old_thread.join(timeout=3.5)
        if self._virtual_webcam is not None:
            self._virtual_webcam.stop()
