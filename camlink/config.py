"""Configuration and runtime settings for CamLink."""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path


def _default_data_dir() -> Path:
    return Path(__file__).resolve().parent.parent / ".camlink_data"


@dataclass
class AppConfig:
    host: str = "0.0.0.0"
    port: int = 8443
    data_dir: Path = field(default_factory=_default_data_dir)
    enable_upnp: bool = True
    enable_tunnel: bool = True
    enable_webcam: bool = True
    auto_download_tunnel: bool = True
    require_auth: bool = True
    pin: str = ""
    access_token: str = ""
    session_secret: str = ""
    default_camera_id: str | None = None
    jpeg_quality: int = 96
    chroma_444: bool = True
    open_browser: bool = False

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir)
        self.certs_dir.mkdir(parents=True, exist_ok=True)
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self._load_or_init_secrets()

    @property
    def certs_dir(self) -> Path:
        return self.data_dir / "certs"

    @property
    def bin_dir(self) -> Path:
        return self.data_dir / "bin"

    @property
    def state_file(self) -> Path:
        return self.data_dir / "auth_state.json"

    def _load_or_init_secrets(self) -> None:
        """Persist PIN/token across restarts unless overridden via CLI/env."""
        stored: dict[str, str] = {}
        if self.state_file.exists():
            try:
                stored = json.loads(self.state_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                stored = {}

        if not self.pin:
            self.pin = os.environ.get("CAMLINK_PIN") or stored.get("pin") or f"{secrets.randbelow(900000) + 100000}"
        if not self.access_token:
            self.access_token = os.environ.get("CAMLINK_TOKEN") or stored.get("access_token") or secrets.token_urlsafe(18)
        if not self.session_secret:
            self.session_secret = stored.get("session_secret") or secrets.token_hex(32)

        payload = {
            "pin": self.pin,
            "access_token": self.access_token,
            "session_secret": self.session_secret,
        }
        try:
            self.state_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except OSError:
            pass

    def regenerate_credentials(self) -> tuple[str, str]:
        self.pin = f"{secrets.randbelow(900000) + 100000}"
        self.access_token = secrets.token_urlsafe(18)
        self.session_secret = secrets.token_hex(32)
        payload = {
            "pin": self.pin,
            "access_token": self.access_token,
            "session_secret": self.session_secret,
        }
        self.state_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return self.pin, self.access_token
