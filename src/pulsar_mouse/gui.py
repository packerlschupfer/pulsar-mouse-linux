#!/usr/bin/env python3
"""
pulsar-mouse-gui — GTK4/libadwaita settings GUI + system-tray applet
                    for Pulsar gaming mice.

Run directly:
    python3 -m pulsar_mouse.gui

Single-instance: a second launch will focus the existing window.
--start-in-tray brings the tray up and leaves the window closed.  Start
in Tray writes that into the login desktop file.
The system-tray icon requires the GNOME AppIndicator extension:
    sudo apt install gnome-shell-extension-appindicator
    gnome-extensions enable appindicatorsupport@rgcjonas.gmail.com
"""

import sys
import os
import json
import re
import select
import struct
import threading
import time

import gi

# Exits rather than letting the ValueError through, which is unusual for an
# import and deliberate: this module is an application entry point, not a
# library, and the traceback it raised instead ("Namespace Gtk not available")
# says nothing about what to install.  The AppImage bundles only the app and
# pyusb and uses the system's GTK by design, so this is the first thing
# someone sees when they run it on a machine without it.
try:
    gi.require_version('Gtk', '4.0')
    gi.require_version('Adw', '1')
    gi.require_version('Dbusmenu', '0.4')
except ValueError as missing:
    raise SystemExit(
        f"{missing}\n\n"
        "The GUI needs GTK 4, libadwaita and the Dbusmenu bindings, and this\n"
        "system doesn't have all of them:\n\n"
        "  Debian/Ubuntu  sudo apt install python3-gi gir1.2-gtk-4.0 "
        "gir1.2-adw-1 gir1.2-dbusmenu-glib-0.4\n"
        "  Arch           sudo pacman -S python-gobject gtk4 libadwaita "
        "libdbusmenu-glib\n"
        # libdbusmenu, not libdbusmenu-glib: that is the Debian/Arch name and
        # dnf answers "No match for argument" for it.  Checked on fedora:44 -
        # /usr/lib64/girepository-1.0/Dbusmenu-0.4.typelib comes from
        # libdbusmenu there (#49).
        "  Fedora         sudo dnf install python3-gobject gtk4 libadwaita "
        "libdbusmenu\n"
        # openSUSE splits every typelib into its own package, which is the
        # whole of #49: libadwaita and gtk4 can be installed and the GUI
        # still cannot find them.  python3-gobject is not a package name
        # there either, but zypper resolves it by capability.
        "  openSUSE       sudo zypper install python3-gobject "
        "typelib-1_0-Gtk-4_0 typelib-1_0-Adw-1 "
        "typelib-1_0-Dbusmenu-0_4\n\n"
        "The CLI needs none of them: run pulsar-mouse, or the AppImage with "
        "--cli."
    ) from missing
from gi.repository import Gtk, Adw, GLib, Gio, Gdk, Dbusmenu

from pulsar_mouse import (find_device, scan_devices, device_present,
                          find_sibling, remember_connected_mouse, __version__)
from pulsar_mouse.config import (
    LOW_BATTERY_PERCENT_MAX, LOW_BATTERY_PERCENT_MIN, LOW_BATTERY_PERCENT_STEP,
    autostart_command, load as load_settings, save as save_settings)
from pulsar_mouse.low_battery import (
    NOTIFICATION_IMAGE, latch_released, notification_hints,
    notification_timeout, should_notify, warning_body, warning_summary)
from pulsar_mouse import tray_icon


def _power_saving_supported(device) -> bool:
    """Whether to show the power-saving / auto-sleep control for this mouse."""
    return (hasattr(device, 'set_power_saving_timeout')
            and device.capabilities.power_saving_range is not None)


def _describe_seconds(seconds: int) -> str:
    return f'{seconds // 60} min' if seconds >= 60 and seconds % 60 == 0 else f'{seconds} sec'


def _reports_events(device) -> bool:
    """Does this driver implement hidraw event reporting at all?

    Asks whether the driver declares an interface for them, not whether
    find_hidraw() currently returns a path.  Calling it is the wrong test at
    startup: claiming the config interface makes the kernel drop its hidraw
    node, and on the Nordic family that interface is the one carrying the
    events - so the tray's own first read reliably hides the node for as long
    as it runs.  A listener that called find_hidraw() once and gave up on None
    therefore lost the race and never started, which showed up as DPI-button
    presses doing nothing until the window was reloaded by hand.

    The built-in drivers declare _HIDRAW_INTERFACE and inherit find_hidraw()
    from PulsarDevice, so an override check alone is False for every one of
    them.  It stays for plugin drivers that still bring their own.
    """
    return (device._HIDRAW_INTERFACE is not None
            or type(device).find_hidraw is not PulsarDevice.find_hidraw)


def _is_wireless(device) -> bool:
    """Whether the device talks to the host over RF.

    Drivers can declare it (DeviceCapabilities.wireless).  Otherwise fall
    back to the original signal - only wireless drivers implemented
    get_power() - which stopped holding once a wired mouse could report its
    battery while charging.  Battery and "is wireless" are separate
    questions now: gate battery rows on get_power(), and connection type
    and RF signal quality on this.
    """
    declared = device.capabilities.wireless
    if declared is not None:
        return declared
    return hasattr(device, 'get_power')
from pulsar_mouse.base import PulsarDevice, DeviceCapabilities
from pulsar_mouse.drivers import discover_all
from pulsar_mouse.hid import (
    describe_button, parse_button_function,
    MOUSE_ACTIONS, SCROLL_ACTIONS, DPI_ACTIONS, PROFILE_ACTIONS,
    MEDIA_CODES, HID_MODS, HID_KEYS, XCLICK_ALIASES,
)

APP_ID = 'io.github.packerlschupfer.PulsarMouse'
# Display name of the application itself, as distinct from caps.name (the
# connected mouse's model). Used for the Home tab's heading under the logo.
APP_NAME = 'Pulsar Mouse Linux'
# The shorter name, for the chrome: the window title (which on KDE is the
# taskbar and alt-tab text), the sidebar page, and the name the notification
# daemon shows.  Deliberately a constant rather than the three literals it
# replaced, which could drift apart.
#
# It is *not* APP_NAME, and nobody has decided whether it should be: the
# Home page's heading says "Pulsar Mouse Linux" while the window says
# "Pulsar Mouse".  Left as it was found rather than quietly unified -
# changing either is a visible change to the app's own name.
APP_SHORT_NAME = 'Pulsar Mouse'

# Serialises all USB open/close operations so the tray and window don't collide.
_USB_LOCK = threading.Lock()

# Minimum time between forwarded signal_percent hidraw events (the device
# pushes these at ~1Hz - that's overkill for a status readout, so both the
# Home page and the tray throttle down to this).
_SIGNAL_UPDATE_INTERVAL = 20.0

# How often a report arriving is allowed to mean "the mouse is awake" - see
# PulsarMouseApp._hidraw_listener().  The window it tells has its own, longer
# floor on actually reloading; this one only keeps the input stream on that
# node from queueing an idle callback per report.
_ALIVE_SIGNAL_INTERVAL = 1.0

# How long to let device-initiated events settle before reading the value
# back.  Reading claims the config interface, and on the Nordic family that
# is the interface the events arrive on - so the read blinds the listener for
# as long as it takes the kernel to give the hidraw node back.  Reading once
# per press meant a second press inside that window was never seen at all:
# two quick presses from stage 1 left the tray reporting stage 2 while the
# mouse sat on 3.  Waiting for the burst to end keeps the node alive for
# every press in it and then reads once, which is also fewer USB round-trips
# than one read per press.  Long enough for a double-tap, short enough that
# a single press still feels immediate.
_EVENT_COALESCE_MS = 300

# How long the event listener waits before looking for its hidraw node
# again.  It is gone for as long as something holds the config interface, so
# this is the tail of the window in which a press can still be missed - keep
# it short, since finding the node is a couple of cheap sysfs reads.
_NODE_WAIT = 0.3

# How long the event listener keeps looking for a swap after its own device
# leaves the bus, and how often - see
# PulsarMouseApp._swap_check_on_absence().  Long enough to cover a cable
# going into the socket the dongle just came out of.
_SWAP_WATCH_WINDOW = 10.0
_SWAP_WATCH_INTERVAL = 1.0

# And how often after that, for as long as it stays away.  It used to stop
# at the window, which assumed the other half arrives within seconds of the
# first one leaving or not at all: @dbergPROTAKT took the Areson's dongle
# out, plugged the cable in at a human pace, and waited ~70 s for the app to
# follow - the minute timer, because the watch had already given up (#13).
# A swap is one plug in each hand; there is no reason it has to be quick.
#
# Both numbers are floors, not periods: the check only runs when the
# listener wakes, and it sleeps _NODE_WAIT then _ABSENT_WAIT between looks,
# so each interval rounds up to the next wake.  @f-o-o-g-s timed the checks
# landing every 1.2 s inside the window and every 6.0 s after it, which
# makes 6 s the worst case for noticing a slow swap (#21).
_SWAP_SETTLED_INTERVAL = 5.0

# How long the listener waits between looks once its device has been off the
# bus for longer than that window.  Still checking, just not as often: the
# 0.3 s node wait globs sysfs three times a second for as long as the mouse
# is in a drawer, and nothing is arriving that fast.
_ABSENT_WAIT = 2.0

# How many goes the read done on adoption gets in all - the first plus two
# more, spaced by PulsarMouseApp._READ_RETRY_DELAY.  See the outer except in
# _read_initial_state().
_INITIAL_READ_TRIES = 3


def _button_row():
    """A row that looks and behaves like a button.

    Adw.ButtonRow is libadwaita 1.6; Ubuntu 24.04 LTS ships 1.5, where
    building a page that used one raised AttributeError and the window never
    appeared (@bluesceada, PR #36).  An activatable ActionRow carries the
    same title and emits the same "activated" signal - it is what the
    button-remap rows in this file have always used - and only looks
    different, so the fallback costs nothing but the button styling.

    ButtonRow is the only API here newer than 1.5: SpinRow, SwitchRow,
    ToolbarView and NavigationSplitView are 1.4, Banner 1.3, AlertDialog
    1.5, the rest 1.0.  tests/test_gui_builds.py builds the window both
    ways so that stays true.
    """
    if hasattr(Adw, 'ButtonRow'):
        return Adw.ButtonRow()
    return Adw.ActionRow(activatable=True)


def _dont_edit_on_scroll(widget):
    """Stop a stray wheel turn over `widget` from changing its value.

    Gtk.Scale takes the wheel as a value change, so scrolling a settings
    page with the pointer over a slider silently moves it - and Apply
    writes everything pending, so the next Apply sends the mouse a value
    nobody chose.  Reported on Discord (2026-10-13: "scrolling on top of
    the debounce slider changed the values"), and it is how this
    maintainer's own X2A came to sit at 13 ms debounce.

    The controller runs in the capture phase, so it sees the event before
    the widget does.  It hands the scroll to the enclosing page rather
    than swallowing it: the wheel still scrolls, it just no longer edits.

    Sliders only.  Measured under Xvfb with real wheel events (xdotool),
    on a page holding a guarded and an unguarded copy of each widget:
    three notches over an unguarded Gtk.Scale moved it 5 -> 11, the
    guarded one held its value and the page scrolled instead, and an
    Adw.SpinRow ignored the wheel either way - GTK4's spin button does not
    edit on scroll, so rows built from one need nothing here.
    """
    ctrl = Gtk.EventControllerScroll(
        flags=Gtk.EventControllerScrollFlags.BOTH_AXES)
    ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    ctrl.connect('scroll', _scroll_enclosing_page)
    widget.add_controller(ctrl)


def _scroll_enclosing_page(ctrl, _dx, dy):
    """Scroll the page this widget sits on by hand, and claim the event."""
    page = ctrl.get_widget().get_ancestor(Gtk.ScrolledWindow)
    if page is not None:
        adj = page.get_vadjustment()
        # A wheel notch arrives as dy = +/-1.0, and a ScrolledWindow's own
        # step increment is still 0 before it has been sized.
        step = adj.get_step_increment() or max(adj.get_page_size() * 0.1, 40.0)
        adj.set_value(adj.get_value() + dy * step)   # clamps itself
    return True


def _connection_quality_label(pct):
    # Bands are this app's own estimate, not confirmed against Fusion's
    # exact thresholds - see feinmann8k.py's parse_hidraw_event() docstring
    # for how the underlying value was confirmed to mean signal quality at
    # all (a capture where moving the mouse away from the dongle dropped it
    # from ~90 to ~39).
    if pct >= 80:
        return 'Excellent'
    if pct >= 60:
        return 'Good'
    if pct >= 40:
        return 'Fair'
    if pct >= 20:
        return 'Weak'
    return 'Poor'


def _battery_icon_name(pct, charging):
    # Standard freedesktop/Adwaita battery icon levels - each has a
    # "-charging-" variant the icon theme provides, so charging just
    # inserts that segment rather than needing a separate icon set.
    if pct >= 90:
        level = 'full'
    elif pct >= 60:
        level = 'good'
    elif pct >= 30:
        level = 'low'
    elif pct >= 15:
        level = 'caution'
    else:
        level = 'empty'
    charging_part = '-charging' if charging else ''
    return f'battery-{level}{charging_part}-symbolic'


def _is_gnome_detected() -> bool:
    """Whether GNOME is the running desktop - the org.gnome.desktop.
    peripherals.mouse gsettings schema this app's OS-settings group reads/
    writes only meaningfully affects cursor behaviour under GNOME (Mutter/
    GNOME Shell), not other compositors like Hyprland/Sway, even though the
    schema itself may still be technically settable elsewhere."""
    desktop = (os.environ.get('XDG_CURRENT_DESKTOP', '') + ':' +
              os.environ.get('DESKTOP_SESSION', '')).lower()
    return 'gnome' in desktop


def _is_hyprland_detected() -> bool:
    """HYPRLAND_INSTANCE_SIGNATURE is set by Hyprland itself specifically
    (unlike XDG_CURRENT_DESKTOP, which some other compositors also set to
    misleading values) - it's the same variable hyprctl itself relies on
    to find the right instance, so it's the most direct signal available."""
    return bool(os.environ.get('HYPRLAND_INSTANCE_SIGNATURE'))


def _is_kde_detected() -> bool:
    """KDE_FULL_SESSION is set specifically by Plasma sessions; falls back
    to XDG_CURRENT_DESKTOP for setups that only set that."""
    if os.environ.get('KDE_FULL_SESSION'):
        return True
    desktop = os.environ.get('XDG_CURRENT_DESKTOP', '').lower()
    return 'kde' in desktop or 'plasma' in desktop


def _parse_svg_path(d: str) -> list[tuple]:
    """Parse an SVG path 'd' string into Cairo-ready segments.

    Only supports absolute M/L/C/Z commands with exactly one coordinate
    set per command token (no implicit repeats, no relative m/l/c) -
    that's the subset actual vector-editor exports (Illustrator/Figma/
    Inkscape "Export As SVG") produce, and all InputTestDialog's traced
    icon uses. Returns a list of ('move', x, y) / ('line', x, y) /
    ('curve', x1,y1,x2,y2,x3,y3) / ('close',) tuples.
    """
    segments = []
    for cmd, arg in re.findall(r'([MLCZ])([^MLCZ]*)', d):
        nums = [float(n) for n in re.findall(r'-?\d+\.?\d*', arg)]
        if cmd == 'M':
            segments.append(('move', nums[0], nums[1]))
        elif cmd == 'L':
            segments.append(('line', nums[0], nums[1]))
        elif cmd == 'C':
            segments.append(('curve', *nums[:6]))
        elif cmd == 'Z':
            segments.append(('close',))
    return segments


def _svg_path_bbox(segments: list[tuple]) -> tuple[float, float, float, float]:
    """(min_x, min_y, max_x, max_y) across every point in the segments,
    including curve control points (not just endpoints) so a bulging
    curve doesn't get clipped - slightly looser than the curve's true
    tight bbox, which is fine for fitting a diagram into a widget."""
    xs, ys = [], []
    for seg in segments:
        if seg[0] in ('move', 'line'):
            xs.append(seg[1]); ys.append(seg[2])
        elif seg[0] == 'curve':
            xs += [seg[1], seg[3], seg[5]]
            ys += [seg[2], seg[4], seg[6]]
    return min(xs), min(ys), max(xs), max(ys)


def _draw_svg_path(cr, segments: list[tuple], tx: float, ty: float,
                    sx: float, sy: float):
    """Replay parsed segments as Cairo calls, mapping each SVG-space
    point (x,y) to widget-space via (x*sx+tx, y*sy+ty)."""
    for seg in segments:
        if seg[0] == 'move':
            cr.move_to(seg[1] * sx + tx, seg[2] * sy + ty)
        elif seg[0] == 'line':
            cr.line_to(seg[1] * sx + tx, seg[2] * sy + ty)
        elif seg[0] == 'curve':
            cr.curve_to(seg[1] * sx + tx, seg[2] * sy + ty,
                        seg[3] * sx + tx, seg[4] * sy + ty,
                        seg[5] * sx + tx, seg[6] * sy + ty)
        elif seg[0] == 'close':
            cr.close_path()


_SNI_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category"     type="s" access="read"/>
    <property name="Id"           type="s" access="read"/>
    <property name="Title"        type="s" access="read"/>
    <property name="Status"       type="s" access="read"/>
    <property name="IconName"     type="s" access="read"/>
    <property name='IconPixmap' type='a(iiay)' access='read'/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="Menu"         type="o" access="read"/>
    <property name="ItemIsMenu"   type="b" access="read"/>
    <property name="ToolTip"      type="(sa(iiay)ss)" access="read"/>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewStatus"><arg type="s"/></signal>
    <signal name="NewToolTip"/>
    <signal name="XAyatanaNewLabel"><arg type="s"/><arg type="s"/></signal>
    <method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
  </interface>
</node>
"""


class _StatusNotifierItem:
    """Minimal StatusNotifierItem D-Bus service (no GTK3 dependency)."""

    _MENU_PATH = '/MenuBar'

    def __init__(self, app_id, icon_name, title):
        self._app_id    = app_id
        self._icon_name = icon_name
        self._pixmaps   = []
        self._title     = title
        self._label     = ''
        self._tooltip_text = ''
        self._conn      = None
        self._obj_id    = 0
        self._sni_server = None
        self._poll_items = {}
        self._on_activate = None

    def start(self, dbus_conn):
        self._conn = dbus_conn
        node  = Gio.DBusNodeInfo.new_for_xml(_SNI_XML)
        iface = node.lookup_interface('org.kde.StatusNotifierItem')
        self._obj_id = self._conn.register_object(
            '/StatusNotifierItem', iface,
            self._on_method, self._on_get_prop, None)
        svc = f'org.kde.StatusNotifierItem-{os.getpid()}-1'
        Gio.bus_own_name_on_connection(
            self._conn, svc, Gio.BusNameOwnerFlags.NONE, None, None)
        # A watcher forgets every item when it goes away, and the shell or
        # bar that runs it restarts without the app knowing (a rebuild, a
        # crash, a theme reload).  The app would then run on with no tray
        # icon until it was started again.  Watching the name registers now
        # if the watcher is up, and again each time it comes back - and also
        # when it was not up yet at start, which used to be lost for good.
        self._svc = svc
        Gio.bus_watch_name_on_connection(
            self._conn, 'org.kde.StatusNotifierWatcher',
            Gio.BusNameWatcherFlags.NONE,
            lambda *_a: self._register(), None)

    def _register(self):
        self._conn.call(
            'org.kde.StatusNotifierWatcher', '/StatusNotifierWatcher',
            'org.kde.StatusNotifierWatcher', 'RegisterStatusNotifierItem',
            GLib.Variant('(s)', (self._svc,)), None,
            Gio.DBusCallFlags.NONE, -1, None, None, None)

    def set_label(self, label, guide=''):
        self._label = label
        if self._conn and self._obj_id:
            self._conn.emit_signal(
                None, '/StatusNotifierItem',
                'org.kde.StatusNotifierItem', 'XAyatanaNewLabel',
                GLib.Variant('(ss)', (label, guide)))

    def set_icon(self, icon_name):
        if icon_name == self._icon_name:
            return
        self._icon_name = icon_name
        if self._conn and self._obj_id:
            self._conn.emit_signal(
                None, '/StatusNotifierItem',
                'org.kde.StatusNotifierItem', 'NewIcon', None)

    def set_pixmaps(self, pixmaps):
        """Raw icon pixels, shown in place of the named icon; [] to go back."""
        if pixmaps == self._pixmaps:
            return
        self._pixmaps = pixmaps
        if self._conn and self._obj_id:
            self._conn.emit_signal(
                None, '/StatusNotifierItem',
                'org.kde.StatusNotifierItem', 'NewIcon', None)

    def set_title(self, title):
        """Name the panel shows for this item - the tooltip's first line.

        Frozen at construction until this existed: a driver that serves
        several models only gets its real name once it has been opened and
        asked (refine_capabilities), which is after the tray is built, so
        nothing here could follow the rename.
        """
        if title == self._title:
            return
        self._title = title
        if self._conn and self._obj_id:
            self._conn.emit_signal(
                None, '/StatusNotifierItem',
                'org.kde.StatusNotifierItem', 'NewTitle', None)
            # The ToolTip property carries the title as well as the text
            # (see _on_get_prop), so both properties are stale together.
            self._conn.emit_signal(
                None, '/StatusNotifierItem',
                'org.kde.StatusNotifierItem', 'NewToolTip', None)

    def set_tooltip(self, text):
        """Native hover tooltip (StatusNotifierItem ToolTip property), as
        opposed to set_label()'s always-visible text-next-to-icon label."""
        self._tooltip_text = text
        if self._conn and self._obj_id:
            self._conn.emit_signal(
                None, '/StatusNotifierItem',
                'org.kde.StatusNotifierItem', 'NewToolTip', None)

    def set_poll_items(self, items):
        self._poll_items = items

    def set_on_activate(self, cb):
        self._on_activate = cb

    def set_dbusmenu_server(self, server):
        self._sni_server = server

    def _on_method(self, conn, sender, path, iface, method, params, inv):
        if method == 'Activate' and self._on_activate:
            GLib.idle_add(self._on_activate)
        inv.return_value(None)

    def _on_get_prop(self, conn, sender, path, iface, prop):
        return {
            'Category':     GLib.Variant('s', 'Hardware'),
            'Id':           GLib.Variant('s', self._app_id),
            'Title':        GLib.Variant('s', self._title),
            'Status':       GLib.Variant('s', 'Active'),
            # Panels prefer a name over pixels, so no name while drawing.
            'IconName':     GLib.Variant('s', '' if self._pixmaps else self._icon_name),
            'IconPixmap':   GLib.Variant('a(iiay)', self._pixmaps),
            'IconThemePath':GLib.Variant('s', ''),
            'Menu':         GLib.Variant('o', self._MENU_PATH),
            'ItemIsMenu':   GLib.Variant('b', True),
            'ToolTip':      GLib.Variant('(sa(iiay)ss)',
                                (self._icon_name, [], self._title, self._tooltip_text)),
        }.get(prop)


