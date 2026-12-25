"""Opt-in MikroTik RouterOS VLAN reconciler driven by Omada Gateway SET_REQUESTs.

Strictly manages ONLY VLANs with ID > 1 and ONLY RouterOS objects carrying the
configured managed prefix (default ``omada-``). Never modifies VLAN 1 (Default LAN),
WAN interfaces, NAT, routing, or manually created RouterOS rules.
"""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import logging
from typing import Any

from ..routeros.client import RouterOSClient, RouterOSError

log = logging.getLogger("omada_mikrotik.gateway_vlan")

_OP_UPSERT = {1, 3}
_OP_DELETE = 2


@dataclass(frozen=True)
class VlanReconcileSummary:
    upserted: tuple[int, ...] = ()
    deleted: tuple[int, ...] = ()
    skipped: tuple[int, ...] = ()
    errors: tuple[str, ...] = ()


def _is_truthy(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    return str(val or "").strip().lower() in ("1", "true", "on", "yes")


def _parse_vlan_network(entry: dict[str, Any]) -> tuple[int, str, str, str, int, bool, dict[str, Any]]:
    """Extract normalized fields from one Omada SET_REQUEST network.networks item."""
    vid = int(entry.get("vlan", 0))
    op = int(entry.get("operation", 1))
    name = str(entry.get("name") or f"vlan{vid}").strip()
    purpose = str(entry.get("purpose") or "interface").strip().lower()
    gw = str(entry.get("gateway") or "").strip()
    mask = str(entry.get("netmask") or "").strip()
    isolation = _is_truthy(entry.get("isolation"))
    dhcp = entry.get("dhcpServer") if isinstance(entry.get("dhcpServer"), dict) else {}
    return vid, name, purpose, gw, op, isolation, {
        "mask": mask,
        "dhcp": dhcp,
        "is_default": _is_truthy(entry.get("default")),
    }


def _build_cidr_and_network(gateway: str, netmask: str) -> tuple[str, str]:
    iface = ipaddress.IPv4Interface(f"{gateway}/{netmask}")
    return f"{iface.ip}/{iface.network.prefixlen}", str(iface.network)


def _resolve_dns(dhcp_cfg: dict[str, Any], gateway: str) -> str:
    raw = dhcp_cfg.get("dns")
    if isinstance(raw, list):
        ips = [str(x).strip() for x in raw if str(x).strip()]
        if ips:
            return ",".join(ips)
    elif isinstance(raw, str):
        text = raw.strip()
        if text and text.lower() != "auto":
            return text
    pri = str(dhcp_cfg.get("priDns") or "").strip()
    snd = str(dhcp_cfg.get("sndDns") or "").strip()
    if pri:
        return f"{pri},{snd}" if snd else pri
    return gateway


class MikroTikVlanReconciler:
    """Reconciles Omada Gateway VLAN networks (vlan > 1) onto RouterOS 7."""

    def __init__(
        self,
        client: RouterOSClient,
        *,
        bridge: str = "bridge",
        lan_interface_list: str = "LAN",
        managed_prefix: str = "omada-",
    ) -> None:
        self._client = client
        self._bridge = bridge
        self._lan_list = lan_interface_list
        self._prefix = managed_prefix

    def _if_name(self, vid: int) -> str:
        return f"{self._prefix}vlan{vid}"

    def _pool_name(self, vid: int) -> str:
        return f"{self._prefix}pool-vlan{vid}"

    def _dhcp_name(self, vid: int) -> str:
        return f"{self._prefix}dhcp-vlan{vid}"

    def _tag(self, vid: int) -> str:
        return f"{self._prefix}managed:vlan{vid}"

    def _isolation_comment(self, vid: int) -> str:
        return f"{self._tag(vid)}:isolation"

    def reconcile_from_set_request(self, set_body: dict[str, Any]) -> VlanReconcileSummary:
        network_section = set_body.get("network")
        if not isinstance(network_section, dict):
            return VlanReconcileSummary()
        networks = network_section.get("networks")
        if not isinstance(networks, list) or not networks:
            return VlanReconcileSummary()

        upserted: list[int] = []
        deleted: list[int] = []
        skipped: list[int] = []
        errors: list[str] = []

        for raw in networks:
            if not isinstance(raw, dict):
                continue
            try:
                vid, name, purpose, gw, op, isolation, extra = _parse_vlan_network(raw)
            except (TypeError, ValueError) as exc:
                errors.append(f"Invalid network entry: {exc}")
                continue

            # Hard safety guard: never touch VLAN 1 (Default LAN) or out-of-range IDs.
            if vid <= 1 or vid > 4094 or extra["is_default"]:
                skipped.append(vid)
                continue

            try:
                if op == _OP_DELETE:
                    if self._delete_vlan(vid):
                        deleted.append(vid)
                elif op in _OP_UPSERT:
                    self._upsert_vlan(
                        vid=vid,
                        name=name,
                        purpose=purpose,
                        gateway=gw,
                        netmask=extra["mask"],
                        isolation=isolation,
                        dhcp_cfg=extra["dhcp"],
                    )
                    upserted.append(vid)
                else:
                    skipped.append(vid)
            except (RouterOSError, ValueError) as exc:
                msg = f"VLAN {vid} ({name}) reconcile failed: {exc}"
                log.warning("%s", msg)
                errors.append(msg)

        return VlanReconcileSummary(
            upserted=tuple(upserted),
            deleted=tuple(deleted),
            skipped=tuple(skipped),
            errors=tuple(errors),
        )

    def _upsert_vlan(
        self,
        *,
        vid: int,
        name: str,
        purpose: str,
        gateway: str,
        netmask: str,
        isolation: bool,
        dhcp_cfg: dict[str, Any],
    ) -> None:
        if_name = self._if_name(vid)
        tag = self._tag(vid)

        # 1. /interface/vlan
        self._upsert_by_match(
            "/interface/vlan",
            match_fn=lambda row: str(row.get("name") or "") == if_name,
            payload={
                "name": if_name,
                "vlan-id": str(vid),
                "interface": self._bridge,
                "disabled": "false",
                "comment": tag,
            },
        )

        # VLAN-only (L2): no gateway IP, DHCP, or L3 rules.
        if purpose == "vlan" or not gateway or not netmask:
            log.info("Reconciled L2-only VLAN %d (%s) -> %s on %s", vid, name, if_name, self._bridge)
            return

        cidr, net_cidr = _build_cidr_and_network(gateway, netmask)

        # 2. /ip/address
        self._upsert_by_match(
            "/ip/address",
            match_fn=lambda row: str(row.get("interface") or "") == if_name and str(row.get("comment") or "") == tag,
            payload={
                "address": cidr,
                "interface": if_name,
                "disabled": "false",
                "comment": tag,
            },
        )

        # 3. /interface/list/member (add VLAN interface to LAN list for DNS/DHCP/NAT)
        if self._lan_list:
            self._upsert_by_match(
                "/interface/list/member",
                match_fn=lambda row: str(row.get("interface") or "") == if_name
                and str(row.get("list") or "") == self._lan_list,
                payload={
                    "list": self._lan_list,
                    "interface": if_name,
                    "comment": tag,
                },
            )

        # 4. Optional DHCP server (pool + network + server)
        dhcp_enabled = _is_truthy(dhcp_cfg.get("enable"))
        start_ip = str(dhcp_cfg.get("ipaddrStart") or "").strip()
        end_ip = str(dhcp_cfg.get("ipaddrEnd") or "").strip()
        if dhcp_enabled and start_ip and end_ip:
            # Validate range IPs before writing to RouterOS.
            ipaddress.IPv4Address(start_ip)
            ipaddress.IPv4Address(end_ip)
            pool_name = self._pool_name(vid)
            dhcp_name = self._dhcp_name(vid)
            dns_server = _resolve_dns(dhcp_cfg, gateway)
            try:
                lease_min = max(1, int(dhcp_cfg.get("leasetime", 120)))
            except (TypeError, ValueError):
                lease_min = 120

            self._upsert_by_match(
                "/ip/pool",
                match_fn=lambda row: str(row.get("name") or "") == pool_name,
                payload={
                    "name": pool_name,
                    "ranges": f"{start_ip}-{end_ip}",
                    "comment": tag,
                },
            )
            self._upsert_by_match(
                "/ip/dhcp-server/network",
                match_fn=lambda row: str(row.get("comment") or "") == tag,
                payload={
                    "address": net_cidr,
                    "gateway": gateway,
                    "dns-server": dns_server,
                    "comment": tag,
                },
            )
            self._upsert_by_match(
                "/ip/dhcp-server",
                match_fn=lambda row: str(row.get("name") or "") == dhcp_name,
                payload={
                    "name": dhcp_name,
                    "interface": if_name,
                    "address-pool": pool_name,
                    "lease-time": f"{lease_min}m",
                    "disabled": "false",
                    "comment": tag,
                },
            )
        else:
            self._delete_matching("/ip/dhcp-server", lambda r: str(r.get("name") or "") == self._dhcp_name(vid))
            self._delete_matching("/ip/dhcp-server/network", lambda r: str(r.get("comment") or "") == tag)
            self._delete_matching("/ip/pool", lambda r: str(r.get("name") or "") == self._pool_name(vid))

        # 5. Optional Network Isolation firewall rule (block VLAN -> LAN, allow WAN/internet)
        iso_comment = self._isolation_comment(vid)
        if isolation and self._lan_list:
            self._upsert_by_match(
                "/ip/firewall/filter",
                match_fn=lambda row: str(row.get("comment") or "") == iso_comment,
                payload={
                    "chain": "forward",
                    "in-interface": if_name,
                    "out-interface-list": self._lan_list,
                    "action": "drop",
                    "disabled": "false",
                    "comment": iso_comment,
                },
            )
        else:
            self._delete_matching("/ip/firewall/filter", lambda r: str(r.get("comment") or "") == iso_comment)

        log.info(
            "Reconciled VLAN %d (%s): if=%s cidr=%s dhcp=%s isolation=%s",
            vid,
            name,
            if_name,
            cidr,
            dhcp_enabled,
            isolation,
        )

    def _delete_vlan(self, vid: int) -> bool:
        if_name = self._if_name(vid)
        tag = self._tag(vid)
        iso_comment = self._isolation_comment(vid)
        removed = False
        removed |= self._delete_matching(
            "/ip/firewall/filter", lambda r: str(r.get("comment") or "") == iso_comment
        )
        removed |= self._delete_matching(
            "/ip/dhcp-server", lambda r: str(r.get("name") or "") == self._dhcp_name(vid)
        )
        removed |= self._delete_matching(
            "/ip/dhcp-server/network", lambda r: str(r.get("comment") or "") == tag
        )
        removed |= self._delete_matching(
            "/ip/pool", lambda r: str(r.get("name") or "") == self._pool_name(vid)
        )
        removed |= self._delete_matching(
            "/interface/list/member",
            lambda r: str(r.get("interface") or "") == if_name and str(r.get("comment") or "") == tag,
        )
        removed |= self._delete_matching(
            "/ip/address",
            lambda r: str(r.get("interface") or "") == if_name and str(r.get("comment") or "") == tag,
        )
        removed |= self._delete_matching(
            "/interface/vlan", lambda r: str(r.get("name") or "") == if_name and str(r.get("comment") or "") == tag
        )
        if removed:
            log.info("Removed Omada-managed VLAN %d (%s)", vid, if_name)
        return removed

    def _upsert_by_match(
        self,
        path: str,
        *,
        match_fn: Any,
        payload: dict[str, Any],
    ) -> None:
        rows = self._client.get_list(path)
        existing = next((r for r in rows if match_fn(r) and r.get(".id")), None)
        if existing is not None:
            self._client.patch(path, str(existing[".id"]), payload)
        else:
            self._client.put(path, payload)

    def _delete_matching(self, path: str, match_fn: Any) -> bool:
        removed = False
        try:
            rows = self._client.get_list(path)
        except RouterOSError:
            return False
        for row in rows:
            if match_fn(row) and row.get(".id"):
                self._client.delete(path, str(row[".id"]))
                removed = True
        return removed
