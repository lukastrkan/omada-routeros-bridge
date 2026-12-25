"""RouterOS 7 REST API client and value parsers."""
from .client import RouterOSClient, RouterOSError
from .parsers import (
    ChannelObservation,
    frequency_to_band,
    frequency_to_channel,
    normalize_mac,
    parse_bytes_pair,
    parse_channel_spec,
    parse_rate_kbps,
    parse_signal_dbm,
    parse_uptime_seconds,
)

__all__ = [
    "ChannelObservation",
    "RouterOSClient",
    "RouterOSError",
    "frequency_to_band",
    "frequency_to_channel",
    "normalize_mac",
    "parse_bytes_pair",
    "parse_channel_spec",
    "parse_rate_kbps",
    "parse_signal_dbm",
    "parse_uptime_seconds",
]
