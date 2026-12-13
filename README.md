# CamLink — Cross-Network Max-Quality HTTPS Camera Tool

Access **any single camera** from a browser via HTTPS across **same Wi-Fi or totally different networks** (mobile 5G, different broadband ISPs, campus/corporate NAT, or CGNAT), locked to the **highest native resolution and frame rate** available on the device.

## Quick Start

1. Double-click `start_camera.bat` or run:
   ```powershell
   python run.py --open
   ```
2. On startup, CamLink:
   - Discovers connected cameras and probes their maximum supported hardware resolution/FPS (using hardware `MJPG` when required for full framerate).
   - Inspects your router for UPnP IGD and attempts automatic port forwarding for direct `https://<PUBLIC_IP>:8443` access.
   - Generates a multi-SAN TLS certificate covering localhost, LAN IPs, VPN/mesh IPs, and your Public IP.
   - Starts a global cross-network HTTPS tunnel (`https://....trycloudflare.com`) so it works across **any** networks even behind ISP CGNAT or double-NAT.
   - Prints all HTTPS links, your **6-digit PIN**, **1-click URLs**, and a **scannable QR code**.

## Accessing a Camera from Another Network

- **Easiest (works behind any firewall, CGNAT, or 5G mobile network):** Open the **Global Cross-Network HTTPS** link (`https://....trycloudflare.com`) or scan the QR code printed in the console / Network modal.
- **Direct IP-Address HTTPS (`https://<PUBLIC_IP>:8443`):** Works directly when your router supports UPnP (or has TCP `8443` forwarded) and your ISP provides a non-CGNAT public IPv4 (or global IPv6).
  - First visit shows a certificate warning unless you install the optional local Root CA (`https://<host>:8443/ca.crt`) on your device.
  - Enter the 6-digit PIN printed in the host console (or open the 1-Click URL with `?key=...`).
- **Tailscale / Mesh VPN (`https://<MESH_IP>:8443`):** Automatically detected and included in the TLS certificate SANs.

## Using Any Phone as an External PC Webcam (Zoom, Meet, Teams, OBS)

CamLink integrates with **OBS Virtual Camera** (`pyvirtualcam`) so any phone connected over same Wi-Fi or a completely different network (5G/4G/external Wi-Fi) becomes a real system webcam on your PC:

1. Start CamLink (`start_camera.bat` or `python run.py`).
2. Scan the **Phone-as-Webcam QR code** printed in the console (or open `https://<your-link>/publish?key=...` on your phone).
3. On your phone, choose **Back / Front / Ultra-Wide lens**, keep **Max Device Native** resolution, and tap **Start Webcam Stream**.
4. Open **Zoom, Google Meet, Microsoft Teams, Discord, OBS, or Windows Camera** on your PC and select **`OBS Virtual Camera`** — your phone's live feed appears directly as an external high-resolution webcam!

> **Requirement for Virtual Webcam on Windows:** Install [OBS Studio](https://obsproject.com/) (its built-in Virtual Camera driver is automatically detected; OBS does not need to stay open). On Linux, `v4l2loopback` is used.

## Useful CLI Options

```powershell
python run.py --port 8443             # Custom HTTPS port
python run.py --no-tunnel             # Direct IP / LAN / UPnP only (skip Cloudflare tunnel)
python run.py --no-webcam             # Disable Virtual Webcam output
python run.py --pin 123456            # Custom PIN
python run.py --no-auth               # Disable PIN/key gate (not recommended on public links)
python run.py --quality 98            # Set default JPEG stream quality (50-100, default 96)
```
