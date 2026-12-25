"""TOML configuration loader for omada-mikrotik."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import tomllib
from typing import Any


@dataclass(frozen=True)
class RouterOSConnectionConfig:
    host: str
    username: str
    password: str = field(repr=False)
    scheme: str = "http"
    port: int | None = None
    tls_verify: bool = False
    timeout: float = 5.0

    @property
    def base_url(self) -> str:
        default_port = 443 if self.scheme == "https" else 80
        port = self.port or default_port
        if (self.scheme == "http" and port == 80) or (self.scheme == "https" and port == 443):
            return f"{self.scheme}://{self.host}/rest"
        return f"{self.scheme}://{self.host}:{port}/rest"


@dataclass(frozen=True)
class OmadaControllerConfig:
    host: str = ""
    discovery_port: int = 29810
    manage_port: int = 29814
    discovery_interval: float = 5.0
    tcp_timeout: float = 10.0
    inform_interval: float | None = 30.0
    reconnect_delay: float = 5.0
    managed_reconnect_attempts: int = 3
    tls_verify: bool = False
    tls_ca_file: Path | None = None
    controller_id: str = ""
    site_id: str = ""
    device_username: str = "admin"
    device_password: str = field(default="admin", repr=False)
    customize_region: int = 203  # Czech Republic (ISO 3166-1 numeric); 840 = US


@dataclass(frozen=True)
class AccessPointConfig:
    """One virtual Omada EAP mapped to a MikroTik AP."""

    id: str
    name: str
    mode: str = "capsman_readonly"  # "capsman_readonly" | "capsman_managed" | "wireless_direct"
    # Virtual Omada identity (if mac is empty in capsman mode, derived from remote-cap base-mac)
    mac: str = ""
    device_ip: str = ""
    bind_ip: str = ""
    local_discovery_port: int = 0
    model: str = "EAP225"
    model_version: str = "5.0"
    hardware_version: str = "5.0"
    firmware_version: str = "5.3.2"
    lan_rate: float = 1000.0
    lan_duplex: int = 2
    lan_port: str = "eth0"
    # CAPsMAN selector (matches /caps-man/remote-cap identity or base-mac)
    capsman_identity: str = ""
    capsman_base_mac: str = ""
    # Direct AP RouterOS connection (used in wireless_direct mode)
    routeros: RouterOSConnectionConfig | None = None
    wlan_2g: str = "wlan1"
    wlan_5g: str = "wlan2"
    bridge: str = "bridge"
    write_enabled: bool = False
    managed_prefix: str = "omada-"
    # Optional dedicated RouterOS write credentials for capsman_managed mode
    capsman_write_routeros: RouterOSConnectionConfig | None = None


@dataclass(frozen=True)
class GatewayPortConfig:
    """Mapping of one logical Omada gateway port to a RouterOS interface."""

    port: int
    name: str
    ros_if: str
    type: int  # 0=WAN, 1=LAN, 2=WAN/LAN
    mode: int  # 0=WAN, 1=LAN
    physical_type: int = 0  # 0=RJ45, 1=SFP
    max_bandwidth: int = 1000


DEFAULT_GATEWAY_PORTS: tuple[GatewayPortConfig, ...] = (
    GatewayPortConfig(port=1, name="SFP WAN", ros_if="sfp-sfpplus1", type=2, mode=1, physical_type=1),
    GatewayPortConfig(port=2, name="WAN", ros_if="ether8", type=0, mode=0, physical_type=0),
    GatewayPortConfig(port=3, name="WAN/LAN1", ros_if="ether7", type=2, mode=0, physical_type=0),
    GatewayPortConfig(port=4, name="WAN/LAN2", ros_if="ether1", type=2, mode=1, physical_type=0),
    GatewayPortConfig(port=5, name="WAN/LAN3", ros_if="ether6", type=2, mode=1, physical_type=0),
    GatewayPortConfig(port=6, name="LAN", ros_if="bridge", type=1, mode=1, physical_type=0),
)


@dataclass(frozen=True)
class GatewayConfig:
    """Virtual Omada gateway mapped to a MikroTik router (read-only by default; opt-in VLAN write)."""

    id: str = "gateway"
    name: str = "RB5009UG"
    mac: str = ""
    lan_mac: str = ""
    device_ip: str = ""
    model: str = "ER7206"
    model_version: str = "2.0"
    hardware_version: str = "2.0"
    firmware_version: str = "2.1.2"
    ecsp_version: str = "2.2.0"
    ecsp_ver_cap: int = 2
    inform_interval: float = 12.0
    exclude_omada_switch_ports: bool = True
    exclude_ports: tuple[str, ...] = ()
    routeros: RouterOSConnectionConfig | None = None
    ports: tuple[GatewayPortConfig, ...] = DEFAULT_GATEWAY_PORTS
    # Opt-in automatic VLAN (>1) reconciliation onto RouterOS from Omada SET_REQUEST
    vlan_write_enabled: bool = False
    vlan_bridge: str = "bridge"
    vlan_lan_interface_list: str = "LAN"
    vlan_managed_prefix: str = "omada-"
    write_routeros: RouterOSConnectionConfig | None = None


@dataclass(frozen=True)
class ProxyConfig:
    omada: OmadaControllerConfig
    state_dir: Path
    # Primary router (e.g. RB5009) used for CAPsMAN telemetry and DHCP/ARP enrichment
    capsman: RouterOSConnectionConfig | None = None
    dhcp_router: RouterOSConnectionConfig | None = None
    # Optional read-only virtual Omada gateway (e.g. RB5009UG+S+)
    gateway: GatewayConfig | None = None
    # If True and aps is empty (or in addition to explicit aps), auto-discover CAPs from RB5009
    auto_discover_caps: bool = False
    aps: tuple[AccessPointConfig, ...] = ()

    def ap_by_id(self, ap_id: str) -> AccessPointConfig:
        for ap in self.aps:
            if ap.id == ap_id:
                return ap
        available = ", ".join(ap.id for ap in self.aps) or "<none>"
        raise KeyError(f"Unknown AP id {ap_id!r}; configured APs: {available}")


def _parse_routeros(raw: dict[str, Any] | None, *, fallback_user: str = "", fallback_pass: str = "") -> RouterOSConnectionConfig | None:
    if not raw:
        return None
    host = str(raw.get("host", "")).strip()
    if not host:
        raise ValueError("RouterOS config requires 'host'")
    username = str(raw.get("username", fallback_user)).strip()
    password = str(raw.get("password", fallback_pass))
    if not username:
        raise ValueError(f"RouterOS config for {host} requires 'username'")
    scheme = str(raw.get("scheme", "http")).strip().lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"RouterOS scheme must be 'http' or 'https', got {scheme!r}")
    port = int(raw["port"]) if raw.get("port") not in (None, "") else None
    return RouterOSConnectionConfig(
        host=host,
        username=username,
        password=password,
        scheme=scheme,
        port=port,
        tls_verify=bool(raw.get("tls_verify", scheme == "https")),
        timeout=float(raw.get("timeout", 5.0)),
    )


def load_config(path: str | Path) -> ProxyConfig:
    config_path = Path(path).expanduser().resolve()
    data = tomllib.loads(config_path.read_text(encoding="utf-8"))

    raw_omada = data.get("omada", {})
    tls_ca_raw = raw_omada.get("tls_ca_file")
    omada = OmadaControllerConfig(
        host=str(raw_omada.get("host", "")).strip(),
        discovery_port=int(raw_omada.get("discovery_port", 29810)),
        manage_port=int(raw_omada.get("manage_port", 29814)),
        discovery_interval=float(raw_omada.get("discovery_interval", 5.0)),
        tcp_timeout=float(raw_omada.get("tcp_timeout", 10.0)),
        inform_interval=(
            float(raw_omada["inform_interval"])
            if raw_omada.get("inform_interval") not in (None, "")
            else 30.0
        ),
        reconnect_delay=float(raw_omada.get("reconnect_delay", 5.0)),
        managed_reconnect_attempts=int(raw_omada.get("managed_reconnect_attempts", 3)),
        tls_verify=bool(raw_omada.get("tls_verify", False)),
        tls_ca_file=Path(tls_ca_raw).expanduser() if tls_ca_raw else None,
        controller_id=str(raw_omada.get("controller_id", "")).strip(),
        site_id=str(raw_omada.get("site_id", "")).strip(),
        device_username=str(raw_omada.get("device_username", "admin")),
        device_password=str(raw_omada.get("device_password", "admin")),
        customize_region=int(raw_omada.get("customize_region", 203)),
    )

    state_dir_raw = data.get("state_dir", "./state")
    state_dir = Path(state_dir_raw).expanduser()
    if not state_dir.is_absolute():
        state_dir = (config_path.parent / state_dir).resolve()

    capsman = _parse_routeros(data.get("capsman"))
    dhcp_router = _parse_routeros(data.get("dhcp_router")) or capsman

    fallback_user = capsman.username if capsman else ""
    fallback_pass = capsman.password if capsman else ""

    gateway: GatewayConfig | None = None
    raw_gateway = data.get("gateway")
    if isinstance(raw_gateway, dict) and bool(raw_gateway.get("enabled", True)):
        gw_routeros = (
            _parse_routeros(
                raw_gateway.get("routeros"),
                fallback_user=fallback_user,
                fallback_pass=fallback_pass,
            )
            or capsman
            or dhcp_router
        )
        if gw_routeros is None:
            raise ValueError("[gateway] requires [gateway.routeros], [capsman], or [dhcp_router]")
        raw_ports = raw_gateway.get("ports")
        if raw_ports:
            ports = tuple(
                GatewayPortConfig(
                    port=int(p["port"]),
                    name=str(p["name"]).strip(),
                    ros_if=str(p["ros_if"]).strip(),
                    type=int(p.get("type", 2)),
                    mode=int(p.get("mode", 1)),
                    physical_type=int(p.get("physical_type", p.get("physicalType", 0))),
                    max_bandwidth=int(p.get("max_bandwidth", p.get("maxBandwidth", 1000))),
                )
                for p in raw_ports
            )
        else:
            ports = DEFAULT_GATEWAY_PORTS
        raw_exclude = raw_gateway.get("exclude_ports", [])
        exclude_ports = tuple(str(x).strip() for x in raw_exclude if str(x).strip())
        gw_write_routeros = _parse_routeros(
            raw_gateway.get("write_routeros"),
            fallback_user=gw_routeros.username,
            fallback_pass=gw_routeros.password,
        )
        gateway = GatewayConfig(
            id=str(raw_gateway.get("id", "gateway")).strip() or "gateway",
            name=str(raw_gateway.get("name", "RB5009UG")).strip(),
            mac=str(raw_gateway.get("mac", "")).strip(),
            lan_mac=str(raw_gateway.get("lan_mac", "")).strip(),
            device_ip=str(raw_gateway.get("device_ip", "")).strip() or gw_routeros.host,
            model=str(raw_gateway.get("model", "ER7206")).strip(),
            model_version=str(raw_gateway.get("model_version", "2.0")).strip(),
            hardware_version=str(raw_gateway.get("hardware_version", raw_gateway.get("model_version", "2.0"))).strip(),
            firmware_version=str(raw_gateway.get("firmware_version", "2.1.2")).strip(),
            ecsp_version=str(raw_gateway.get("ecsp_version", "2.2.0")).strip(),
            ecsp_ver_cap=int(raw_gateway.get("ecsp_ver_cap", 2)),
            inform_interval=float(raw_gateway.get("inform_interval", 12.0)),
            exclude_omada_switch_ports=bool(raw_gateway.get("exclude_omada_switch_ports", True)),
            exclude_ports=exclude_ports,
            routeros=gw_routeros,
            ports=ports,
            vlan_write_enabled=bool(raw_gateway.get("vlan_write_enabled", False)),
            vlan_bridge=str(raw_gateway.get("vlan_bridge", "bridge")).strip() or "bridge",
            vlan_lan_interface_list=str(raw_gateway.get("vlan_lan_interface_list", "LAN")).strip() or "LAN",
            vlan_managed_prefix=str(raw_gateway.get("vlan_managed_prefix", "omada-")).strip() or "omada-",
            write_routeros=gw_write_routeros,
        )

    aps: list[AccessPointConfig] = []
    seen_ids: set[str] = set()
    for index, raw_ap in enumerate(data.get("aps", []), start=1):
        ap_id = str(raw_ap.get("id") or f"ap-{index}").strip()
        if ap_id in seen_ids:
            raise ValueError(f"Duplicate AP id: {ap_id!r}")
        seen_ids.add(ap_id)
        mode = str(raw_ap.get("mode", "capsman_readonly")).strip()
        if mode not in {"capsman_readonly", "capsman_managed", "wireless_direct"}:
            raise ValueError(
                f"AP {ap_id!r}: mode must be 'capsman_readonly', 'capsman_managed', or 'wireless_direct', got {mode!r}"
            )
        ap_routeros = _parse_routeros(
            raw_ap.get("routeros"),
            fallback_user=fallback_user,
            fallback_pass=fallback_pass,
        )
        capsman_write_routeros = _parse_routeros(
            raw_ap.get("capsman_write_routeros"),
            fallback_user=fallback_user,
            fallback_pass=fallback_pass,
        )
        if mode == "wireless_direct" and ap_routeros is None:
            raise ValueError(f"AP {ap_id!r} in wireless_direct mode requires [aps.routeros]")
        if mode in {"capsman_readonly", "capsman_managed"} and capsman is None:
            raise ValueError(f"AP {ap_id!r} in {mode} mode requires [capsman]")
        aps.append(
            AccessPointConfig(
                id=ap_id,
                name=str(raw_ap.get("name") or ap_id).strip(),
                mode=mode,
                mac=str(raw_ap.get("mac", "")).strip(),
                device_ip=str(raw_ap.get("device_ip", "")).strip(),
                bind_ip=str(raw_ap.get("bind_ip", "")).strip(),
                local_discovery_port=int(raw_ap.get("local_discovery_port", 0)),
                model=str(raw_ap.get("model", "EAP225")).strip(),
                model_version=str(raw_ap.get("model_version", "5.0")).strip(),
                hardware_version=str(raw_ap.get("hardware_version", "5.0")).strip(),
                firmware_version=str(raw_ap.get("firmware_version", "5.3.2")).strip(),
                lan_rate=float(raw_ap.get("lan_rate", 1000.0)),
                lan_duplex=int(raw_ap.get("lan_duplex", 2)),
                lan_port=str(raw_ap.get("lan_port", "eth0")).strip(),
                capsman_identity=str(raw_ap.get("capsman_identity", "")).strip(),
                capsman_base_mac=str(raw_ap.get("capsman_base_mac", "")).strip(),
                routeros=ap_routeros,
                wlan_2g=str(raw_ap.get("wlan_2g", "wlan1")).strip(),
                wlan_5g=str(raw_ap.get("wlan_5g", "wlan2")).strip(),
                bridge=str(raw_ap.get("bridge", "bridge")).strip(),
                write_enabled=bool(raw_ap.get("write_enabled", False)),
                managed_prefix=str(raw_ap.get("managed_prefix", "omada-")).strip() or "omada-",
                capsman_write_routeros=capsman_write_routeros,
            )
        )

    return ProxyConfig(
        omada=omada,
        state_dir=state_dir,
        capsman=capsman,
        dhcp_router=dhcp_router,
        gateway=gateway,
        auto_discover_caps=bool(data.get("auto_discover_caps", False)),
        aps=tuple(aps),
    )
