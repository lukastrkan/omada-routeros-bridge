import unittest

from omada_mikrotik.routeros.parsers import (
    frequency_to_band,
    frequency_to_channel,
    normalize_mac,
    parse_bandwidth_label,
    parse_bytes_pair,
    parse_channel_spec,
    parse_rate_kbps,
    parse_signal_dbm,
    parse_uptime_seconds,
)


class TestRouterOSParsers(unittest.TestCase):
    def test_uptime(self) -> None:
        self.assertEqual(parse_uptime_seconds("2h10m30s"), 2 * 3600 + 10 * 60 + 30)
        self.assertEqual(parse_uptime_seconds("3m40s"), 220)
        self.assertEqual(parse_uptime_seconds("1w2d3h4m5s"), 7 * 86400 + 2 * 86400 + 3 * 3600 + 245)
        self.assertEqual(parse_uptime_seconds("45s500ms"), 45)
        self.assertIsNone(parse_uptime_seconds(""))

    def test_signal_and_rates(self) -> None:
        self.assertEqual(parse_signal_dbm("-65@6Mbps"), -65)
        self.assertEqual(parse_signal_dbm("-58dBm@HT20-7"), -58)
        self.assertEqual(parse_signal_dbm(-71), -71)
        self.assertEqual(parse_rate_kbps("866.6Mbps-80MHz/2S/SGI"), 866600)
        self.assertEqual(parse_rate_kbps("144.4Mbps-20MHz/2S/SGI"), 144400)
        self.assertEqual(parse_rate_kbps("54Mbps"), 54000)
        self.assertEqual(parse_rate_kbps("1.2Gbps"), 1200000)

    def test_bytes_pair(self) -> None:
        self.assertEqual(parse_bytes_pair("123456,789012"), (123456, 789012))
        self.assertEqual(parse_bytes_pair("0, 42"), (0, 42))
        self.assertEqual(parse_bytes_pair(""), (0, 0))

    def test_channel_spec_from_hap_ac2(self) -> None:
        obs2 = parse_channel_spec("2447/20-Ce/gn(17dBm)")
        self.assertIsNotNone(obs2)
        assert obs2 is not None
        self.assertEqual(obs2.frequency_mhz, 2447)
        self.assertEqual(obs2.channel, 8)
        self.assertEqual(obs2.band, "2g")
        self.assertEqual(obs2.bandwidth, "40MHz")
        self.assertEqual(obs2.mode, "gn")
        self.assertEqual(obs2.tx_power_dbm, 17)

        obs5 = parse_channel_spec("5180/20-Ceee/ac(20dBm)")
        self.assertIsNotNone(obs5)
        assert obs5 is not None
        self.assertEqual(obs5.channel, 36)
        self.assertEqual(obs5.band, "5g")
        self.assertEqual(obs5.bandwidth, "80MHz")
        self.assertEqual(obs5.tx_power_dbm, 20)

        obs_dfs = parse_channel_spec("5640/20-eeeC/ac/DP(27dBm)")
        self.assertIsNotNone(obs_dfs)
        assert obs_dfs is not None
        self.assertEqual(obs_dfs.channel, 128)
        self.assertEqual(obs_dfs.band, "5g")
        self.assertEqual(obs_dfs.bandwidth, "80MHz")
        self.assertEqual(obs_dfs.mode, "ac")
        self.assertEqual(obs_dfs.tx_power_dbm, 27)

    def test_helpers(self) -> None:
        self.assertEqual(normalize_mac("02-00-00-00-02-01"), "02:00:00:00:02:01")
        self.assertEqual(frequency_to_band(2412), "2g")
        self.assertEqual(frequency_to_band(5240), "5g")
        self.assertEqual(frequency_to_channel(2412), 1)
        self.assertEqual(frequency_to_channel(5240), 48)
        self.assertEqual(parse_bandwidth_label("20/40/80mhz-Ceee"), "80MHz")


if __name__ == "__main__":
    unittest.main()
