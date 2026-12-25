"""Wiring between omada-mikrotik adapters and Open Omada Device Agent ECSP runtime."""
from __future__ import annotations

from dataclasses import dataclass, field
import ipaddress
import logging
from pathlib import Path
import socket
import sys
import threading
from typing import Any, Callable, Mapping

from .config import AccessPointConfig, ProxyConfig

log = logging.getLogger("omada_mikrotik.runtime")


def ensure_vendor_on_path() -> None:
    """Add bundled vendor/open-omada-device-agent/src to sys.path if not already installed."""
    repo_root = Path(__file__).resolve().parents[2]
    vendor_src = repo_root / "vendor" / "open-omada-device-agent" / "src"
    if vendor_src.is_dir():
        vendor_str = str(vendor_src)
        if vendor_str not in sys.path:
            sys.path.insert(0, vendor_str)
    # open_omada_device_agent.config imports dotenv even when settings come from config.toml.
    if "dotenv" not in sys.modules:
        try:
            __import__("dotenv")
        except ImportError:
            import types

            stub = types.ModuleType("dotenv")
            stub.load_dotenv = lambda *_a, **_kw: False  # type: ignore[attr-defined]
            sys.modules["dotenv"] = stub


def write_controller_option_138(controller_host: str) -> Path | None:
    """Publish explicit unicast Omada controller IP via DHCP option 138 file."""
    host = controller_host.strip()
    if not host:
        return None
    try:
        ipv4_str = socket.gethostbyname(host)
        ipv4 = ipaddress.IPv4Address(ipv4_str)
    except (OSError, ValueError) as exc:
        log.warning("Could not resolve Omada controller host %r to IPv4: %s", host, exc)
        return None
    target = Path("/tmp/open-omada-agent/dhcp-option-138")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(ipv4.packed.hex() + "\n", encoding="ascii")
    log.info("Configured unicast Omada controller %s (%s) via %s", host, ipv4, target)
    return target


def install_bind_ip_hook(bind_ip: str) -> None:
    """Bind UDP discovery and TCP management sockets to a specific local IP alias in this worker."""
    bind_ip = bind_ip.strip()
    if not bind_ip:
        return
    ipaddress.IPv4Address(bind_ip)

    orig_create_connection = socket.create_connection

    def _bound_create_connection(address: Any, timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT, source_address: Any = None, **kwargs: Any) -> socket.socket:
        if source_address is None:
            source_address = (bind_ip, 0)
        return orig_create_connection(address, timeout=timeout, source_address=source_address, **kwargs)

    socket.create_connection = _bound_create_connection  # type: ignore[assignment]
    log.info("Installed outbound TCP source-IP binding hook for %s", bind_ip)


@dataclass(frozen=True)
class MikroTikAgentRuntime:
    """Drop-in ManagedSessionServices runtime for open_omada_device_agent.discovery.run."""

    configuration: Any
    inform: Any
    state_repository: Any
    settings: Any
    device_profile: Any
    capabilities: Any
    notifications: Any
    session_reset: threading.Event = field(default_factory=threading.Event)
    get_handlers: Mapping[str, Callable[[Any], dict[str, Any]]] = field(default_factory=dict)
    portal_queries: Callable[[], list[dict[str, Any]]] | None = None
    factory_reset: Any = None


