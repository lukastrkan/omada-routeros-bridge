# AGENTS.md

Pokyny a kontext pro AI agenty pracující v repozitáři `omada-mikrotik`.

## Co tento projekt dělá

`omada-mikrotik` propojuje síťové prvky **MikroTik (RouterOS 7)** do **TP-Link Omada Controlleru 6.3** jako virtuální ECSP v2 zařízení:

1. **Virtuální Omada AP (`device = "eap"`, `EAP225 v5.0`):**
   - Staví na ECSP v2 jádru ze submodulu `vendor/open-omada-device-agent` (`grad1e/open-omada-device-agent`, Apache 2.0) a nahrazuje jeho OpenWrt adaptéry za RouterOS 7 REST API adaptéry.
   - **Fáze 1 (`mode = "capsman_readonly"`):** read-only telemetrie přes legacy `/caps-man` na hlavním routeru (klienti, RSSI/SNR, TX/RX, `txT`/Activity, `txRate`/`rxRate`, `lanTraffic`, `wifiMode`/`pm`, `wSettings_*.txR`, rádia, SSID, DHCP/ARP overlay). Příchozí `SET_REQUEST` pouze potvrdí.
   - **Fáze 1b (`mode = "capsman_managed"`, `write_enabled = true`):** opt-in zápis dalších/VLAN SSID z Omady do `/caps-man/datapath`, `/caps-man/security`, `/caps-man/configuration` a `slave-configurations` v `/caps-man/provisioning` (s prefixem `omada-`; stávající `master-configuration` např. `cfg1` zůstává nedotčená).
   - **Fáze 2 (`mode = "wireless_direct"`, `write_enabled = true`):** opt-in přímý zápis konfigurace do `/interface/wireless` a `/interface/wireless/security-profiles` bez CAPsMANu (WPA2-PSK/Open, VLAN tagy, rádia, virtuální SSID `omada-*`).
2. **Virtuální Omada Gateway (`device = "gateway"`, `ER7206 v2.0` — `src/omada_mikrotik/gateway.py`):**
   - Ve výchozím stavu **read-only** ECSP v2 agent pro MikroTik router (RB5009UG+S+).
   - Hlásí CPU/RAM/teplotu/uptime, WAN `txRate`/`rxRate`, reálnou WAN latenci, stavy a reálné rychlosti portů (`/interface/ethernet/monitor`), provoz portů (`trafficStat`), DHCP lease tabulku + využití `/ip/pool` a přímo připojené drátové klienty s objemem dat a rychlostí z `/ip/firewall/connection` (s automatickým vyloučením uplink portů Omada switchů zjištěných přes `/ip/neighbor`).
   - Volitelně opt-in **VLAN reconciler (`vlan_write_enabled = true`, `src/omada_mikrotik/adapters/gateway_vlan.py`):** z Omada `SET_REQUEST` (`network.networks`) automaticky vytváří/upravuje/maže VLANy (`vlan > 1`) s prefixem `omada-` (`/interface/vlan`, `/ip/address`, `/ip/pool`, `/ip/dhcp-server`, `/interface/list/member` `LAN` a volitelné pravidlo izolace). Nikdy nemění VLAN 1, WAN ani ruční pravidla.
3. **RB5009 → Omada SDN Mirror Sync (`src/omada_mikrotik/omada_sync.py`, CLI `sync-omada`):**
   - Idempotentní zrcadlení statických DHCP rezervací, Port Forwarding (NAT) pravidel a statických rout z RB5009 do Omada SDN UI přes Web API.

## Struktura repozitáře

