"""Unit and integration tests for CamLink."""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
import struct
from pathlib import Path

import cv2
import numpy as np
import pytest
from cryptography import x509
from fastapi.testclient import TestClient

from camlink.auth import SESSION_COOKIE_NAME, AuthManager
from camlink.camera_manager import CameraManager
from camlink.certs import ensure_certificates
from camlink.config import AppConfig
from camlink.network import NetworkSummary, UPnPManager, UPnPStatus, _is_cgnat
from camlink.qr import encode_matrix, qr_ascii, qr_svg
from camlink.server import create_app
from camlink.virtual_cam import VirtualWebcamBridge


def test_certs_multi_san_and_reissue(tmp_path: Path) -> None:
    paths = ensure_certificates(tmp_path, ip_addresses=["192.168.0.165", "14.139.42.19"])
    assert paths["ca_cert"].exists()
    assert paths["server_cert"].exists()

    ca_before = paths["ca_cert"].read_bytes()
    leaf = x509.load_pem_x509_certificate(paths["server_cert"].read_bytes())

    # Apple/Chrome rule: leaf cert validity <= 398 days
    assert (leaf.not_valid_after_utc - leaf.not_valid_before_utc) <= dt.timedelta(days=398)

    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    san_ips = {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
    assert {"127.0.0.1", "::1", "192.168.0.165", "14.139.42.19"}.issubset(san_ips)

    # Re-issue when IP set changes while preserving Root CA
    paths2 = ensure_certificates(tmp_path, ip_addresses=["192.168.0.165", "203.0.113.9"])
    assert paths2["ca_cert"].read_bytes() == ca_before
    leaf2 = x509.load_pem_x509_certificate(paths2["server_cert"].read_bytes())
    san2 = leaf2.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    san_ips2 = {str(ip) for ip in san2.get_values_for_type(x509.IPAddress)}
    assert "203.0.113.9" in san_ips2
    assert "14.139.42.19" not in san_ips2


@pytest.mark.parametrize(
    "payload",
    [
        "https://192.168.0.165:8443/?key=test_123",
        "https://amber-valley-oak-demo.trycloudflare.com/?key=abcDEF1234567890_xy",
    ],
)
def test_qr_roundtrip_with_opencv_decoder(payload: str) -> None:
    mat = encode_matrix(payload)
    n = len(mat)
    scale = 8
    border = 4
    img_size = (n + 2 * border) * scale
    img = np.full((img_size, img_size), 255, dtype=np.uint8)
    for r in range(n):
        for c in range(n):
            if mat[r][c]:
                y0, y1 = (r + border) * scale, (r + border + 1) * scale
                x0, x1 = (c + border) * scale, (c + border + 1) * scale
                img[y0:y1, x0:x1] = 0

    detector = cv2.QRCodeDetector()
    decoded, points, _ = detector.detectAndDecode(img)
    assert points is not None
    assert decoded == payload

    svg = qr_svg(payload)
    assert svg.startswith("<svg") and "</svg>" in svg
    ascii_qr = qr_ascii(payload)
    assert "\n" in ascii_qr


def test_auth_cookies_and_rate_limit() -> None:
    mgr = AuthManager(pin="482910", access_token="secret_tok", session_secret="s" * 32, max_failures=3, lockout_seconds=30)
    assert mgr.verify_pin_or_token("482910")
    assert mgr.verify_pin_or_token("secret_tok")
    assert not mgr.verify_pin_or_token("000000")

    cookie = mgr.create_session_cookie()
    assert mgr.verify_session_cookie(cookie)
    assert not mgr.verify_session_cookie(cookie[:-1] + ("0" if cookie[-1] != "0" else "1"))

    # Proxy headers alone never authorize requests
    assert not mgr.is_request_authorized({}, {"x-forwarded-for": "127.0.0.1"}, {})

    # Lockout after 3 failures
    assert mgr.record_failure("1.2.3.4") == (False, 0)
    assert mgr.record_failure("1.2.3.4") == (False, 0)
    locked, sec = mgr.record_failure("1.2.3.4")
    assert locked is True and sec == 30
    assert mgr.is_locked_out("1.2.3.4")[0] is True


def test_cgnat_and_upnp_xml_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _is_cgnat(ipaddress.IPv4Address("100.64.0.5"))
    assert not _is_cgnat(ipaddress.IPv4Address("192.168.0.1"))
    assert not _is_cgnat(ipaddress.IPv4Address("14.139.42.19"))

    sample_xml = """<?xml version="1.0"?>
    <root xmlns="urn:schemas-upnp-org:device-1-0">
      <device>
        <friendlyName>D-Link Router</friendlyName>
        <deviceList>
          <device>
            <serviceList>
              <service>
                <serviceType>urn:schemas-upnp-org:service:WANIPConnection:1</serviceType>
                <controlURL>/ctl/IPConn</controlURL>
              </service>
            </serviceList>
          </device>
        </deviceList>
      </device>
    </root>"""

    class FakeResp:
        text = sample_xml
        def raise_for_status(self): pass

    class FakeClient:
        def __init__(self, *a, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def get(self, url): return FakeResp()

    monkeypatch.setattr("camlink.network.httpx.Client", FakeClient)
    parsed = UPnPManager._parse_root_desc("http://192.168.0.1:49950/rootDesc.xml")
    assert parsed == (
        "http://192.168.0.1:49950/ctl/IPConn",
        "urn:schemas-upnp-org:service:WANIPConnection:1",
        "D-Link Router",
    )


def _make_sample_jpeg(width: int = 320, height: int = 240) -> bytes:
    img = np.zeros((height, width, 3), dtype=np.uint8)
    img[:, :, 1] = 200
    cv2.putText(img, "CAMLINK", (20, 120), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 255, 255), 2)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 95])
    assert ok
    return buf.tobytes()


