"""Phase 1 read-only adapter for legacy MikroTik CAPsMAN (`/caps-man`)."""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import logging
import time
from typing import Any

from open_omada_device_agent.adapters.outbound.openwrt.phy_rate import top_phy_rate
from open_omada_device_agent.adapters.outbound.openwrt.station_details import (
    ClientActivity,
    WIFI_MODE_11A,
    WIFI_MODE_11AC,
    WIFI_MODE_11G,
    WIFI_MODE_11NA,
    WIFI_MODE_11NG,
)
from open_omada_device_agent.contexts.clients.domain import (
    ClientRadioBand,
    ClientReadIncomplete,
    WirelessClientState,
)
from open_omada_device_agent.util.mac_format import to_omada

from ..routeros.client import RouterOSClient, RouterOSError
from ..routeros.parsers import (
    infer_band_from_str,
    normalize_mac,
    parse_bandwidth_label,
    parse_bytes_pair,
    parse_channel_spec,
    parse_rate_kbps,
    parse_signal_dbm,
    parse_uptime_seconds,
)

log = logging.getLogger("omada_mikrotik.capsman")

INFORM_SUFFIX_BY_BAND = {
    "2g": "2G",
    "5g": "5G",
    "6g": "6G",
}


@dataclass(frozen=True)
class RemoteCapInfo:
    identity: str
    name: str
    base_mac: str
    ip: str
    board: str
    version: str
    state: str
    cap_mac: str = ""


@dataclass(frozen=True)
class CapInterfaceSnapshot:
    name: str
    band: str | None
    ssid: str | None
    bssid: str | None
    channel: str | None
    bandwidth: str | None
    mode: str | None
    tx_power: str | None
    vlan_id: int | None
    disabled: bool
    running: bool


@dataclass(frozen=True)
class CapTelemetrySnapshot:
    remote_cap: RemoteCapInfo | None
    interfaces: tuple[CapInterfaceSnapshot, ...]
    clients: tuple[WirelessClientState, ...]


def parse_remote_caps(rows: list[dict[str, Any]]) -> tuple[RemoteCapInfo, ...]:
    caps: list[RemoteCapInfo] = []
    for row in rows:
        raw_mac = str(row.get("base-mac") or "").strip()
        if not raw_mac:
            continue
        try:
            base_mac = normalize_mac(raw_mac)
        except ValueError:
            continue
        raw_addr = str(row.get("address") or "").strip()
        addr_head = raw_addr.split("/", 1)[0] if raw_addr else ""
        ip = ""
        cap_mac = ""
        if addr_head:
            try:
                ip = str(ipaddress.IPv4Address(addr_head))
            except ValueError:
                try:
                    cap_mac = normalize_mac(addr_head)
                except ValueError:
                    pass
        caps.append(
            RemoteCapInfo(
                identity=str(row.get("identity") or row.get("name") or base_mac).strip(),
                name=str(row.get("name") or "").strip(),
                base_mac=base_mac,
                ip=ip,
                board=str(row.get("board") or "").strip(),
                version=str(row.get("version") or "").strip(),
                state=str(row.get("state") or "").strip(),
                cap_mac=cap_mac,
            )
        )
    return tuple(caps)


def _match_remote_cap(
    caps: tuple[RemoteCapInfo, ...],
    *,
    identity: str = "",
    base_mac: str = "",
) -> RemoteCapInfo | None:
    target_mac = normalize_mac(base_mac) if base_mac else ""
    target_id = identity.strip().lower()
    for cap in caps:
        if target_mac and cap.base_mac == target_mac:
            return cap
    for cap in caps:
        if target_id and cap.identity.lower() == target_id:
            return cap
    return None


def _mac_prefix_match(mac_a: str, mac_b: str) -> bool:
    """MikroTik AP radio MACs usually share the first 5 octets with base-mac."""
    return mac_a[:14] == mac_b[:14]


def _extract_ssid(
    iface: dict[str, Any],
    configs_by_name: dict[str, dict[str, Any]] | None = None,
) -> str | None:
    for key in ("configuration.ssid", "ssid"):
        val = str(iface.get(key) or "").strip()
        if val:
            return val
    cfg_name = str(iface.get("configuration") or "").strip()
    if cfg_name and configs_by_name and cfg_name in configs_by_name:
        val = str(configs_by_name[cfg_name].get("ssid") or "").strip()
        if val:
            return val
    return None