def build_mikrotik_runtime(
    proxy_config: ProxyConfig,
    ap_config: AccessPointConfig,
) -> MikroTikAgentRuntime:
    """Build an Open Omada ECSP runtime wired to MikroTik REST adapters for one AP."""
    ensure_vendor_on_path()

    from open_omada_device_agent.adapters.outbound.openwrt.client_observations import (
        client_stats_payload,
        merge_associated_wireless_client_states,
    )
    from open_omada_device_agent.application.configuration import ApplyDeviceConfiguration
    from open_omada_device_agent.application.notifications import OutboundNotifications
    from open_omada_device_agent.application.settings import AgentSettings
    from open_omada_device_agent.contexts.lifecycle.infrastructure.session_state import (
        JsonSessionStateRepository,
    )
    from open_omada_device_agent.projections.inform import InformAssembler, LanObservation

    from .adapters.capsman import CapsmanTelemetryAdapter
    from .adapters.device_profile import MikroTikAccessPointProfile, build_mikrotik_capabilities
    from .adapters.dhcp import RouterOSDhcpMetadataCollector
    from .adapters.wireless_config import (
        MikroTikCapsmanConfigPort,
        MikroTikWirelessConfigPort,
        ReadOnlyConfigurationApplier,
    )
    from .adapters.wireless_telemetry import DirectWirelessTelemetryAdapter
    from .routeros.client import RouterOSClient
    from .routeros.parsers import normalize_mac

    omada = proxy_config.omada
    ap_state_dir = proxy_config.state_dir / ap_config.id
    ap_state_dir.mkdir(parents=True, exist_ok=True)

    dhcp_client = RouterOSClient(proxy_config.dhcp_router) if proxy_config.dhcp_router else None
    dhcp_collector = RouterOSDhcpMetadataCollector(dhcp_client)

    resolved_mac = ap_config.mac
    resolved_ip = ap_config.device_ip or ap_config.bind_ip
    resource_client: RouterOSClient | None = None

    if ap_config.mode in ("capsman_readonly", "capsman_managed"):
        if proxy_config.capsman is None:
            raise ValueError(f"AP {ap_config.id!r} requires [capsman] in config")
        capsman_client = RouterOSClient(proxy_config.capsman)
        telemetry_adapter = CapsmanTelemetryAdapter(
            capsman_client,
            identity=ap_config.capsman_identity or ap_config.name,
            base_mac=ap_config.capsman_base_mac or ap_config.mac,
        )
        # Resolve missing MAC or IP from live CAPsMAN remote-cap table (and DHCP/ARP for L2 CAPsMAN).
        if not resolved_mac or not resolved_ip:
            snap = telemetry_adapter.poll_snapshot()
            if snap.remote_cap is not None:
                resolved_mac = resolved_mac or snap.remote_cap.base_mac
                resolved_ip = resolved_ip or snap.remote_cap.ip
                if not resolved_ip:
                    candidates = {m for m in (snap.remote_cap.cap_mac, snap.remote_cap.base_mac) if m}
                    prefix = snap.remote_cap.base_mac[:14]
                    overlay = dhcp_collector.collect()
                    for entry in overlay:
                        if entry.ipv4 and entry.mac in candidates:
                            resolved_ip = entry.ipv4
                            break
                    if not resolved_ip:
                        for entry in overlay:
                            if entry.ipv4 and entry.mac.startswith(prefix):
                                resolved_ip = entry.ipv4
                                break
        # Optional direct RouterOS connection for real AP CPU/RAM/uptime if configured
        if ap_config.routeros is not None:
            resource_client = RouterOSClient(ap_config.routeros)
        collect_clients = telemetry_adapter.collect_clients
        collect_wireless = telemetry_adapter.collect_wireless_inform
        collect_lan_traffic = telemetry_adapter.collect_lan_traffic
    else:
        if ap_config.routeros is None:
            raise ValueError(f"AP {ap_config.id!r} requires [aps.routeros] in wireless_direct mode")
        direct_client = RouterOSClient(ap_config.routeros)
        resource_client = direct_client
        direct_adapter = DirectWirelessTelemetryAdapter(direct_client)
        resolved_ip = resolved_ip or ap_config.routeros.host
        if not resolved_mac:
            snap = direct_adapter.poll_snapshot()
            for iface in snap.interfaces:
                if iface.bssid:
                    resolved_mac = iface.bssid
                    break
        collect_clients = direct_adapter.collect_clients
        collect_wireless = direct_adapter.collect_wireless_inform
        collect_lan_traffic = None

    if not resolved_mac:
        raise ValueError(
            f"AP {ap_config.id!r}: could not determine MAC address; set 'mac' explicitly in config.toml"
        )
    resolved_mac = normalize_mac(resolved_mac)
    resolved_ip = resolved_ip or "127.0.0.1"

    write_active = ap_config.mode in ("wireless_direct", "capsman_managed") and ap_config.write_enabled
    capabilities = build_mikrotik_capabilities(write_enabled=write_active)

    settings = AgentSettings(
        discovery_port=omada.discovery_port,
        manage_port=omada.manage_port,
        local_discovery_port=ap_config.local_discovery_port,
        discovery_interval=omada.discovery_interval,
        tcp_timeout=omada.tcp_timeout,
        inform_interval=omada.inform_interval,
        reconnect_delay=omada.reconnect_delay,
        managed_reconnect_attempts=omada.managed_reconnect_attempts,
        tls_verify=omada.tls_verify,
        tls_ca_file=omada.tls_ca_file,
        mac=resolved_mac,
        device_name=ap_config.name,
        model=ap_config.model,
        model_version=ap_config.model_version,
        hardware_version=ap_config.hardware_version,
        firmware_version=ap_config.firmware_version,
        customize_region=omada.customize_region,
        device_ip=resolved_ip,
        public_ip_lookup_url="",
        public_ip_lookup_timeout=2.0,
        lan_rate=ap_config.lan_rate,
        lan_duplex=ap_config.lan_duplex,
        lan_port=ap_config.lan_port,
        dhcp_lease_file=ap_state_dir / "unused-dhcp.leases",
        led_brightness_path="",
        led_on_value="1",
        led_off_value="0",
        led_trigger_path="",
        led_locate_trigger="timer",
        led_default_trigger="none",
        hostapd_ubus_iface="",
        portal_interface="",
        portal_redirect_port=2050,
        openwrt_bootstrap=False,
        openwrt_bootstrap_lan=False,
        openwrt_lan_interface="",
        openwrt_lan_bridge="",
        openwrt_lan_ipaddr="",
        openwrt_bootstrap_opennds=False,
        opennds_gateway_port=2050,
        opennds_gateway_name="",
        openwrt_enable_wan_management=False,
        openwrt_wan_zone="",
        wifi_country="CZ",
        opennds_interface="",
        portal_network="",
        openwrt_bootstrap_guest=False,
        openwrt_guest_ipaddr="",
        lab_ack_control_plane_config=True,
        ecsp_version="2.3.0",
        ecsp_ver_cap=2,
        controller_id=omada.controller_id,
        destination_controller_id=omada.site_id or omada.controller_id,
        site_id=omada.site_id,
        device_username=omada.device_username,
        device_password=omada.device_password,
        device_cipher_type=5,
        state_file=ap_state_dir / "managed-state.json",
        capability_environment=(),
        device_account_file=ap_state_dir / "device-account.json",
    )
    settings.validate()

    profile = MikroTikAccessPointProfile(
        settings,
        ip_address=resolved_ip,
        capabilities=capabilities,
        resource_client=resource_client,
    )

    if write_active and ap_config.mode == "wireless_direct" and ap_config.routeros is not None:
        config_applier: Any = ApplyDeviceConfiguration(
            capability_detector=lambda: capabilities,
            platform_ports=(
                MikroTikWirelessConfigPort(
                    RouterOSClient(ap_config.routeros),
                    wlan_2g=ap_config.wlan_2g,
                    wlan_5g=ap_config.wlan_5g,
                    bridge=ap_config.bridge,
                    managed_prefix=ap_config.managed_prefix,
                ),
            ),
            command_ports=(),
            allow_ack_only_config=True,
        )
    elif write_active and ap_config.mode == "capsman_managed" and proxy_config.capsman is not None:
        caps_write_conn = ap_config.capsman_write_routeros or proxy_config.capsman
        config_applier = ApplyDeviceConfiguration(
            capability_detector=lambda: capabilities,
            platform_ports=(
                MikroTikCapsmanConfigPort(
                    RouterOSClient(caps_write_conn),
                    bridge=ap_config.bridge,
                    managed_prefix=ap_config.managed_prefix,
                    lock_file=proxy_config.state_dir / "capsman-write.lock",
                ),
            ),
            command_ports=(),
            allow_ack_only_config=True,
        )
    else:
        config_applier = ReadOnlyConfigurationApplier()

    inform = InformAssembler(
        device_info=profile.device_info,
        lan=LanObservation(settings.lan_rate, settings.lan_duplex, settings.lan_port),
        clients=lambda: merge_associated_wireless_client_states(
            collect_clients(),
            dhcp_collector.collect(),
        ),
        client_projection=client_stats_payload,
        wireless_projection=collect_wireless,
        lan_traffic=collect_lan_traffic,
    )

    state_repository = JsonSessionStateRepository(
        settings.state_file,
        device_mac=settings.mac,
    )

    return MikroTikAgentRuntime(
        configuration=config_applier,
        inform=inform,
        state_repository=state_repository,
        settings=settings,
        device_profile=profile,
        capabilities=capabilities,
        notifications=OutboundNotifications(),
    )
