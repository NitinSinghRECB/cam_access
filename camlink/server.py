"""FastAPI HTTPS server for CamLink camera streaming, control, network links, and remote publishing."""

from __future__ import annotations

import asyncio
import json
import secrets
import struct
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .auth import SESSION_COOKIE_NAME, SESSION_TTL_SECONDS, AuthManager
from .camera_manager import CameraManager
from .config import AppConfig
from .network import NetworkSummary, UPnPManager
from .qr import qr_svg
from .tunnel import TunnelManager

STATIC_DIR = Path(__file__).resolve().parent / "static"


class LoginPayload(BaseModel):
    pin: str = ""
    token: str = ""


class SelectCameraPayload(BaseModel):
    camera_id: str
    profile: str = "auto_max"


class TunnelTogglePayload(BaseModel):
    enabled: bool


class WebcamConfigPayload(BaseModel):
    enabled: bool | None = None
    source_mode: str | None = None


class CreateInvitePayload(BaseModel):
    label: str = "Phone Camera"


class RemoteControlPayload(BaseModel):
    action: str
    facing: str | None = None
    device_id: str | None = None
    mode: str | None = None
    torch: bool | None = None
    quality: float | None = None


def _with_key(base_url: str, token: str, require_auth: bool) -> str:
    if not require_auth:
        return base_url
    sep = "&" if "?" in base_url else "?"
    return f"{base_url}{sep}key={token}"