def _extract_vlan(
    iface: dict[str, Any],
    configs_by_name: dict[str, dict[str, Any]] | None = None,
) -> int | None:
    for key in ("datapath.vlan-id", "vlan-id"):
        val = iface.get(key)
        if val not in (None, "", "none"):
            try:
                vid = int(str(val))
                if 1 <= vid <= 4094:
                    return vid
            except ValueError:
                pass
    cfg_name = str(iface.get("configuration") or "").strip()
    if cfg_name and configs_by_name and cfg_name in configs_by_name:
        val = configs_by_name[cfg_name].get("datapath.vlan-id")
        if val not in (None, "", "none"):
            try:
                vid = int(str(val))
                if 1 <= vid <= 4094:
                    return vid
            except ValueError:
                pass
    return None


def _parse_interface(
    iface: dict[str, Any],
    configs_by_name: dict[str, dict[str, Any]] | None = None,
) -> CapInterfaceSnapshot:
    name = str(iface.get("name") or "").strip()
    channel_obs = parse_channel_spec(iface.get("current-channel"))
    band = channel_obs.band if channel_obs else None
    if band is None:
        band = infer_band_from_str(iface.get("channel.band") or iface.get("band"))
    channel = str(channel_obs.channel) if (channel_obs and channel_obs.channel is not None) else None
    bandwidth = channel_obs.bandwidth if channel_obs else parse_bandwidth_label(
        iface.get("channel.width")
    )
    mode = channel_obs.mode if channel_obs else None
    tx_power = (
        str(channel_obs.tx_power_dbm)
        if (channel_obs and channel_obs.tx_power_dbm is not None)
        else (str(iface.get("channel.tx-power")).strip() if iface.get("channel.tx-power") else None)
    )
    raw_bssid = str(iface.get("mac-address") or iface.get("radio-mac") or "").strip()
    bssid: str | None = None
    if raw_bssid:
        try:
            bssid = normalize_mac(raw_bssid)
        except ValueError:
            bssid = None
    return CapInterfaceSnapshot(
        name=name,
        band=band,
        ssid=_extract_ssid(iface, configs_by_name),
        bssid=bssid,
        channel=channel,
        bandwidth=bandwidth,
        mode=mode,
        tx_power=tx_power,
        vlan_id=_extract_vlan(iface, configs_by_name),
        disabled=str(iface.get("disabled", "")).lower() == "true",
        running=str(iface.get("running", "")).lower() == "true",
    )


def _select_interfaces_for_cap(
    cap: RemoteCapInfo | None,
    radios: list[dict[str, Any]],
    interfaces: list[dict[str, Any]],
    *,
    identity: str = "",
    base_mac: str = "",
) -> list[dict[str, Any]]:
    target_identity = (cap.identity if cap else identity).strip().lower()
    target_cap_name = (cap.name if cap else "").strip().lower()
    target_mac = cap.base_mac if cap else (normalize_mac(base_mac) if base_mac else "")

    matched_radio_macs: set[str] = set()
    matched_master_ifaces: set[str] = set()

    for radio in radios:
        r_id = str(radio.get("remote-cap-identity") or "").strip().lower()
        r_name = str(radio.get("remote-cap-name") or "").strip().lower()
        r_mac_raw = str(radio.get("radio-mac") or "").strip()
        r_mac = ""
        if r_mac_raw:
            try:
                r_mac = normalize_mac(r_mac_raw)
            except ValueError:
                pass
        if (
            (target_identity and r_id == target_identity)
            or (target_cap_name and r_name == target_cap_name)
            or (target_mac and r_mac and _mac_prefix_match(r_mac, target_mac))
        ):
            if r_mac:
                matched_radio_macs.add(r_mac)
            iface_name = str(radio.get("interface") or "").strip()
            if iface_name:
                matched_master_ifaces.add(iface_name)

    selected: list[dict[str, Any]] = []
    selected_names: set[str] = set()

    # Pass 1: master interfaces matching radio table or base MAC / identity prefix.
    for iface in interfaces:
        name = str(iface.get("name") or "").strip()
        master = str(iface.get("master-interface") or "none").strip()
        if master not in ("", "none"):
            continue
        raw_rmac = str(iface.get("radio-mac") or iface.get("mac-address") or "").strip()
        rmac = ""
        if raw_rmac:
            try:
                rmac = normalize_mac(raw_rmac)
            except ValueError:
                pass
        if (
            (name and name in matched_master_ifaces)
            or (rmac and rmac in matched_radio_macs)
            or (
                not matched_master_ifaces
                and not matched_radio_macs
                and (
                    (target_mac and rmac and _mac_prefix_match(rmac, target_mac))
                    or (target_identity and name.lower().startswith(target_identity))
                )
            )
        ):
            selected.append(iface)
            if name:
                selected_names.add(name)

    # Pass 2: virtual slave CAP interfaces attached to selected masters.
    for iface in interfaces:
        master = str(iface.get("master-interface") or "none").strip()
        if master in selected_names:
            selected.append(iface)
            name = str(iface.get("name") or "").strip()
            if name:
                selected_names.add(name)

    return selected


