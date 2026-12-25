import unittest

from open_omada_device_agent.adapters.outbound.openwrt.client_observations import (
    client_stats_payload,
    merge_associated_wireless_client_states,
)
from open_omada_device_agent.contexts.clients.domain import ClientReadIncomplete
from open_omada_device_agent.projections.inform import InformAssembler, LanObservation

from omada_mikrotik.adapters.capsman import (
    CapsmanTelemetryAdapter,
    build_capsman_snapshot,
    wireless_inform_from_snapshot,
)
from omada_mikrotik.adapters.dhcp import parse_routeros_dhcp_and_arp
from omada_mikrotik.adapters.wireless_telemetry import build_wireless_snapshot
from omada_mikrotik.routeros.client import RouterOSError


class _FailingClient:
    host = "192.168.10.1"

    def get_list(self, path: str):
        raise RouterOSError("timeout", path=path)


class TestCapsmanAndInformProjection(unittest.TestCase):
    def setUp(self) -> None:
        self.remote_caps = [
            {
                "name": "[02:00:00:00:02:00]",
                "identity": "Garage",
                "base-mac": "02:00:00:00:02:00",
                "address": "192.168.10.25/51234",
                "board": "RBd52G-5HacD2HnD",
                "version": "7.15.2",
                "state": "Run",
            },
            {
                "name": "[02:00:00:00:03:00]",
                "identity": "Hallway",
                "base-mac": "02:00:00:00:03:00",
                "address": "192.168.10.26/51235",
                "board": "RBcAPGi-5acD2nD",
                "version": "7.15.2",
                "state": "Run",
            },
        ]
        self.radios = [
            {
                "remote-cap-identity": "Garage",
                "remote-cap-name": "[02:00:00:00:02:00]",
                "radio-mac": "02:00:00:00:02:01",
                "interface": "cap-garage-2g",
            },
            {
                "remote-cap-identity": "Garage",
                "remote-cap-name": "[02:00:00:00:02:00]",
                "radio-mac": "02:00:00:00:02:02",
                "interface": "cap-garage-5g",
            },
            {
                "remote-cap-identity": "Hallway",
                "remote-cap-name": "[02:00:00:00:03:00]",
                "radio-mac": "02:00:00:00:03:01",
                "interface": "cap-hallway-2g",
            },
        ]
        self.interfaces = [
            {
                "name": "cap-garage-2g",
                "master-interface": "none",
                "radio-mac": "02:00:00:00:02:01",
                "mac-address": "02:00:00:00:02:01",
                "current-channel": "2447/20-Ce/gn(17dBm)",
                "configuration.ssid": "HomeWiFi",
                "running": "true",
                "disabled": "false",
            },
            {
                "name": "cap-garage-2g-guest",
                "master-interface": "cap-garage-2g",
                "mac-address": "02:00:00:00:02:11",
                "configuration.ssid": "HomeWiFi-Guest",
                "datapath.vlan-id": "20",
                "running": "true",
                "disabled": "false",
            },
            {
                "name": "cap-garage-5g",
                "master-interface": "none",
                "radio-mac": "02:00:00:00:02:02",
                "mac-address": "02:00:00:00:02:02",
                "current-channel": "5180/20-Ceee/ac(20dBm)",
                "configuration.ssid": "HomeWiFi",
                "running": "true",
                "disabled": "false",
            },
            {
                "name": "cap-hallway-2g",
                "master-interface": "none",
                "radio-mac": "02:00:00:00:03:01",
                "mac-address": "02:00:00:00:03:01",
                "current-channel": "2412/20-Ce/gn(17dBm)",
                "configuration.ssid": "HomeWiFi",
                "running": "true",
                "disabled": "false",
            },
        ]
        self.registrations = [
            {
                "interface": "cap-garage-5g",
                "mac-address": "11:22:33:44:55:66",
                "ssid": "HomeWiFi",
                "rx-signal": "-58",
                "tx-rate": "866.6Mbps-80MHz/2S/SGI",
                "rx-rate": "400Mbps-80MHz/2S/SGI",
                "bytes": "500000,120000",
                "packets": "400,200",
                "uptime": "1h2m3s",
            },
            {
                "interface": "cap-garage-2g-guest",
                "mac-address": "11:22:33:44:55:77",
                "ssid": "HomeWiFi-Guest",
                "rx-signal": "-68",
                "tx-rate": "72.2Mbps-20MHz/1S/SGI",
                "rx-rate": "65Mbps-20MHz/1S",
                "bytes": "10000,2000",
                "packets": "50,20",
                "uptime": "5m10s",
            },
            {
                "interface": "cap-hallway-2g",
                "mac-address": "99:88:77:66:55:44",
                "ssid": "HomeWiFi",
                "rx-signal": "-60",
                "bytes": "100,100",
                "uptime": "1m",
            },
        ]

    def test_capsman_snapshot_and_omada_inform(self) -> None:
        snap = build_capsman_snapshot(
            self.remote_caps,
            self.radios,
            self.interfaces,
            self.registrations,
            identity="Garage",
        )
        self.assertIsNotNone(snap.remote_cap)
        assert snap.remote_cap is not None
        self.assertEqual(snap.remote_cap.ip, "192.168.10.25")
        self.assertEqual(len(snap.interfaces), 3)
        self.assertEqual(len(snap.clients), 2)

        dhcp_overlay = parse_routeros_dhcp_and_arp(
            leases=[
                {
                    "mac-address": "11:22:33:44:55:66",
                    "address": "192.168.10.101",
                    "host-name": "Pixel-9",
                    "status": "bound",
                }
            ],
            arp_entries=[
                {
                    "mac-address": "11:22:33:44:55:77",
                    "address": "192.168.20.50",
                    "complete": "true",
                }
            ],
        )

        assembler = InformAssembler(
            device_info=lambda: {
                "ip": "192.168.10.25",
                "name": "Garage",
                "model": "EAP225",
                "upTime": 3665,
                "mainMac": "02-00-00-00-02-01",
            },
            lan=LanObservation(1000.0, 1, "eth0"),
            clients=lambda: merge_associated_wireless_client_states(snap.clients, dhcp_overlay),
            client_projection=client_stats_payload,
            wireless_projection=lambda: wireless_inform_from_snapshot(snap),
        )
        body = assembler.build(need_reply=True, uptime=60)

        self.assertEqual(body["deviceInfo"]["upTime"], "0 days 01:01:05")
        self.assertEqual(body["lanInfo"]["rate"], "1000")
        self.assertEqual(body["wSettings_2G"]["ch"], "8")
        self.assertEqual(body["wSettings_2G"]["bw"], "40MHz")
        self.assertEqual(body["wSettings_2G"]["txPower"], "17dBm")
        self.assertEqual(body["wSettings_2G"]["txR"], "300.0Mbps")
        self.assertEqual(body["wSettings_2G"]["busyUti"], 0)
        self.assertEqual(body["wSettings_5G"]["ch"], "36")
        self.assertEqual(body["wSettings_5G"]["bw"], "80MHz")
        self.assertEqual(body["wSettings_5G"]["txPower"], "20dBm")
        self.assertEqual(body["wSettings_5G"]["txR"], "866.7Mbps")
        self.assertEqual(body["ssidStats_5G"][0]["id"], -1)
        self.assertEqual(len(body["clients"]), 2)

        by_mac = {c["mac"]: c for c in body["clients"]}
        phone = by_mac["11-22-33-44-55-66"]
        self.assertEqual(phone["ip"], "192.168.10.101")
        self.assertEqual(phone["name"], "Pixel-9")
        self.assertEqual(phone["rssi"], -58)
        self.assertEqual(phone["down"], 500000)
        self.assertEqual(phone["up"], 120000)
        self.assertEqual(phone["txR"], 866600)
        self.assertEqual(phone["rxR"], 400000)
        self.assertEqual(phone["rid"], 1)
        self.assertEqual(phone["pm"], 5)  # 802.11ac

        guest = by_mac["11-22-33-44-55-77"]
        self.assertEqual(guest["ip"], "192.168.20.50")
        self.assertEqual(guest["vlan"], 20)
        self.assertEqual(guest["rid"], 0)
        self.assertEqual(guest["pm"], 4)  # 802.11ng

    def test_poll_error_raises_client_read_incomplete(self) -> None:
        adapter = CapsmanTelemetryAdapter(_FailingClient(), identity="Garage")  # type: ignore[arg-type]
        with self.assertRaises(ClientReadIncomplete):
            adapter.collect_clients()

    def test_capsman_adapter_computes_client_activity_and_ap_rates(self) -> None:
        class _TwoStepClient:
            def __init__(self, remote_caps, radios, interfaces, regs_seq) -> None:
                self._remote_caps = remote_caps
                self._radios = radios
                self._interfaces = interfaces
                self._regs_seq = regs_seq
                self._idx = 0

            def get_list(self, path: str):
                if path == "/caps-man/remote-cap":
                    return self._remote_caps
                if path == "/caps-man/radio":
                    return self._radios
                if path == "/caps-man/configuration":
                    return []
                if path == "/caps-man/interface":
                    return self._interfaces
                if path == "/caps-man/registration-table":
                    res = self._regs_seq[min(self._idx, len(self._regs_seq) - 1)]
                    self._idx += 1
                    return res
                return []

        regs_t1 = [dict(self.registrations[0], bytes="500000,120000")]
        regs_t2 = [dict(self.registrations[0], bytes="510000,125000")]
        fake = _TwoStepClient(self.remote_caps, self.radios, self.interfaces, [regs_t1, regs_t2, regs_t1, regs_t2])
        adapter = CapsmanTelemetryAdapter(fake, identity="Garage")  # type: ignore[arg-type]

        # First client poll has no activity yet; second poll computes positive B/s.
        c1 = adapter.collect_clients()
        self.assertIsNone(c1[0].activity)
        adapter._activity._last[c1[0].mac] = (c1[0].rx_bytes, adapter._activity._last[c1[0].mac][1] - 10.0)
        c2 = adapter.collect_clients()
        self.assertEqual(c2[0].activity, 1000)

        # First wireless inform seeds counters; second computes txRate/rxRate in B/s.
        w1 = adapter.collect_wireless_inform()
        self.assertNotIn("txRate", w1)
        assert adapter._last_wifi_poll is not None
        adapter._last_wifi_poll -= 10.0
        w2 = adapter.collect_wireless_inform()
        self.assertEqual(w2["txRate"], 1000)
        self.assertEqual(w2["rxRate"], 500)

    def test_capsman_adapter_collect_lan_traffic_from_cap_interfaces(self) -> None:
        class _IfClient:
            def __init__(self, remote_caps, radios, interfaces, regs) -> None:
                self._remote_caps = remote_caps
                self._radios = radios
                self._interfaces = interfaces
                self._regs = regs

            def get_list(self, path: str):
                if path == "/caps-man/remote-cap":
                    return self._remote_caps
                if path == "/caps-man/radio":
                    return self._radios
                if path == "/caps-man/configuration":
                    return []
                if path == "/caps-man/interface":
                    return self._interfaces
                if path == "/caps-man/registration-table":
                    return self._regs
                if path == "/interface":
                    return [
                        {"name": "cap-garage-2g", "tx-byte": "1000", "rx-byte": "400", "tx-packet": "10", "rx-packet": "4"},
                        {"name": "cap-garage-5g", "tx-byte": "5000", "rx-byte": "2000", "tx-packet": "50", "rx-packet": "20"},
                    ]
                return []

        adapter = CapsmanTelemetryAdapter(
            _IfClient(self.remote_caps, self.radios, self.interfaces, self.registrations),  # type: ignore[arg-type]
            identity="Garage",
        )
        lan = adapter.collect_lan_traffic()
        self.assertIsNotNone(lan)
        assert lan is not None
        self.assertEqual(lan["rx"], 6000)
        self.assertEqual(lan["tx"], 2400)
        self.assertEqual(lan["rxP"], 60)
        self.assertEqual(lan["txP"], 24)

    def test_direct_wireless_snapshot(self) -> None:
        snap = build_wireless_snapshot(
            interfaces_raw=[
                {
                    "name": "wlan1",
                    "master-interface": "none",
                    "mac-address": "02:00:00:00:02:01",
                    "ssid": "HomeWiFi",
                    "band": "2ghz-b/g/n",
                    "frequency": "2447",
                    "channel-width": "20/40mhz-Ce",
                    "tx-power": "17",
                    "disabled": "false",
                    "running": "true",
                }
            ],
            registrations_raw=[
                {
                    "interface": "wlan1",
                    "mac-address": "AA:BB:CC:00:00:01",
                    "signal-strength": "-62@6Mbps",
                    "signal-to-noise": "36",
                    "tx-rate": "144.4Mbps-20MHz/2S/SGI",
                    "rx-rate": "130Mbps-20MHz/2S",
                    "bytes": "9000,3000",
                    "packets": "30,15",
                    "uptime": "10m",
                }
            ],
        )
        self.assertEqual(len(snap.clients), 1)
        self.assertEqual(snap.clients[0].rssi, -62)
        self.assertEqual(snap.clients[0].snr, 36)
        self.assertEqual(snap.clients[0].rx_bytes, 9000)


if __name__ == "__main__":
    unittest.main()
