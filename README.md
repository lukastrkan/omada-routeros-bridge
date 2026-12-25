<img src="assets/icon.svg" width="64" height="64" alt="">

# omada-routeros-bridge

[![Tests](https://github.com/lukastrkan/omada-routeros-bridge/actions/workflows/tests.yml/badge.svg)](https://github.com/lukastrkan/omada-routeros-bridge/actions/workflows/tests.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)

Bridge **MikroTik RouterOS 7** routers and access points into **TP-Link Omada SDN Controller 6.3** as virtual ECSP v2 devices — with live telemetry, unified topology, and optional opt-in VLAN & SSID provisioning.

Built on top of the ECSP v2 protocol core from [`grad1e/open-omada-device-agent`](https://github.com/grad1e/open-omada-device-agent) (Apache 2.0, included as a git submodule in `vendor/open-omada-device-agent`), replacing OpenWrt adapters with zero-dependency **RouterOS 7 REST API** adapters.

> [!WARNING]
> Experimental, unofficial community software not affiliated with TP-Link or MikroTik. Always test against a non-production setup first and back up your router configuration before enabling any write modes.

## Features

### 1. Virtual Omada Access Points (`EAP225 v5.0`)
- **Read-only CAPsMAN telemetry (`mode = "capsman_readonly"`):**
  - Reads `/caps-man/remote-cap`, `/caps-man/radio`, `/caps-man/interface`, `/caps-man/registration-table`, `/ip/dhcp-server/lease`, and `/ip/arp` from your main MikroTik router.
  - Reports wireless clients, RSSI/SNR, Wi-Fi standard (`802.11n`/`802.11ac`), TX/RX rates, live `activity`, `lanTraffic`, 2.4/5 GHz radio settings, max PHY rates, SSIDs, and client IPs/hostnames.
  - Safely ACKs incoming `SET_REQUEST` messages without modifying RouterOS.
- **Opt-in CAPsMAN SSID + VLAN provisioning (`mode = "capsman_managed"`, `write_enabled = true`):**
  - Keeps your existing primary `master-configuration` (e.g., `cfg1`) untouched and reconciles additional / VLAN-tagged Omada SSIDs as `omada-*` objects in `/caps-man/datapath` (`vlan-mode=use-tag`), `/caps-man/security`, `/caps-man/configuration`, and `slave-configurations` in `/caps-man/provisioning`, automatically re-provisioning CAP radios.
- **Opt-in Direct Wireless management (`mode = "wireless_direct"`, `write_enabled = true`):**
  - Directly manages `/interface/wireless` and `/interface/wireless/security-profiles` on standalone RouterOS 7 APs (WPA2-PSK/Open, VLAN tagging, radio channel/width/TX power, `omada-*` virtual APs).

### 2. Virtual Omada Gateway (`ER7206 v2.0`, e.g. RB5009UG+S+)
- **Read-only by default:**
  - Reports CPU, RAM, temperature, uptime, WAN status & ISP Load throughput (`txRate`/`rxRate`), real WAN latency, Ethernet/SFP port link states and speeds (`/interface/ethernet/monitor`), port traffic stats, DHCP lease table + `/ip/pool` utilization, and directly attached wired clients with per-interval traffic deltas from `/ip/firewall/connection`.
  - Automatically detects Omada switch uplink ports via `/ip/neighbor` and excludes downstream clients so topology renders cleanly without duplicates.
  - Supports seamless ECSP v2 `REBUILD_REQUEST` session recovery across restarts and `uiConfigSync` / `SET_RESPONSE` acknowledgements.
- **Opt-in VLAN reconciler (`vlan_write_enabled = true`):**
  - Creates, updates, and deletes additional VLANs (`vlan > 1`) defined in Omada SDN using only objects prefixed with `omada-`: `/interface/vlan`, `/ip/address`, `/ip/pool`, `/ip/dhcp-server`, `/ip/dhcp-server/network`, `/interface/list/member` (`LAN`), and optional inter-VLAN isolation firewall rules.
  - **Hard safety guards:** never modifies VLAN 1 (Default LAN), WAN interfaces, bridge `vlan-filtering`, NAT, routing, or manually created rules.

### 3. RB5009 → Omada SDN Config Mirror (`sync-omada`)
- Idempotent read-only mirror command (`omada-mikrotik sync-omada`) that copies static DHCP reservations, Port Forwarding (`dstnat`) rules, and static routes from RouterOS into the Omada SDN UI via the Omada Web API.

## Quick Start (Linux / Proxmox LXC)

Works with **Python 3.11+ standard library only** (no external packages required to run, though `venv` install is also supported):

```bash
git clone --recursive https://github.com/lukastrkan/omada-routeros-bridge.git /opt/omada-routeros-bridge
cd /opt/omada-routeros-bridge

cp config.example.toml config.toml
chmod 600 config.toml
# Edit config.toml with your RouterOS and Omada Controller IP/credentials
```

### 1. Create RouterOS REST API User(s)

**Read-only user (sufficient for all telemetry + gateway monitoring):**
```routeros
/user/group/add name=omada-ro policy=read,api,rest-api
/user/add name=omada-ro group=omada-ro password="STRONG_RO_PASSWORD"
```

**Optional dedicated write user (only if enabling `vlan_write_enabled` or `capsman_managed`):**
```routeros
/user/group/add name=omada-rw policy=read,write,policy,test,sensitive,api,rest-api
/user/add name=omada-rw group=omada-rw address=<BRIDGE_HOST_IP>/32 password="STRONG_RW_PASSWORD"
```

> [!TIP]
> On RouterOS 7, `$` inside double quotes is treated as a variable in CLI — escape it as `\$` or avoid `$` in passwords. In `config.toml`, use TOML single-quoted literal strings `'...'` for passwords containing special characters.

### 2. Inspect Telemetry (Dry-Run Without Omada)

```bash
PYTHONPATH=src:vendor/open-omada-device-agent/src \
  python3 -m omada_mikrotik.cli inspect --config config.toml
```

### 3. Run the Supervisor (Gateway + All APs)

```bash
PYTHONPATH=src:vendor/open-omada-device-agent/src \
  python3 -u -m omada_mikrotik.cli run --config config.toml
```

Other CLI commands:
- Single AP debug run: `python3 -m omada_mikrotik.cli agent --config config.toml --ap <id> --dump-tx --debug`
- Standalone gateway: `python3 -m omada_mikrotik.cli gateway --config config.toml`
- Mirror RouterOS static DHCP / NAT / routes into Omada UI: `python3 -m omada_mikrotik.cli sync-omada --config config.toml --omada-creds state/omada-viewer.json`

### 4. Persistent Deployment (systemd / Docker)

- **systemd:** A unit template is provided in [deploy/systemd/omada-mikrotik.service](deploy/systemd/omada-mikrotik.service).
- **Docker:**
  ```bash
  cp config.example.toml config.toml
  docker compose up -d --build
  # Or include an isolated test Omada 6.3 controller:
  docker compose --profile test-controller up -d --build
  ```

## Development & Tests

```bash
PYTHONPATH=src:vendor/open-omada-device-agent/src \
  python3 -m unittest discover -s tests -v
```

## Acknowledgments

- [`grad1e/open-omada-device-agent`](https://github.com/grad1e/open-omada-device-agent) — Clean-room ECSP v2 protocol implementation (Apache 2.0).

## License

Licensed under the [Apache License 2.0](LICENSE).