def infer_client_wifi_mode(
    band: ClientRadioBand | None,
    tx_rate_raw: Any,
    rx_rate_raw: Any,
    iface_mode: str = "",
) -> int | None:
    """Infer Omada ``pm`` Wi-Fi mode enum from RouterOS registration rate strings."""
    if band is None:
        return None
    rate_text = f"{tx_rate_raw or ''} {rx_rate_raw or ''}".lower()
    mode_text = (iface_mode or "").lower()
    has_ht_width = any(tok in rate_text for tok in ("20mhz", "40mhz", "80mhz", "160mhz", "/1s", "/2s", "/3s", "/4s", "ht", "sgi"))
    if band is ClientRadioBand.TWO_G:
        if has_ht_width or "n" in mode_text:
            return WIFI_MODE_11NG
        return WIFI_MODE_11G
    # 5 GHz (or 6 GHz)
    if "80mhz" in rate_text or "160mhz" in rate_text or "ac" in mode_text or "vht" in rate_text:
        return WIFI_MODE_11AC
    if has_ht_width or "n" in mode_text:
        return WIFI_MODE_11NA
    return WIFI_MODE_11A


def infer_radio_top_phy_rate(band: str, mode: str, bandwidth: str, streams: int = 2) -> str | None:
    """Return Omada ``wSettings_*.txR`` string (e.g. '300.0Mbps', '866.7Mbps')."""
    if not bandwidth:
        return None
    mode_l = (mode or "").lower()
    bw_l = bandwidth.lower()
    if band == "2g":
        return top_phy_rate("HT40" if "40" in bw_l else "HT20", bandwidth, streams, two_g=True)
    if "ac" in mode_l or "80" in bw_l or "160" in bw_l:
        return top_phy_rate("VHT80", bandwidth, streams)
    return top_phy_rate("HT40" if "40" in bw_l else "HT20", bandwidth, streams)