- `src/omada_mikrotik/config.py` — načítání TOML konfigurace (`ProxyConfig`, `OmadaControllerConfig`, `RouterOSConnectionConfig`, `AccessPointConfig`).
- `src/omada_mikrotik/routeros/client.py` — bez-závislostní RouterOS 7 REST klient (HTTP/HTTPS, Basic auth).
- `src/omada_mikrotik/routeros/parsers.py` — parsery uptime, signálu, PHY rychlostí, párů bajtů, DFS kanálů a MAC adres.
- `src/omada_mikrotik/adapters/capsman.py` — CAPsMAN read-only telemetrie, `ClientActivity` (`txT`), AP `txRate`/`rxRate`.
- `src/omada_mikrotik/adapters/wireless_telemetry.py` — přímá telemetrie z `/interface/wireless`.
- `src/omada_mikrotik/adapters/wireless_config.py` — `ReadOnlyConfigurationApplier`, `MikroTikCapsmanConfigPort` (Fáze 1b CAPsMAN SSID+VLAN) a `MikroTikWirelessConfigPort` (Fáze 2 direct wireless).
- `src/omada_mikrotik/adapters/gateway_vlan.py` — opt-in `MikroTikVlanReconciler` pro VLAN (`vlan > 1`) s prefixem `omada-`.
- `src/omada_mikrotik/omada_sync.py` — idempotentní RB5009 → Omada SDN mirror (`sync-omada`).
- `src/omada_mikrotik/adapters/device_profile.py` — profil AP, `/system/resource`, `dev_cap()`, `components_v2`.
- `src/omada_mikrotik/adapters/dhcp.py` — překlad MAC → IP/hostname z `/ip/dhcp-server/lease` a `/ip/arp`.
- `src/omada_mikrotik/runtime.py` — zapojení adaptérů do `open_omada_device_agent` (`InformAssembler`, unicast controller discovery, stdlib `dotenv` fallback).
- `src/omada_mikrotik/supervisor.py` & `src/omada_mikrotik/cli.py` — CLI (`inspect`, `agent`, `run`) a supervizor izolovaných podprocesů pro jednotlivá AP.
- `src/omada_mikrotik/gateway.py` — read-only OSG gateway agent pro RB5009.
- `vendor/open-omada-device-agent/` — git submodul (neupravovat přímo; rozšiřovat pouze v `src/omada_mikrotik/`).
- `tests/` — unit testy (`unittest`).
- `config.example.toml`, `Dockerfile`, `docker-compose.yml`, `deploy/systemd/omada-mikrotik.service` — nasazení.

## Příkazy pro vývoj a testování

Projekt funguje i v čistém Pythonu 3.11+ ze standardní knihovny (bez nutnosti instalovat `pip`/`dotenv`/`psutil`):

```bash
# Unit testy (vždy spustit po změnách)
PYTHONPATH=src:vendor/open-omada-device-agent/src python3 -m unittest discover -s tests -v

# Náhled telemetrie z MikroTiku bez připojení k Omadě
PYTHONPATH=src:vendor/open-omada-device-agent/src python3 -m omada_mikrotik.cli inspect --config config.toml

# Běh jednoho AP v debug režimu
PYTHONPATH=src:vendor/open-omada-device-agent/src python3 -u -m omada_mikrotik.cli agent --config config.toml --ap garaz --dump-tx --debug

# Běh všech nakonfigurovaných AP + volitelného gatewaye přes supervizor
PYTHONPATH=src:vendor/open-omada-device-agent/src python3 -u -m omada_mikrotik.cli run --config config.toml

# Samostatný běh read-only gateway agenta (RB5009)
PYTHONPATH=src:vendor/open-omada-device-agent/src python3 -u -m omada_mikrotik.cli gateway --config config.toml
```

## Ověřené technické detaily a pasti

