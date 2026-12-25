import unittest

from omada_mikrotik.omada_sync import (
    build_dhcp_reservation_payloads,
    build_port_forwarding_payloads,
    build_static_routing_payloads,
    sync_rb5009_to_omada,
)


class _FakeRouterOS:
    def __init__(self, lists: dict[str, list[dict[str, object]]]) -> None:
        self._lists = lists

    def get_list(self, path: str) -> list[dict[str, object]]:
        return self._lists.get(path, [])


class _FakeOmadaApi:
    def __init__(self) -> None:
        self.posted: list[tuple[str, dict[str, object]]] = []
        self._dhcp: list[dict[str, object]] = [
            {"mac": "AA-BB-CC-DD-EE-01", "ip": "192.168.11.10"}
        ]
        self._nat: list[dict[str, object]] = []
        self._routes: list[dict[str, object]] = []

    def login(self) -> str:
        return "tok"

    def site_path(self, suffix: str) -> str:
        return f"/cid/api/v2/sites/sid{suffix}"

    def request(self, method: str, path: str, body=None, *, auth: bool = True):
        if method == "GET":
            if "/setting/lan/networks" in path:
                return {"errorCode": 0, "result": {"data": [{"id": "lan1", "primary": True, "gatewaySubnet": "192.168.10.1/23"}]}}
            if "/setting/wan/networks" in path:
                return {"errorCode": 0, "result": {"portUuids": ["2_wan"]}}
            if "/setting/service/dhcp" in path:
                return {"errorCode": 0, "result": {"data": self._dhcp}}
            if "/setting/transmission/portForwardings" in path:
                return {"errorCode": 0, "result": {"data": self._nat}}
            if "/setting/transmission/staticRoutings" in path:
                return {"errorCode": 0, "result": {"data": self._routes}}
        if method == "POST":
            self.posted.append((path, dict(body)))
            return {"errorCode": 0, "msg": "Success."}
        return {"errorCode": -1}


class TestOmadaSync(unittest.TestCase):
    def test_builders_filter_and_format_correctly(self) -> None:
        dhcp = build_dhcp_reservation_payloads(
            [
                {"dynamic": "false", "disabled": "false", "mac-address": "aa:bb:cc:dd:ee:01", "address": "192.168.11.10", "host-name": "shelly1"},
                {"dynamic": "true", "mac-address": "aa:bb:cc:dd:ee:02", "address": "192.168.11.11", "host-name": "dyn"},
                {"dynamic": "false", "mac-address": "aa:bb:cc:dd:ee:03", "address": "10.0.0.5", "host-name": "outside"},
            ],
            net_id="lan1",
            subnet="192.168.10.1/23",
        )
        self.assertEqual(len(dhcp), 1)
        self.assertEqual(dhcp[0]["mac"], "AA-BB-CC-DD-EE-01")
        self.assertEqual(dhcp[0]["netId"], "lan1")

        nat = build_port_forwarding_payloads(
            [
                {"chain": "srcnat", "action": "masquerade"},
                {"chain": "dstnat", "protocol": "tcp", "dst-port": "5001", "to-addresses": "192.168.11.254", "to-ports": "5001", "comment": "NAS HTTPS", "disabled": "false"},
                {"chain": "dstnat", "protocol": "udp", "dst-port": "1194", "to-addresses": "192.168.10.20", "to-ports": "1194", "comment": "VPN", "disabled": "true"},
            ],
            wan_port_uuid="2_wan",
        )
        self.assertEqual(len(nat), 2)
        self.assertEqual(nat[0]["protocol"], 1)
        self.assertTrue(nat[0]["status"])
        self.assertEqual(nat[1]["protocol"], 2)
        self.assertFalse(nat[1]["status"])

        routes = build_static_routing_payloads(
            [
                {"static": "true", "dst-address": "0.0.0.0/0", "gateway": "198.51.100.1", "distance": "1"},
                {"static": "true", "dst-address": "172.16.10.0/24", "gateway": "192.168.30.1", "distance": "1", "disabled": "false"},
                {"static": "false", "dst-address": "192.168.72.0/24", "gateway": "198.51.100.2", "distance": "1"},
            ]
        )
        self.assertEqual(len(routes), 1)
        self.assertEqual(routes[0]["destinations"], ["172.16.10.0/24"])
        self.assertEqual(routes[0]["nextHopIp"], "192.168.30.1")

    def test_sync_is_idempotent(self) -> None:
        ros = _FakeRouterOS(
            {
                "/ip/dhcp-server/lease": [
                    {"dynamic": "false", "mac-address": "aa:bb:cc:dd:ee:01", "address": "192.168.11.10", "host-name": "existing"},
                    {"dynamic": "false", "mac-address": "aa:bb:cc:dd:ee:02", "address": "192.168.11.11", "host-name": "new1"},
                ],
                "/ip/firewall/nat": [
                    {"chain": "dstnat", "protocol": "tcp", "dst-port": "443", "to-addresses": "192.168.10.20", "comment": "HTTPS"},
                ],
                "/ip/route": [
                    {"static": "true", "dst-address": "172.16.10.0/24", "gateway": "192.168.30.1", "distance": "1"},
                ],
            }
        )
        api = _FakeOmadaApi()
        summary = sync_rb5009_to_omada(ros, api)  # type: ignore[arg-type]
        self.assertEqual(summary.dhcp_skipped, 1)
        self.assertEqual(summary.dhcp_added, 1)
        self.assertEqual(summary.nat_added, 1)
        self.assertEqual(summary.routes_added, 1)
        self.assertEqual(len(api.posted), 3)


if __name__ == "__main__":
    unittest.main()
