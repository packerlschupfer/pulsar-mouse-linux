"""The percentage icon.  Text layout needs a display: run under xvfb-run."""

import unittest

try:
    import gi
    gi.require_version('Gtk', '4.0')
    from gi.repository import Gtk
    _HAVE_DISPLAY = Gtk.init_check()
    if _HAVE_DISPLAY:
        from pulsar_mouse import tray_icon
except (ImportError, ValueError):            # no GTK 4 here
    _HAVE_DISPLAY = False


def opaque(entry):
    """The fully opaque colors in one pixmap."""
    _w, _h, data = entry
    return {tuple(data[i + 1:i + 4])
            for i in range(0, len(data), 4) if data[i] == 255}


@unittest.skipUnless(_HAVE_DISPLAY, 'needs a display (run under xvfb-run)')
class TrayIconTests(unittest.TestCase):
    def draw(self, percent):
        return tray_icon.pixmaps(percent, False, 20)

    def test_every_size_is_argb32(self):
        for percent in (0, 7, 42, 100):
            got = self.draw(percent)
            self.assertEqual([w for w, _h, _d in got], list(tray_icon.SIZES))
            for width, height, data in got:
                self.assertEqual(len(data), width * height * 4)
                self.assertEqual(data[0], 0)        # a transparent corner

    def test_different_readings_draw_differently(self):
        drawn = {self.draw(p)[0][2] for p in (1, 7, 18, 81, 88, 100)}
        self.assertEqual(len(drawn), 6)

    def test_an_out_of_range_reading_is_clamped(self):
        self.assertEqual(self.draw(130), self.draw(100))

    def test_the_color_follows_charging_the_threshold_and_the_theme(self):
        for dark, palette in ((True, tray_icon.DARK), (False, tray_icon.LIGHT)):
            for percent, charging, name in ((80, False, 'normal'),
                                            (20, False, 'low'),
                                            (5, True, 'charging')):
                got = tray_icon.pixmaps(percent, charging, 20, dark)[-1]
                self.assertIn(palette[name], opaque(got))