def build_capsman_snapshot(
    remote_caps_raw: list[dict[str, Any]],
    radios_raw: list[dict[str, Any]],
    interfaces_raw: list[dict[str, Any]],
    registrations_raw: list[dict[str, Any]],
    *,
    configurations_raw: list[dict[str, Any]] | None = None,
    identity: str = "",
    base_mac: str = "",
) -> CapTelemetrySnapshot:
    caps = parse_remote_caps(remote_caps_raw)
    cap = _match_remote_cap(caps, identity=identity, base_mac=base_mac)
    configs_by_name = {
        str(cfg.get("name") or "").strip(): cfg
        for cfg in (configurations_raw or [])
        if cfg.get("name")
    }
    selected_raw = _select_interfaces_for_cap(
        cap,
        radios_raw,
        interfaces_raw,
        identity=identity,
        base_mac=base_mac,
    )
    iface_snapshots = tuple(_parse_interface(item, configs_by_name) for item in selected_raw)
    iface_by_name = {item.name: item for item in iface_snapshots}

    # Inherit radio channel/band from master interface for virtual slave CAPs if absent.
    master_by_name = {
        str(item.get("name") or "").strip(): str(item.get("master-interface") or "none").strip()
        for item in selected_raw
    }
    enriched: list[CapInterfaceSnapshot] = []
    for snap in iface_snapshots:
        master_name = master_by_name.get(snap.name, "none")
        if master_name in iface_by_name:
            master = iface_by_name[master_name]
            snap = CapInterfaceSnapshot(
                name=snap.name,
                band=snap.band or master.band,
                ssid=snap.ssid or master.ssid,
                bssid=snap.bssid or master.bssid,
                channel=snap.channel or master.channel,
                bandwidth=snap.bandwidth or master.bandwidth,
                mode=snap.mode or master.mode,
                tx_power=snap.tx_power or master.tx_power,
                vlan_id=snap.vlan_id if snap.vlan_id is not None else master.vlan_id,
                disabled=snap.disabled,
                running=snap.running,
            )
        enriched.append(snap)
    iface_snapshots = tuple(enriched)
    iface_by_name = {item.name: item for item in iface_snapshots}

    clients: list[WirelessClientState] = []
    for reg in registrations_raw:
        iface_name = str(reg.get("interface") or "").strip()
        iface = iface_by_name.get(iface_name)
        if iface is None:
            continue
        raw_mac = str(reg.get("mac-address") or "").strip()
        if not raw_mac:
            continue
        try:
            mac = normalize_mac(raw_mac)
        except ValueError:
            continue
        rssi = parse_signal_dbm(reg.get("rx-signal") or reg.get("signal-strength"))
        if rssi is None:
            rssi = -70
        snr = parse_signal_dbm(reg.get("signal-to-noise"))
        if snr is None:
            snr = max(0, rssi + 95)
        ap_tx_bytes, ap_rx_bytes = parse_bytes_pair(reg.get("bytes"))
        ap_tx_pkts, ap_rx_pkts = parse_bytes_pair(reg.get("packets"))
        ssid = str(reg.get("ssid") or "").strip() or iface.ssid
        radio_band = ClientRadioBand(iface.band) if iface.band in ("2g", "5g", "6g") else None
        wifi_mode = infer_client_wifi_mode(radio_band, reg.get("tx-rate"), reg.get("rx-rate"), iface.mode)
        clients.append(
            WirelessClientState(
                mac=mac,
                ssid=ssid,
                radio=radio_band,
                rssi=rssi,
                snr=snr,
                vlan_id=iface.vlan_id,
                # Open Omada convention: rx_bytes -> Omada "down" (AP -> client TX)
                rx_bytes=ap_tx_bytes,
                tx_bytes=ap_rx_bytes,
                rx_packets=ap_rx_pkts,
                tx_packets=ap_tx_pkts,
                rx_rate=parse_rate_kbps(reg.get("rx-rate")),
                tx_rate=parse_rate_kbps(reg.get("tx-rate")),
                connected_seconds=parse_uptime_seconds(reg.get("uptime")),
                wifi_mode=wifi_mode,
            )
        )

    clients.sort(key=lambda c: c.mac)
    return CapTelemetrySnapshot(
        remote_cap=cap,
        interfaces=iface_snapshots,
        clients=tuple(clients),
    )


