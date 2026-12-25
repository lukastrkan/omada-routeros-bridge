"""CLI entry point for omada-mikrotik."""
from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import sys

from . import __version__
from .config import load_config
from .gateway import build_gateway_inform_preview, run_gateway_agent
from .omada_sync import OmadaApiCredentials, OmadaWebApiClient, sync_rb5009_to_omada
from .routeros.client import RouterOSClient
from .runtime import (
    build_mikrotik_runtime,
    ensure_vendor_on_path,
    install_bind_ip_hook,
    write_controller_option_138,
)
from .supervisor import resolve_ap_list, run_supervisor


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="omada-mikrotik",
        description="Omada Controller 6.3 ECSP proxy for MikroTik access points and gateway",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    inspect_p = subparsers.add_parser(
        "inspect",
        help="Connect to MikroTik REST API and print discovered APs, gateway, clients, and INFORM preview",
    )
    inspect_p.add_argument("--config", "-c", required=True, help="Path to config.toml")
    inspect_p.add_argument("--ap", help="Optional single AP id to inspect")
    inspect_p.add_argument("--gateway", action="store_true", help="Inspect only the configured gateway")
    inspect_p.add_argument("--debug", action="store_true")

    agent_p = subparsers.add_parser(
        "agent",
        help="Run a single virtual Omada EAP agent worker for one configured AP",
    )
    agent_p.add_argument("--config", "-c", required=True, help="Path to config.toml")
    agent_p.add_argument("--ap", required=True, help="AP id from config.toml")
    agent_p.add_argument("--once", action="store_true", help="Send one discovery and exit")
    agent_p.add_argument("--dump-tx", action="store_true", help="Log outgoing/incoming ECSP JSON")
    agent_p.add_argument("--no-adopt", action="store_true", help="Stop at PRE_ADOPT_REQUEST")
    agent_p.add_argument("--clear-state", action="store_true", help="Clear saved managed state")
    agent_p.add_argument("--debug", action="store_true")

    gateway_p = subparsers.add_parser(
        "gateway",
        help="Run the read-only virtual Omada gateway agent for the configured MikroTik router",
    )
    gateway_p.add_argument("--config", "-c", required=True, help="Path to config.toml")
    gateway_p.add_argument("--once", action="store_true", help="Send one discovery and exit")
    gateway_p.add_argument("--dump-tx", action="store_true", help="Log outgoing/incoming ECSP JSON")
    gateway_p.add_argument("--clear-state", action="store_true", help="Clear saved managed state")
    gateway_p.add_argument("--debug", action="store_true")

    run_p = subparsers.add_parser(
        "run",
        help="Supervise virtual EAP agent workers and optional gateway from config.toml",
    )
    run_p.add_argument("--config", "-c", required=True, help="Path to config.toml")
    run_p.add_argument("--dump-tx", action="store_true")
    run_p.add_argument("--debug", action="store_true")

    sync_p = subparsers.add_parser(
        "sync-omada",
        help="Mirror RB5009 static DHCP reservations, port forwardings, and static routes into Omada SDN UI",
    )
    sync_p.add_argument("--config", "-c", required=True, help="Path to config.toml")
    sync_p.add_argument(
        "--creds",
        default="state/omada-viewer.json",
        help="Path to JSON file with Omada Web API credentials",
    )
    sync_p.add_argument("--dry-run", action="store_true", help="Preview counts without modifying Omada")
    sync_p.add_argument("--debug", action="store_true")

    return parser


