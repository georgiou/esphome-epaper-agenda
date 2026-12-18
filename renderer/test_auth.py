# SPDX-License-Identifier: GPL-3.0-only
"""Exercise authentication, device IDs and routing without fetching feeds or loading fonts."""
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
        self.enterContext(patch.object(renderer, "STEADY", renderer.Hysteresis()))
        self.render = self.enterContext(patch.object(renderer, "render", return_value=b"test image"))
        self.health = self.enterContext(patch.object(renderer.STORE, "health", return_value={"ok": True}))

    def start_server(self):
        server = self.enterContext(renderer.make_server(("127.0.0.1", 0), fonts=None))
        self.address = server.server_address
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def request(self, path, *credentials, method="GET", devices=()):
        conn = http.client.HTTPConnection(*self.address, timeout=3)
        try:
            conn.putrequest(method, path)
            for value in credentials:
                conn.putheader("Authorization", value)
            for device in devices:
                conn.putheader("X-Device-ID", device)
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

    def test_devices_behind_one_proxy_round_independently(self):
        self.start_server()

        def readings(device, values):
            path = "/dashboard_200x200.png?" + values
            ids = (device,) if device else ()
            self.assertEqual(self.request(path, f"Bearer {KEY}", devices=ids)[0], 200)
            return self.render.call_args.args[:3]

        # The second reading rounds up on a fresh device, but isn't enough of a
        # change to trigger a redraw on one still showing the first reading.
        first, second = "t=20&rh=40&bat=3.90", "t=20.3&rh=43&bat=3.93"
        office = readings("office", first)
        self.assertEqual(readings("kitchen", second), (20.5, 45, 3.95))
        self.assertEqual(readings("office", second), office)
        self.assertEqual(readings(None, second), (20.5, 45, 3.95))  # legacy firmware

    def test_device_id_is_not_a_credential(self):
        self.start_server()
        self.assertEqual(self.request(DASHBOARD, devices=("office",))[0], 401)
        for devices in (("",), ("x" * 64,), ("invalid name",), ("one", "two")):
            self.assertEqual(self.request(DASHBOARD, f"Bearer {KEY}", devices=devices)[0], 400)
        self.render.assert_not_called()

    def test_only_registered_layouts_are_routed(self):
        self.start_server()
        path = "/dashboard_96x48.png"
        self.assertEqual(self.request(path, f"Bearer {KEY}")[0], 404)
        self.render.assert_not_called()
        with patch.dict(renderer.layouts.BY_SIZE, {"96x48": object()}):
            self.assertEqual(self.request(path)[0], 401)
            self.assertEqual(self.request(path, f"Bearer {KEY}")[0], 200)
            self.assertEqual(self.render.call_args.kwargs["layout"], "96x48")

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
