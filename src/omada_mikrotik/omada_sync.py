"""Idempotent read-only mirror sync from MikroTik RouterOS (RB5009) into Omada SDN UI.

Reads static DHCP reservations, Port Forwarding (dstnat) rules, and Static Routes
from MikroTik RouterOS REST API and mirrors them into TP-Link Omada Controller 6.3
via its HTTPS API so the entire network configuration is visible in one place.

Never writes to RouterOS; the virtual gateway agent stays strictly read-only.
"""
from __future__ import annotations

from dataclasses import dataclass
import http.cookiejar
import ipaddress
import json
import logging
from pathlib import Path
import ssl
from typing import Any
import urllib.request

from .routeros.client import RouterOSClient
from .routeros.parsers import normalize_mac
from .runtime import ensure_vendor_on_path

log = logging.getLogger("omada_mikrotik.omada_sync")


@dataclass(frozen=True)
class OmadaApiCredentials:
    host: str
    omadac_id: str
    site_id: str
    username: str
    password: str

    @classmethod
    def from_json_file(cls, path: str | Path) -> "OmadaApiCredentials":
        raw = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
        return cls(
            host=str(raw["host"]).rstrip("/"),
            omadac_id=str(raw["omadac_id"]),
            site_id=str(raw["site_id"]),
            username=str(raw["username"]),
            password=str(raw["password"]),
        )


@dataclass(frozen=True)
class SyncSummary:
    dhcp_added: int = 0
    dhcp_skipped: int = 0
    dhcp_failed: int = 0
    nat_added: int = 0
    nat_skipped: int = 0
    nat_failed: int = 0
    routes_added: int = 0
    routes_skipped: int = 0
    routes_failed: int = 0


