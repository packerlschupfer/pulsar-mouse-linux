"""
The battery percentage drawn as the tray icon.

StatusNotifierItem takes raw pixels (IconPixmap).  GTK draws them with the
desktop's own font, so this needs nothing the window does not already use.
"""

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Gsk', '4.0')
gi.require_version('Graphene', '1.0')
from gi.repository import Gdk, Graphene, Gsk, Gtk, Pango  # noqa: E402

# The panel picks the size closest to its own.
SIZES = (22, 24, 32, 48, 64)

# (red, green, blue), one palette for a dark panel and one for a light one.
# The outline is the opposite shade, so a wrong guess about the panel still
# leaves the number readable.
DARK = {'normal': (255, 255, 255), 'charging': (87, 227, 137),
        'low': (255, 90, 90), 'outline': (32, 32, 32)}
LIGHT = {'normal': (30, 30, 30), 'charging': (20, 120, 55),
         'low': (190, 25, 25), 'outline': (245, 245, 245)}


def color_for(percent, charging, low_at, palette):
    if charging:
        return palette['charging']
    return palette['low'] if percent <= low_at else palette['normal']


def _rgba(rgb):
    color = Gdk.RGBA()
    color.red, color.green, color.blue = (c / 255 for c in rgb)
    color.alpha = 1.0
    return color


def _layout(text):
    layout = Gtk.Label().create_pango_layout(text)
    name = Gtk.Settings.get_default().get_property('gtk-font-name')
    font = Pango.FontDescription.from_string(name or 'Sans')
    font.set_weight(Pango.Weight.BOLD)
    font.set_absolute_size(100 * Pango.SCALE)    # scaled to fit below
    layout.set_font_description(font)
    return layout


def pixmap(renderer, percent, size, color, outline):
    """One (width, height, bytes) entry, ARGB32 in network byte order."""
    layout = _layout(str(min(100, max(0, int(percent)))))
    ink, _logical = layout.get_pixel_extents()
    edge = max(1, size // 22)                    # outline width
    room = size - 2 * edge
    # Fill the width; a square icon has height to spare, so two digits may
    # stand a little taller than the font draws them.
    sx = min(room / ink.width, room / ink.height)
    sy = min(room / ink.height, sx * 1.35)
    left = (size - ink.width * sx) / 2
    top = (size - ink.height * sy) / 2

    snapshot = Gtk.Snapshot()

    def draw(dx, dy, rgb):
        snapshot.save()
        snapshot.translate(Graphene.Point().init(left + dx, top + dy))
        snapshot.scale(sx, sy)
        snapshot.translate(Graphene.Point().init(-ink.x, -ink.y))
        snapshot.append_layout(layout, _rgba(rgb))
        snapshot.restore()

    for dx in (-edge, 0, edge):
        for dy in (-edge, 0, edge):
            if dx or dy:
                draw(dx, dy, outline)
    draw(0, 0, color)

    texture = renderer.render_texture(
        snapshot.to_node(), Graphene.Rect().init(0, 0, size, size))
    downloader = Gdk.TextureDownloader.new(texture)
    downloader.set_format(Gdk.MemoryFormat.A8R8G8B8)
    data, stride = downloader.download_bytes()
    data = data.get_data()
    return size, size, b''.join(
        data[y * stride:y * stride + size * 4] for y in range(size))


def pixmaps(percent, charging, low_at, dark=True):
    palette = DARK if dark else LIGHT
    color = color_for(percent, charging, low_at, palette)
    # The software renderer: no window or GPU needed for a few tiny images.
    renderer = Gsk.CairoRenderer()
    renderer.realize(None)
    try:
        return [pixmap(renderer, percent, size, color, palette['outline'])
                for size in SIZES]
    finally:
        renderer.unrealize()
