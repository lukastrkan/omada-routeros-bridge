"""Configuration appliers: Phase 1 read-only ACK and Phase 2 direct `/interface/wireless` writer."""
from __future__ import annotations

from dataclasses import dataclass
import fcntl
import logging
from pathlib import Path
import re
from typing import Any

from open_omada_device_agent.application.commands import ApplyDeviceConfigurationCommand
from open_omada_device_agent.application.configuration import ApplyConfigurationResult
from open_omada_device_agent.application.contracts import PlatformCapabilities
from open_omada_device_agent.contexts.wireless.domain import (
    RadioBand,
    RadioConfig,
    WirelessNetwork,
)

from ..routeros.client import RouterOSClient, RouterOSError

log = logging.getLogger("omada_mikrotik.wireless_config")

# Omada security_mode constants observed in Open Omada Device Agent:
# 0 = None/Open, 3 = WPA-Personal (PSK), 2 = WPA-Enterprise
_SECURITY_OPEN = 0
_SECURITY_PSK = 3

# Omada psk_version: 2 = WPA2-PSK, 3 = WPA2/WPA3, 4 = WPA3-only
_PSK_WPA3_ONLY = 4


@dataclass(frozen=True)
class MikroTikReconciliationResult:
    applied: bool
    changed: bool = False
    error: str = ""


class ReadOnlyConfigurationApplier:
    """Phase 1 ConfigurationApplier: logs controller SET_REQUESTs and ACKs without touching MikroTik."""

    def tick(self) -> None:
        return None

    def execute(self, update: ApplyDeviceConfigurationCommand) -> ApplyConfigurationResult:
        radios = [f"{r.band.value}(en={r.enabled},ch={r.channel},bw={r.channel_width},tx={r.tx_power})" for r in update.radios]
        wlans = [f"{w.band.value}:{w.name}(vlan={w.vlan.vlan_id})" for w in update.wlans]
        log.info(
            "Read-only mode: acknowledging Omada SET seq=%s cfgVer=%s inc=%s radios=[%s] wlans=[%s] (no RouterOS writes)",
            update.sequence_id,
            update.config_version,
            update.config_version_inc,
            ", ".join(radios),
            ", ".join(wlans),
        )
        return ApplyConfigurationResult(applied=True, changed=False)


def _channel_to_frequency(band: RadioBand, channel: int) -> int | None:
    if band is RadioBand.TWO_G:
        if channel == 14:
            return 2484
        if 1 <= channel <= 13:
            return 2407 + channel * 5
    elif band is RadioBand.FIVE_G:
        if 36 <= channel <= 177:
            return 5000 + channel * 5
    return None


def _channel_width_to_routeros(band: RadioBand, width_code: int | None) -> str | None:
    """Map Omada 6.3 channelWidth enum code to RouterOS legacy wireless channel-width."""
    if width_code is None:
        return None
    # Observed on Omada 6.3: 2=20MHz, 3=40MHz, 4=20/40 Auto, 5=80MHz, 6=20/40/80 Auto, 7=160MHz.
    if width_code in (2, 20):
        return "20mhz"
    if width_code in (3, 4, 40):
        return "20/40mhz-Ce"
    if width_code in (5, 6, 7, 80, 160):
        return "20/40/80mhz-Ceee" if band is RadioBand.FIVE_G else "20/40mhz-Ce"
    return None


