"""Parsers for RouterOS CLI/REST string values."""
from __future__ import annotations

from dataclasses import dataclass
import re

_UPTIME_RE = re.compile(r"(?:(\d+)w)?(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")
_SIGNAL_RE = re.compile(r"(-?\d+)")
_RATE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([kKmMgG]?bps)")
_CHANNEL_RE = re.compile(
    r"^(?P<freq>\d{4})"
    r"(?:/(?P<width>[^/(]+))?"
    r"(?:/(?P<mode>[^/(]+))?"
    r"(?:/[^/(]+)*"
    r"(?:\((?P<power>-?\d+)dBm\))?"
)


@dataclass(frozen=True)
class ChannelObservation:
    frequency_mhz: int
    channel: int | None
    band: str | None  # "2g" | "5g" | "6g"
    bandwidth: str | None  # "20MHz" | "40MHz" | "80MHz" | "160MHz"
    mode: str | None
    tx_power_dbm: int | None


def normalize_mac(value: str) -> str:
    """Normalize a MAC address to lowercase colon-separated aa:bb:cc:dd:ee:ff."""
    cleaned = re.sub(r"[^0-9a-fA-F]", "", value.strip())
    if len(cleaned) != 12:
        raise ValueError(f"Invalid MAC address: {value!r}")
    return ":".join(cleaned[i : i + 2].lower() for i in range(0, 12, 2))


def parse_uptime_seconds(raw: str | int | float | None) -> int | None:
    """Parse RouterOS duration strings like '2h10m30s' or '1w2d3h4m5s' into seconds."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return max(0, int(raw))
    text = str(raw).strip().lower()
    if text.isdigit():
        return int(text)
    # Strip optional sub-second tail e.g. "3m40s500ms"
    text = re.sub(r"\d+ms$", "", text)
    match = _UPTIME_RE.fullmatch(text)
    if not match or not any(match.groups()):
        return None
    weeks, days, hours, minutes, seconds = (int(g) if g else 0 for g in match.groups())
    return (
        weeks * 7 * 86400
        + days * 86400
        + hours * 3600
        + minutes * 60
        + seconds
    )


def parse_signal_dbm(raw: str | int | None) -> int | None:
    """Parse RouterOS signal strings like '-65@6Mbps' or '-58dBm@HT20-7' into integer dBm."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, int):
        return raw
    match = _SIGNAL_RE.search(str(raw))
    return int(match.group(1)) if match else None


def parse_rate_kbps(raw: str | int | float | None) -> int | None:
    """Parse RouterOS rates like '866.6Mbps-80MHz/2S/SGI' or '54Mbps' into kbit/s."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return max(0, int(round(raw)))
    text = str(raw).strip()
    match = _RATE_RE.search(text)
    if not match:
        return None
    value = float(match.group(1))
    unit = match.group(2).lower()
    if unit == "gbps":
        return int(round(value * 1_000_000))
    if unit == "mbps":
        return int(round(value * 1_000))
    if unit == "kbps":
        return int(round(value))
    return int(round(value / 1_000))


def parse_bytes_pair(raw: str | None) -> tuple[int, int]:
    """Parse RouterOS 'tx,rx' counter pairs into (tx, rx) non-negative integers.

    RouterOS registration tables report counters from the AP perspective:
    first value is AP -> client (downlink), second value is client -> AP (uplink).
    """
    if not raw:
        return 0, 0
    parts = [part.strip() for part in str(raw).split(",")]
    if len(parts) != 2:
        return 0, 0
    try:
        return max(0, int(parts[0])), max(0, int(parts[1]))
    except ValueError:
        return 0, 0


def frequency_to_band(freq_mhz: int) -> str | None:
    if 2400 <= freq_mhz <= 2500:
        return "2g"
    if 4900 <= freq_mhz < 5925:
        return "5g"
    if 5925 <= freq_mhz <= 7125:
        return "6g"
    return None


def frequency_to_channel(freq_mhz: int) -> int | None:
    if freq_mhz == 2484:
        return 14
    if 2412 <= freq_mhz <= 2472 and (freq_mhz - 2407) % 5 == 0:
        return (freq_mhz - 2407) // 5
    if 5005 <= freq_mhz <= 5885 and (freq_mhz - 5000) % 5 == 0:
        return (freq_mhz - 5000) // 5
    if 5955 <= freq_mhz <= 7115 and (freq_mhz - 5950) % 5 == 0:
        return (freq_mhz - 5950) // 5
    return None


def parse_bandwidth_label(raw: str | None) -> str | None:
    if not raw:
        return None
    text = str(raw).strip()
    lower = text.lower()
    if "160" in lower or len(re.findall(r"[ce]", lower)) == 8:
        return "160MHz"
    # e.g. "20-Ceee", "20/40/80mhz-Ceee", "80mhz"
    suffix = text.split("-", 1)[1] if "-" in text else ""
    if "80" in lower or (len(suffix) == 4 and set(suffix.lower()) <= {"c", "e"}):
        return "80MHz"
    if "40" in lower or (len(suffix) == 2 and set(suffix.lower()) <= {"c", "e"}):
        return "40MHz"
    if "20" in lower:
        return "20MHz"
    return text


def parse_channel_spec(raw: str | None) -> ChannelObservation | None:
    """Parse RouterOS current-channel like '2447/20-Ce/gn(17dBm)' or '5180/20-Ceee/ac(20dBm)'."""
    if not raw:
        return None
    match = _CHANNEL_RE.match(str(raw).strip())
    if not match:
        return None
    freq = int(match.group("freq"))
    power_raw = match.group("power")
    return ChannelObservation(
        frequency_mhz=freq,
        channel=frequency_to_channel(freq),
        band=frequency_to_band(freq),
        bandwidth=parse_bandwidth_label(match.group("width")),
        mode=match.group("mode"),
        tx_power_dbm=int(power_raw) if power_raw is not None else None,
    )


def infer_band_from_str(raw: str | None) -> str | None:
    if not raw:
        return None
    lower = str(raw).lower()
    if lower.startswith("2") or "2ghz" in lower:
        return "2g"
    if lower.startswith("5") or "5ghz" in lower:
        return "5g"
    if lower.startswith("6") or "6ghz" in lower:
        return "6g"
    return None
