"""Tests for the dashboard panel integration.

Run with: pytest tests/test_dashboards.py -v
"""
from __future__ import annotations

import importlib
import os
import socket
import sys
import threading
import time
import unittest
from contextlib import closing
from urllib.parse import urlparse

# Make `src.dashboards` importable when running this file directly.
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, os.pardir))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _clear_env(*prefixes):
    for k in list(os.environ):
        for p in prefixes:
            if k == p or k.startswith(p + "_"):
                del os.environ[k]


class TestConfig(unittest.TestCase):
    """Env-var driven config + URL/label/icon resolution."""

    def setUp(self):
        _clear_env("ODYSSEUS_DASHBOARDS", "HERMES_DASHBOARD_URL", "OPENCLAW_PANEL_URL")

    def test_disabled_by_default(self):
        from src import dashboards
        importlib.reload(dashboards)
        self.assertFalse(dashboards.is_enabled())
        self.assertEqual(dashboards.panels(), [])
        self.assertEqual(dashboards.frame_origins(), [])

    def test_enabled_via_env(self):
        os.environ["ODYSSEUS_DASHBOARDS_ENABLED"] = "true"
        from src import dashboards
        importlib.reload(dashboards)
        self.assertTrue(dashboards.is_enabled())
        # Default: hermes + openclaw with loopback URLs.
        ids = [p["id"] for p in dashboards.panels()]
        self.assertIn("hermes", ids)
        self.assertIn("openclaw", ids)

    def test_panel_id_list_default(self):
        os.environ["ODYSSEUS_DASHBOARDS_ENABLED"] = "true"
        # Default: hermes,openclaw
        from src import dashboards
        importlib.reload(dashboards)
        ids = [p["id"] for p in dashboards.panels()]
        self.assertIn("hermes", ids)
        self.assertIn("openclaw", ids)

    def test_panel_id_list_custom(self):
        os.environ["ODYSSEUS_DASHBOARDS_ENABLED"] = "true"
        os.environ["ODYSSEUS_DASHBOARDS"] = "grafana,n8n"
        os.environ["ODYSSEUS_DASHBOARDS_GRAFANA_URL"] = "http://localhost:3000/"
        os.environ["ODYSSEUS_DASHBOARDS_GRAFANA_LABEL"] = "Grafana"
        os.environ["ODYSSEUS_DASHBOARDS_N8N_URL"] = "http://localhost:5678/"
        from src import dashboards
        importlib.reload(dashboards)
        ids = [p["id"] for p in dashboards.panels()]
        self.assertEqual(ids, ["grafana", "n8n"])
        # Origins
        origins = dashboards.frame_origins()
        self.assertIn("http://localhost:3000", origins)
        self.assertIn("http://localhost:5678", origins)

    def test_legacy_env_var_fallback(self):
        os.environ["ODYSSEUS_DASHBOARDS_ENABLED"] = "true"
        os.environ["HERMES_DASHBOARD_URL"] = "http://legacy-host:9119/"
        from src import dashboards
        importlib.reload(dashboards)
        panels = dashboards.panels()
        hermes = next(p for p in panels if p["id"] == "hermes")
        self.assertEqual(hermes["url"], "http://legacy-host:9119/")
        self.assertIn("http://legacy-host:9119", dashboards.frame_origins())

    def test_malformed_url_silently_dropped(self):
        os.environ["ODYSSEUS_DASHBOARDS_ENABLED"] = "true"
        os.environ["ODYSSEUS_DASHBOARDS"] = "broken,hermes"
        os.environ["ODYSSEUS_DASHBOARDS_BROKEN_URL"] = "not-a-url"
        os.environ["ODYSSEUS_DASHBOARDS_HERMES_URL"] = "http://localhost:9119/"
        from src import dashboards
        importlib.reload(dashboards)
        ids = [p["id"] for p in dashboards.panels()]
        # "broken" is dropped because urlparse returns no scheme/hostname.
        self.assertNotIn("broken", ids)
        self.assertIn("hermes", ids)
        # The malformed URL must not appear in frame-src.
        origins = dashboards.frame_origins()
        self.assertNotIn("not-a-url", origins)

    def test_frame_origins_dedup(self):
        os.environ["ODYSSEUS_DASHBOARDS_ENABLED"] = "true"
        os.environ["ODYSSEUS_DASHBOARDS"] = "h1,h2"
        os.environ["ODYSSEUS_DASHBOARDS_H1_URL"] = "http://x:1/"
        os.environ["ODYSSEUS_DASHBOARDS_H2_URL"] = "http://x:1/foo"
        from src import dashboards
        importlib.reload(dashboards)
        origins = dashboards.frame_origins()
        # Both URLs reduce to the same origin.
        self.assertEqual(origins, ["http://x:1"])

    def test_proxy_startup_config_disabled(self):
        from src import dashboards
        importlib.reload(dashboards)
        self.assertIsNone(dashboards.proxy_startup_config())

    def test_proxy_startup_config_enabled(self):
        os.environ["ODYSSEUS_DASHBOARDS_ENABLED"] = "true"
        os.environ["ODYSSEUS_DASHBOARDS_OPENCLAW_PROXY_ENABLED"] = "true"
        os.environ["ODYSSEUS_DASHBOARDS_OPENCLAW_PROXY_PORT"] = "19999"
        os.environ["ODYSSEUS_DASHBOARDS_OPENCLAW_UPSTREAM"] = "10.0.0.1:8123"
        from src import dashboards
        importlib.reload(dashboards)
        cfg = dashboards.proxy_startup_config()
        self.assertIsNotNone(cfg)
        bind_host, bind_port, up_host, up_port = cfg
        self.assertEqual(bind_host, "127.0.0.1")
        self.assertEqual(bind_port, 19999)
        self.assertEqual(up_host, "10.0.0.1")
        self.assertEqual(up_port, 8123)


