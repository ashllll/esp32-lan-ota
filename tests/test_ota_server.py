"""Unit tests for esp32-lan-ota security & atomic write fixes (EO-01..EO-03)."""
from __future__ import annotations

import errno
import http.client
import importlib.util
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
APP_PY = ROOT / "ota-server" / "app.py"


def _load_app(data_dir: str, **env_overrides: str):
    env = {
        "DATA_DIR": data_dir,
        "ALLOWED_HOSTS": "ota.local",
        "OTA_ADMIN_TOKEN": "secret-tok",
        **env_overrides,
    }
    with mock.patch.dict(os.environ, env, clear=False):
        spec = importlib.util.spec_from_file_location("esp32_ota_app_test", APP_PY)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


class TestEsp32OtaServerFixes(unittest.TestCase):
    def test_eo02_atomic_write_cleans_tmp_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mod = _load_app(td)
            target = os.path.join(td, "meta.json")
            with mock.patch("os.replace", side_effect=OSError(errno.ENOSPC, "disk full")):
                with self.assertRaises(OSError):
                    mod.atomic_write_bytes(target, b"{}")
            leftovers = [f for f in os.listdir(td) if ".tmp." in f]
            self.assertEqual(leftovers, [])

    def test_eo01_and_eo03_host_and_origin_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mod = _load_app(td)
            mod.ensure_dirs()
            srv = mod.ReusableThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                # EO-01: malformed/empty Host fails closed (403)
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("POST", "/api/upload", body=b"", headers={"Host": "evil.example", "Authorization": "Bearer secret-tok", "Content-Length": "0"})
                r1 = conn.getresponse()
                r1.read()
                self.assertEqual(r1.status, 403)

                # EO-03: cross-scheme Origin rejected even with matching hostname
                conn.request(
                    "POST", "/api/upload", body=b"",
                    headers={
                        "Host": "ota.local",
                        "Origin": "https://ota.local",
                        "Authorization": "Bearer secret-tok",
                        "Content-Length": "0",
                    },
                )
                r2 = conn.getresponse()
                r2.read()
                self.assertEqual(r2.status, 403)

                # EO-03: cross-port Origin rejected even with matching hostname & scheme
                conn.request(
                    "POST", "/api/upload", body=b"",
                    headers={
                        "Host": "ota.local:8090",
                        "Origin": "http://ota.local:9999",
                        "Authorization": "Bearer secret-tok",
                        "Content-Length": "0",
                    },
                )
                r3 = conn.getresponse()
                r3.read()
                self.assertEqual(r3.status, 403)

                # EO-R2-01: spoofed X-Forwarded-Proto ignored when TRUST_PROXY_HEADERS=0
                conn.request(
                    "POST", "/api/upload", body=b"",
                    headers={
                        "Host": "ota.local",
                        "Origin": "https://ota.local",
                        "X-Forwarded-Proto": "https",
                        "Authorization": "Bearer secret-tok",
                        "Content-Length": "0",
                    },
                )
                r4 = conn.getresponse()
                r4.read()
                self.assertEqual(r4.status, 403)

                # EO-R2-02: malformed Origin port returns 403 JSON instead of dropping connection
                conn.request(
                    "POST", "/api/upload", body=b"",
                    headers={
                        "Host": "ota.local",
                        "Origin": "http://ota.local:99999",
                        "Authorization": "Bearer secret-tok",
                        "Content-Length": "0",
                    },
                )
                r5 = conn.getresponse()
                r5.read()
                self.assertEqual(r5.status, 403)
                conn.close()
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
