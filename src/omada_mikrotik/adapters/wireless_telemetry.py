"""Direct standalone RouterOS `/interface/wireless` telemetry adapter."""
from __future__ import annotations

import logging
from typing import Any

from open_omada_device_agent.contexts.clients.domain import (
    ClientRadioBand,
    ClientReadIncomplete,
    WirelessClientState,
)

from ..routeros.client import RouterOSClient, RouterOSError
from ..routeros.parsers import (
    frequency_to_band,
    frequency_to_channel,
    infer_band_from_str,
    normalize_mac,
    parse_bandwidth_label,
    parse_bytes_pair,
    parse_rate_kbps,
    parse_signal_dbm,
    parse_uptime_seconds,
)
from .capsman import CapInterfaceSnapshot, CapTelemetrySnapshot, wireless_inform_from_snapshot

log = logging.getLogger("omada_mikrotik.wireless_telemetry")


def build_wireless_snapshot(
    interfaces_raw: list[dict[str, Any]],
    registrations_raw: list[dict[str, Any]],
) -> CapTelemetrySnapshot:
    master_info: dict[str, dict[str, Any]] = {}
    for row in interfaces_raw:
        name = str(row.get("name") or "").strip()
        if name and str(row.get("master-interface") or "none").strip() in ("", "none"):
            master_info[name] = row

    iface_snapshots: list[CapInterfaceSnapshot] = []
    for row in interfaces_raw:
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        master_name = str(row.get("master-interface") or "none").strip()
        source = master_info.get(master_name, row) if master_name not in ("", "none") else row

        freq_raw = source.get("frequency")
        freq_mhz: int | None = None
        if freq_raw not in (None, "", "auto"):
            try:
                freq_mhz = int(str(freq_raw))
            except ValueError:
                freq_mhz = None
        band = frequency_to_band(freq_mhz) if freq_mhz else infer_band_from_str(source.get("band"))
        channel = str(frequency_to_channel(freq_mhz)) if (freq_mhz and frequency_to_channel(freq_mhz)) else None
        bandwidth = parse_bandwidth_label(source.get("channel-width"))
        raw_bssid = str(row.get("mac-address") or "").strip()
        bssid: str | None = None
        if raw_bssid:
            try:
                bssid = normalize_mac(raw_bssid)
            except ValueError:
                bssid = None

        vlan_id: int | None = None
        if str(row.get("vlan-mode") or "").lower() == "use-tag":
            raw_vid = row.get("vlan-id")
            if raw_vid not in (None, ""):
                try:
                    vid = int(str(raw_vid))
                    if 1 <= vid <= 4094:
                        vlan_id = vid
                except ValueError:
                    pass

        iface_snapshots.append(
            CapInterfaceSnapshot(
                name=name,
                band=band,
                ssid=str(row.get("ssid") or "").strip() or None,
                bssid=bssid,
                channel=channel,
                bandwidth=bandwidth,
                mode=str(source.get("band") or "").strip() or None,
                tx_power=str(source.get("tx-power") or "").strip() or None,
                vlan_id=vlan_id,
                disabled=str(row.get("disabled", "")).lower() == "true",
                running=str(row.get("running", "")).lower() == "true",
            )
        )

    iface_by_name = {item.name: item for item in iface_snapshots}
    clients: list[WirelessClientState] = []
    for reg in registrations_raw:
        iface = iface_by_name.get(str(reg.get("interface") or "").strip())
        if iface is None:
            continue
        raw_mac = str(reg.get("mac-address") or "").strip()
        if not raw_mac:
            continue
        try:
            mac = normalize_mac(raw_mac)
        except ValueError:
            continue
        rssi = parse_signal_dbm(reg.get("signal-strength") or reg.get("rx-signal"))
        if rssi is None:
            rssi = -70
        snr = parse_signal_dbm(reg.get("signal-to-noise"))
        if snr is None:
            snr = max(0, rssi + 95)
        ap_tx_bytes, ap_rx_bytes = parse_bytes_pair(reg.get("bytes"))
        ap_tx_pkts, ap_rx_pkts = parse_bytes_pair(reg.get("packets"))
        radio_band = ClientRadioBand(iface.band) if iface.band in ("2g", "5g", "6g") else None
        clients.append(
            WirelessClientState(
                mac=mac,
                ssid=iface.ssid,
                radio=radio_band,
                rssi=rssi,
                snr=snr,
                vlan_id=iface.vlan_id,
                rx_bytes=ap_tx_bytes,
                tx_bytes=ap_rx_bytes,
                rx_packets=ap_rx_pkts,
                tx_packets=ap_tx_pkts,
                rx_rate=parse_rate_kbps(reg.get("rx-rate")),
                tx_rate=parse_rate_kbps(reg.get("tx-rate")),
                connected_seconds=parse_uptime_seconds(reg.get("uptime")),
            )
        )

    clients.sort(key=lambda c: c.mac)
    return CapTelemetrySnapshot(
        remote_cap=None,
        interfaces=tuple(iface_snapshots),
        clients=tuple(clients),
    )


class DirectWirelessTelemetryAdapter:
    """Reads live telemetry directly from a standalone MikroTik AP (`/interface/wireless`)."""

    def __init__(self, client: RouterOSClient) -> None:
        self._client = client

    def poll_snapshot(self) -> CapTelemetrySnapshot:
        interfaces = self._client.get_list("/interface/wireless")
        registrations = self._client.get_list("/interface/wireless/registration-table")
        return build_wireless_snapshot(interfaces, registrations)

    def collect_clients(self) -> tuple[WirelessClientState, ...]:
        try:
            return self.poll_snapshot().clients
        except RouterOSError as exc:
            log.warning("Direct wireless client poll failed (%s): %s", self._client.host, exc)
            raise ClientReadIncomplete(str(exc)) from exc

    def collect_wireless_inform(self) -> dict[str, Any]:
        try:
            return wireless_inform_from_snapshot(self.poll_snapshot())
        except RouterOSError as exc:
            log.warning("Direct wireless inform poll failed (%s): %s", self._client.host, exc)
            return {}