def test_server_auth_and_remote_camera_streaming(tmp_path: Path) -> None:
    cfg = AppConfig(
        data_dir=tmp_path,
        port=8443,
        pin="778899",
        access_token="tok_test_abc",
        enable_upnp=False,
        enable_tunnel=False,
        require_auth=True,
    )
    cam_mgr = CameraManager(virtual_webcam=VirtualWebcamBridge(enabled=False))
    # Avoid touching real hardware during unit test by seeding a remote camera slot
    cam_mgr.register_remote_camera("dev1", "Test Remote 4K", width=3840, height=2160, fps=30)
    auth_mgr = AuthManager(cfg.pin, cfg.access_token, cfg.session_secret, require_auth=True)
    net = NetworkSummary(
        port=8443,
        lan_ipv4=["192.168.0.165"],
        public_ipv4="203.0.113.10",
        upnp=UPnPStatus(supported=True, mapped=True, external_ip="203.0.113.10", external_port=8443),
        nat_mode="direct_public",
        nat_note="UPnP open",
    )
    certs = ensure_certificates(cfg.certs_dir, ip_addresses=net.all_cert_ips())
    app = create_app(cfg, cam_mgr, auth_mgr, net, certs_paths=certs)

    with TestClient(app, base_url="https://testserver") as client:
        # Unauthenticated API blocked
        assert client.get("/api/cameras").status_code == 401
        assert client.get("/api/network").status_code == 401
        assert client.get("/api/snapshot").status_code == 401

        # CA cert downloadable
        ca_resp = client.get("/ca.crt")
        assert ca_resp.status_code == 200
        assert b"BEGIN CERTIFICATE" in ca_resp.content

        # Bad PIN rejected, valid PIN sets cookie
        assert client.post("/api/auth/login", json={"pin": "000000"}).status_code == 401
        login_resp = client.post("/api/auth/login", json={"pin": "778899"})
        assert login_resp.status_code == 200
        assert SESSION_COOKIE_NAME in login_resp.cookies

        # Authenticated network info & cameras
        net_data = client.get("/api/network").json()
        assert any(link["url"] == "https://203.0.113.10:8443" for link in net_data["links"])
        assert any("publish_magic_url" in link for link in net_data["links"])

        wc_status = client.get("/api/webcam").json()
        assert wc_status["enabled"] is False

        cams_data = client.get("/api/cameras").json()
        assert cams_data["active_camera_id"] == "remote:dev1"
        assert all("obs virtual camera" not in c["name"].lower() for c in cams_data["cameras"])

        # Test WebSocket publish -> stream -> snapshot pipeline (pass session cookie / wss scheme)
        sample_jpeg = _make_sample_jpeg(640, 480)
        ws_headers = {"cookie": f"{SESSION_COOKIE_NAME}={login_resp.cookies[SESSION_COOKIE_NAME]}"}
        with client.websocket_connect("wss://testserver/ws/publish", headers=ws_headers) as pub_ws:
            pub_ws.send_text(json.dumps({"type": "register", "name": "Phone Rear", "width": 640, "height": 480, "fps": 30}))
            reg_ack = json.loads(pub_ws.receive_text())
            assert reg_ack["type"] == "registered"
            remote_cam_id = reg_ack["camera"]["id"]

            select_resp = client.post("/api/cameras/select", json={"camera_id": remote_cam_id})
            assert select_resp.status_code == 200

            meta = json.dumps({"width": 640, "height": 480}).encode("utf-8")
            pkt = struct.pack(">I", len(meta)) + meta + sample_jpeg
            pub_ws.send_bytes(pkt)

            with client.websocket_connect("wss://testserver/ws/stream", headers=ws_headers) as view_ws:
                raw_pkt = view_ws.receive_bytes()
                hlen = struct.unpack(">I", raw_pkt[:4])[0]
                hdr = json.loads(raw_pkt[4 : 4 + hlen].decode("utf-8"))
                jpeg_out = raw_pkt[4 + hlen :]
                assert hdr["width"] == 640 and hdr["height"] == 480
                assert jpeg_out.startswith(b"\xff\xd8")
                view_ws.send_text("ack")

            snap = client.get("/api/snapshot?format=jpg")
            assert snap.status_code == 200
            assert snap.content.startswith(b"\xff\xd8")