def _cmd_inspect(config_path: Path, ap_filter: str | None, *, gateway_only: bool = False) -> int:
    ensure_vendor_on_path()
    proxy_config = load_config(config_path)

    if proxy_config.gateway is not None and not ap_filter:
        gw = proxy_config.gateway
        print(f"=== Gateway {gw.id} ({gw.name}, model={gw.model} v{gw.model_version}, readonly=True) ===")
        print(json.dumps(build_gateway_inform_preview(proxy_config), indent=2, ensure_ascii=False))
        if gateway_only:
            return 0
    elif gateway_only:
        print("No enabled [gateway] section in config.toml", file=sys.stderr)
        return 2

    if proxy_config.capsman is not None:
        from .adapters.capsman import CapsmanTelemetryAdapter
        from .routeros.client import RouterOSClient

        caps = CapsmanTelemetryAdapter(RouterOSClient(proxy_config.capsman)).list_remote_caps()
        print(f"=== CAPsMAN Remote CAPs on {proxy_config.capsman.host} ({len(caps)}) ===")
        for cap in caps:
            print(
                f"  - identity={cap.identity!r} base_mac={cap.base_mac} ip={cap.ip} "
                f"board={cap.board} version={cap.version} state={cap.state}"
            )

    aps = resolve_ap_list(proxy_config)
    if ap_filter:
        aps = tuple(ap for ap in aps if ap.id == ap_filter)
        if not aps:
            print(f"No AP matched id {ap_filter!r}", file=sys.stderr)
            return 2

    for ap in aps:
        print(f"\n=== AP {ap.id} ({ap.name}, mode={ap.mode}, write={ap.write_enabled}) ===")
        runtime = build_mikrotik_runtime(proxy_config, ap)
        inform_body = runtime.inform.build(need_reply=False, uptime=60)
        print(json.dumps(inform_body, indent=2, ensure_ascii=False))
    return 0


def _cmd_agent(args: argparse.Namespace) -> int:
    ensure_vendor_on_path()
    proxy_config = load_config(args.config)
    aps = resolve_ap_list(proxy_config)
    ap_config = next((ap for ap in aps if ap.id == args.ap), None)
    if ap_config is None:
        available = ", ".join(ap.id for ap in aps) or "<none>"
        raise KeyError(f"Unknown AP id {args.ap!r}; available APs: {available}")

    write_controller_option_138(proxy_config.omada.host)
    if ap_config.bind_ip:
        install_bind_ip_hook(ap_config.bind_ip)

    runtime = build_mikrotik_runtime(proxy_config, ap_config)
    os.environ.setdefault("OMADA_DEVICE_MAC", runtime.settings.mac)
    if args.clear_state:
        runtime.state_repository.clear()

    from open_omada_device_agent import discovery

    try:
        discovery.run(
            services=runtime,
            once=args.once,
            dump_tx=args.dump_tx,
            no_adopt=args.no_adopt,
            force_discovery=args.clear_state,
        )
    except KeyboardInterrupt:
        return 0
    return 0


def _cmd_gateway(args: argparse.Namespace) -> int:
    proxy_config = load_config(args.config)
    return run_gateway_agent(
        proxy_config,
        once=args.once,
        dump_tx=args.dump_tx,
        clear_state=args.clear_state,
    )


def _cmd_sync_omada(args: argparse.Namespace) -> int:
    proxy_config = load_config(args.config)
    ros_conn = (
        (proxy_config.gateway.routeros if proxy_config.gateway else None)
        or proxy_config.capsman
        or proxy_config.dhcp_router
    )
    if ros_conn is None:
        raise RuntimeError("config.toml must define [gateway.routeros] or [capsman]")
    creds = OmadaApiCredentials.from_json_file(args.creds)
    summary = sync_rb5009_to_omada(
        RouterOSClient(ros_conn),
        OmadaWebApiClient(creds),
        dry_run=args.dry_run,
    )
    prefix = "[DRY-RUN] " if args.dry_run else ""
    print(
        f"{prefix}DHCP reservations: added={summary.dhcp_added} skipped={summary.dhcp_skipped} failed={summary.dhcp_failed}\n"
        f"{prefix}Port forwardings:  added={summary.nat_added} skipped={summary.nat_skipped} failed={summary.nat_failed}\n"
        f"{prefix}Static routes:     added={summary.routes_added} skipped={summary.routes_skipped} failed={summary.routes_failed}"
    )
    return 0


def main() -> None:
    args = build_parser().parse_args()
    logging.basicConfig(
        level=logging.DEBUG if getattr(args, "debug", False) else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    config_path = Path(args.config).expanduser().resolve()
    if args.command == "inspect":
        raise SystemExit(_cmd_inspect(config_path, args.ap, gateway_only=args.gateway))
    if args.command == "agent":
        raise SystemExit(_cmd_agent(args))
    if args.command == "gateway":
        raise SystemExit(_cmd_gateway(args))
    if args.command == "sync-omada":
        raise SystemExit(_cmd_sync_omada(args))
    if args.command == "run":
        proxy_config = load_config(config_path)
        raise SystemExit(
            run_supervisor(
                config_path,
                proxy_config,
                dump_tx=args.dump_tx,
                debug=args.debug,
            )
        )


if __name__ == "__main__":
    main()