class PulsarMouseApp(Adw.Application):
    # Last-known battery reading, written on every poll so other tools
    # (e.g. a desktop-widget/lock-screen plugin) can show it without doing
    # their own redundant USB reads - see _set_battery_label().
    _BATTERY_STATE_PATH = os.path.expanduser('~/.cache/pulsar-mouse/battery.json')
    _TRAY_WATCHER = 'org.kde.StatusNotifierWatcher'
    # The panel takes this name a second or two after autostart.
    _TRAY_WAIT_MS = 500
    _TRAY_WAIT_TRIES = 4

    def __init__(self):
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.FLAGS_NONE,
        )
        self.connect('activate', self._on_activate)
        # GApplication exits on an option it was not given.
        self._start_in_tray = False
        self._open_window_if_no_tray = False
        self.add_main_option(
            'start-in-tray',
            0,
            GLib.OptionFlags.NONE,
            GLib.OptionArg.NONE,
            'Start with the tray icon and no window',
            None,
        )
        self.connect('handle-local-options', self._on_local_options)
        self._sni = None
        self._no_session_bus = False
        # The tray menu creates these. A start with no session bus never
        # builds that menu, and the battery read still runs.
        self._battery_item = None
        self._conn_item = None
        self._battery_text = None
        self._conn_text = None
        self._win = None
        self._poll_items = {}
        self._tray_refresh_busy = False
        # Last-known signal quality - see _set_conn_quality_label(). Unlike
        # battery, there's no synchronous getter for this (it only ever
        # arrives via async hidraw events), so it's carried into the state
        # file write from whatever's most recently seen, possibly None if
        # no event has arrived yet this session.
        self._last_signal_percent = None
        # Debounce state for device-initiated events - see
        # _schedule_event_refresh() and _EVENT_COALESCE_MS.
        self._event_refresh_id = 0
        self._event_pending_profile_change = False
        self._power_state = {}       # merged view of polled and pushed power
        # One warning per discharge, for this process only.  See
        # low_battery.should_notify().  The id is what CloseNotification
        # needs; 0 means there is nothing on screen.
        self._low_battery_latched = False
        self._low_battery_notification_id = 0
        self._low_battery_notify_warned = False
        # Set of one: the device the listener has seen leave the bus, and
        # when - see _swap_check_on_absence().
        self._absent_device = None
        self._absent_since = 0.0
        self._absent_last_check = 0.0
        # The device whose adoption read ran out of tries, if any - see
        # _owe_initial_read().
        self._initial_read_owed = None
        self._scan_id = 0            # see _start_device_scan()
        self._menu_server = None     # rebuilt when the mouse changes connection
        self._device = None  # PulsarDevice instance

    def _find_or_create_device(self) -> PulsarDevice | None:
        """The mouse to use now, rescanning if the one we had has gone.

        It used to return whatever was found at startup for the life of the
        process, so opening the window after unplugging something showed "not
        found" until the next battery poll came round and noticed - reported
        by @iamtherobin, who pointed out that opening the window is itself a
        good moment to look (#11).
        """
        current = self._device
        if current is not None and device_present(current):
            return current
        try:
            found = find_device()
        except RuntimeError:
            return current      # nothing plugged in; keep naming what we want
        if current is None:
            self._device = found
        elif type(found) is not type(current):
            # A different driver: the mouse moved to its other connection, or
            # this is another mouse entirely.  Either way the menu and window
            # were built for the old one.
            self._adopt_device(found, f'{current.capabilities.name} is gone')
        return self._device

    def _on_local_options(self, _app, options):
        # -1 continues. Anything else is an exit code.
        if options.contains('start-in-tray'):
            self._start_in_tray = True
        return -1

    def _on_activate(self, _app):
        # get_windows(), not self._win/in_destruction() - GtkWidget's
        # in_destruction() is only True *during* the "destroy" signal
        # itself, not afterward (live-verified, Opus review this session:
        # it reads False on an already-closed window, so the earlier
        # version of this method took the wrong branch and the window
        # never reappeared - the exact bug this method exists to fix).
        # get_windows() correctly reflects [] once a window is really
        # closed (no more set_hide_on_close - see MainWindow.__init__),
        # which is the one thing this always got right, both before any
        # of today's changes and after.
        wins = self.get_windows()
        if wins:
            wins[0].present()
            return
        # Look before building: the mouse may have moved since the last poll,
        # and a window that opens saying "not found" and corrects itself a
        # minute later is worse than one that takes a moment to appear.
        self._follow_device_swap(self._SWAP_LOCK_WAIT_OPENING)
        device = self._find_or_create_device()
        # Only this launch skips the window.
        skip_window = self._start_in_tray and device is not None
        self._start_in_tray = False
        if (skip_window and self._sni is None and not self._no_session_bus
                and self._build_tray(device)):
            self._open_window_if_no_tray = True
        elif not skip_window or self._sni is None:
            self._open_main_window(device)
        self.hold()

    def _open_main_window(self, device):
        """Present the settings window, building it when none is open."""
        if self.get_windows():
            self.get_windows()[0].present()
            return
        win = MainWindow(application=self, device=device)
        win.present()
        self._win = win
        if device and self._sni is None and not self._no_session_bus:
            self._build_tray(device)
        elif device is None:
            self._start_device_scan()

    # ── System-tray ──────────────────────────────────────────────────────────

    def _build_tray(self, device: PulsarDevice) -> bool:
        """Put the mouse in the tray. False when there is no session bus."""
        try:
            conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error:
            # The read, the listener and the battery timer still have to run.
            # Nothing is registered, so a later open must not try the bus again.
            self._no_session_bus = True
            GLib.timeout_add(500, self._start_tray_updates)
            return False
        caps = device.capabilities
        sni = _StatusNotifierItem('pulsar-mouse', 'input-mouse', caps.name)
        sni.set_on_activate(lambda: self.activate())
        self._sni = sni
        # The drawn percentage has its own colors for light and dark.
        Adw.StyleManager.get_default().connect(
            'notify::dark', lambda *_a: self._apply_tray_percent())

        server = Dbusmenu.Server.new(_StatusNotifierItem._MENU_PATH)
        server.set_root(self._build_tray_menu(device))
        self._menu_server = server
        sni.set_dbusmenu_server(server)

        sni.start(conn)

        GLib.timeout_add(500, self._start_tray_updates)
        return True

    def _build_tray_menu(self, device: PulsarDevice):
        """The menu for one mouse.

        Separate from _build_tray() because the two halves of a mouse differ
        in what the menu should offer - the polling rates it can carry, a
        battery reading, a signal row - so following a mouse to its other
        connection means building this again against the new capabilities
        rather than leaving the old one's menu in the tray (#11).
        """
        caps = device.capabilities
        self._poll_items = {}

        root = Dbusmenu.Menuitem.new()

        item_open = Dbusmenu.Menuitem.new()
        item_open.property_set(Dbusmenu.MENUITEM_PROP_LABEL, 'Open Settings')
        item_open.connect('item-activated', lambda _i, _t: self.activate())
        root.child_append(item_open)

        self._battery_text = None
        self._conn_text = None

        self._battery_item = None
        if hasattr(device, 'get_power'):
            battery_item = Dbusmenu.Menuitem.new()
            battery_item.property_set(Dbusmenu.MENUITEM_PROP_LABEL, 'Battery: —')
            try:
                battery_item.property_set_bool(Dbusmenu.MENUITEM_PROP_ENABLED, False)
            except Exception:
                pass  # cosmetic only - fine if this binding doesn't support it
            root.child_append(battery_item)
            self._battery_item = battery_item

        # Connection Quality has no synchronous getter (see the Home page's
        # own comment on this) - it only ever arrives via async hidraw
        # events, so unlike Battery this item stays "—" until the first one
        # shows up rather than being read up front.
        #
        # Gated on get_power (not find_hidraw): find_hidraw has a base-class
        # default (returns None) so hasattr() on it is true for every
        # driver, wired or wireless - it doesn't actually indicate this
        # device can report signal strength.  RF signal quality is
        # meaningless for a wired connection, so this follows
        # _is_wireless() rather than battery support.
        self._conn_item = None
        if _is_wireless(device) and caps.reports_signal_quality:
            conn_item = Dbusmenu.Menuitem.new()
            conn_item.property_set(Dbusmenu.MENUITEM_PROP_LABEL, 'Signal: —')
            try:
                conn_item.property_set_bool(Dbusmenu.MENUITEM_PROP_ENABLED, False)
            except Exception:
                pass
            root.child_append(conn_item)
            self._conn_item = conn_item

        sep1 = Dbusmenu.Menuitem.new()
        sep1.property_set(Dbusmenu.MENUITEM_PROP_TYPE, Dbusmenu.CLIENT_TYPES_SEPARATOR)
        root.child_append(sep1)

        # Populated from the device in _rebuild_dpi_menu(), once the first
        # read comes back.  It used to be a fixed 400/800/1200/1600/3200 list
        # against profile 1: on a per-profile mouse that both named the wrong
        # profile and offered DPI values the profile didn't have, and picking
        # one of those overwrote a configured stage (see _select_dpi_stage).
        dpi_root = Dbusmenu.Menuitem.new()
        dpi_root.property_set(Dbusmenu.MENUITEM_PROP_LABEL, 'Quick DPI')
        root.child_append(dpi_root)
        self._dpi_root = dpi_root
        self._dpi_items = []

        poll_root = Dbusmenu.Menuitem.new()
        poll_root.property_set(Dbusmenu.MENUITEM_PROP_LABEL, 'Polling Rate')
        for hz in caps.polling_rates:
            sub = Dbusmenu.Menuitem.new()
            sub.property_set(Dbusmenu.MENUITEM_PROP_LABEL, f'{hz} Hz')
            sub.property_set(Dbusmenu.MENUITEM_PROP_TOGGLE_TYPE,
                             Dbusmenu.MENUITEM_TOGGLE_RADIO)
            sub.property_set_int(Dbusmenu.MENUITEM_PROP_TOGGLE_STATE,
                                 Dbusmenu.MENUITEM_TOGGLE_STATE_UNCHECKED)
            sub.connect('item-activated', lambda _i, _t, h=hz: self._set_poll(h))
            poll_root.child_append(sub)
            self._poll_items[hz] = sub
        root.child_append(poll_root)

        sep2 = Dbusmenu.Menuitem.new()
        sep2.property_set(Dbusmenu.MENUITEM_PROP_TYPE, Dbusmenu.CLIENT_TYPES_SEPARATOR)
        root.child_append(sep2)

        item_quit = Dbusmenu.Menuitem.new()
        item_quit.property_set(Dbusmenu.MENUITEM_PROP_LABEL, 'Quit')
        item_quit.connect('item-activated', lambda _i, _t: self.quit())
        root.child_append(item_quit)
        return root

    def _start_tray_updates(self):
        self._read_initial_state()
        threading.Thread(target=self._hidraw_listener, daemon=True).start()
        # Battery percent drains slowly, but power_connected (charging)
        # can flip the moment a cable is plugged/unplugged - 60s keeps
        # that (and the tray icon + Home page it drives, see
        # _set_battery_label()) reasonably responsive without polling so
        # often it risks waking the mouse from its own power-saving sleep
        # more than necessary.
        GLib.timeout_add_seconds(60, self._refresh_battery)
        if self._open_window_if_no_tray:
            self._open_window_if_no_tray = False
            self._await_tray_host(self._TRAY_WAIT_TRIES)
        return False

    def _await_tray_host(self, tries_left):
        """Open the window if no tray host appears."""
        if self.get_windows():
            return False
        if self._tray_host_present():
            return False
        if tries_left > 1:
            GLib.timeout_add(
                self._TRAY_WAIT_MS, self._await_tray_host, tries_left - 1)
            return False
        self._open_main_window(self._device)
        return False

    def _tray_host_present(self):
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            reply = bus.call_sync(
                'org.freedesktop.DBus',
                '/org/freedesktop/DBus',
                'org.freedesktop.DBus',
                'NameHasOwner',
                GLib.Variant('(s)', (self._TRAY_WATCHER,)),
                GLib.VariantType('(b)'),
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
            return bool(reply.unpack()[0])
        except GLib.Error:
            return False

    def _read_initial_state(self, tries_left: int = _INITIAL_READ_TRIES):
        device = self._device
        self._initial_read_owed = None      # this attempt supersedes the debt

        def _read():
            if device is None:
                return
            renamed = False
            try:
                with _USB_LOCK:
                    device.open()
                    # device.close() must run even if a getter below raises
                    # (e.g. NotImplementedError on a partial driver like
                    # feinmann8k.py) - otherwise the device is left open with
                    # both interfaces claimed for the rest of the process's
                    # life, and every later _open_dev() call fails with
                    # "Resource busy" since nothing else can release a claim
                    # this thread never lets go of.
                    try:
                        hz = device.get_polling_rate()
                        # The active profile, not profile 1: on a mouse whose
                        # stages are per-profile, reading 1 while the user sits
                        # on 2 reports a DPI they aren't using.
                        try:
                            profile = device.get_active_profile()
                        except Exception:
                            profile = 1     # single-profile, or can't be asked
                        dpi_info = device.get_dpi_stages(profile)
                        # Queued from inside the lock, ahead of the power
                        # read: both of these only touch menu items, never
                        # USB, and the read below can cost a second.
                        # @f-o-o-g-s watched get_power() time out on the
                        # very push that woke the mouse, while the polling
                        # rate and the stages had answered in 30 ms - and
                        # because the updates went out after the locked
                        # block, the menu filled a second after the push
                        # instead of with it (#21).
                        dpi = dpi_info['stages'][dpi_info['active'] - 1][0]
                        GLib.idle_add(self._update_tray_label, dpi, hz, True)
                        GLib.idle_add(self._rebuild_dpi_menu,
                                      dpi_info['stages'], dpi_info['active'],
                                      profile)
                        pwr = None
                        if hasattr(device, 'get_power'):
                            # Guarded separately from hz/dpi_info above - a
                            # battery-read failure shouldn't also take out
                            # the DPI/Hz label.
                            try:
                                pwr = device.get_power()
                                if hasattr(device, 'get_low_power_threshold'):
                                    pwr['low_power_threshold'] = device.get_low_power_threshold()
                            except Exception:
                                pass
                        if hasattr(device, 'get_connected_mouse'):
                            # While it is still here to ask: find_sibling()
                            # only asks a dongle when a cabled mouse is on
                            # the bus to match the answer against, so
                            # without this a session that starts on the
                            # dongle alone has nothing remembered when the
                            # dongle leaves - @f-o-o-g-s's one-port case
                            # (#11).  One register read out of pairing
                            # memory, answered whether the mouse is awake or
                            # not.
                            remember_connected_mouse(device)
                        # Last, and last on purpose: a driver that serves
                        # several models only knows which one this is once
                        # it is open - the question MainWindow._open_dev()
                        # asks, asked here too so a session with no window
                        # (start in tray) gets the mouse's real name rather
                        # than the family's.  Display-only, so it goes after
                        # the status reads: a slow or unanswered identity
                        # question must not delay them or take part in
                        # failing them.  Cannot tell keeps the family name;
                        # a later read asks again.
                        try:
                            renamed = device.refine_capabilities()
                        except Exception:
                            pass
                    finally:
                        device.close()
                if renamed:
                    GLib.idle_add(self._capabilities_renamed)
                if pwr is not None:
                    GLib.idle_add(self._set_battery_label, pwr)
                elif hasattr(device, 'get_power'):
                    GLib.timeout_add(int(self._READ_RETRY_DELAY * 1000),
                                     self._retry_power_read, device,
                                     self._POWER_RETRY_TRIES)
                # This read answering is also the news an open window that
                # read nothing has been waiting for - see
                # MainWindow.reload_if_unread().
                GLib.idle_add(self._reload_window_if_unread)
            except Exception:
                # Not only the battery: the first command of all can be the
                # one that finds nobody home, and then this read loses the
                # DPI and Hz label and the dongle's answer along with the
                # reading.  @f-o-o-g-s caught that too - the absence check
                # can adopt the dongle a few hundred milliseconds before the
                # dongle's own link to the mouse comes up, and then
                # get_polling_rate() is what raises (#21).  So the whole read
                # is worth repeating, not just its last part.
                if tries_left > 1 and device is self._device:
                    GLib.timeout_add(int(self._READ_RETRY_DELAY * 1000),
                                     self._retry_initial_read, device,
                                     tries_left - 1)
                else:
                    GLib.idle_add(self._owe_initial_read, device)
        threading.Thread(target=_read, daemon=True).start()

    def _retry_initial_read(self, device, tries_left: int) -> bool:
        if device is self._device:
            self._read_initial_state(tries_left)
        return False        # one-shot

    def _owe_initial_read(self, device) -> bool:
        """Remember that a swap's read never finished, and why that matters.

        The retries are spaced for a mouse that is nearly ready.  A mouse
        that is asleep is a different thing: @f-o-o-g-s left 45 s between
        pulling one half and plugging in the other, and by then the X3 had
        gone to sleep with nothing to talk to - all three tries timed out in
        get_polling_rate().  The battery came back on its own (the mouse
        pushes it), but Quick DPI stayed empty and no polling rate was
        ticked, half an hour later, because nothing on the timer path refills
        those: _refresh_battery() reads power alone, Quick DPI otherwise
        comes back only on a DPI press, and the Hz tick only from here (#21).

        So the debt is recorded and paid from whichever comes first: the
        mouse volunteering a battery report, which in his runs was the
        reliable sign it had woken (the battery was never readable before
        one), or the next battery tick, for a mouse that pushes nothing.
        """
        if device is self._device:
            self._initial_read_owed = device
        return False        # one-shot

    # A mouse that has just changed connection is often not ready for the
    # first power read.  @f-o-o-g-s measured get_power() raising 0.45 s after
    # the cable came out and 1.1 s after the cabled X3 enumerated, which left
    # the tray on "Battery: -" with no state file until the next minute tick,
    # and on a mouse that pushes its own report, a file rebuilt from the push
    # alone - no low_power_threshold in it (#21).  So the read gets another
    # couple of goes.  Kept short and few on purpose: the other reason it
    # fails is a mouse that has gone to sleep, and that one should be left to
    # the minute poll rather than prodded.
    #
    # Waking counts as changing connection here: in run8 the power read timed
    # out on the very report that woke the mouse, both times, and it was this
    # retry that got the reading 1.5 s later.  So a pushed 05 07 says the
    # mouse is awake; it does not promise its battery register answers yet.
    _READ_RETRY_DELAY = 1.5
    _POWER_RETRY_TRIES = 2

    def _retry_power_read(self, device, tries_left: int) -> bool:
        """Another go at the battery after a read that found nobody home.

        Feeds _set_battery_label() like any other reading, so the tray, the
        state file and an open window's Home row all catch up together.
        """
        if device is not self._device:
            return False        # moved on again; the new half has its own read

        def _read():
            try:
                with _USB_LOCK:
                    device.open()
                    try:
                        pwr = device.get_power()
                        if hasattr(device, 'get_low_power_threshold'):
                            pwr['low_power_threshold'] = device.get_low_power_threshold()
                    finally:
                        device.close()
            except Exception:
                if tries_left > 1 and device is self._device:
                    GLib.timeout_add(int(self._READ_RETRY_DELAY * 1000),
                                     self._retry_power_read, device,
                                     tries_left - 1)
                return
            GLib.idle_add(self._set_battery_label, pwr)
        threading.Thread(target=_read, daemon=True).start()
        return False        # one-shot

    # How long _follow_device_swap() will wait for the USB lock before
    # giving up and looking again next time.  It runs on the GTK main
    # thread, and find_sibling() now opens a shared dongle to ask which
    # mouse it carries, so the lock it needs may be held by a worker in the
    # middle of a window reload - twenty-odd USB reads.  Waiting for that
    # unbounded freezes the UI for as long as it takes; measured at 2.96s
    # against a worker holding the lock for 3s.  A missed check costs a
    # minute, so the timer barely waits.  Opening the window waits longer,
    # because the user is already waiting and a window that opens describing
    # the wrong half is what this check exists to prevent.
    _SWAP_LOCK_WAIT = 0.25
    _SWAP_LOCK_WAIT_OPENING = 1.5

    # How often to look for a mouse when the app started without one - see
    # _start_device_scan().  A plain descriptor scan, no device opened, so
    # this can be quick; nothing else is watching in this state, since both
    # the listener and the battery timer belong to the tray and the tray is
    # built from a device.
    _NO_DEVICE_SCAN_INTERVAL = 2

    def _start_device_scan(self) -> None:
        """Watch for a mouse arriving, for an app that started without one.

        Starting the GUI with nothing plugged in used to be the end of it:
        with no device there is no tray, so no event listener and no battery
        timer, and those are the only two things that ever look again.
        Plugging a mouse in afterwards changed nothing until the app was
        restarted - @dbergPROTAKT plugged the dongle in and got "No device
        available" until he did (#13), and guessed it was scan timing; there
        was no scan.
        """
        if getattr(self, '_scan_id', 0):
            return              # already looking
        self._scan_id = GLib.timeout_add_seconds(self._NO_DEVICE_SCAN_INTERVAL,
                                                 self._scan_for_device)

    def _scan_for_device(self) -> bool:
        if self._device is not None:
            self._scan_id = 0
            return False        # something else got there first
        try:
            device = find_device()
        except RuntimeError:
            return True         # keep looking
        self._scan_id = 0
        self._device = device
        print(f'{device.capabilities.name} arrived')
        if self._sni is None and not self._no_session_bus:
            self._build_tray(device)
        # The window was built for no device at all - a single banner, not
        # the tabbed layout - so it has to be built again rather than
        # reloaded, same as a swap does it in _adopt_device().
        if self.get_windows() and self._win is not None:
            self._win._stop_listeners()
            self._win.destroy()
            self._win = None
            GLib.idle_add(self.activate)
        return False

    def _follow_device_swap(self, lock_wait: float = _SWAP_LOCK_WAIT) -> bool:
        """Move to the mouse's other connection when this one has gone.

        Plugging the cable in to charge and pulling it out later used to leave
        the app reporting the connection it started on as missing, because the
        device was found once and kept for the life of the process (#11).

        Returns True when it switched, and only ever switches to the same
        mouse: find_sibling() will not hand back a different model.
        """
        device = self._device
        if device is None:
            return False

        if device_present(device):
            # Both halves can be plugged in at once — the cable in the mouse,
            # the dongle still in a port — and then the dongle is present but
            # has nothing to relay to, so every command through it times out.
            # @iamtherobin hit exactly that: cabling the mouse while the
            # dongle stayed in gave "hidraw read timed out" rather than a
            # switch, because the connection in use had not gone anywhere.
            # scan_devices() already prefers a cable over an idle dongle when
            # picking a device at startup; this is the same preference applied
            # while running.
            if device.capabilities.wireless is not True:
                return False
            # find_sibling() may open the dongle to ask which mouse it
            # carries, so it must not run while a worker holds the device.
            sibling = self._sibling_if_lock_free(device, lock_wait)
            if sibling is None or sibling.capabilities.wireless is not False:
                return False
        else:
            sibling = self._sibling_if_lock_free(device, lock_wait)
            if sibling is None:
                return False
        why = ('is gone' if not device_present(device)
               else 'cannot reach the mouse while it is cabled')
        self._adopt_device(sibling, f'{device.capabilities.name} {why}')
        return True

    @staticmethod
    def _sibling_if_lock_free(device, wait: float):
        """find_sibling() under the USB lock, or None if it stays busy.

        None here means "don't know", not "no sibling" — the caller treats
        both the same, and the next check comes round soon enough.
        """
        if not _USB_LOCK.acquire(timeout=wait):
            return None
        try:
            return find_sibling(device)
        finally:
            _USB_LOCK.release()

    def _adopt_device(self, device, reason: str) -> None:
        """Start using `device`, rebuilding whatever was built for the last one.

        The two halves of a mouse differ in what they can do, so the tray menu
        and the window are built again rather than reloaded.  The event
        listener needs no telling: it re-reads self._device as it loops.
        """
        old = self._device
        if old is not None and old is not device:
            try:
                old.close()
            except Exception:
                pass
        self._device = device
        print(f'{reason}; following the mouse to {device.capabilities.name}')
        # The new half may name itself differently from the one that left
        # (a dongle answers with the family's name until it is asked).
        self._sync_tray_title()

        if self._menu_server is not None:
            # The whole menu, not the DPI submenu: polling rates, battery and
            # signal all depend on which half of the mouse this is.
            self._menu_server.set_root(self._build_tray_menu(device))
        self._battery_text = self._conn_text = None
        self._last_signal_percent = None
        # The reading belonged to the half that left, and so does the state
        # file: @f-o-o-g-s measured 96 seconds of "84% charging" in it after
        # the cable came out, because nothing cleared it and the mouse was
        # asleep by the time the dongle was adopted (#21).  The file goes
        # rather than being rewritten half-empty - no reading at all is a
        # state every reader of it already has to handle, since that is what
        # it looks like before the first poll.
        self._power_state = {}
        # And the drawn percentage: the new half may have no battery at all.
        if self._sni is not None:
            self._sni.set_icon('input-mouse')
            self._sni.set_pixmaps([])
        # The warning on screen names the mouse that left.  Close it, and
        # let the next mouse's own reading warn if that one is low too.
        self._forget_low_battery_warning()
        try:
            os.unlink(self._BATTERY_STATE_PATH)
        except OSError:
            pass        # never written, or not ours to remove
        self._read_initial_state()

        # The window is built from capabilities too, so it has to be built
        # again rather than reloaded.  Only when one is open: closing to the
        # tray and swapping should not put a window back on screen.
        if self.get_windows() and self._win is not None:
            # destroy() does not emit "close-request", so nothing in the
            # window hears that it should stop - hence the explicit call.
            self._win._stop_listeners()
            self._win.destroy()
            self._win = None
            GLib.idle_add(self.activate)

    def _swap_check_idle(self) -> bool:
        """One swap check from an idle callback, for callers off the main thread.

        Two of them.  Closing the window: @iamtherobin's point in #11 was
        that opening the window is a good moment to look, and so is closing
        it - the tray is what is left behind, and it should not go on
        describing a connection that has gone.  And the event listener,
        which notices its device leaving the bus long before the timer does
        - see _swap_check_on_absence().

        An idle callback, so the window is gone (and the listener thread is
        not the one blocking) before the USB lock wait (_SWAP_LOCK_WAIT) can
        hold anything up.  Returns False rather than _follow_device_swap()'s
        own bool: True from an idle callback means "call me again", which
        would turn a successful swap into a busy loop.
        """
        self._follow_device_swap()
        return False        # one-shot

    def _swap_check_on_absence(self, device) -> None:
        """Check for a swap as soon as `device` leaves the bus.

        The battery timer notices a swap within a minute, which is fine for
        a reading and much too slow for the charging flag: @f-o-o-g-s
        measured 96 seconds between the cable coming out and the tray saying
        so, while the dongle had announced the link in 74 ms (#21).  The
        listener is the cheapest place to notice, because it is already
        awake and its node is the first thing to go.

        A missing node is not the signal, though - our own battery poll
        takes it away every minute, and so does the read after a DPI press -
        so this asks the bus instead.  It asks every second while the other
        half might still be arriving (@f-o-o-g-s's one-port case has it come
        back into the same socket a few seconds later), and every
        _SWAP_SETTLED_INTERVAL after that, for as long as the device stays
        away.

        It used to stop at the window entirely, which made a leisurely swap
        indistinguishable from a mouse put away in a drawer: @dbergPROTAKT
        pulled the Areson's dongle, plugged the cable in unhurried, and the
        app took ~70 s to follow - the battery timer, the very thing this
        exists to beat (#13).  Stopping was never worth much either, since
        the listener goes on waking every _ABSENT_WAIT regardless; it just
        threw the answer away.

        Called from the listener thread; the check itself goes through an
        idle callback because it may open the dongle under the USB lock.
        Returns True once the device has been gone longer than the window,
        which is the listener's cue to look less often, not to stop.
        """
        if device_present(device):
            self._absent_device = None
            return False
        now = time.monotonic()
        if self._absent_device is not device:
            self._absent_device = device
            self._absent_since = now
            self._absent_last_check = 0.0
        settled = now - self._absent_since > _SWAP_WATCH_WINDOW
        interval = _SWAP_SETTLED_INTERVAL if settled else _SWAP_WATCH_INTERVAL
        if now - self._absent_last_check >= interval:
            self._absent_last_check = now
            GLib.idle_add(self._swap_check_idle)
        return settled

    def _refresh_battery(self):
        if self._follow_device_swap():
            return True     # the new device's own read is already under way
        device = self._device
        if device is not None and self._initial_read_owed is device:
            # A swap whose read never finished owes more than a battery
            # reading - see _owe_initial_read().  This is the fallback for a
            # mouse that pushes nothing; one that does has usually paid it
            # the moment it woke.
            self._read_initial_state()
            return True
        if device is None or not hasattr(device, 'get_power') or self._battery_item is None:
            return True  # keep the timer alive in case device/UI state changes

        def _read():
            try:
                with _USB_LOCK:
                    device.open()
                    try:
                        pwr = device.get_power()
                        if hasattr(device, 'get_low_power_threshold'):
                            pwr['low_power_threshold'] = device.get_low_power_threshold()
                    finally:
                        device.close()
                GLib.idle_add(self._set_battery_label, pwr)
            except Exception:
                pass
        threading.Thread(target=_read, daemon=True).start()
        return True  # repeat

    def _set_battery_label(self, pwr):
        # A poll carries everything get_power() can read; a pushed report
        # carries only what the mouse chose to send.  Merging rather than
        # replacing keeps the state file below whole - an external reader
        # shouldn't watch low_power_threshold disappear and come back
        # depending on which one arrived last.
        self._power_state = {**self._power_state, **pwr}
        pwr = self._power_state
        pct = pwr['battery_percent']
        charging = pwr['power_connected']
        label = ' (charging)' if charging else ''
        self._battery_text = f'Battery: {pct}%{label}'
        if self._battery_item is not None:
            self._battery_item.property_set(Dbusmenu.MENUITEM_PROP_LABEL, self._battery_text)
        if self._sni is not None:
            # Swap to a charging-battery icon while plugged in (also
            # reflects actual level, e.g. battery-low-charging), otherwise
            # keep the generic mouse icon - no need to always show battery
            # level in the tray when nothing's actively happening with it.
            self._sni.set_icon(_battery_icon_name(pct, True) if charging else 'input-mouse')
            self._apply_tray_percent()
        self._update_tray_tooltip()
        # A reading arriving - polled or pushed - is the mouse answering,
        # which is the one thing a window that read nothing is waiting for.
        # Not only the owed-read path: a window opened onto a mouse that was
        # already asleep has no debt behind it, because the tray had read
        # the thing fine while it was awake.
        self._reload_window_if_unread()
        try:
            # Written to a temp file in the same directory and renamed into
            # place: os.replace() is atomic on POSIX, so an external reader
            # (the Noctalia panel polls this file) always sees either the
            # complete previous contents or the complete new ones. A plain
            # open('w') truncates first, leaving a window in which a reader
            # gets an empty or half-written file and fails to parse it.
            os.makedirs(os.path.dirname(self._BATTERY_STATE_PATH), exist_ok=True)
            tmp = f'{self._BATTERY_STATE_PATH}.{os.getpid()}.tmp'
            try:
                with open(tmp, 'w') as f:
                    json.dump({
                        'wireless': True,
                        **pwr,
                        'signal_percent': self._last_signal_percent,
                        'updated_at': time.time(),
                    }, f)
                os.replace(tmp, self._BATTERY_STATE_PATH)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError:
            pass  # cosmetic (external readers only) - never worth crashing over
        # Home page has no polling timer of its own - it shares this read
        # rather than doubling up on USB traffic (and possibly waking the
        # mouse from its own power-saving sleep twice as often).
        # get_windows(), not self._win - same reasoning as _on_activate:
        # self._win can point at an already-closed window in the gap
        # between a close and the next reopen (nothing nulls it out on
        # close), and this periodic poll can land in exactly that gap.
        wins = self.get_windows()
        if wins:
            wins[0]._set_home_battery(pwr)
        # After the label and the state file.  A missing notification
        # daemon must not skip either, and must not kill this poll.
        try:
            self._consider_low_battery(pct, charging)
        except Exception:
            pass

    def _apply_tray_percent(self):
        """Draw the percentage as the tray icon, when the setting is on."""
        if self._sni is None:
            return
        settings = load_settings()
        pwr = self._power_state
        if not settings['tray_percent'] or 'battery_percent' not in pwr:
            self._sni.set_pixmaps([])
            return
        self._sni.set_pixmaps(tray_icon.pixmaps(
            pwr['battery_percent'], pwr['power_connected'],
            settings['low_battery_percent'],
            Adw.StyleManager.get_default().get_dark()))

    def _consider_low_battery(self, pct, charging):
        """Send, or withdraw, the host-side warning for this reading.

        The switch defaults off.  While it is off there is nothing to do
        except take down a warning that was sent before it was turned off.
        The decision itself is low_battery.should_notify(); this method
        only applies it and talks to the daemon.
        """
        settings = load_settings()
        if not settings['low_battery_notify']:
            self._forget_low_battery_warning()
            return
        threshold = settings['low_battery_percent']
        if latch_released(pct, charging, threshold):
            self._forget_low_battery_warning()
        if not should_notify(pct, charging, self._low_battery_latched, threshold):
            return
        device = self._device
        name = device.capabilities.name if device is not None else 'Pulsar mouse'
        try:
            self._low_battery_notification_id = self._send_low_battery(
                warning_summary(), warning_body(name, pct),
                settings['low_battery_resident'])
        except Exception:
            # The next poll tries again.  Said once, so a machine with no
            # notification daemon does not print on every reading.
            if not self._low_battery_notify_warned:
                self._low_battery_notify_warned = True
                print('pulsar-mouse: low-battery warning not sent '
                      '(no notification daemon?)', file=sys.stderr)
            return
        self._low_battery_latched = True
        self._low_battery_notify_warned = False

    def _forget_low_battery_warning(self):
        """Drop the latch and take the warning off the screen.

        Charging, recovering past the hysteresis, turning the switch off,
        and following a different mouse all mean the warning that is up
        no longer describes the current discharge.
        """
        self._low_battery_latched = False
        self._withdraw_low_battery_notification()

    def _battery_caution_file(self):
        """A file of the battery-caution icon, when the theme has one.

        Plasma's history row draws the column beside the text from an
        image file.  The theme name never becomes that image, and the
        column is then hidden because the only icon left is the logo.
        """
        found = getattr(self, '_battery_caution_path', '')
        if found:
            return found
        path = ''
        try:
            display = Gdk.Display.get_default()
            if display is not None:
                theme = Gtk.IconTheme.get_for_display(display)
                icon = theme.lookup_icon(
                    NOTIFICATION_IMAGE, None, 64, 1,
                    Gtk.TextDirection.NONE, Gtk.IconLookupFlags.NONE)
                file = icon.get_file() if icon is not None else None
                path = file.get_path() if file is not None else ''
        except Exception:
            path = ''
        if path:
            self._battery_caution_path = path
        return path or None

    def _notification_hints_variant(self, resident):
        raw = notification_hints(resident, self._battery_caution_file())
        hints = {
            'urgency': GLib.Variant('y', raw['urgency']),
            'desktop-entry': GLib.Variant('s', raw['desktop-entry']),
            'image-path': GLib.Variant('s', raw['image-path']),
        }
        if raw.get('resident'):
            hints['resident'] = GLib.Variant('b', True)
        return hints

    def _send_low_battery(self, summary, body, resident):
        """Notify() on the session bus.  Returns the daemon's id.

        Raises when nothing owns org.freedesktop.Notifications.  The
        caller keeps the battery label updating either way.
        """
        # replaces_id is the previous warning, or 0 for a new one.
        # The icon name is the application icon.  The picture beside the
        # text is the image-path hint, resolved to a file of that icon
        # when the theme has one.
        params = GLib.Variant('(susssasa{sv}i)', (
            APP_SHORT_NAME,
            self._low_battery_notification_id,
            'pulsar-mouse',
            summary,
            body,
            [],
            self._notification_hints_variant(resident),
            notification_timeout(resident),
        ))
        result = self._notifications_call('Notify', params, GLib.VariantType('(u)'))
        return result.unpack()[0]

    def _withdraw_low_battery_notification(self):
        nid = self._low_battery_notification_id
        self._low_battery_notification_id = 0
        if not nid:
            return
        try:
            # An id the daemon has already dropped is a no-op.  It still
            # must not throw into the poll.
            self._notifications_call(
                'CloseNotification', GLib.Variant('(u)', (nid,)), None)
        except Exception:
            pass

    def _notifications_call(self, method, params, reply_type):
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        return bus.call_sync(
            'org.freedesktop.Notifications',
            '/org/freedesktop/Notifications',
            'org.freedesktop.Notifications',
            method,
            params,
            reply_type,
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )

    def _set_conn_quality_label(self, pct):
        self._last_signal_percent = pct
        self._conn_text = f'Signal: {pct}% ({_connection_quality_label(pct)})'
        if self._conn_item is not None:
            self._conn_item.property_set(Dbusmenu.MENUITEM_PROP_LABEL, self._conn_text)
        self._update_tray_tooltip()

    def _update_tray_tooltip(self):
        if self._sni is None:
            return
        lines = [t for t in (self._battery_text, self._conn_text) if t]
        if lines:
            self._sni.set_tooltip('\n'.join(lines))

    def _sync_tray_title(self):
        """Point the tray at the name the mouse answers with *now*.

        The title is taken from capabilities once, when the tray is built
        - and a driver that serves several models cannot know which one it
        has until it has been opened and asked (refine_capabilities),
        which is after that.  The window retitles itself when that
        happens; this is the tray's half of the same news, and it also
        covers a swap to the mouse's other connection, whose capabilities
        carry their own name (_adopt_device rebuilds the menu but not the
        item).
        """
        if self._sni is None or self._device is None:
            return
        self._sni.set_title(self._device.capabilities.name)

    def _sync_tray_menu(self):
        """Rebuild the tray menu if opening the mouse changed its rates.

        The menu is built before the mouse has been asked anything, and a
        4K receiver only offers 2000 and 4000 Hz once it has been.
        """
        if self._menu_server is None or self._device is None:
            return
        if list(self._poll_items) == self._device.capabilities.polling_rates:
            return
        self._menu_server.set_root(self._build_tray_menu(self._device))
        self._read_initial_state()

    def _capabilities_renamed(self) -> bool:
        """The tray learned which mouse this is; an open window must too.

        refine_capabilities() runs wherever the device happens to be open
        - MainWindow._open_dev(), or the tray's own initial read for a
        session started with no window.  Whoever called it owns no
        widgets, so the title is synced here and the window is asked to
        rebuild; _capabilities_changed() no-ops when its capabilities are
        already the current ones, so both paths may fire for one rename.
        """
        self._sync_tray_title()
        self._sync_tray_menu()
        if self.get_windows() and self._win is not None:
            self._win._capabilities_changed()
        return False

    def _hidraw_listener(self):
        last_signal_update = 0.0
        last_alive = 0.0
        # The node disappears whenever anything claims that USB interface -
        # our own battery polls, and the read a 'dpi_changed' event asks for -
        # so reopen it instead of giving up on the first error.
        #
        # self._device is re-read every time round rather than captured once:
        # the mouse can move to its other connection while this runs, and a
        # listener holding the half that left stops reporting anything.
        # @iamtherobin saw exactly that - after a swap the DPI button stopped
        # being tracked until the app went back to the connection it started
        # on (#11).
        while True:
            device = self._device
            if device is None or not _reports_events(device):
                time.sleep(2.0)     # nothing to listen to; look again later
                continue
            path = device.find_hidraw()
            if not path:
                gone = self._swap_check_on_absence(device)
                time.sleep(_ABSENT_WAIT if gone else _NODE_WAIT)
                continue
            try:
                fd = os.open(path, os.O_RDONLY)
            except OSError:
                time.sleep(_NODE_WAIT)
                continue
            try:
                # select() rather than a blocking read, so a swap is noticed
                # while the mouse is quiet instead of at its next report.
                while device is self._device:
                    ready, _w, _x = select.select([fd], [], [], 1.0)
                    if not ready:
                        continue
                    data = os.read(fd, 256)
                    if not data:
                        break
                    # Before asking what it says: that anything arrived
                    # at all means the mouse is awake, which is the one
                    # thing a window that read nothing is waiting for.  A
                    # pushed battery report is the nicer signal but not
                    # every mouse volunteers one - @dbergPROTAKT woke an
                    # Areson by hand and the page stayed empty, with no
                    # reading to trigger on (#13) - whereas a click or a
                    # nudge always lands here, parsed or not.
                    # Rate-limited because this node is the mouse's real
                    # input path: it streams while the mouse moves.
                    now = time.monotonic()
                    if now - last_alive >= _ALIVE_SIGNAL_INTERVAL:
                        last_alive = now
                        GLib.idle_add(self._reload_window_if_unread)
                    event = device.parse_hidraw_event(data)
                    if not event:
                        continue
                    if 'dpi' in event:
                        GLib.idle_add(self._update_tray_label, event['dpi'], None)
                    elif 'dpi_changed' in event or 'profile_changed' in event:
                        # Deliberately not read here - see
                        # _schedule_event_refresh().
                        GLib.idle_add(self._schedule_event_refresh,
                                      'profile_changed' in event)
                    elif 'link_up' in event:
                        # The mouse came back, from sleep as often as from
                        # out of range (#21), and this says so sooner than
                        # the battery report it pushes on waking.  Acted on
                        # only when it is back: a link that went is not an
                        # error - a sleeping mouse is the normal case - and
                        # the last reading stays true enough to show.
                        if event['link_up']:
                            if self._initial_read_owed is device:
                                GLib.idle_add(self._retry_initial_read,
                                              device, _INITIAL_READ_TRIES)
                            GLib.idle_add(self._reload_window_if_unread)
                    elif 'battery_percent' in event:
                        # Volunteered by the mouse (#21).  Cheaper and
                        # faster than the minute poll - no USB read, so
                        # nothing takes this node away and nothing nudges
                        # a mouse that is trying to sleep - but the poll
                        # stays, because how often this arrives is not
                        # known.
                        GLib.idle_add(self._set_battery_label, event)
                        if self._initial_read_owed is device:
                            # It is awake, then - and the read that a swap
                            # onto a sleeping mouse lost is owed.  See
                            # _owe_initial_read().
                            GLib.idle_add(self._retry_initial_read, device,
                                          _INITIAL_READ_TRIES)
                    elif 'signal_percent' in event:
                        now = time.monotonic()
                        if now - last_signal_update >= _SIGNAL_UPDATE_INTERVAL:
                            last_signal_update = now
                            GLib.idle_add(self._set_conn_quality_label,
                                          event['signal_percent'])
            except OSError:
                pass        # interface claimed elsewhere; wait and reopen
            finally:
                os.close(fd)
            time.sleep(_NODE_WAIT)

    def _schedule_event_refresh(self, profile_changed=False):
        """Coalesce device-initiated events into one read once they stop.

        Every event restarts the timer, so a burst of DPI presses produces a
        single read after the last one - which is both correct (the read sees
        where the mouse actually ended up) and what keeps the burst visible
        at all, since the read is what takes the listener's node away.
        """
        if self._event_refresh_id:
            GLib.source_remove(self._event_refresh_id)
        # Sticky: a profile change anywhere in the burst is a profile change.
        self._event_pending_profile_change |= bool(profile_changed)
        self._event_refresh_id = GLib.timeout_add(_EVENT_COALESCE_MS,
                                                  self._fire_event_refresh)
        return False

    def _fire_event_refresh(self):
        self._event_refresh_id = 0
        profile_changed = self._event_pending_profile_change
        self._event_pending_profile_change = False
        self._refresh_after_device_event(profile_changed=profile_changed)
        return False

    def _refresh_after_device_event(self, profile_changed=False):
        """Re-read what the mouse just changed by itself.

        Some mice send the new DPI value outright; the Nordic family only
        says that something changed, so it has to be read - which claims the
        USB interface and takes the listener's hidraw node away until it's
        released, hence the reopen loop in _hidraw_listener().

        Handles the profile-changed event too, and for the same reason: the
        stages, the active one and the profile number all come from the same
        read, so a button press on the mouse updates the tray label, the
        Quick DPI submenu and the Home page together.

        What the open window does with it depends on which event arrived.  A
        DPI press moves one row (_set_active_stage_from_device); a profile
        switch invalidates the whole page, so it only gets announced
        (_announce_profile_change) - see those two for the reasoning.
        """
        def _read():
            device = self._device
            if device is None:
                return
            try:
                with _USB_LOCK:
                    device.open()
                    try:
                        try:
                            profile = device.get_active_profile()
                        except Exception:
                            profile = 1     # single-profile, or can't be asked
                        info = device.get_dpi_stages(profile)
                        stages, active = info['stages'], info['active']
                        dpi = stages[active - 1][0] if 1 <= active <= len(stages) else None
                    finally:
                        device.close()
            except Exception:
                return
            GLib.idle_add(self._rebuild_dpi_menu, stages, active, profile)
            # Everything touching the window goes through one idle_add: this
            # runs on a worker thread, and whether a window is still live is
            # a GTK question (get_windows()), not an attribute read.
            GLib.idle_add(self._apply_event_to_window, profile, active,
                          dpi, profile_changed)
            if dpi is None:
                return
            GLib.idle_add(self._update_tray_label, dpi, None)

        threading.Thread(target=_read, daemon=True).start()

    def _apply_event_to_window(self, profile, active, dpi, profile_changed):
        """Hand a device-initiated change to the open window, if there is one.

        Runs on the main thread.  get_windows() rather than the window's own
        in_destruction()/get_visible() for the reason _on_activate() gives:
        those read False on an already-closed window, and the closed-to-tray
        case is exactly the one this has to get right.
        """
        if not self.get_windows():
            return False
        window = self._win
        if window is None:
            return False
        if profile_changed:
            window._announce_profile_change(profile)
        else:
            window._set_active_stage_from_device(profile, active)
        row = getattr(window, '_home_dpi_row', None)
        if row is not None and dpi is not None:
            row.set_subtitle(f'{dpi} DPI')
        return False

    def _reload_window_if_unread(self) -> bool:
        """Give an open window another go now that the mouse has answered.

        get_windows() rather than self._win alone, for the reason
        _apply_event_to_window() gives.
        """
        if self.get_windows() and self._win is not None:
            self._win.reload_if_unread()
        return False

    def _update_tray_label(self, dpi=None, hz=None, initial=False):
        if not hasattr(self, '_cur_dpi'):
            self._cur_dpi = 0
            self._cur_hz = 0
            self._label_hide_seq = 0
        if dpi is not None:
            self._cur_dpi = dpi
        if hz is not None:
            self._cur_hz = hz

        if initial or (dpi is not None and hz is not None):
            label = f'{self._cur_dpi} DPI  {self._cur_hz} Hz'
        elif dpi is not None:
            label = f'{self._cur_dpi} DPI'
        else:
            label = f'{self._cur_hz} Hz'

        if self._sni:
            self._sni.set_label(label, '')

        self._label_hide_seq += 1
        seq = self._label_hide_seq
        GLib.timeout_add_seconds(3, self._hide_label, seq)

        if hz is not None:
            checked   = Dbusmenu.MENUITEM_TOGGLE_STATE_CHECKED
            unchecked = Dbusmenu.MENUITEM_TOGGLE_STATE_UNCHECKED
            for h, item in self._poll_items.items():
                item.property_set_int(Dbusmenu.MENUITEM_PROP_TOGGLE_STATE,
                                      checked if h == hz else unchecked)

    def _hide_label(self, seq):
        if seq == self._label_hide_seq and self._sni:
            self._sni.set_label('', '')
        return False

    def _rebuild_dpi_menu(self, stages, active, profile):
        """Rebuild Quick DPI from the stages this profile actually has.

        Radio items, one per configured stage, so the submenu also shows
        which stage is live.  Selecting one only moves the active stage -
        it never writes a DPI value, which is what made the old fixed list
        destructive: a value the profile didn't have was written over
        whichever stage happened to be active.
        """
        root = getattr(self, '_dpi_root', None)
        if root is None:
            return
        for item in self._dpi_items:
            root.child_delete(item)
        self._dpi_items = []
        root.property_set(Dbusmenu.MENUITEM_PROP_LABEL,
                          f'Quick DPI (profile {profile})')
        for i, (dpi_x, _dpi_y) in enumerate(stages, start=1):
            sub = Dbusmenu.Menuitem.new()
            sub.property_set(Dbusmenu.MENUITEM_PROP_LABEL, f'{dpi_x} DPI')
            sub.property_set(Dbusmenu.MENUITEM_PROP_TOGGLE_TYPE,
                             Dbusmenu.MENUITEM_TOGGLE_RADIO)
            sub.property_set_int(
                Dbusmenu.MENUITEM_PROP_TOGGLE_STATE,
                Dbusmenu.MENUITEM_TOGGLE_STATE_CHECKED if i == active
                else Dbusmenu.MENUITEM_TOGGLE_STATE_UNCHECKED)
            sub.connect('item-activated',
                        lambda _i, _t, st=i, pr=profile, d=dpi_x:
                        self._select_dpi_stage(st, pr, d))
            root.child_append(sub)
            self._dpi_items.append(sub)

    def _select_dpi_stage(self, stage: int, profile: int, dpi: int):
        device = self._device

        def _write():
            if device is None:
                return
            try:
                with _USB_LOCK:
                    device.open()
                    # device.close() must run even if the setter raises -
                    # see _read_initial_state's comment on this same
                    # pattern; without it this leaks the device handle and
                    # every later _open_dev() call fails "Resource busy".
                    try:
                        device.set_active_dpi_stage(stage, profile)
                    finally:
                        device.close()
            except Exception:
                return
            GLib.idle_add(self._update_tray_label, dpi, None)
            GLib.idle_add(self._mark_active_dpi_item, stage)
            # The window has to hear about this too.  Nothing reports it
            # otherwise: the mouse sends its event when its own button is
            # pressed, not when the host writes the stage.
            GLib.idle_add(self._apply_event_to_window, profile, stage, dpi,
                          False)
        threading.Thread(target=_write, daemon=True).start()

    def _mark_active_dpi_item(self, stage):
        for i, item in enumerate(self._dpi_items, start=1):
            item.property_set_int(
                Dbusmenu.MENUITEM_PROP_TOGGLE_STATE,
                Dbusmenu.MENUITEM_TOGGLE_STATE_CHECKED if i == stage
                else Dbusmenu.MENUITEM_TOGGLE_STATE_UNCHECKED)

    def _set_poll(self, hz: int):
        device = self._device

        def _write():
            if device is None:
                return
            try:
                with _USB_LOCK:
                    device.open()
                    try:
                        device.set_polling_rate(hz)
                    finally:
                        device.close()
                GLib.idle_add(self._update_tray_label, None, hz)
            except Exception as why:
                # Put the ticks back where the mouse actually is.  The menu
                # has already ticked what was clicked, and leaving it there
                # claims a write that did not happen - @itCFBTS saw two at
                # once on a driver whose every write refuses (#38).  There
                # is nowhere in a tray menu to put an error, so it also goes
                # to the terminal rather than nowhere at all.
                print(f'setting the polling rate to {hz} Hz failed: {why}')
                GLib.idle_add(self._update_tray_label, None,
                              getattr(self, '_cur_hz', 0) or None)
        threading.Thread(target=_write, daemon=True).start()


class _ColorPickerButton(Gtk.Button):
    """LED color swatch button that opens its own picker window.

    Gtk.ColorDialogButton's built-in Gtk.ColorDialog renders as a small
    fixed-size window that can't fit its own alpha-slider content without
    scrolling; on this system that mismatch also triggers a GSK compositing
    bug where the custom HSV editor page paints transparently (the desktop
    wallpaper shows through instead of an opaque swatch). Hosting a plain
    Gtk.ColorChooserWidget in a window we own avoids both: the window sizes
    itself to its natural content size and renders opaquely.
    """

    def __init__(self):
        super().__init__(css_classes=['flat'])
        rgba = Gdk.RGBA()
        rgba.red, rgba.green, rgba.blue, rgba.alpha = 1.0, 1.0, 1.0, 1.0
        self._rgba = rgba
        self._swatch = Gtk.DrawingArea(content_width=24, content_height=24)
        self._swatch.set_draw_func(self._draw_swatch)
        self.set_child(self._swatch)
        self.connect('clicked', self._on_clicked)

    def _draw_swatch(self, _area, cr, w, h):
        cr.set_source_rgba(self._rgba.red, self._rgba.green, self._rgba.blue, self._rgba.alpha)
        cr.rectangle(0, 0, w, h)
        cr.fill()

    def get_rgba(self) -> Gdk.RGBA:
        return self._rgba

    def set_rgba(self, rgba: Gdk.RGBA):
        self._rgba = rgba
        self._swatch.queue_draw()

    def _on_clicked(self, _btn):
        win = Gtk.Window(transient_for=self.get_root(), modal=True)
        win.set_title('Pick a Color')
        win.set_resizable(True)

        header = Gtk.HeaderBar()
        header.set_title_widget(Gtk.Label(label='Pick a Color'))
        cancel_btn = Gtk.Button(label='Cancel')
        select_btn = Gtk.Button(label='Select', css_classes=['suggested-action'])
        header.pack_start(cancel_btn)
        header.pack_end(select_btn)
        win.set_titlebar(header)

        # use_alpha=False - the on-wire stage-color command is RGB-only
        # (see set_stage_color()/get_stage_color() below), so an alpha
        # slider here would be a no-op that misleads users into thinking
        # it does something.
        chooser = Gtk.ColorChooserWidget(use_alpha=False)
        chooser.set_rgba(self._rgba)
        win.set_child(chooser)

        # None of these three handlers capture `win` directly - closing
        # via `b.get_root()`/`c.get_root()` instead - a captured `win`
        # here would create win -> {cancel_btn,select_btn} -> GClosure ->
        # (this lambda) -> win, a reference cycle Python's GC can't break
        # on its own since it crosses into GObject-land (confirmed via a
        # live create/close/gc.collect() test leaking one window per
        # click before this fix).
        cancel_btn.connect('clicked', lambda b, *_a: b.get_root().close())

        def on_select(b, *_a):
            self.set_rgba(chooser.get_rgba())
            b.get_root().close()
        select_btn.connect('clicked', on_select)

        def on_color_activated(c, rgba):
            self.set_rgba(rgba)
            c.get_root().close()
        chooser.connect('color-activated', on_color_activated)

        win.present()


class MainWindow(Adw.ApplicationWindow):
    # Only ever assigned by _build_power_page(), which only runs for
    # drivers that have a power page at all (see _has_power_page). Every
    # wired driver (x2a/x2h/x2-wired/xlite) skips it, and without these
    # class-level defaults _apply() raised AttributeError on every single
    # Apply click on those devices, while _populate_global() raised
    # *between* setting self._building True and False - permanently
    # wedging the profile/LED/stage-count change handlers, which all
    # early-return while _building is set, for the rest of the session.
    _power_saving_row = None
    _low_power_row = None

    def __init__(self, device: PulsarDevice | None = None, **kwargs):
        super().__init__(**kwargs)
        self._device = device
        self._caps = device.capabilities if device else None
        # The app's name, not the mouse's: this string is what KDE's
        # taskbar, alt-tab and Overview display (they all read the window
        # title), while the mouse's full name is painted by the content
        # page's own title in the header bar - see _build_ui()'s
        # content_page, and _capabilities_changed() below for why it no
        # longer retitles this window.
        self.set_title(APP_SHORT_NAME)
        self.set_default_size(560, 740)
        self.set_icon_name('input-mouse')
        # Not set_hide_on_close(True) - a hidden-not-destroyed GtkWindow
        # can't be reliably re-shown later (present(), even preceded by
        # set_visible(True), does not re-map it as a real compositor
        # surface on this Wayland/Hyprland + GTK4 combo - live-verified
        # both ways failing, see PulsarMouseApp._on_activate for the
        # actual fix: always construct a fresh MainWindow instead of
        # trying to revive a hidden one, since that's the one path
        # that's always worked reliably). Closing this window really
        # destroys it - PulsarMouseApp.hold() keeps the app itself alive
        # regardless, so the tray survives.
        self._profile = 1
        self._building = False
        # Whether anything has actually been read off the mouse into these
        # widgets - see _apply() and reload_if_unread().
        self._dpi_loaded = False
        # Whether the LAST read pass answered in full, which is the question
        # Apply has to ask - see _populate_profile_inner().
        self._read_complete = False
        self._unread_reload_at = 0.0
        # True from the start: __init__ queues this window's own first read
        # below, so from the moment it exists a read is already on its way.
        # @f-o-o-g-s caught the gap - after a dongle swap the tray's read
        # landed between the window being built and that queued read
        # running, so reload_if_unread() saw nothing in flight and started a
        # second one 1 ms ahead of the first (#21).
        self._reload_in_flight = True
        # Whether any field Apply writes was lost on the last read pass -
        # see _read_field() and _populate_profile_inner().
        self._read_lost = False
        # A plain bool, not an fd - _home_hidraw_listener owns opening and
        # closing its own fd entirely on its own thread now (see that
        # method's docstring for why, this used to try to close the fd
        # from here instead and had two real problems: (1) GTK4's
        # "destroy" signal does not reliably fire on a plain close() while
        # something still holds a Python reference to the window
        # (PulsarMouseApp._win does, until the next reopen reassigns it),
        # live-verified via Opus review this session, so the cleanup
        # never ran at all; (2) even connected to close-request instead,
        # os.close()ing an fd from this thread while the listener thread
        # is blocked in os.read() on it is not guaranteed by Linux to
        # unblock that read promptly - see close(2), "Multithreaded
        # processes and close()" - empirically it did eventually clear
        # via the device's own ~1Hz heartbeat waking the read, but that's
        # an incidental timing coincidence to rely on, not a real fix).
        self._home_hidraw_stop = False
        self.connect('close-request', self._on_close_request)

        self._build_ui()
        GLib.idle_add(self._reload)
        GLib.idle_add(self._start_home_updates)
        GLib.idle_add(self._refresh_firmware_version)

    def _on_close_request(self, _win):
        self._stop_listeners()
        # The tray outlives this window, so hand the swap check over on the
        # way out - see PulsarMouseApp._swap_check_idle().
        app = self.get_application()
        if app is not None:
            GLib.idle_add(app._swap_check_idle)
        return False  # False = allow the close to proceed as normal

    def _stop_listeners(self):
        """Stop this window's event listener, and any dialog's along with it.

        Just a flag - _home_hidraw_listener polls it via select()'s timeout
        (at most ~1s latency) rather than another thread trying to unblock
        or close the listener's fd; see this class's own comment above for
        why that used to live in the close handler and didn't work.

        Called from the close handler and, because destroy() does not emit
        "close-request", by _adopt_device() before it throws the window away
        for a swap.  Without that second caller nothing stopped: @f-o-o-g-s
        found four fds open on the dongle's node after three swaps - the
        tray's listener, this window's, and two belonging to windows that
        had already been destroyed, all still parsing reports until the
        dongle left the bus (#21).

        Dialogs are the same leak one level down, and worse: destroying a
        parent leaves its transient dialog on screen (verified, GTK4 does
        not take it with the parent), bound to a device that may have gone.
        They are closed rather than flagged, so each one's own
        close-request handler stops its own listener.
        """
        for win in Gtk.Window.get_toplevels():
            if win.get_transient_for() is self:
                win.close()
        self._home_hidraw_stop = True

    def _build_ui(self):
        caps = self._caps

        if not caps:
            # No device found - a minimal single-pane message instead of
            # the tabbed layout below, which assumes caps/device exist
            # throughout.
            toolbar_view = Adw.ToolbarView()
            self.set_content(toolbar_view)
            toolbar_view.add_top_bar(Adw.HeaderBar())
            self._banner = Adw.Banner()
            self._banner.set_title('No supported mouse found')
            self._banner.set_revealed(True)
            toolbar_view.set_content(self._banner)
            self._toast_overlay = None
            return

        split_view = Adw.NavigationSplitView()
        split_view.set_min_sidebar_width(180)
        split_view.set_max_sidebar_width(220)
        self.set_content(split_view)

        # ── Sidebar navigation ─────────────────────────────────────────
        sidebar_toolbar = Adw.ToolbarView()
        sidebar_header = Adw.HeaderBar()
        sidebar_header.set_show_end_title_buttons(False)
        sidebar_toolbar.add_top_bar(sidebar_header)

        nav_list = Gtk.ListBox()
        nav_list.add_css_class('navigation-sidebar')
        nav_list.set_selection_mode(Gtk.SelectionMode.SINGLE)

        # (view-stack page name, sidebar label, icon) - order here is the
        # order rows appear in the sidebar and must line up with
        # nav_list's row index in _on_nav_row_selected() below.
        # Not merely "has a battery": the page's own contents are the sleep
        # timer and the low-power threshold, so a driver with neither got a
        # Power row in the sidebar leading to an empty page (@itCFBTS, #38).
        # The battery reading itself has always been on the Home page.
        self._has_power_page = (
            hasattr(self._device, 'get_power')
            and (_power_saving_supported(self._device)
                 or hasattr(self._device, 'set_low_power_threshold')))
        self._nav_pages = [
            ('home', 'Home', 'go-home-symbolic'),
            ('performance', 'Performance', 'input-mouse-symbolic'),
            # preferences-system-symbolic, not the -desktop- one: that
            # name isn't in stock Adwaita, so on a machine without a
            # fuller icon theme this row drew the missing-image box.
            ('customize', 'Customize', 'preferences-system-symbolic'),
        ]
        if self._has_power_page:
            self._nav_pages.append(('power', 'Power', 'battery-good-symbolic'))
        self._nav_pages.append(('tools', 'Tools', 'applications-utilities-symbolic'))
        for _name, label, icon in self._nav_pages:
            row = Adw.ActionRow()
            row.set_title(label)
            row.add_prefix(Gtk.Image.new_from_icon_name(icon))
            nav_list.append(row)
        nav_list.connect('row-selected', self._on_nav_row_selected)
        sidebar_toolbar.set_content(nav_list)
        sidebar_page = Adw.NavigationPage.new(sidebar_toolbar, APP_SHORT_NAME)
        split_view.set_sidebar(sidebar_page)

        # ── Content: header bar (Apply/Reload/profile - shared across all
        # tabs, not per-tab, since Apply always writes everything pending
        # regardless of which tab is showing) + a ViewStack switched by
        # the sidebar ─────────────────────────────────────────────────
        content_toolbar = Adw.ToolbarView()
        content_header = Adw.HeaderBar()

        reload_btn = Gtk.Button(icon_name='view-refresh-symbolic')
        reload_btn.set_tooltip_text('Reload from mouse')
        reload_btn.connect('clicked', lambda _: self._reload())
        content_header.pack_start(reload_btn)

        apply_btn = Gtk.Button(label='Apply')
        apply_btn.add_css_class('suggested-action')
        apply_btn.connect('clicked', lambda _: self._apply())
        # Packed before profile_box below: pack_end's call order runs
        # outward from the edge, so whichever widget is packed *first*
        # ends up rightmost - this has to go first for Apply to stay the
        # outermost element with the profile dropdown to its left.
        content_header.pack_end(apply_btn)

        if caps.num_profiles > 1:
            profile_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            self._profile_combo = Gtk.DropDown.new_from_strings(
                [f'Profile {i}' for i in range(1, caps.num_profiles + 1)]
            )
            self._profile_combo.connect('notify::selected', self._on_profile_changed)
            profile_box.append(self._profile_combo)
            content_header.pack_end(profile_box)
        else:
            self._profile_combo = None

        content_toolbar.add_top_bar(content_header)

        toast_overlay = Adw.ToastOverlay()
        self._toast_overlay = toast_overlay
        content_toolbar.set_content(toast_overlay)

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        toast_overlay.set_child(content_box)

        # Error banner - shared across tabs (sits above whichever page is
        # visible), same as the single-page layout this replaced.
        self._banner = Adw.Banner()
        self._banner.set_revealed(False)
        self._banner.connect('button-clicked', self._on_banner_reload)
        content_box.append(self._banner)

        self._view_stack = Adw.ViewStack()
        self._view_stack.set_vexpand(True)
        content_box.append(self._view_stack)

        self._view_stack.add_named(self._build_home_page(), 'home')
        self._view_stack.add_named(self._build_performance_page(), 'performance')
        self._view_stack.add_named(self._build_customize_page(), 'customize')
        if self._has_power_page:
            self._view_stack.add_named(self._build_power_page(), 'power')
        self._view_stack.add_named(self._build_tools_page(), 'tools')

        # Named after the mouse, and this is the one place the chrome names
        # it: the header bar above has no title widget of its own, so
        # libadwaita draws *this* title in it.  Verified rather than read
        # off the docs - built under xvfb, content_header.get_title_widget()
        # is None with show_title True, and the label it renders is this
        # string.
        #
        # So it is not "only what a screen reader and the back button say",
        # which is what this comment claimed until #46.  That mattered the
        # moment the window title stopped carrying the mouse's name: get rid
        # of caps.name here and the model disappears from the window
        # entirely, leaving only the Home page's Model row.
        content_page = Adw.NavigationPage.new(content_toolbar, caps.name)
        split_view.set_content(content_page)

        nav_list.select_row(nav_list.get_row_at_index(0))

    def _on_nav_row_selected(self, _listbox, row):
        if row is None:
            return
        name = self._nav_pages[row.get_index()][0]
        self._view_stack.set_visible_child_name(name)

    def _wrap_page(self, *groups):
        """Common scrolled+clamp wrapper for a ViewStack page - same
        max-width clamp and margins the single-page layout used to use
        for its one long page, just repeated per tab now."""
        scroll = Gtk.ScrolledWindow()
        scroll.set_hexpand(True)
        scroll.set_vexpand(True)
        clamp = Adw.Clamp()
        clamp.set_maximum_size(600)
        clamp.set_margin_top(24)
        clamp.set_margin_bottom(24)
        clamp.set_margin_start(12)
        clamp.set_margin_end(12)
        scroll.set_child(clamp)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        clamp.set_child(box)
        for g in groups:
            box.append(g)
        return scroll

    @staticmethod
    def _logo_image(size=96):
        # The themed icon works wherever a package installed it (.deb, .rpm,
        # Nix).  A source checkout and the AppImage have no system icon, so
        # look for the file itself — the repo keeps it in data/, and the
        # AppImage ships it under its own hicolor tree.  Without the AppImage
        # path the Home page showed GTK's missing-image "?" there.
        icon = Gtk.Image.new_from_icon_name('pulsar-mouse')
        repo_root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))
        candidates = [os.path.join(repo_root, 'data', 'pulsar-mouse.svg')]
        if os.environ.get('APPDIR'):
            candidates.append(os.path.join(
                os.environ['APPDIR'], 'usr', 'share', 'icons', 'hicolor',
                'scalable', 'apps', 'pulsar-mouse.svg'))
        for svg in candidates:
            if os.path.isfile(svg):
                icon = Gtk.Image.new_from_file(svg)
                break
        icon.set_pixel_size(size)
        icon.set_halign(Gtk.Align.CENTER)
        return icon

    def _build_home_page(self):
        """Status/landing tab: device name, connection, battery, and
        wireless signal quality - populated live by _start_home_updates(),
        called once from __init__ after the window itself exists.
        """
        caps = self._caps
        device = self._device
        # get_power only exists on wireless drivers - unlike find_hidraw,
        # which has a base-class default (returns None) that makes
        # hasattr() on it true for every driver, wired or wireless.
        is_wireless = _is_wireless(device)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_valign(Gtk.Align.START)
        box.set_margin_top(48)
        box.set_margin_start(24)
        box.set_margin_end(24)

        icon = self._logo_image(96)
        box.append(icon)

        # The application's name, not the model's - the connected mouse is
        # already identified by the Model row in the status group just
        # below (and by the page title in the header bar), so repeating
        # it here as the page heading was redundant.
        title = Gtk.Label(label=APP_NAME)
        title.add_css_class('title-1')
        title.set_margin_top(12)
        title.set_halign(Gtk.Align.CENTER)
        box.append(title)

        status_group = Adw.PreferencesGroup()
        status_group.set_margin_top(24)
        box.append(status_group)

        # Firmware version lives as a hover tooltip on this row rather
        # than its own row - _refresh_firmware_version() fills it in once
        # known, leaving no tooltip at all until then rather than a
        # misleading empty one.
        self._model_row = model_row = Adw.ActionRow()
        model_row.set_title('Model')
        model_row.set_subtitle(caps.name)
        model_row.add_prefix(Gtk.Image.new_from_icon_name('input-mouse-symbolic'))
        status_group.add(model_row)

        conn_row = Adw.ActionRow()
        conn_row.set_title('Connection')
        conn_row.set_subtitle('Wireless' if is_wireless else 'Wired')
        conn_row.add_prefix(Gtk.Image.new_from_icon_name(
            'network-wireless-symbolic' if is_wireless else 'network-wired-symbolic'))
        connected_label = Gtk.Label(label='Connected')
        connected_label.add_css_class('success')
        conn_row.add_suffix(connected_label)
        status_group.add(conn_row)

        # Polling rate, kept in sync elsewhere: _populate_global() (on
        # reload) and _apply() (immediately on Apply, before the write even
        # finishes) - not event-driven, since polling rate only ever
        # changes via this app, not something the device pushes on its own.
        self._home_mode_row = Adw.ActionRow()
        self._home_mode_row.set_title('Polling Rate')
        self._home_mode_row.set_subtitle('—')
        self._home_mode_row.add_prefix(
            Gtk.Image.new_from_icon_name('network-wireless-symbolic'))
        status_group.add(self._home_mode_row)

        # DPI, kept in sync the same way as Polling Rate above:
        # _populate_profile() (on reload) and _apply() (immediately on
        # Apply, before the write even finishes).
        self._home_dpi_row = Adw.ActionRow()
        self._home_dpi_row.set_title('DPI')
        self._home_dpi_row.set_subtitle('—')
        self._home_dpi_row.add_prefix(
            Gtk.Image.new_from_icon_name('zoom-in-symbolic'))
        status_group.add(self._home_dpi_row)

        # RF signal quality only means something over the air, so it is
        # gated on is_wireless.  Battery is not: a wireless mouse on its
        # charging cable still reports it, so that row follows get_power().
        # (Mirrored in the tray's _build_tray().)
        self._home_signal_row = None
        if is_wireless and caps.reports_signal_quality:
            self._home_signal_row = Adw.ActionRow()
            self._home_signal_row.set_title('Connection Quality')
            self._home_signal_row.set_subtitle('—')
            self._home_signal_row.add_prefix(
                Gtk.Image.new_from_icon_name('network-wireless-signal-good-symbolic'))
            status_group.add(self._home_signal_row)

        self._home_battery_row = None
        self._home_battery_icon = None
        if hasattr(device, 'get_power'):
            self._home_battery_row = Adw.ActionRow()
            self._home_battery_row.set_title('Battery')
            self._home_battery_row.set_subtitle('—')
            self._home_battery_icon = Gtk.Image.new_from_icon_name('battery-good-symbolic')
            self._home_battery_row.add_prefix(self._home_battery_icon)
            status_group.add(self._home_battery_row)

        return box

    def _build_performance_page(self):
        caps = self._caps

        global_group = Adw.PreferencesGroup()
        global_group.set_title('Global Settings')
        global_group.set_description('Applies to all profiles')

        self._poll_row = Adw.ComboRow()
        self._poll_row.set_title('Polling Rate')
        self._poll_row.set_model(
            Gtk.StringList.new([f'{hz} Hz' for hz in caps.polling_rates])
        )
        self._poll_row.set_tooltip_text(
            '1000Hz: Balanced latency and battery life; stable on all PCs.\n'
            '4000Hz / 8000Hz: Smooth tracking and lowest latency; drains '
            'battery fast.\n\n'
            'A high polling rate requires a high-end CPU to prevent '
            'stutters. On Linux, 8000Hz may cause severe lag in non-native '
            '(Proton/Wine) games.')
        global_group.add(self._poll_row)

        self._debounce_row = None
        if caps.has_debounce:
            lo, hi = caps.debounce_range
            row, self._debounce_row = self._make_slider_row(
                'Debounce', f'milliseconds ({lo} – {hi})', lo, hi, 1,
                format_value=lambda v: f'{int(v)} ms')
            row.set_tooltip_text(
                'Adjusts the delay buffer (in ms) to prevent accidental '
                'double-clicks or slam-clicks.\n\n'
                'Lower (0-2ms): Fastest response time; best for Optical switches.\n'
                'Higher (3-5ms+): Eliminates chatter or accidental clicks; '
                'required for older Mechanical switches.')
            global_group.add(row)

        self._angle_row = None
        if caps.has_angle_snap:
            self._angle_row = Adw.SwitchRow()
            self._angle_row.set_title('Angle Snap')
            self._angle_row.set_subtitle('Straightens cursor movement to horizontal/vertical lines')
            self._angle_row.set_tooltip_text('May add latency, not recommended for gaming')
            global_group.add(self._angle_row)

        self._ripple_row = None
        if caps.has_ripple_control:
            self._ripple_row = Adw.SwitchRow()
            self._ripple_row.set_title('Ripple Control')
            self._ripple_row.set_subtitle('Smooths out sensor jitter at low speeds')
            self._ripple_row.set_tooltip_text('May add latency, not recommended for gaming')
            global_group.add(self._ripple_row)

        self._motion_row = None
        if caps.has_motion_sync:
            self._motion_row = Adw.SwitchRow()
            self._motion_row.set_title('Motion Sync')
            self._motion_row.set_subtitle('Synchronises sensor reads with USB polling (Recommended)')
            self._motion_row.set_tooltip_text(
                'Great for tracking smoothness at 1000Hz, but should be '
                'disabled if you run at 8K polling rate to guarantee the '
                'lowest possible latency')
            global_group.add(self._motion_row)

        self._turbo_row = None
        if caps.has_turbo:
            self._turbo_row = Adw.SwitchRow()
            self._turbo_row.set_title('Turbo Mode')
            # Pulsar's own description, attributed because it is theirs and
            # nothing here has measured it (support.pulsar.gg, "What is
            # Turbo Mode?"): "a consistent 20,000 FPS sensor scanning rate",
            # where otherwise the rate follows DPI and polling rate and "may
            # drop to values like 13KHz or even below 1KHz", and "a higher
            # energy demand, which translates into having to charge your
            # battery more often".
            #
            # Scoped on purpose.  That article lists Turbo Mode as beta for
            # "CrazyLight, TenZ, and X2F", and this app also exposes the
            # 0xB5 register on the Feinmann Noctua, which is in none of those
            # lines - it is there because the register was seen round-tripping
            # in a capture of that mouse, which says the byte exists, not
            # that the sensor does what the article describes.  So the figure
            # is shown where Pulsar claims it, and the Noctua's row says only
            # what is true of every mouse here.
            if 'crazylight' in caps.name.lower().replace(' ', ''):
                self._turbo_row.set_subtitle(
                    'Holds the sensor at 20,000 FPS whatever the DPI and '
                    'polling rate — Pulsar')
                self._turbo_row.set_tooltip_text(
                    'Pulsar describe Turbo Mode as locking the sensor\'s scan '
                    'rate, which otherwise follows DPI and polling rate and '
                    'can fall below 1 kHz, at the cost of charging more '
                    'often. Nothing here has measured it.')
            else:
                self._turbo_row.set_subtitle(
                    'Pulsar Fusion offers this; what it changes on this '
                    'mouse has not been measured')
            global_group.add(self._turbo_row)

        # A slider rather than a switch: the one mouse with a fan runs it at
        # several speeds, and 0 is off - the same shape Fusion gives it.
        self._fan_row = None
        if caps.fan_range is not None:
            lo, hi = caps.fan_range
            row, self._fan_row = self._make_slider_row(
                'Fan Mode', 'Speed of the mouse\'s cooling fan',
                lo, hi, 1, snap=True,
                format_value=lambda v: 'Off' if int(v) == lo else str(int(v)))
            global_group.add(row)

        # LOD lives here (not on the Customize tab with the rest of
        # "Profile Settings") to match Fusion's own Performance tab, which
        # groups Lift-off Distance with DPI/polling rate rather than LED.
        tracking_group = Adw.PreferencesGroup()
        tracking_group.set_title('Tracking')

        self._lod_row = None
        if caps.lod_values and caps.lod_step:
            lo, hi = caps.lod_values[0], caps.lod_values[-1]
            row, self._lod_row = self._make_slider_row(
                'Lift-off Distance', 'Height at which tracking stops when lifting the mouse',
                lo, hi, caps.lod_step, format_value=lambda v: f'{v:.1f} mm')
            row.set_tooltip_text(
                'Lower (0.7-1.0mm): Prevents unwanted cursor drift when '
                'resetting your mouse; ideal for low-sensitivity gaming.\n\n'
                'Higher (1.5-2.0mm): Prevents sensor skipping on textured '
                'pads or when using thick aftermarket skates.')
            tracking_group.add(row)
        elif caps.lod_values:
            self._lod_row = Adw.ComboRow()
            self._lod_row.set_title('Lift-off Distance')
            self._lod_row.set_subtitle('Height at which tracking stops when lifting the mouse')
            self._lod_row.set_model(
                Gtk.StringList.new([f'{v} mm' for v in caps.lod_values])
            )
            tracking_group.add(self._lod_row)

        dpi_group = Adw.PreferencesGroup()
        dpi_group.set_title('DPI Stages')

        self._stage_count_row = Adw.SpinRow.new_with_range(1, caps.max_dpi_stages, 1)
        self._stage_count_row.set_title('Number of Stages')
        self._stage_count_row.connect('notify::value', self._on_stage_count_changed)
        dpi_group.add(self._stage_count_row)

        self._active_stage_row = Adw.ComboRow()
        self._active_stage_row.set_title('Active Stage')
        self._active_stage_row.set_model(
            Gtk.StringList.new([f'Stage {i}' for i in range(1, caps.max_dpi_stages + 1)])
        )
        dpi_group.add(self._active_stage_row)

        self._dpi_rows = []
        self._color_buttons = []
        for i in range(1, caps.max_dpi_stages + 1):
            row = Adw.SpinRow.new_with_range(caps.dpi_min, caps.dpi_max, caps.dpi_step)
            row.set_title(f'Stage {i}')
            if caps.has_stage_colors:
                color_btn = _ColorPickerButton()
                color_btn.set_valign(Gtk.Align.CENTER)
                color_btn.set_tooltip_text(f'Stage {i} LED color')
                row.add_suffix(color_btn)
                self._color_buttons.append(color_btn)
            dpi_group.add(row)
            self._dpi_rows.append(row)

        groups = [global_group]
        if caps.lod_values:
            groups.append(tracking_group)
        groups.append(dpi_group)

        self._accel_row = None
        self._speed_row = None
        if _is_gnome_detected():
            os_group = Adw.PreferencesGroup()
            os_group.set_title('Desktop Mouse Settings')
            os_group.set_description('System-wide GNOME settings (affects all mice)')

            self._accel_row = Adw.ComboRow()
            self._accel_row.set_title('Acceleration Profile')
            self._accel_row.set_subtitle('Use "Flat" for raw input (recommended for gaming)')
            self._accel_row.set_model(Gtk.StringList.new(['Flat (raw)', 'Adaptive (default)']))
            os_group.add(self._accel_row)

            adj_speed = Gtk.Adjustment(lower=-1.0, upper=1.0, step_increment=0.05,
                                       page_increment=0.1)
            self._speed_row = Adw.SpinRow(adjustment=adj_speed, digits=2)
            self._speed_row.set_title('Pointer Speed')
            self._speed_row.set_subtitle('Multiplier from -1.0 (slow) to 1.0 (fast), 0 = no change')
            os_group.add(self._speed_row)

            speed_apply = _button_row()
            speed_apply.set_title('Apply Desktop Settings')
            speed_apply.connect('activated', self._on_os_apply)
            os_group.add(speed_apply)

            groups.append(os_group)
            self._load_os_settings()

        self._hypr_accel_row = None
        self._hypr_speed_row = None
        if _is_hyprland_detected():
            hypr_group = Adw.PreferencesGroup()
            hypr_group.set_title('Hyprland Mouse Settings')

            self._hypr_accel_row = Adw.ComboRow()
            self._hypr_accel_row.set_title('Acceleration Profile')
            self._hypr_accel_row.set_subtitle('Use "Flat" for raw input (recommended for gaming)')
            self._hypr_accel_row.set_model(Gtk.StringList.new(['Flat (raw)', 'Adaptive (default)']))
            hypr_group.add(self._hypr_accel_row)

            adj_hypr_speed = Gtk.Adjustment(lower=-1.0, upper=1.0, step_increment=0.05,
                                            page_increment=0.1)
            self._hypr_speed_row = Adw.SpinRow(adjustment=adj_hypr_speed, digits=2)
            self._hypr_speed_row.set_title('Sensitivity')
            self._hypr_speed_row.set_subtitle('Multiplier from -1.0 (slow) to 1.0 (fast), 0 = no change')
            hypr_group.add(self._hypr_speed_row)

            hypr_apply = _button_row()
            hypr_apply.set_title('Apply Hyprland Settings')
            hypr_apply.set_tooltip_text(
                f'Applied live via hyprctl, and written to {self._HYPR_CONF_PATH} '
                'so it persists - add "source = ~/.config/hypr/'
                'pulsar-mouse-input.conf" to your hyprland.conf once so it '
                'takes effect on restart too')
            hypr_apply.connect('activated', self._on_hypr_apply)
            hypr_group.add(hypr_apply)

            groups.append(hypr_group)
            self._load_hypr_settings()

        self._kde_accel_row = None
        self._kde_speed_row = None
        if _is_kde_detected():
            kde_group = Adw.PreferencesGroup()
            kde_group.set_title('KDE Plasma Mouse Settings')
            kde_group.set_description(
                'Written to kcminputrc - persists across restarts, but '
                'requires kwriteconfig5/6 to be installed')

            self._kde_accel_row = Adw.ComboRow()
            self._kde_accel_row.set_title('Acceleration Profile')
            self._kde_accel_row.set_subtitle('Use "Flat" for raw input (recommended for gaming)')
            self._kde_accel_row.set_model(Gtk.StringList.new(['Flat (raw)', 'Adaptive (default)']))
            kde_group.add(self._kde_accel_row)

            adj_kde_speed = Gtk.Adjustment(lower=-1.0, upper=1.0, step_increment=0.05,
                                           page_increment=0.1)
            self._kde_speed_row = Adw.SpinRow(adjustment=adj_kde_speed, digits=2)
            self._kde_speed_row.set_title('Pointer Acceleration')
            self._kde_speed_row.set_subtitle('Multiplier from -1.0 (slow) to 1.0 (fast), 0 = no change')
            kde_group.add(self._kde_speed_row)

            kde_apply = _button_row()
            kde_apply.set_title('Apply KDE Settings')
            kde_apply.connect('activated', self._on_kde_apply)
            kde_group.add(kde_apply)

            groups.append(kde_group)
            self._load_kde_settings()

        return self._wrap_page(*groups)

    def _load_os_settings(self):
        import subprocess
        try:
            accel = subprocess.check_output(
                ['gsettings', 'get', 'org.gnome.desktop.peripherals.mouse', 'accel-profile'],
                text=True).strip().strip("'")
            speed = subprocess.check_output(
                ['gsettings', 'get', 'org.gnome.desktop.peripherals.mouse', 'speed'],
                text=True).strip()
            # try/finally: a raise between the two assignments (float() on
            # unexpected gsettings output, say) would otherwise leave
            # _building stuck True inside this bare except, silently
            # disabling every change handler in the window - see
            # _populate_global() for the same fix.
            self._building = True
            try:
                self._accel_row.set_selected(0 if accel == 'flat' else 1)
                self._speed_row.set_value(float(speed))
            finally:
                self._building = False
        except Exception:
            pass

    def _on_os_apply(self, _row):
        import subprocess
        accel = 'flat' if self._accel_row.get_selected() == 0 else 'adaptive'
        speed = self._speed_row.get_value()
        try:
            subprocess.run(['gsettings', 'set', 'org.gnome.desktop.peripherals.mouse',
                            'accel-profile', accel], check=True)
            subprocess.run(['gsettings', 'set', 'org.gnome.desktop.peripherals.mouse',
                            'speed', str(speed)], check=True)
            self._show_toast('Desktop settings applied')
        except Exception as e:
            self._show_error(f'Could not apply desktop settings: {e}')

    # Dedicated snippet file rather than editing hyprland.conf directly -
    # that file's structure varies too much per user (multiple `input {}`
    # blocks, source-split configs, comments) to safely locate-and-patch
    # without risking corrupting something we don't understand. Requires a
    # one-time `source = ~/.config/hypr/pulsar-mouse-input.conf` line in
    # the user's own hyprland.conf, same pattern many other Hyprland addon
    # tools use for the same reason.
    _HYPR_CONF_PATH = os.path.expanduser('~/.config/hypr/pulsar-mouse-input.conf')

    def _load_hypr_settings(self):
        import subprocess, json
        try:
            accel_raw = json.loads(subprocess.check_output(
                ['hyprctl', 'getoption', 'input:accel_profile', '-j'], text=True))
            speed_raw = json.loads(subprocess.check_output(
                ['hyprctl', 'getoption', 'input:sensitivity', '-j'], text=True))
            accel = accel_raw.get('str', 'adaptive')
            speed = speed_raw.get('float', 0.0)
            # try/finally for the same reason as _load_os_settings() above.
            self._building = True
            try:
                self._hypr_accel_row.set_selected(0 if accel == 'flat' else 1)
                self._hypr_speed_row.set_value(speed)
            finally:
                self._building = False
        except Exception:
            pass

    def _on_hypr_apply(self, _row):
        import subprocess
        accel = 'flat' if self._hypr_accel_row.get_selected() == 0 else 'adaptive'
        speed = self._hypr_speed_row.get_value()
        try:
            # Live effect, immediately - runtime-only, hence also writing
            # the snippet file below for the setting to survive a restart.
            subprocess.run(['hyprctl', 'keyword', 'input:accel_profile', accel], check=True)
            subprocess.run(['hyprctl', 'keyword', 'input:sensitivity', f'{speed:.6f}'], check=True)
            with open(self._HYPR_CONF_PATH, 'w') as f:
                f.write(
                    'input {\n'
                    f'    sensitivity = {speed:.6f}    # Range: -1.0 to 1.0 (0 = default)\n'
                    f'    accel_profile = {accel} # Optional: removes mouse acceleration ("flat" or "adaptive")\n'
                    '}\n'
                )
            self._show_toast('Hyprland settings applied')
        except Exception as e:
            self._show_error(f'Could not apply Hyprland settings: {e}')

    def _load_kde_settings(self):
        import subprocess, shutil
        reader = shutil.which('kreadconfig6') or shutil.which('kreadconfig5')
        if reader is None:
            return
        try:
            flat = subprocess.check_output(
                [reader, '--file', 'kcminputrc', '--group', 'Mouse',
                 '--key', 'XLbInptAccelProfileFlat', '--default', 'false'],
                text=True).strip()
            speed = subprocess.check_output(
                [reader, '--file', 'kcminputrc', '--group', 'Mouse',
                 '--key', 'XLbInptPointerAcceleration', '--default', '0.0'],
                text=True).strip()
            # try/finally for the same reason as _load_os_settings() above.
            self._building = True
            try:
                self._kde_accel_row.set_selected(0 if flat == 'true' else 1)
                self._kde_speed_row.set_value(float(speed))
            finally:
                self._building = False
        except Exception:
            pass

    def _on_kde_apply(self, _row):
        import subprocess, shutil
        writer = shutil.which('kwriteconfig6') or shutil.which('kwriteconfig5')
        if writer is None:
            self._show_error('kwriteconfig5/6 not found - cannot write KDE settings')
            return
        flat = 'true' if self._kde_accel_row.get_selected() == 0 else 'false'
        speed = self._kde_speed_row.get_value()
        try:
            subprocess.run([writer, '--file', 'kcminputrc', '--group', 'Mouse',
                            '--key', 'XLbInptAccelProfileFlat', flat], check=True)
            subprocess.run([writer, '--file', 'kcminputrc', '--group', 'Mouse',
                            '--key', 'XLbInptPointerAcceleration', str(speed)], check=True)
            # Best-effort live reload - harmless no-op if kwin isn't the
            # compositor or the dbus call isn't available; the config file
            # write above is what actually matters for persistence.
            for qdbus in ('qdbus6', 'qdbus'):
                if shutil.which(qdbus):
                    subprocess.run([qdbus, 'org.kde.KWin', '/KWin', 'reconfigure'])
                    break
            self._show_toast('KDE settings applied')
        except Exception as e:
            self._show_error(f'Could not apply KDE settings: {e}')

    def _build_customize_page(self):
        caps = self._caps

        led_group = Adw.PreferencesGroup()
        led_group.set_title('LED')

        # LED brightness - shown/edited as 0-100%, converted to the
        # device's raw brightness_range (usually 0-255) at apply/reload
        # time (see _apply()/_populate_profile()) so the on-wire value and
        # the on-screen value don't have to match.
        self._bright_row = None
        if caps.has_led:
            row, self._bright_row = self._make_slider_row(
                'LED Brightness', '', 0, 100, 5,
                format_value=lambda v: f'{int(v)}%')
            led_group.add(row)

        self._led_row = None
        if caps.has_led and caps.led_effects:
            self._led_row = Adw.ComboRow()
            self._led_row.set_title('LED Effect')
            self._led_row.set_model(
                Gtk.StringList.new([e.capitalize() for e in caps.led_effects])
            )
            self._led_row.connect('notify::selected', self._on_led_changed)
            led_group.add(self._led_row)

        # Breathe speed - self._breathe_row is the Gtk.Scale (get_value/
        # set_value, as elsewhere), self._breathe_row_container is the
        # wrapping Adw.ActionRow (title + slider together) - the visibility
        # toggle below needs to hide/show the whole row, not just the
        # slider inside it.
        self._breathe_row = None
        self._breathe_row_container = None
        if caps.has_led and caps.has_breathe_speed:
            lo, hi = caps.breathe_speed_range
            self._breathe_row_container, self._breathe_row = self._make_slider_row(
                'Pulse Speed', '', lo, hi, 1,
                marks=[(lo, 'Slow'), (hi, 'Fast')])
            self._breathe_row.set_draw_value(False)
            self._breathe_row_container.set_visible(False)
            led_group.add(self._breathe_row_container)

        btn_group = Adw.PreferencesGroup()
        btn_group.set_title('Button Bindings')
        btn_group.set_description('Click a button to remap it')

        self._btn_rows = {}
        for btn_name, btn_id in caps.buttons.items():
            row = Adw.ActionRow()
            label = caps.button_labels.get(btn_name, btn_name.capitalize())
            row.set_title(label)
            row.set_subtitle('–')
            row.set_activatable(True)
            row.add_suffix(Gtk.Image.new_from_icon_name('go-next-symbolic'))
            row.connect('activated', self._on_button_row_activated, btn_id, label)
            btn_group.add(row)
            self._btn_rows[btn_id] = row

        groups = []
        if caps.has_led:
            groups.append(led_group)
        groups.append(btn_group)
        return self._wrap_page(*groups)

    _AUTOSTART_PATH = os.path.expanduser('~/.config/autostart/pulsar-mouse.desktop')
    _AUTOSTART_CONTENT = """\
[Desktop Entry]
Name=Pulsar Mouse
Comment=Pulsar Mouse system-tray applet
Exec={exec}
Icon=input-mouse
Type=Application
X-GNOME-Autostart-enabled=true
"""

    def _autostart_enabled(self):
        return os.path.exists(self._AUTOSTART_PATH)

    def _set_autostart(self, enabled):
        if enabled:
            os.makedirs(os.path.dirname(self._AUTOSTART_PATH), exist_ok=True)
            with open(self._AUTOSTART_PATH, 'w') as f:
                f.write(self._AUTOSTART_CONTENT.format(
                    exec=autostart_command(load_settings())))
        else:
            os.remove(self._AUTOSTART_PATH)

    def _on_autostart_row_toggled(self, row, _pspec):
        if row.get_active() != self._autostart_enabled():
            self._set_autostart(row.get_active())
        self._start_in_tray_row.set_sensitive(row.get_active())

    def _on_start_in_tray_toggled(self, row, _pspec):
        save_settings({'start_in_tray': row.get_active()})
        # Keep an existing login file in step with the switch.
        if self._autostart_enabled():
            self._set_autostart(True)

    def _on_tray_percent_toggled(self, row, _pspec):
        save_settings({'tray_percent': row.get_active()})
        # Redraw now rather than at the next battery reading.
        app = self.get_application()
        if app is not None:
            app._apply_tray_percent()

    def _on_low_battery_setting_changed(self, _row, _pspec):
        notify = self._low_battery_notify_row.get_active()
        # The threshold and the resident switch only mean something once
        # the warning is on. They stay visible so the page shows what
        # turning it on will do.
        self._low_battery_percent_row.set_sensitive(notify)
        self._low_battery_resident_row.set_sensitive(notify)
        save_settings({
            'low_battery_notify': notify,
            'low_battery_percent': int(self._low_battery_percent_row.get_value()),
            'low_battery_resident': self._low_battery_resident_row.get_active(),
        })

    def _build_tools_page(self):
        caps = self._caps

        # Connected after the values are set: setting them must not write
        # a file, or opening Tools would create a config the user never
        # touched.  Same for the login desktop file.
        settings = load_settings()

        startup_group = Adw.PreferencesGroup()
        self._autostart_row = Adw.SwitchRow()
        self._autostart_row.set_title('Start on Login')
        self._autostart_row.set_active(self._autostart_enabled())
        startup_group.add(self._autostart_row)

        self._start_in_tray_row = Adw.SwitchRow()
        self._start_in_tray_row.set_title('Start in Tray')
        self._start_in_tray_row.set_subtitle(
            'On login, show the tray icon and leave the window closed')
        self._start_in_tray_row.set_active(settings['start_in_tray'])
        self._start_in_tray_row.set_sensitive(self._autostart_row.get_active())
        self._start_in_tray_row.connect(
            'notify::active', self._on_start_in_tray_toggled)
        startup_group.add(self._start_in_tray_row)
        self._autostart_row.connect(
            'notify::active', self._on_autostart_row_toggled)

        tray_group = Adw.PreferencesGroup()
        tray_group.set_title('Tray Icon')
        self._tray_percent_row = Adw.SwitchRow()
        self._tray_percent_row.set_title('Battery Percentage in Tray')
        self._tray_percent_row.set_subtitle(
            'Show the number in place of the mouse icon')
        self._tray_percent_row.set_active(settings['tray_percent'])
        self._tray_percent_row.connect(
            'notify::active', self._on_tray_percent_toggled)
        tray_group.add(self._tray_percent_row)

        battery_group = Adw.PreferencesGroup()
        battery_group.set_title('Low Battery')
        battery_group.set_description(
            'One notification when the battery falls to the threshold')

        self._low_battery_notify_row = Adw.SwitchRow()
        self._low_battery_notify_row.set_title('Low Battery Warning')
        self._low_battery_notify_row.set_active(settings['low_battery_notify'])

        self._low_battery_percent_row = Adw.SpinRow.new_with_range(
            LOW_BATTERY_PERCENT_MIN, LOW_BATTERY_PERCENT_MAX,
            LOW_BATTERY_PERCENT_STEP)
        self._low_battery_percent_row.set_title('Threshold')
        self._low_battery_percent_row.set_subtitle('Battery percentage')
        self._low_battery_percent_row.set_value(settings['low_battery_percent'])

        self._low_battery_resident_row = Adw.SwitchRow()
        self._low_battery_resident_row.set_title(
            'Keep the warning until I dismiss it')
        self._low_battery_resident_row.set_active(settings['low_battery_resident'])

        notify = settings['low_battery_notify']
        self._low_battery_percent_row.set_sensitive(notify)
        self._low_battery_resident_row.set_sensitive(notify)
        self._low_battery_notify_row.connect(
            'notify::active', self._on_low_battery_setting_changed)
        self._low_battery_percent_row.connect(
            'notify::value', self._on_low_battery_setting_changed)
        self._low_battery_resident_row.connect(
            'notify::active', self._on_low_battery_setting_changed)
        battery_group.add(self._low_battery_notify_row)
        battery_group.add(self._low_battery_percent_row)
        battery_group.add(self._low_battery_resident_row)

        diagnostics_group = Adw.PreferencesGroup()
        diagnostics_group.set_title('Diagnostics')

        test_row = _button_row()
        test_row.set_title('Test Input')
        test_row.connect('activated', self._on_test_clicked)
        diagnostics_group.add(test_row)

        if caps.has_reset:
            reset_row = _button_row()
            reset_row.set_title('Reset to Factory Defaults')
            reset_row.add_css_class('destructive-action')
            reset_row.connect('activated', self._on_reset_clicked)
            diagnostics_group.add(reset_row)

        io_group = Adw.PreferencesGroup()
        io_group.set_title('Profile Import / Export')
        io_group.set_description(
            'Save the current profile\'s settings to a JSON file, or load them from one')

        export_row = _button_row()
        export_row.set_title('Export Profile to JSON')
        export_row.connect('activated', self._on_export_clicked)
        io_group.add(export_row)

        import_row = _button_row()
        import_row.set_title('Import Profile from JSON')
        import_row.connect('activated', self._on_import_clicked)
        io_group.add(import_row)

        return self._wrap_page(startup_group, tray_group, battery_group, diagnostics_group, io_group)

    def _build_power_page(self):
        device = self._device
        self._power_saving_row = None
        self._low_power_row = None
        groups = []

        if _power_saving_supported(device) or hasattr(device, 'set_low_power_threshold'):
            power_group = Adw.PreferencesGroup()
            power_group.set_title('Power Management')
            power_group.set_description('Wireless power-saving behaviour')

            if _power_saving_supported(device):
                lo, hi, step = device.capabilities.power_saving_range
                row, self._power_saving_row = self._make_slider_row(
                    'Wireless Power Saving',
                    f'Inactivity before the mouse sleeps '
                    f'({_describe_seconds(lo)} – {_describe_seconds(hi)})',
                    lo, hi, step, snap=True,
                    format_value=lambda v: f'{int(v) // 60}:{int(v) % 60:02d}')
                power_group.add(row)

            if hasattr(device, 'set_low_power_threshold'):
                row, self._low_power_row = self._make_slider_row(
                    'Low Power Mode',
                    'Battery percentage that triggers low power mode',
                    0, 100, 5, snap=True)
                power_group.add(row)

            groups.append(power_group)

        return self._wrap_page(*groups)

    # ── Home tab live updates ───────────────────────────────────────────

    def _start_home_updates(self):
        """The hidraw listener below is independent of the tray's own
        (PulsarMouseApp._hidraw_listener) - deliberately not shared, so
        this window stays self-contained regardless of whether a tray
        exists. hidraw supports multiple concurrent readers, so a second
        listener on the same device is safe, just a bit redundant.

        The periodic *battery* poll is NOT duplicated the same way - it's
        driven entirely by PulsarMouseApp._set_battery_label() (see its
        call into _set_home_battery()), since the tray is always built
        alongside this window (see _on_activate()) and there's no reason
        to read the same USB endpoint twice on the same timer.
        """
        device = self._device
        if device is None:
            return
        self._refresh_home_battery()
        threading.Thread(target=self._home_hidraw_listener, daemon=True).start()

    def _refresh_home_battery(self):
        device = self._device
        if device is None or not hasattr(device, 'get_power'):
            return

        def _read():
            try:
                with _USB_LOCK:
                    device.open()
                    try:
                        pwr = device.get_power()
                    finally:
                        device.close()
                GLib.idle_add(self._set_home_battery, pwr)
            except Exception:
                pass
        threading.Thread(target=_read, daemon=True).start()

    def _set_home_battery(self, pwr):
        if self._home_battery_row is None:
            return
        pct = pwr['battery_percent']
        charging = pwr['power_connected']
        label = '  (charging)' if charging else ''
        self._home_battery_row.set_subtitle(f'{pct}%{label}')
        if self._home_battery_icon is not None:
            self._home_battery_icon.set_from_icon_name(_battery_icon_name(pct, charging))

    def _refresh_firmware_version(self):
        device = self._device
        if device is None or self._model_row is None:
            return

        def _read():
            try:
                with _USB_LOCK:
                    device.open()
                    try:
                        fw = device.get_firmware_version()
                    finally:
                        device.close()
                if fw != 'unknown':
                    def _show_fw(v):
                        self._model_row.set_tooltip_text(f'Firmware {v}')
                    GLib.idle_add(_show_fw, fw)
            except Exception:
                pass
        threading.Thread(target=_read, daemon=True).start()

    def _home_hidraw_listener(self):
        # Only ever acts on signal_percent events (unlike the tray's own
        # _hidraw_listener, which also handles DPI) - gated on get_power,
        # not find_hidraw, for the same reason as _home_signal_row's
        # construction above: find_hidraw's base-class default makes
        # hasattr() on it true for every driver, wired or wireless.
        # The row is also absent on a wireless device whose family has no
        # signal channel at all (capabilities.reports_signal_quality), and
        # then this thread has nothing to do and exits immediately.
        #
        # This thread owns its fd exclusively, start to finish - opens
        # it, and is the only thing that ever closes it. Shutdown is
        # cooperative: _on_close_request just sets self._home_hidraw_stop
        # and this loop notices it within one select() timeout (at most
        # ~1s), rather than another thread reaching in to close the fd
        # itself to unblock a plain blocking read() - Linux doesn't
        # guarantee that actually wakes a concurrent read() promptly (see
        # close(2)), and it invited a check-then-act double-close race on
        # top. A single stop flag has neither problem.
        device = self._device
        if device is None or self._home_signal_row is None:
            return
        if not _reports_events(device):
            return
        # Waits for the node and reopens it, rather than giving up - see
        # _reports_events() for what takes it away at startup, and note that
        # the mouse leaving the bus does the same thing.  This one used to
        # open once and return on the first read error, which the other two
        # listeners (the tray's and the Input Test dialog's) both learned not
        # to do: @f-o-o-g-s moved the dongle to another port and the Signal
        # row on Home stopped for the life of the window, while those two
        # came back on their own (#21).
        last_update = 0.0
        while not self._home_hidraw_stop:
            path = device.find_hidraw()
            if not path:
                self._sleep_unless_stopped(1.0)
                continue
            try:
                fd = os.open(path, os.O_RDONLY)
            except OSError:
                self._sleep_unless_stopped(1.0)
                continue
            try:
                while not self._home_hidraw_stop:
                    ready, _w, _x = select.select([fd], [], [], 1.0)
                    if not ready:
                        continue  # timeout - a chance to re-check the stop flag
                    data = os.read(fd, 256)
                    if not data:
                        break       # node gone; find it again
                    event = device.parse_hidraw_event(data)
                    if event and 'signal_percent' in event:
                        now = time.monotonic()
                        if now - last_update >= _SIGNAL_UPDATE_INTERVAL:
                            last_update = now
                            GLib.idle_add(self._set_home_signal, event['signal_percent'])
            except OSError:
                # Both ways the node can end: something else claiming the
                # interface, and - the common one - the mouse leaving the
                # bus.  hidraw_read() returns -EIO once the device is gone
                # and hidraw_poll() sets EPOLLERR|EPOLLHUP, so select()
                # wakes and the read raises rather than returning empty;
                # @f-o-o-g-s logged EIO here on both listeners at both
                # unplugs (#21).  The empty-read break above is the rarer
                # path, not the main one.
                pass
            finally:
                os.close(fd)
            self._sleep_unless_stopped(1.0)

    def _sleep_unless_stopped(self, seconds):
        """Sleep, but keep _home_hidraw_stop as responsive as select()'s timeout."""
        deadline = time.monotonic() + seconds
        while not self._home_hidraw_stop and time.monotonic() < deadline:
            time.sleep(0.1)

    def _set_home_signal(self, pct):
        if self._home_signal_row is None:
            return
        self._home_signal_row.set_subtitle(f'{pct}%  —  {_connection_quality_label(pct)}')

    def _make_slider_row(self, title, subtitle, lo, hi, step,
                         format_value=None, marks=None, snap=False):
        """An Adw.ActionRow with a real Gtk.Scale slider as its suffix,
        rather than a SpinRow's +/- stepper. Gtk.Scale (a Gtk.Range
        subclass) already has the same get_value()/set_value() API a
        SpinRow does, so callers can use the returned scale exactly like
        the SpinRow fields elsewhere in this file - no other code needs
        to know the difference.

        `format_value(value) -> str`, if given, replaces the plain numeric
        readout (e.g. seconds -> "4:30", a raw 0-255 brightness -> "62%").
        `marks`, if given, is a list of (value, label) endpoint captions
        drawn below the trough (e.g. [(0, 'Slow'), (100, 'Fast')]) -
        these are direction cues alongside the numeric readout, not a
        replacement for it. `snap`, if True, rounds the value to the
        nearest multiple of `step` (relative to `lo`) as the user drags -
        step_increment on its own only affects keyboard/scroll-wheel
        nudges, not mouse-drag positioning, which GtkRange otherwise
        computes continuously from pointer position.
        """
        row = Adw.ActionRow()
        row.set_title(title)
        row.set_subtitle(subtitle)
        adj = Gtk.Adjustment(lower=lo, upper=hi, step_increment=step,
                             page_increment=step * 2)
        scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=adj)
        scale.set_valign(Gtk.Align.CENTER)
        scale.set_hexpand(True)
        scale.set_size_request(180, -1)
        for mark_value, label in (marks or []):
            scale.add_mark(mark_value, Gtk.PositionType.BOTTOM, label)
        if snap:
            def _snap(s, _step=step, _lo=lo):
                # Skip while populating from a real device read (see
                # _populate_global()'s self._building guard) - the stored
                # value on real hardware isn't guaranteed to already be a
                # step multiple (seen e.g. 297s power-saving, not a
                # multiple of 30), and snapping it here would silently
                # change what the next Apply writes back to the device
                # without the user ever touching this slider.
                if self._building:
                    return
                snapped = _lo + round((s.get_value() - _lo) / _step) * _step
                if snapped != s.get_value():
                    s.set_value(snapped)
            scale.connect('value-changed', _snap)
        if format_value is not None:
            # GtkScale's own "format-value" is a C-only vfunc, not
            # connectable as a signal in this GI binding (raises
            # "unknown signal name" at runtime) - a plain label kept in
            # sync via the standard value-changed signal works everywhere.
            scale.set_draw_value(False)
            value_label = Gtk.Label(label=format_value(adj.get_value()))
            value_label.set_valign(Gtk.Align.CENTER)
            value_label.set_width_chars(5)
            scale.connect('value-changed',
                          lambda s: value_label.set_label(format_value(s.get_value())))
            row.add_suffix(scale)
            row.add_suffix(value_label)
        else:
            scale.set_digits(0)
            scale.set_draw_value(True)
            scale.set_value_pos(Gtk.PositionType.RIGHT)
            row.add_suffix(scale)
        # On the row, not the scale: a capture-phase controller on an
        # ancestor is what reliably beats GtkRange's own scroll handling.
        _dont_edit_on_scroll(row)
        return row, scale

    # ── UI event handlers ────────────────────────────────────────────────

    def _on_test_clicked(self, _row):
        dialog = InputTestDialog(transient_for=self, device=self._device)
        dialog.present()

    def _on_button_row_activated(self, _row, btn_id, label):
        current = self._btn_rows[btn_id].get_subtitle()
        dialog = RemapButtonDialog(
            transient_for=self, btn_label=label, current_spec=current,
            device=self._device,
            on_applied=lambda t, a1, a2: self._run_bg(
                lambda: self._do_remap_button(btn_id, t, a1, a2)))
        dialog.present()

    def _do_remap_button(self, btn_id, btn_type, a1, a2):
        # _close_dev() releases _USB_LOCK, so it has to run even if
        # something in here raises outside the except below (a
        # KeyError/GLib error, say) - otherwise the lock is never released
        # and every later USB operation in this process deadlocks. Same
        # try/finally in _do_reload/_do_reload_profile/_do_apply/_do_reset
        # and _on_export_finish, which all had the same shape.
        if not self._open_dev():
            return
        try:
            self._device.set_button(btn_id, btn_type, a1, a2, self._profile)
            t, ra1, ra2 = self._device.get_button(btn_id, self._profile)
            GLib.idle_add(self._btn_rows[btn_id].set_subtitle, self._device.describe_button(t, ra1, ra2))
            GLib.idle_add(self._show_toast, 'Button remapped')
        except Exception as e:
            GLib.idle_add(self._show_error, f'Remap error: {e}')
        finally:
            self._close_dev()

    def _on_profile_changed(self, combo, _param):
        if self._building:
            return
        self._profile = combo.get_selected() + 1
        GLib.idle_add(self._reload_profile)

    def _on_led_changed(self, combo, _param):
        if self._building:
            return
        caps = self._caps
        if caps and self._breathe_row_container:
            effects = caps.led_effects
            selected = effects[combo.get_selected()] if combo.get_selected() < len(effects) else ''
            # The breathing effect is always the last entry in led_effects,
            # by convention of every driver in this codebase (['off',
            # 'steady', 'breathe']) - checked by position rather than the
            # literal name in case a future driver ever needs a different
            # one.
            self._breathe_row_container.set_visible(selected == effects[-1])

    def _on_stage_count_changed(self, row, _param):
        if self._building:
            return
        n = int(row.get_value())
        for i, dpi_row in enumerate(self._dpi_rows):
            dpi_row.set_sensitive(i < n)

    def _on_reset_clicked(self, _row):
        dialog = Adw.AlertDialog()
        dialog.set_heading('Reset to Factory Defaults?')
        dialog.set_body(
            # "All profiles" was wrong on the X2A, where a reset leaves
            # the other profiles alone but takes the globals with it
            # (measured 2026-10-13).  Nordic models send a reset that
            # carries no profile at all, so there it may well be
            # everything — hence the last line rather than a promise.
            'This sends the firmware reset command to the mouse.\n'
            'This profile and the global settings - polling rate, debounce,\n'
            'angle snap, ripple control, motion sync - go back to factory\n'
            'defaults. On some models every profile does.'
        )
        dialog.add_response('cancel', 'Cancel')
        dialog.add_response('reset', 'Reset')
        dialog.set_response_appearance('reset', Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.connect('response', self._on_reset_response)
        dialog.present(self)

    def _on_reset_response(self, _dialog, response):
        if response == 'reset':
            self._run_bg(self._do_reset)

    def _on_export_clicked(self, _row):
        dialog = Gtk.FileDialog()
        dialog.set_title('Export Profile')
        dialog.set_initial_name(f'profile-{self._profile}.json')
        json_filter = Gtk.FileFilter()
        json_filter.set_name('JSON files')
        json_filter.add_pattern('*.json')
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(json_filter)
        dialog.set_filters(filters)
        dialog.save(self, None, self._on_export_finish)

    def _on_export_finish(self, dialog, result):
        try:
            gfile = dialog.save_finish(result)
        except GLib.Error:
            return
        path = gfile.get_path()
        profile = self._profile

        def _do():
            if not self._open_dev():
                return
            try:
                data = self._device.export_profile(profile)
            finally:
                self._close_dev()
            with open(path, 'w') as f:
                json.dump(data, f, indent=2)
            GLib.idle_add(self._show_toast, f'Profile {profile} exported')
        self._run_bg(_do)

    def _on_import_clicked(self, _row):
        dialog = Gtk.FileDialog()
        dialog.set_title('Import Profile')
        json_filter = Gtk.FileFilter()
        json_filter.set_name('JSON files')
        json_filter.add_pattern('*.json')
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(json_filter)
        dialog.set_filters(filters)
        dialog.open(self, None, self._on_import_finish)

    def _on_import_finish(self, dialog, result):
        try:
            gfile = dialog.open_finish(result)
        except GLib.Error:
            return
        path = gfile.get_path()
        profile = self._profile

        def _do():
            try:
                with open(path) as f:
                    data = json.load(f)
            except Exception as e:
                GLib.idle_add(self._show_error, f'Cannot read file: {e}')
                return
            if data.get('format') != 'pulsar-mouse-profile':
                GLib.idle_add(self._show_error, 'Not a valid profile file')
                return
            if not self._open_dev():
                return
            try:
                warnings = self._device.import_profile(profile, data)
            finally:
                self._close_dev()
            if warnings:
                msg = '\n'.join(warnings)
                GLib.idle_add(self._show_error, f'Imported with warnings:\n{msg}')
            else:
                GLib.idle_add(self._show_toast, f'Profile {profile} imported')
            GLib.idle_add(self._reload_profile)
        self._run_bg(_do)

    # ── Thread management ────────────────────────────────────────────────

    def _run_bg(self, fn):
        threading.Thread(target=fn, daemon=True).start()

    def _reload(self):
        # Set here as well as in the worker, and here first: a read queued
        # from the main thread is in flight from the moment it is queued,
        # not from whenever its thread gets round to starting - see
        # __init__'s own note on this.
        self._reload_in_flight = True
        self._run_bg(self._do_reload)

    # Floor on how often an unread page retries by itself - see
    # reload_if_unread().  A reload is twenty-odd USB reads holding
    # _USB_LOCK, and the signal it hangs off is the mouse's own battery
    # report, which arrives as often as the mouse feels like sending one.
    # A page that cannot load (readable battery, unreadable config) would
    # otherwise retry on every one of them.
    _UNREAD_RELOAD_INTERVAL = 10.0

    # How many goes the automatic reload gets, and how far apart.  One is
    # not enough: the report that proves the mouse is awake does not promise
    # its config registers answer yet - @f-o-o-g-s measured get_power()
    # timing out on the very push that woke an X3 (#21), and
    # @dbergPROTAKT's run B is what that looks like from the window, where a
    # single attempt failed and left the page empty with the mouse awake and
    # answering by hand a moment later (#13).  Same shape and spacing as the
    # tray's adoption read, for the same reason.
    _UNREAD_RELOAD_DELAY = 1.5

    def reload_if_unread(self) -> None:
        """Load the page now, if the first attempt found nobody home.

        The app calls this when its own read has just succeeded, which on a
        mouse that was asleep is the first moment anything is readable at
        all.  @dbergPROTAKT swapped cable for dongle on an idle Areson: the
        window came up on its error banner with nothing read, and "Reload
        from mouse" went on failing for as long as the mouse stayed asleep,
        because nothing retried it on its own (#13).  The tray's read is the
        one with a schedule behind it - see
        PulsarMouseApp._owe_initial_read() - so it does the noticing for
        both.
        """
        if self._device is None or self._dpi_loaded:
            return
        if self._reload_in_flight:
            # The page is unread because its own first read has not finished
            # yet, not because it failed.  The tray's read lands half a
            # second after the window is built, which on an awake mouse is
            # inside the window's own read - @f-o-o-g-s saw the two go out
            # back to back after a swap, 20 ms and 40 ms on the cable (#21).
            return
        now = time.monotonic()
        if now - self._unread_reload_at < self._UNREAD_RELOAD_INTERVAL:
            return
        self._unread_reload_at = now
        self._reload_unread(_INITIAL_READ_TRIES)

    def _reload_unread(self, tries_left: int) -> bool:
        """One go at an unread page, with the next one queued behind it.

        Runs on the main thread, which is what makes the check honest: the
        populate that would set _dpi_loaded goes through GLib.idle_add(), so
        a worker asking the question the moment _do_reload() returns can
        still see False on a read that worked.
        """
        if self._dpi_loaded or self._device is None:
            return False
        self._run_bg(lambda: self._do_reload_unread(tries_left))
        return False        # one-shot

    def _do_reload_unread(self, tries_left: int) -> None:
        self._do_reload()
        if tries_left > 1:
            GLib.timeout_add(int(self._UNREAD_RELOAD_DELAY * 1000),
                             self._reload_unread, tries_left - 1)

    def _reload_profile(self):
        self._run_bg(self._do_reload_profile)

    def _apply(self):
        caps = self._caps
        if not caps:
            return
        if self._dpi_loaded and not self._read_complete:
            # Read once and then re-read with something lost.  The widgets
            # hold the last complete pass, which on a profile switch is
            # another profile's values - and Apply writes them into this
            # one.  @f-o-o-g-s found it with profile 1 on 02 0a and profile
            # 2 on 02 07: switching left the row on 1 mm and Apply wrote
            # 02 0a over the 0.7, and a lost DPI read on profile 2 had
            # Apply write profile 1's stages into it (#24).  _dpi_loaded
            # only ever went back to False in __init__, so the whole-pass
            # rule from v0.1.21 guarded a window's first read and nothing
            # after it.
            self._show_error('Some settings could not be read from the '
                             'mouse — reload before applying')
            return
        if not self._dpi_loaded:
            # Nothing was ever read into these widgets, so what they hold is
            # what Adw.SpinRow starts at: every stage at capabilities.dpi_min
            # and all max_dpi_stages of them enabled.  Applying that writes
            # it to the mouse.  @dbergPROTAKT walked into the state it comes
            # from - a swap onto a sleeping Areson, whose open() times out in
            # _mem_read_all(), so the whole window read fails at once and the
            # page shows six stages at 50 DPI (#13).  The stage list and the
            # active stage always go out together on Apply, so there is no
            # subset of this worth writing.
            self._show_error('Nothing has been read from the mouse yet — '
                             'wake it and reload before applying')
            return
        num_stages = int(self._stage_count_row.get_value())
        poll_idx = self._poll_row.get_selected()
        s = {
            'poll_hz':    caps.polling_rates[poll_idx] if poll_idx < len(caps.polling_rates) else caps.polling_rates[-1],
            'profile':    self._profile,
            'num_stages': num_stages,
            'active':     min(self._active_stage_row.get_selected() + 1, num_stages),
            'dpi_values': [int(r.get_value()) for r in self._dpi_rows],
        }
        if self._home_mode_row is not None:
            self._home_mode_row.set_subtitle(f"{s['poll_hz']} Hz")
        if self._home_dpi_row is not None:
            self._home_dpi_row.set_subtitle(f"{s['dpi_values'][s['active'] - 1]} DPI")
        if self._debounce_row:
            s['debounce'] = int(self._debounce_row.get_value())
        if self._angle_row:
            s['angle'] = self._angle_row.get_active()
        if self._ripple_row:
            s['ripple'] = self._ripple_row.get_active()
        if self._motion_row:
            s['motion'] = self._motion_row.get_active()
        if self._turbo_row:
            s['turbo'] = self._turbo_row.get_active()
        if self._fan_row:
            s['fan'] = int(self._fan_row.get_value())
        if self._power_saving_row:
            s['power_saving'] = int(self._power_saving_row.get_value())
        if self._low_power_row:
            s['low_power'] = int(self._low_power_row.get_value())
        if self._lod_row:
            if caps.lod_step:
                s['lod'] = round(self._lod_row.get_value(), 1)
            else:
                s['lod'] = caps.lod_values[self._lod_row.get_selected()]
        if self._bright_row:
            lo, hi = caps.brightness_range
            pct = self._bright_row.get_value()
            s['brightness'] = round(lo + pct / 100 * (hi - lo))
        if self._led_row:
            s['led'] = caps.led_effects[self._led_row.get_selected()]
        if self._breathe_row:
            s['breathe'] = int(self._breathe_row.get_value())
        if self._color_buttons:
            colors = []
            for btn in self._color_buttons:
                rgba = btn.get_rgba()
                colors.append((round(rgba.red * 255), round(rgba.green * 255), round(rgba.blue * 255)))
            s['colors'] = colors
        self._run_bg(lambda: self._do_apply(s))

    def _sync_tray_menu(self) -> bool:
        app = self.get_application()
        if app is not None:
            app._sync_tray_menu()
        return False

    # ── USB workers (run in background threads) ──────────────────────────

    def _open_dev(self) -> bool:
        device = self._device
        if device is None:
            GLib.idle_add(self._show_error, 'No device available')
            return False
        _USB_LOCK.acquire()
        try:
            device.open()
            # Now that it is open it may be able to say what it is; a driver
            # that serves several models cannot until then.  True only on
            # the open that changes something, so this does not fire again.
            try:
                if device.refine_capabilities():
                    GLib.idle_add(self._capabilities_changed)
                    GLib.idle_add(self._sync_tray_menu)
            except Exception:
                pass            # a page built for the family still works
            GLib.idle_add(self._banner.set_revealed, False)
            return True
        except RuntimeError as e:
            _USB_LOCK.release()
            GLib.idle_add(self._show_error, str(e))
            return False
        except Exception as e:
            _USB_LOCK.release()
            GLib.idle_add(self._show_error, f'Error opening device: {e}')
            return False

    def _capabilities_changed(self) -> bool:
        """Build the pages again for what the device turned out to be.

        Everything in this window comes from capabilities - which rows
        exist, how many profiles the selector offers, what each range is -
        so a driver that learns better after being opened leaves the window
        describing the family rather than the mouse.  @bluesceada's Xlite V3
        was offered the X2A Wireless's two extra thumb buttons (#30).

        Runs on the main thread, after whatever read found this out: the
        pass that is running holds the widgets this would replace, and it is
        about to be redone against the new ones anyway.
        """
        if self._device is None:
            return False
        if self._reload_in_flight:
            GLib.timeout_add(100, self._capabilities_changed)
            return False
        caps = self._device.capabilities
        if caps == self._caps:
            return False
        self._caps = caps
        # No set_title(caps.name) here: the window title is the app's name
        # (KDE's taskbar text).  The mouse's new name reaches the window
        # through _build_ui() below, which rebuilds content_page with it as
        # the page title - that is what the header bar shows.
        #
        # The tray was built before the mouse was asked what it is, so its
        # title is the family's - the panel's tooltip would go on naming
        # the X2 CrazyLight while this window says X3 LHD.  Asked quietly:
        # a window never handed to GTK (a page built by a test without
        # __init__) raises rather than answering.
        try:
            app = self.get_application()
        except RuntimeError:
            app = None
        if app is not None:
            app._sync_tray_title()
        self._profile = min(self._profile, caps.num_profiles)
        # The rows below are new, so they hold their construction values and
        # nothing has been read into them - the v0.1.21 rule starts over, or
        # Apply would write a page that was never filled.
        self._dpi_loaded = False
        self._read_complete = False
        self._build_ui()
        self._reload()
        return False

    def _close_dev(self):
        if self._device:
            try:
                self._device.close()
            except Exception:
                pass
        _USB_LOCK.release()

    def _read_and_populate_global(self):
        # Each field guarded independently via _read_field (same reasoning
        # as _do_reload_profile_inner() below) - a reload is 20+ individual
        # USB reads in quick succession, and a transient timeout on any one
        # of them (mouse's RF link briefly asleep) shouldn't blank out
        # every other already-successful field, including these. These
        # fields have no --profile N-style targeting at all (see cli.py's
        # own comment on this split, next to --status-json) - they always
        # reflect whichever profile is *actually* active on the device,
        # regardless of which profile's settings the rest of this window
        # is showing, so this needs re-running any time the active profile
        # might have changed, not just on a full window reload.
        caps = self._caps
        device = self._device
        poll_hz = self._read_field(device.get_polling_rate)
        debounce = self._read_field(device.get_debounce) if caps.has_debounce else None
        angle = self._read_field(device.get_angle_snap) if caps.has_angle_snap else None
        ripple = self._read_field(device.get_ripple_control) if caps.has_ripple_control else None
        motion = self._read_field(device.get_motion_sync) if caps.has_motion_sync else None
        power_saving = (self._read_field(device.get_power_saving_timeout)
                        if _power_saving_supported(device) else None)
        turbo = self._read_field(device.get_turbo_mode) if caps.has_turbo else None
        fan = self._read_field(device.get_fan_mode) if caps.fan_range is not None else None
        low_power = (self._read_field(device.get_low_power_threshold)
                    if hasattr(device, 'get_low_power_threshold') else None)
        GLib.idle_add(self._populate_global, poll_hz, debounce, angle, ripple, motion,
                      power_saving, low_power, turbo, fan)

    def _do_reload(self):
        self._reload_in_flight = True       # see reload_if_unread()
        try:
            if not self._open_dev():
                return
            try:
                self._read_lost = False     # see _read_field()
                self._sync_profile_from_device()
                self._read_and_populate_global()
                self._do_reload_profile_inner()
            finally:
                self._close_dev()
        finally:
            self._reload_in_flight = False

    def _sync_profile_from_device(self):
        """Put the profile selector on the profile the mouse is using.

        It always started on profile 1, so the Home page showed profile 1's
        DPI next to the active profile's polling rate, and - since selecting
        a profile here switches the mouse to it - the window and the mouse
        disagreed about which profile was live until the first click.
        Runs on every full reload, so the refresh button also picks up a
        change made with the mouse's own profile button.
        """
        if self._profile_combo is None:
            return
        try:
            active = self._device.get_active_profile()
        except Exception:
            return   # NotImplementedError on drivers without it: keep as is
        if not 1 <= active <= self._caps.num_profiles or active == self._profile:
            return
        self._profile = active
        GLib.idle_add(self._set_profile_combo, active)

    def _set_profile_combo(self, profile):
        self._building = True
        try:
            self._profile_combo.set_selected(profile - 1)
        finally:
            self._building = False

    def _do_reload_profile(self):
        if not self._open_dev():
            return
        device = self._device
        # Selecting a profile in the dropdown switches the mouse's live
        # active profile, not just which profile's settings this window is
        # showing - matches the behaviour of a physical profile button.
        # set_active_profile() is a concrete base-class method (defaults to
        # NotImplementedError) rather than one only some drivers define, so
        # hasattr() can't tell support apart here - same reasoning as
        # _read_field()'s NotImplementedError handling below.
        try:
            try:
                device.set_active_profile(self._profile)
            except NotImplementedError:
                pass
            except Exception as e:
                GLib.idle_add(self._show_error, f'Could not switch active profile: {e}')
        # Real bug, found in review: this used to skip
        # _read_and_populate_global() entirely, so switching profiles left
        # the poll/debounce/angle/ripple/motion/power widgets showing the
        # PREVIOUS active profile's values - and the next Apply would then
        # write those stale values back over the profile that's actually
        # active now, silently clobbering it. The Noctalia panel already
        # got this right (full re-fetch in its own profile-switch
        # handler); this was the one place that missed it.
        #
            # Second bug, found in the review of THAT fix: reading
            # immediately after the write above races the mouse's RF settle
            # time - feinmann8k.py's own module docstring says a read right
            # after a write can return the previous value, ~0.5s is what's
            # actually needed, and _cmd()'s own built-in 0.3s post-write
            # sleep isn't enough on its own. That sleep now lives inside
            # feinmann8k.set_active_profile() itself, so every caller (this,
            # the CLI, the Noctalia plugin) inherits it instead of each
            # having to remember - which the CLI did not, and silently
            # wrote per-active-profile settings to the outgoing profile.
            # Nothing to do here anymore.
            self._read_lost = False         # see _read_field()
            self._read_and_populate_global()
            self._do_reload_profile_inner()
        finally:
            self._close_dev()

    def _read_field(self, fn, *args, applied: bool = True):
        # applied=False for a field Apply never writes back - the button
        # bindings are read-only in this window.  Losing one of those
        # leaves a row blank, which is not the same kind of wrong as
        # leaving a widget on its construction default and then writing
        # that to the mouse, so only the fields Apply writes decide whether
        # the page counts as read (see _populate_profile_inner()).
        #
        # Drivers may only implement a subset of get_* methods (e.g. a
        # write-only-so-far driver like feinmann8k.py) - one missing getter
        # shouldn't block every other field from loading. Also covers a
        # read that times out (raises IOError/OSError - see
        # feinmann8k.py's _query_ctrl()) because the mouse's RF link
        # happened to be asleep for that one field: a reload can involve
        # 20+ individual reads in quick succession, so hitting a transient
        # timeout on any single one of them is expected, not exceptional -
        # it shouldn't blank out every other already-successful field.
        try:
            return fn(*args)
        except NotImplementedError:
            # "This driver has no such field", not "the mouse did not
            # answer".  A write-only-so-far driver hits this on every read
            # of that field and its pages are no less trustworthy for it,
            # so this one does not count against the page below.
            return None
        except Exception:
            if applied:
                self._read_lost = True
            return None

    def _do_reload_profile_inner(self):
        caps = self._caps
        device = self._device
        p = self._profile
        # Fields the mouse answered with a value this driver cannot name, as
        # opposed to ones it did not answer at all.  Waiting does not help
        # with these and the banner has to say something else (@f-o-o-g-s,
        # #35: an above-cap DPI stage put an awake mouse on the "it may be
        # asleep" banner, and the lift-off case had done the same since
        # a18ed8f).
        unnameable = []
        try:
            lod = self._read_field(device.get_lod, p) if caps.lod_values else None
            if (lod is not None and not caps.lod_step
                    and lod not in caps.lod_values):
                # The mouse is on a setting this driver does not offer, so
                # the row cannot show it - and a row showing something else
                # is one Apply writes back.  @f-o-o-g-s put an X3 on 0.7 mm
                # (which it has on its cable, and Fusion2 offers) and read
                # it through the 1K dongle, which can only name 1 and 2: the
                # page showed 1 mm and an Apply that changed nothing else
                # wrote 1 mm over it (#24).  So this counts as a field that
                # did not come back, which is what stops Apply.
                lod = None
                self._read_lost = True
                unnameable.append('lift-off distance')
            brightness = self._read_field(device.get_brightness, p) if caps.has_led else None
            led = self._read_field(device.get_led_effect, p) if caps.has_led else None
            breathe = (self._read_field(device.get_breathe_speed, p)
                      if caps.has_led and caps.has_breathe_speed else None)
            # NOTE: on some drivers, get_dpi_stages() is known to mutate
            # the device's active DPI stage as a side effect of reading it
            # (see that driver's docstring, if so) - every reload here can
            # silently change what the user thinks is selected. Not fixed
            # here; tracked as a driver-level issue.
            #
            # None on failure, NOT a synthesised placeholder: this used to
            # fall back to {'active': -1, 'count': max_dpi_stages,
            # 'stages': []}, which _populate_profile displayed as a full
            # set of 800 DPI stages and the next Apply then wrote straight
            # back to the device. _read_field's own convention (None means
            # "this read failed, leave the widget alone") is what every
            # other field here already uses.
            dpi_info = self._read_field(device.get_dpi_stages, p)
            if dpi_info is not None and any(
                    dpi > caps.dpi_max for dpi, _dy in dpi_info['stages']):
                # A stage above what this driver allows cannot be shown: the
                # row's range stops at dpi_max, so it displays the cap and
                # Apply writes that back.  @f-o-o-g-s read an X3 through the
                # 1K dongle, whose driver allowed 26000 where the mouse had
                # 26010 and 32000, and an Apply that changed nothing wrote
                # 26000 over both (#34).  Same rule as the lift-off above.
                #
                # Only above: a value under dpi_min is clamped the same way,
                # but an unconfigured stage can read as 0 on a driver that
                # reads its stages out of a memory map, and that is not a
                # reason to call the whole page unread.
                dpi_info = None
                self._read_lost = True
                unnameable.append('DPI stage')
            colors = None
            if caps.has_stage_colors:
                # A stage's colour is only a field Apply writes while that
                # stage exists: _do_apply() writes colors[:num_stages].  The
                # X3 refuses the colour of a stage its profile does not
                # have, so on a one-stage profile stages 2..6 raise on every
                # pass - which counted as five lost reads, held the banner
                # up for good and left Apply disabled on a mouse that was
                # wired, awake and answering everything else.  @beansnr1ce
                # measured 20 of them in 7 s as reload_if_unread() kept
                # retrying (#47); the CLI reads cleanly because
                # print_profile() only asks for the stages in info['stages'].
                #
                # Not every Fusion2 mouse does this.  The maintainer's X2A
                # was put on a one-stage profile and answered all six
                # colours, so the read pass came back complete with this
                # change and without it - i.e. this is a no-op where the
                # mouse answers, measured rather than assumed, and the
                # profile was restored byte for byte afterwards.
                #
                # Still *read*, not skipped: the stage count in this window
                # is editable, and a colour button for a stage that was
                # never read would hold its construction default for the
                # Apply that follows - the v0.1.21 rule this whole pass
                # exists to keep.
                #
                # .get(), not ['count']: the key is in PulsarDevice's
                # documented contract and all four drivers here return it,
                # but an out-of-tree plugin driver (drivers/__init__.py
                # loads them by entry point) that omitted it would turn this
                # into a read error for the whole page rather than one
                # field.  A count nobody gave is treated as "cannot tell",
                # which is the behaviour this had before.
                count = dpi_info.get('count') if dpi_info is not None else None
                colors = [self._read_field(device.get_stage_color, i, p,
                                           applied=count is None or i <= count)
                          for i in range(1, caps.max_dpi_stages + 1)]
            buttons = {bid: self._read_field(device.get_button, bid, p,
                                             applied=False)
                       for bid in caps.buttons.values()}
            # Whether anything was lost is read off this thread and handed
            # over as a value: the lock is released the moment this pass
            # returns, so the next pass can be resetting the flag before
            # the idle callback below runs.
            GLib.idle_add(self._populate_profile,
                          lod, brightness, led, breathe, dpi_info, colors,
                          buttons, not self._read_lost, tuple(unnameable))
        except Exception as e:
            GLib.idle_add(self._show_error, f'Read error (profile {p}): {e}')

    def _do_apply(self, s: dict):
        if not self._open_dev():
            return
        caps = self._caps
        device = self._device
        p = s['profile']
        # Where these five are stored per profile, say which one.  Relying
        # on "whichever profile is loaded" wrote them into the wrong profile
        # whenever the mouse's own profile button had moved it since the
        # window last looked.
        kw = {'profile': p} if caps.per_profile_globals else {}
        try:
            device.set_polling_rate(s['poll_hz'], **kw)
            if 'debounce' in s:
                device.set_debounce(s['debounce'], **kw)
            if 'angle' in s:
                device.set_angle_snap(s['angle'], **kw)
            if 'ripple' in s:
                device.set_ripple_control(s['ripple'], **kw)
            if 'motion' in s:
                device.set_motion_sync(s['motion'], **kw)
            if 'turbo' in s:
                device.set_turbo_mode(s['turbo'], **kw)
            if 'fan' in s:
                device.set_fan_mode(s['fan'], **kw)
            if 'power_saving' in s:
                device.set_power_saving_timeout(s['power_saving'], **kw)
            if 'low_power' in s:
                device.set_low_power_threshold(s['low_power'])

            if 'lod' in s:
                device.set_lod(s['lod'], p)
            if 'brightness' in s:
                device.set_brightness(s['brightness'], p)
            if 'led' in s:
                device.set_led_effect(s['led'], p)
                # See _on_led_changed()'s comment - checked by position,
                # not the literal name.
                if s['led'] == caps.led_effects[-1] and 'breathe' in s:
                    device.set_breathe_speed(s['breathe'], p)

            stages = s['dpi_values'][:s['num_stages']]
            try:
                device.set_dpi_stages(stages, s['active'], p)
            except NotImplementedError:
                # Per-stage DPI values aren't writable on this driver yet -
                # still apply the active-stage selection on its own so that
                # part of the DPI Stages section isn't silently a no-op.
                device.set_active_dpi_stage(s['active'], p)

            if 'colors' in s:
                for i, (r, g, b) in enumerate(s['colors'][:s['num_stages']], start=1):
                    device.set_stage_color(i, r, g, b, p)

            GLib.idle_add(self._show_toast, 'Settings applied')
        except Exception as e:
            GLib.idle_add(self._show_error, f'Write error: {e}')
        finally:
            self._close_dev()

    def _do_reset(self):
        if not self._open_dev():
            return
        try:
            self._device.reset_to_defaults(self._profile)
            GLib.idle_add(self._show_toast, 'Reset to factory defaults')
        except NotImplementedError:
            # The button is only built when caps.has_reset (see
            # _build_tools_page), so reaching this means a driver
            # advertises the capability without implementing the method.
            # base's default raise carries no message at all, so the
            # generic handler below would show a blank error banner.
            GLib.idle_add(
                self._show_error,
                f'Factory reset is not supported on {self._caps.name}')
        except Exception as e:
            GLib.idle_add(self._show_error, f'Reset error: {e}')
        finally:
            self._close_dev()
        time.sleep(1.0)
        GLib.idle_add(self._reload)

    # ── UI population helpers ────────────────────────────────────────────

    def _populate_global(self, poll_hz, debounce, angle, ripple, motion,
                         power_saving=None, low_power=None, turbo=None,
                         fan=None):
        # try/finally, not a plain trailing assignment: anything raising in
        # between used to leave self._building stuck True forever, and
        # every change handler in this window (_on_profile_changed,
        # _on_led_changed, _on_stage_count_changed, the sliders' snap
        # callback) early-returns while it's set - one exception here
        # silently killed all of them for the rest of the session.
        caps = self._caps
        self._building = True
        try:
            # poll_hz is None when the read genuinely failed (see
            # _read_field) - leave the row showing whatever it had rather
            # than falling into the ValueError branch below, which selected
            # the LAST polling rate in the list. On this hardware that is
            # 8000 Hz, so a single timed-out read followed by an Apply
            # silently jumped the mouse to its maximum polling rate. Same
            # `if x is not None` guard the fields below already use.
            if poll_hz is not None:
                try:
                    poll_idx = caps.polling_rates.index(poll_hz)
                except ValueError:
                    poll_idx = len(caps.polling_rates) - 1
                self._poll_row.set_selected(poll_idx)
                if self._home_mode_row is not None:
                    self._home_mode_row.set_subtitle(f'{poll_hz} Hz')
            if self._debounce_row and debounce is not None:
                self._debounce_row.set_value(debounce)
            if self._angle_row and angle is not None:
                self._angle_row.set_active(angle)
            if self._ripple_row and ripple is not None:
                self._ripple_row.set_active(ripple)
            if self._motion_row and motion is not None:
                self._motion_row.set_active(motion)
            if self._turbo_row and turbo is not None:
                self._turbo_row.set_active(turbo)
            if self._fan_row and fan is not None:
                self._fan_row.set_value(fan)
            if self._power_saving_row and power_saving is not None:
                self._power_saving_row.set_value(power_saving)
            if self._low_power_row and low_power is not None:
                self._low_power_row.set_value(low_power)
        finally:
            self._building = False

    def _populate_profile(self, lod, brightness, led, breathe, dpi_info,
                          colors, buttons, read_all=True, unnameable=()):
        # try/finally for the same reason as _populate_global() above.
        caps = self._caps
        self._building = True
        try:
            self._populate_profile_inner(lod, brightness, led, breathe,
                                         dpi_info, colors, buttons, read_all,
                                         unnameable)
        finally:
            self._building = False

    def _populate_profile_inner(self, lod, brightness, led, breathe,
                                dpi_info, colors, buttons, read_all=True,
                                unnameable=()):
        caps = self._caps
        if self._lod_row and lod is not None:
            if caps.lod_step:
                self._lod_row.set_value(lod)
            else:
                try:
                    lod_idx = caps.lod_values.index(lod)
                except ValueError:
                    # Unreachable from _do_reload_profile_inner(), which
                    # turns such a value into a lost field - but leaving the
                    # row alone is the right answer wherever it comes from,
                    # and selecting the first entry was the bug (#24).
                    lod_idx = None
                if lod_idx is not None:
                    self._lod_row.set_selected(lod_idx)
        if self._bright_row and brightness is not None:
            lo, hi = caps.brightness_range
            pct = round((brightness - lo) / (hi - lo) * 100) if hi > lo else 0
            self._bright_row.set_value(pct)
        if self._led_row and led is not None:
            try:
                led_idx = caps.led_effects.index(led)
            except ValueError:
                led_idx = 1
            self._led_row.set_selected(led_idx)
        if self._breathe_row and breathe is not None:
            self._breathe_row.set_value(breathe)
            if led and self._breathe_row_container:
                self._breathe_row_container.set_visible(led == caps.led_effects[-1])

        # dpi_info is None when the read genuinely failed (see
        # _do_reload_profile_inner). It used to be replaced with a
        # synthesised {'active': -1, 'count': max_dpi_stages, 'stages': []}
        # placeholder, which this then displayed as a full set of 800 DPI
        # stages - and, worse, is what the next Apply read back off these
        # widgets and wrote to the device, silently overwriting the real
        # stage list. Leave every DPI widget (and the colour buttons,
        # whose sensitivity tracks the stage count) untouched instead,
        # same as every other field here does on a failed read.
        num = None
        # read_all is the whole pass, not just this half: every field Apply
        # writes answered.  Anything less and the page still has widgets on
        # their construction defaults, which is what _dpi_loaded exists to
        # keep Apply away from - @f-o-o-g-s hit both halves of that on an
        # X3.  Waking the mouse partway through a sleeping read gave a page
        # where the DPI stages had answered and the polling rate had not, so
        # it showed 125 Hz on a mouse set to 1000 and counted as read; a
        # cable plugged into the same port lost only the first command of
        # the pass and did the same thing (#21).  Both because the DPI read
        # alone used to decide this.
        # A pass that lost a field leaves the page holding the one before
        # it, whichever profile that was: see _apply(), which refuses on
        # this.  Set here rather than in the reader because this is the
        # thread the widgets are on.
        self._read_complete = dpi_info is not None and read_all
        if not self._read_complete:
            # Not every mouse announces this on its own.  On the Areson
            # nordic.open() reads the memory map, so a sleeping mouse fails
            # the whole read and _open_dev() puts up its own banner; on an
            # X3 over the dongle open() succeeds and only the field reads
            # time out, which left @f-o-o-g-s looking at a page of SpinRow
            # starting values - one stage at 100 DPI, 125 Hz - with nothing
            # saying they were never read (#21).
            if unnameable:
                # The mouse answered and this app cannot show what it said,
                # so neither waiting nor reloading changes it: say that
                # instead of blaming a mouse that is awake (#35).
                self._show_error(
                    'The mouse is set to a '
                    + ' and a '.join(unnameable)
                    + ' this app cannot show, so nothing can be applied')
            elif self._dpi_loaded:
                # A page that has been read once is not retried on a timer -
                # reload_if_unread() is for one that never has - so this one
                # says what to do rather than promising it fills itself.
                self._show_error('Some settings could not be read from the '
                                 'mouse — reload before applying')
            elif dpi_info is None and not read_all:
                self._show_error('Nothing could be read from the mouse — it '
                                 'may be asleep; wake it and this will fill '
                                 'itself')
            else:
                # "wake it" is not asserted here: this branch is reached on
                # a wired mouse too, and @beansnr1ce went looking for a
                # sleep problem on an X3 on its cable that was awake and
                # answering (#47).  Sleep is offered as a cause rather than
                # named as the cause; the retry promise stays, because this
                # is the page reload_if_unread() does keep trying.
                self._show_error('Some settings could not be read from the '
                                 'mouse — this keeps trying; wake it if it '
                                 'is asleep')
        if dpi_info is not None:
            stages = dpi_info['stages']
            num    = dpi_info['count']
            active = dpi_info['active']
            self._stage_count_row.set_value(num)
            self._active_stage_row.set_selected(max(0, active - 1))
            for i, row in enumerate(self._dpi_rows):
                row.set_value(stages[i][0] if i < len(stages) else 800)
                row.set_sensitive(i < num)
            if self._home_dpi_row is not None and 1 <= active <= len(stages):
                self._home_dpi_row.set_subtitle(f'{stages[active - 1][0]} DPI')
            # Last, after the rows above are filled: a raise in there would
            # otherwise leave the page counted as read with the DPI rows
            # still on their construction values.
            if read_all:
                self._dpi_loaded = True

        if self._color_buttons and colors:
            for i, btn in enumerate(self._color_buttons):
                rgb = colors[i] if i < len(colors) else None
                if rgb is not None:
                    r, g, b = rgb
                    rgba = Gdk.RGBA()
                    rgba.red, rgba.green, rgba.blue, rgba.alpha = r / 255, g / 255, b / 255, 1.0
                    btn.set_rgba(rgba)
                if num is not None:
                    btn.set_sensitive(i < num)

        for btn_id, bind in buttons.items():
            if bind is not None and btn_id in self._btn_rows:
                t, a1, a2 = bind
                self._btn_rows[btn_id].set_subtitle(self._device.describe_button(t, a1, a2))

    def _set_active_stage_from_device(self, profile, active):
        """Follow a DPI-button press, for that one field only.

        The event says exactly one thing changed - which stage is selected -
        so only that row moves.  Repopulating the page would discard whatever
        the user is part-way through editing, to no purpose: nothing else on
        it is affected by the press.

        Skipped unless the page is showing the profile the press applies to.
        Selecting a profile here switches the mouse to it, so the two
        normally agree; they don't between a profile switch made on the mouse
        and the reload that follows it, and moving this row then would show a
        stage belonging to a profile the user isn't looking at.
        """
        row = self._active_stage_row
        if row is None or profile != self._profile:
            return
        self._building = True
        try:
            row.set_selected(max(0, active - 1))
        finally:
            self._building = False

    def _announce_profile_change(self, profile):
        """Say the mouse changed profile; don't act on it unasked.

        A profile switch invalidates every value on every page, and reloading
        silently would throw away unsaved edits.  Apply targets the profile
        this window is showing (see _do_apply), so a stale page misleads
        rather than destroys - not worth overriding the user's work for.
        Their call, via the banner's Reload.
        """
        self._banner.set_title(f'The mouse switched to profile {profile} — '
                               'this window still shows profile '
                               f'{self._profile}')
        self._banner.set_button_label('Reload')
        self._banner.set_revealed(True)

    def _on_banner_reload(self, _banner):
        self._banner.set_revealed(False)
        self._banner.set_button_label('')
        self._reload()

    def _show_error(self, msg: str):
        self._banner.set_title(msg)
        # No Reload action on an error: the banner is shared, and a stale
        # button from a profile-change notice would sit on an unrelated error.
        self._banner.set_button_label('')
        self._banner.set_revealed(True)

    def _show_toast(self, msg: str):
        toast = Adw.Toast.new(msg)
        toast.set_timeout(3)
        self._toast_overlay.add_toast(toast)


class RemapButtonDialog(Adw.Window):
    """Dialog for remapping a single mouse button via category + preset
    dropdowns, rather than typing a raw --button spec string like the CLI.
    Builds the same spec strings parse_button_function() already accepts
    (e.g. 'left', 'dpi+', 'ctrl+c') from the selected dropdowns/checkboxes,
    so it reuses all of hid.py's existing parsing/validation instead of
    duplicating it.
    """

    # 'Double Click' and 'Disabled' are the two categories with no Action
    # sub-list of their own - see _NO_ACTION_CATEGORIES below, which is what
    # _update_visible_rows()/_build_spec() key off rather than repeating the
    # literal names.
    _CATEGORIES = ['Mouse Click', 'Scroll', 'DPI', 'Profile Switch',
                   'Media Key', 'Keyboard Shortcut', 'Double Click', 'Disabled']
    # category -> the fixed spec string it always produces
    _NO_ACTION_CATEGORIES = {'Double Click': 'xclick', 'Disabled': 'disabled'}
    _MOD_NAMES = ['ctrl', 'shift', 'alt', 'super']

    def __init__(self, btn_label: str, current_spec: str, on_applied, device=None, **kwargs):
        super().__init__(**kwargs, title=f'Remap {btn_label}',
                         default_width=360, default_height=-1)
        self.set_modal(True)
        self._on_applied = on_applied
        self._device = device

        toolbar = Adw.ToolbarView()
        self.set_content(toolbar)
        toolbar.add_top_bar(Adw.HeaderBar())

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(16)
        box.set_margin_bottom(16)
        box.set_margin_start(16)
        box.set_margin_end(16)
        toolbar.set_content(box)

        group = Adw.PreferencesGroup()
        box.append(group)

        self._category_row = Adw.ComboRow()
        self._category_row.set_title('Function')
        self._category_row.set_model(Gtk.StringList.new(self._CATEGORIES))
        self._category_row.connect('notify::selected', self._on_category_changed)
        group.add(self._category_row)

        self._sub_row = Adw.ComboRow()
        self._sub_row.set_title('Action')
        group.add(self._sub_row)

        self._mod_row = Adw.ActionRow()
        self._mod_row.set_title('Modifiers')
        mod_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._mod_checks = {}
        for name in self._MOD_NAMES:
            cb = Gtk.CheckButton(label=name.capitalize())
            mod_box.append(cb)
            self._mod_checks[name] = cb
        self._mod_row.add_suffix(mod_box)
        group.add(self._mod_row)

        self._error_label = Gtk.Label()
        self._error_label.add_css_class('error')
        self._error_label.set_wrap(True)
        self._error_label.set_visible(False)
        box.append(self._error_label)

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8,
                          halign=Gtk.Align.END)
        cancel_btn = Gtk.Button(label='Cancel')
        cancel_btn.connect('clicked', lambda _: self.close())
        set_btn = Gtk.Button(label='Set')
        set_btn.add_css_class('suggested-action')
        set_btn.connect('clicked', self._on_set_clicked)
        btn_box.append(cancel_btn)
        btn_box.append(set_btn)
        box.append(btn_box)

        self._preselect(current_spec)

    def _category_options(self, cat: str):
        return {
            'Mouse Click': list(MOUSE_ACTIONS),
            'Scroll': list(SCROLL_ACTIONS),
            'DPI': list(DPI_ACTIONS),
            'Profile Switch': list(PROFILE_ACTIONS),
            'Media Key': list(MEDIA_CODES),
            'Keyboard Shortcut': sorted(HID_KEYS),
        }.get(cat, [])

    def _on_category_changed(self, *_args):
        self._update_visible_rows()

    def _update_visible_rows(self):
        # Only reached via _on_category_changed() (the user picking a
        # different category), never during __init__ - _preselect() below
        # already fully owns initial model/visibility/selection, and
        # rebuilding the model here would reset that selection back to 0.
        cat = self._CATEGORIES[self._category_row.get_selected()]
        if cat in self._NO_ACTION_CATEGORIES:
            self._sub_row.set_visible(False)
            self._mod_row.set_visible(False)
            return
        self._sub_row.set_visible(True)
        self._sub_row.set_title('Key' if cat == 'Keyboard Shortcut' else 'Action')
        options = self._category_options(cat)
        self._sub_row.set_model(Gtk.StringList.new([o.capitalize() for o in options]))
        self._mod_row.set_visible(cat == 'Keyboard Shortcut')

    def _preselect(self, spec: str):
        spec = (spec or '').strip().lower()
        if not spec or spec == '–' or spec == 'disabled':
            self._category_row.set_selected(self._CATEGORIES.index('Disabled'))
            self._sub_row.set_visible(False)
            self._mod_row.set_visible(False)
            return
        # Both the current 'xclick' spelling and the legacy 'xclick-double'
        # one that already-exported profiles and pre-fix devices' rows can
        # still carry (see hid.XCLICK_ALIASES) - without this the dialog
        # fell through to its Mouse Click / Left default below, so opening
        # it on an xclick-bound button and pressing Set silently rebound
        # that button to plain left-click.
        if spec in XCLICK_ALIASES:
            self._category_row.set_selected(self._CATEGORIES.index('Double Click'))
            self._sub_row.set_visible(False)
            self._mod_row.set_visible(False)
            return
        if spec in MOUSE_ACTIONS:
            self._select(spec, 'Mouse Click', list(MOUSE_ACTIONS))
            return
        if spec in SCROLL_ACTIONS:
            self._select(spec, 'Scroll', list(SCROLL_ACTIONS))
            return
        if spec in DPI_ACTIONS:
            self._select(spec, 'DPI', list(DPI_ACTIONS))
            return
        if spec in PROFILE_ACTIONS:
            self._select(spec, 'Profile Switch', list(PROFILE_ACTIONS))
            return
        if spec in MEDIA_CODES:
            self._select(spec, 'Media Key', list(MEDIA_CODES))
            return
        # Keyboard shortcut: mod+mod+key, every part a known modifier/key -
        # same vocabulary check parse_button_function() itself uses.
        parts = spec.split('+')
        mods = [p for p in parts if p in HID_MODS]
        keys = [p for p in parts if p in HID_KEYS]
        if keys and len(mods) + len(keys) == len(parts):
            self._category_row.set_selected(self._CATEGORIES.index('Keyboard Shortcut'))
            self._sub_row.set_model(Gtk.StringList.new([k.capitalize() for k in sorted(HID_KEYS)]))
            self._sub_row.set_title('Key')
            self._sub_row.set_visible(True)
            self._mod_row.set_visible(True)
            try:
                self._sub_row.set_selected(sorted(HID_KEYS).index(keys[0]))
            except ValueError:
                pass
            for name, cb in self._mod_checks.items():
                cb.set_active(name in mods or (name == 'super' and 'gui' in mods))
            return
        # Unrecognised (raw hex fallback from describe_button(), or a type
        # this dialog doesn't model) - default to Mouse Click/Left rather
        # than guessing further.
        self._select('left', 'Mouse Click', list(MOUSE_ACTIONS))

    def _select(self, value, category, options):
        self._category_row.set_selected(self._CATEGORIES.index(category))
        self._sub_row.set_model(Gtk.StringList.new([o.capitalize() for o in options]))
        self._sub_row.set_title('Action')
        self._sub_row.set_visible(True)
        self._mod_row.set_visible(False)
        try:
            self._sub_row.set_selected(options.index(value))
        except ValueError:
            pass

    def _build_spec(self) -> str:
        cat = self._CATEGORIES[self._category_row.get_selected()]
        if cat in self._NO_ACTION_CATEGORIES:
            return self._NO_ACTION_CATEGORIES[cat]
        options = self._category_options(cat)
        idx = self._sub_row.get_selected()
        if idx == Gtk.INVALID_LIST_POSITION or idx >= len(options):
            raise ValueError('Choose an action')
        value = options[idx]
        if cat == 'Keyboard Shortcut':
            mods = [name for name, cb in self._mod_checks.items() if cb.get_active()]
            return '+'.join(mods + [value])
        return value

    def _on_set_clicked(self, _btn):
        try:
            spec = self._build_spec()
            if self._device is not None:
                t, a1, a2 = self._device.parse_button_function(spec)
            else:
                t, a1, a2 = parse_button_function(spec)
        except ValueError as e:
            self._error_label.set_label(str(e))
            self._error_label.set_visible(True)
            return
        self.close()
        self._on_applied(t, a1, a2)