def test_real_hardware_camera_probe_and_capture() -> None:
    mgr = CameraManager(jpeg_quality=96, chroma_444=True, idle_release_sec=1.0)
    cams = mgr.discover_cameras()
    if not cams:
        pytest.skip("No local hardware webcam attached")

    cam = cams[0]
    assert cam.max_width >= 640 and cam.max_height >= 480
    mgr.register_viewer()
    try:
        frame_res = mgr.wait_for_frame(0, timeout=6.0)
        assert frame_res is not None
        _, jpeg_bytes = frame_res
        assert jpeg_bytes.startswith(b"\xff\xd8")

        png_bytes, mime = mgr.capture_snapshot("png")
        assert mime == "image/png"
        assert png_bytes.startswith(b"\x89PNG")
    finally:
        mgr.unregister_viewer()
        mgr.shutdown()


def test_virtual_webcam_phone_to_system_webcam_loopback(tmp_path: Path) -> None:
    import time
    vw = VirtualWebcamBridge(enabled=True, default_fps=30)
    st = vw.get_status()
    if not st.available:
        pytest.skip("Virtual webcam backend unavailable")

    cfg = AppConfig(
        data_dir=tmp_path,
        port=8443,
        pin="112233",
        access_token="tok_vw_test",
        enable_upnp=False,
        enable_tunnel=False,
        require_auth=True,
    )
    cam_mgr = CameraManager(virtual_webcam=vw)
    auth_mgr = AuthManager(cfg.pin, cfg.access_token, cfg.session_secret, require_auth=True)
    net = NetworkSummary(port=8443, lan_ipv4=["127.0.0.1"])
    app = create_app(cfg, cam_mgr, auth_mgr, net)

    # Create distinctive bright green JPEG simulating a remote phone camera frame
    img = np.zeros((720, 1280, 3), dtype=np.uint8)
    img[:, :] = (20, 210, 40)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 95])
    assert ok
    green_jpeg = buf.tobytes()

    with TestClient(app, base_url="https://testserver") as client:
        login_resp = client.post("/api/auth/login", json={"pin": "112233"})
        assert login_resp.status_code == 200
        ws_headers = {"cookie": f"{SESSION_COOKIE_NAME}={login_resp.cookies[SESSION_COOKIE_NAME]}"}

        with client.websocket_connect("wss://testserver/ws/publish", headers=ws_headers) as pub_ws:
            pub_ws.send_text(json.dumps({"type": "register", "name": "Phone Rear 4K", "width": 1280, "height": 720, "fps": 30}))
            reg = json.loads(pub_ws.receive_text())
            assert reg["type"] == "registered"

            meta = json.dumps({"width": 1280, "height": 720}).encode("utf-8")
            pkt = struct.pack(">I", len(meta)) + meta + green_jpeg
            for _ in range(5):
                pub_ws.send_bytes(pkt)
                time.sleep(0.05)

            deadline = time.monotonic() + 5.0
            wc = vw.get_status()
            while time.monotonic() < deadline and (not wc.running or wc.frames_sent < 3):
                time.sleep(0.1)
                wc = vw.get_status()

            assert wc.running is True
            assert wc.width == 1280 and wc.height == 720
            assert wc.frames_sent >= 3


