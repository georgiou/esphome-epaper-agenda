# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the HTTP authentication boundary without fetching feeds or loading fonts."""
import http.client
import os
import threading
import unittest
from unittest.mock import patch

if __package__:
    from . import renderer
else:  # Discovery from inside renderer/.
    import renderer


KEY = "a1" * 32
DASHBOARD = "/dashboard_200x200.png?view=week&t=21.5"


class RendererAuthTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, RENDERER_API_KEY=KEY))
        self.render = self.enterContext(patch.object(renderer, "render", return_value=b"test image"))
        self.health = self.enterContext(patch.object(renderer.STORE, "health", return_value={"ok": True}))

    def start_server(self):
        server = self.enterContext(renderer.make_server(("127.0.0.1", 0), fonts=None))
        self.address = server.server_address
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def request(self, path, *credentials, method="GET"):
        conn = http.client.HTTPConnection(*self.address, timeout=3)
        try:
            conn.putrequest(method, path)
            for value in credentials:
                conn.putheader("Authorization", value)
            conn.endheaders()
            with conn.getresponse() as response:
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                return response.status, response.headers, response.read()
        finally:
            conn.close()

    def test_reject_before_handling_request(self):
        self.start_server()
        for path in (DASHBOARD, "/healthz", f"/healthz?api_key={KEY}"):
            for headers in ((), (f"Bearer {'b' * 64}",), (f"Basic {KEY}",), ("Bearer é",),
                            (f"Bearer {KEY}", f"Bearer {KEY}")):
                status, response, body = self.request(path, *headers)
                self.assertEqual(status, 401)
                self.assertEqual(response["WWW-Authenticate"], 'Bearer realm="epaper"')
                self.assertEqual(body, b"unauthorized\n")
            status, _, body = self.request(path, method="HEAD")
            self.assertEqual((status, body), (401, b""))
        self.render.assert_not_called()
        self.health.assert_not_called()

    def test_valid_bearer(self):
        self.start_server()
        status, headers, body = self.request(DASHBOARD, f"Bearer {KEY}")
        self.assertEqual((status, headers["Content-Type"], body), (200, "image/png", b"test image"))
        self.assertEqual(self.render.call_args.kwargs["view"], "week")
        self.assertEqual(self.request("/healthz", f"Bearer {KEY}")[0], 200)
        status, headers, body = self.request("/healthz", f"bearer {KEY}", method="HEAD")
        self.assertEqual((status, headers["Content-Type"], body), (200, "application/json", b""))

    def test_local_without_key(self):
        del os.environ["RENDERER_API_KEY"]
        with self.assertLogs(renderer.log, level="WARNING"):
            self.start_server()
        self.assertEqual(self.request(DASHBOARD)[0], 200)
        self.assertEqual(self.request("/healthz")[0], 200)

    def test_missing_key_on_wildcard(self):
        del os.environ["RENDERER_API_KEY"]
        with self.assertRaisesRegex(ValueError, "RENDERER_API_KEY"):
            renderer.make_server(("0.0.0.0", 0), fonts=None)

    def test_invalid_configuration_does_not_disable_authentication(self):
        for value in ("", "too-short", f"Bearer {KEY}", KEY + "\n"):
            os.environ["RENDERER_API_KEY"] = value
            with self.assertRaisesRegex(ValueError, "RENDERER_API_KEY") as error:
                renderer.make_server(("127.0.0.1", 0), fonts=None)
            self.assertNotIn(KEY, str(error.exception))