class InputTestDialog(Adw.Window):
    """Input test dialog with a mouse diagram and event log."""

    _GTK_BTN_NAMES = {1: 'Left', 2: 'Middle', 3: 'Right',
                       8: 'Back (both sides)', 9: 'Forward (both sides)'}

    # User-provided top-down mouse artwork (single fill path, 800x800
    # source canvas) - drawn via _draw_svg_path() rather than hand-
    # transcribed into Cairo calls, since hand-copying ~50 curve segments
    # into Python literals is exactly the kind of thing that silently
    # introduces a typo'd control point. Parsed once at class-definition
    # time (see _ICON_SEGMENTS/_ICON_BBOX below), not per-frame.
    _ICON_PATH_D = (
        "M 499.50 455.52 C487.38,457.50 478.28,456.98 464.89,453.55 "
        "C458.21,451.84 443.77,445.39 438.99,441.99 L 436.00 439.86 "
        "L 436.00 425.31 C436.00,399.22 430.99,375.90 415.97,332.05 "
        "C410.98,317.50 407.04,304.45 407.20,303.05 "
        "C407.46,300.82 408.82,299.97 418.07,296.27 "
        "C453.93,281.91 494.45,279.18 532.60,288.55 "
        "C548.28,292.40 566.86,299.35 568.48,301.97 "
        "C568.82,302.52 564.16,317.93 558.12,336.23 "
        "C543.08,381.85 539.02,400.93 539.01,426.08 L 539.01 426.71 "
        "C539.00,434.75 539.00,438.52 537.25,441.08 "
        "C535.65,443.41 532.62,444.74 526.83,447.38 "
        "C517.15,451.79 510.82,453.68 499.50,455.52 "
        "ZM 570.52 292.96 C569.75,294.21 568.99,294.23 567.00,293.06 "
        "C564.01,291.30 541.30,283.84 533.15,281.93 "
        "C522.61,279.46 506.36,277.00 500.57,277.00 "
        "C498.13,277.00 494.98,276.56 493.57,276.02 "
        "C491.17,275.11 491.00,274.61 491.00,268.45 "
        "C491.00,262.51 491.27,261.63 493.67,259.67 "
        "C500.58,254.04 503.85,250.19 504.88,246.48 "
        "C506.21,241.70 506.33,211.12 505.04,205.58 "
        "C503.92,200.74 501.36,197.19 496.91,194.27 "
        "C494.40,192.62 492.96,191.71 492.13,190.41 "
        "C491.00,188.64 491.00,186.16 491.00,180.15 L 491.00 179.58 "
        "C491.00,166.32 491.04,166.29 502.78,167.91 "
        "C528.36,171.43 549.81,180.74 559.44,192.49 "
        "C570.50,205.99 575.77,228.77 574.69,258.50 "
        "C574.15,273.22 572.07,290.46 570.52,292.96 "
        "ZM 417.34 289.47 C405.40,294.41 405.37,294.41 404.63,292.48 "
        "C402.52,286.97 400.80,263.37 401.28,246.50 "
        "C401.86,225.84 404.20,214.47 410.32,202.43 "
        "C417.66,187.97 433.04,177.37 455.00,171.64 "
        "C467.62,168.34 481.82,166.42 483.23,167.83 "
        "C483.82,168.42 484.33,173.54 484.39,179.56 "
        "C484.49,189.64 484.37,190.32 482.18,191.86 "
        "C470.04,200.42 470.00,200.54 470.00,226.30 "
        "C470.00,250.69 470.18,251.31 478.98,257.50 "
        "C482.66,260.08 483.62,261.42 484.32,264.96 "
        "C484.79,267.33 484.90,270.74 484.56,272.53 "
        "C483.87,276.22 482.21,276.97 474.63,276.99 "
        "C461.10,277.02 432.24,283.31 417.34,289.47 "
        "ZM 555.06 427.34 L 554.65 427.77 "
        "C550.42,432.24 548.26,434.52 547.15,434.09 "
        "C546.00,433.64 546.00,430.23 546.00,423.27 L 546.00 422.63 "
        "C546.00,404.04 550.80,379.12 559.70,351.50 "
        "C565.22,334.36 566.76,332.00 572.47,332.00 "
        "C575.40,332.00 575.58,332.54 577.58,346.74 "
        "C582.20,379.64 574.63,406.71 555.06,427.34 "
        "ZM 429.90 424.46 C429.85,427.78 429.48,431.62 429.10,433.00 "
        "C428.42,435.41 428.14,435.24 420.95,427.94 "
        "C409.17,415.98 401.85,401.49 398.43,383.34 "
        "C396.51,373.14 396.95,348.86 399.24,338.50 "
        "C400.43,333.15 400.86,332.47 403.24,332.19 "
        "C408.06,331.62 409.58,333.44 413.37,344.22 "
        "C423.01,371.71 430.20,406.59 429.90,424.46 "
        "ZM 495.75 249.48 C490.47,255.09 483.56,254.83 478.51,248.83 "
        "L 475.86 245.68 L 476.18 225.26 L 476.50 204.84 L 480.24 201.42 "
        "C485.92,196.22 493.20,197.00 497.00,203.23 "
        "C498.81,206.21 498.99,208.27 499.00,226.26 L 499.00 246.03 "
        "ZM 406.00 324.18 C406.00,325.52 401.74,325.07 398.26,323.36 "
        "C393.76,321.14 391.31,316.68 388.59,305.82 "
        "C384.50,289.48 384.48,289.15 387.69,287.93 "
        "C389.23,287.34 391.91,287.14 393.66,287.46 "
        "C396.79,288.05 396.89,288.26 399.06,297.78 "
        "C400.27,303.13 402.33,311.07 403.63,315.43 "
        "C404.94,319.79 406.00,323.72 406.00,324.18 "
        "ZM 578.91 322.22 C577.56,323.23 574.79,324.32 572.76,324.65 "
        "L 569.07 325.25 L 570.12 321.88 "
        "C570.69,320.02 572.87,311.75 574.94,303.50 L 578.73 288.50 "
        "L 590.29 287.89 L 589.66 293.20 "
        "C588.13,306.22 583.46,318.82 578.91,322.22 "
        "ZM 394.68 280.22 C393.12,281.21 389.04,281.09 386.25,279.97 "
        "C384.08,279.10 384.00,278.61 384.02,266.28 "
        "C384.05,252.08 385.81,245.75 390.21,244.11 "
        "C393.37,242.93 393.96,244.23 394.02,252.50 "
        "C394.05,256.35 394.47,263.99 394.96,269.49 "
        "C395.62,276.89 395.55,279.67 394.68,280.22 "
        "ZM 590.24 279.35 C588.52,280.42 582.41,280.98 581.20,280.18 "
        "C580.15,279.48 580.12,275.99 581.07,261.41 "
        "C581.71,251.56 582.37,243.35 582.53,243.17 "
        "C583.31,242.30 587.31,245.47 589.05,248.31 "
        "C590.72,251.06 590.99,253.40 591.00,265.19 "
        "C591.00,272.72 590.66,279.09 590.24,279.35 Z"
    )

    # Approximate centroids (in the icon's own 800x800 source space) of
    # each interactive zone, eyeballed from the traced artwork's own
    # sub-shapes (left/right click paddles at the top, the small oval
    # between them for the wheel, the two side bars for thumb buttons).
    # Used to position highlight rings on _draw() clicks/scroll/DPI events
    # - the artwork itself doesn't carry this semantic info, so this is
    # our own mapping on top of it, not something derived from the SVG.
    # Centroids taken directly from each of the icon's own 10 subpaths
    # (computed with _svg_path_bbox() per-subpath, not eyeballed) so
    # every highlight actually lands on the shape it's meant to indicate.
    _ICON_ZONES = {
        1: (443, 230),        # left click paddle (subpath 2)
        3: (533, 230),        # right click paddle (subpath 1)
        2: (487, 226),        # wheel (subpath 5)
        'scroll_up': (487, 183),    # above the wheel, not on top of it
        'scroll_down': (487, 269),  # below the wheel
        'dpi': (487, 182),
        # GTK's back(8)/forward(9) codes don't say which physical side
        # was pressed - the OS can't tell, since both sides of a
        # symmetric thumb pair report the same code (see _GTK_BTN_NAMES'
        # "both sides" labels). So unlike the zones above, 8/9 aren't
        # looked up directly here - _draw() lights up every caps.buttons
        # thumb name whose *default* binding matches that direction
        # (thumb1/thumb3 = front = forward, thumb2/thumb4 = back, per
        # each driver's own comments). Forward sits on the small thumb-
        # click bar (subpaths 8/9); back sits lower, on the larger grip
        # panel beneath it (subpaths 4/3) - two visually distinct shapes
        # in the artwork, not one bar sharing both meanings.
        'thumb1': (390, 262),   # left, front/forward (subpath 8)
        'thumb2': (395, 306),   # left, back (subpath 6 - between the thumb
                                 # bar and the larger lower panel, not the
                                 # panel itself)
        'thumb3': (586, 262),   # right, front/forward (subpath 9)
        'thumb4': (580, 307),   # right, back (subpath 7, same as above)
    }

    # Parsed once at class-definition time, not per-frame - _draw() runs
    # on every pointer move over the diagram.
    _ICON_SEGMENTS = _parse_svg_path(_ICON_PATH_D)
    _ICON_BBOX = _svg_path_bbox(_ICON_SEGMENTS)

    def __init__(self, device: PulsarDevice | None = None, **kwargs):
        super().__init__(**kwargs, title='Input Test', default_width=380, default_height=520)
        self.set_modal(True)
        self._device = device
        self._buttons = device.capabilities.buttons if device else {}

        self._left_handed = False
        try:
            import subprocess
            val = subprocess.check_output(
                ['gsettings', 'get', 'org.gnome.desktop.peripherals.mouse', 'left-handed'],
                text=True).strip()
            self._left_handed = val == 'true'
        except Exception:
            pass

        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(vbox)

        header = Adw.HeaderBar()
        vbox.append(header)

        hint = 'Left-handed mode detected — buttons un-swapped for display' \
               if self._left_handed else 'Click any mouse button in the area below'
        label = Gtk.Label(label=hint)
        label.set_margin_top(8)
        label.set_margin_bottom(4)
        vbox.append(label)

        self._active_btn = 0
        self._drawing = Gtk.DrawingArea()
        self._drawing.set_content_width(300)
        self._drawing.set_content_height(280)
        self._drawing.set_halign(Gtk.Align.CENTER)
        self._drawing.set_draw_func(self._draw)
        vbox.append(self._drawing)

        click = Gtk.GestureClick.new()
        click.set_button(0)
        click.connect('pressed', self._on_press)
        click.connect('released', self._on_release)
        self._drawing.add_controller(click)

        scroll_ctrl = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.VERTICAL |
            Gtk.EventControllerScrollFlags.HORIZONTAL)
        scroll_ctrl.connect('scroll', self._on_scroll)
        self._drawing.add_controller(scroll_ctrl)

        self._log_view = Gtk.TextView()
        self._log_view.set_editable(False)
        self._log_view.set_cursor_visible(False)
        self._log_view.set_monospace(True)
        self._log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self._log_buf = self._log_view.get_buffer()

        scroll_win = Gtk.ScrolledWindow()
        scroll_win.set_vexpand(True)
        scroll_win.set_margin_start(12)
        scroll_win.set_margin_end(12)
        scroll_win.set_margin_top(8)
        scroll_win.set_margin_bottom(12)
        scroll_win.set_child(self._log_view)
        vbox.append(scroll_win)

        self._dpi_hide_seq = 0
        # Same cooperative-shutdown flag MainWindow._home_hidraw_listener
        # uses - see _dpi_listener() below. Without it, every open of this
        # dialog leaked a thread and an open hidraw fd for the lifetime of
        # the process.
        self._dpi_stop = False
        self.connect('close-request', self._on_close_request)
        threading.Thread(target=self._dpi_listener, daemon=True).start()

    def _on_close_request(self, _win):
        self._dpi_stop = True
        return False  # False = allow the close to proceed as normal

    def _log(self, msg):
        end = self._log_buf.get_end_iter()
        self._log_buf.insert(end, msg + '\n')
        end = self._log_buf.get_end_iter()
        self._log_view.scroll_to_iter(end, 0, False, 0, 0)

    def _physical_btn(self, gtk_btn):
        if self._left_handed and gtk_btn in (1, 3):
            return 4 - gtk_btn
        return gtk_btn

    def _on_press(self, gesture, _n, x, y):
        gtk_btn = gesture.get_current_button()
        btn = self._physical_btn(gtk_btn)
        name = self._GTK_BTN_NAMES.get(btn, f'Button {btn}')
        self._active_btn = btn
        self._drawing.queue_draw()
        self._log(f'Press:   {name} (button {btn})')

    def _on_release(self, gesture, _n, x, y):
        gtk_btn = gesture.get_current_button()
        btn = self._physical_btn(gtk_btn)
        name = self._GTK_BTN_NAMES.get(btn, f'Button {btn}')
        self._active_btn = 0
        self._drawing.queue_draw()
        self._log(f'Release: {name} (button {btn})')

    def _on_scroll(self, ctrl, dx, dy):
        if dy < 0:
            self._active_btn = 'scroll_up'
            self._log('Scroll:  Up')
        elif dy > 0:
            self._active_btn = 'scroll_down'
            self._log('Scroll:  Down')
        if dx < 0:
            self._log('Scroll:  Left')
        elif dx > 0:
            self._log('Scroll:  Right')
        self._drawing.queue_draw()
        self._scroll_hide_seq = getattr(self, '_scroll_hide_seq', 0) + 1
        seq = self._scroll_hide_seq
        GLib.timeout_add(300, self._clear_scroll, seq)
        return True

    def _clear_scroll(self, seq):
        if seq == self._scroll_hide_seq:
            self._active_btn = 0
            self._drawing.queue_draw()
        return False

    def _dpi_listener(self):
        # This thread owns its fd exclusively, start to finish, and shuts
        # down cooperatively: _on_close_request sets self._dpi_stop and the
        # select() timeout below gives this loop a chance to notice within
        # ~1s. Identical to MainWindow._home_hidraw_listener - see its
        # docstring for why the stop flag rather than another thread
        # closing the fd to unblock a plain blocking read(). This dialog
        # never got that treatment, so the plain `while True: os.read()`
        # here blocked forever after the dialog closed, leaking both the
        # thread and the hidraw fd on every single open.
        device = self._device
        if device is None:
            return
        if not _reports_events(device):
            return          # this driver reports nothing; no thread needed
        # Reopen rather than give up on the first error, like the tray's
        # PulsarMouseApp._hidraw_listener: this node goes away whenever
        # anything claims that USB interface, and on a mouse that only says
        # "DPI changed" the tray reacts by reading the new value - so the
        # user pressing DPI once, here, used to kill this dialog's own
        # listener and silently stop the rest of the test.
        while not self._dpi_stop:
            path = device.find_hidraw()
            if not path:
                self._sleep_unless_stopped(2.0)
                continue
            try:
                fd = os.open(path, os.O_RDONLY)
            except OSError:
                self._sleep_unless_stopped(2.0)
                continue
            try:
                while not self._dpi_stop:
                    ready, _w, _x = select.select([fd], [], [], 1.0)
                    if not ready:
                        continue  # timeout - a chance to re-check the stop flag
                    data = os.read(fd, 256)
                    if not data:
                        break
                    event = device.parse_hidraw_event(data)
                    if not event:
                        continue
                    if 'dpi' in event:
                        GLib.idle_add(self._on_dpi_event, event['dpi'], event['stage'])
                    elif 'dpi_changed' in event:
                        GLib.idle_add(self._on_dpi_event, None, None)
            except OSError:
                # Both ways the node can end: something else claiming the
                # interface, and - the common one - the mouse leaving the
                # bus.  hidraw_read() returns -EIO once the device is gone
                # and hidraw_poll() sets EPOLLERR|EPOLLHUP, so select()
                # wakes and the read raises rather than returning empty;
                # @f-o-o-g-s logged EIO here on both listeners at both
                # unplugs (#21).  The empty-read break above is the rarer
                # path, not the main one.
                pass
            finally:
                os.close(fd)
            self._sleep_unless_stopped(1.0)

    def _sleep_unless_stopped(self, seconds):
        """Sleep, but keep _dpi_stop as responsive as select()'s timeout."""
        deadline = time.monotonic() + seconds
        while not self._dpi_stop and time.monotonic() < deadline:
            time.sleep(0.1)

    def _on_dpi_event(self, dpi, stage):
        self._active_btn = 'dpi'
        self._drawing.queue_draw()
        if dpi is None:
            # The Nordic family reports only that the button was pressed.
            # Reading the value back is the tray's job (see
            # PulsarMouseApp._refresh_after_device_event) - doing it from here
            # would claim the config interface and take this dialog's own
            # hidraw node away in the middle of a button test.
            self._log('DPI:     button pressed')
        else:
            self._log(f'DPI:     Stage {stage} → {dpi} DPI')
        self._dpi_hide_seq += 1
        seq = self._dpi_hide_seq
        GLib.timeout_add(500, self._clear_dpi, seq)

    def _clear_dpi(self, seq):
        if seq == self._dpi_hide_seq:
            self._active_btn = 0
            self._drawing.queue_draw()
        return False

    def _draw(self, area, cr, w, h):
        import math

        cr.set_source_rgb(0.15, 0.15, 0.17)
        cr.paint()

        mx, my, mw, mh = w * 0.15, h * 0.02, w * 0.7, h * 0.92
        bx0, by0, bx1, by1 = self._ICON_BBOX
        sx = mw / (bx1 - bx0)
        sy = mh / (by1 - by0)
        tx = mx - bx0 * sx
        ty = my - by0 * sy

        # Which zone(s) should glow. Most active states (including
        # 'scroll_up'/'scroll_down', which have their own positions above
        # and below the wheel rather than sharing its dot) map to exactly
        # one; GTK's back(8)/forward(9) can map to two (a 4-thumb-button
        # device like the X2A has a front+back pair on each side, and the
        # OS can't say which side was pressed - see _ICON_ZONES' comment)
        # or one (the FO1's thumb1/thumb2, both on the left).
        active = self._active_btn
        if active == 9:
            positions = [self._ICON_ZONES[n] for n in ('thumb1', 'thumb3')
                        if n in self._buttons]
        elif active == 8:
            positions = [self._ICON_ZONES[n] for n in ('thumb2', 'thumb4')
                        if n in self._buttons]
        elif active in self._ICON_ZONES:
            positions = [self._ICON_ZONES[active]]
        else:
            positions = []

        cr.set_source_rgb(0.55, 0.55, 0.58)
        _draw_svg_path(cr, self._ICON_SEGMENTS, tx, ty, sx, sy)
        cr.fill()

        # Glow drawn on top of the icon, not behind it - the left/right
        # click zones sit under solid opaque paddle shapes in the traced
        # artwork, so a glow drawn first would be completely covered
        # there (only visible over thin/outline areas like the wheel or
        # thumb bars). Translucent so the linework still shows through.
        r = 15 * min(sx, sy)
        for zx, zy in positions:
            gcx, gcy = zx * sx + tx, zy * sy + ty
            cr.set_source_rgba(0.3, 0.7, 1.0, 0.65)
            cr.arc(gcx, gcy, r, 0, 2 * math.pi)
            cr.fill()

            # Scroll direction arrow, drawn on top of the wheel's glow -
            # a plain wheel click and a scroll are otherwise the same dot.
            if active == 'scroll_up':
                cr.set_source_rgb(1, 1, 1)
                cr.move_to(gcx, gcy - r * 0.5)
                cr.line_to(gcx - r * 0.45, gcy + r * 0.3)
                cr.line_to(gcx + r * 0.45, gcy + r * 0.3)
                cr.close_path()
                cr.fill()
            elif active == 'scroll_down':
                cr.set_source_rgb(1, 1, 1)
                cr.move_to(gcx, gcy + r * 0.5)
                cr.line_to(gcx - r * 0.45, gcy - r * 0.3)
                cr.line_to(gcx + r * 0.45, gcy - r * 0.3)
                cr.close_path()
                cr.fill()


def main():
    app = PulsarMouseApp()
    sys.exit(app.run(sys.argv))


if __name__ == '__main__':
    main()
