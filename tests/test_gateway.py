from pathlib import Path
import tempfile
import unittest

from omada_mikrotik.config import GatewayPortConfig, load_config
from omada_mikrotik.gateway import (
    ConnectionTrafficTracker,
    GatewayProbeConfig,
    _parse_ethernet_rate_mbps,
    build_er7206_dev_cap,
    build_gateway_discovery,
    build_gateway_rebuild_cfg_result,
    build_gateway_set_response,
    build_wan_default_macs,
    detect_omada_switch_ifaces,
    read_rb5009_metrics,
    read_rb5009_ports_and_traffic,
    read_rb5009_wired_and_dhcp_clients,
    resolve_gateway_macs,
)
from omada_mikrotik.routeros.client import RouterOSError
from omada_mikrotik.supervisor import build_worker_specs


class _FakeRouterOSClient:
    def __init__(
        self,
        lists: dict[str, list[dict[str, object]]] | None = None,
        objects: dict[str, dict[str, object]] | None = None,
        posts: dict[tuple[str, str], object] | None = None,
    ) -> None:
        self.lists = lists or {}
        self.objects = objects or {}
        self.posts = posts or {}

    def get_list(self, path: str) -> list[dict[str, object]]:
        if path not in self.lists:
            raise RouterOSError("not found", path=path)
        return self.lists[path]

    def get_object(self, path: str) -> dict[str, object]:
        if path not in self.objects:
            raise RouterOSError("not found", path=path)
        return self.objects[path]

    def post(self, path: str, body: dict[str, object]) -> object:
        key = (path, str(body.get("numbers", "")))
        if key not in self.posts:
            raise RouterOSError("not found", path=path)
        return self.posts[key]