def test_phone_invite_link_and_remote_front_back_switch(tmp_path: Path) -> None:
    cfg = AppConfig(
        data_dir=tmp_path,
        port=8443,
        pin="445566",
        access_token="tok_invite_test",
        enable_upnp=False,
        enable_tunnel=False,
        require_auth=True,
    )
    cam_mgr = CameraManager(virtual_webcam=VirtualWebcamBridge(enabled=False))
    auth_mgr = AuthManager(cfg.pin, cfg.access_token, cfg.session_secret, require_auth=True)
    net = NetworkSummary(port=8443, lan_ipv4=["192.168.0.165"])
    app = create_app(cfg, cam_mgr, auth_mgr, net)

    with TestClient(app, base_url="https://testserver") as client:
        # Login on PC
        assert client.post("/api/auth/login", json={"pin": "445566"}).status_code == 200

        # Create phone link
        inv_resp = client.post("/api/invites", json={"label": "Pixel Phone"})
        assert inv_resp.status_code == 200
        inv_data = inv_resp.json()
        invite_id = inv_data["invite"]["id"]
        assert f"/c/{invite_id}" in inv_data["primary_url"]

    # Fresh phone client opens the /c/{invite_id} link with no cookies
    with TestClient(app, base_url="https://testserver") as phone_client:
        land = phone_client.get(f"/c/{invite_id}", follow_redirects=False)
        assert land.status_code == 302
        assert land.headers["location"] == "/publish"
        assert SESSION_COOKIE_NAME in land.cookies

        ws_headers = {"cookie": f"{SESSION_COOKIE_NAME}={land.cookies[SESSION_COOKIE_NAME]}"}
        with phone_client.websocket_connect("wss://testserver/ws/publish", headers=ws_headers) as pub_ws:
            pub_ws.send_text(
                json.dumps(
                    {
                        "type": "register",
                        "name": "Pixel Phone",
                        "width": 1920,
                        "height": 1080,
                        "fps": 30,
                        "active_facing": "back",
                        "active_lens_id": "back0",
                        "lenses": [
                            {"deviceId": "back0", "label": "Back Main", "facing": "back"},
                            {"deviceId": "front1", "label": "Front Selfie", "facing": "front"},
                        ],
                    }
                )
            )
            reg_ack = json.loads(pub_ws.receive_text())
            assert reg_ack["type"] == "registered"
            cam_id = reg_ack["camera"]["id"]

            # PC triggers remote switch to front camera
            with TestClient(app, base_url="https://testserver") as pc_client:
                assert pc_client.post("/api/auth/login", json={"pin": "445566"}).status_code == 200
                ctrl = pc_client.post(f"/api/remote/{cam_id}/control", json={"action": "switch_lens", "facing": "front"})
                assert ctrl.status_code == 200

                cmd_msg = json.loads(pub_ws.receive_text())
                assert cmd_msg["type"] == "command"
                assert cmd_msg["action"] == "switch_lens"
                assert cmd_msg["facing"] == "front"

                # Revoke invite link
                del_resp = pc_client.delete(f"/api/invites/{invite_id}")
                assert del_resp.status_code == 200

    # Revoked link must not grant a session cookie
    with TestClient(app, base_url="https://testserver") as revoked_client:
        land2 = revoked_client.get(f"/c/{invite_id}", follow_redirects=False)
        assert SESSION_COOKIE_NAME not in land2.cookies
