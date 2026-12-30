#!/usr/bin/env python3
"""Lightweight OPNsense WAN failover probe & Prometheus exporter.

Polls OPNsense gateway status (/api/routes/gateway/status), interface overview
(/api/interfaces/overview/export), and outbound public IP every POLL_INTERVAL
seconds, exposing:
  - /metrics              Prometheus metrics (RTT, jitter, loss, active WAN, failover flaps)
  - /health/fiber         200 if Fiber (PPPoE) is online, 503 otherwise
  - /health/cable         200 if Cable (igc0) is online, 503 otherwise
  - /health/primary-active 200 if Fiber is actively carrying egress traffic, 503 if failed over
  - /status               JSON summary (no credentials)
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

OPNSENSE_URL = os.environ.get("OPNSENSE_URL", "https://firewall.claffey.cloud:4443").rstrip("/")
API_KEY_FILE = os.environ.get("OPS_API_KEY_FILE", "/run/secrets/opnsense/api-key")
API_SECRET_FILE = os.environ.get("OPS_API_SECRET_FILE", "/run/secrets/opnsense/api-secret")
FIBER_DEVICE = os.environ.get("FIBER_DEVICE", "pppoe0")
CABLE_DEVICE = os.environ.get("CABLE_DEVICE", "igc0")
FIBER_GATEWAY_OVERRIDE = os.environ.get("FIBER_GATEWAY", "").strip()
CABLE_GATEWAY_OVERRIDE = os.environ.get("CABLE_GATEWAY", "").strip()
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL_SECONDS", "15"))
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "9096"))
HTTP_TIMEOUT = int(os.environ.get("HTTP_TIMEOUT_SECONDS", "8"))


def read_secret(path: str) -> str:
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read().strip()


def parse_number(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = re.search(r"[-+]?\d+(?:\.\d+)?", str(value))
    return float(match.group(0)) if match else None


def strip_cidr(addr: str | None) -> str:
    if not addr:
        return ""
    return addr.split("/", 1)[0].strip()


def is_non_public_ipv4(addr: str | None) -> bool:
    """Return True for CGNAT (100.64.0.0/10), RFC1918, or other non-global IPv4."""
    ip_str = strip_cidr(addr)
    if not ip_str:
        return False
    try:
        ip_obj = ipaddress.IPv4Address(ip_str)
    except ValueError:
        return False
    return not ip_obj.is_global


def has_default_route(iface: dict[str, Any]) -> bool:
    routes = iface.get("routes")
    if not isinstance(routes, list):
        return False
    return any(str(r).strip().lower() == "default" for r in routes)


def escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def fetch_json(url: str, headers: dict[str, str]) -> Any:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def fetch_public_ip() -> str:
    # 1. Cloudflare trace (fast, reliable, no rate-limit issues)
    try:
        req = urllib.request.Request(
            "https://1.1.1.1/cdn-cgi/trace",
            headers={"User-Agent": "wan-failover-probe/1.0"},
        )
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            for line in resp.read().decode("utf-8", errors="replace").splitlines():
                if line.startswith("ip="):
                    return line.split("=", 1)[1].strip()
    except Exception:
        pass
    # 2. Fallback to api.ipify.org
    try:
        req = urllib.request.Request(
            "https://api.ipify.org?format=json",
            headers={"User-Agent": "wan-failover-probe/1.0"},
        )
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return str(json.loads(resp.read().decode("utf-8")).get("ip", "")).strip()
    except Exception:
        return ""


def is_gateway_online(gw: dict[str, Any] | None) -> bool:
    if not gw:
        return False
    status = str(gw.get("status", "")).lower()
    translated = str(gw.get("status_translated", "")).lower()
    # OPNsense dpinger statuses: "none" (Online), "delay" (Latency), "loss" (Packetloss), "down" (Offline)
    if status in ("down", "force_down", "offline"):
        return False
    if "offline" in translated or "down" in translated:
        return False
    return bool(status or translated)


def match_gateway(
    items: list[dict[str, Any]],
    override_name: str,
    device: str,
    identifier: str,
    keywords: tuple[str, ...],
) -> dict[str, Any] | None:
    if override_name:
        for gw in items:
            if gw.get("name") == override_name:
                return gw
    # Match IPv4 gateways first (avoid matching IPv6 gateway when IPv4 exists)
    ipv4_items = [g for g in items if "v6" not in str(g.get("name", "")).lower() and ":" not in str(g.get("address", ""))]
    candidates = ipv4_items or items
    for gw in candidates:
        name = str(gw.get("name", "")).lower()
        if any(k in name for k in keywords):
            return gw
    for gw in candidates:
        gw_iface = str(gw.get("interface", "")).lower()
        if gw_iface and (gw_iface == device.lower() or gw_iface == identifier.lower()):
            return gw
    return None


class WanState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.last_updated: float = 0.0
        self.probe_ok: bool = False
        self.last_error: str = ""
        self.public_ip: str = ""
        self.active_wan: str = "unknown"
        self.previous_active_wan: str = ""
        self.failover_transitions: int = 0
        self.wans: dict[str, dict[str, Any]] = {
            "fiber": {"device": FIBER_DEVICE, "up": False, "iface_up": False, "gw_up": False, "gateway": "", "status": "unknown", "ip": "", "rtt_ms": None, "rttd_ms": None, "loss_pct": None},
            "cable": {"device": CABLE_DEVICE, "up": False, "iface_up": False, "gw_up": False, "gateway": "", "status": "unknown", "ip": "", "rtt_ms": None, "rttd_ms": None, "loss_pct": None},
        }

    def poll_once(self) -> None:
        try:
            api_key = read_secret(API_KEY_FILE)
            api_secret = read_secret(API_SECRET_FILE)
            auth = base64.b64encode(f"{api_key}:{api_secret}".encode("utf-8")).decode("ascii")
            headers = {"Authorization": f"Basic {auth}", "User-Agent": "wan-failover-probe/1.0"}

            gw_data = fetch_json(f"{OPNSENSE_URL}/api/routes/gateway/status", headers)
            gw_items = gw_data.get("items", []) if isinstance(gw_data, dict) else []

            ifaces = fetch_json(f"{OPNSENSE_URL}/api/interfaces/overview/export", headers)
            iface_by_dev = {
                str(i.get("device", "")): i for i in ifaces if isinstance(i, dict)
            } if isinstance(ifaces, list) else {}

            fiber_iface = iface_by_dev.get(FIBER_DEVICE, {})
            cable_iface = iface_by_dev.get(CABLE_DEVICE, {})

            fiber_gw = match_gateway(
                gw_items,
                FIBER_GATEWAY_OVERRIDE,
                FIBER_DEVICE,
                str(fiber_iface.get("identifier", "wan2")),
                ("pppoe", "fiber", "wan2"),
            )
            cable_gw = match_gateway(
                gw_items,
                CABLE_GATEWAY_OVERRIDE,
                CABLE_DEVICE,
                str(cable_iface.get("identifier", "wan")),
                ("cable", "wan_dhcp", "wan_gw"),
            )
            # Fallback for cable if named literally "WAN" or "WAN_DHCP"
            if cable_gw is None:
                for gw in gw_items:
                    if gw is not fiber_gw and "v6" not in str(gw.get("name", "")).lower() and ":" not in str(gw.get("address", "")):
                        cable_gw = gw
                        break

            fiber_ip = strip_cidr(fiber_iface.get("addr4"))
            cable_ip = strip_cidr(cable_iface.get("addr4"))
            fiber_iface_up = str(fiber_iface.get("status", "")).lower() == "up"
            cable_iface_up = str(cable_iface.get("status", "")).lower() == "up"
            fiber_gw_up = is_gateway_online(fiber_gw)
            cable_gw_up = is_gateway_online(cable_gw)

            # A WAN is UP only if both its interface is up (with IP) and its dpinger gateway is online
            fiber_up = fiber_iface_up and bool(fiber_ip) and (fiber_gw_up if fiber_gw else True)
            cable_up = cable_iface_up and bool(cable_ip) and (cable_gw_up if cable_gw else True)

            public_ip = fetch_public_ip()
            fiber_non_public = is_non_public_ipv4(fiber_ip)
            cable_non_public = is_non_public_ipv4(cable_ip)
            fiber_has_default = has_default_route(fiber_iface)
            cable_has_default = has_default_route(cable_iface)

            # Determine active egress WAN:
            # 1. Exact public IP match against a WAN interface IP.
            # 2. CGNAT/private-IP elimination (e.g. Fiber PPPoE on 100.64.0.0/10
            #    while Cable has a public IP and egress public_ip != cable_ip).
            # 3. Single WAN online.
            # 4. OPNsense interface overview default route ("default" in routes).
            # 5. Gateway defaultgw flag fallback.
            if public_ip and fiber_ip and public_ip == fiber_ip:
                active_wan = "fiber"
            elif public_ip and cable_ip and public_ip == cable_ip:
                active_wan = "cable"
            elif (
                public_ip
                and fiber_up
                and fiber_non_public
                and (not cable_ip or (not cable_non_public and public_ip != cable_ip))
            ):
                active_wan = "fiber"
            elif (
                public_ip
                and cable_up
                and cable_non_public
                and (not fiber_ip or (not fiber_non_public and public_ip != fiber_ip))
            ):
                active_wan = "cable"
            elif not fiber_up and cable_up:
                active_wan = "cable"
            elif fiber_up and not cable_up:
                active_wan = "fiber"
            elif fiber_has_default and not cable_has_default and fiber_up:
                active_wan = "fiber"
            elif cable_has_default and not fiber_has_default and cable_up:
                active_wan = "cable"
            elif fiber_gw and str(fiber_gw.get("defaultgw", "")).lower() in ("true", "1") and fiber_up:
                active_wan = "fiber"
            elif cable_gw and str(cable_gw.get("defaultgw", "")).lower() in ("true", "1") and cable_up:
                active_wan = "cable"
            else:
                active_wan = "unknown"

            with self.lock:
                if self.previous_active_wan and active_wan != "unknown" and active_wan != self.previous_active_wan:
                    self.failover_transitions += 1
                if active_wan != "unknown":
                    self.previous_active_wan = active_wan

                self.active_wan = active_wan
                self.public_ip = public_ip
                self.probe_ok = True
                self.last_error = ""
                self.last_updated = time.time()

                self.wans["fiber"] = {
                    "device": FIBER_DEVICE,
                    "up": fiber_up,
                    "iface_up": fiber_iface_up,
                    "gw_up": fiber_gw_up,
                    "gateway": str(fiber_gw.get("name", "")) if fiber_gw else "",
                    "status": str(fiber_gw.get("status_translated", fiber_iface.get("status", "unknown"))) if fiber_gw else str(fiber_iface.get("status", "down")),
                    "ip": fiber_ip,
                    "rtt_ms": parse_number(fiber_gw.get("delay")) if fiber_gw else None,
                    "rttd_ms": parse_number(fiber_gw.get("stddev")) if fiber_gw else None,
                    "loss_pct": parse_number(fiber_gw.get("loss")) if fiber_gw else None,
                }
                self.wans["cable"] = {
                    "device": CABLE_DEVICE,
                    "up": cable_up,
                    "iface_up": cable_iface_up,
                    "gw_up": cable_gw_up,
                    "gateway": str(cable_gw.get("name", "")) if cable_gw else "",
                    "status": str(cable_gw.get("status_translated", cable_iface.get("status", "unknown"))) if cable_gw else str(cable_iface.get("status", "down")),
                    "ip": cable_ip,
                    "rtt_ms": parse_number(cable_gw.get("delay")) if cable_gw else None,
                    "rttd_ms": parse_number(cable_gw.get("stddev")) if cable_gw else None,
                    "loss_pct": parse_number(cable_gw.get("loss")) if cable_gw else None,
                }
        except Exception as exc:
            with self.lock:
                self.probe_ok = False
                self.last_error = type(exc).__name__

    def render_metrics(self) -> str:
        with self.lock:
            lines = [
                "# HELP homelab_wan_probe_success Whether the last OPNsense WAN poll succeeded (1=ok, 0=error).",
                "# TYPE homelab_wan_probe_success gauge",
                f"homelab_wan_probe_success {1 if self.probe_ok else 0}",
                "# HELP homelab_wan_probe_last_success_timestamp_seconds Unix timestamp of last successful WAN poll.",
                "# TYPE homelab_wan_probe_last_success_timestamp_seconds gauge",
                f"homelab_wan_probe_last_success_timestamp_seconds {self.last_updated:.3f}",
                "# HELP homelab_wan_gateway_up Whether each WAN interface and gateway is online (1=up, 0=down).",
                "# TYPE homelab_wan_gateway_up gauge",
                "# HELP homelab_wan_gateway_rtt_ms Gateway dpinger RTT in milliseconds.",
                "# TYPE homelab_wan_gateway_rtt_ms gauge",
                "# HELP homelab_wan_gateway_rttd_ms Gateway dpinger jitter (stddev) in milliseconds.",
                "# TYPE homelab_wan_gateway_rttd_ms gauge",
                "# HELP homelab_wan_gateway_loss_percent Gateway dpinger packet loss percentage.",
                "# TYPE homelab_wan_gateway_loss_percent gauge",
            ]
            for wan_key, info in self.wans.items():
                lbl = (
                    f'wan="{escape_label(wan_key)}",'
                    f'device="{escape_label(info["device"])}",'
                    f'gateway="{escape_label(info["gateway"])}",'
                    f'status="{escape_label(info["status"])}"'
                )
                lines.append(f"homelab_wan_gateway_up{{{lbl}}} {1 if info['up'] else 0}")
                if info["rtt_ms"] is not None:
                    lines.append(f"homelab_wan_gateway_rtt_ms{{{lbl}}} {info['rtt_ms']}")
                if info["rttd_ms"] is not None:
                    lines.append(f"homelab_wan_gateway_rttd_ms{{{lbl}}} {info['rttd_ms']}")
                if info["loss_pct"] is not None:
                    lines.append(f"homelab_wan_gateway_loss_percent{{{lbl}}} {info['loss_pct']}")

            failover_active = 1 if (self.active_wan == "cable" or (not self.wans["fiber"]["up"] and self.wans["cable"]["up"])) else 0
            lines.extend([
                "# HELP homelab_wan_failover_active Whether traffic is currently failed over away from primary fiber (1=failover, 0=primary).",
                "# TYPE homelab_wan_failover_active gauge",
                f"homelab_wan_failover_active {failover_active}",
                "# HELP homelab_wan_failover_transitions_total Number of detected active WAN transitions.",
                "# TYPE homelab_wan_failover_transitions_total counter",
                f"homelab_wan_failover_transitions_total {self.failover_transitions}",
                "# HELP homelab_wan_active_info Info metric identifying the active egress WAN and public IP.",
                "# TYPE homelab_wan_active_info gauge",
                f'homelab_wan_active_info{{wan="{escape_label(self.active_wan)}",public_ip="{escape_label(self.public_ip)}"}} 1',
            ])
            return "\n".join(lines) + "\n"

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "probe_ok": self.probe_ok,
                "last_error": self.last_error,
                "last_updated": self.last_updated,
                "active_wan": self.active_wan,
                "public_ip": self.public_ip,
                "failover_active": self.active_wan == "cable" or (not self.wans["fiber"]["up"] and self.wans["cable"]["up"]),
                "failover_transitions": self.failover_transitions,
                "wans": {k: dict(v) for k, v in self.wans.items()},
            }


STATE = WanState()


def poll_loop() -> None:
    while True:
        STATE.poll_once()
        time.sleep(POLL_INTERVAL)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(self, status: int, content_type: str, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        snap = STATE.snapshot()
        if self.path == "/metrics":
            self._send(200, "text/plain; version=0.0.4; charset=utf-8", STATE.render_metrics())
            return
        if self.path == "/status":
            self._send(200, "application/json", json.dumps(snap, indent=2) + "\n")
            return
        if self.path == "/health/fiber":
            info = snap["wans"]["fiber"]
            ok = snap["probe_ok"] and info["up"]
            msg = f"fiber={'UP' if ok else 'DOWN'} status={info['status']} rtt={info['rtt_ms']}ms loss={info['loss_pct']}% ip={info['ip']} active={snap['active_wan']}\n"
            self._send(200 if ok else 503, "text/plain; charset=utf-8", msg)
            return
        if self.path == "/health/cable":
            info = snap["wans"]["cable"]
            ok = snap["probe_ok"] and info["up"]
            msg = f"cable={'UP' if ok else 'DOWN'} status={info['status']} rtt={info['rtt_ms']}ms loss={info['loss_pct']}% ip={info['ip']} active={snap['active_wan']}\n"
            self._send(200 if ok else 503, "text/plain; charset=utf-8", msg)
            return
        if self.path == "/health/primary-active":
            ok = snap["probe_ok"] and not snap["failover_active"] and snap["wans"]["fiber"]["up"]
            msg = f"active_wan={snap['active_wan']} failover={snap['failover_active']} public_ip={snap['public_ip']} fiber={snap['wans']['fiber']['status']} cable={snap['wans']['cable']['status']}\n"
            self._send(200 if ok else 503, "text/plain; charset=utf-8", msg)
            return
        if self.path == "/readyz":
            self._send(200, "text/plain; charset=utf-8", "ok\n")
            return
        self._send(404, "text/plain; charset=utf-8", "not found\n")


def main() -> None:
    STATE.poll_once()
    t = threading.Thread(target=poll_loop, daemon=True)
    t.start()
    server = ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()