def wireless_inform_from_snapshot(snapshot: CapTelemetrySnapshot) -> dict[str, Any]:
    """Project a CAP/wireless snapshot into Omada 6.3 INFORM radio/SSID keys."""
    payload: dict[str, Any] = {}
    clients_by_band_ssid: dict[tuple[str, str], list[WirelessClientState]] = {}
    for client in snapshot.clients:
        band = client.radio.value if client.radio else ""
        ssid = client.ssid or ""
        clients_by_band_ssid.setdefault((band, ssid), []).append(client)

    by_band: dict[str, list[CapInterfaceSnapshot]] = {}
    for iface in snapshot.interfaces:
        if iface.disabled or not iface.band or iface.band not in INFORM_SUFFIX_BY_BAND:
            continue
        by_band.setdefault(iface.band, []).append(iface)

    for band, ifaces in by_band.items():
        suffix = INFORM_SUFFIX_BY_BAND[band]
        primary = ifaces[0]
        band_clients = [c for c in snapshot.clients if c.radio and c.radio.value == band]
        wsettings: dict[str, Any] = {}
        if primary.channel:
            wsettings["ch"] = primary.channel
        if primary.bandwidth:
            wsettings["bw"] = primary.bandwidth
        if primary.mode:
            wsettings["rdMode"] = primary.mode
        phy_rate = infer_radio_top_phy_rate(band, primary.mode, primary.bandwidth)
        if phy_rate:
            wsettings["txR"] = phy_rate
        if primary.tx_power:
            raw_pwr = str(primary.tx_power).strip()
            if raw_pwr.lower().endswith("dbm"):
                wsettings["txPower"] = raw_pwr
            else:
                wsettings["txPower"] = f"{raw_pwr}dBm"
        if band_clients:
            wsettings["staNum"] = len(band_clients)
        if wsettings:
            wsettings.setdefault("busyUti", 0)
            wsettings.setdefault("txUti", 0)
            wsettings.setdefault("rxUti", 0)
            wsettings.setdefault("interUti", 0)
            payload[f"wSettings_{suffix}"] = wsettings

        ssid_stats_list: list[dict[str, Any]] = []
        total_tx = 0
        total_rx = 0
        total_tx_p = 0
        total_rx_p = 0
        seen_ssids: set[str] = set()
        for iface in ifaces:
            if not iface.ssid or iface.ssid in seen_ssids:
                continue
            seen_ssids.add(iface.ssid)
            matched_clients = clients_by_band_ssid.get((band, iface.ssid), [])
            down = sum(c.rx_bytes for c in matched_clients)
            up = sum(c.tx_bytes for c in matched_clients)
            down_p = sum(c.tx_packets or 0 for c in matched_clients)
            up_p = sum(c.rx_packets or 0 for c in matched_clients)
            total_tx += down
            total_rx += up
            total_tx_p += down_p
            total_rx_p += up_p
            entry: dict[str, Any] = {
                "id": -1,
                "ssid": iface.ssid,
                "clntNum": len(matched_clients),
            }
            if iface.bssid:
                entry["bssid"] = to_omada(iface.bssid)
            if down:
                entry["down"] = down
            if up:
                entry["up"] = up
            if down_p:
                entry["downPkts"] = down_p
            if up_p:
                entry["upPkts"] = up_p
            ssid_stats_list.append(entry)

        if ssid_stats_list:
            payload[f"ssidStats_{suffix}"] = ssid_stats_list
        payload[f"radioTraffic_{suffix}"] = {
            "tx": total_tx,
            "rx": total_rx,
            "txP": total_tx_p,
            "rxP": total_rx_p,
            "txDP": 0,
            "rxDP": 0,
            "txEP": 0,
            "rxEP": 0,
            "txRP": 0,
            "rxRP": 0,
        }

    return payload


