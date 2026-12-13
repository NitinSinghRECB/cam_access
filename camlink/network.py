"""Network discovery, CGNAT/double-NAT diagnostics, and pure-Python UPnP IGD port forwarding."""

from __future__ import annotations

import ipaddress
import platform
import socket
import subprocess
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

import httpx


def _is_cgnat(ip: ipaddress.IPv4Address) -> bool:
    cgnat_net = ipaddress.IPv4Network("100.64.0.0/10")
    return ip in cgnat_net


def get_primary_lan_ip() -> str | None:
    """Return the outbound LAN IPv4 address via routing table lookup (no packet sent)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("1.1.1.1", 80))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    finally:
        sock.close()
    return None


def discover_local_ips() -> dict[str, list[str]]:
    """Classify local interface IPs into LAN IPv4, mesh/VPN IPv4 (100.64/10), and IPv6."""
    lan_v4: set[str] = set()
    mesh_v4: set[str] = set()
    global_v6: set[str] = set()
    ula_v6: set[str] = set()

    primary = get_primary_lan_ip()
    if primary:
        try:
            addr = ipaddress.IPv4Address(primary)
            if _is_cgnat(addr):
                mesh_v4.add(str(addr))
            elif not addr.is_loopback and not addr.is_link_local:
                lan_v4.add(str(addr))
        except ValueError:
            pass

    candidates: list[str] = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None):
            candidates.append(info[4][0].split("%", 1)[0])
    except OSError:
        pass

    # On Windows, ipconfig /all or PowerShell is overkill; getaddrinfo + psutil/routing works well.
    try:
        import psutil  # type: ignore

        for addrs in psutil.net_if_addrs().values():
            for a in addrs:
                candidates.append(a.address.split("%", 1)[0])
    except Exception:
        pass

    for raw in candidates:
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified:
            continue
        if isinstance(addr, ipaddress.IPv4Address):
            if _is_cgnat(addr):
                mesh_v4.add(str(addr))
            else:
                lan_v4.add(str(addr))
        else:
            # IPv6: distinguish ULA (fc00::/7) vs globally routable
            if addr in ipaddress.IPv6Network("fc00::/7"):
                ula_v6.add(str(addr))
            elif addr.is_global:
                global_v6.add(str(addr))

    ordered_lan = sorted(lan_v4)
    if primary and primary in ordered_lan:
        ordered_lan.remove(primary)
        ordered_lan.insert(0, primary)

    return {
        "lan_ipv4": ordered_lan,
        "mesh_ipv4": sorted(mesh_v4),
        "global_ipv6": sorted(global_v6),
        "ula_ipv6": sorted(ula_v6),
    }


def fetch_public_ips(timeout: float = 4.0) -> tuple[str | None, str | None]:
    """Query public IPv4 and public IPv6 (if available)."""
    pub_v4: str | None = None
    pub_v6: str | None = None

    with httpx.Client(timeout=timeout) as client:
        for url in ("https://api.ipify.org", "https://ipv4.icanhazip.com", "https://ifconfig.me/ip"):
            try:
                resp = client.get(url)
                if resp.status_code == 200:
                    candidate = resp.text.strip()
                    addr = ipaddress.ip_address(candidate)
                    if isinstance(addr, ipaddress.IPv4Address):
                        pub_v4 = str(addr)
                        break
            except Exception:
                continue

        try:
            resp = client.get("https://api64.ipify.org")
            if resp.status_code == 200:
                candidate = resp.text.strip()
                addr = ipaddress.ip_address(candidate)
                if isinstance(addr, ipaddress.IPv6Address) and addr.is_global:
                    pub_v6 = str(addr)
        except Exception:
            pass

    return pub_v4, pub_v6


@dataclass
class UPnPStatus:
    supported: bool = False
    mapped: bool = False
    gateway_name: str | None = None
    control_url: str | None = None
    service_type: str | None = None
    external_ip: str | None = None
    external_port: int | None = None
    internal_ip: str | None = None
    internal_port: int | None = None
    error: str | None = None


class UPnPManager:
    """Minimal pure-Python UPnP IGD port mapper (SSDP + SOAP)."""

    SSDP_ADDR = ("239.255.255.250", 1900)
    SEARCH_TARGETS = (
        "urn:schemas-upnp-org:device:InternetGatewayDevice:1",
        "urn:schemas-upnp-org:device:InternetGatewayDevice:2",
        "urn:schemas-upnp-org:service:WANIPConnection:1",
        "urn:schemas-upnp-org:service:WANPPPConnection:1",
    )

    def __init__(self) -> None:
        self.status = UPnPStatus()

    def _discover_control(self, timeout: float = 2.0) -> tuple[str, str, str | None] | None:
        locations: list[tuple[str, str | None]] = []
        seen_loc: set[str] = set()

        for st in self.SEARCH_TARGETS[:2]:
            msg = "\r\n".join(
                [
                    "M-SEARCH * HTTP/1.1",
                    "HOST: 239.255.255.250:1900",
                    'MAN: "ssdp:discover"',
                    "MX: 2",
                    f"ST: {st}",
                    "",
                    "",
                ]
            ).encode("ascii")
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.settimeout(timeout)
            try:
                sock.sendto(msg, self.SSDP_ADDR)
                while True:
                    try:
                        data, _ = sock.recvfrom(4096)
                    except socket.timeout:
                        break
                    text = data.decode("utf-8", errors="ignore")
                    loc = None
                    server = None
                    for line in text.splitlines():
                        low = line.lower()
                        if low.startswith("location:"):
                            loc = line.split(":", 1)[1].strip()
                        elif low.startswith("server:"):
                            server = line.split(":", 1)[1].strip()
                    if loc and loc not in seen_loc:
                        seen_loc.add(loc)
                        locations.append((loc, server))
            except OSError:
                pass
            finally:
                sock.close()
            if locations:
                break

        for loc, server in locations:
            parsed = self._parse_root_desc(loc)
            if parsed:
                control_url, service_type, friendly = parsed
                return control_url, service_type, friendly or server
        return None

    @staticmethod
    def _parse_root_desc(location_url: str) -> tuple[str, str, str | None] | None:
        try:
            with httpx.Client(timeout=3.0) as client:
                resp = client.get(location_url)
                resp.raise_for_status()
                xml_text = resp.text
        except Exception:
            return None

        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return None

        friendly_name = root.findtext(".//{*}friendlyName")
        for svc in root.iter():
            if svc.tag.endswith("service"):
                st = (svc.findtext("{*}serviceType") or "").strip()
                cu = (svc.findtext("{*}controlURL") or "").strip()
                if cu and ("WANIPConnection" in st or "WANPPPConnection" in st):
                    abs_url = urllib.parse.urljoin(location_url, cu)
                    return abs_url, st, friendly_name
        return None

    @staticmethod
    def _soap_call(control_url: str, service_type: str, action: str, args_xml: str) -> ET.Element:
        envelope = (
            '<?xml version="1.0"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
            "<s:Body>"
            f'<u:{action} xmlns:u="{service_type}">{args_xml}</u:{action}>'
            "</s:Body>"
            "</s:Envelope>"
        )
        headers = {
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPAction": f'"{service_type}#{action}"',
        }
        with httpx.Client(timeout=4.0) as client:
            resp = client.post(control_url, content=envelope.encode("utf-8"), headers=headers)
            resp.raise_for_status()
            return ET.fromstring(resp.text)

    def map_port(self, internal_ip: str, internal_port: int, external_port: int | None = None) -> UPnPStatus:
        ext_port = external_port or internal_port
        self.status = UPnPStatus(internal_ip=internal_ip, internal_port=internal_port, external_port=ext_port)
        found = self._discover_control()
        if not found:
            self.status.error = "No UPnP IGD router found on LAN"
            return self.status

        control_url, service_type, gateway_name = found
        self.status.supported = True
        self.status.control_url = control_url
        self.status.service_type = service_type
        self.status.gateway_name = gateway_name

        try:
            ext_root = self._soap_call(control_url, service_type, "GetExternalIPAddress", "")
            ext_ip = ext_root.findtext(".//{*}NewExternalIPAddress")
            self.status.external_ip = ext_ip.strip() if ext_ip else None
        except Exception as exc:
            self.status.error = f"GetExternalIPAddress failed: {exc}"

        args_xml = (
            "<NewRemoteHost></NewRemoteHost>"
            f"<NewExternalPort>{ext_port}</NewExternalPort>"
            "<NewProtocol>TCP</NewProtocol>"
            f"<NewInternalPort>{internal_port}</NewInternalPort>"
            f"<NewInternalClient>{internal_ip}</NewInternalClient>"
            "<NewEnabled>1</NewEnabled>"
            "<NewPortMappingDescription>CamLink HTTPS</NewPortMappingDescription>"
            "<NewLeaseDuration>0</NewLeaseDuration>"
        )
        try:
            self._soap_call(control_url, service_type, "AddPortMapping", args_xml)
            self.status.mapped = True
            self.status.error = None
        except Exception as exc:
            self.status.mapped = False
            self.status.error = f"AddPortMapping failed: {exc}"
        return self.status

    def unmap_port(self) -> None:
        if not self.status.mapped or not self.status.control_url or not self.status.service_type:
            return
        args_xml = (
            "<NewRemoteHost></NewRemoteHost>"
            f"<NewExternalPort>{self.status.external_port}</NewExternalPort>"
            "<NewProtocol>TCP</NewProtocol>"
        )
        try:
            self._soap_call(self.status.control_url, self.status.service_type, "DeletePortMapping", args_xml)
        except Exception:
            pass
        finally:
            self.status.mapped = False


def check_windows_firewall_note(port: int) -> str | None:
    if platform.system() != "Windows":
        return None
    try:
        res = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", "name=CamLink HTTPS"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode == 0 and f"{port}" in res.stdout:
            return None
    except Exception:
        pass
    return (
        f'If direct LAN/Public IP connections time out, run in Admin PowerShell: '
        f'New-NetFirewallRule -DisplayName "CamLink HTTPS" -Direction Inbound -Protocol TCP -LocalPort {port} -Action Allow'
    )


@dataclass
class NetworkSummary:
    port: int
    lan_ipv4: list[str] = field(default_factory=list)
    mesh_ipv4: list[str] = field(default_factory=list)
    global_ipv6: list[str] = field(default_factory=list)
    ula_ipv6: list[str] = field(default_factory=list)
    public_ipv4: str | None = None
    public_ipv6: str | None = None
    upnp: UPnPStatus = field(default_factory=UPnPStatus)
    nat_mode: str = "unknown"
    nat_note: str = ""
    firewall_note: str | None = None

    def all_cert_ips(self) -> list[str]:
        ips = list(self.lan_ipv4) + list(self.mesh_ipv4) + list(self.global_ipv6) + list(self.ula_ipv6)
        if self.public_ipv4:
            ips.append(self.public_ipv4)
        if self.public_ipv6:
            ips.append(self.public_ipv6)
        if self.upnp.external_ip:
            ips.append(self.upnp.external_ip)
        return sorted(set(ips))


def analyze_network(port: int, enable_upnp: bool = True) -> tuple[NetworkSummary, UPnPManager]:
    local = discover_local_ips()
    pub_v4, pub_v6 = fetch_public_ips()
    upnp_mgr = UPnPManager()

    primary_lan = local["lan_ipv4"][0] if local["lan_ipv4"] else None
    if enable_upnp and primary_lan:
        upnp_status = upnp_mgr.map_port(primary_lan, port, port)
    else:
        upnp_status = UPnPStatus()

    nat_mode = "unknown"
    nat_note = ""

    if upnp_status.mapped and upnp_status.external_ip:
        try:
            wan_addr = ipaddress.IPv4Address(upnp_status.external_ip)
        except ValueError:
            wan_addr = None

        if pub_v4 and upnp_status.external_ip == pub_v4 and wan_addr and not wan_addr.is_private and not _is_cgnat(wan_addr):
            nat_mode = "direct_public"
            nat_note = f"UPnP opened port {port} directly on public IP {pub_v4}."
        elif wan_addr and (wan_addr.is_private or _is_cgnat(wan_addr) or (pub_v4 and upnp_status.external_ip != pub_v4)):
            nat_mode = "double_nat_or_cgnat"
            nat_note = (
                f"Router WAN IP ({upnp_status.external_ip}) differs from Public IP ({pub_v4}). "
                "Your ISP/campus uses upstream NAT or CGNAT, so raw IP port-forwarding cannot cross external networks; "
                "use the Global HTTPS Tunnel (or Tailscale/Mesh IP) for different networks."
            )
        else:
            nat_mode = "upnp_mapped"
            nat_note = f"UPnP port {port} mapped on gateway WAN IP {upnp_status.external_ip}."
    elif pub_v6:
        nat_mode = "public_ipv6"
        nat_note = f"Global IPv6 {pub_v6} detected (direct IPv6 HTTPS access available if firewall permits)."
    else:
        nat_mode = "nat_no_upnp"
        nat_note = (
            "UPnP is unavailable or disabled on the router. Use the Global HTTPS Tunnel for cross-network access, "
            f"or forward TCP port {port} manually to {primary_lan or 'this PC'} on your router."
        )

    summary = NetworkSummary(
        port=port,
        lan_ipv4=local["lan_ipv4"],
        mesh_ipv4=local["mesh_ipv4"],
        global_ipv6=local["global_ipv6"],
        ula_ipv6=local["ula_ipv6"],
        public_ipv4=pub_v4,
        public_ipv6=pub_v6,
        upnp=upnp_status,
        nat_mode=nat_mode,
        nat_note=nat_note,
        firewall_note=check_windows_firewall_note(port),
    )
    return summary, upnp_mgr
