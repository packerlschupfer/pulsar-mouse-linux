"""Does the window actually build? (PR #36)

CI runs on Ubuntu 24.04, whose libadwaita is 1.5, and the only GUI check
was an import - so Adw.ButtonRow, which arrived in 1.6, passed CI and then
failed at page-build time on the distro CI itself runs.  @bluesceada hit it.

Both branches of _button_row() are built here whatever this machine has, so
the 1.5 path is covered on a 1.7 box and the other way round.  Needs a
display: CI runs the suite under xvfb-run.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

try:
    import gi
    gi.require_version('Gtk', '4.0')
    gi.require_version('Adw', '1')
    from gi.repository import Adw, Gio, GLib, Gtk
    _HAVE_DISPLAY = Gtk.init_check()
    if _HAVE_DISPLAY:
        Adw.init()
        from pulsar_mouse import gui
except (ImportError, ValueError):            # no GTK 4 / libadwaita here
    _HAVE_DISPLAY = False

from pulsar_mouse.drivers.x2a import PulsarX2A

TOOLS_ROWS = ['Test Input', 'Export Profile to JSON',
              'Import Profile from JSON',
              'Low Battery Warning', 'Threshold',
              'Keep the warning until I dismiss it',
              'Battery Percentage in Tray']


class StubX2A(PulsarX2A):
    """Answers every request with zeros, so a read pass cannot raise."""

    def open(self):
        self._dev = object()

    def close(self):
        self._dev = None

    def find_hidraw(self, root='/sys/class/hidraw'):
        return None

    def _set_report(self, data):
        self._last = bytes(data)

    def _get_report(self):
        rsp = bytearray(self.capabilities.report_size)
        rsp[0] = 0x01
        rsp[1:4] = self._last[1:4]
        rsp[6] = self._last[6]
        return bytes(rsp)


def titles(widget, found=None):
    """Every row title under `widget`, in tree order."""
    found = [] if found is None else found
    if isinstance(widget, Adw.PreferencesRow):
        found.append(widget.get_title())
    child = widget.get_first_child()
    while child is not None:
        titles(child, found)
        child = child.get_next_sibling()
    return found


@unittest.skipUnless(_HAVE_DISPLAY, 'needs a display (run under xvfb-run)')
class WindowBuildTests(unittest.TestCase):
    def build(self):
        win = gui.MainWindow(device=StubX2A())
        self.addCleanup(win._stop_listeners)
        return win

    def test_every_page_in_the_sidebar_exists(self):
        win = self.build()
        for name, _label, _icon in win._nav_pages:
            self.assertIsNotNone(win._view_stack.get_child_by_name(name), name)

    def test_the_tools_page_has_its_buttons(self):
        win = self.build()
        found = titles(win._view_stack.get_child_by_name('tools'))
        for title in TOOLS_ROWS:
            self.assertIn(title, found)

    def test_the_low_battery_rows_write_the_config(self):
        # A temp path: building the window must not create the user's file,
        # and the rows must write the one they are given.
        from pulsar_mouse import config
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'config.json')
            with patch.object(config, 'CONFIG_PATH', path):
                win = self.build()
                self.assertFalse(os.path.exists(path))
                self.assertFalse(win._low_battery_notify_row.get_active())
                self.assertFalse(win._low_battery_percent_row.get_sensitive())
                self.assertFalse(win._low_battery_resident_row.get_sensitive())
                win._low_battery_notify_row.set_active(True)
                self.assertTrue(win._low_battery_percent_row.get_sensitive())
                win._low_battery_percent_row.set_value(35)
                win._low_battery_resident_row.set_active(True)
                with open(path) as f:
                    saved = json.load(f)
        self.assertEqual(saved, {
            'low_battery_notify': True,
            'low_battery_percent': 35,
            'low_battery_resident': True,
        })

    def test_the_tray_percent_row_writes_the_config(self):
        from pulsar_mouse import config
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'config.json')
            with patch.object(config, 'CONFIG_PATH', path):
                win = self.build()
                self.assertFalse(os.path.exists(path))
                win._tray_percent_row.set_active(True)
                self.assertTrue(config.load(path)['tray_percent'])

    def test_start_in_tray_follows_the_config_into_the_login_file(self):
        # The flag is read back from the config when the desktop file is
        # written. Turning Start on Login on after Start in Tray was saved
        # has to include it, and turning Start in Tray on while the file
        # already exists has to rewrite that file.
        from pulsar_mouse import config
        with tempfile.TemporaryDirectory() as tmp:
            desktop = os.path.join(tmp, 'pulsar-mouse.desktop')
            path = os.path.join(tmp, 'config.json')
            plain = gui.MainWindow._AUTOSTART_CONTENT.format(
                exec='pulsar-mouse-gui')
            flagged = gui.MainWindow._AUTOSTART_CONTENT.format(
                exec='pulsar-mouse-gui --start-in-tray')
            with patch.object(config, 'CONFIG_PATH', path), \
                 patch.object(gui.MainWindow, '_AUTOSTART_PATH', desktop):
                win = self.build()
                self.assertFalse(os.path.exists(path))
                self.assertFalse(os.path.exists(desktop))
                self.assertFalse(win._start_in_tray_row.get_active())
                self.assertFalse(win._start_in_tray_row.get_sensitive())
                win._autostart_row.set_active(True)
                self.assertTrue(win._start_in_tray_row.get_sensitive())
                with open(desktop) as f:
                    self.assertEqual(f.read(), plain)
                win._start_in_tray_row.set_active(True)
                with open(desktop) as f:
                    self.assertEqual(f.read(), flagged)
                self.assertTrue(config.load(path)['start_in_tray'])
                win._start_in_tray_row.set_active(False)
                with open(desktop) as f:
                    self.assertEqual(f.read(), plain)
                win._start_in_tray_row.set_active(True)
                win._autostart_row.set_active(False)
                self.assertFalse(os.path.exists(desktop))
                self.assertFalse(win._start_in_tray_row.get_sensitive())
                self.assertTrue(config.load(path)['start_in_tray'])

                win2 = self.build()
                self.assertTrue(win2._start_in_tray_row.get_active())
                self.assertFalse(win2._start_in_tray_row.get_sensitive())
                win2._autostart_row.set_active(True)
                with open(desktop) as f:
                    self.assertEqual(f.read(), flagged)

    def test_the_option_marks_only_this_process(self):
        app = self._app_that_does_not_run()
        empty = GLib.VariantDict.new()
        self.assertEqual(app._on_local_options(app, empty), -1)
        self.assertFalse(app._start_in_tray)
        opts = GLib.VariantDict.new()
        opts.insert_value('start-in-tray', GLib.Variant('b', True))
        self.assertEqual(app._on_local_options(app, opts), -1)
        self.assertTrue(app._start_in_tray)

    def test_help_lists_the_option_and_an_unknown_one_still_fails(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = os.environ.copy()
        # Prepend: replacing it drops whatever already put pygobject on the
        # path, which on NixOS is PYTHONPATH itself, so the child could not
        # import gi and this test failed there and nowhere else (@keasbeexd).
        env['PYTHONPATH'] = os.pathsep.join(
            [os.path.join(root, 'src')]
            + ([env['PYTHONPATH']] if env.get('PYTHONPATH') else []))
        cmd = [sys.executable, '-m', 'pulsar_mouse.gui']
        help_proc = subprocess.run(
            cmd + ['--help'], capture_output=True, text=True,
            env=env, timeout=20, check=False)
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        self.assertIn('--start-in-tray', help_proc.stdout)
        bad = subprocess.run(
            cmd + ['--no-such-option'], capture_output=True, text=True,
            env=env, timeout=20, check=False)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn('Unknown option', bad.stderr)

    def test_the_first_activation_skips_the_window(self):
        app = self._app_that_does_not_run()
        device = object()
        seen = []
        app._start_in_tray = True
        app._find_or_create_device = lambda: device
        app._follow_device_swap = lambda *_a: None
        app._build_tray = lambda found: seen.append(found) or True
        app._open_main_window = lambda found: seen.append('window')
        app.hold = lambda: None
        app.get_windows = lambda: []
        app._on_activate(app)
        self.assertEqual(seen, [device])
        self.assertFalse(app._start_in_tray)
        self.assertTrue(app._open_window_if_no_tray)
        app._on_activate(app)
        self.assertEqual(seen, [device, 'window'])

    def test_no_mouse_still_opens_the_window(self):
        app = self._app_that_does_not_run()
        seen = []
        app._start_in_tray = True
        app._find_or_create_device = lambda: None
        app._follow_device_swap = lambda *_a: None
        app._build_tray = lambda found: seen.append('tray')
        app._open_main_window = lambda found: seen.append(found)
        app.hold = lambda: None
        app.get_windows = lambda: []
        app._on_activate(app)
        self.assertEqual(seen, [None])
        self.assertFalse(app._open_window_if_no_tray)

    def test_no_session_bus_still_reads_the_mouse(self):
        app = self._app_that_does_not_run()
        scheduled = []

        def fake_add(interval, fn, *args):
            scheduled.append((interval, fn, args))
            return 1

        def no_bus(*_args, **_kwargs):
            try:
                GLib.file_get_contents('/no/such/pulsar-mouse-bus')
            except GLib.Error as err:
                raise err

        with patch.object(GLib, 'timeout_add', fake_add), \
             patch.object(Gio, 'bus_get_sync', no_bus):
            self.assertFalse(app._build_tray(object()))
        self.assertIsNone(app._sni)
        self.assertTrue(app._no_session_bus)
        self.assertEqual(scheduled, [(500, app._start_tray_updates, ())])

        # A later start must not try the bus again, and the window opens.
        device = object()
        opened = []
        calls = []
        app._start_in_tray = True
        app._find_or_create_device = lambda: device
        app._follow_device_swap = lambda *_a: None
        app.hold = lambda: None
        app.get_windows = lambda: []
        app._build_tray = lambda found: calls.append(found)
        app._open_main_window = lambda found: opened.append(found)
        app._on_activate(app)
        self.assertEqual(calls, [])
        self.assertEqual(opened, [device])

    def test_a_battery_reading_needs_no_tray_row(self):
        app = self._app_that_does_not_run()
        with tempfile.TemporaryDirectory() as tmp:
            app._BATTERY_STATE_PATH = os.path.join(tmp, 'battery.json')
            app._set_battery_label({
                'battery_percent': 65,
                'power_connected': False,
            })
        self.assertEqual(app._battery_text, 'Battery: 65%')
        self.assertIsNone(app._battery_item)

    def test_no_tray_host_opens_the_window_after_the_wait(self):
        app = self._app_that_does_not_run()
        opened = []
        app._open_main_window = lambda device: opened.append(device)
        app._device = 'mouse'
        app.get_windows = lambda: []
        app._tray_host_present = lambda: False
        scheduled = []

        def fake_add(interval, fn, *args):
            scheduled.append((interval, fn, args))
            return 1

        with patch.object(GLib, 'timeout_add', fake_add):
            self.assertFalse(app._await_tray_host(app._TRAY_WAIT_TRIES))
        self.assertEqual(opened, [])
        self.assertEqual(scheduled, [(
            app._TRAY_WAIT_MS, app._await_tray_host,
            (app._TRAY_WAIT_TRIES - 1,))])
        self.assertFalse(app._await_tray_host(1))
        self.assertEqual(opened, ['mouse'])

    def test_a_tray_host_or_an_open_window_ends_the_wait(self):
        app = self._app_that_does_not_run()
        opened = []
        app._open_main_window = lambda device: opened.append(device)
        app._tray_host_present = lambda: True
        app.get_windows = lambda: []
        self.assertFalse(app._await_tray_host(1))
        app.get_windows = lambda: [object()]
        app._tray_host_present = lambda: False
        self.assertFalse(app._await_tray_host(1))
        self.assertEqual(opened, [])

    def _app_that_does_not_run(self):
        app = gui.PulsarMouseApp()
        self.addCleanup(app.quit)
        return app

    def test_it_builds_the_way_libadwaita_1_5_would(self):
        # No Adw.ButtonRow before 1.6, which is what Ubuntu 24.04 has.
        real = gui._button_row
        gui._button_row = lambda: Adw.ActionRow(activatable=True)
        try:
            found = titles(self.build()._view_stack.get_child_by_name('tools'))
        finally:
            gui._button_row = real
        for title in TOOLS_ROWS:
            self.assertIn(title, found)

    def test_the_rows_this_mouse_has_are_all_there(self):
        win = self.build()
        found = titles(win._view_stack.get_child_by_name('customize'))
        for label in StubX2A.capabilities.button_labels.values():
            self.assertIn(label, found)


@unittest.skipUnless(_HAVE_DISPLAY, 'needs a display (run under xvfb-run)')
class WindowChromeTests(unittest.TestCase):
    """Where the app's name goes and where the mouse's does (#46).

    The mouse used to be named twice - the window title, which on KDE is
    the taskbar and alt-tab text, and the content page's title, which is
    what the header bar actually draws.  The window title is the app's name
    now, so that page title is the only place the chrome names the mouse:
    these pin both halves, because deleting either is a silent loss.
    """

    def build(self):
        win = gui.MainWindow(device=StubX2A())
        self.addCleanup(win._stop_listeners)
        return win

    def pages(self, win):
        split = win.get_content()
        return split.get_sidebar(), split.get_content()

    def header_label(self, page):
        """The text libadwaita draws in that page's header bar."""
        found = []

        def walk(w):
            if isinstance(w, Adw.HeaderBar):
                self.assertIsNone(w.get_title_widget(),
                                  'a title widget would hide the page title')
                self.assertTrue(w.get_show_title())
                found.append(page.get_title())
                return
            child = w.get_first_child()
            while child is not None:
                walk(child)
                child = child.get_next_sibling()

        walk(page.get_child())
        self.assertTrue(found, 'no header bar under that page')
        return found[0]

    def test_the_window_title_is_the_app_not_the_mouse(self):
        win = self.build()
        self.assertEqual(win.get_title(), gui.APP_SHORT_NAME)
        self.assertNotEqual(win.get_title(), StubX2A.capabilities.name)

    def test_the_header_bar_is_where_the_mouse_is_named(self):
        win = self.build()
        _sidebar, content = self.pages(win)
        self.assertEqual(content.get_title(), StubX2A.capabilities.name)
        self.assertEqual(self.header_label(content),
                         StubX2A.capabilities.name)

    def test_the_sidebar_carries_the_app_name(self):
        win = self.build()
        sidebar, _content = self.pages(win)
        self.assertEqual(sidebar.get_title(), gui.APP_SHORT_NAME)

    def test_the_short_name_is_not_spelled_out_three_times(self):
        # It was a literal in the window title, the sidebar page and the
        # notification app-name before #46's follow-up.  Counted rather
        # than searched for: one occurrence is the constant's own
        # definition, and assertNotIn on a 200 KB source prints all of it.
        lines = [l.strip() for l in open(gui.__file__)
                 if "'Pulsar Mouse'" in l and not l.lstrip().startswith('#')]
        self.assertEqual(lines, ["APP_SHORT_NAME = 'Pulsar Mouse'"])

    def test_a_rename_moves_the_mouse_name_and_leaves_the_window_alone(self):
        from dataclasses import replace
        win = self.build()
        # _capabilities_changed() defers to a GLib timeout while a read is
        # in flight, and the build above started one - without these the
        # rebuild simply never happens here and the test proves nothing.
        win._reload_in_flight = False
        win._reload = lambda *_a: None
        renamed = replace(StubX2A.capabilities, name='Pulsar X3 LHD Wireless')
        with patch.object(type(win._device), 'capabilities', renamed):
            self.assertFalse(win._capabilities_changed())
        self.assertEqual(win._caps.name, 'Pulsar X3 LHD Wireless')
        self.assertEqual(win.get_title(), gui.APP_SHORT_NAME)
        _sidebar, content = self.pages(win)
        self.assertEqual(self.header_label(content), 'Pulsar X3 LHD Wireless')


@unittest.skipUnless(_HAVE_DISPLAY, 'needs a display (run under xvfb-run)')
class TurboRowTests(unittest.TestCase):
    """Pulsar's own figure for Turbo Mode, shown only where they claim it.

    Their support article lists it as beta for "CrazyLight, TenZ, and X2F".
    This app also exposes the 0xB5 register on the Feinmann Noctua, which is
    in none of those lines - the register was seen round-tripping in a
    capture of that mouse, which says the byte exists and nothing about what
    the sensor does.  So a mouse gaining has_turbo must not inherit the
    claim, which is what this pins.
    """

    FIGURE = '20,000 FPS'

    def turbo_row(self, name):
        class Stub(StubX2A):
            capabilities = replace(StubX2A.capabilities,
                                   name=name, has_turbo=True)

        win = gui.MainWindow(device=Stub())
        self.addCleanup(win._stop_listeners)
        self.assertIsNotNone(win._turbo_row, name)
        return win._turbo_row

    def test_the_mice_pulsar_claims_it_for_get_the_figure(self):
        for name in ('Pulsar X2 CrazyLight Wireless',
                     'Pulsar X3 LHD CrazyLight Medium Wired'):
            row = self.turbo_row(name)
            self.assertIn(self.FIGURE, row.get_subtitle(), name)
            self.assertIn('Pulsar', row.get_subtitle(), name)

    def test_a_mouse_they_do_not_claim_it_for_does_not(self):
        row = self.turbo_row('Feinmann F01 Noctua Edition Wired')
        self.assertNotIn(self.FIGURE, row.get_subtitle())
        self.assertIn('not been measured', row.get_subtitle())

    def test_the_row_is_absent_without_the_register(self):
        win = gui.MainWindow(device=StubX2A())
        self.addCleanup(win._stop_listeners)
        self.assertFalse(StubX2A.capabilities.has_turbo)
        self.assertIsNone(win._turbo_row)

    def test_every_driver_that_has_it_lands_on_one_side_or_the_other(self):
        # Not a restatement of the condition: it asserts that each real
        # driver wearing has_turbo today gets the wording its model earns.
        from pulsar_mouse.drivers import discover_all
        claimed = ('crazylight', 'tenz', 'x2f')
        seen = 0
        for cls in discover_all().values():
            caps = cls.capabilities
            if not caps.has_turbo:
                continue
            seen += 1
            flat = caps.name.lower().replace(' ', '')
            row = self.turbo_row(caps.name)
            if any(w in flat for w in claimed):
                self.assertIn(self.FIGURE, row.get_subtitle(), caps.name)
            else:
                self.assertNotIn(self.FIGURE, row.get_subtitle(), caps.name)
        self.assertEqual(seen, 5, 'drivers with has_turbo changed')


class _FakeBusConn:
    """Just enough connection to see which signals an SNI emits."""

    def __init__(self):
        self.signals = []

    def emit_signal(self, _dest, _path, _iface, name, *_args):
        self.signals.append(name)


class _SyncThread:
    """threading.Thread whose target runs on the spot, so a test can read
    what a background read queued without waiting for it."""

    def __init__(self, target=None, daemon=None, **_kw):
        self._target = target

    def start(self):
        self._target()


@unittest.skipUnless(_HAVE_DISPLAY, 'needs a display (run under xvfb-run)')
class TrayTitleTests(unittest.TestCase):
    # An X3 LHD CrazyLight behind the shared 5406 dongle is found as the
    # X2 CrazyLight and only named after it has been opened and asked
    # (refine_capabilities) - which is after the tray is built, so the
    # tray's title is the one thing in the app that used to never catch up.

    def sni(self, title='Pulsar X2 CrazyLight Wireless'):
        return gui._StatusNotifierItem('pulsar-mouse', 'input-mouse', title)

    def test_the_same_title_announces_nothing_and_a_new_one_announces_both(self):
        sni = self.sni()
        conn = _FakeBusConn()
        sni._conn, sni._obj_id = conn, 1
        sni.set_title('Pulsar X2 CrazyLight Wireless')
        self.assertEqual(conn.signals, [])
        sni.set_title('Pulsar X3 LHD CrazyLight Medium Wireless')
        self.assertEqual(conn.signals, ['NewTitle', 'NewToolTip'])
        # The ToolTip property carries the title as its own field, so a
        # host that only re-reads that still shows the new name.
        tip = sni._on_get_prop(None, None, None, None, 'ToolTip').unpack()
        self.assertEqual(tip[2], 'Pulsar X3 LHD CrazyLight Medium Wireless')

    def test_the_tray_registers_again_each_time_the_watcher_comes_back(self):
        # A restarted shell starts a new StatusNotifierWatcher that knows
        # no items; the app has to say it is there again, every time.
        class Conn:
            def __init__(self):
                self.calls = []

            def register_object(self, *_a):
                return 1

            def call(self, _dest, _path, _iface, method, args, *_rest):
                self.calls.append((method, args.unpack()))

        watches = []
        real = (gui.Gio.bus_own_name_on_connection,
                gui.Gio.bus_watch_name_on_connection)
        gui.Gio.bus_own_name_on_connection = lambda *_a: 1
        gui.Gio.bus_watch_name_on_connection = (
            lambda _conn, name, _flags, appeared, vanished:
            watches.append((name, appeared)) or 1)
        try:
            sni, conn = self.sni(), Conn()
            sni.start(conn)
        finally:
            (gui.Gio.bus_own_name_on_connection,
             gui.Gio.bus_watch_name_on_connection) = real
        self.assertEqual([w[0] for w in watches],
                         ['org.kde.StatusNotifierWatcher'])
        appeared = watches[0][1]
        appeared(conn, 'org.kde.StatusNotifierWatcher', ':1.1')
        appeared(conn, 'org.kde.StatusNotifierWatcher', ':1.2')
        svc = f'org.kde.StatusNotifierItem-{os.getpid()}-1'
        self.assertEqual(conn.calls, [('RegisterStatusNotifierItem', (svc,))] * 2)

    def test_a_rename_reaches_the_tray(self):
        app = self._app_that_does_not_run()
        sni = self.sni()
        app._sni = sni
        app._device = StubX2A()
        app._sync_tray_title()
        self.assertEqual(sni._title, StubX2A.capabilities.name)

    def test_a_rename_with_nothing_to_update_is_nothing(self):
        app = self._app_that_does_not_run()
        app._sni = None
        app._device = StubX2A()
        app._sync_tray_title()          # no tray, no session bus: no crash
        app._sni = self.sni()
        app._device = None
        app._sync_tray_title()          # tray up, mouse gone: leave it be

    def test_a_rename_also_rebuilds_an_open_window(self):
        app = self._app_that_does_not_run()
        sni = self.sni()
        app._sni = sni
        app._device = StubX2A()
        asked = []
        app._win = type('_Win', (), {
            '_capabilities_changed': lambda self: asked.append('rebuilt'),
        })()
        app.get_windows = lambda: [app._win]
        self.assertFalse(app._capabilities_renamed())
        self.assertEqual(sni._title, StubX2A.capabilities.name)
        self.assertEqual(asked, ['rebuilt'])
        # No window (start in tray): the title still moves, nothing else.
        asked.clear()
        app.get_windows = lambda: []
        self.assertFalse(app._capabilities_renamed())
        self.assertEqual(asked, [])

    def test_the_tray_asks_which_mouse_it_is_with_no_window_around(self):
        # Start in tray: no window is ever opened, so nothing else would
        # ever call refine_capabilities() - the title stayed the family's
        # ("Pulsar X2 CrazyLight Wireless") for the life of the session.
        app = self._app_that_does_not_run()
        sni = self.sni()
        app._sni = sni
        queued = []

        class Mouse:
            capabilities = StubX2A.capabilities
            opened = 0

            def open(self):
                Mouse.opened += 1

            def close(self):
                pass

            def get_polling_rate(self):
                return 1000

            def get_active_profile(self):
                return 1

            def get_dpi_stages(self, profile):
                return {'stages': [(800, 0)], 'active': 1}

            def refine_capabilities(self):
                self.capabilities = replace(
                    self.capabilities,
                    name='Pulsar X3 LHD CrazyLight Medium Wired')
                return True

        app._device = Mouse()
        with patch.object(GLib, 'idle_add',
                          lambda fn, *args: queued.append((fn, args)) or 1), \
                patch('pulsar_mouse.gui.threading.Thread', _SyncThread):
            app._read_initial_state()
        self.assertEqual(Mouse.opened, 1)
        renamed = [fn for fn, _a in queued
                   if fn == app._capabilities_renamed]
        self.assertEqual(len(renamed), 1, 'the rename was not passed on')
        renamed[0]()
        self.assertEqual(sni._title, 'Pulsar X3 LHD CrazyLight Medium Wired')

    def _app_that_does_not_run(self):
        app = gui.PulsarMouseApp()
        self.addCleanup(app.quit)
        return app


if __name__ == '__main__':
    unittest.main()
