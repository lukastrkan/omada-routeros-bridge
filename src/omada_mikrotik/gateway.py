"""Strictly read-only Omada 6.3 ECSP v2 gateway agent for MikroTik routers (e.g. RB5009)."""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from pathlib import Path
import socket
import ssl
import time
from typing import Any, Sequence
import uuid

from .adapters.gateway_vlan import MikroTikVlanReconciler
from .config import (
    DEFAULT_GATEWAY_PORTS,
    GatewayConfig,
    GatewayPortConfig,
    ProxyConfig,
    load_config,
)
from .routeros.client import RouterOSClient, RouterOSError
from .routeros.parsers import normalize_mac, parse_uptime_seconds
from .runtime import ensure_vendor_on_path

log = logging.getLogger("omada_mikrotik.gateway")

# Backwards-compatible dict view of the default ER7206 v2 -> RB5009 port mapping.
RB5009_PORT_MAP: tuple[dict[str, Any], ...] = tuple(
    {
        "port": p.port,
        "name": p.name,
        "ros_if": p.ros_if,
        "type": p.type,
        "mode": p.mode,
        "physicalType": p.physical_type,
        "maxBandwidth": p.max_bandwidth,
    }
    for p in DEFAULT_GATEWAY_PORTS
)


def _ports_to_dicts(ports: Sequence[GatewayPortConfig | dict[str, Any]] | None) -> tuple[dict[str, Any], ...]:
    if not ports:
        return RB5009_PORT_MAP
    out: list[dict[str, Any]] = []
    for p in ports:
        if isinstance(p, GatewayPortConfig):
            out.append(
                {
                    "port": p.port,
                    "name": p.name,
                    "ros_if": p.ros_if,
                    "type": p.type,
                    "mode": p.mode,
                    "physicalType": p.physical_type,
                    "maxBandwidth": p.max_bandwidth,
                }
            )
        else:
            out.append(
                {
                    "port": int(p["port"]),
                    "name": str(p["name"]),
                    "ros_if": str(p["ros_if"]),
                    "type": int(p["type"]),
                    "mode": int(p["mode"]),
                    "physicalType": int(p.get("physicalType", p.get("physical_type", 0))),
                    "maxBandwidth": int(p.get("maxBandwidth", p.get("max_bandwidth", 1000))),
                }
            )
    return tuple(out)


@dataclass(frozen=True)
class GatewayProbeConfig:
    controller_host: str
    discovery_port: int = 29810
    manage_port: int = 29814
    device_type: str = "gateway"
    mac: str = "02:00:00:00:01:01"
    lan_mac: str = "02:00:00:00:01:02"
    ip: str = "192.168.10.1"
    name: str = "RB5009UG"
    model: str = "ER7206"
    model_version: str = "2.0"
    hardware_version: str = "2.0"
    firmware_version: str = "2.1.2"
    username: str = "admin"
    password: str = "admin"
    ecsp_version: str = "2.2.0"
    ecsp_ver_cap: int = 2
    inform_interval: float = 30.0
    exclude_omada_switch_ports: bool = True
    exclude_ports: tuple[str, ...] = ()
    ports: tuple[GatewayPortConfig, ...] = DEFAULT_GATEWAY_PORTS


def build_er7206_dev_cap(
    mac: str,
    ports: Sequence[GatewayPortConfig | dict[str, Any]] | None = None,
) -> dict[str, Any]:
    ensure_vendor_on_path()
    from open_omada_device_agent.util.mac_format import to_omada

    omada_mac = to_omada(normalize_mac(mac))
    port_defs = _ports_to_dicts(ports)
    port_infos = [
        {
            "port": p["port"],
            "name": p["name"],
            "type": p["type"],
            "mode": p["mode"],
            "physicalType": p["physicalType"],
            "mac": omada_mac,
            "maxBandwidth": p["maxBandwidth"],
            "support": 1,
        }
        for p in port_defs
    ]
    return {
        "portInfos": port_infos,
        "supportLanClientStats": 1,
        "arpMax": 4096,
        "ctMax": 65536,
    }