class TestGateway(unittest.TestCase):
    def test_parse_ethernet_rate_mbps(self) -> None:
        self.assertEqual(_parse_ethernet_rate_mbps("10Gbps"), 10000)
        self.assertEqual(_parse_ethernet_rate_mbps("2.5Gbps"), 2500)
        self.assertEqual(_parse_ethernet_rate_mbps("1Gbps"), 1000)
        self.assertEqual(_parse_ethernet_rate_mbps("100Mbps"), 100)
        self.assertEqual(_parse_ethernet_rate_mbps("10Mbps"), 10)
        self.assertIsNone(_parse_ethernet_rate_mbps(""))

    def test_dev_cap_and_wan_default_macs(self) -> None:
        cap = build_er7206_dev_cap("02:00:00:00:01:01")
        self.assertEqual(len(cap["portInfos"]), 6)
        self.assertEqual(cap["portInfos"][0]["mac"], "02-00-00-00-01-01")
        self.assertEqual(cap["supportLanClientStats"], 1)

        wan_macs = build_wan_default_macs("02:00:00:00:01:01")
        # Ports 1..5 have type 0 or 2; port 6 is LAN-only (type=1).
        self.assertEqual([m["portId"] for m in wan_macs], [1, 2, 3, 4, 5])
        self.assertTrue(all(m["defMac"] == "02-00-00-00-01-01" for m in wan_macs))

    def test_resolve_gateway_macs_from_routeros(self) -> None:
        ros = _FakeRouterOSClient(
            lists={
                "/interface": [
                    {"name": "bridge", "type": "bridge", "mac-address": "02:00:00:00:01:02"},
                    {"name": "ether1", "type": "ether", "mac-address": "02:00:00:00:01:01"},
                ]
            }
        )
        main_mac, lan_mac = resolve_gateway_macs(ros)  # type: ignore[arg-type]
        self.assertEqual(main_mac, "02:00:00:00:01:01")
        self.assertEqual(lan_mac, "02:00:00:00:01:02")

    def test_read_metrics_and_ports_with_link_speeds(self) -> None:
        ros = _FakeRouterOSClient(
            objects={
                "/system/resource": {
                    "uptime": "1d2h3m4s",
                    "cpu-load": "11",
                    "total-memory": "1000",
                    "free-memory": "800",
                },
                "/ip/dns": {"servers": "192.168.10.20,1.1.1.1"},
            },
            lists={
                "/system/health": [{"name": "cpu-temperature", "value": "46"}],
                "/interface": [
                    {
                        "name": "sfp-sfpplus1",
                        "running": "true",
                        "mac-address": "02:00:00:00:01:09",
                        "tx-byte": "1000",
                        "rx-byte": "2000",
                        "tx-packet": "10",
                        "rx-packet": "20",
                    },
                    {
                        "name": "ether8",
                        "running": "true",
                        "mac-address": "02:00:00:00:01:08",
                        "tx-byte": "5000",
                        "rx-byte": "9000",
                        "tx-packet": "50",
                        "rx-packet": "90",
                    },
                ],
                "/ip/address": [
                    {"interface": "ether8", "address": "198.51.100.2/30", "disabled": "false"},
                ],
                "/ip/route": [
                    {"dst-address": "0.0.0.0/0", "gateway": "198.51.100.1", "immediate-gw": "198.51.100.1%ether8", "disabled": "false"},
                ],
            },
            posts={
                ("/interface/ethernet/monitor", "sfp-sfpplus1"): [
                    {"status": "link-ok", "rate": "2.5Gbps", "full-duplex": "true"}
                ],
                ("/interface/ethernet/monitor", "ether8"): [
                    {"status": "link-ok", "rate": "1Gbps", "full-duplex": "true"}
                ],
            },
        )
        metrics = read_rb5009_metrics(ros)  # type: ignore[arg-type]
        self.assertEqual(metrics, {"uptime": 93784, "cpu": 11, "mem": 20, "temp": 46})

        ports = (
            GatewayPortConfig(port=1, name="SFP WAN", ros_if="sfp-sfpplus1", type=2, mode=1, physical_type=1, max_bandwidth=2500),
            GatewayPortConfig(port=2, name="WAN", ros_if="ether8", type=0, mode=0, physical_type=0, max_bandwidth=1000),
        )
        statuses, traffics = read_rb5009_ports_and_traffic(
            ros,
            "02:00:00:00:01:01",
            ports=ports,
            wan_latency_ms=14,
        )  # type: ignore[arg-type]
        self.assertEqual(statuses[0]["speed"], 4)  # 2.5Gbps -> enum 4
        self.assertEqual(statuses[0]["duplex"], 2)
        self.assertEqual(statuses[0]["internetState"], 0)
        self.assertEqual(statuses[0]["latency"], 0)
        self.assertEqual(statuses[1]["speed"], 3)  # 1Gbps -> enum 3
        self.assertEqual(statuses[1]["internetState"], 1)
        self.assertEqual(statuses[1]["latency"], 14)
        self.assertEqual(statuses[1]["ip"], "198.51.100.2")
        self.assertEqual(statuses[1]["netmask"], "255.255.255.252")
        self.assertNotIn("publicWanIp", statuses[1])
        self.assertEqual(statuses[1]["ip4"], {"gw": "198.51.100.1", "priDns": "192.168.10.20", "sndDns": "1.1.1.1"})
        self.assertEqual(traffics[1]["tx"], 5000)
        self.assertEqual(traffics[1]["rx"], 9000)

    def test_omada_switch_exclusion_and_connection_traffic_tracker(self) -> None:
        conns_poll_1 = [
            {
                ".id": "*1",
                "src-address": "192.168.10.36",
                "dst-address": "203.0.113.5",
                "orig-bytes": "1000",
                "repl-bytes": "4000",
                "orig-packets": "10",
                "repl-packets": "40",
                "orig-rate": "800",
                "repl-rate": "8000",
            }
        ]
        ros = _FakeRouterOSClient(
            lists={
                "/caps-man/registration-table": [],
                "/ip/neighbor": [
                    {
                        "interface": "ether6,bridge",
                        "platform": "Omada",
                        "system-caps": "bridge,router",
                        "system-description": "Omada Access 52-Port Gigabit Switch",
                    }
                ],
                "/interface/bridge/host": [
                    {"mac-address": "02:11:22:33:44:01", "on-interface": "ether1", "local": "false"},
                    {"mac-address": "02:11:22:33:44:02", "on-interface": "sfp-sfpplus1", "local": "false"},
                    # Behind Omada switch on ether6 -> must be excluded!
                    {"mac-address": "AA:BB:CC:DD:EE:FF", "on-interface": "ether6", "local": "false"},
                ],
                "/ip/dhcp-server/lease": [
                    {
                        "status": "bound",
                        "active-mac-address": "02:11:22:33:44:01",
                        "active-address": "192.168.10.36",
                        "host-name": "server-a",
                        "expires-after": "10m",
                    },
                    {
                        "status": "bound",
                        "active-mac-address": "02:11:22:33:44:02",
                        "active-address": "192.168.11.101",
                        "host-name": "server-b",
                        "expires-after": "10m",
                    },
                    {
                        "status": "bound",
                        "active-mac-address": "AA:BB:CC:DD:EE:FF",
                        "active-address": "192.168.11.50",
                        "host-name": "behind-switch",
                        "expires-after": "10m",
                    },
                ],
                "/ip/arp": [],
                "/ip/firewall/connection": conns_poll_1,
            }
        )

        self.assertEqual(detect_omada_switch_ifaces(ros), {"ether6"})  # type: ignore[arg-type]

        tracker = ConnectionTrafficTracker()
        wired, dhcp = read_rb5009_wired_and_dhcp_clients(ros, traffic_tracker=tracker)  # type: ignore[arg-type]
        self.assertEqual(len(dhcp), 3)
        by_mac = {c["mac"]: c for c in wired}
        self.assertEqual(set(by_mac.keys()), {"02-11-22-33-44-01", "02-11-22-33-44-02"})
        host_a = by_mac["02-11-22-33-44-01"]
        self.assertEqual(host_a["port"], 4)
        # First poll seeds baseline with 0 delta (avoids inflating Omada cumulative totals)
        # while still reporting live throughput txT.
        self.assertEqual(host_a["tx"], 0)
        self.assertEqual(host_a["rx"], 0)
        self.assertEqual(host_a["txT"], 1000)  # 8000 bit/s -> 1000 B/s

        # Second poll: connection grows -> only per-interval delta is reported!
        # tx = client upload (orig delta = 500), rx = client download (repl delta = 2500).
        ros.lists["/ip/firewall/connection"] = [
            {
                ".id": "*1",
                "src-address": "192.168.10.36",
                "dst-address": "203.0.113.5",
                "orig-bytes": "1500",
                "repl-bytes": "6500",
                "orig-packets": "15",
                "repl-packets": "65",
                "orig-rate": "0",
                "repl-rate": "16000",
            }
        ]
        wired2, _ = read_rb5009_wired_and_dhcp_clients(ros, traffic_tracker=tracker)  # type: ignore[arg-type]
        host_a2 = {c["mac"]: c for c in wired2}["02-11-22-33-44-01"]
        self.assertEqual(host_a2["tx"], 500)
        self.assertEqual(host_a2["rx"], 2500)
        self.assertEqual(host_a2["txT"], 2000)

        # Third poll: connection closed -> 0 delta, 0 live throughput.
        ros.lists["/ip/firewall/connection"] = []
        wired3, _ = read_rb5009_wired_and_dhcp_clients(ros, traffic_tracker=tracker)  # type: ignore[arg-type]
        host_a3 = {c["mac"]: c for c in wired3}["02-11-22-33-44-01"]
        self.assertEqual(host_a3["tx"], 0)
        self.assertEqual(host_a3["rx"], 0)
        self.assertEqual(host_a3["txT"], 0)

    def test_load_gateway_config_and_supervisor_specs(self) -> None:
        toml_text = """
state_dir = "./state"

[omada]
host = "192.168.10.50"

[capsman]
host = "192.168.10.1"
username = "omada-ro"
password = "secret"

[gateway]
enabled = true
name = "RB5009UG"
mac = "02:00:00:00:01:01"
lan_mac = "02:00:00:00:01:02"
exclude_ports = ["ether5"]

[[aps]]
id = "ap-garage"
name = "Garage"
mode = "capsman_readonly"
capsman_identity = "Garage"
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(toml_text, encoding="utf-8")
            cfg = load_config(cfg_path)
            self.assertIsNotNone(cfg.gateway)
            assert cfg.gateway is not None
            self.assertEqual(cfg.gateway.name, "RB5009UG")
            self.assertEqual(cfg.gateway.mac, "02:00:00:00:01:01")
            self.assertEqual(cfg.gateway.exclude_ports, ("ether5",))
            self.assertEqual(len(cfg.gateway.ports), 6)

            specs = build_worker_specs(cfg_path, cfg, dump_tx=True)
            self.assertEqual([k for k, _, _ in specs], ["gateway:gateway", "ap:ap-garage"])
            self.assertIn("gateway", specs[0][2])
            self.assertIn("--dump-tx", specs[0][2])

    def test_build_gateway_discovery_managed_state(self) -> None:
        probe = GatewayProbeConfig(
            controller_host="192.168.10.50",
            mac="02:00:00:00:01:01",
            lan_mac="02:00:00:00:01:02",
            ip="192.168.10.1",
            name="RB5009UG",
        )
        metrics = {"uptime": 123, "cpu": 5, "mem": 20, "temp": 45}
        factory_msg = build_gateway_discovery(probe, metrics, seq=1)
        self.assertTrue(factory_msg["body"]["deviceInfo"]["isFactory"])
        self.assertEqual(factory_msg["body"]["deviceInfo"]["modelVer"], "2.0")
        self.assertEqual(factory_msg["body"]["deviceInfo"]["fwVer"], "2.1.2")
        self.assertEqual(factory_msg["body"]["controller"]["controllerId"], "")

        managed_msg = build_gateway_discovery(
            probe,
            metrics,
            seq=2,
            controller_id="0123456789abcdef0123456789abcdef",
            is_factory=False,
        )
        self.assertFalse(managed_msg["body"]["deviceInfo"]["isFactory"])
        self.assertEqual(
            managed_msg["body"]["controller"]["controllerId"],
            "0123456789abcdef0123456789abcdef",
        )
        self.assertEqual(
            managed_msg["body"]["controller"]["destOmadacId"],
            "0123456789abcdef0123456789abcdef",
        )

    def test_build_gateway_set_response_incremental_and_sections(self) -> None:
        set_body = {
            "sequenceId": 42,
            "configVersionInc": 1,
            "network": {
                "networks": [
                    {"id": "net-99", "vlan": 99, "name": "TestVlan", "operation": 1},
                ]
            },
            "port": {"ports": [{"id": 6, "pvid": 1}]},
        }
        resp, new_ver = build_gateway_set_response(set_body, current_config_version=1, errcode=0)
        self.assertEqual(new_ver, 2)
        self.assertEqual(resp["errcode"], 0)
        self.assertEqual(resp["sequenceId"], 42)
        self.assertEqual(resp["configVersion"], 2)
        self.assertEqual(
            resp["network"],
            {"errCode": 0, "networks": [{"id": "net-99", "errCode": 0}]},
        )
        self.assertEqual(
            resp["port"],
            {"errCode": 0, "ports": [{"id": 6, "errCode": 0}]},
        )

        # Error leaves configVersion unchanged
        err_resp, err_ver = build_gateway_set_response(set_body, current_config_version=2, errcode=1)
        self.assertEqual(err_ver, 2)
        self.assertEqual(err_resp["errcode"], 1)
        self.assertEqual(err_resp["configVersion"], 2)
        self.assertEqual(err_resp["network"]["errCode"], 1)

        # Rebuild cfg result
        rb_res = build_gateway_rebuild_cfg_result(
            {"configVersion": 3, "reset": 1, "network": {"networks": [{"id": "net-99"}]}}
        )
        self.assertEqual(
            rb_res,
            {"errcode": 0, "network": {"errCode": 0, "networks": [{"id": "net-99", "errCode": 0}]}},
        )
        self.assertIsNone(build_gateway_rebuild_cfg_result({"configVersion": 3, "reset": 0}))


if __name__ == "__main__":
    unittest.main()
