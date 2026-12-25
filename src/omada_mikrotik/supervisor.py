"""Multi-AP process supervisor: runs one isolated ECSP worker per MikroTik AP."""
from __future__ import annotations

import logging
from pathlib import Path
import signal
import subprocess
import sys
import time

from .config import AccessPointConfig, ProxyConfig
from .runtime import ensure_vendor_on_path, write_controller_option_138

log = logging.getLogger("omada_mikrotik.supervisor")


def resolve_ap_list(proxy_config: ProxyConfig) -> tuple[AccessPointConfig, ...]:
    """Return configured APs, optionally discovering CAPs from CAPsMAN if enabled."""
    if proxy_config.aps:
        return proxy_config.aps
    if not proxy_config.auto_discover_caps or proxy_config.capsman is None:
        return ()

    ensure_vendor_on_path()
    from .adapters.capsman import CapsmanTelemetryAdapter
    from .routeros.client import RouterOSClient

    adapter = CapsmanTelemetryAdapter(RouterOSClient(proxy_config.capsman))
    discovered: list[AccessPointConfig] = []
    for cap in adapter.list_remote_caps():
        safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in cap.identity.lower()).strip("-")
        discovered.append(
            AccessPointConfig(
                id=safe_id or cap.base_mac.replace(":", ""),
                name=cap.identity,
                mode="capsman_readonly",
                mac=cap.base_mac,
                device_ip=cap.ip,
                capsman_identity=cap.identity,
                capsman_base_mac=cap.base_mac,
            )
        )
    return tuple(discovered)


def build_worker_specs(
    config_path: Path,
    proxy_config: ProxyConfig,
    *,
    dump_tx: bool = False,
    debug: bool = False,
) -> list[tuple[str, str, list[str]]]:
    """Return list of (worker_key, human_description, command) for gateway + APs."""
    specs: list[tuple[str, str, list[str]]] = []
    if proxy_config.gateway is not None:
        gw = proxy_config.gateway
        cmd = [
            sys.executable,
            "-m",
            "omada_mikrotik.cli",
            "gateway",
            "--config",
            str(config_path),
        ]
        if dump_tx:
            cmd.append("--dump-tx")
        if debug:
            cmd.append("--debug")
        specs.append((f"gateway:{gw.id}", f"Gateway {gw.name} (readonly)", cmd))

    for ap in resolve_ap_list(proxy_config):
        cmd = [
            sys.executable,
            "-m",
            "omada_mikrotik.cli",
            "agent",
            "--config",
            str(config_path),
            "--ap",
            ap.id,
        ]
        if dump_tx:
            cmd.append("--dump-tx")
        if debug:
            cmd.append("--debug")
        specs.append((f"ap:{ap.id}", f"AP {ap.id} ({ap.name}, mode={ap.mode})", cmd))

    return specs


def run_supervisor(
    config_path: Path,
    proxy_config: ProxyConfig,
    *,
    dump_tx: bool = False,
    debug: bool = False,
) -> int:
    """Spawn and supervise isolated ECSP worker subprocesses for gateway + all APs."""
    specs = build_worker_specs(config_path, proxy_config, dump_tx=dump_tx, debug=debug)
    if not specs:
        log.error(
            "No APs or gateway configured. Define [[aps]], enable auto_discover_caps = true, or add [gateway]."
        )
        return 2

    write_controller_option_138(proxy_config.omada.host)

    stop_requested = False

    def _handle_signal(signum: int, _frame: object) -> None:
        nonlocal stop_requested
        log.info("Received signal %d; stopping all workers", signum)
        stop_requested = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    workers: dict[str, subprocess.Popen[bytes]] = {}

    def _spawn(label: str, cmd: list[str]) -> subprocess.Popen[bytes]:
        log.info("Starting worker for %s", label)
        return subprocess.Popen(cmd)

    try:
        for key, label, cmd in specs:
            workers[key] = _spawn(label, cmd)

        while not stop_requested:
            time.sleep(2.0)
            for key, label, cmd in specs:
                proc = workers[key]
                rc = proc.poll()
                if rc is not None and not stop_requested:
                    log.warning("Worker for %s exited with code %d; restarting in 3s", label, rc)
                    time.sleep(3.0)
                    if not stop_requested:
                        workers[key] = _spawn(label, cmd)
    finally:
        for key, proc in workers.items():
            if proc.poll() is None:
                log.info("Terminating worker %s (pid=%d)", key, proc.pid)
                proc.terminate()
        deadline = time.monotonic() + 5.0
        for proc in workers.values():
            remaining = max(0.1, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()
    return 0
