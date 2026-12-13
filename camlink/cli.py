"""CLI entrypoint for CamLink HTTPS cross-network camera tool."""

from __future__ import annotations

import argparse
import sys
import webbrowser
from pathlib import Path

import uvicorn

from .auth import AuthManager
from .camera_manager import CameraManager
from .certs import ensure_certificates
from .config import AppConfig
from .network import analyze_network
from .qr import qr_ascii
from .server import build_access_links, create_app
from .tunnel import TunnelManager
from .virtual_cam import VirtualWebcamBridge


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="camlink",
        description="CamLink — Access any device camera at maximum quality via HTTPS across any network.",
    )
    parser.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8443, help="HTTPS port (default: 8443)")
    parser.add_argument("--camera", default=None, help="Default camera ID (e.g. local:0)")
    parser.add_argument("--quality", type=int, default=96, help="JPEG streaming quality 50-100 (default: 96)")
    parser.add_argument("--no-444", action="store_true", help="Disable 4:4:4 full chroma subsampling")
    parser.add_argument("--no-upnp", action="store_true", help="Disable automatic UPnP router port mapping")
    parser.add_argument("--no-tunnel", action="store_true", help="Disable global cross-network HTTPS tunnel")
    parser.add_argument("--no-webcam", action="store_true", help="Disable virtual webcam output (OBS Virtual Camera)")
    parser.add_argument(
        "--no-tunnel-download",
        action="store_true",
        help="Do not auto-download cloudflared if missing",
    )
    parser.add_argument("--pin", default="", help="Custom 6+ digit access PIN")
    parser.add_argument("--no-auth", action="store_true", help="Disable PIN/token protection (not recommended publicly)")
    parser.add_argument("--open", action="store_true", help="Open local dashboard in default browser on startup")
    parser.add_argument("--data-dir", default=None, help="Directory for certificates, tunnel binary, and state")
    return parser.parse_args(argv)