def build_access_links(
    config: AppConfig,
    net: NetworkSummary,
    tunnel_url: str | None,
) -> list[dict[str, Any]]:
    links: list[dict[str, Any]] = []
    port = config.port
    token = config.access_token
    auth_on = config.require_auth

    if tunnel_url:
        magic = _with_key(tunnel_url, token, auth_on)
        pub_url = f"{tunnel_url}/publish"
        pub_magic = _with_key(pub_url, token, auth_on)
        links.append(
            {
                "id": "global_tunnel",
                "label": "Global Cross-Network HTTPS (Recommended for Any Network / 5G)",
                "scope": "global",
                "reachable_hint": "Works behind CGNAT, campus/office NAT, and mobile data with trusted HTTPS.",
                "url": tunnel_url,
                "magic_url": magic,
                "publish_url": pub_url,
                "publish_magic_url": pub_magic,
                "qr_svg": qr_svg(magic, box_size=5, border=2),
                "publish_qr_svg": qr_svg(pub_magic, box_size=5, border=2),
            }
        )

    if net.public_ipv4:
        base = f"https://{net.public_ipv4}:{port}"
        magic = _with_key(base, token, auth_on)
        pub_url = f"{base}/publish"
        pub_magic = _with_key(pub_url, token, auth_on)
        if net.nat_mode == "direct_public":
            hint = "Direct public IP reachable via UPnP port mapping."
        elif net.nat_mode == "double_nat_or_cgnat":
            hint = "Blocked by upstream NAT/CGNAT on current network; works only if upstream router forwards port."
        else:
            hint = f"Requires router port-forward TCP {port} -> {net.lan_ipv4[0] if net.lan_ipv4 else 'this PC'}."
        links.append(
            {
                "id": "public_ipv4",
                "label": "Public IPv4 HTTPS Link",
                "scope": "wan",
                "reachable_hint": hint,
                "url": base,
                "magic_url": magic,
                "publish_url": pub_url,
                "publish_magic_url": pub_magic,
                "qr_svg": qr_svg(magic, box_size=5, border=2),
                "publish_qr_svg": qr_svg(pub_magic, box_size=5, border=2),
            }
        )

    if net.public_ipv6:
        base = f"https://[{net.public_ipv6}]:{port}"
        magic = _with_key(base, token, auth_on)
        pub_url = f"{base}/publish"
        pub_magic = _with_key(pub_url, token, auth_on)
        links.append(
            {
                "id": "public_ipv6",
                "label": "Global IPv6 HTTPS Link",
                "scope": "wan6",
                "reachable_hint": "Direct IPv6 address (works across IPv6-enabled networks if firewall allows).",
                "url": base,
                "magic_url": magic,
                "publish_url": pub_url,
                "publish_magic_url": pub_magic,
                "qr_svg": qr_svg(magic, box_size=5, border=2),
                "publish_qr_svg": qr_svg(pub_magic, box_size=5, border=2),
            }
        )

    if net.upnp.external_ip and net.upnp.external_ip != net.public_ipv4:
        base = f"https://{net.upnp.external_ip}:{port}"
        magic = _with_key(base, token, auth_on)
        pub_url = f"{base}/publish"
        pub_magic = _with_key(pub_url, token, auth_on)
        links.append(
            {
                "id": "upnp_wan",
                "label": "Router WAN IP HTTPS Link (Upstream Subnet)",
                "scope": "upstream",
                "reachable_hint": "Reachable from devices on the upstream router subnet via UPnP.",
                "url": base,
                "magic_url": magic,
                "publish_url": pub_url,
                "publish_magic_url": pub_magic,
                "qr_svg": qr_svg(magic, box_size=5, border=2),
                "publish_qr_svg": qr_svg(pub_magic, box_size=5, border=2),
            }
        )

    for mesh_ip in net.mesh_ipv4:
        base = f"https://{mesh_ip}:{port}"
        magic = _with_key(base, token, auth_on)
        pub_url = f"{base}/publish"
        pub_magic = _with_key(pub_url, token, auth_on)
        links.append(
            {
                "id": f"mesh_{mesh_ip}",
                "label": "VPN / Mesh IP HTTPS Link (Tailscale / Overlay)",
                "scope": "mesh",
                "reachable_hint": "Works across any networks connected to your mesh VPN.",
                "url": base,
                "magic_url": magic,
                "publish_url": pub_url,
                "publish_magic_url": pub_magic,
                "qr_svg": qr_svg(magic, box_size=5, border=2),
                "publish_qr_svg": qr_svg(pub_magic, box_size=5, border=2),
            }
        )

    for idx, lan_ip in enumerate(net.lan_ipv4):
        base = f"https://{lan_ip}:{port}"
        magic = _with_key(base, token, auth_on)
        pub_url = f"{base}/publish"
        pub_magic = _with_key(pub_url, token, auth_on)
        links.append(
            {
                "id": f"lan_{idx}",
                "label": "Local Wi-Fi / LAN HTTPS Link" if idx == 0 else f"Secondary LAN HTTPS Link ({lan_ip})",
                "scope": "lan",
                "reachable_hint": "Ultra-low-latency direct link for devices on the same Wi-Fi/LAN.",
                "url": base,
                "magic_url": magic,
                "publish_url": pub_url,
                "publish_magic_url": pub_magic,
                "qr_svg": qr_svg(magic, box_size=5, border=2),
                "publish_qr_svg": qr_svg(pub_magic, box_size=5, border=2),
            }
        )

    local_base = f"https://127.0.0.1:{port}"
    local_pub = f"{local_base}/publish"
    links.append(
        {
            "id": "localhost",
            "label": "This Computer (Localhost)",
            "scope": "local",
            "reachable_hint": "Local loopback preview on this device.",
            "url": local_base,
            "magic_url": _with_key(local_base, token, auth_on),
            "publish_url": local_pub,
            "publish_magic_url": _with_key(local_pub, token, auth_on),
            "qr_svg": "",
            "publish_qr_svg": "",
        }
    )
    return links