### RouterOS 7 REST API
- Pro čtení vždy používat `POST /rest/<path>/print` (viz `RouterOSClient.get_list` / `get_object`), nikoliv `GET /rest/...`, protože RouterOS 7.25+ vrací `500 std failure: not allowed (9)` pro read-only uživatele bez oprávnění `sensitive`.
- Read-only skupina na MikroTiku potřebuje `policy=read,api,rest-api` (REST API vyžaduje i `api`).
- L2 CAPsMAN vrací v `remote-cap.address` MAC adresu místo IP — IP se dohledává přes DHCP/ARP overlay. SSID se u odkazovaných profilů dohledává v `/caps-man/configuration`.
- Kanály mohou obsahovat DFS příznaky (např. `5640/20-eeeC/ac/DP(27dBm)`).
- V `/ip/firewall/connection` jsou `orig-bytes`/`repl-bytes` celkové bajty (již zahrnují `*-fasttrack-bytes`, nesčítat dvakrát) a `orig-rate`/`repl-rate` jsou v **bit/s** (pro Omada B/s dělit 8).

### Omada Controller 6.3.0.112 ECSP v2
- **AP (`device="eap"`):**
  - Výchozí model `EAP225 v5.0` / `fw 5.3.2`, `ecsp_version="2.3.0"`, `verCap=2`, `device_cipher_type=5` (MD5), `lan_duplex=2` (FDX).
  - `ssidStats_*` vyžaduje `"id": -1`; `wSettings_*` vyžaduje `busyUti/txUti/rxUti/interUti: 0` a `txPower` se suffixem `"dBm"`.
  - `txT` (Activity) i `deviceInfo.txRate`/`rxRate` jsou v **B/s**.
- **Gateway (`device="gateway"`):**
  - Profil `ER7206 v2.0` / `fw 2.1.2`, `ecsp_version="2.2.0"`, `verCap=2`.
  - `DISCOVERY` a `PRE_CONNECT_INFO` používají klíč `"controller"` (ne `"controllerSetting"`).
  - `DEVICE_NEGOTIATION` vyžaduje `devCap.portInfos` (bez nevalidních `speedDuplexList` kódů) a v `deviceInfo` pole `lanMac`, `wanDefaultMacs` a `extraWanDefaultMacs`.
  - Hlavní MAC gatewaye musí odpovídat LLDP chassis MAC routeru viděné Omada switchem, aby se správně zařadil jako kořen v Topologii.
  - V `portInfo.portInfos` musí mít KAŽDÝ port (i LAN) non-null integer `internetState` a `latency` (jinak `OsgPortInformDecoder` hází NPE a shodí heartbeat), `speed` je enum (`0=Down, 1=10M, 2=100M, 3=1G, 4=2.5G, 5=10G`), `ip`/`netmask` jsou stringy (ale `publicWanIp` je `Integer` — neposílat string!), a WAN brána/DNS patří do vnořeného `ip4: {gw, priDns, sndDns}`.
  - V `trafficStat.trafficStats` jsou `txR`/`rxR` v **kB/s** (`bytes/s / 1000`, Omada UI je násobí `8000` na `bps`).
  - V `client.clients` (`OsgClientStats`) Omada sčítá `tx` (client Upload) a `rx` (client Download) z každého informu do `trafficUp`/`trafficDown` — posílat vždy jen **deltu** od posledního pollu (ne kumulativní total!).
  - Klienty za uplink portem Omada switche (detekováno přes `/ip/neighbor`) z `client.clients` vylučovat, jinak se v Topologii duplikují pod routerem.

## Bezpečnost a konvence

- **Tajné údaje:** Nikdy necommitovat ani nevypisovat `config.toml`, `state/`, hesla ani tokeny (jsou v `.gitignore`).
- **Read-only záruka:** `gateway.py` i `capsman_readonly` nesmí provádět žádné zápisové příkazy do RouterOS; příchozí `SET_REQUEST` z Omady pouze bezpečně potvrzují.
- **Clean-room:** Do repozitáře nikdy neukládat vendor JARy ani dekompilovaný kód Omady.
- **Submodul:** Neupravovat `vendor/open-omada-device-agent/`; případné úpravy či wrappery řešit v `src/omada_mikrotik/`.
- **Testy:** Při přidávání logiky (např. integrace `[gateway]` do `config.py`/`supervisor.py`, nové parsery) vždy přidat unit testy do `tests/` a ověřit, že celá sada projde.