def _print_banner(
    config: AppConfig,
    links: list[dict],
    net_summary,
    cameras: list,
    tunnel_status,
    webcam_status=None,
) -> None:
    line = "=" * 72
    print(f"\n{line}")
    print("  CamLink Pro — Cross-Network Max-Quality HTTPS Camera & Phone Webcam")
    print(line)

    if webcam_status is not None:
        if webcam_status.available and webcam_status.enabled:
            print(f"\nVirtual Webcam Output: READY ({webcam_status.device_name or 'OBS Virtual Camera'})")
            print("  Open Zoom / Meet / Teams / Discord / Windows Camera -> select 'OBS Virtual Camera'.")
        else:
            print(f"\nVirtual Webcam Output: UNAVAILABLE ({webcam_status.error or 'disabled'})")

    if cameras:
        print("\nDetected Local Cameras:")
        for cam in cameras:
            marker = "*" if cam.active else " "
            res = f"{cam.max_width}x{cam.max_height} @ {cam.max_fps}fps ({cam.preferred_fourcc})"
            print(f"  [{marker}] {cam.id:<10} {cam.name}  — Max: {res}")
    else:
        print("\nDetected Local Cameras: None (use your phone via the Phone-as-Webcam link below!)")

    print("\nHTTPS Access Links:")
    for item in links:
        if item["scope"] == "local":
            continue
        print(f"  • {item['label']}:")
        print(f"      Viewer URL      : {item['url']}")
        if config.require_auth:
            print(f"      1-Click Viewer  : {item['magic_url']}")
        print(f"      Phone-as-Webcam : {item['publish_magic_url'] if config.require_auth else item['publish_url']}")
        print(f"      Note            : {item['reachable_hint']}")

    print(f"\n  • Localhost Preview : https://127.0.0.1:{config.port}")
    if config.require_auth:
        print(f"\nAccess Security: ENABLED")
        print(f"  PIN Code   : {config.pin}")
        print(f"  Access Key : {config.access_token}")
        print("  (Enter the PIN when visiting a bare https://<ip>:<port> URL, or scan the QR code.)")
    else:
        print("\nAccess Security: DISABLED (--no-auth)")

    print(f"\nNetwork Diagnosis ({net_summary.nat_mode}):")
    print(f"  {net_summary.nat_note}")
    if net_summary.firewall_note:
        print(f"  Firewall tip: {net_summary.firewall_note}")
    if tunnel_status and tunnel_status.error:
        print(f"  Tunnel notice: {tunnel_status.error}")

    # Print QR code for Phone-as-Webcam on the best cross-network link
    preferred = next((l for l in links if l["scope"] == "global"), None) or next(
        (l for l in links if l["scope"] in ("wan", "mesh", "lan")), None
    )
    if preferred:
        pub_target = preferred.get("publish_magic_url") or preferred.get("publish_url")
        if pub_target:
            print(f"\nScan QR on Phone to Use Phone as External Webcam ({preferred['label']}):")
            try:
                print(qr_ascii(pub_target, border=2))
            except Exception:
                pass
    print(f"{line}\n")


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except Exception:
            pass
    args = parse_args(argv)
    kwargs = {
        "host": args.host,
        "port": args.port,
        "enable_upnp": not args.no_upnp,
        "enable_tunnel": not args.no_tunnel,
        "enable_webcam": not args.no_webcam,
        "auto_download_tunnel": not args.no_tunnel_download,
        "require_auth": not args.no_auth,
        "pin": args.pin,
        "default_camera_id": args.camera,
        "jpeg_quality": args.quality,
        "chroma_444": not args.no_444,
        "open_browser": args.open,
    }
    if args.data_dir:
        kwargs["data_dir"] = Path(args.data_dir)
    config = AppConfig(**kwargs)

    print("1/4 Discovering cameras & initializing virtual webcam...")
    virtual_webcam = VirtualWebcamBridge(enabled=config.enable_webcam)
    cam_mgr = CameraManager(
        jpeg_quality=config.jpeg_quality,
        chroma_444=config.chroma_444,
        virtual_webcam=virtual_webcam,
    )
    cameras = cam_mgr.discover_cameras()
    if config.default_camera_id and any(c.id == config.default_camera_id for c in cameras):
        cam_mgr.select_camera(config.default_camera_id)

    print("2/4 Inspecting network topology & UPnP port forwarding...")
    net_summary, upnp_mgr = analyze_network(config.port, enable_upnp=config.enable_upnp)

    print("3/4 Generating dynamic multi-SAN HTTPS certificates...")
    cert_paths = ensure_certificates(config.certs_dir, ip_addresses=net_summary.all_cert_ips())

    tunnel_mgr = TunnelManager(
        bin_dir=config.bin_dir,
        target_port=config.port,
        auto_download=config.auto_download_tunnel,
    )
    tunnel_status = None
    if config.enable_tunnel:
        print("4/4 Establishing cross-network global HTTPS tunnel (cloudflared)...")
        tunnel_status = tunnel_mgr.start(wait_seconds=22.0)
    else:
        print("4/4 Global HTTPS tunnel skipped (--no-tunnel).")

    auth_mgr = AuthManager(
        pin=config.pin,
        access_token=config.access_token,
        session_secret=config.session_secret,
        require_auth=config.require_auth,
    )

    app = create_app(
        config=config,
        camera_manager=cam_mgr,
        auth_manager=auth_mgr,
        network_summary=net_summary,
        upnp_manager=upnp_mgr,
        tunnel_manager=tunnel_mgr,
        certs_paths=cert_paths,
    )

    tunnel_url = tunnel_status.url if tunnel_status and tunnel_status.state == "running" else None
    links = build_access_links(config, net_summary, tunnel_url)
    _print_banner(config, links, net_summary, cameras, tunnel_status, virtual_webcam.get_status())

    if config.open_browser:
        local_url = f"https://127.0.0.1:{config.port}"
        if config.require_auth:
            local_url += f"/?key={config.access_token}"
        webbrowser.open(local_url)

    uvicorn.run(
        app,
        host=config.host,
        port=config.port,
        ssl_keyfile=str(cert_paths["server_key"]),
        ssl_certfile=str(cert_paths["server_cert"]),
        log_level="warning",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
