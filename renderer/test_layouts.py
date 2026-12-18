# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the layout interface without fetching live feeds."""
import io
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

if __package__:
    from . import renderer
else:
    import renderer


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(renderer, "STORE", renderer.Store()))
        self.enterContext(patch.object(renderer, "CAL_URLS", []))
        self.now = datetime(2026, 11, 2, 8, 0, tzinfo=renderer.TZ)

    def assert_png(self, png, size):
        with Image.open(io.BytesIO(png)) as image:
            self.assertEqual((image.format, image.mode, image.size), ("PNG", "1", size))
            self.assertEqual(len(image.getcolors()), 2, "blank display")

    def test_default_layout(self):
        fonts = renderer.load_fonts(None)
        for view in ("auto", "week", "tfl"):
            with self.subTest(view=view):
                png = renderer.render(21.5, 45, 3.9, fonts, self.now, view)
                self.assert_png(png, (200, 200))
                self.assertEqual(png, renderer.render(21.5, 45, 3.9, fonts, self.now, view, "200x200"))

    def test_other_layout_receives_data_and_sets_both_image_sizes(self):
        # A test-only canvas, not a supported hardware profile.
        def draw(canvas, fonts, data):
            self.assertEqual((data.view, data.temperature, data.now), ("week", 21.5, self.now))
            self.assertTrue(data.items)
            canvas.point((95, 47), fill=0)

        def draw_error(canvas, fonts, message):
            canvas.line((0, 0, 95, 47), fill=0)

        layout = SimpleNamespace(W=96, H=48, draw=draw, draw_error=draw_error)
        with patch.dict(renderer.layouts.BY_SIZE, {"96x48": layout}):
            png = renderer.render(21.5, None, None, None, self.now, "week", "96x48")
            self.assert_png(png, (96, 48))
            self.assert_png(renderer.layouts.render_error("96x48", "Test error", None), (96, 48))