class CapsmanTelemetryAdapter:
    """Reads live telemetry for one MikroTik AP from the CAPsMAN controller (RB5009)."""

    def __init__(
        self,
        client: RouterOSClient,
        *,
        identity: str = "",
        base_mac: str = "",
    ) -> None:
        self._client = client
        self._identity = identity
        self._base_mac = base_mac
        self._activity = ClientActivity()
        self._last_wifi_poll: float | None = None
        self._last_client_bytes: dict[str, tuple[int, int]] = {}
        self._last_iface_names: tuple[str, ...] = ()
        self._last_iface_totals: tuple[float, int, int] | None = None

    def list_remote_caps(self) -> tuple[RemoteCapInfo, ...]:
        return parse_remote_caps(self._client.get_list("/caps-man/remote-cap"))

    def poll_snapshot(self) -> CapTelemetrySnapshot:
        remote_caps = self._client.get_list("/caps-man/remote-cap")
        try:
            radios = self._client.get_list("/caps-man/radio")
        except RouterOSError:
            radios = []
        try:
            configurations = self._client.get_list("/caps-man/configuration")
        except RouterOSError:
            configurations = []
        interfaces = self._client.get_list("/caps-man/interface")
        registrations = self._client.get_list("/caps-man/registration-table")
        snap = build_capsman_snapshot(
            remote_caps,
            radios,
            interfaces,
            registrations,
            configurations_raw=configurations,
            identity=self._identity,
            base_mac=self._base_mac,
        )
        if snap.interfaces:
            self._last_iface_names = tuple(iface.name for iface in snap.interfaces if iface.name)
        return snap

    def _read_cap_interface_counters(self, iface_names: tuple[str, ...]) -> dict[str, int] | None:
        if not iface_names:
            return None
        try:
            rows = self._client.get_list("/interface")
        except RouterOSError:
            return None
        wanted = set(iface_names)
        matched = [row for row in rows if str(row.get("name") or "") in wanted]
        if not matched:
            return None

        def _int(row: dict[str, Any], key: str) -> int:
            try:
                return max(0, int(row.get(key, 0)))
            except (TypeError, ValueError):
                return 0

        # CAP interface tx-byte = AP -> Wi-Fi clients (arrived on wired uplink = lanTraffic.rx)
        # CAP interface rx-byte = Wi-Fi clients -> AP (leaves on wired uplink = lanTraffic.tx)
        cap_tx_b = sum(_int(r, "tx-byte") for r in matched)
        cap_rx_b = sum(_int(r, "rx-byte") for r in matched)
        cap_tx_p = sum(_int(r, "tx-packet") for r in matched)
        cap_rx_p = sum(_int(r, "rx-packet") for r in matched)
        cap_tx_d = sum(_int(r, "tx-drop") for r in matched)
        cap_rx_d = sum(_int(r, "rx-drop") for r in matched)
        cap_tx_e = sum(_int(r, "tx-error") for r in matched)
        cap_rx_e = sum(_int(r, "rx-error") for r in matched)
        return {
            "rx": cap_tx_b,
            "tx": cap_rx_b,
            "rxP": cap_tx_p,
            "txP": cap_rx_p,
            "rxDP": cap_tx_d,
            "txDP": cap_rx_d,
            "rxEP": cap_tx_e,
            "txEP": cap_rx_e,
            "rxRP": 0,
            "txRP": 0,
            "uti": 0,
        }

    def collect_lan_traffic(self) -> dict[str, int] | None:
        names = self._last_iface_names
        if not names:
            try:
                self.poll_snapshot()
                names = self._last_iface_names
            except RouterOSError:
                return None
        return self._read_cap_interface_counters(names)

    def collect_clients(self) -> tuple[WirelessClientState, ...]:
        try:
            clients = self.poll_snapshot().clients
            return self._activity.apply(clients, complete=True)
        except RouterOSError as exc:
            log.warning("CAPsMAN client poll failed: %s", exc)
            raise ClientReadIncomplete(str(exc)) from exc

    def collect_wireless_inform(self) -> dict[str, Any]:
        try:
            snap = self.poll_snapshot()
            payload = wireless_inform_from_snapshot(snap)
            now = time.monotonic()

            # Prefer CAP interface counters from /interface (accurate even as clients join/leave).
            iface_counters = self._read_cap_interface_counters(self._last_iface_names)
            if iface_counters is not None:
                cur_down = iface_counters["rx"]  # AP -> Wi-Fi clients
                cur_up = iface_counters["tx"]    # Wi-Fi clients -> AP
                if self._last_iface_totals is not None:
                    prev_t, prev_down, prev_up = self._last_iface_totals
                    dt = now - prev_t
                    if dt > 0 and cur_down >= prev_down and cur_up >= prev_up:
                        payload["txRate"] = round((cur_down - prev_down) / dt)
                        payload["rxRate"] = round((cur_up - prev_up) / dt)
                self._last_iface_totals = (now, cur_down, cur_up)
                return payload

            current_bytes = {c.mac: (c.rx_bytes, c.tx_bytes) for c in snap.clients}
            if self._last_wifi_poll is not None and now > self._last_wifi_poll:
                dt = now - self._last_wifi_poll
                delta_down = 0
                delta_up = 0
                for mac, (down_b, up_b) in current_bytes.items():
                    prev = self._last_client_bytes.get(mac)
                    if prev is not None:
                        if down_b >= prev[0]:
                            delta_down += down_b - prev[0]
                        if up_b >= prev[1]:
                            delta_up += up_b - prev[1]
                payload["txRate"] = round(delta_down / dt)
                payload["rxRate"] = round(delta_up / dt)
            self._last_wifi_poll = now
            self._last_client_bytes = current_bytes
            return payload
        except RouterOSError as exc:
            log.warning("CAPsMAN wireless inform poll failed: %s", exc)
            return {}
