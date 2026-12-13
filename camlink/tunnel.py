"""Cross-network HTTPS tunnel manager (Cloudflare Quick Tunnel with auto-locate/setup)."""

from __future__ import annotations

import platform
import re
import shutil
import stat
import subprocess
import tarfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

_TRYCF_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")


@dataclass
class TunnelStatus:
    enabled: bool = False
    state: str = "stopped"  # stopped | downloading | starting | running | error
    provider: str = "cloudflared"
    url: str | None = None
    error: str | None = None
    binary_path: str | None = None


def _binary_name() -> str:
    return "cloudflared.exe" if platform.system() == "Windows" else "cloudflared"


def _download_spec() -> tuple[str, bool]:
    """Return (download_url, is_tgz) for the current OS/arch."""
    sys_name = platform.system()
    arch = platform.machine().lower()
    if sys_name == "Windows":
        if "arm" in arch or "aarch64" in arch:
            return "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-arm64.exe", False
        return "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe", False
    if sys_name == "Darwin":
        if "arm" in arch or "aarch64" in arch:
            return "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-darwin-arm64.tgz", True
        return "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-darwin-amd64.tgz", True
    if "aarch64" in arch or "arm64" in arch:
        return "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64", False
    return "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64", False


def find_cloudflared(bin_dir: Path) -> Path | None:
    local_bin = bin_dir / _binary_name()
    if local_bin.exists() and local_bin.stat().st_size > 1_000_000:
        return local_bin
    on_path = shutil.which("cloudflared")
    if on_path:
        return Path(on_path)
    if platform.system() == "Windows":
        for candidate in (
            Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe"),
            Path(r"C:\Program Files\cloudflared\cloudflared.exe"),
        ):
            if candidate.exists():
                return candidate
    return None


def download_cloudflared(bin_dir: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / _binary_name()
    url, is_tgz = _download_spec()
    tmp_path = bin_dir / ("cloudflared.download.tmp")

    with httpx.Client(follow_redirects=True, timeout=120.0) as client:
        with client.stream("GET", url) as resp:
            resp.raise_for_status()
            with tmp_path.open("wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=131072):
                    if chunk:
                        fh.write(chunk)

    if is_tgz:
        with tarfile.open(tmp_path, "r:gz") as tf:
            for member in tf.getmembers():
                if member.name.endswith("cloudflared"):
                    extracted = tf.extractfile(member)
                    if extracted is not None:
                        target.write_bytes(extracted.read())
                        break
        tmp_path.unlink(missing_ok=True)
    else:
        tmp_path.replace(target)

    if platform.system() != "Windows":
        target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return target


class TunnelManager:
    """Runs and supervises a Cloudflare Quick Tunnel targeting the local HTTPS server."""

    def __init__(self, bin_dir: Path, target_port: int, auto_download: bool = True) -> None:
        self.bin_dir = Path(bin_dir)
        self.target_port = target_port
        self.auto_download = auto_download
        self.status = TunnelStatus()
        self._proc: subprocess.Popen[str] | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._ready_event = threading.Event()

    def start(self, wait_seconds: float = 18.0) -> TunnelStatus:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                return self.status
            self._stop_event.clear()
            self._ready_event.clear()
            self.status.enabled = True
            self.status.error = None
            self.status.url = None

            exe = find_cloudflared(self.bin_dir)
            if exe is None:
                if not self.auto_download:
                    self.status.state = "error"
                    self.status.error = "cloudflared not found and auto-download disabled"
                    return self.status
                self.status.state = "downloading"
                try:
                    exe = download_cloudflared(self.bin_dir)
                except Exception as exc:
                    self.status.state = "error"
                    self.status.error = f"Failed to download cloudflared: {exc}"
                    return self.status

            self.status.binary_path = str(exe)
            self.status.state = "starting"

            cmd = [
                str(exe),
                "tunnel",
                "--no-autoupdate",
                "--url",
                f"https://127.0.0.1:{self.target_port}",
                "--no-tls-verify",
            ]
            creation_flags = subprocess.CREATE_NO_WINDOW if platform.system() == "Windows" else 0
            try:
                self._proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=creation_flags,
                )
            except Exception as exc:
                self.status.state = "error"
                self.status.error = f"Failed to launch cloudflared: {exc}"
                return self.status

            self._thread = threading.Thread(target=self._read_loop, daemon=True)
            self._thread.start()

        if wait_seconds > 0:
            self._ready_event.wait(timeout=wait_seconds)
        return self.status

    def _read_loop(self) -> None:
        proc = self._proc
        if not proc or not proc.stdout:
            return
        recent_lines: list[str] = []
        try:
            for line in proc.stdout:
                if self._stop_event.is_set():
                    break
                clean = line.strip()
                if clean:
                    recent_lines.append(clean)
                    if len(recent_lines) > 15:
                        recent_lines.pop(0)
                match = _TRYCF_RE.search(line)
                if match:
                    self.status.url = match.group(0)
                    self.status.state = "running"
                    self.status.error = None
                    self._ready_event.set()
        except Exception as exc:
            if not self._stop_event.is_set():
                self.status.error = str(exc)
        finally:
            if not self._stop_event.is_set():
                self.status.state = "error"
                self.status.url = None
                if not self.status.error:
                    tail = " | ".join(recent_lines[-3:]) if recent_lines else "tunnel exited unexpectedly"
                    self.status.error = tail
                self._ready_event.set()

    def stop(self) -> None:
        with self._lock:
            self._stop_event.set()
            proc = self._proc
            self._proc = None
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                    for _ in range(20):
                        if proc.poll() is not None:
                            break
                        time.sleep(0.1)
                    if proc.poll() is None:
                        proc.kill()
                except Exception:
                    pass
            self.status.enabled = False
            self.status.state = "stopped"
            self.status.url = None
            self._ready_event.set()
