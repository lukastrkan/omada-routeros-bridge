from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest

from omada_mikrotik.adapters.device_profile import (
    MikroTikAccessPointProfile,
    build_mikrotik_capabilities,
)
from omada_mikrotik.config import RouterOSConnectionConfig, load_config
from omada_mikrotik.routeros.client import RouterOSClient, RouterOSError
from omada_mikrotik.runtime import build_mikrotik_runtime


class _FakeResponse:
    def __init__(self, payload: object) -> None:
        self._buf = BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _FakeOpener:
    def __init__(self, responses: dict[str, object]) -> None:
        self._responses = responses
        self.seen_urls: list[str] = []

    def open(self, req, timeout: float = 5.0):
        self.seen_urls.append(req.full_url)
        for suffix, payload in self._responses.items():
            if req.full_url.endswith(suffix):
                return _FakeResponse(payload)
        raise OSError(f"unexpected URL {req.full_url}")


class TestConfigAndRuntime(unittest.TestCase):
    def test_load_example_config_and_build_runtime(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        cfg = load_config(repo_root / "config.example.toml")
        self.assertEqual(cfg.omada.host, "192.168.10.50")
        self.assertIsNotNone(cfg.capsman)
        assert cfg.capsman is not None
        self.assertEqual(cfg.capsman.base_url, "http://192.168.10.1/rest")
        self.assertEqual(len(cfg.aps), 1)
        self.assertEqual(cfg.aps[0].id, "ap-garage")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "test.toml"
            tmp_cfg.write_text(
                (repo_root / "config.example.toml")
                .read_text(encoding="utf-8")
                .replace('state_dir = "./state"', f'state_dir = "{tmp}/state"'),
                encoding="utf-8",
            )
            loaded = load_config(tmp_cfg)
            runtime = build_mikrotik_runtime(loaded, loaded.aps[0])
            self.assertEqual(runtime.settings.mac, "02:00:00:00:02:01")
            self.assertFalse(runtime.capabilities.supports_wlan_config)
            self.assertEqual(runtime.device_profile.identity().name, "Garage")

    def test_routeros_client_and_profile_metrics(self) -> None:
        opener = _FakeOpener(
            {
                "/rest/system/resource/print": [
                    {
                        "uptime": "2h10m30s",
                        "cpu-load": "12",
                        "free-memory": "60000000",
                        "total-memory": "120000000",
                    }
                ]
            }
        )
        client = RouterOSClient(
            RouterOSConnectionConfig(host="192.168.10.25", username="omada-ro", password="pw"),
            opener=opener,  # type: ignore[arg-type]
        )
        res = client.get_object("/system/resource")
        self.assertEqual(res["cpu-load"], "12")

        repo_root = Path(__file__).resolve().parents[1]
        cfg = load_config(repo_root / "config.example.toml")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "test.toml"
            tmp_cfg.write_text(
                (repo_root / "config.example.toml")
                .read_text(encoding="utf-8")
                .replace('state_dir = "./state"', f'state_dir = "{tmp}/state"'),
                encoding="utf-8",
            )
            loaded = load_config(tmp_cfg)
            runtime = build_mikrotik_runtime(loaded, loaded.aps[0])
            profile = MikroTikAccessPointProfile(
                runtime.settings,
                ip_address="192.168.10.25",
                capabilities=build_mikrotik_capabilities(write_enabled=False),
                resource_client=client,
            )
            info = profile.device_info()
            self.assertEqual(info["upTime"], 7830)
            self.assertEqual(info["cpuUti"], 12)
            self.assertEqual(info["memUti"], 50)
            self.assertEqual(info["mainMac"], "02-00-00-00-02-01")
            self.assertEqual(profile.dev_cap()["meshChainNum"], 0)

    def test_routeros_client_error_wrapping(self) -> None:
        client = RouterOSClient(
            RouterOSConnectionConfig(host="192.168.10.25", username="u", password="p"),
            opener=_FakeOpener({}),  # type: ignore[arg-type]
        )
        with self.assertRaises(RouterOSError):
            client.get_list("/caps-man/remote-cap")


if __name__ == "__main__":
    unittest.main()