class MikroTikWirelessConfigPort:
    """Phase 2 ConfigurationPort: reconciles Omada radios & SSIDs onto `/interface/wireless` directly."""

    def __init__(
        self,
        client: RouterOSClient,
        *,
        wlan_2g: str = "wlan1",
        wlan_5g: str = "wlan2",
        bridge: str = "bridge",
        managed_prefix: str = "omada-",
    ) -> None:
        self._client = client
        self._master_by_band: dict[RadioBand, str] = {
            RadioBand.TWO_G: wlan_2g,
            RadioBand.FIVE_G: wlan_5g,
        }
        self._bridge = bridge
        self._prefix = managed_prefix

    def preflight(
        self,
        update: ApplyDeviceConfigurationCommand,
        capabilities: PlatformCapabilities,
    ) -> str | None:
        if not capabilities.supports_wlan_config:
            return "MikroTik write mode is disabled"
        for wlan in update.wlans:
            if wlan.portal.enabled:
                return f"SSID {wlan.name!r}: captive portal is not supported on MikroTik wireless"
            if wlan.security.security_mode not in (None, _SECURITY_OPEN, _SECURITY_PSK):
                return f"SSID {wlan.name!r}: only Open and WPA2-PSK are supported on legacy MikroTik wireless"
            if wlan.security.psk_version == _PSK_WPA3_ONLY:
                return f"SSID {wlan.name!r}: WPA3-only is not supported by RouterOS legacy wireless package"
        return None

    def reconcile(
        self,
        update: ApplyDeviceConfigurationCommand,
        capabilities: PlatformCapabilities,
    ) -> MikroTikReconciliationResult:
        if not capabilities.supports_wlan_config:
            return MikroTikReconciliationResult(applied=False, error="MikroTik write mode is disabled")

        changed = False
        try:
            wireless_ifaces = self._client.get_list("/interface/wireless")
            sec_profiles = self._client.get_list("/interface/wireless/security-profiles")
            bridge_ports = self._client.get_list("/interface/bridge/port") if self._bridge else []

            iface_by_name = {str(item.get("name") or ""): item for item in wireless_ifaces}
            profile_by_name = {str(item.get("name") or ""): item for item in sec_profiles}
            bridge_ifaces = {
                str(port.get("interface") or "")
                for port in bridge_ports
                if str(port.get("bridge") or "") == self._bridge
            }

            for radio in update.radios:
                changed = self._reconcile_radio(radio, iface_by_name) or changed

            if update.wlans or update.wlan_bands or update.wlans_off:
                changed = (
                    self._reconcile_wlans(
                        update,
                        iface_by_name=iface_by_name,
                        profile_by_name=profile_by_name,
                        bridge_ifaces=bridge_ifaces,
                    )
                    or changed
                )
        except RouterOSError as exc:
            log.error("MikroTik wireless reconciliation failed: %s", exc)
            return MikroTikReconciliationResult(applied=False, changed=changed, error=str(exc))

        return MikroTikReconciliationResult(applied=True, changed=changed)

    def _reconcile_radio(
        self,
        radio: RadioConfig,
        iface_by_name: dict[str, dict[str, Any]],
    ) -> bool:
        master_name = self._master_by_band.get(radio.band)
        if not master_name:
            return False
        existing = iface_by_name.get(master_name)
        if not existing or not existing.get(".id"):
            log.warning("Master wireless interface %s not found on %s", master_name, self._client.host)
            return False

        patch: dict[str, Any] = {}
        if radio.enabled is not None:
            patch["disabled"] = "no" if radio.enabled else "yes"
        if radio.channel is not None:
            if radio.channel == 0:
                patch["frequency"] = "auto"
            else:
                freq = _channel_to_frequency(radio.band, radio.channel)
                if freq is not None:
                    patch["frequency"] = str(freq)
        width_str = _channel_width_to_routeros(radio.band, radio.channel_width)
        if width_str is not None:
            patch["channel-width"] = width_str
        if radio.tx_power is not None:
            if radio.tx_power <= 0:
                patch["tx-power-mode"] = "default"
            else:
                patch["tx-power-mode"] = "all-rates-fixed"
                patch["tx-power"] = str(radio.tx_power)

        if not patch:
            return False
        log.info("PATCH /interface/wireless %s (%s): %s", master_name, existing[".id"], patch)
        self._client.patch("/interface/wireless", str(existing[".id"]), patch)
        return True

    def _ensure_security_profile(
        self,
        profile_name: str,
        wlan: WirelessNetwork,
        profile_by_name: dict[str, dict[str, Any]],
    ) -> None:
        sec = wlan.security
        is_psk = sec.security_mode == _SECURITY_PSK or sec.psk_configured or sec.psk_key is not None
        if is_psk and sec.psk_key is not None:
            payload: dict[str, Any] = {
                "name": profile_name,
                "mode": "dynamic-keys",
                "authentication-types": "wpa2-psk",
                "unicast-ciphers": "aes-ccm",
                "group-ciphers": "aes-ccm",
                "wpa2-pre-shared-key": sec.psk_key.value,
            }
        else:
            payload = {
                "name": profile_name,
                "mode": "none",
            }
        existing = profile_by_name.get(profile_name)
        if existing and existing.get(".id"):
            self._client.patch("/interface/wireless/security-profiles", str(existing[".id"]), payload)
        else:
            created = self._client.put("/interface/wireless/security-profiles", payload)
            if isinstance(created, dict):
                profile_by_name[profile_name] = created

    def _reconcile_wlans(
        self,
        update: ApplyDeviceConfigurationCommand,
        *,
        iface_by_name: dict[str, dict[str, Any]],
        profile_by_name: dict[str, dict[str, Any]],
        bridge_ifaces: set[str],
    ) -> bool:
        changed = False
        wlans_by_band: dict[RadioBand, list[WirelessNetwork]] = {}
        for wlan in update.wlans:
            if wlan.band in self._master_by_band:
                wlans_by_band.setdefault(wlan.band, []).append(wlan)

        bands_to_process = set(wlans_by_band.keys())
        if update.wlan_lists_complete:
            bands_to_process.update(
                b for b in update.wlan_bands if b in self._master_by_band
            )

        for band in sorted(bands_to_process, key=lambda b: b.value):
            master_name = self._master_by_band[band]
            master_iface = iface_by_name.get(master_name)
            if not master_iface or not master_iface.get(".id"):
                continue

            band_wlans = sorted(
                wlans_by_band.get(band, []),
                key=lambda w: (w.index if w.index is not None else 999, w.name),
            )
            desired_virtuals: set[str] = set()

            for slot, wlan in enumerate(band_wlans):
                profile_name = f"{self._prefix}{band.value}-{slot}"
                self._ensure_security_profile(profile_name, wlan, profile_by_name)

                common_fields: dict[str, Any] = {
                    "mode": "ap-bridge",
                    "ssid": wlan.name,
                    "security-profile": profile_name,
                    "disabled": "no",
                }
                if wlan.broadcast is not None:
                    common_fields["hide-ssid"] = "no" if wlan.broadcast else "yes"
                if wlan.client_isolation is not None:
                    common_fields["default-forwarding"] = "no" if wlan.client_isolation else "yes"
                if wlan.vlan.vlan_id is not None:
                    common_fields["vlan-mode"] = "use-tag"
                    common_fields["vlan-id"] = str(wlan.vlan.vlan_id)
                else:
                    common_fields["vlan-mode"] = "no-tag"
                    common_fields["vlan-id"] = "1"

                if slot == 0:
                    self._client.patch("/interface/wireless", str(master_iface[".id"]), common_fields)
                    changed = True
                else:
                    virt_name = f"{self._prefix}{master_name}-{slot}"
                    desired_virtuals.add(virt_name)
                    existing_virt = iface_by_name.get(virt_name)
                    if existing_virt and existing_virt.get(".id"):
                        self._client.patch(
                            "/interface/wireless",
                            str(existing_virt[".id"]),
                            common_fields,
                        )
                    else:
                        create_payload = {
                            "name": virt_name,
                            "master-interface": master_name,
                            **common_fields,
                        }
                        created = self._client.put("/interface/wireless", create_payload)
                        if isinstance(created, dict):
                            iface_by_name[virt_name] = created
                    if self._bridge and virt_name not in bridge_ifaces:
                        self._client.put(
                            "/interface/bridge/port",
                            {"bridge": self._bridge, "interface": virt_name},
                        )
                        bridge_ifaces.add(virt_name)
                    changed = True

            if update.wlan_lists_complete:
                prefix_for_band = f"{self._prefix}{master_name}-"
                for name, iface in list(iface_by_name.items()):
                    if name.startswith(prefix_for_band) and name not in desired_virtuals and iface.get(".id"):
                        log.info("Removing obsolete managed virtual AP %s", name)
                        self._client.delete("/interface/wireless", str(iface[".id"]))
                        iface_by_name.pop(name, None)
                        changed = True

        return changed


