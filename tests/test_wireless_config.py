import unittest
from typing import Any

from open_omada_device_agent.application.commands import ApplyDeviceConfigurationCommand
from open_omada_device_agent.application.configuration import ApplyDeviceConfiguration
from open_omada_device_agent.contexts.wireless.domain import (
    CaptivePortalIntent,
    RadioBand,
    RadioConfig,
    WirelessNetwork,
    WirelessSecurity,
    WirelessVlanIntent,
)
from open_omada_device_agent.shared.domain import SecretValue

from omada_mikrotik.adapters.device_profile import build_mikrotik_capabilities
from omada_mikrotik.adapters.wireless_config import (
    MikroTikCapsmanConfigPort,
    MikroTikWirelessConfigPort,
    ReadOnlyConfigurationApplier,
)


class FakeRouterOSClient:
    host = "192.168.10.25"

    def __init__(self) -> None:
        self.wireless = [
            {".id": "*1", "name": "wlan1", "master-interface": "none", "ssid": "OldSSID"},
            {".id": "*2", "name": "wlan2", "master-interface": "none", "ssid": "OldSSID"},
            {".id": "*9", "name": "omada-wlan1-2", "master-interface": "wlan1", "ssid": "Stale"},
            {".id": "*10", "name": "user-custom-vap", "master-interface": "wlan1", "ssid": "KeepMe"},
        ]
        self.profiles = [
            {".id": "*P1", "name": "omada-2g-0", "mode": "none"},
        ]
        self.bridge_ports = [
            {".id": "*B1", "bridge": "bridge", "interface": "wlan1"},
            {".id": "*B2", "bridge": "bridge", "interface": "wlan2"},
        ]
        self.ops: list[tuple[str, str, Any]] = []

    def get_list(self, path: str) -> list[dict[str, Any]]:
        if path == "/interface/wireless":
            return list(self.wireless)
        if path == "/interface/wireless/security-profiles":
            return list(self.profiles)
        if path == "/interface/bridge/port":
            return list(self.bridge_ports)
        return []

    def patch(self, path: str, item_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.ops.append(("PATCH", f"{path}/{item_id}", dict(payload)))
        return {".id": item_id, **payload}

    def put(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        new_id = f"*NEW{len(self.ops) + 1}"
        self.ops.append(("PUT", path, dict(payload)))
        item = {".id": new_id, **payload}
        if path == "/interface/wireless":
            self.wireless.append(item)
        elif path == "/interface/wireless/security-profiles":
            self.profiles.append(item)
        elif path == "/interface/bridge/port":
            self.bridge_ports.append(item)
        return item

    def delete(self, path: str, item_id: str) -> None:
        self.ops.append(("DELETE", f"{path}/{item_id}", None))
        if path == "/interface/wireless":
            self.wireless = [w for w in self.wireless if w.get(".id") != item_id]


def _make_wlan(
    *,
    band: RadioBand,
    index: int,
    name: str,
    psk: str | None = None,
    psk_version: int | None = 2,
    vlan_id: int | None = None,
    portal: bool = False,
) -> WirelessNetwork:
    return WirelessNetwork(
        band=band,
        radio_id=0 if band is RadioBand.TWO_G else 1,
        ssid_id=index,
        index=index,
        operation=1,
        name=name,
        broadcast=True,
        client_isolation=False,
        vlan=WirelessVlanIntent(vlan_id=vlan_id),
        security=WirelessSecurity(
            security_mode=3 if psk else 0,
            psk_version=psk_version if psk else None,
            psk_configured=bool(psk),
            psk_key=SecretValue(psk) if psk else None,
        ),
        portal=CaptivePortalIntent(enabled=portal),
    )


class TestWirelessConfiguration(unittest.TestCase):
    def test_readonly_applier_acks_without_writes(self) -> None:
        applier = ReadOnlyConfigurationApplier()
        cmd = ApplyDeviceConfigurationCommand(
            sequence_id=1,
            config_version=2,
            config_version_inc=None,
            radios=(RadioConfig(band=RadioBand.TWO_G, enabled=True, channel=6, channel_width=2, tx_power=17),),
            wlans=(_make_wlan(band=RadioBand.TWO_G, index=0, name="Home", psk="supersecret"),),
        )
        res = applier.execute(cmd)
        self.assertTrue(res.applied)
        self.assertFalse(res.changed)

    def test_direct_wireless_reconcile_radios_ssids_vlans_and_cleanup(self) -> None:
        fake = FakeRouterOSClient()
        caps = build_mikrotik_capabilities(write_enabled=True)
        port = MikroTikWirelessConfigPort(fake)  # type: ignore[arg-type]
        applier = ApplyDeviceConfiguration(
            capability_detector=lambda: caps,
            platform_ports=(port,),
            command_ports=(),
            allow_ack_only_config=True,
        )

        cmd = ApplyDeviceConfigurationCommand(
            sequence_id=10,
            config_version=3,
            config_version_inc=None,
            radios=(
                RadioConfig(band=RadioBand.TWO_G, enabled=True, channel=6, channel_width=4, tx_power=17),
                RadioConfig(band=RadioBand.FIVE_G, enabled=True, channel=36, channel_width=6, tx_power=20),
            ),
            wlans=(
                _make_wlan(band=RadioBand.TWO_G, index=0, name="HomeWiFi", psk="password1234"),
                _make_wlan(band=RadioBand.TWO_G, index=1, name="Guest", psk="guest1234", vlan_id=20),
            ),
            wlan_bands=(RadioBand.TWO_G,),
            wlan_lists_complete=True,
        )
        res = applier.execute(cmd)
        self.assertTrue(res.applied, res.error)
        self.assertTrue(res.changed)

        # Verify radio frequencies patched (ch 6 -> 2437, ch 36 -> 5180)
        radio_patches = [op for op in fake.ops if op[0] == "PATCH" and op[1] in ("/interface/wireless/*1", "/interface/wireless/*2")]
        self.assertTrue(any(p[2].get("frequency") == "2437" for p in radio_patches))
        self.assertTrue(any(p[2].get("frequency") == "5180" and p[2].get("channel-width") == "20/40/80mhz-Ceee" for p in radio_patches))

        # Verify virtual AP created with VLAN 20 and added to bridge
        vap_puts = [op for op in fake.ops if op[0] == "PUT" and op[1] == "/interface/wireless"]
        self.assertEqual(len(vap_puts), 1)
        self.assertEqual(vap_puts[0][2]["name"], "omada-wlan1-1")
        self.assertEqual(vap_puts[0][2]["vlan-mode"], "use-tag")
        self.assertEqual(vap_puts[0][2]["vlan-id"], "20")

        bridge_puts = [op for op in fake.ops if op[0] == "PUT" and op[1] == "/interface/bridge/port"]
        self.assertEqual(len(bridge_puts), 1)
        self.assertEqual(bridge_puts[0][2]["interface"], "omada-wlan1-1")

        # Verify stale managed virtual AP (*9) was deleted, but user-custom-vap (*10) was untouched
        deletes = [op for op in fake.ops if op[0] == "DELETE"]
        self.assertEqual(deletes, [("DELETE", "/interface/wireless/*9", None)])

    def test_preflight_rejects_wpa3_only_and_portal(self) -> None:
        fake = FakeRouterOSClient()
        caps = build_mikrotik_capabilities(write_enabled=True)
        port = MikroTikWirelessConfigPort(fake)  # type: ignore[arg-type]

        wpa3_cmd = ApplyDeviceConfigurationCommand(
            sequence_id=1,
            config_version=1,
            config_version_inc=None,
            wlans=(_make_wlan(band=RadioBand.FIVE_G, index=0, name="WPA3Only", psk="12345678", psk_version=4),),
        )
        self.assertIsNotNone(port.preflight(wpa3_cmd, caps))

        portal_cmd = ApplyDeviceConfigurationCommand(
            sequence_id=2,
            config_version=1,
            config_version_inc=None,
            wlans=(_make_wlan(band=RadioBand.TWO_G, index=0, name="Portal", portal=True),),
        )
        self.assertIsNotNone(port.preflight(portal_cmd, caps))

    def test_capsman_managed_reconciles_vlan_ssids_and_preserves_master_cfg(self) -> None:
        class _FakeCapsmanRouterOS:
            def __init__(self) -> None:
                self.ops: list[tuple[str, str, object]] = []
                self.next_id = 50
                self.tables: dict[str, list[dict[str, str]]] = {
                    "/caps-man/configuration": [
                        {".id": "*1", "name": "cfg1", "ssid": "HomeWiFi", "datapath": "datapath1"},
                        {".id": "*2", "name": "omada-cfg-stale-v99", "ssid": "Old", "comment": "omada-managed"},
                    ],
                    "/caps-man/datapath": [
                        {".id": "*10", "name": "datapath1", "bridge": "bridge"},
                    ],
                    "/caps-man/security": [
                        {".id": "*20", "name": "omada-sec-stale-v99", "comment": "omada-managed"},
                    ],
                    "/caps-man/provisioning": [
                        {
                            ".id": "*30",
                            "master-configuration": "cfg1",
                            "slave-configurations": "manual-slave,omada-cfg-stale-v99",
                            "disabled": "false",
                        }
                    ],
                    "/caps-man/radio": [
                        {".id": "*40", "interface": "cap1"},
                        {".id": "*41", "interface": "cap2"},
                    ],
                }

            def get_list(self, path: str):
                return list(self.tables.get(path, []))

            def put(self, path: str, body: dict):
                self.next_id += 1
                row = {".id": f"*{self.next_id}", **{k: str(v) for k, v in body.items()}}
                self.tables.setdefault(path, []).append(row)
                self.ops.append(("PUT", path, dict(body)))
                return row

            def patch(self, path: str, item_id: str, body: dict):
                self.ops.append(("PATCH", f"{path}/{item_id}", dict(body)))
                for row in self.tables.get(path, []):
                    if row.get(".id") == item_id:
                        for k, v in body.items():
                            row[k] = str(v)
                        return row
                return body

            def delete(self, path: str, item_id: str):
                self.ops.append(("DELETE", f"{path}/{item_id}", None))
                self.tables[path] = [r for r in self.tables.get(path, []) if r.get(".id") != item_id]

            def post(self, path: str, body: dict):
                self.ops.append(("POST", path, dict(body)))
                return []

        fake = _FakeCapsmanRouterOS()
        caps = build_mikrotik_capabilities(write_enabled=True)
        applier = ApplyDeviceConfiguration(
            capability_detector=lambda: caps,
            platform_ports=(MikroTikCapsmanConfigPort(fake, bridge="bridge"),),  # type: ignore[arg-type]
            command_ports=(),
            allow_ack_only_config=True,
        )
        cmd = ApplyDeviceConfigurationCommand(
            sequence_id=11,
            config_version=2,
            config_version_inc=None,
            wlans=(
                # Primary untagged SSID matches master cfg1 -> must not be duplicated into slaves!
                _make_wlan(band=RadioBand.TWO_G, index=0, name="HomeWiFi", psk="Secret1234"),
                _make_wlan(band=RadioBand.FIVE_G, index=0, name="HomeWiFi", psk="Secret1234"),
                # VLAN 20 IoT SSID on both bands -> deduplicated into one CAPsMAN slave config!
                _make_wlan(band=RadioBand.TWO_G, index=1, name="HomeWiFi-IoT", psk="IoTSecret9", vlan_id=20),
                _make_wlan(band=RadioBand.FIVE_G, index=1, name="HomeWiFi-IoT", psk="IoTSecret9", vlan_id=20),
            ),
            wlan_bands=(RadioBand.TWO_G, RadioBand.FIVE_G),
            wlan_lists_complete=True,
        )
        res = applier.execute(cmd)
        self.assertTrue(res.applied, res.error)
        self.assertTrue(res.changed)

        # Datapath created with vlan-mode=use-tag, vlan-id=20
        dps = [r for r in fake.tables["/caps-man/datapath"] if r["name"] == "omada-dp-vlan20"]
        self.assertEqual(len(dps), 1)
        self.assertEqual(dps[0]["vlan-mode"], "use-tag")
        self.assertEqual(dps[0]["vlan-id"], "20")

        # Provisioning preserves manual-slave, drops stale omada-cfg-stale-v99, adds new IoT config
        prov = fake.tables["/caps-man/provisioning"][0]
        self.assertEqual(prov["master-configuration"], "cfg1")
        self.assertEqual(prov["slave-configurations"], "manual-slave,omada-cfg-homewifi-iot-v20")

        # Stale omada config & security deleted; master cfg1 untouched
        self.assertIn(("DELETE", "/caps-man/configuration/*2", None), fake.ops)
        self.assertIn(("DELETE", "/caps-man/security/*20", None), fake.ops)
        self.assertTrue(any(r["name"] == "cfg1" for r in fake.tables["/caps-man/configuration"]))

        # Radios re-provisioned
        self.assertIn(("POST", "/caps-man/radio/provision", {"numbers": "*40,*41"}), fake.ops)

        # Incremental VLAN change on same SSID (20 -> 30) replaces old -v20 config and datapath
        cmd_retag = ApplyDeviceConfigurationCommand(
            sequence_id=12,
            config_version=None,
            config_version_inc=1,
            wlans=(
                _make_wlan(band=RadioBand.TWO_G, index=1, name="HomeWiFi-IoT", psk="IoTSecret9", vlan_id=30),
            ),
            wlan_bands=(RadioBand.TWO_G,),
            wlan_lists_complete=False,
        )
        res_retag = applier.execute(cmd_retag)
        self.assertTrue(res_retag.applied, res_retag.error)
        self.assertEqual(
            fake.tables["/caps-man/provisioning"][0]["slave-configurations"],
            "manual-slave,omada-cfg-homewifi-iot-v30",
        )
        self.assertFalse(any(r["name"] == "omada-cfg-homewifi-iot-v20" for r in fake.tables["/caps-man/configuration"]))
        self.assertFalse(any(r["name"] == "omada-dp-vlan20" for r in fake.tables["/caps-man/datapath"]))

        # Incremental SSID off (operation=2 -> wlans_off) removes it and its unused datapath
        cmd_off = ApplyDeviceConfigurationCommand(
            sequence_id=13,
            config_version=None,
            config_version_inc=1,
            wlans=(),
            wlans_off=(
                _make_wlan(band=RadioBand.TWO_G, index=1, name="HomeWiFi-IoT", psk="IoTSecret9", vlan_id=30),
            ),
            wlan_bands=(RadioBand.TWO_G,),
            wlan_lists_complete=False,
        )
        res_off = applier.execute(cmd_off)
        self.assertTrue(res_off.applied, res_off.error)
        self.assertTrue(res_off.changed)
        self.assertEqual(fake.tables["/caps-man/provisioning"][0]["slave-configurations"], "manual-slave")
        self.assertFalse(any(r["name"].startswith("omada-") for r in fake.tables["/caps-man/configuration"]))
        self.assertFalse(any(r["name"].startswith("omada-") for r in fake.tables["/caps-man/security"]))
        self.assertFalse(any(r["name"].startswith("omada-") for r in fake.tables["/caps-man/datapath"]))


if __name__ == "__main__":
    unittest.main()
