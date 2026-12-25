import unittest

from omada_mikrotik.adapters.gateway_vlan import MikroTikVlanReconciler


class _FakeRouterOSStore:
    def __init__(self) -> None:
        self._next_id = 100
        self.tables: dict[str, list[dict[str, str]]] = {
            "/interface/vlan": [
                {".id": "*1", "name": "manual-vlan99", "vlan-id": "99", "interface": "bridge", "comment": "manual"}
            ],
            "/ip/address": [
                {".id": "*2", "address": "192.168.10.1/23", "interface": "bridge", "comment": "defconf"}
            ],
            "/interface/list/member": [
                {".id": "*3", "list": "LAN", "interface": "bridge", "comment": "defconf"}
            ],
            "/ip/pool": [
                {".id": "*4", "name": "default-dhcp", "ranges": "192.168.11.100-192.168.11.250"}
            ],
            "/ip/dhcp-server/network": [
                {".id": "*5", "address": "192.168.10.0/23", "gateway": "192.168.10.1"}
            ],
            "/ip/dhcp-server": [
                {".id": "*6", "name": "defconf", "interface": "bridge", "address-pool": "default-dhcp"}
            ],
            "/ip/firewall/filter": [
                {".id": "*7", "chain": "forward", "action": "drop", "comment": "manual-rule"}
            ],
        }

    def get_list(self, path: str) -> list[dict[str, str]]:
        return list(self.tables.get(path, []))

    def put(self, path: str, body: dict[str, object]) -> dict[str, str]:
        self._next_id += 1
        row = {".id": f"*{self._next_id}", **{k: str(v) for k, v in body.items()}}
        self.tables.setdefault(path, []).append(row)
        return row

    def patch(self, path: str, item_id: str, body: dict[str, object]) -> dict[str, str]:
        for row in self.tables.get(path, []):
            if row.get(".id") == item_id:
                for k, v in body.items():
                    row[k] = str(v)
                return row
        raise AssertionError(f"Missing id {item_id} in {path}")

    def delete(self, path: str, item_id: str) -> None:
        rows = self.tables.get(path, [])
        self.tables[path] = [r for r in rows if r.get(".id") != item_id]


class TestGatewayVlanReconciler(unittest.TestCase):
    def test_create_update_isolate_and_delete_vlan_safely(self) -> None:
        store = _FakeRouterOSStore()
        rec = MikroTikVlanReconciler(store)  # type: ignore[arg-type]

        # 1. Create VLAN 20 (IoT) with DHCP + isolation; VLAN 1 Default must be skipped!
        set_create = {
            "network": {
                "networks": [
                    {
                        "name": "Default",
                        "default": 1,
                        "operation": 1,
                        "purpose": "interface",
                        "vlan": 1,
                        "gateway": "192.168.10.1",
                        "netmask": "255.255.254.0",
                        "dhcpServer": {"enable": 1, "ipaddrStart": "192.168.11.100", "ipaddrEnd": "192.168.11.250"},
                    },
                    {
                        "name": "IoT",
                        "operation": 1,
                        "purpose": "interface",
                        "vlan": 20,
                        "isolation": "on",
                        "gateway": "192.168.20.1",
                        "netmask": "255.255.255.0",
                        "dhcpServer": {
                            "enable": 1,
                            "dns": "auto",
                            "leasetime": 60,
                            "ipaddrStart": "192.168.20.100",
                            "ipaddrEnd": "192.168.20.200",
                        },
                    },
                ]
            }
        }
        s1 = rec.reconcile_from_set_request(set_create)
        self.assertEqual(s1.upserted, (20,))
        self.assertEqual(s1.skipped, (1,))
        self.assertEqual(s1.errors, ())

        self.assertTrue(any(r["name"] == "omada-vlan20" and r["vlan-id"] == "20" for r in store.tables["/interface/vlan"]))
        self.assertTrue(any(r["address"] == "192.168.20.1/24" and r["interface"] == "omada-vlan20" for r in store.tables["/ip/address"]))
        self.assertTrue(any(r["interface"] == "omada-vlan20" and r["list"] == "LAN" for r in store.tables["/interface/list/member"]))
        self.assertTrue(any(r["name"] == "omada-pool-vlan20" and r["ranges"] == "192.168.20.100-192.168.20.200" for r in store.tables["/ip/pool"]))
        self.assertTrue(any(r["name"] == "omada-dhcp-vlan20" and r["lease-time"] == "60m" for r in store.tables["/ip/dhcp-server"]))
        self.assertTrue(any(r["address"] == "192.168.20.0/24" and r["dns-server"] == "192.168.20.1" for r in store.tables["/ip/dhcp-server/network"]))
        self.assertTrue(any(r["comment"] == "omada-managed:vlan20:isolation" and r["action"] == "drop" for r in store.tables["/ip/firewall/filter"]))

        # 2. Update VLAN 20: disable isolation, change DHCP range -> patches in place, deletes isolation rule.
        set_update = {
            "network": {
                "networks": [
                    {
                        "name": "IoT",
                        "operation": 3,
                        "purpose": "interface",
                        "vlan": 20,
                        "isolation": "off",
                        "gateway": "192.168.20.1",
                        "netmask": "255.255.255.0",
                        "dhcpServer": {
                            "enable": 1,
                            "dns": "1.1.1.1",
                            "leasetime": 120,
                            "ipaddrStart": "192.168.20.50",
                            "ipaddrEnd": "192.168.20.150",
                        },
                    }
                ]
            }
        }
        s2 = rec.reconcile_from_set_request(set_update)
        self.assertEqual(s2.upserted, (20,))
        pools = [r for r in store.tables["/ip/pool"] if r["name"] == "omada-pool-vlan20"]
        self.assertEqual(len(pools), 1)
        self.assertEqual(pools[0]["ranges"], "192.168.20.50-192.168.20.150")
        self.assertFalse(any(r["comment"] == "omada-managed:vlan20:isolation" for r in store.tables["/ip/firewall/filter"]))

        # 3. Delete VLAN 20 + attempt delete VLAN 1 -> VLAN 20 cleaned, VLAN 1 & manual rules untouched!
        set_delete = {
            "network": {
                "networks": [
                    {"name": "Default", "operation": 2, "vlan": 1},
                    {"name": "IoT", "operation": 2, "vlan": 20},
                ]
            }
        }
        s3 = rec.reconcile_from_set_request(set_delete)
        self.assertEqual(s3.deleted, (20,))
        self.assertEqual(s3.skipped, (1,))
        self.assertEqual([r["name"] for r in store.tables["/interface/vlan"]], ["manual-vlan99"])
        self.assertEqual([r["address"] for r in store.tables["/ip/address"]], ["192.168.10.1/23"])
        self.assertEqual([r["name"] for r in store.tables["/ip/dhcp-server"]], ["defconf"])
        self.assertEqual([r["comment"] for r in store.tables["/ip/firewall/filter"]], ["manual-rule"])

    def test_l2_only_vlan_creates_only_vlan_interface(self) -> None:
        store = _FakeRouterOSStore()
        rec = MikroTikVlanReconciler(store)  # type: ignore[arg-type]
        s = rec.reconcile_from_set_request(
            {"network": {"networks": [{"name": "CamVLAN", "operation": 1, "purpose": "vlan", "vlan": 30}]}}
        )
        self.assertEqual(s.upserted, (30,))
        self.assertTrue(any(r["name"] == "omada-vlan30" for r in store.tables["/interface/vlan"]))
        self.assertFalse(any(r["interface"] == "omada-vlan30" for r in store.tables["/ip/address"]))


if __name__ == "__main__":
    unittest.main()
