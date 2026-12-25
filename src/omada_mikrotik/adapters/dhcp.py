"""RouterOS DHCP leases and ARP table client metadata overlay."""
from __future__ import annotations

import logging
from typing import Any

from open_omada_device_agent.contexts.clients.domain import (
    ClientPortalState,
    WirelessClientState,
)

from ..routeros.client import RouterOSClient, RouterOSError
from ..routeros.parsers import normalize_mac

log = logging.getLogger("omada_mikrotik.dhcp")


def parse_routeros_dhcp_and_arp(
    leases: list[dict[str, Any]],
    arp_entries: list[dict[str, Any]],
) -> tuple[WirelessClientState, ...]:
    """Merge RouterOS DHCP leases and ARP entries into client metadata overlays."""
    by_mac: dict[str, tuple[str | None, str | None]] = {}

    for entry in arp_entries:
        if str(entry.get("disabled", "")).lower() == "true":
            continue
        if str(entry.get("invalid", "")).lower() == "true":
            continue
        raw_mac = entry.get("mac-address")
        ipv4 = str(entry.get("address") or "").strip() or None
        if not raw_mac or not ipv4:
            continue
        try:
            mac = normalize_mac(str(raw_mac))
        except ValueError:
            continue
        by_mac.setdefault(mac, (ipv4, None))

    # Bound DHCP leases take precedence over ARP and provide hostnames.
    for lease in leases:
        if str(lease.get("disabled", "")).lower() == "true":
            continue
        raw_mac = lease.get("active-mac-address") or lease.get("mac-address")
        if not raw_mac:
            continue
        try:
            mac = normalize_mac(str(raw_mac))
        except ValueError:
            continue
        status = str(lease.get("status", "")).lower()
        ipv4 = str(lease.get("active-address") or lease.get("address") or "").strip() or None
        hostname = str(lease.get("host-name") or "").strip() or None
        if not hostname:
            comment = str(lease.get("comment") or "").strip()
            if comment:
                hostname = comment
        prev_ip, prev_name = by_mac.get(mac, (None, None))
        if status == "bound" or prev_ip is None:
            by_mac[mac] = (ipv4 or prev_ip, hostname or prev_name)
        elif hostname and not prev_name:
            by_mac[mac] = (prev_ip, hostname)

    return tuple(
        WirelessClientState(
            mac=mac,
            ipv4=ipv4,
            hostname=hostname,
            portal_state=ClientPortalState.UNKNOWN,
        )
        for mac, (ipv4, hostname) in sorted(by_mac.items())
    )


class RouterOSDhcpMetadataCollector:
    """Fetches DHCP leases + ARP from the primary MikroTik router (e.g. RB5009)."""

    def __init__(self, client: RouterOSClient | None) -> None:
        self._client = client

    def collect(self) -> tuple[WirelessClientState, ...]:
        if self._client is None:
            return ()
        leases: list[dict[str, Any]] = []
        arp_entries: list[dict[str, Any]] = []
        try:
            leases = self._client.get_list("/ip/dhcp-server/lease")
        except RouterOSError as exc:
            log.warning("Failed to read DHCP leases from %s: %s", self._client.host, exc)
        try:
            arp_entries = self._client.get_list("/ip/arp")
        except RouterOSError as exc:
            log.warning("Failed to read ARP table from %s: %s", self._client.host, exc)
        return parse_routeros_dhcp_and_arp(leases, arp_entries)