def create_app(
    config: AppConfig,
    camera_manager: CameraManager,
    auth_manager: AuthManager,
    network_summary: NetworkSummary,
    upnp_manager: UPnPManager | None = None,
    tunnel_manager: TunnelManager | None = None,
    certs_paths: dict[str, Path] | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        stop_reaper = asyncio.Event()

        async def _idle_reaper() -> None:
            while not stop_reaper.is_set():
                await asyncio.sleep(3.0)
                await asyncio.to_thread(camera_manager.release_if_idle)

        reaper_task = asyncio.create_task(_idle_reaper())
        try:
            yield
        finally:
            stop_reaper.set()
            reaper_task.cancel()
            try:
                await reaper_task
            except asyncio.CancelledError:
                pass
            camera_manager.shutdown()
            if tunnel_manager:
                tunnel_manager.stop()
            if upnp_manager:
                upnp_manager.unmap_port()

    app = FastAPI(title="CamLink HTTPS Camera Server", version="1.0.0", lifespan=lifespan)
    app.state.config = config
    app.state.camera_manager = camera_manager
    app.state.auth_manager = auth_manager
    app.state.network_summary = network_summary
    app.state.upnp_manager = upnp_manager
    app.state.tunnel_manager = tunnel_manager
    app.state.certs_paths = certs_paths or {}

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def _require_http_auth(request: Request) -> None:
        if not auth_manager.is_request_authorized(request.cookies, request.headers, request.query_params):
            raise HTTPException(status_code=401, detail="Authentication required")

    def _set_session_cookie(resp: Response) -> None:
        cookie_val = auth_manager.create_session_cookie()
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=cookie_val,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            secure=True,
            samesite="lax",
            path="/",
        )

    @app.get("/", response_model=None)
    async def index_page(request: Request, key: str | None = Query(default=None)):
        if key and auth_manager.verify_pin_or_token(key):
            resp = RedirectResponse(url="/", status_code=302)
            _set_session_cookie(resp)
            return resp
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/publish", response_model=None)
    @app.get("/cam", response_model=None)
    async def publish_page(request: Request, key: str | None = Query(default=None)):
        if key and auth_manager.verify_invite(key):
            resp = RedirectResponse(url="/publish", status_code=302)
            _set_session_cookie(resp)
            return resp
        return FileResponse(STATIC_DIR / "publish.html")

    @app.get("/c/{invite_token}", response_model=None)
    async def invite_landing(invite_token: str):
        if auth_manager.verify_invite(invite_token):
            resp = RedirectResponse(url="/publish", status_code=302)
            _set_session_cookie(resp)
            return resp
        return RedirectResponse(url="/publish", status_code=302)

    @app.get("/ca.crt")
    async def download_ca_cert():
        ca_path = app.state.certs_paths.get("ca_cert") or (config.certs_dir / "ca.crt")
        if not ca_path or not Path(ca_path).exists():
            raise HTTPException(status_code=404, detail="CA certificate not found")
        return FileResponse(
            path=str(ca_path),
            media_type="application/x-x509-ca-cert",
            filename="camlink-ca.crt",
        )

    @app.get("/api/health")
    async def health():
        return {"ok": True, "version": "1.0.0"}

    @app.get("/api/auth/status")
    async def auth_status(request: Request):
        authorized = auth_manager.is_request_authorized(request.cookies, request.headers, request.query_params)
        return {
            "authorized": authorized,
            "require_auth": auth_manager.require_auth,
        }

    @app.post("/api/auth/login")
    async def auth_login(payload: LoginPayload, request: Request):
        peer_host = request.client.host if request.client else None
        client_key = auth_manager.client_key_from_headers(peer_host, request.headers)
        locked, retry_after = auth_manager.is_locked_out(client_key)
        if locked:
            return JSONResponse(
                status_code=429,
                content={"detail": f"Too many invalid attempts. Retry in {retry_after}s.", "retry_after": retry_after},
            )

        candidate = payload.pin or payload.token
        if not auth_manager.verify_pin_or_token(candidate):
            now_locked, lock_sec = auth_manager.record_failure(client_key)
            if now_locked:
                return JSONResponse(
                    status_code=429,
                    content={"detail": f"Too many invalid attempts. Retry in {lock_sec}s.", "retry_after": lock_sec},
                )
            raise HTTPException(status_code=401, detail="Invalid PIN or access key")

        auth_manager.clear_failures(client_key)
        resp = JSONResponse({"authorized": True})
        _set_session_cookie(resp)
        return resp

    @app.post("/api/auth/logout")
    async def auth_logout():
        resp = JSONResponse({"authorized": False})
        resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
        return resp

    @app.get("/api/cameras")
    async def get_cameras(request: Request, rescan: bool = False):
        _require_http_auth(request)
        cams = await asyncio.to_thread(camera_manager.discover_cameras, rescan)
        return {
            "active_camera_id": camera_manager.get_active_camera_id(),
            "cameras": [c.to_dict() for c in cams],
        }

    @app.post("/api/cameras/select")
    async def select_camera(payload: SelectCameraPayload, request: Request):
        _require_http_auth(request)
        try:
            cam = await asyncio.to_thread(camera_manager.select_camera, payload.camera_id, payload.profile)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"selected": cam.to_dict(), "status": camera_manager.get_status()}

    @app.get("/api/status")
    async def get_status(request: Request):
        _require_http_auth(request)
        status = camera_manager.get_status()
        status["hardware_controls"] = await asyncio.to_thread(camera_manager.get_hardware_controls)
        return status

    @app.post("/api/settings")
    async def update_settings(request: Request):
        _require_http_auth(request)
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Expected JSON object")
        status = await asyncio.to_thread(camera_manager.update_settings, body)
        status["hardware_controls"] = await asyncio.to_thread(camera_manager.get_hardware_controls)
        return status

    @app.get("/api/snapshot")
    async def snapshot(request: Request, format: str = "png"):
        _require_http_auth(request)
        try:
            data, mime = await asyncio.to_thread(camera_manager.capture_snapshot, format)
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        ext = "jpg" if mime == "image/jpeg" else "png"
        ts = int(time.time())
        return Response(
            content=data,
            media_type=mime,
            headers={
                "Content-Disposition": f'attachment; filename="camlink-snapshot-{ts}.{ext}"',
                "Cache-Control": "no-store",
            },
        )

    @app.get("/api/network")
    async def network_info(request: Request):
        _require_http_auth(request)
        t_status = tunnel_manager.status if tunnel_manager else None
        tunnel_url = t_status.url if t_status and t_status.state == "running" else None
        links = build_access_links(config, network_summary, tunnel_url)
        return {
            "nat_mode": network_summary.nat_mode,
            "nat_note": network_summary.nat_note,
            "firewall_note": network_summary.firewall_note,
            "public_ipv4": network_summary.public_ipv4,
            "public_ipv6": network_summary.public_ipv6,
            "lan_ipv4": network_summary.lan_ipv4,
            "mesh_ipv4": network_summary.mesh_ipv4,
            "upnp": {
                "supported": network_summary.upnp.supported,
                "mapped": network_summary.upnp.mapped,
                "gateway_name": network_summary.upnp.gateway_name,
                "external_ip": network_summary.upnp.external_ip,
                "external_port": network_summary.upnp.external_port,
                "error": network_summary.upnp.error,
            },
            "tunnel": {
                "available": tunnel_manager is not None,
                "enabled": t_status.enabled if t_status else False,
                "state": t_status.state if t_status else "stopped",
                "url": t_status.url if t_status else None,
                "error": t_status.error if t_status else None,
            },
            "links": links,
            "pin": config.pin if config.require_auth else None,
        }

    @app.get("/api/webcam")
    async def webcam_status(request: Request):
        _require_http_auth(request)
        vw = getattr(camera_manager, "_virtual_webcam", None)
        if vw is None:
            return {"available": False, "enabled": False, "running": False, "error": "Virtual webcam disabled"}
        return vw.get_status().to_dict()

    @app.post("/api/webcam/configure")
    async def webcam_configure(payload: WebcamConfigPayload, request: Request):
        _require_http_auth(request)
        vw = getattr(camera_manager, "_virtual_webcam", None)
        if vw is None:
            raise HTTPException(status_code=400, detail="Virtual webcam bridge is not initialized")
        if payload.source_mode is not None:
            await asyncio.to_thread(vw.set_source_mode, payload.source_mode)
        if payload.enabled is not None:
            await asyncio.to_thread(vw.set_enabled, payload.enabled)
        return vw.get_status().to_dict()

    @app.post("/api/invites")
    async def create_invite_link(payload: CreateInvitePayload, request: Request):
        _require_http_auth(request)
        invite = auth_manager.create_invite(payload.label)
        tok = str(invite["id"])

        t_status = tunnel_manager.status if tunnel_manager else None
        tunnel_url = t_status.url if t_status and t_status.state == "running" else None

        urls: list[dict[str, Any]] = []
        if tunnel_url:
            u = f"{tunnel_url}/c/{tok}"
            urls.append({"scope": "global", "label": "Cross-Network (5G / Any Wi-Fi)", "url": u, "qr_svg": qr_svg(u, box_size=5, border=2)})
        if network_summary.public_ipv4:
            u = f"https://{network_summary.public_ipv4}:{config.port}/c/{tok}"
            urls.append({"scope": "wan", "label": "Public IPv4 HTTPS", "url": u, "qr_svg": qr_svg(u, box_size=5, border=2)})
        if network_summary.upnp.external_ip and network_summary.upnp.external_ip != network_summary.public_ipv4:
            u = f"https://{network_summary.upnp.external_ip}:{config.port}/c/{tok}"
            urls.append({"scope": "upstream", "label": "Router WAN IP", "url": u, "qr_svg": ""})
        for lan_ip in network_summary.lan_ipv4:
            u = f"https://{lan_ip}:{config.port}/c/{tok}"
            urls.append({"scope": "lan", "label": f"Same Wi-Fi ({lan_ip})", "url": u, "qr_svg": qr_svg(u, box_size=5, border=2)})

        primary = urls[0]["url"] if urls else f"https://127.0.0.1:{config.port}/c/{tok}"
        return {
            "invite": invite,
            "primary_url": primary,
            "primary_qr_svg": urls[0]["qr_svg"] if urls else qr_svg(primary, box_size=5, border=2),
            "urls": urls,
        }

    @app.get("/api/invites")
    async def list_invite_links(request: Request):
        _require_http_auth(request)
        return {"invites": auth_manager.list_invites()}

    @app.delete("/api/invites/{invite_id}")
    async def delete_invite_link(invite_id: str, request: Request):
        _require_http_auth(request)
        ok = auth_manager.revoke_invite(invite_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Invite link not found")
        return {"revoked": True, "id": invite_id}

    @app.post("/api/remote/{camera_id}/control")
    async def control_remote_camera(camera_id: str, payload: RemoteControlPayload, request: Request):
        _require_http_auth(request)
        cmd = payload.model_dump(exclude_none=True)
        sent = camera_manager.send_remote_command(camera_id, cmd)
        if not sent:
            raise HTTPException(status_code=404, detail="Remote phone camera is not connected")
        return {"sent": True, "camera_id": camera_id, "command": cmd}

    @app.post("/api/tunnel/toggle")
    async def toggle_tunnel(payload: TunnelTogglePayload, request: Request):
        _require_http_auth(request)
        if tunnel_manager is None:
            raise HTTPException(status_code=400, detail="Tunnel manager is not configured")
        if payload.enabled:
            st = await asyncio.to_thread(tunnel_manager.start, 18.0)
        else:
            await asyncio.to_thread(tunnel_manager.stop)
            st = tunnel_manager.status
        return {
            "enabled": st.enabled,
            "state": st.state,
            "url": st.url,
            "error": st.error,
        }

    @app.get("/api/stream/mjpeg")
    async def mjpeg_stream(request: Request):
        _require_http_auth(request)

        async def _gen():
            camera_manager.register_viewer()
            last_seq = 0
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    res = await asyncio.to_thread(camera_manager.wait_for_frame, last_seq, 1.5)
                    if res is None:
                        continue
                    last_seq, frame_bytes = res
                    header = (
                        f"--frame\r\n"
                        f"Content-Type: image/jpeg\r\n"
                        f"Content-Length: {len(frame_bytes)}\r\n\r\n"
                    ).encode("ascii")
                    yield header + frame_bytes + b"\r\n"
            finally:
                camera_manager.unregister_viewer()

        return StreamingResponse(
            _gen(),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    @app.websocket("/ws/stream")
    async def ws_stream(websocket: WebSocket):
        if not auth_manager.is_request_authorized(websocket.cookies, websocket.headers, websocket.query_params):
            await websocket.close(code=4401)
            return

        await websocket.accept()
        camera_manager.register_viewer()
        in_flight = 0
        max_in_flight = 2
        ack_event = asyncio.Event()
        closed = False
        last_seq = 0

        async def _recv_acks() -> None:
            nonlocal in_flight, closed
            try:
                while not closed:
                    msg = await websocket.receive_text()
                    if msg == "ack":
                        in_flight = max(0, in_flight - 1)
                        ack_event.set()
                    elif msg.startswith("{"):
                        try:
                            data = json.loads(msg)
                            if data.get("type") == "ack":
                                in_flight = max(0, in_flight - 1)
                                ack_event.set()
                            elif data.get("type") == "ping":
                                await websocket.send_text(json.dumps({"type": "pong", "ts": data.get("ts")}))
                        except Exception:
                            pass
            except WebSocketDisconnect:
                closed = True
                ack_event.set()
            except Exception:
                closed = True
                ack_event.set()

        recv_task = asyncio.create_task(_recv_acks())
        try:
            while not closed:
                while in_flight >= max_in_flight and not closed:
                    ack_event.clear()
                    try:
                        await asyncio.wait_for(ack_event.wait(), timeout=1.5)
                    except asyncio.TimeoutError:
                        # Recover credit if browser tab backgrounded or missed an ack
                        in_flight = 0
                        break

                if closed:
                    break

                res = await asyncio.to_thread(camera_manager.wait_for_frame, last_seq, 1.0)
                if res is None:
                    # Send heartbeat telemetry when opening or idle
                    status = camera_manager.get_status()
                    await websocket.send_text(json.dumps({"type": "telemetry", "telemetry": status["telemetry"]}))
                    continue

                last_seq, frame_bytes = res
                telem = camera_manager.get_status()["telemetry"]
                meta_bytes = json.dumps(telem, separators=(",", ":")).encode("utf-8")
                packet = struct.pack(">I", len(meta_bytes)) + meta_bytes + frame_bytes
                await websocket.send_bytes(packet)
                in_flight += 1
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            closed = True
            recv_task.cancel()
            try:
                await recv_task
            except asyncio.CancelledError:
                pass
            camera_manager.unregister_viewer()

    @app.websocket("/ws/publish")
    async def ws_publish(websocket: WebSocket):
        if not auth_manager.is_request_authorized(websocket.cookies, websocket.headers, websocket.query_params):
            await websocket.close(code=4401)
            return

        await websocket.accept()
        remote_id = secrets.token_hex(6)
        registered = False
        cmd_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        loop = asyncio.get_running_loop()
        camera_manager.set_remote_command_queue(remote_id, loop, cmd_queue)

        async def _send_commands() -> None:
            try:
                while True:
                    cmd = await cmd_queue.get()
                    await websocket.send_text(json.dumps({"type": "command", **cmd}))
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

        cmd_task = asyncio.create_task(_send_commands())
        try:
            while True:
                msg = await websocket.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if "text" in msg and msg["text"] is not None:
                    data = json.loads(msg["text"])
                    msg_type = data.get("type")
                    if msg_type in ("register", "lenses", "state"):
                        name = str(data.get("name") or "Phone Camera")[:80]
                        w = int(data.get("width") or 0)
                        h = int(data.get("height") or 0)
                        fps = int(data.get("fps") or 30)
                        lenses = data.get("lenses") if isinstance(data.get("lenses"), list) else None
                        active_lens_id = data.get("active_lens_id")
                        active_facing = data.get("active_facing")
                        torch_supported = bool(data.get("torch_supported", False))
                        torch_on = bool(data.get("torch_on", False))
                        res_mode = str(data.get("res_mode") or "max")

                        info = camera_manager.register_remote_camera(
                            remote_id,
                            name,
                            width=w,
                            height=h,
                            fps=fps,
                            lenses=lenses,
                            active_lens_id=active_lens_id,
                            active_facing=active_facing,
                            torch_supported=torch_supported,
                            torch_on=torch_on,
                            res_mode=res_mode,
                        )
                        registered = True
                        vw = getattr(camera_manager, "_virtual_webcam", None)
                        await websocket.send_text(
                            json.dumps(
                                {
                                    "type": "registered",
                                    "camera": info.to_dict(),
                                    "virtual_webcam": vw.get_status().to_dict() if vw else None,
                                }
                            )
                        )
                elif "bytes" in msg and msg["bytes"] is not None:
                    raw: bytes = msg["bytes"]
                    if not registered:
                        camera_manager.register_remote_camera(remote_id, "Remote Browser Camera")
                        registered = True
                    if len(raw) > 8 and raw[:2] != b"\xff\xd8":
                        hlen = struct.unpack(">I", raw[:4])[0]
                        if 0 < hlen < 4096 and len(raw) > 4 + hlen:
                            meta = json.loads(raw[4 : 4 + hlen].decode("utf-8"))
                            jpeg = raw[4 + hlen :]
                            camera_manager.push_remote_frame(
                                remote_id,
                                jpeg,
                                width=int(meta.get("width") or 0),
                                height=int(meta.get("height") or 0),
                            )
                            continue
                    camera_manager.push_remote_frame(remote_id, raw)
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            cmd_task.cancel()
            try:
                await cmd_task
            except asyncio.CancelledError:
                pass
            if registered:
                camera_manager.unregister_remote_camera(remote_id)

    return app
