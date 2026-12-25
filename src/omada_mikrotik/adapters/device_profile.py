"""MikroTik-backed DeviceProfile for Open Omada Device Agent (Omada 6.3)."""
from __future__ import annotations

import logging
import time
from typing import Any

from open_omada_device_agent.application.contracts import PlatformCapabilities
from open_omada_device_agent.application.settings import AgentSettings
from open_omada_device_agent.capabilities import ap_components_v2
from open_omada_device_agent.contexts.device.domain import DeviceIdentity
from open_omada_device_agent.contexts.wireless.domain import RadioBand
from open_omada_device_agent.shared.domain import MacAddress

from ..routeros.client import RouterOSClient, RouterOSError
from ..routeros.parsers import parse_uptime_seconds

log = logging.getLogger("omada_mikrotik.profile")

RADIO_ID_BY_BAND: dict[RadioBand, int] = {
    RadioBand.TWO_G: 0,
    RadioBand.FIVE_G: 1,
}

BAND_LABEL_BY_BAND: dict[RadioBand, str] = {
    RadioBand.TWO_G: "2.4G",
    RadioBand.FIVE_G: "5G",
}

WIDTH_FLAG_20 = 0x10000
WIDTH_FLAG_2G_HT40 = WIDTH_FLAG_20 | 0x20000 | 0x40000
WIDTH_FLAG_5G_HT40_VHT80 = WIDTH_FLAG_20 | 0x20000 | 0x40000 | 0x800100
BAND_FLAGS: dict[RadioBand, int] = {
    RadioBand.TWO_G: 0x20 | 0x40 | 0x80,
    RadioBand.FIVE_G: 0x40 | 0x100,
}

CHANNELS_BY_BAND: dict[RadioBand, tuple[tuple[int, int, int, int], ...]] = {
    RadioBand.TWO_G: tuple(
        (ch, 2407 + ch * 5, 20, WIDTH_FLAG_2G_HT40) for ch in range(1, 14)
    ),
    RadioBand.FIVE_G: tuple(
        (ch, 5000 + ch * 5, 27 if ch >= 100 else 23, WIDTH_FLAG_5G_HT40_VHT80)
        for ch in (36, 40, 44, 48, 52, 56, 60, 64, 100, 104, 108, 112, 116, 120, 124, 128, 132, 136, 140)
    ),
}


def build_mikrotik_capabilities(*, write_enabled: bool) -> PlatformCapabilities:
    """Capabilities advertised to Omada 6.3 for a dual-band MikroTik legacy-wireless AP."""
    return PlatformCapabilities(
        platform="mikrotik",
        radio_bands=(RadioBand.TWO_G, RadioBand.FIVE_G),
        max_ssids=4 if write_enabled else 8,
        supports_wlan_config=write_enabled,
        supports_wpa2_psk=write_enabled,
        supports_wpa3_psk=False,  # Legacy RouterOS `wireless` package supports WPA2, not WPA3.
        supports_ssid_vlan=write_enabled,
        supports_dhcp_tracking=True,
    )