def _slugify(text: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")
    return (cleaned or "ssid")[:24]


class MikroTikCapsmanConfigPort:
    """Opt-in CAPsMAN SSID + VLAN reconciler on the main MikroTik router (e.g. RB5009).

    Preserves the existing master provisioning configuration (e.g. ``cfg1``) and
    reconciles additional / VLAN-tagged Omada SSIDs as ``omada-*`` slave configurations
    in ``/caps-man/datapath``, ``/caps-man/security``, ``/caps-man/configuration``,
    and ``/caps-man/provisioning``.
    """

    def __init__(
        self,
        client: RouterOSClient,
        *,
        bridge: str = "bridge",
        managed_prefix: str = "omada-",
        country: str = "czech republic",
        lock_file: Path | None = None,
    ) -> None:
        self._client = client
        self._bridge = bridge
        self._prefix = managed_prefix
        self._country = country
        self._lock_file = lock_file

    def preflight(
        self,
        update: ApplyDeviceConfigurationCommand,
        capabilities: PlatformCapabilities,
    ) -> str | None:
        if not capabilities.supports_wlan_config:
            return "MikroTik CAPsMAN write mode is disabled"
        for wlan in update.wlans:
            if wlan.portal.enabled:
                return f"SSID {wlan.name!r}: captive portal is not supported on MikroTik CAPsMAN"
            if wlan.security.security_mode not in (None, _SECURITY_OPEN, _SECURITY_PSK):
                return f"SSID {wlan.name!r}: only Open and WPA2-PSK are supported on legacy CAPsMAN"
            if wlan.security.psk_version == _PSK_WPA3_ONLY:
                return f"SSID {wlan.name!r}: WPA3-only is not supported on legacy CAPsMAN"
        return None

    def reconcile(
        self,
        update: ApplyDeviceConfigurationCommand,
        capabilities: PlatformCapabilities,
    ) -> MikroTikReconciliationResult:
        if not capabilities.supports_wlan_config:
            return MikroTikReconciliationResult(applied=False, error="MikroTik CAPsMAN write mode is disabled")
        if not (update.wlans or update.wlan_bands or update.wlans_off):
            return MikroTikReconciliationResult(applied=True, changed=False)

        lock_fh = None
        try:
            if self._lock_file is not None:
                self._lock_file.parent.mkdir(parents=True, exist_ok=True)
                lock_fh = self._lock_file.open("w", encoding="utf-8")
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            changed = self._reconcile_locked(update)
            return MikroTikReconciliationResult(applied=True, changed=changed)
        except RouterOSError as exc:
            log.error("MikroTik CAPsMAN SSID/VLAN reconciliation failed: %s", exc)
            return MikroTikReconciliationResult(applied=False, changed=False, error=str(exc))
        finally:
            if lock_fh is not None:
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                finally:
                    lock_fh.close()

    def _reconcile_locked(self, update: ApplyDeviceConfigurationCommand) -> bool:
        configs = self._client.get_list("/caps-man/configuration")
        datapaths = self._client.get_list("/caps-man/datapath")
        securities = self._client.get_list("/caps-man/security")
        provisionings = self._client.get_list("/caps-man/provisioning")

        cfg_by_name = {str(r.get("name") or ""): r for r in configs}
        dp_by_name = {str(r.get("name") or ""): r for r in datapaths}
        sec_by_name = {str(r.get("name") or ""): r for r in securities}

        # Identify existing master SSIDs so we never duplicate an untouched master config (e.g. cfg1).
        master_ssids_untagged: set[str] = set()
        for prov in provisionings:
            if str(prov.get("disabled", "")).lower() == "true":
                continue
            master_name = str(prov.get("master-configuration") or "").strip()
            master_cfg = cfg_by_name.get(master_name)
            if master_cfg and not master_cfg.get("datapath.vlan-id"):
                ssid = str(master_cfg.get("ssid") or "").strip()
                if ssid:
                    master_ssids_untagged.add(ssid)

        # Deduplicate Omada 2.4G/5G WLAN entries by (ssid, vlan_id).
        unique_wlans: list[tuple[WirelessNetwork, int | None]] = []
        seen_keys: set[tuple[str, int | None]] = set()
        for wlan in sorted(update.wlans, key=lambda w: (w.index if w.index is not None else 999, w.name)):
            vid = wlan.vlan.vlan_id if (wlan.vlan.vlan_id and wlan.vlan.vlan_id > 1) else None
            if vid is None and wlan.vlan.vlan_pool_ids:
                for raw_vid in wlan.vlan.vlan_pool_ids:
                    if str(raw_vid).isdigit() and int(raw_vid) > 1:
                        vid = int(raw_vid)
                        break
            log.debug(
                "CAPsMAN WLAN intent: ssid=%r band=%s vlan_id=%s vlan_pool_ids=%s resolved_vid=%s",
                wlan.name,
                wlan.band.value,
                wlan.vlan.vlan_id,
                wlan.vlan.vlan_pool_ids,
                vid,
            )
            key = (wlan.name, vid)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            if vid is None and wlan.name in master_ssids_untagged:
                continue
            unique_wlans.append((wlan, vid))

        # Track SSIDs explicitly turned off / deleted in incremental updates (operation=2),
        # plus any previous VLAN variant of an edited SSID (e.g. untagged -> vlan99).
        off_cfg_names: set[str] = set()
        off_sec_names: set[str] = set()
        for wlan in update.wlans_off:
            vid = wlan.vlan.vlan_id if (wlan.vlan.vlan_id and wlan.vlan.vlan_id > 1) else None
            slug = f"{_slugify(wlan.name)}-v{vid}" if vid else _slugify(wlan.name)
            off_cfg_names.add(f"{self._prefix}cfg-{slug}")
            off_sec_names.add(f"{self._prefix}sec-{slug}")
            ssid_slug = _slugify(wlan.name)
            for name in cfg_by_name:
                if name == f"{self._prefix}cfg-{ssid_slug}" or name.startswith(f"{self._prefix}cfg-{ssid_slug}-v"):
                    off_cfg_names.add(name)
            for name in sec_by_name:
                if name == f"{self._prefix}sec-{ssid_slug}" or name.startswith(f"{self._prefix}sec-{ssid_slug}-v"):
                    off_sec_names.add(name)
        for wlan, _vid in unique_wlans:
            ssid_slug = _slugify(wlan.name)
            for name in cfg_by_name:
                if name == f"{self._prefix}cfg-{ssid_slug}" or name.startswith(f"{self._prefix}cfg-{ssid_slug}-v"):
                    off_cfg_names.add(name)
            for name in sec_by_name:
                if name == f"{self._prefix}sec-{ssid_slug}" or name.startswith(f"{self._prefix}sec-{ssid_slug}-v"):
                    off_sec_names.add(name)

        desired_cfg_names: list[str] = []
        desired_sec_names: set[str] = set()
        changed = False
        managed_comment = f"{self._prefix}managed"

        for wlan, vid in unique_wlans:
            slug = f"{_slugify(wlan.name)}-v{vid}" if vid else _slugify(wlan.name)
            dp_name = f"{self._prefix}dp-vlan{vid}" if vid else f"{self._prefix}dp-untagged"
            sec_name = f"{self._prefix}sec-{slug}"
            cfg_name = f"{self._prefix}cfg-{slug}"
            desired_cfg_names.append(cfg_name)
            desired_sec_names.add(sec_name)

            # 1. /caps-man/datapath
            dp_payload: dict[str, Any] = {
                "name": dp_name,
                "bridge": self._bridge,
                "comment": managed_comment,
            }
            if vid is not None:
                dp_payload["vlan-mode"] = "use-tag"
                dp_payload["vlan-id"] = str(vid)
            else:
                dp_payload["vlan-mode"] = "no-tag"
            if wlan.client_isolation is not None:
                dp_payload["client-to-client-forwarding"] = "no" if wlan.client_isolation else "yes"
            changed |= self._upsert(dp_by_name, "/caps-man/datapath", dp_name, dp_payload)

            # 2. /caps-man/security
            sec = wlan.security
            is_psk = sec.security_mode == _SECURITY_PSK or sec.psk_configured or sec.psk_key is not None
            if is_psk and sec.psk_key is not None:
                sec_payload: dict[str, Any] = {
                    "name": sec_name,
                    "authentication-types": "wpa2-psk",
                    "encryption": "aes-ccm",
                    "passphrase": sec.psk_key.value,
                    "comment": managed_comment,
                }
            else:
                sec_payload = {
                    "name": sec_name,
                    "authentication-types": "",
                    "comment": managed_comment,
                }
            changed |= self._upsert(sec_by_name, "/caps-man/security", sec_name, sec_payload)

            # 3. /caps-man/configuration
            cfg_payload: dict[str, Any] = {
                "name": cfg_name,
                "mode": "ap",
                "ssid": wlan.name,
                "country": self._country,
                "datapath": dp_name,
                "security": sec_name,
                "comment": managed_comment,
            }
            if wlan.broadcast is not None:
                cfg_payload["hide-ssid"] = "no" if wlan.broadcast else "yes"
            changed |= self._upsert(cfg_by_name, "/caps-man/configuration", cfg_name, cfg_payload)

        # 4. Update /caps-man/provisioning slave-configurations (preserving any non-managed slaves).
        cfg_prefix = f"{self._prefix}cfg-"
        desired_cfg_set = set(desired_cfg_names)
        off_cfg_names -= desired_cfg_set
        off_sec_names -= desired_sec_names
        prov_changed = False
        for prov in provisionings:
            if str(prov.get("disabled", "")).lower() == "true" or not prov.get(".id"):
                continue
            raw_slaves = str(prov.get("slave-configurations") or "")
            existing_slaves = [s.strip() for s in raw_slaves.split(",") if s.strip()]
            if update.wlan_lists_complete:
                unmanaged_slaves = [s for s in existing_slaves if not s.startswith(cfg_prefix)]
                new_slaves = unmanaged_slaves + desired_cfg_names
            else:
                new_slaves = [s for s in existing_slaves if s not in off_cfg_names]
                for cfg_name in desired_cfg_names:
                    if cfg_name not in new_slaves:
                        new_slaves.append(cfg_name)
            if new_slaves != existing_slaves:
                self._client.patch(
                    "/caps-man/provisioning",
                    str(prov[".id"]),
                    {"slave-configurations": ",".join(new_slaves)},
                )
                prov_changed = True
                changed = True

        # 5. Remove obsolete omada-managed configurations/securities/datapaths.
        sec_prefix = f"{self._prefix}sec-"
        dp_prefix = f"{self._prefix}dp-"
        if update.wlan_lists_complete:
            for name, row in list(cfg_by_name.items()):
                if name.startswith(cfg_prefix) and name not in desired_cfg_set and row.get(".id"):
                    self._client.delete("/caps-man/configuration", str(row[".id"]))
                    cfg_by_name.pop(name, None)
                    changed = True
            for name, row in list(sec_by_name.items()):
                if name.startswith(sec_prefix) and name not in desired_sec_names and row.get(".id"):
                    self._client.delete("/caps-man/security", str(row[".id"]))
                    sec_by_name.pop(name, None)
                    changed = True
        elif off_cfg_names or off_sec_names:
            for name in sorted(off_cfg_names):
                row = cfg_by_name.get(name)
                if row and row.get(".id"):
                    self._client.delete("/caps-man/configuration", str(row[".id"]))
                    cfg_by_name.pop(name, None)
                    changed = True
            for name in sorted(off_sec_names):
                row = sec_by_name.get(name)
                if row and row.get(".id"):
                    self._client.delete("/caps-man/security", str(row[".id"]))
                    sec_by_name.pop(name, None)
                    changed = True

        referenced_dps = {str(r.get("datapath") or "") for r in cfg_by_name.values()}
        for name, row in list(dp_by_name.items()):
            if name.startswith(dp_prefix) and name not in referenced_dps and row.get(".id"):
                self._client.delete("/caps-man/datapath", str(row[".id"]))
                dp_by_name.pop(name, None)
                changed = True

        # 6. Trigger CAP re-provisioning if configurations or provisioning rules changed.
        if changed or prov_changed:
            try:
                radios = self._client.get_list("/caps-man/radio")
                radio_ids = [str(r[".id"]) for r in radios if r.get(".id")]
                if radio_ids:
                    self._client.post("/caps-man/radio/provision", {"numbers": ",".join(radio_ids)})
                    log.info("Triggered CAPsMAN re-provision for %d radio(s)", len(radio_ids))
            except RouterOSError as exc:
                log.warning("CAPsMAN radio re-provision call failed: %s", exc)

        return changed

    def _upsert(
        self,
        cache: dict[str, dict[str, Any]],
        path: str,
        name: str,
        payload: dict[str, Any],
    ) -> bool:
        existing = cache.get(name)
        if existing and existing.get(".id"):
            # Skip redundant PATCH when every field (including passphrase when readable) matches.
            needs_patch = any(
                (k == "passphrase" and k not in existing) or str(existing.get(k, "")) != str(v)
                for k, v in payload.items()
                if k != "name"
            )
            if not needs_patch:
                return False
            self._client.patch(path, str(existing[".id"]), payload)
            return True
        created = self._client.put(path, payload)
        if isinstance(created, dict):
            cache[name] = created
        return True