class TestProxy(unittest.TestCase):
    """The OpenClawProxy: header rewriting + lifecycle."""

    def setUp(self):
        # Find a free port for the test upstream and proxy.
        self.upstream_port = self._free_port()
        self.proxy_port = self._free_port()

        # Tiny HTTP server that mimics the OpenClaw gateway: returns
        # a fixed response with framing-block headers. Acts as the
        # upstream for the proxy-under-test.
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading

        class _Upstream(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                body = b"hello upstream"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Frame-Options", "DENY")
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; frame-ancestors 'none'",
                )
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args, **_kwargs):  # silence
                pass

        self._upstream: "http.server.HTTPServer" = HTTPServer(  # type: ignore[name-defined]
            ("127.0.0.1", self.upstream_port), _Upstream
        )
        self._upstream_thread = threading.Thread(
            target=self._upstream.serve_forever, daemon=True
        )
        self._upstream_thread.start()

    def tearDown(self):
        try:
            self._upstream.shutdown()
            self._upstream.server_close()
        except Exception:
            pass
        proxy = getattr(self, "proxy", None)
        if proxy is not None:
            try:
                proxy.stop()
            except Exception:
                pass

    @staticmethod
    def _free_port() -> int:
        with closing(socket.socket()) as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def _spin_proxy(self):
        from src.dashboards import OpenClawProxy

        self.proxy = OpenClawProxy(
            bind_host="127.0.0.1",
            bind_port=self.proxy_port,
            upstream_host="127.0.0.1",
            upstream_port=self.upstream_port,
        )
        self.proxy.start()
        # Give the thread a moment to bind.
        time.sleep(0.1)

    def test_strips_x_frame_options_and_relaxes_frame_ancestors(self):
        self._spin_proxy()
        import urllib.request
        req = urllib.request.urlopen(
            f"http://127.0.0.1:{self.proxy_port}/", timeout=3
        )
        try:
            self.assertNotIn("X-Frame-Options", req.headers)
            self.assertNotIn("x-frame-options", req.headers)
            csp = req.headers.get("Content-Security-Policy", "")
            self.assertIn("frame-ancestors 'self'", csp)
            self.assertNotIn("'none'", csp)
            self.assertEqual(req.read(), b"hello upstream")
        finally:
            req.close()

    def test_lifecycle(self):
        # Start + stop should be safe to call twice.
        self._spin_proxy()
        self.proxy.stop()
        self.proxy.stop()  # idempotent
        # Restart works (rebind to the same port).
        self.proxy.start()
        time.sleep(0.05)
        self.proxy.stop()


class TestCspIntegration(unittest.TestCase):
    """The middleware _frame_origins() delegates to src.dashboards."""

    def setUp(self):
        _clear_env("ODYSSEUS_DASHBOARDS", "HERMES_DASHBOARD_URL", "OPENCLAW_PANEL_URL")

    def test_csp_origins(self):
        os.environ["ODYSSEUS_DASHBOARDS_ENABLED"] = "true"
        os.environ["ODYSSEUS_DASHBOARDS_HERMES_URL"] = "http://10.0.0.1:9119/"
        os.environ["ODYSSEUS_DASHBOARDS_OPENCLAW_URL"] = "http://10.0.0.1:18791/"
        from src import dashboards
        importlib.reload(dashboards)
        from core.middleware import _frame_origins
        origins = _frame_origins()
        self.assertIn("http://10.0.0.1:9119", origins)
        self.assertIn("http://10.0.0.1:18791", origins)

    def test_csp_disabled_returns_empty(self):
        from src import dashboards
        importlib.reload(dashboards)
        from core.middleware import _frame_origins
        self.assertEqual(_frame_origins(), [])


if __name__ == "__main__":
    unittest.main()