class MikroTikAccessPointProfile:
    """DeviceProfile backed by live RouterOS `/system/resource` when reachable."""

    def __init__(
        self,
        settings: AgentSettings,
        *,
        ip_address: str,
        capabilities: PlatformCapabilities,
        resource_client: RouterOSClient | None = None,
    ) -> None:
        self._settings = settings
        self._ip_address = ip_address
        self._capabilities = capabilities
        self._resource_client = resource_client
        self._started_at = time.monotonic()

    @property
    def manages_lan_setting(self) -> bool:
        return False

    def lan_setting(self) -> dict[str, Any] | None:
        return None

    def identity(self) -> DeviceIdentity:
        return DeviceIdentity(
            mac=MacAddress(self._settings.mac),
            name=self._settings.device_name,
            model=self._settings.model,
            model_version=self._settings.model_version,
            hardware_version=self._settings.hardware_version,
            firmware_version=self._settings.firmware_version,
        )

    def _read_system_metrics(self) -> tuple[int, int, int]:
        """Return (uptime_seconds, cpu_pct, mem_pct) from MikroTik or local fallback."""
        fallback_uptime = max(1, int(time.monotonic() - self._started_at))
        if self._resource_client is None:
            return fallback_uptime, 5, 25
        try:
            res = self._resource_client.get_object("/system/resource")
        except RouterOSError as exc:
            log.debug("Could not read /system/resource from %s: %s", self._resource_client.host, exc)
            return fallback_uptime, 5, 25
        uptime = parse_uptime_seconds(res.get("uptime")) or fallback_uptime
        try:
            cpu = max(0, min(100, int(res.get("cpu-load", 5))))
        except (TypeError, ValueError):
            cpu = 5
        try:
            total = int(res.get("total-memory", 0))
            free = int(res.get("free-memory", 0))
            mem = max(0, min(100, int(round((total - free) * 100 / total)))) if total > 0 else 25
        except (TypeError, ValueError):
            mem = 25
        return uptime, cpu, mem

    def device_info(self) -> dict[str, Any]:
        identity = self.identity()
        uptime, cpu, mem = self._read_system_metrics()
        return {
            "ip": self._ip_address,
            "isFactory": True,
            "name": identity.name,
            "model": identity.model,
            "modelVersion": identity.model_version,
            "firmwareVersion": identity.firmware_version,
            "hardwareVersion": identity.hardware_version,
            "upTime": uptime,
            "cpuUti": cpu,
            "cpuDetail": {"cpuNum": 4, "cpuUtiArray": [cpu, cpu, cpu, cpu]},
            "memUti": mem,
            "wirelessLinked": False,
            "p2p": False,
            "supportBridge": 0,
            "mainMac": identity.mac.omada,
            "ipv6List": [],
        }

    def device_misc(self) -> dict[str, Any]:
        return {
            "modelType": "NORMAL",
            "support_11ac": True,
            "support_lag": False,
            "supportMesh": 0,
            "customizeRegion": self._settings.customize_region,
            "support_channelLimit": False,
            "channelLimit_mode": 0,
            "supportDfs": 0,
            "lanPortsNum": 1,
            "lanVlanPorts": [],
            "lanPoePorts": [],
            "supportRoaming": 0,
        }

    def components_v2(self) -> dict[str, str]:
        components = dict(ap_components_v2(self._capabilities))
        # Omada 6.3 marks an AP incompatible unless core WLAN & telemetry components
        # are advertised during DEVICE_NEGOTIATION. In read-only mode SET_REQUESTs
        # are logged and ACKed without touching RouterOS.
        components.setdefault("wlanBasic", "2.2")
        components.setdefault("ssid", "2.20")
        components.setdefault("wlanInform", "2.1")
        components.setdefault("ssidInform", "2.0")
        components.setdefault("clientInform", "2.0")
        return components

    def dev_cap(self) -> dict[str, Any]:
        return {
            "meshChainNum": 0,
            "mimo2g": 2,
            "mimo5g": 2,
        }

    def channel_info(self) -> tuple[dict[str, Any], ...]:
        return tuple(
            {
                "radioId": RADIO_ID_BY_BAND[band],
                "band": BAND_LABEL_BY_BAND[band],
                "channelList": [
                    {
                        "fr": freq,
                        "vl": ch,
                        "mPow": max_power,
                        "cFlag": width_flag | BAND_FLAGS.get(band, 0),
                        "dFlag": 0,
                        "lm": 1,
                        "mPowOd": 0,
                        "cFlagOd": 0,
                    }
                    for ch, freq, max_power, width_flag in CHANNELS_BY_BAND[band]
                ],
            }
            for band in self._capabilities.radio_bands
            if band in CHANNELS_BY_BAND
        )

    def radio_cap(self) -> tuple[dict[str, Any], ...]:
        max_ssids = max(1, self._capabilities.max_ssids)
        return tuple(
            {
                "radioId": RADIO_ID_BY_BAND[band],
                "minPow": 1,
                "maxPow": 20,
                "maxPowOd": 20,
                "limitMaxPow": 20,
                "mimo": 2,
                "ofdma": 0,
                "ofdmaEnable": 0,
                "mcsLevel": 9 if band is RadioBand.FIVE_G else 7,
                "supportSsidNum": max_ssids,
                "supportAntennaDirection": [],
                "supportMaxClient": 64,
                "supportMlo": False,
                "supportMaxAssocClient": 64,
                "supportAnteGainSetting": 0,
                "supportCSA": 0,
                "supportCSAWidth": 0,
                "supportMgtSsid": 0,
            }
            for band in self._capabilities.radio_bands
            if band in RADIO_ID_BY_BAND
        )