def build_wan_default_macs(
    mac: str,
    ports: Sequence[GatewayPortConfig | dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    ensure_vendor_on_path()
    from open_omada_device_agent.util.mac_format import to_omada

    omada_mac = to_omada(normalize_mac(mac))
    port_defs = _ports_to_dicts(ports)
    return [
        {"portId": p["port"], "defMac": omada_mac}
        for p in port_defs
        if p["type"] in (0, 2)
    ]


def resolve_gateway_macs(
    client: RouterOSClient,
    *,
    mac: str = "",
    lan_mac: str = "",
) -> tuple[str, str]:
    """Resolve main (LLDP chassis) MAC and LAN bridge MAC from RouterOS if not configured."""
    resolved_mac = normalize_mac(mac) if mac else ""
    resolved_lan = normalize_mac(lan_mac) if lan_mac else ""
    if resolved_mac and resolved_lan:
        return resolved_mac, resolved_lan

    try:
        ifaces = client.get_list("/interface")
    except RouterOSError:
        ifaces = []

    if not resolved_mac:
        for row in ifaces:
            if str(row.get("type", "")).lower() == "ether" and row.get("mac-address"):
                try:
                    resolved_mac = normalize_mac(str(row["mac-address"]))
                    break
                except ValueError:
                    pass
    if not resolved_lan:
        for row in ifaces:
            if str(row.get("name", "")).lower() == "bridge" and row.get("mac-address"):
                try:
                    resolved_lan = normalize_mac(str(row["mac-address"]))
                    break
                except ValueError:
                    pass
    if not resolved_mac and resolved_lan:
        resolved_mac = resolved_lan
    if not resolved_lan and resolved_mac:
        resolved_lan = resolved_mac
    if not resolved_mac:
        raise ValueError("Gateway MAC address could not be determined; set [gateway].mac in config.toml")
    return resolved_mac, resolved_lan


def read_rb5009_metrics(client: RouterOSClient) -> dict[str, Any]:
    """Read live CPU, RAM, uptime, and CPU temperature from MikroTik router."""
    uptime = 60
    cpu = 5
    mem = 20
    temp = 40
    try:
        res = client.get_object("/system/resource")
        uptime = parse_uptime_seconds(res.get("uptime")) or uptime
        cpu = max(0, min(100, int(res.get("cpu-load", cpu))))
        total = int(res.get("total-memory", 0))
        free = int(res.get("free-memory", 0))
        if total > 0:
            mem = max(0, min(100, int(round((total - free) * 100 / total))))
    except (RouterOSError, ValueError, TypeError) as exc:
        log.debug("Could not read /system/resource: %s", exc)
    try:
        health = client.get_list("/system/health")
        for row in health:
            if "temp" in str(row.get("name", "")).lower():
                temp = int(float(str(row.get("value", temp))))
                break
    except (RouterOSError, ValueError, TypeError):
        pass
    return {"uptime": uptime, "cpu": cpu, "mem": mem, "temp": temp}


def _parse_ethernet_rate_mbps(raw: Any) -> int | None:
    text = str(raw or "").strip().lower()
    if not text:
        return None
    try:
        if text.endswith("gbps"):
            return int(round(float(text[:-4]) * 1000))
        if text.endswith("mbps"):
            return int(round(float(text[:-4])))
        if text.endswith("kbps"):
            return max(1, int(round(float(text[:-4]) / 1000)))
    except ValueError:
        return None
    return None


def _read_ethernet_link_speeds(
    client: RouterOSClient,
    ports: Sequence[dict[str, Any]],
) -> dict[str, tuple[int, int]]:
    """Return {iface_name: (speed_mbps, duplex_code)} from /interface/ethernet/monitor."""
    speeds: dict[str, tuple[int, int]] = {}
    for p in ports:
        ros_if = str(p["ros_if"])
        if ros_if == "bridge":
            continue
        try:
            rows = client.post("/interface/ethernet/monitor", {"numbers": ros_if, "once": ""})
        except RouterOSError:
            continue
        if not rows or not isinstance(rows, list):
            continue
        row = rows[0] if isinstance(rows[0], dict) else {}
        if str(row.get("status", "")).lower() != "link-ok":
            speeds[ros_if] = (0, 0)
            continue
        mbps = _parse_ethernet_rate_mbps(row.get("rate")) or 1000
        duplex = 2 if str(row.get("full-duplex", "true")).lower() != "false" else 1
        speeds[ros_if] = (mbps, duplex)
    return speeds


class ConnectionTrafficTracker:
    """Tracks per-interval delta bytes/packets and live throughput from /ip/firewall/connection.

    Omada's OsgClientStats accumulates ``tx`` (client Upload) and ``rx`` (client Download)
    from each INFORM, so each poll MUST return only the delta since the previous poll
    (not cumulative totals). On the first sighting of a connection, we seed the baseline
    with zero delta so historical bytes from long-lived flows are not double-counted.
    """

    def __init__(self) -> None:
        self._conn_prev: dict[str, tuple[int, int, int, int]] = {}

    def poll(self, client: RouterOSClient, target_ips: set[str]) -> dict[str, tuple[int, int, int, int, int]]:
        """Return {ip: (delta_tx_b, delta_rx_b, delta_tx_p, delta_rx_p, live_down_bps)} for target_ips.

        Direction follows Omada OsgClientStats convention:
          tx = client -> router (client Upload / Omada trafficUp)
          rx = router -> client (client Download / Omada trafficDown)
          txT = live bytes/s router -> client (client Activity)
        """
        if not target_ips:
            return {}
        try:
            conns = client.get_list("/ip/firewall/connection")
        except RouterOSError as exc:
            log.debug("Could not read /ip/firewall/connection: %s", exc)
            return {ip: (0, 0, 0, 0, 0) for ip in target_ips}

        # ip -> [delta_tx_b, delta_rx_b, delta_tx_p, delta_rx_p, live_down_bps]
        deltas: dict[str, list[int]] = {ip: [0, 0, 0, 0, 0] for ip in target_ips}
        seen_ids: set[str] = set()

        def _int(row: dict[str, Any], key: str) -> int:
            try:
                return max(0, int(row.get(key, 0)))
            except (TypeError, ValueError):
                return 0

        for row in conns:
            cid = str(row.get(".id") or "")
            if not cid:
                cid = (
                    f"{row.get('protocol', '')}:{row.get('src-address', '')}:{row.get('src-port', '')}:"
                    f"{row.get('dst-address', '')}:{row.get('dst-port', '')}"
                )
            src_ip = str(row.get("src-address") or "").split(":", 1)[0]
            dst_ip = str(row.get("dst-address") or "").split(":", 1)[0]
            if src_ip not in target_ips and dst_ip not in target_ips:
                continue
            seen_ids.add(cid)

            orig_b = _int(row, "orig-bytes")
            repl_b = _int(row, "repl-bytes")
            orig_p = _int(row, "orig-packets")
            repl_p = _int(row, "repl-packets")
            # RouterOS orig-rate/repl-rate are in bits/s; Omada txT is bytes/s.
            orig_bps = _int(row, "orig-rate") // 8
            repl_bps = _int(row, "repl-rate") // 8

            prev = self._conn_prev.get(cid)
            if prev is None:
                d_orig_b = d_repl_b = d_orig_p = d_repl_p = 0
            else:
                d_orig_b = orig_b - prev[0] if orig_b >= prev[0] else orig_b
                d_repl_b = repl_b - prev[1] if repl_b >= prev[1] else repl_b
                d_orig_p = orig_p - prev[2] if orig_p >= prev[2] else orig_p
                d_repl_p = repl_p - prev[3] if repl_p >= prev[3] else repl_p
            self._conn_prev[cid] = (orig_b, repl_b, orig_p, repl_p)

            if src_ip in target_ips:
                acc = deltas[src_ip]
                acc[0] += d_orig_b  # tx = client upload
                acc[1] += d_repl_b  # rx = client download
                acc[2] += d_orig_p
                acc[3] += d_repl_p
                acc[4] += repl_bps

            if dst_ip in target_ips and dst_ip != src_ip:
                acc = deltas[dst_ip]
                acc[0] += d_repl_b  # tx = client upload
                acc[1] += d_orig_b  # rx = client download
                acc[2] += d_repl_p
                acc[3] += d_orig_p
                acc[4] += orig_bps

        # Prune closed connections so memory stays bounded.
        for stale in set(self._conn_prev) - seen_ids:
            del self._conn_prev[stale]

        return {ip: (v[0], v[1], v[2], v[3], v[4]) for ip, v in deltas.items()}


def _mbps_to_osg_speed_code(mbps: int) -> int:
    """Map Ethernet link speed in Mbps to Omada OsgPortStatus.speed enum."""
    if mbps <= 0:
        return 0
    if mbps <= 10:
        return 1
    if mbps <= 100:
        return 2
    if mbps <= 1000:
        return 3
    if mbps <= 2500:
        return 4
    return 5


def measure_wan_latency_ms(host: str = "1.1.1.1", port: int = 443, timeout: float = 2.0) -> int:
    """Measure approximate internet RTT in ms via a lightweight TCP connect (read-only)."""
    start = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            elapsed_ms = int(round((time.monotonic() - start) * 1000))
            return max(1, min(999, elapsed_ms))
    except OSError:
        return 1


def read_rb5009_ports_and_traffic(
    client: RouterOSClient,
    fallback_mac: str,
    ports: Sequence[GatewayPortConfig | dict[str, Any]] | None = None,
    *,
    wan_latency_ms: int = 1,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    ensure_vendor_on_path()
    from open_omada_device_agent.util.mac_format import to_omada

    port_defs = _ports_to_dicts(ports)
    ifaces_by_name: dict[str, dict[str, Any]] = {}
    ip_by_iface: dict[str, tuple[str, str]] = {}
    gw_by_iface: dict[str, str] = {}
    dns_servers: list[str] = []
    try:
        for row in client.get_list("/interface"):
            name = str(row.get("name") or "")
            if name:
                ifaces_by_name[name] = row
    except RouterOSError:
        pass
    eth_speeds = _read_ethernet_link_speeds(client, port_defs)
    try:
        for row in client.get_list("/ip/address"):
            if str(row.get("disabled", "")).lower() == "true":
                continue
            iface = str(row.get("actual-interface") or row.get("interface") or "")
            cidr = str(row.get("address") or "")
            if iface and "/" in cidr:
                ip_part, prefix_str = cidr.split("/", 1)
                prefix = int(prefix_str)
                mask_int = (0xFFFFFFFF << (32 - prefix)) & 0xFFFFFFFF
                netmask = ".".join(str((mask_int >> s) & 0xFF) for s in (24, 16, 8, 0))
                ip_by_iface.setdefault(iface, (ip_part, netmask))
    except (RouterOSError, ValueError):
        pass
    try:
        for row in client.get_list("/ip/route"):
            if str(row.get("disabled", "")).lower() == "true":
                continue
            if str(row.get("dst-address") or "") != "0.0.0.0/0":
                continue
            gw_ip = str(row.get("gateway") or "").split("%", 1)[0].strip()
            imm = str(row.get("immediate-gw") or "")
            if "%" in imm:
                iface_name = imm.split("%", 1)[1].strip()
                if iface_name and gw_ip:
                    gw_by_iface.setdefault(iface_name, gw_ip)
    except RouterOSError:
        pass
    try:
        dns_obj = client.get_object("/ip/dns")
        raw_dns = str(dns_obj.get("servers") or dns_obj.get("dynamic-servers") or "")
        for item in raw_dns.split(","):
            item = item.strip()
            if item and ":" not in item:
                dns_servers.append(item)
    except RouterOSError:
        pass

    port_statuses: list[dict[str, Any]] = []
    port_traffics: list[dict[str, Any]] = []
    for p in port_defs:
        row = ifaces_by_name.get(p["ros_if"], {})
        running = str(row.get("running", "")).lower() == "true"
        raw_mac = str(row.get("mac-address") or fallback_mac)
        try:
            omada_mac = to_omada(normalize_mac(raw_mac))
        except ValueError:
            omada_mac = to_omada(normalize_mac(fallback_mac))

        link_speed, link_duplex = eth_speeds.get(
            p["ros_if"],
            (1000 if running else 0, 2 if running else 0),
        )
        # Keep reported link speed within the emulated gateway model's port capability
        # and convert Mbps to Omada OsgPortStatus.speed enum (1=10M, 2=100M, 3=1000M, 4=2.5G, 5=10G).
        reported_mbps = min(link_speed, int(p.get("maxBandwidth", 1000))) if running else 0
        is_wan_up = p["mode"] == 0 and running
        # Omada's OsgPortInformDecoder unboxes both internetState and latency on every
        # OsgPortStatus entry (Integer.intValue()), so they MUST be present and non-null.
        status_entry: dict[str, Any] = {
            "port": p["port"],
            "name": p["name"],
            "mode": p["mode"],
            "physicalType": p["physicalType"],
            "status": 1 if running else 0,
            "speed": _mbps_to_osg_speed_code(reported_mbps),
            "duplex": link_duplex if running else 0,
            "mac": omada_mac,
            "internetState": 1 if is_wan_up else 0,
            "onlineDetection": 1 if is_wan_up else 0,
            "latency": wan_latency_ms if is_wan_up else 0,
        }
        if p["ros_if"] in ip_by_iface:
            ip_str, mask_str = ip_by_iface[p["ros_if"]]
            status_entry["ip"] = ip_str
            status_entry["netmask"] = mask_str
        if p["mode"] == 0:
            ip4_entry: dict[str, Any] = {}
            if p["ros_if"] in gw_by_iface:
                ip4_entry["gw"] = gw_by_iface[p["ros_if"]]
            if dns_servers:
                ip4_entry["priDns"] = dns_servers[0]
            if len(dns_servers) > 1:
                ip4_entry["sndDns"] = dns_servers[1]
            if ip4_entry:
                status_entry["ip4"] = ip4_entry
        port_statuses.append(status_entry)

        def _int(key: str) -> int:
            try:
                return max(0, int(row.get(key, 0)))
            except (TypeError, ValueError):
                return 0

        port_traffics.append(
            {
                "port": p["port"],
                "physicalType": p["physicalType"],
                "tx": _int("tx-byte"),
                "rx": _int("rx-byte"),
                "txP": _int("tx-packet"),
                "rxP": _int("rx-packet"),
                "txR": 0,
                "rxR": 0,
                "txPR": 0,
                "rxPR": 0,
                "errPkt": _int("tx-error") + _int("rx-error"),
                "lossPkt": _int("tx-drop") + _int("rx-drop"),
                "txErrPkt": _int("tx-error"),
                "rxErrPkt": _int("rx-error"),
            }
        )

    return port_statuses, port_traffics


def detect_omada_switch_ifaces(client: RouterOSClient) -> set[str]:
    """Detect router bridge ports whose LLDP neighbor is an Omada/managed switch."""
    omada_switch_ifaces: set[str] = set()
    try:
        for nb in client.get_list("/ip/neighbor"):
            platform = str(nb.get("platform") or "").lower()
            caps = str(nb.get("system-caps") or "").lower()
            desc = str(nb.get("system-description") or "").lower()
            if "omada" in platform or "switch" in desc:
                if "bridge" in caps or "switch" in desc:
                    raw_if = str(nb.get("interface") or "")
                    for part in raw_if.split(","):
                        part = part.strip()
                        if part and part != "bridge":
                            omada_switch_ifaces.add(part)
    except RouterOSError:
        pass
    return omada_switch_ifaces


def read_rb5009_dhcp_pool_util(client: RouterOSClient, lease_count: int) -> int:
    """Compute DHCP pool utilization percentage from /ip/pool (fallback to /23 estimate)."""
    try:
        pools = client.get_list("/ip/pool")
        total = 0
        used = 0
        for row in pools:
            try:
                t = int(row.get("total", 0))
                u = int(row.get("used", 0))
                if t > 0:
                    total += t
                    used += u
            except (TypeError, ValueError):
                continue
        if total > 0:
            return max(0, min(100, int(round(used * 100 / total))))
    except RouterOSError:
        pass
    return min(100, int(round(lease_count * 100 / 254)))


def read_rb5009_wired_and_dhcp_clients(
    client: RouterOSClient,
    traffic_tracker: ConnectionTrafficTracker | None = None,
    *,
    ports: Sequence[GatewayPortConfig | dict[str, Any]] | None = None,
    exclude_omada_switch_ports: bool = True,
    exclude_ports: Sequence[str] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    ensure_vendor_on_path()
    from open_omada_device_agent.util.mac_format import to_omada

    port_defs = _ports_to_dicts(ports)
    port_by_ros_if = {p["ros_if"]: p["port"] for p in port_defs}
    fallback_lan_port = next((p["port"] for p in port_defs if p["ros_if"] == "bridge"), port_defs[-1]["port"])

    wifi_macs: set[str] = set()
    try:
        for reg in client.get_list("/caps-man/registration-table"):
            raw = str(reg.get("mac-address") or "").strip()
            if raw:
                try:
                    wifi_macs.add(normalize_mac(raw))
                except ValueError:
                    pass
    except RouterOSError:
        pass

    excluded_ifaces: set[str] = {str(x).strip() for x in exclude_ports if str(x).strip()}
    if exclude_omada_switch_ports:
        excluded_ifaces |= detect_omada_switch_ifaces(client)
    if excluded_ifaces:
        log.debug("Excluding uplink port(s) from gateway client list: %s", sorted(excluded_ifaces))

    port_by_mac: dict[str, int] = {}
    try:
        for host in client.get_list("/interface/bridge/host"):
            if str(host.get("local", "")).lower() == "true":
                continue
            raw = str(host.get("mac-address") or "").strip()
            iface = str(host.get("on-interface") or host.get("interface") or "")
            if not raw or iface.startswith("cap") or iface in excluded_ifaces:
                continue
            try:
                mac = normalize_mac(raw)
            except ValueError:
                continue
            port_by_mac[mac] = port_by_ros_if.get(iface, fallback_lan_port)
    except RouterOSError:
        pass

    ip_name_by_mac: dict[str, tuple[str, str, int]] = {}
    dhcp_clients: list[dict[str, Any]] = []
    try:
        for lease in client.get_list("/ip/dhcp-server/lease"):
            if str(lease.get("status", "")).lower() != "bound":
                continue
            raw_mac = str(lease.get("active-mac-address") or lease.get("mac-address") or "").strip()
            ip = str(lease.get("active-address") or lease.get("address") or "").strip()
            if not raw_mac or not ip:
                continue
            try:
                mac = normalize_mac(raw_mac)
            except ValueError:
                continue
            name = str(lease.get("host-name") or lease.get("comment") or "").strip()
            lease_sec = parse_uptime_seconds(lease.get("expires-after")) or 600
            ip_name_by_mac[mac] = (ip, name, lease_sec)
            entry: dict[str, Any] = {"mac": to_omada(mac), "ip": ip, "leaseTime": lease_sec}
            if name:
                entry["name"] = name
            dhcp_clients.append(entry)
    except RouterOSError:
        pass

    try:
        for arp in client.get_list("/ip/arp"):
            if str(arp.get("disabled", "")).lower() == "true" or str(arp.get("invalid", "")).lower() == "true":
                continue
            raw_mac = str(arp.get("mac-address") or "").strip()
            ip = str(arp.get("address") or "").strip()
            if not raw_mac or not ip:
                continue
            try:
                mac = normalize_mac(raw_mac)
            except ValueError:
                continue
            ip_name_by_mac.setdefault(mac, (ip, "", 600))
    except RouterOSError:
        pass

    wired_candidates: list[tuple[str, int, str, str]] = []
    for mac, port_num in sorted(port_by_mac.items()):
        if mac in wifi_macs:
            continue
        ip, name, _ = ip_name_by_mac.get(mac, ("", "", 0))
        if not ip:
            continue
        wired_candidates.append((mac, port_num, ip, name))

    stats_by_ip: dict[str, tuple[int, int, int, int, int]] = {}
    if traffic_tracker is not None and wired_candidates:
        stats_by_ip = traffic_tracker.poll(client, {ip for _, _, ip, _ in wired_candidates})

    wired_clients: list[dict[str, Any]] = []
    now_ts = int(time.time())
    for mac, port_num, ip, name in wired_candidates:
        tx_b, rx_b, tx_p, rx_p, tx_bps = stats_by_ip.get(ip, (0, 0, 0, 0, 0))
        c_entry: dict[str, Any] = {
            "mac": to_omada(mac),
            "ip": ip,
            "port": port_num,
            "vid": 1,
            "tx": tx_b,
            "rx": rx_b,
            "txP": tx_p,
            "rxP": rx_p,
            "txT": tx_bps,
            "time": 3600,
            "firstSeen": now_ts - 3600,
            "authed": 1,
            "ipv6List": [],
        }
        if name:
            c_entry["name"] = name
        wired_clients.append(c_entry)

    return wired_clients, dhcp_clients


def build_gateway_discovery(
    cfg: GatewayProbeConfig,
    metrics: dict[str, Any],
    seq: int,
    *,
    controller_id: str = "",
    is_factory: bool = True,
) -> dict[str, Any]:
    ensure_vendor_on_path()
    from open_omada_device_agent.adapters.inbound.ecsp.protocol import MessageType, build_message
    from open_omada_device_agent.util.mac_format import to_omada

    body = {
        "deviceInfo": {
            "ip": cfg.ip,
            "isFactory": is_factory,
            "name": cfg.name,
            "model": cfg.model,
            "modelVer": cfg.model_version,
            "modelVersion": cfg.model_version,
            "fwVer": cfg.firmware_version,
            "firmwareVersion": cfg.firmware_version,
            "hwVer": cfg.hardware_version,
            "hardwareVersion": cfg.hardware_version,
            "upTime": metrics["uptime"],
            "cpuUti": metrics["cpu"],
            "memUti": metrics["mem"],
            "mainMac": to_omada(normalize_mac(cfg.mac)),
        },
        "deviceMisc": {
            "modelType": "NORMAL",
        },
        "controller": {
            "controllerId": controller_id,
            "destOmadacId": controller_id,
        },
    }
    return build_message(
        mac=cfg.mac,
        msg_type=MessageType.DISCOVERY,
        body=body,
        version=cfg.ecsp_version,
        ver_cap=cfg.ecsp_ver_cap,
        seq=seq,
        device=cfg.device_type,
        timestamp=int(time.time() * 1000),
    )


def _gateway_probe_config_from_proxy(
    proxy_cfg: ProxyConfig,
    ros: RouterOSClient,
    *,
    device_type: str = "gateway",
) -> GatewayProbeConfig:
    gw = proxy_cfg.gateway or GatewayConfig(routeros=proxy_cfg.capsman or proxy_cfg.dhcp_router)
    resolved_mac, resolved_lan_mac = resolve_gateway_macs(ros, mac=gw.mac, lan_mac=gw.lan_mac)
    return GatewayProbeConfig(
        controller_host=proxy_cfg.omada.host,
        discovery_port=proxy_cfg.omada.discovery_port,
        manage_port=proxy_cfg.omada.manage_port,
        device_type=device_type,
        mac=resolved_mac,
        lan_mac=resolved_lan_mac,
        ip=gw.device_ip or (gw.routeros.host if gw.routeros else "192.168.10.1"),
        name=gw.name,
        model=gw.model,
        model_version=gw.model_version,
        hardware_version=gw.hardware_version,
        firmware_version=gw.firmware_version,
        username=proxy_cfg.omada.device_username,
        password=proxy_cfg.omada.device_password,
        ecsp_version=gw.ecsp_version,
        ecsp_ver_cap=gw.ecsp_ver_cap,
        inform_interval=gw.inform_interval,
        exclude_omada_switch_ports=gw.exclude_omada_switch_ports,
        exclude_ports=gw.exclude_ports,
        ports=gw.ports,
    )


_GATEWAY_SET_META_KEYS = frozenset({"sequenceId", "configVersion", "configVersionInc"})
_GATEWAY_REBUILD_META_KEYS = frozenset({"configVersion", "errorCode", "errCode", "errcode", "reset", "resetConfig"})


def build_gateway_section_results(
    body: dict[str, Any],
    *,
    errcode: int = 0,
    meta_keys: frozenset[str] = _GATEWAY_SET_META_KEYS,
) -> dict[str, Any]:
    """Build per-section uiConfigSync results (``{"errCode": n, ...}``) for OSG SET/REBUILD."""
    results: dict[str, Any] = {}
    code = int(errcode)
    for key, value in body.items():
        if key in meta_keys or not isinstance(value, dict):
            continue
        section: dict[str, Any] = {"errCode": code}
        for sub_key, sub_val in value.items():
            if isinstance(sub_val, list):
                item_results = [
                    {"id": item["id"], "errCode": code}
                    for item in sub_val
                    if isinstance(item, dict) and "id" in item
                ]
                if item_results:
                    section[sub_key] = item_results
        results[key] = section
    return results


def build_gateway_set_response(
    set_body: dict[str, Any],
    *,
    current_config_version: int,
    errcode: int = 0,
) -> tuple[dict[str, Any], int]:
    """Build an ECSP v2 BaseConfigResponse body for a gateway SET_REQUEST.

    Returns ``(response_body, updated_config_version)``. Uses lowercase ``errcode``,
    derives the new absolute ``configVersion`` when the controller sends
    ``configVersionInc``, and includes per-section ``errCode`` acknowledgements
    required by ``uiConfigSync`` 1.1.
    """
    code = int(errcode)
    base_version = max(0, int(current_config_version))
    abs_ver = set_body.get("configVersion")
    ver_inc = set_body.get("configVersionInc")
    if abs_ver is not None:
        try:
            applied_version = int(abs_ver)
        except (TypeError, ValueError):
            applied_version = base_version
    elif ver_inc is not None:
        try:
            applied_version = base_version + max(0, int(ver_inc))
        except (TypeError, ValueError):
            applied_version = base_version
    else:
        applied_version = base_version

    resp_version = base_version if code != 0 else applied_version
    resp: dict[str, Any] = {
        "errcode": code,
        "configVersion": resp_version,
    }
    if set_body.get("sequenceId") is not None:
        try:
            resp["sequenceId"] = int(set_body["sequenceId"])
        except (TypeError, ValueError):
            resp["sequenceId"] = set_body["sequenceId"]
    resp.update(build_gateway_section_results(set_body, errcode=code))
    return resp, resp_version


def build_gateway_rebuild_cfg_result(
    rb_body: dict[str, Any],
    *,
    errcode: int = 0,
) -> dict[str, Any] | None:
    """Build one ``cfgResults.setResults`` entry when REBUILD_RESPONSE carries config."""
    sections = build_gateway_section_results(
        rb_body,
        errcode=int(errcode),
        meta_keys=_GATEWAY_REBUILD_META_KEYS,
    )
    if not sections:
        return None
    return {"errcode": int(errcode), **sections}


def build_gateway_inform_preview(proxy_cfg: ProxyConfig) -> dict[str, Any]:
    """Build a single read-only INFORM preview dict for `omada-mikrotik inspect`."""
    ensure_vendor_on_path()
    from open_omada_device_agent.projections.inform import format_uptime

    gw_conn = (proxy_cfg.gateway.routeros if proxy_cfg.gateway else None) or proxy_cfg.capsman or proxy_cfg.dhcp_router
    if gw_conn is None:
        raise RuntimeError("Gateway inspect requires [gateway.routeros], [capsman], or [dhcp_router]")
    ros = RouterOSClient(gw_conn)
    cfg = _gateway_probe_config_from_proxy(proxy_cfg, ros)
    metrics = read_rb5009_metrics(ros)
    port_statuses, port_traffics = read_rb5009_ports_and_traffic(ros, cfg.mac, ports=cfg.ports)
    tracker = ConnectionTrafficTracker()
    wired_clients, dhcp_clients = read_rb5009_wired_and_dhcp_clients(
        ros,
        traffic_tracker=tracker,
        ports=cfg.ports,
        exclude_omada_switch_ports=cfg.exclude_omada_switch_ports,
        exclude_ports=cfg.exclude_ports,
    )
    return {
        "deviceInfo": {
            "ip": cfg.ip,
            "fac": 0,
            "name": cfg.name,
            "model": cfg.model,
            "modelVer": cfg.model_version,
            "fwVer": cfg.firmware_version,
            "hwVer": cfg.hardware_version,
            "time": format_uptime(metrics["uptime"]),
            "cu": metrics["cpu"],
            "mu": metrics["mem"],
            "temp": metrics["temp"],
            "txRate": 0,
            "rxRate": 0,
            "ipv6List": [],
        },
        "portInfo": {"portInfos": port_statuses},
        "trafficStat": {"trafficStats": port_traffics},
        "client": {"clients": wired_clients},
        "dhcpClient": {"clientsCount": len(dhcp_clients)},
    }


def run_gateway_agent(
    proxy_cfg: ProxyConfig,
    *,
    device_type: str = "gateway",
    once: bool = False,
    dump_tx: bool = False,
    clear_state: bool = False,
) -> int:
    ensure_vendor_on_path()
    from open_omada_device_agent.adapters.inbound.ecsp.crypto import calculate_md5_mode_auth
    from open_omada_device_agent.adapters.inbound.ecsp.protocol import (
        MessageType,
        build_message,
        decode_frame,
        encode_frame,
        message_type_name,
        recv_tcp_message,
        send_tcp_message,
    )
    from open_omada_device_agent.projections.inform import format_uptime

    gw_conn = (proxy_cfg.gateway.routeros if proxy_cfg.gateway else None) or proxy_cfg.capsman or proxy_cfg.dhcp_router
    if gw_conn is None:
        raise RuntimeError("config.toml must define [gateway.routeros] or [capsman] pointing to the MikroTik router")
    if not proxy_cfg.omada.host:
        raise RuntimeError("config.toml must define [omada] host")

    ros = RouterOSClient(gw_conn)
    cfg = _gateway_probe_config_from_proxy(proxy_cfg, ros, device_type=device_type)

    vlan_reconciler: MikroTikVlanReconciler | None = None
    if proxy_cfg.gateway is not None and proxy_cfg.gateway.vlan_write_enabled:
        write_conn = proxy_cfg.gateway.write_routeros or gw_conn
        vlan_reconciler = MikroTikVlanReconciler(
            RouterOSClient(write_conn),
            bridge=proxy_cfg.gateway.vlan_bridge,
            lan_interface_list=proxy_cfg.gateway.vlan_lan_interface_list,
            managed_prefix=proxy_cfg.gateway.vlan_managed_prefix,
        )
        log.info(
            "Gateway VLAN write mode ENABLED (bridge=%s, lan_list=%s, prefix=%s)",
            proxy_cfg.gateway.vlan_bridge,
            proxy_cfg.gateway.vlan_lan_interface_list,
            proxy_cfg.gateway.vlan_managed_prefix,
        )

    gw_id = proxy_cfg.gateway.id if proxy_cfg.gateway else "gateway"
    state_path = proxy_cfg.state_dir / gw_id / "managed-state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)

    def _load_state() -> dict[str, Any] | None:
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("mac") == cfg.mac and data.get("controller_id"):
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return None

    def _save_state(
        controller_host: str,
        adopt_port: int,
        controller_id: str,
        config_version: int = 0,
    ) -> None:
        state_path.write_text(
            json.dumps(
                {
                    "mac": cfg.mac,
                    "controller_host": controller_host,
                    "adopt_port": adopt_port,
                    "controller_id": controller_id,
                    "config_version": int(config_version),
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    def _clear_state() -> None:
        try:
            state_path.unlink()
        except FileNotFoundError:
            pass

    if clear_state:
        _clear_state()

    reconnect_attempts = 0
    max_reconnect = max(1, proxy_cfg.omada.managed_reconnect_attempts)
    while not once:
        saved = _load_state()
        if saved is None or reconnect_attempts >= max_reconnect:
            break
        reconnect_attempts += 1
        log.info(
            "Saved gateway managed state found (attempt %d/%d); reconnecting %s to %s:%s",
            reconnect_attempts,
            max_reconnect,
            cfg.mac,
            saved["controller_host"],
            saved["adopt_port"],
        )
        saved_cfg_ver = int(saved.get("config_version", 0))
        # First attempt uses REBUILD_REQUEST at saved configVersion; subsequent
        # attempts fall back to full negotiation (configVersion=0) if rebuild fails.
        attempt_cfg_ver = saved_cfg_ver if reconnect_attempts == 1 else 0
        forgotten = _run_gateway_tcp(
            cfg,
            ros,
            controller_host=str(saved["controller_host"]),
            adopt_port=int(saved["adopt_port"]),
            controller_id=str(saved["controller_id"]),
            initial_config_version=attempt_cfg_ver,
            managed_reconnect=True,
            dump_tx=dump_tx,
            vlan_reconciler=vlan_reconciler,
            on_adopted=_save_state,
            on_forgotten=_clear_state,
            build_message=build_message,
            MessageType=MessageType,
            message_type_name=message_type_name,
            recv_message=lambda s: recv_tcp_message(s)[0],
            send_message=send_tcp_message,
            calculate_md5_mode_auth=calculate_md5_mode_auth,
            format_uptime=format_uptime,
        )
        if forgotten:
            break
        time.sleep(proxy_cfg.omada.reconnect_delay)

    # All direct reconnect attempts failed (e.g. controller marked device Pending
    # or forgot it); advertise as factory-ready on UDP discovery so re-adoption works.
    if reconnect_attempts >= max_reconnect:
        log.warning(
            "Direct managed reconnect failed %d times; falling back to UDP discovery",
            reconnect_attempts,
        )

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.bind(("0.0.0.0", 0))
    sock.settimeout(1.0)
    log.info(
        "Gateway UDP bound on %s; sending device=%r model=%s v%s fw=%s mac=%s -> %s:%d",
        sock.getsockname(),
        cfg.device_type,
        cfg.model,
        cfg.model_version,
        cfg.firmware_version,
        cfg.mac,
        cfg.controller_host,
        cfg.discovery_port,
    )

    seq = 1
    next_send = 0.0
    last_adopt_finished = 0.0
    deadline: float | None = None
    try:
        while True:
            now = time.monotonic()
            if now >= next_send:
                metrics = read_rb5009_metrics(ros)
                msg = build_gateway_discovery(
                    cfg,
                    metrics,
                    seq,
                    controller_id="",
                    is_factory=True,
                )
                frame = encode_frame(msg)
                sock.sendto(frame, (cfg.controller_host, cfg.discovery_port))
                log.info(
                    "TX GW DISCOVERY seq=%d device=%s isFactory=True bytes=%d -> %s:%d",
                    seq,
                    cfg.device_type,
                    len(frame),
                    cfg.controller_host,
                    cfg.discovery_port,
                )
                seq += 1
                next_send = now + proxy_cfg.omada.discovery_interval
                deadline = now + 3.0 if once else None
            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                if once and deadline is not None and time.monotonic() >= deadline:
                    return 0
                continue

            rx = decode_frame(data)
            hdr = rx.get("header") or {}
            body = rx.get("body") or {}
            mtype = int(hdr.get("type", -1))
            if dump_tx:
                log.info("RX UDP %s (%d) from %s: %s", message_type_name(mtype), mtype, addr, json.dumps(rx))
            else:
                log.info("RX UDP %s (%d) from %s", message_type_name(mtype), mtype, addr)
            if mtype == MessageType.PRE_ADOPT_REQUEST:
                if time.monotonic() - last_adopt_finished < 5.0:
                    log.info("Ignoring duplicate PRE_ADOPT_REQUEST")
                    continue
                controller_id = str(hdr.get("dest") or body.get("controllerId") or "")
                adopt_port = int(body.get("adoptPort") or cfg.manage_port)
                _run_gateway_tcp(
                    cfg,
                    ros,
                    controller_host=addr[0],
                    adopt_port=adopt_port,
                    controller_id=controller_id,
                    managed_reconnect=False,
                    dump_tx=dump_tx,
                    vlan_reconciler=vlan_reconciler,
                    on_adopted=_save_state,
                    on_forgotten=_clear_state,
                    build_message=build_message,
                    MessageType=MessageType,
                    message_type_name=message_type_name,
                    recv_message=lambda s: recv_tcp_message(s)[0],
                    send_message=send_tcp_message,
                    calculate_md5_mode_auth=calculate_md5_mode_auth,
                    format_uptime=format_uptime,
                )
                last_adopt_finished = time.monotonic()
    except KeyboardInterrupt:
        return 0
    finally:
        sock.close()


def run_gateway_probe(
    config_path: str | Path,
    *,
    device_type: str = "gateway",
    once: bool = False,
    dump_tx: bool = False,
    clear_state: bool = False,
) -> int:
    proxy_cfg = load_config(config_path)
    return run_gateway_agent(
        proxy_cfg,
        device_type=device_type,
        once=once,
        dump_tx=dump_tx,
        clear_state=clear_state,
    )


def _run_gateway_tcp(
    cfg: GatewayProbeConfig,
    ros: RouterOSClient,
    *,
    controller_host: str,
    adopt_port: int,
    controller_id: str,
    initial_config_version: int = 0,
    managed_reconnect: bool = False,
    dump_tx: bool = False,
    vlan_reconciler: MikroTikVlanReconciler | None = None,
    on_adopted: Any = None,
    on_forgotten: Any = None,
    build_message: Any,
    MessageType: Any,
    message_type_name: Any,
    recv_message: Any,
    send_message: Any,
    calculate_md5_mode_auth: Any,
    format_uptime: Any,
) -> bool:
    from open_omada_device_agent.util.mac_format import to_omada

    log.info("Opening GW TLS session to %s:%d (controllerId=%s)", controller_host, adopt_port, controller_id)
    raw = socket.create_connection((controller_host, adopt_port), timeout=10.0)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    tls = ctx.wrap_socket(raw, server_hostname=controller_host)
    tls.settimeout(15.0)
    seq = 1

    def tx(
        msg_type: int,
        body: dict[str, Any],
        *,
        resp_seq: int | None = None,
        error: int = 0,
        summary: str = "",
    ) -> None:
        nonlocal seq
        use_seq = seq if resp_seq is None else resp_seq
        if resp_seq is None:
            seq += 1
        msg = build_message(
            mac=cfg.mac,
            msg_type=msg_type,
            body=body,
            version=cfg.ecsp_version,
            ver_cap=cfg.ecsp_ver_cap,
            seq=use_seq,
            device=cfg.device_type,
            dest=controller_id or None,
            error=error,
            timestamp=int(time.time() * 1000),
        )
        if dump_tx:
            log.info("TX/TCP %s seq=%s: %s", message_type_name(msg_type), use_seq, json.dumps(msg))
        elif summary:
            log.info("TX/TCP %s seq=%s (%s)", message_type_name(msg_type), use_seq, summary)
        else:
            log.info("TX/TCP %s seq=%s", message_type_name(msg_type), use_seq)
        send_message(tls, msg)

    def _log_rx(label: str, msg: dict[str, Any]) -> None:
        mtype = int(msg["header"]["type"])
        if dump_tx:
            log.info("%s %s (%d): %s", label, message_type_name(mtype), mtype, json.dumps(msg))
        elif mtype == MessageType.INFORM_RESPONSE or int(msg["header"].get("error", 0)) != 0:
            log.info(
                "%s %s seq=%s error=%s",
                label,
                message_type_name(mtype),
                msg["header"].get("seq"),
                msg["header"].get("error"),
            )
        else:
            log.debug("%s %s (%d) error=%s", label, message_type_name(mtype), mtype, msg["header"].get("error"))

    try:
        metrics = read_rb5009_metrics(ros)
        omada_mac = to_omada(normalize_mac(cfg.mac))
        dev_info = {
            "ip": cfg.ip,
            "isFactory": not managed_reconnect,
            "name": cfg.name,
            "model": cfg.model,
            "modelVer": cfg.model_version,
            "modelVersion": cfg.model_version,
            "fwVer": cfg.firmware_version,
            "firmwareVersion": cfg.firmware_version,
            "hwVer": cfg.hardware_version,
            "hardwareVersion": cfg.hardware_version,
            "upTime": metrics["uptime"],
            "cpuUti": metrics["cpu"],
            "memUti": metrics["mem"],
            "mainMac": omada_mac,
        }
        current_config_version = max(0, int(initial_config_version))
        use_rebuild = bool(managed_reconnect and current_config_version > 0)
        tx(
            MessageType.PRE_CONNECT_INFO,
            {
                "needUsername": True,
                "rebuild": 1 if use_rebuild else 0,
                "secureCap": 0,
                "deviceInfo": dev_info,
                "deviceMisc": {"modelType": "NORMAL"},
                "controller": {"controllerId": controller_id, "destOmadacId": controller_id if use_rebuild else ""},
            },
        )
        rx = recv_message(tls)
        _log_rx("RX/TCP", rx)
        pre_body = rx.get("body") or {}
        rand_ctrl = str(pre_body.get("randomKeyForDeviceVerify", ""))
        username = str(pre_body.get("username") or cfg.username)
        rand_sys = str(uuid.uuid4())
        device_auth = calculate_md5_mode_auth(username, cfg.password, rand_ctrl)
        tx(
            MessageType.DEVICE_VERIFY_INFO,
            {
                "auth": device_auth,
                "randomKeyForSystemVerify": rand_sys,
                "cipherType": 5,
            },
        )
        rx = recv_message(tls)
        _log_rx("RX/TCP", rx)
        tx(MessageType.SYSTEM_VERIFY_RESULT, {})
        rx = recv_message(tls)
        _log_rx("RX/TCP", rx)

        pending_cfg_results: list[dict[str, Any]] = []
        if use_rebuild:
            tx(MessageType.REBUILD_REQUEST, {"configVersion": current_config_version})
            rx = recv_message(tls)
            _log_rx("RX/TCP", rx)
            rb_hdr = rx.get("header") or {}
            rb_body = rx.get("body") or {}
            rb_err = int(rb_hdr.get("error") or rb_body.get("errorCode") or rb_body.get("errCode") or 0)
            if rb_err != 0:
                raise RuntimeError(f"REBUILD_REQUEST rejected with error={rb_err}")
            if isinstance(rb_body.get("configVersion"), int) and rb_body["configVersion"] > current_config_version:
                current_config_version = int(rb_body["configVersion"])
            log.info(
                "REBUILD_RESPONSE keys=%s network_sample=%s",
                sorted(rb_body.keys()),
                (
                    list(rb_body["network"]["networks"][0].keys())
                    if isinstance(rb_body.get("network"), dict)
                    and isinstance(rb_body["network"].get("networks"), list)
                    and rb_body["network"]["networks"]
                    and isinstance(rb_body["network"]["networks"][0], dict)
                    else None
                ),
            )
            rb_apply_err = 0
            if vlan_reconciler is not None and isinstance(rb_body.get("network"), dict):
                try:
                    vlan_summary = vlan_reconciler.reconcile_from_set_request(rb_body)
                    if vlan_summary.upserted or vlan_summary.deleted or vlan_summary.errors:
                        log.info(
                            "Gateway VLAN reconcile (rebuild): upserted=%s deleted=%s errors=%s",
                            vlan_summary.upserted,
                            vlan_summary.deleted,
                            vlan_summary.errors,
                        )
                    if vlan_summary.errors:
                        rb_apply_err = 1
                except Exception as exc:  # noqa: BLE001
                    log.error("Gateway VLAN reconcile on rebuild failed: %s", exc)
                    rb_apply_err = 1
            rb_cfg_result = build_gateway_rebuild_cfg_result(rb_body, errcode=rb_apply_err)
            if rb_cfg_result is not None:
                pending_cfg_results.append(rb_cfg_result)
            log.info(
                "Gateway %s (%s) rebuilt session with controller %s (configVersion=%d)",
                cfg.name,
                omada_mac,
                controller_host,
                current_config_version,
            )
        else:
            wan_macs = build_wan_default_macs(cfg.mac, ports=cfg.ports)
            adopt_info = {
                "model": cfg.model,
                "modelVer": cfg.model_version,
                "fwVer": cfg.firmware_version,
                "hwVer": cfg.hardware_version,
                "time": metrics["uptime"],
                "name": cfg.name,
                "mainMac": omada_mac,
                "lanMac": to_omada(normalize_mac(cfg.lan_mac)),
                "wanDefaultMacs": wan_macs,
                "extraWanDefaultMacs": [],
            }
            tx(
                MessageType.DEVICE_NEGOTIATION,
                {
                    "configVersion": 0,
                    "devCap": build_er7206_dev_cap(cfg.mac, ports=cfg.ports),
                    "deviceInfo": adopt_info,
                    "controller": {"controllerId": controller_id},
                    "components": {},
                    "components_v2": {
                        "system": "1.0",
                        "configVersion": "1.0",
                        "time": "1.1",
                        "informInterval": "1.2",
                        "uiConfigSync": "1.1",
                        "devInform": "1.0",
                        "port": "1.4",
                        "portInfo": "1.0",
                        "trafficStat": "1.0",
                        "client": "1.0",
                        "clientInform": "1.0",
                        "dhcpClient": "1.1",
                        "lldp": "1.0",
                        "wanIpv4": "2.8",
                        "network": "1.5",
                    },
                    "deviceMisc": {"modelType": "NORMAL"},
                },
            )
            rx = recv_message(tls)
            _log_rx("RX/TCP", rx)
            sys_neg_body = rx.get("body") or {}
            if isinstance(sys_neg_body.get("configVersion"), int) and sys_neg_body["configVersion"] > current_config_version:
                current_config_version = int(sys_neg_body["configVersion"])

            tx(MessageType.INIT_SYNC_RESULT, {"errorCode": 0})
            rx = recv_message(tls)
            _log_rx("RX/TCP", rx)
            log.info(
                "Gateway %s (%s) online with controller %s (configVersion=%d)",
                cfg.name,
                omada_mac,
                controller_host,
                current_config_version,
            )

        if on_adopted is not None:
            on_adopted(controller_host, adopt_port, controller_id, current_config_version)

        tls.settimeout(2.0)
        next_inform = 0.0
        next_latency_probe = 0.0
        cached_latency_ms = 1
        last_dhcp_clients: list[dict[str, Any]] = []
        prev_counters: dict[int, tuple[float, int, int, int, int]] = {}
        traffic_tracker = ConnectionTrafficTracker()
        port_defs = _ports_to_dicts(cfg.ports)
        wan_ports = {p["port"] for p in port_defs if p["mode"] == 0}
        while True:
            now = time.monotonic()
            if now >= next_inform:
                if now >= next_latency_probe:
                    cached_latency_ms = measure_wan_latency_ms()
                    next_latency_probe = now + 60.0
                metrics = read_rb5009_metrics(ros)
                port_statuses, port_traffics = read_rb5009_ports_and_traffic(
                    ros,
                    cfg.mac,
                    ports=cfg.ports,
                    wan_latency_ms=cached_latency_ms,
                )
                wan_tx_rate = 0
                wan_rx_rate = 0
                for pt in port_traffics:
                    pnum = int(pt["port"])
                    cur = (now, int(pt["tx"]), int(pt["rx"]), int(pt["txP"]), int(pt["rxP"]))
                    prev = prev_counters.get(pnum)
                    tx_bps = 0
                    rx_bps = 0
                    if prev is not None and now > prev[0]:
                        dt = now - prev[0]
                        tx_bps = max(0, int((cur[1] - prev[1]) / dt))
                        rx_bps = max(0, int((cur[2] - prev[2]) / dt))
                        # Omada OsgPortTraffic txR/rxR are in KB/s (UI multiplies by 8000 for bps).
                        pt["txR"] = round(tx_bps / 1000)
                        pt["rxR"] = round(rx_bps / 1000)
                        pt["txPR"] = max(0, int((cur[3] - prev[3]) / dt))
                        pt["rxPR"] = max(0, int((cur[4] - prev[4]) / dt))
                    prev_counters[pnum] = cur
                    if pnum in wan_ports:
                        wan_tx_rate += tx_bps
                        wan_rx_rate += rx_bps
                wired_clients, dhcp_clients = read_rb5009_wired_and_dhcp_clients(
                    ros,
                    traffic_tracker=traffic_tracker,
                    ports=cfg.ports,
                    exclude_omada_switch_ports=cfg.exclude_omada_switch_ports,
                    exclude_ports=cfg.exclude_ports,
                )
                last_dhcp_clients = dhcp_clients
                dhcp_util = read_rb5009_dhcp_pool_util(ros, len(dhcp_clients))
                inform_info = {
                    "ip": cfg.ip,
                    "fac": 0,
                    "name": cfg.name,
                    "model": cfg.model,
                    "modelVer": cfg.model_version,
                    "fwVer": cfg.firmware_version,
                    "hwVer": cfg.hardware_version,
                    "time": format_uptime(metrics["uptime"]),
                    "cu": metrics["cpu"],
                    "mu": metrics["mem"],
                    "temp": metrics["temp"],
                    "txRate": wan_tx_rate,
                    "rxRate": wan_rx_rate,
                    "ipv6List": [],
                }
                lan_port_num = next(
                    (p["port"] for p in port_defs if p["ros_if"] == "bridge"),
                    port_defs[-1]["port"],
                )
                lan_traffic = next((pt for pt in port_traffics if int(pt["port"]) == lan_port_num), None)
                network_traffics = [
                    {
                        "vlan": 1,
                        "ip": cfg.ip,
                        "tx": int(lan_traffic["tx"]) if lan_traffic else 0,
                        "rx": int(lan_traffic["rx"]) if lan_traffic else 0,
                        "dhcpsOffer": len(dhcp_clients),
                        "dhcpsUtil": dhcp_util,
                    }
                ]
                inform_body: dict[str, Any] = {
                    "needReply": 1,
                    "deviceInfo": inform_info,
                    "portInfo": {"portInfos": port_statuses},
                    "trafficStat": {"trafficStats": port_traffics},
                    "networkTraffic": {"networkTraffics": network_traffics},
                    "client": {"clients": wired_clients},
                    "dhcpClient": {"clients": dhcp_clients},
                }
                if pending_cfg_results:
                    inform_body["cfgResults"] = {"setResults": list(pending_cfg_results)}
                tx(
                    MessageType.INFORM_REQUEST,
                    inform_body,
                    summary=(
                        f"ports={len(port_statuses)} clients={len(wired_clients)} "
                        f"dhcp={len(dhcp_clients)} wan_tx={wan_tx_rate}B/s wan_rx={wan_rx_rate}B/s"
                    ),
                )
                next_inform = now + cfg.inform_interval
            try:
                rx = recv_message(tls)
            except socket.timeout:
                continue
            mtype = int(rx["header"]["type"])
            rx_seq = rx["header"].get("seq")
            _log_rx("RX/TCP POST-SYNC", rx)
            if mtype == MessageType.INFORM_RESPONSE and int(rx["header"].get("error", 0)) == 0:
                if pending_cfg_results:
                    pending_cfg_results.clear()
            elif mtype == MessageType.SET_REQUEST:
                set_body = rx.get("body") or {}
                log.info(
                    "SET_REQUEST seq=%s keys=%s seqId=%s cfgVer=%s cfgVerInc=%s",
                    rx_seq,
                    sorted(set_body.keys()),
                    set_body.get("sequenceId"),
                    set_body.get("configVersion"),
                    set_body.get("configVersionInc"),
                )
                set_errcode = 0
                if vlan_reconciler is not None and "network" in set_body:
                    vlan_summary = vlan_reconciler.reconcile_from_set_request(set_body)
                    if vlan_summary.upserted or vlan_summary.deleted or vlan_summary.errors:
                        log.info(
                            "VLAN reconcile: upserted=%s deleted=%s errors=%s",
                            vlan_summary.upserted,
                            vlan_summary.deleted,
                            vlan_summary.errors,
                        )
                    if vlan_summary.errors:
                        set_errcode = 1
                resp_body, new_ver = build_gateway_set_response(
                    set_body,
                    current_config_version=current_config_version,
                    errcode=set_errcode,
                )
                if new_ver != current_config_version:
                    current_config_version = new_ver
                    if on_adopted is not None:
                        on_adopted(controller_host, adopt_port, controller_id, current_config_version)
                section_keys = sorted(k for k in resp_body if k not in ("errcode", "sequenceId", "configVersion"))
                tx(
                    MessageType.SET_RESPONSE,
                    resp_body,
                    resp_seq=rx_seq,
                    summary=f"errcode={set_errcode} cfgVer={current_config_version} sections={','.join(section_keys)}",
                )
            elif mtype == MessageType.GET_REQUEST:
                get_body = rx.get("body") or {}
                log.info("GET_REQUEST seq=%s keys=%s", rx_seq, sorted(get_body.keys()))
                get_resp: dict[str, Any] = {"errorCode": 0}
                if "sequenceId" in get_body:
                    get_resp["sequenceId"] = get_body["sequenceId"]
                if "dhcpClient" in get_body:
                    get_resp["dhcpClient"] = {"clients": last_dhcp_clients}
                tx(MessageType.GET_RESPONSE, get_resp, resp_seq=rx_seq)
            elif mtype == MessageType.FORGET_REQUEST:
                tx(MessageType.FORGET_RESPONSE, {"errorCode": 0}, resp_seq=rx_seq)
                if on_forgotten is not None:
                    on_forgotten()
                return True
    except KeyboardInterrupt:
        raise
    except Exception as exc:
        log.warning("GW TCP session ended: %s", exc)
    finally:
        tls.close()
    return False


if __name__ == "__main__":
    import sys

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    dev_type = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else "gateway"
    run_gateway_probe(
        "config.toml",
        device_type=dev_type,
        once="--once" in sys.argv,
        dump_tx="--dump-tx" in sys.argv,
        clear_state="--clear-state" in sys.argv,
    )