class OmadaWebApiClient:
    """Minimal zero-dependency client for Omada Controller 6.3 Web API v2."""

    def __init__(self, creds: OmadaApiCredentials, *, timeout: float = 10.0) -> None:
        self.creds = creds
        self._timeout = timeout
        self._token: str | None = None
        ctx = ssl._create_unverified_context()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
            urllib.request.HTTPSHandler(context=ctx),
        )

    def login(self) -> str:
        res = self.request(
            "POST",
            f"/{self.creds.omadac_id}/api/v2/login",
            {"username": self.creds.username, "password": self.creds.password},
            auth=False,
        )
        if res.get("errorCode") != 0:
            raise RuntimeError(f"Omada login failed: {res.get('errorCode')} {res.get('msg')}")
        token = str((res.get("result") or {}).get("token") or "")
        if not token:
            raise RuntimeError("Omada login succeeded without CSRF token")
        self._token = token
        return token

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        auth: bool = True,
    ) -> dict[str, Any]:
        if auth and not self._token:
            self.login()
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if auth and self._token:
            headers["Csrf-Token"] = self._token
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{self.creds.host}{path}",
            data=data,
            headers=headers,
            method=method.upper(),
        )
        with self._opener.open(req, timeout=self._timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def site_path(self, suffix: str) -> str:
        return f"/{self.creds.omadac_id}/api/v2/sites/{self.creds.site_id}{suffix}"


def _protocol_code(proto: str) -> int:
    p = proto.strip().lower()
    if p == "tcp":
        return 1
    if p == "udp":
        return 2
    return 0


def build_dhcp_reservation_payloads(
    leases: list[dict[str, Any]],
    *,
    net_id: str,
    subnet: str,
) -> list[dict[str, Any]]:
    ensure_vendor_on_path()
    from open_omada_device_agent.util.mac_format import to_omada

    network = ipaddress.IPv4Network(subnet, strict=False)
    seen_macs: set[str] = set()
    seen_ips: set[str] = set()
    items: list[dict[str, Any]] = []
    for lease in leases:
        if str(lease.get("dynamic", "")).lower() != "false":
            continue
        if str(lease.get("disabled", "")).lower() == "true":
            continue
        raw_mac = str(lease.get("mac-address") or lease.get("active-mac-address") or "").strip()
        ip_str = str(lease.get("address") or lease.get("active-address") or "").strip()
        if not raw_mac or not ip_str:
            continue
        try:
            ip_obj = ipaddress.IPv4Address(ip_str)
            if ip_obj not in network or ip_obj in (network.network_address, network.broadcast_address):
                continue
            mac = to_omada(normalize_mac(raw_mac))
        except ValueError:
            continue
        if mac in seen_macs or ip_str in seen_ips:
            continue
        seen_macs.add(mac)
        seen_ips.add(ip_str)
        name = str(lease.get("comment") or lease.get("host-name") or mac).strip()[:128]
        desc = str(lease.get("comment") or lease.get("host-name") or "").strip()[:128]
        items.append(
            {
                "netId": net_id,
                "serverType": "gateway",
                "mac": mac,
                "name": name,
                "ip": ip_str,
                "description": desc,
                "status": True,
            }
        )
    return items


def build_port_forwarding_payloads(
    nat_rules: list[dict[str, Any]],
    *,
    wan_port_uuid: str,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen_names: dict[str, int] = {}
    for idx, rule in enumerate(nat_rules, start=1):
        if str(rule.get("chain") or "").lower() != "dstnat":
            continue
        ext_port = str(rule.get("dst-port") or "").strip()
        fwd_ip = str(rule.get("to-addresses") or "").strip()
        if not ext_port or not fwd_ip:
            continue
        fwd_port = str(rule.get("to-ports") or ext_port).strip()
        base_name = str(rule.get("comment") or f"NAT {ext_port}").strip()[:64]
        count = seen_names.get(base_name, 0) + 1
        seen_names[base_name] = count
        name = base_name if count == 1 else f"{base_name} ({count})"
        enabled = str(rule.get("disabled", "false")).lower() != "true"
        items.append(
            {
                "name": name,
                "status": enabled,
                "from": 0,
                "interfaceId": [wan_port_uuid],
                "interfaceWanPortId": [wan_port_uuid],
                "virtualWanId": [],
                "wanIpAliasIds": [],
                "dMZ": False,
                "externalPort": ext_port,
                "forwardIp": fwd_ip,
                "forwardPort": fwd_port,
                "protocol": _protocol_code(str(rule.get("protocol") or "")),
            }
        )
    return items


def build_static_routing_payloads(routes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for idx, route in enumerate(routes, start=1):
        if str(route.get("static", "")).lower() != "true":
            continue
        dst = str(route.get("dst-address") or "").strip()
        if not dst or dst == "0.0.0.0/0":
            continue
        gw = str(route.get("gateway") or "").split("%", 1)[0].strip()
        try:
            ipaddress.IPv4Network(dst, strict=False)
            ipaddress.IPv4Address(gw)
        except ValueError:
            continue
        enabled = str(route.get("disabled", "false")).lower() != "true"
        try:
            metric = max(0, min(15, int(route.get("distance", 1))))
        except (TypeError, ValueError):
            metric = 1
        name = str(route.get("comment") or f"RB5009 {dst}").strip()[:64]
        items.append(
            {
                "name": name,
                "status": enabled,
                "routeType": 0,
                "destinations": [dst],
                "nextHopIp": gw,
                "metric": metric,
            }
        )
    return items


def sync_rb5009_to_omada(
    ros: RouterOSClient,
    omada_api: OmadaWebApiClient,
    *,
    dry_run: bool = False,
) -> SyncSummary:
    """Mirror RB5009 DHCP reservations, port forwardings, and static routes into Omada."""
    omada_api.login()

    lan_res = omada_api.request("GET", omada_api.site_path("/setting/lan/networks?currentPage=1&currentPageSize=20"))
    lans = (lan_res.get("result") or {}).get("data") or []
    if not lans:
        raise RuntimeError("No LAN networks found in Omada site")
    default_lan = next((n for n in lans if n.get("primary")), lans[0])
    net_id = str(default_lan["id"])
    subnet = str(default_lan["gatewaySubnet"])

    wan_res = omada_api.request("GET", omada_api.site_path("/setting/wan/networks"))
    wan_uuids = (wan_res.get("result") or {}).get("portUuids") or []
    if not wan_uuids:
        raise RuntimeError("No WAN ports found in Omada site")
    primary_wan_uuid = str(wan_uuids[0])

    # 1. Static DHCP reservations
    existing_dhcp_res = omada_api.request(
        "GET", omada_api.site_path("/setting/service/dhcp?currentPage=1&currentPageSize=500")
    )
    existing_dhcp_macs = {
        str(item.get("mac") or "").upper()
        for item in ((existing_dhcp_res.get("result") or {}).get("data") or [])
    }
    dhcp_payloads = build_dhcp_reservation_payloads(
        ros.get_list("/ip/dhcp-server/lease"),
        net_id=net_id,
        subnet=subnet,
    )
    dhcp_added = dhcp_skipped = dhcp_failed = 0
    for item in dhcp_payloads:
        if item["mac"] in existing_dhcp_macs:
            dhcp_skipped += 1
            continue
        if dry_run:
            dhcp_added += 1
            continue
        r = omada_api.request("POST", omada_api.site_path("/setting/service/dhcp"), item)
        if r.get("errorCode") == 0:
            dhcp_added += 1
            existing_dhcp_macs.add(item["mac"])
        else:
            dhcp_failed += 1
            log.warning("DHCP reservation %s (%s) failed: %s", item["ip"], item["mac"], r.get("msg"))

    # 2. Port Forwarding (dstnat)
    existing_nat_res = omada_api.request(
        "GET", omada_api.site_path("/setting/transmission/portForwardings?currentPage=1&currentPageSize=500")
    )
    existing_nat_keys = {
        (str(item.get("externalPort") or ""), str(item.get("forwardIp") or ""), int(item.get("protocol", 0)))
        for item in ((existing_nat_res.get("result") or {}).get("data") or [])
    }
    nat_payloads = build_port_forwarding_payloads(
        ros.get_list("/ip/firewall/nat"),
        wan_port_uuid=primary_wan_uuid,
    )
    nat_added = nat_skipped = nat_failed = 0
    for item in nat_payloads:
        key = (item["externalPort"], item["forwardIp"], item["protocol"])
        if key in existing_nat_keys:
            nat_skipped += 1
            continue
        if dry_run:
            nat_added += 1
            continue
        r = omada_api.request("POST", omada_api.site_path("/setting/transmission/portForwardings"), item)
        if r.get("errorCode") == 0:
            nat_added += 1
            existing_nat_keys.add(key)
        else:
            nat_failed += 1
            log.warning("Port forwarding %s failed: %s", item["name"], r.get("msg"))

    # 3. Static Routing
    existing_rt_res = omada_api.request(
        "GET", omada_api.site_path("/setting/transmission/staticRoutings?currentPage=1&currentPageSize=500")
    )
    existing_rt_keys = {
        (tuple(sorted(item.get("destinations") or [])), str(item.get("nextHopIp") or ""))
        for item in ((existing_rt_res.get("result") or {}).get("data") or [])
    }
    rt_payloads = build_static_routing_payloads(ros.get_list("/ip/route"))
    rt_added = rt_skipped = rt_failed = 0
    for item in rt_payloads:
        key = (tuple(sorted(item["destinations"])), item["nextHopIp"])
        if key in existing_rt_keys:
            rt_skipped += 1
            continue
        if dry_run:
            rt_added += 1
            continue
        r = omada_api.request("POST", omada_api.site_path("/setting/transmission/staticRoutings"), item)
        if r.get("errorCode") == 0:
            rt_added += 1
            existing_rt_keys.add(key)
        else:
            rt_failed += 1
            log.warning("Static route %s failed: %s", item["name"], r.get("msg"))

    return SyncSummary(
        dhcp_added=dhcp_added,
        dhcp_skipped=dhcp_skipped,
        dhcp_failed=dhcp_failed,
        nat_added=nat_added,
        nat_skipped=nat_skipped,
        nat_failed=nat_failed,
        routes_added=rt_added,
        routes_skipped=rt_skipped,
        routes_failed=rt_failed,
    )
