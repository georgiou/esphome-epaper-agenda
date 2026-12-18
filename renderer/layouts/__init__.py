# SPDX-License-Identifier: GPL-3.0-only
"""Registered monochrome layouts shared by HTTP requests and CLI previews."""
import io
import threading

from PIL import Image, ImageDraw

from . import common, layout_200x200

# Register layouts explicitly. Never import a module or allocate a size from user input.
BY_SIZE = {f"{layout.W}x{layout.H}": layout for layout in (layout_200x200,)}
DEFAULT = "200x200"
_render_lock = threading.Lock()  # FreeType faces are shared across all layouts.


def render(size, data: common.Dashboard, fonts):
    layout = BY_SIZE[size]
    image = Image.new("1", (layout.W, layout.H), 1)  # white paper, black ink
    with _render_lock:
        layout.draw(ImageDraw.Draw(image), fonts, data)
    buf = io.BytesIO()
    image.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def render_error(size, message, fonts):
    """Even an error response must fit the requesting panel."""
    layout = BY_SIZE[size]
    image = Image.new("1", (layout.W, layout.H), 1)
    draw = ImageDraw.Draw(image)
    try:
        with _render_lock:
            layout.draw_error(draw, fonts, message)
    except Exception:
        # Fall back to Pillow's built-in font if the layout or font files fail.
        image.paste(1, (0, 0, layout.W, layout.H))
        draw.text((8, 8), "Renderer error", fill=0)
        draw.text((8, 28), message, fill=0)
    buf = io.BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()
