"""
Pulsar Nordic chipset — protocol driver.

Covers wireless and wired modes of Pulsar mice using the Nordic MCU
(VID 0x3554).  Known compatible: X2A Wireless, Xlite V3, X2 V2 Mini.

Those models share both PIDs — 0xF507 by cable, 0xF508 through the dongle —
so nothing on the bus tells them apart, and this is one driver for all of
them rather than a guess at which one is plugged in.  They differ in the key
matrix and nothing else: Pulsar's own Cfg.ini carries KM=14 for the X2A and
KM=10 for the Xlite V3 and is otherwise identical (@bluesceada, #30).  The
consequence is in BUTTON_ADDRS below — the right-hand thumb pair is the
X2A's, and on a six-button sibling those slots hold something else.

The protocol is not tied to that VID: the X2 CrazyLight dongle ships under
the Sonix VID 0x3710 but speaks this protocol — see drivers/x2_crazylight.py
and docs/protocol-x2-crazylight.md, which is where most of the register map
below was independently confirmed against a Pulsar Fusion capture.

Protocol based on python-pulsar-mouse-tool by andrewrabert:
https://github.com/andrewrabert/python-pulsar-mouse-tool

USB protocol:
  Interface 1, Endpoint 0x82 (IN), 17-byte packets.
  Write: control transfer  bmRequestType=0x21 bRequest=0x09 wValue=0x0208
  Read:  interrupt transfer EP 0x82, 17 bytes

Packet format (17 bytes):
  [0]     report ID: always 0x08
  [1]     command
  [2-15]  data
  [16]    checksum: uint8(0x55 - sum(bytes[0:16]))

Settings are stored in a flat memory map (addresses 0x00–0xB8).
MEM_GET reads 10 bytes at a time; MEM_SET writes up to 10 bytes.
Each value has a per-byte checksum at the next address: uint8(0x55 - value).

The memory map represents the currently active profile.  Switching profile
via ACTIVE_PROFILE_SET reloads the map from the device.

Status: confirmed in parts, on two of the three models.  @macieqzz read the
        X2A Wireless button layout off hardware (#9); @mwsmws22 verified
        button writes and keyboard shortcuts on an Xlite V3 through its
        dongle, 3554:f508 (#8).  The rest of the map comes from the X2
        CrazyLight Fusion capture, which is the same map.
"""

import ctypes
import os
import select
import struct
import sys
import time
from typing import Optional

import usb.core
import usb.util

from pulsar_mouse.base import PulsarDevice, DeviceCapabilities

# Every configuration report, in both directions, carries this HID report
# ID.  hidraw wants it as the first byte of a write, and it is how a reply
# is told apart from the mouse input sharing this interface.
REPORT_ID = 0x08

# ── Commands ─────────────────────────────────────────────────────────────────

CMD_HANDSHAKE         = 0x01
CMD_STATUS            = 0x03
CMD_POWER             = 0x04
CMD_MEM_SET           = 0x07
CMD_MEM_GET           = 0x08
CMD_RESTORE           = 0x09
CMD_ACTIVE_PROFILE_GET = 0x0E
CMD_ACTIVE_PROFILE_SET = 0x0F
CMD_FW_VERSION        = 0x12

# Nothing in this protocol has been found that says which model answered,
# and the question matters: the X2A Wireless and the Xlite V3 ship the same
# two PIDs (#30).  Measured on an Xlite V3 by @bluesceada, over the cable
# and the dongle, three runs alike:
#
#   0x01  with a zero nonce, 01 at byte 2 and nothing else.  The X2 CL
#         capture has Fusion send a real nonce and get four bytes back plus
#         57 03 05, a tail worth chasing: the last two are that mouse's
#         firmware and 0x57 is unexplained.
#   0x03  01 at byte 6, then three bytes that differ by model - 65 07 45 on
#         the Xlite V3 against the X2 CL capture's 54 ac 3a.  Identical on
#         both connections and in every run, so not a counter; but one
#         mouse of one model cannot tell a model code from a serial.
#   0x15  01 at byte 2, nothing else.
#   0x17  ten zero bytes.
#
# Fusion identifies a mouse by CID and MID through a "CheckPsd" query, and
# its own Debug=2 log shows that happening: "CheckPsd: cid=6, mid=7" three
# milliseconds after the connect, then "RefreshLayout for 0x3395" - the
# sensor that pair maps to - where the default cid=6/mid=1 it starts on maps
# to a 0x3370 (@bluesceada's Xlite V3, #30).  Its Cfg.ini differs between
# that mouse and the X2A in the key matrix alone, KM=14 against KM=10, which
# is the layout that call picks.
#
# That query is command 0x01, and get_model_ids() below is it.  Two usbmon
# captures of Fusion starting (@bluesceada, #30) have it sent three
# milliseconds after the link check, exactly where the log puts CheckPsd:
#
#   > 08 01 00 00 00 08 5f 5f 32 5d ...     a 4-byte nonce at bytes 6-9
#   < 08 01 00 00 00 08 c4 f7 f3 d3 06 07 02 ...
#                       \________/ \___/
#                        the nonce   cid=6, mid=7
#
# The four bytes that come back are the nonce transformed, which nothing
# here needs; the pair after them is the answer, and it was the same in the
# second capture under a different nonce.  Byte 12 was 0x02 both times and
# is unexplained - Fusion's log carries a b4KDevice flag it may be.
#
# Do not go looking for more of this by sending untried command bytes:
# 0x09 is the factory reset.

# The mouse sends this one unprompted when something changed on the device
# itself.  Byte 6 says what.  The report carries no new value — four presses
# of the DPI button across 400/800/1600/3200 produced four identical reports
# (issue #7) — so a listener has to read the setting back.
CMD_EVENT             = 0x0A
EVENT_DPI_CHANGED     = 0x01
EVENT_PROFILE_CHANGED = 0x04

# ── Memory addresses ────────────────────────────────────────────────────────

ADDR_POLLING_RATE     = 0x00
ADDR_DPI_STAGE_COUNT  = 0x02
ADDR_ACTIVE_DPI_STAGE = 0x04
ADDR_LOD_MM           = 0x0A

# DPI stages: 4 bytes each (dpi1, dpi2, dpi3, checksum) × 4 stages
ADDR_DPI_BASE         = 0x0C
DPI_STAGE_SIZE        = 4

# LED stage colors: 4 bytes each (R, G, B, checksum) × 4 stages
ADDR_LED_COLOR_BASE   = 0x2C
LED_COLOR_SIZE        = 4

ADDR_LED_EFFECT        = 0x4C
ADDR_LED_BRIGHTNESS    = 0x4E
ADDR_LED_BREATHE_SPEED = 0x50
ADDR_LED_ENABLED       = 0x52

# Buttons: 4 bytes each (mode, arg1, arg2, checksum)
ADDR_BUTTON_BASE      = 0x60
BUTTON_SIZE           = 4
# What a CID/MID pair means, from the Cfg.ini that ships with Fusion
# Wireless Mice - @bluesceada found the file and @f-o-o-g-s read all 21
# models out of 1.3.3's copy (#30).  CID is 6 for every one of them; the MID
# picks the model, and with it the KM - the key matrix, which is how many
# buttons the mouse has.  KM lines up with what Fusion lets you remap in the
# same file: every KM=14 model has rcKey1-7 and every KM=10 model rcKey1-5.
#
# Only 0x07 has been read off hardware (an Xlite V3, whose CheckPsd answered
# cid=6 mid=7 and whose right-hand slots hold what a six-button mouse keeps
# there).  The duplicated names at 0x12/0x14 and 0x13/0x15 are in the file
# that way, one KM=14 and one KM=10 each.
MODELS_BY_MID = {
    0x01: ('Pulsar Xlite Wireless', 10),
    0x02: ('Pulsar Xlite Mini Wireless', 10),
    0x03: ('Pulsar X2 Mini Wireless', 10),
    0x04: ('Pulsar X2 Wireless', 10),
    0x05: ('Pulsar X2 Mini Bruce Lee', 10),
    0x06: ('Pulsar X2 Bruce Lee', 10),
    0x07: ('Pulsar Xlite V3', 10),
    0x08: ('Pulsar X2A Wireless', 14),
    0x09: ('Pulsar X2A Mini Wireless', 14),
    0x0A: ('Pulsar X2V2 Wireless', 10),
    0x0B: ('Pulsar X2V2 Mini Wireless', 10),
    0x0C: ('Pulsar X2H Wireless', 10),
    0x0D: ('Pulsar X2H Mini Wireless', 10),
    0x0E: ('Pulsar Xlite V3 Mini', 10),
    0x0F: ('Pulsar Xlite V3 Large', 10),
    0x10: ('Pulsar Xlite V3 Custom Optical', 10),
    0x11: ('Pulsar Xlite V3 Custom Mech', 10),
    0x12: ('Pulsar X2 Custom Optical', 14),
    0x13: ('Pulsar X2 Custom Mech', 14),
    0x14: ('Pulsar X2 Custom Optical', 10),
    0x15: ('Pulsar X2 Custom Mech', 10),
}

# A MID that answered but is not in the table above is taken as six-button.
# Four of the 21 are KM=14 and they are all known, so a model newer than
# that file is far likelier to be another KM=10 - and the two ways of being
# wrong are not equal: offering two buttons that are not there writes into
# slots the firmware uses for something else, where hiding two that are
# leaves them unreachable until this table grows a row.  A mouse that will
# not say at all is a different case and keeps all eight; see _model_km().
_KM_UNKNOWN_MID = 10

KM_RIGHT_FLANK = ('thumb3', 'thumb4')

BUTTON_ADDRS = {
    'left':    0x60,
    'right':   0x64,
    'wheel':   0x68,
    # Xlite V3: physical top = 0x70, bottom = 0x6C (andrewrabert FORWARD/BACK).
    'thumb2':  0x6C,   # left side bottom / back (backward)
    'thumb1':  0x70,   # left side top / front (forward)
    # 0x74-0x7C read off a Pulsar X2A Wireless by @macieqzz.  0x74 is
    # corroborated independently: a Fusion capture of an X2 CrazyLight has
    # 02 01 (a DPI-type action) in that slot - different model, same table.
    # The thumb pair is the X2A's own: a mouse with one side of buttons uses
    # 0x78 and 0x7C for something else rather than leaving them spare - the
    # same CrazyLight dump has 02 02 and 02 03 there - so on an Xlite V3,
    # which shares this driver and both PIDs, they read as a thumb binding
    # that isn't one and writing them writes over whatever is (#30).
    'dpi':     0x74,   # DPI button
    'thumb4':  0x78,   # right side back (backward)
    'thumb3':  0x7C,   # right side front (forward)
}

ADDR_DEBOUNCE         = 0xA9
ADDR_MOTION_SYNC      = 0xAB
# Fusion writes the auto-sleep timeout to 0xAD *and* 0xB7 in the X2
# CrazyLight capture, always with the same value - which is where the
# mirroring came from, and the only mouse it holds for.  On this family
# 0xAD is not the timeout: it read 06 in every dump and capture in #30,
# including a profile whose timer was 10 s, where 0xB7 read 01.  Still
# unidentified; the app has a "Dormancy time" string as well as an "Auto
# Sleep" one, which would fit a second timer.
ADDR_AUTOSLEEP_ALT    = 0xAD
ADDR_ANGLE_SNAP       = 0xAF
ADDR_RIPPLE_CONTROL   = 0xB1
ADDR_TURBO_MODE       = 0xB5
# The sleep timeout on this family, confirmed by watching Fusion move it
# (#30): both of its writes went here and nowhere else, 3c for 10 minutes
# and 0c for 2, and it has matched what Fusion showed every time - 12 for
# 3 minutes, 06 for 1, 01 for 10 seconds.  Per profile: 06 on profile 1 and
# 01 on profile 2 of the same mouse, in the same read.
ADDR_AUTOSLEEP        = 0xB7

# ── Encoding tables ─────────────────────────────────────────────────────────

# Rates up to 1 kHz encode the report period in milliseconds; the high
# rates use separate flag bits.  125 Hz, 2 K, 4 K and 8 K are confirmed from
# a Pulsar Fusion capture of the X2 CrazyLight (issue #7); 250/500/1000 come
# from andrewrabert's tool.
POLL_HZ_TO_VAL = {1000: 0x01, 500: 0x02, 250: 0x04, 125: 0x08,
                  2000: 0x10, 4000: 0x20, 8000: 0x40}
POLL_VAL_TO_HZ = {v: k for k, v in POLL_HZ_TO_VAL.items()}

# The "Pulsar 4K Wireless Receiver" goes past the 1 kHz the cable and the
# other receiver carry.  The mouse stores one rate for whichever link it is
# on, so the link decides what to offer.
PID_4K_RECEIVER = 0xF509
RATES_4K = [125, 250, 500, 1000, 2000, 4000]

LED_EFFECT_STEADY  = 0x01
LED_EFFECT_BREATHE = 0x02

BUTTON_MODE_DISABLED       = 0x00
BUTTON_MODE_MOUSE          = 0x01
BUTTON_MODE_DPI_CHANGE     = 0x02
BUTTON_MODE_CUSTOM         = 0x05  # ShortcutKey (not inline mod/key)
BUTTON_MODE_MACRO          = 0x06
BUTTON_MODE_PROFILE_CHANGE = 0x09
BUTTON_MODE_DPI_LOCK       = 0x0A

# Keyboard shortcuts and media keys live in a separate 16-bit address space
# (Bibimbap / Fusion layout): base 0x100, 32 bytes per button index.
# Button slot mode 0x05 stores a pointer (hi, lo) to that record — NOT
# (modifier, key).  Confirmed via Pulsar Bibimbap cMouse encoding + 
# andrewrabert ADDR_BUTTON_CUSTOM1 = (0x01, 0x20) == 0x120 == 0x100+32*1.
# Fusion itself leaves those two bytes 00 00 and lets the button's index
# imply the address, which is why the read below falls back to it (#30).
SHORTCUT_BASE = 0x100
SHORTCUT_SIZE = 32
HID_EVT_MOD = 0x00
HID_EVT_KEY = 0x01
# HID Consumer Control: the media keys.  On this family they are not a
# button mode of their own (the Sonix mice use 0x0d) but mode 0x05 with a
# record like any shortcut, carrying the 16-bit Consumer usage little-endian.
# @bluesceada bound an Xlite V3 thumb button to Volume Up and then to Volume
# Down and dumped either side (#30): slot 0x70 went to `05 00 00 50` both
# times, and the record at 0x180 read
#
#     02 82 e9 00 42 e9 00 bd   ff ... (vol+, usage 0x00e9)
#     02 82 ea 00 42 ea 00 bb   ff ... (vol-, usage 0x00ea)
#
# - the same press/release shape _pack_shortcut() already built for keys,
# with 0x02 where the event type had only ever been 0x00 or 0x01.
HID_EVT_CONSUMER = 0x02

# Nordic mouse action values are bitmasks, Sonix are sequential.
# Translate so hid.py's describe_button() works universally.
_NORDIC_MOUSE_TO_SONIX = {
    0x01: 0x01,  # left
    0x02: 0x02,  # right
    0x04: 0x03,  # wheel
    0x08: 0x04,  # backward (back)
    0x10: 0x05,  # forward
}
_SONIX_MOUSE_TO_NORDIC = {v: k for k, v in _NORDIC_MOUSE_TO_SONIX.items()}

from pulsar_mouse.hid import (BTN_TYPE_DISABLED, BTN_TYPE_MOUSE, BTN_TYPE_KEYBOARD,
                               BTN_TYPE_DPI, BTN_TYPE_MEDIA, BTN_TYPE_PROFILE)


def _model_km(mid):
    """The key matrix for a MID: None when the mouse would not say."""
    if mid is None:
        return None
    model = MODELS_BY_MID.get(mid)
    return model[1] if model else _KM_UNKNOWN_MID


def _shortcut_addr(btn_name: str, addrs: dict = BUTTON_ADDRS) -> int:
    """Shortcut records are indexed by button slot order (0x60, 0x64, …)."""
    btn_addr = addrs[btn_name]
    index = (btn_addr - ADDR_BUTTON_BASE) // BUTTON_SIZE
    return SHORTCUT_BASE + SHORTCUT_SIZE * index


def _pack_shortcut(events: list[tuple[int, int]]) -> bytes:
    """Bibimbap Qi()-compatible record: every event pressed, then released.

    The count byte is press and release entries together, so one event
    reads 02.  Each entry is a type with 0x80 for press or 0x40 for
    release, then its value little-endian.  The record ends in the same
    checksum every record in this memory has, 0x55 minus its bytes.
    """
    buf = bytearray()
    buf.append(2 * len(events))
    for typ, val in events:
        buf.append(0x80 | typ)
        buf.append(val & 0xff)
        buf.append((val >> 8) & 0xff)
    for typ, val in reversed(events):
        buf.append(0x40 | typ)
        buf.append(val & 0xff)
        buf.append((val >> 8) & 0xff)
    buf.append(ctypes.c_uint8(0x55 - sum(buf)).value)
    return bytes(buf)


def _build_shortcut_blob(mod: int, key: int) -> bytes:
    """A keyboard shortcut: its modifiers, then its key."""
    events: list[tuple[int, int]] = []
    # Modifier values match Bibimbap HID map (LCtrl=1, LShift=2, …).
    for bit in (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80):
        if mod & bit:
            events.append((HID_EVT_MOD, bit))
    if key:
        events.append((HID_EVT_KEY, key))
    if not events:
        raise ValueError("Keyboard shortcut needs a key or modifier")
    return _pack_shortcut(events)


def _build_media_blob(code: int) -> bytes:
    """A media key: one HID Consumer usage - see HID_EVT_CONSUMER."""
    if not code:
        raise ValueError("Media binding needs a HID Consumer usage code")
    return _pack_shortcut([(HID_EVT_CONSUMER, code)])


def _parse_shortcut_blob(blob: bytes) -> tuple[int, int, int]:
    """Sonix-style (type, a1, a2) for whatever a shortcut record holds.

    A record nobody has written, or one this cannot read, is a keyboard
    shortcut with no key - which is what the slot pointed at before
    anything bound it, and what describe_button() calls 0x00.
    """
    mod = key = media = 0
    n_events = blob[0] // 2 if blob else 0
    if n_events > 0 and 1 + 3 * n_events <= len(blob):
        for i in range(n_events):
            flags = blob[1 + 3 * i]
            if not (flags & 0x80):
                continue  # only count press events
            typ = flags & 0x0f
            val = blob[2 + 3 * i] | (blob[3 + 3 * i] << 8)
            if typ == HID_EVT_MOD:
                mod |= val
            elif typ == HID_EVT_KEY:
                key = val
            elif typ == HID_EVT_CONSUMER:
                media = val
    if media:
        return (BTN_TYPE_MEDIA, media & 0xff, (media >> 8) & 0xff)
    return (BTN_TYPE_KEYBOARD, mod, key)


# ── DPI encoding (3 bytes per stage) ────────────────────────────────────────
# A stage is [x_lo, y_lo, high] + checksum.  `high` carries the same nibble
# twice, one per axis.  Rotating that nibble left by 2 yields a byte split
# into [mode:2][page:2]:
#
#     dpi = (lo + base[mode] + 256 * page) * step[mode]
#
# `page` extends the 8-bit `lo` to 10 bits.  `mode` selects the DPI
# granularity, which is how the range reaches past 1024 * finest_step
# without widening the field — the X2 CrazyLight steps by 10 DPI up to
# 10240, then by 50 to 25600, then by 100.  Devices we have only ever seen
# use the finest mode declare just that one, which reproduces the original
# single-mode formula exactly.
#
# Each _DPI_MODES entry is (mode, step multiple of dpi_step, base, highest
# DPI encoded in this mode).  A None limit means "everything above".
DPI_MODES_SINGLE = ((0, 1, 1, None),)


def _rot2(nibble: int) -> int:
    """Rotate a 4-bit value left by 2.  Self-inverse."""
    return ((nibble << 2) | (nibble >> 2)) & 0x0F


def _dpi_to_raw(dpi: int, step: int = 50, modes=DPI_MODES_SINGLE) -> bytes:
    def pick(value):
        for mode, mult, base, limit in modes:
            if limit is None or value <= limit:
                return mode, mult, base
        return modes[-1][:3]

    mode, mult, base = pick(dpi)
    # Snap to what this mode can express: above the finest mode the device
    # simply has no finer granularity to offer.  Snapping can land back on a
    # finer mode's limit (25610 -> 25600), and that value belongs to the finer
    # mode, so choose again.  A given DPI then always encodes to one byte form,
    # the one Fusion writes.
    snapped = round(dpi / (step * mult)) * step * mult
    if snapped != dpi:
        mode, mult, base = pick(snapped)
    index = round(snapped / (step * mult)) - base
    if not 0 <= index <= 1023:
        raise ValueError(f"DPI {dpi} is out of range for this device")
    page, low = divmod(index, 256)
    nib = _rot2((mode << 2) | page)
    return bytes([low, low, (nib << 4) | nib])


def _raw_to_dpi(raw: bytes, step: int = 50, modes=DPI_MODES_SINGLE) -> int:
    high = _rot2(raw[2] & 0x0F)
    mode, page = high >> 2, high & 0x03
    for m, mult, base, _limit in modes:
        if m == mode:
            break
    else:
        # Unknown mode: fall back to the finest one rather than inventing a
        # number.  Flagged here because it means the map is incomplete.
        _m, mult, base, _l = modes[0]
    return (raw[0] + base + 256 * page) * step * mult


# ── Driver ───────────────────────────────────────────────────────────────────

class PulsarNordic(PulsarDevice):
    """Driver for Pulsar mice with Nordic chipset (wireless/wired).

    Settings are read into a memory cache on open().  Getters read from
    cache; setters write to the device and update the cache.
    """

    capabilities = DeviceCapabilities(
        # Two models and one driver, because the PIDs are the same on both
        # and the protocol is too; the Xlite V3 is named here so its owners
        # aren't told they have an X2A (#30).
        name='Pulsar X2A Wireless / Xlite V3',
        # F509 is the 4K receiver, and was claimed before anyone had one.
        # It sat in Fusion's own Cfg.ini beside the other two and had never
        # been seen on a bus here (@f-o-o-g-s, #30); claiming it anyway beat
        # telling its owner no supported mouse was plugged in, because the
        # identity read says which model it is whatever the PID, and the
        # comment here predicted the cost: "if it turns out to be the 4K
        # link its owner will find polling rates missing from the list
        # rather than anything written wrong".
        #
        # That is exactly how it played out.  @keasbeexd has one, and
        # measured it on an X2H Mini Wireless by counting reports: 3780 per
        # second on the 4000 setting, 2000 on 2000, 1000 on 1000 (#51).  So
        # the rates are real rather than inferred from the encoding table,
        # which already carried 0x10 and 0x20 from the CrazyLight.  The link
        # decides them, not the mouse - see _link_rates().
        vid_pid_pairs=[(0x3554, 0xF507), (0x3554, 0xF508), (0x3554, 0xF509)],
        interface_num=1,
        report_size=17,
        # Four, measured at last: @bluesceada switched to 3 and 4 in Fusion
        # and with a button bound to a profile switch, and the 2026-10-29
        # capture showed 1 and 2 taking the same 0x0F this driver sends
        # (#30).  It was 1 here, which left every profile but the active one
        # unreachable - and the app editing whichever one the mouse happened
        # to be on while calling it profile 1.
        #
        # One value for all 21 models, which is the same bet the rest of
        # these capabilities make; Fusion's Cfg.ini has no per-model count
        # to do better with.  What makes it safe is that a switch the mouse
        # refuses now raises - see _switch_to() - instead of leaving a read
        # addressing the profile it is still on.
        num_profiles=4,
        # The memory map *is* the active profile on this family, so
        # everything in it is per profile by construction.  Two measured
        # rather than assumed: debounce read 3 ms on profile 1 and 2 ms on
        # profile 2 of the same mouse, and the sleep timer 1 min and 10 s.
        per_profile_globals=True,
        # Four, and now cross-checked rather than inherited: every one of
        # the 21 models in Fusion's Cfg.ini carries DM=4, with four values
        # in its DPI= line and four colours in its DC= (@f-o-o-g-s, #30).
        # That file has nothing to say about the profile count, which is why
        # num_profiles above is still the one number here that is known to
        # be wrong - see MODELS_BY_MID.
        max_dpi_stages=4,
        dpi_min=50,
        dpi_max=26000,
        dpi_step=50,
        buttons={
            'left':    0x01,
            'right':   0x02,
            'wheel':   0x03,
            'thumb1':  0x04,   # left side front (forward)
            'thumb2':  0x05,   # left side back  (backward)
            'thumb3':  0x06,   # right side front (forward)
            'thumb4':  0x07,   # right side back  (backward)
            'dpi':     0x0b,   # DPI button
        },
        polling_rates=[125, 250, 500, 1000],
        lod_values=[1, 2],
        # Nothing arrived on the config interface while a tester carried an
        # X2 CrazyLight away from its dongle, and nothing arrives on a timer.
        reports_signal_quality=False,
        has_breathe_speed=True,
        breathe_speed_range=(1, 5),
        debounce_range=(0, 30),
        # 0xB7 in units of 10 s, and Fusion's own slider gives the ends:
        # @bluesceada's profile 2 sat at its minimum, 01, and a drag to the
        # far end wrote 3c (@f-o-o-g-s read it off the capture, #30).
        # Without this the slider would offer the base class's 30-900 s,
        # which is neither end of what this mouse takes.
        #
        # Every 10 s, not only Fusion's stops.  Fusion offers 10, 20 and
        # 30 s and then whole minutes, but @bluesceada set 50 s here and
        # timed the light going out: the register takes what it is given, so
        # this app keeps offering the finer step.
        power_saving_range=(10, 600, 10),
        has_stage_colors=True,
        button_labels={
            'left': 'Left Click', 'right': 'Right Click',
            'wheel': 'Wheel Click',
            'thumb1': 'Thumb 1 (forward)', 'thumb2': 'Thumb 2 (back)',
            'thumb3': 'Thumb 3 (forward)', 'thumb4': 'Thumb 4 (back)',
            'dpi': 'DPI Button',
        },
    )

    _ENDPOINT_IN = 0x82
    _INPUT_REPORT_IDS = (REPORT_ID,)

    # Per-model overrides.  Subclasses that share the protocol but differ in
    # layout (extra buttons, a third LOD step) replace these.
    _BUTTON_ADDRS: dict = BUTTON_ADDRS
    _LOD_CODES: dict = {1: 0x01, 2: 0x02}   # LOD in mm -> stored code
    _DPI_MODES: tuple = DPI_MODES_SINGLE    # see the DPI encoding notes

    def __init__(self):
        self._mid = None        # see _model_mid()
        self._pid = None        # which link is open
        self._dev = None        # pyusb handle, only on the fallback path
        self._fd = None         # hidraw fd, the path this normally takes
        self._mem = {}
        self._profile = None   # active profile, 1-based; None until read
        self._home_profile = None    # the profile to leave the mouse on

    # ── Connection lifecycle ─────────────────────────────────────────────

    def open(self) -> None:
        caps = self.capabilities
        if self._dev is not None or self._fd is not None:
            return          # already open; claiming twice would be EBUSY

        # hidraw first, because claiming this interface over libusb means
        # detaching the kernel's HID driver from it - and on these mice
        # interface 1 is not a configuration-only interface.  Its report
        # descriptor carries Consumer and Generic Desktop usages including
        # the wheel, at a 49-byte packet and 8 kHz: it is the mouse's real
        # input path, with interface 0 as the boot-compatible fallback.  Every
        # battery poll used to pull the kernel driver off it and hand it back
        # a moment later, which a game reading raw input sees as the wheel
        # dropping out and returning (issue #13, reported as the camera
        # snapping around in GTA 5 whenever the wheel moved).
        #
        # Through hidraw nothing is detached: the kernel keeps driving the
        # mouse while we talk to it.  Interface 1 has no OUT endpoint, so a
        # write here becomes the same SET_REPORT control transfer libusb was
        # sending by hand.
        path = self.find_hidraw()
        self._pid = self._hidraw_pid(path) if path else None
        if not path:
            self._warn_libusb_fallback('no hidraw node for the config interface')
        else:
            try:
                self._fd = os.open(path, os.O_RDWR)
            except OSError as why:
                # Usually permissions: the udev rules grant read *and* write
                # on these nodes, and a rule from an older install won't.
                self._warn_libusb_fallback(f'{path}: {why}')
                self._fd = None
            else:
                try:
                    self._after_open()
                except Exception:
                    os.close(self._fd)
                    self._fd = None
                    self._mem = {}
                    raise
                return

        dev = None
        for vid, pid in caps.vid_pid_pairs:
            dev = usb.core.find(idVendor=vid, idProduct=pid)
            if dev is not None:
                break
        if dev is None:
            pairs = ', '.join(f'0x{v:04x}:0x{p:04x}'
                              for v, p in caps.vid_pid_pairs)
            raise RuntimeError(f"{caps.name} not found ({pairs}). "
                               "Is the mouse plugged in?")
        self._pid = dev.idProduct
        iface = caps.interface_num
        if dev.is_kernel_driver_active(iface):
            dev.detach_kernel_driver(iface)
        usb.util.claim_interface(dev, iface)
        self._dev = dev
        # Everything past the claim has to hand the interface back if it
        # throws.  A timeout in the initial read used to propagate with the
        # claim still held and self._dev still set, so every later open()
        # re-found the device, claimed a second time, and failed with EBUSY
        # ("Resource busy") for the rest of the process's life - reported
        # from the GUI as closing the window to tray and reopening it.
        try:
            self._after_open()
        except Exception:
            self._dev = None
            self._mem = {}
            usb.util.release_interface(dev, iface)
            try:
                dev.attach_kernel_driver(iface)
            except Exception:
                pass
            raise

    # Said once per process: a fallback is not a failure, so it mustn't shout,
    # but it is silent otherwise and the difference matters — on the libusb
    # path configuring still detaches the kernel driver from an interface
    # that carries input (#13).  Anyone testing that fix needs to know which
    # path they are actually on.
    _warned_libusb_fallback = False

    @classmethod
    def _warn_libusb_fallback(cls, why: str) -> None:
        if PulsarNordic._warned_libusb_fallback:
            return
        PulsarNordic._warned_libusb_fallback = True
        print(f'pulsar-mouse: talking to the mouse over libusb, not hidraw '
              f'({why}).\n'
              f'  Configuring will briefly detach the kernel driver from an '
              f'interface that also carries input, which can disturb the '
              f'mouse while a game is running (issue #13).',
              file=sys.stderr)

    def _after_open(self) -> None:
        """Read the memory map and note which profile the user was on."""
        self._mem_read_all()
        if self.capabilities.num_profiles > 1:
            try:
                self._home_profile = self.get_active_profile()
            except Exception:
                self._profile = None

    def close(self) -> None:
        if self._dev is None and self._fd is None:
            return
        # Reading or editing another profile has to switch the mouse to it,
        # because the memory map is whichever one is loaded.  Undo those
        # incidental switches — but never one the caller asked for with
        # set_active_profile(), which moves _home_profile along with it.
        if self._home_profile and self._profile != self._home_profile:
            try:
                self._command(CMD_ACTIVE_PROFILE_SET, b5=0x01,
                              b6=self._home_profile - 1)
                self._drain()
            except Exception:
                pass
        if self._fd is not None:
            os.close(self._fd)      # nothing was detached, nothing to restore
            self._fd = None
        else:
            iface = self.capabilities.interface_num
            usb.util.release_interface(self._dev, iface)
            try:
                self._dev.attach_kernel_driver(iface)
            except Exception:
                pass
        self._dev = None
        self._mem = {}
        self._profile = None
        self._home_profile = None

    # ── Low-level protocol ───────────────────────────────────────────────

    @staticmethod
    def _checksum(*values) -> int:
        return ctypes.c_uint8(0x55 - sum(values)).value

    def _build_packet(self, command, **kwargs):
        pkt = [0] * 16
        pkt[0] = REPORT_ID
        pkt[1] = command
        for key, val in kwargs.items():
            idx = int(key.replace('b', ''))
            pkt[idx] = val
        pkt.append(self._checksum(*pkt))
        return bytes(pkt)

    def _send(self, packet):
        if self._fd is not None:
            # packet[0] is already the report ID (0x08), which is what hidraw
            # wants at the front of an output report.
            os.write(self._fd, packet)
            return
        iface = self.capabilities.interface_num
        self._dev.ctrl_transfer(0x21, 0x09, 0x0208, iface, packet)

    def _recv(self, timeout_ms: int = 2000):
        if self._fd is None:
            return bytes(self._dev.read(self._ENDPOINT_IN,
                                        self.capabilities.report_size,
                                        timeout=timeout_ms))
        # This interface carries the mouse's own input as well as our
        # replies, so movement and button reports arrive here too.  Skip
        # anything that isn't a configuration report rather than handing a
        # command someone's mouse movement as its answer.
        size = self.capabilities.report_size
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise usb.core.USBTimeoutError('hidraw read timed out', None, None)
            ready, _w, _x = select.select([self._fd], [], [], remaining)
            if not ready:
                continue
            data = os.read(self._fd, 64)
            if (len(data) == size
                    and data[0] in self._INPUT_REPORT_IDS
                    and self._checksum(*data[:size - 1]) == data[size - 1]):
                return bytes(data)

    # Unsolicited reports do arrive: 0x0A follows every profile switch, and
    # also turns up on its own mid-session.  Taking whatever lands next would
    # hand one command another's reply and desync everything after it.
    _MAX_STALE_REPLIES = 4

    @staticmethod
    def _echoes(request, response) -> bool:
        """A memory read is answered with the request's address and length
        echoed back.  hidraw hands every open handle every report, so another
        process talking to the mouse would otherwise have its replies taken
        for ours."""
        if request[1] == CMD_MEM_GET:
            return request[3:6] == response[3:6]
        return True

    def _command(self, cmd, **kwargs):
        pkt = self._build_packet(cmd, **kwargs)
        self._send(pkt)
        for _ in range(self._MAX_STALE_REPLIES + 1):
            resp = self._recv()
            if len(resp) > 1 and resp[1] == cmd and self._echoes(pkt, resp):
                return resp
        # Say what did arrive, not just that nothing fit.  The echo check
        # above is confirmed on the Areson (@dbergPROTAKT, #23) and assumed
        # for the rest of the family; if a model answers a memory read
        # without echoing the address, this message is what distinguishes
        # that from a mouse that simply said nothing.
        raise RuntimeError(
            f"received no response for command 0x{cmd:02x} after "
            f"{self._MAX_STALE_REPLIES + 1} unrelated reports; "
            f"last was {resp[:6].hex(' ')} "
            f"(asked for {pkt[:6].hex(' ')})")

    def _drain(self):
        """Discard unsolicited replies.

        A profile switch answers with the 0x0F echo *and* an 0x0A carrying the
        profile-changed event (0x04 at byte 6, which is EVENT_PROFILE_CHANGED
        and not a count of anything - it reads 04 on a four-profile mouse
        either way, so nothing can be counted from it); leaving the extra
        report queued desynchronises every
        later _command().
        """
        while True:
            try:
                self._recv(timeout_ms=50)
            except Exception:
                return

    # ── Memory access ────────────────────────────────────────────────────

    def _mem_read_all(self):
        """Read the settings memory map (0x00–0xC0) into cache."""
        self._mem = {}
        addr = 0x00
        while addr <= 0xC0:
            chunk = self._mem_read_range(addr, 10)
            for i, val in enumerate(chunk):
                self._mem[addr + i] = val
            addr += 10

    def _mem_read_range(self, start: int, length: int) -> bytes:
        """Read `length` bytes from a 16-bit memory address."""
        out = bytearray()
        offset = 0
        while offset < length:
            n = min(10, length - offset)
            addr = start + offset
            resp = self._command(
                CMD_MEM_GET,
                b3=(addr >> 8) & 0xff,
                b4=addr & 0xff,
                b5=n,
            )
            out.extend(resp[6:6 + n])
            offset += n
        return bytes(out)

    def _mem_write(self, addresses: dict[int, int]):
        """Write a contiguous block of memory addresses to the device."""
        if not addresses:
            return
        start = min(addresses)
        end = max(addresses)
        length = end - start + 1
        if length > 10:
            raise ValueError("Cannot write more than 10 bytes at once")
        # Fill gaps so the device gets a dense block.
        data = bytes(addresses.get(start + i, self._mem.get(start + i, 0))
                     for i in range(length))
        self._mem_write_bytes(start, data)

    def _mem_write_bytes(self, start: int, data: bytes) -> None:
        """Write an arbitrary-length blob via 10-byte MEM_SET chunks."""
        offset = 0
        while offset < len(data):
            chunk = data[offset:offset + 10]
            addr = start + offset
            kwargs = {
                'b3': (addr >> 8) & 0xff,
                'b4': addr & 0xff,
                'b5': len(chunk),
            }
            for i, val in enumerate(chunk):
                kwargs[f'b{6 + i}'] = val
            self._command(CMD_MEM_SET, **kwargs)
            for i, val in enumerate(chunk):
                self._mem[addr + i] = val
            offset += len(chunk)

    def _write_value(self, addr: int, value: int):
        """Write a single value with its per-byte checksum."""
        self._mem_write({
            addr: value,
            addr + 1: self._checksum(value),
        })

    def _write_bool(self, addr: int, enabled: bool):
        self._write_value(addr, 1 if enabled else 0)

    # ── Device information ───────────────────────────────────────────────

    def get_firmware_version(self) -> str:
        """Query the mouse firmware version (command 0x12).

        The two bytes are packed decimal, not numbers.  @bluesceada's Xlite
        V3 answers 02 18, which Fusion shows as "Mouse V0218" and Pulsar's
        own updater as "V2.18", where reading the second byte as a number
        made it 2.24 (#30).  The X2 CrazyLight's 03 05 reads the same either
        way, which is why this stood; its dongle answers 03 00, "V0300".
        """
        try:
            resp = self._command(CMD_FW_VERSION)
        except Exception:
            return 'unknown'
        return f'{resp[6]:x}.{resp[7]:02x}'

    def get_model_ids(self) -> tuple[int, int]:
        """(CID, MID): the pair Fusion identifies one of these mice by.

        Three models share both PIDs, so this is the only thing that tells
        them apart - see the note above the commands for the capture it came
        from.  @bluesceada's Xlite V3 answers (6, 7); nothing else has been
        read yet, so no driver decides anything on it.  The CLI prints it,
        which is how the rest get collected.

        The nonce is random, as Fusion's is.  Its answer is not checked:
        two captures show the pair arriving regardless of what went out.
        """
        nonce = os.urandom(4)
        resp = self._command(CMD_HANDSHAKE, b5=0x08,
                             b6=nonce[0], b7=nonce[1],
                             b8=nonce[2], b9=nonce[3])
        # Byte 2 is a status: 0 in every reply Fusion got, 1 in the one the
        # zero-nonce probe got, and the X2 CrazyLight capture has it 0
        # throughout (@f-o-o-g-s, #30).  _command() only matches the command
        # byte, so without this a refusal would be read as cid=0 mid=0 and
        # remembered as a model.
        if resp[2] != 0x00 or not resp[10] or not resp[11]:
            raise IOError(
                f"the mouse would not say what it is: status "
                f"0x{resp[2]:02x}, cid={resp[10]}, mid={resp[11]}")
        return resp[10], resp[11]

    # ── Active profile ───────────────────────────────────────────────────
    # The memory map *is* the active profile: switching reloads all of it.
    # The device numbers profiles from 0, the rest of the codebase from 1.

    def get_active_profile(self) -> int:
        resp = self._command(CMD_ACTIVE_PROFILE_GET)
        self._profile = resp[6] + 1
        return self._profile

    def set_active_profile(self, profile: int) -> None:
        """Make `profile` the one the mouse uses — and keep it there."""
        count = self.capabilities.num_profiles
        if not 1 <= profile <= count:
            raise ValueError(f"Profile must be 1–{count}")
        self._home_profile = profile
        if profile != self._profile:
            self._switch_to(profile)

    def _switch_to(self, profile: int) -> None:
        """Load `profile` into the memory window.  Doesn't change which
        profile close() leaves the mouse on — see set_active_profile()."""
        resp = self._command(CMD_ACTIVE_PROFILE_SET, b5=0x01, b6=profile - 1)
        # Byte 2 is a status, as it is on the handshake: 0 in all 218
        # replies of the capture this came from, and in the X2 CrazyLight's
        # traffic throughout (@f-o-o-g-s, #30).  Raising on anything else is the
        # safer way round - a switch that did not take leaves every read and
        # write after it addressing the profile the mouse is still on while
        # calling it this one.
        if resp[2] != 0x00:
            raise IOError(
                f"the mouse would not switch to profile {profile} "
                f"(status byte 0x{resp[2]:02x})")
        self._drain()
        self._profile = profile
        self._mem_read_all()

    def _ensure_profile(self, profile) -> None:
        """Load `profile` if the cached memory map is a different one."""
        if self.capabilities.num_profiles <= 1 or not profile:
            return
        if self._profile is None:
            self.get_active_profile()
        if profile != self._profile:
            self._switch_to(profile)

    def _tunable_profile(self, profile) -> None:
        """Load the profile a profile-less setting should act on.

        PulsarDevice's polling/debounce/snap/ripple/motion accessors take no
        profile, and the contract elsewhere in the codebase is that they
        follow the *active* profile.  On devices where they're stored per
        profile (per_profile_globals) they also accept an explicit
        `profile`.  Either way, don't just use whatever happens to be
        cached: a read of another profile may have left that loaded.
        """
        self._ensure_profile(profile or self._home_profile)

    # ── Global settings ──────────────────────────────────────────────────

    @staticmethod
    def _hidraw_pid(path: str, root: str = '/sys/class/hidraw') -> Optional[int]:
        try:
            with open(os.path.join(root, os.path.basename(path),
                                   'device', 'uevent')) as f:
                for line in f:
                    if line.startswith('HID_ID='):
                        return int(line.rsplit(':', 1)[1], 16)
        except (OSError, ValueError):
            pass
        return None

    def _link_rates(self) -> list:
        """The polling rates the open connection can carry."""
        if self._pid == PID_4K_RECEIVER:
            return RATES_4K
        # The class's list, not the instance's: that one may still describe
        # the link this mouse was on last.
        return type(self).capabilities.polling_rates

    def get_stored_polling_rate(self, profile=None) -> int:
        """The rate held in the profile, whatever the link can carry.

        A driver whose connection caps the rate reports the capped figure
        from get_polling_rate(), so anything that saves a value and writes it
        back later has to read this one instead — otherwise it quietly
        rewrites the profile down to the cap.
        """
        self._tunable_profile(profile)
        val = self._mem.get(ADDR_POLLING_RATE, 0x01)
        return POLL_VAL_TO_HZ.get(val, 1000)

    def get_polling_rate(self, profile=None) -> int:
        # A rate stored for a faster link runs at this one's top speed.
        return min(self.get_stored_polling_rate(profile),
                   max(self._link_rates()))

    def set_polling_rate(self, hz: int, profile=None) -> None:
        rates = self._link_rates()
        val = POLL_HZ_TO_VAL.get(hz)
        if val is None or hz not in rates:
            raise ValueError(f"Polling rate must be one of {rates}")
        if hz == max(rates) and self.get_stored_polling_rate(profile) > hz:
            return      # already at this link's top; keep the faster rate
        self._tunable_profile(profile)
        self._write_value(ADDR_POLLING_RATE, val)

    def get_debounce(self, profile=None) -> int:
        self._tunable_profile(profile)
        return self._mem.get(ADDR_DEBOUNCE, 0)

    def set_debounce(self, ms: int, profile=None) -> None:
        lo, hi = self.capabilities.debounce_range
        if not lo <= ms <= hi:
            raise ValueError(f"Debounce must be {lo}–{hi} ms")
        self._tunable_profile(profile)
        self._write_value(ADDR_DEBOUNCE, ms)

    def get_angle_snap(self, profile=None) -> bool:
        self._tunable_profile(profile)
        return bool(self._mem.get(ADDR_ANGLE_SNAP, 0))

    def set_angle_snap(self, enabled: bool, profile=None) -> None:
        self._tunable_profile(profile)
        self._write_bool(ADDR_ANGLE_SNAP, enabled)

    def get_ripple_control(self, profile=None) -> bool:
        self._tunable_profile(profile)
        return bool(self._mem.get(ADDR_RIPPLE_CONTROL, 0))

    def set_ripple_control(self, enabled: bool, profile=None) -> None:
        self._tunable_profile(profile)
        self._write_bool(ADDR_RIPPLE_CONTROL, enabled)

    def get_motion_sync(self, profile=None) -> bool:
        self._tunable_profile(profile)
        return bool(self._mem.get(ADDR_MOTION_SYNC, 0))

    def set_motion_sync(self, enabled: bool, profile=None) -> None:
        self._tunable_profile(profile)
        self._write_bool(ADDR_MOTION_SYNC, enabled)

    # ── Per-profile: DPI stages ──────────────────────────────────────────

    def get_dpi_stages(self, profile: int) -> dict:
        self._ensure_profile(profile)
        step = self.capabilities.dpi_step
        count = self._mem.get(ADDR_DPI_STAGE_COUNT, 4)
        # The device stores the active stage 0-based; the rest of the
        # codebase (CLI, GUI, base.export_profile) counts stages from 1.
        active = self._mem.get(ADDR_ACTIVE_DPI_STAGE, 0) + 1
        stages = []
        for i in range(count):
            base = ADDR_DPI_BASE + i * DPI_STAGE_SIZE
            raw = bytes([self._mem.get(base + j, 0) for j in range(3)])
            dpi = _raw_to_dpi(raw, step, self._DPI_MODES)
            stages.append((dpi, dpi))
        return {'active': active, 'count': count, 'stages': stages}

    def set_dpi_stages(self, stages: list[int], active: int, profile: int) -> None:
        self._ensure_profile(profile)
        caps = self.capabilities
        if not 1 <= len(stages) <= caps.max_dpi_stages:
            raise ValueError(f"Must have 1–{caps.max_dpi_stages} DPI stages")
        if not 1 <= active <= len(stages):
            raise ValueError(f"Active stage must be 1–{len(stages)}")

        # Write stage count
        self._write_value(ADDR_DPI_STAGE_COUNT, len(stages))

        # Write active stage (stored 0-based)
        self._write_value(ADDR_ACTIVE_DPI_STAGE, active - 1)

        # Write each DPI stage
        for i, dpi in enumerate(stages):
            if not caps.dpi_min <= dpi <= caps.dpi_max:
                raise ValueError(f"DPI {dpi} out of range {caps.dpi_min}–{caps.dpi_max}")
            raw = _dpi_to_raw(dpi, caps.dpi_step, self._DPI_MODES)
            base = ADDR_DPI_BASE + i * DPI_STAGE_SIZE
            self._mem_write({
                base: raw[0],
                base + 1: raw[1],
                base + 2: raw[2],
                base + 3: self._checksum(*raw),
            })

    def get_active_dpi_stage(self, profile: int) -> int:
        self._ensure_profile(profile)
        return self._mem.get(ADDR_ACTIVE_DPI_STAGE, 0) + 1

    def set_active_dpi_stage(self, stage: int, profile: int) -> None:
        self._ensure_profile(profile)
        max_stages = self.capabilities.max_dpi_stages
        if not 1 <= stage <= max_stages:
            raise ValueError(f"DPI stage must be 1–{max_stages}")
        self._write_value(ADDR_ACTIVE_DPI_STAGE, stage - 1)

    # ── Per-profile: LOD ─────────────────────────────────────────────────

    def get_lod(self, profile: int) -> float:
        self._ensure_profile(profile)
        code = self._mem.get(ADDR_LOD_MM, 0x01)
        for mm, val in self._LOD_CODES.items():
            if val == code:
                return mm
        return 1

    def set_lod(self, mm: float, profile: int) -> None:
        self._ensure_profile(profile)
        code = self._LOD_CODES.get(mm)
        if code is None:
            # A 0.1mm slider hands back 1.4000000000000001 for 1.4, which no
            # dict lookup will ever match.  Accept float noise, but nothing
            # wider - a value the user actually mistyped should still fail.
            code = next((v for k, v in self._LOD_CODES.items()
                         if abs(k - mm) < 1e-6), None)
        if code is None:
            raise ValueError(f"LOD must be one of {sorted(self._LOD_CODES)}")
        self._write_value(ADDR_LOD_MM, code)

    # ── Per-profile: LED ─────────────────────────────────────────────────

    def get_brightness(self, profile: int) -> int:
        self._ensure_profile(profile)
        return self._mem.get(ADDR_LED_BRIGHTNESS, 255)

    def set_brightness(self, value: int, profile: int) -> None:
        self._ensure_profile(profile)
        if not 0 <= value <= 255:
            raise ValueError("Brightness must be 0–255")
        self._write_value(ADDR_LED_BRIGHTNESS, value)

    def get_led_effect(self, profile: int) -> str:
        self._ensure_profile(profile)
        enabled = self._mem.get(ADDR_LED_ENABLED, 1)
        if not enabled:
            return 'off'
        effect = self._mem.get(ADDR_LED_EFFECT, LED_EFFECT_STEADY)
        if effect == LED_EFFECT_BREATHE:
            return 'breathe'
        return 'steady'

    def set_led_effect(self, effect: str, profile: int) -> None:
        self._ensure_profile(profile)
        if effect == 'off':
            self._write_bool(ADDR_LED_ENABLED, False)
        elif effect == 'steady':
            self._write_value(ADDR_LED_EFFECT, LED_EFFECT_STEADY)
            self._write_bool(ADDR_LED_ENABLED, True)
        elif effect == 'breathe':
            self._write_value(ADDR_LED_EFFECT, LED_EFFECT_BREATHE)
            self._write_bool(ADDR_LED_ENABLED, True)
        else:
            raise ValueError("Effect must be 'off', 'steady', or 'breathe'")

    def get_breathe_speed(self, profile: int) -> int:
        self._ensure_profile(profile)
        return self._mem.get(ADDR_LED_BREATHE_SPEED, 1)

    def set_breathe_speed(self, speed: int, profile: int) -> None:
        self._ensure_profile(profile)
        lo, hi = self.capabilities.breathe_speed_range
        if not lo <= speed <= hi:
            raise ValueError(f"Breathe speed must be {lo}–{hi}")
        self._write_value(ADDR_LED_BREATHE_SPEED, speed)

    # ── Per-profile: stage colors ────────────────────────────────────────

    def get_stage_color(self, stage: int, profile: int) -> tuple[int, int, int]:
        self._ensure_profile(profile)
        base = ADDR_LED_COLOR_BASE + (stage - 1) * LED_COLOR_SIZE
        r = self._mem.get(base, 0)
        g = self._mem.get(base + 1, 0)
        b = self._mem.get(base + 2, 0)
        return (r, g, b)

    def set_stage_color(self, stage: int, r: int, g: int, b: int,
                        profile: int) -> None:
        self._ensure_profile(profile)
        for val, name in [(r, 'R'), (g, 'G'), (b, 'B')]:
            if not 0 <= val <= 255:
                raise ValueError(f"{name} must be 0–255")
        base = ADDR_LED_COLOR_BASE + (stage - 1) * LED_COLOR_SIZE
        self._mem_write({
            base: r,
            base + 1: g,
            base + 2: b,
            base + 3: self._checksum(r + g + b),
        })

    # ── Per-profile: button bindings ─────────────────────────────────────

    def _model_mid(self):
        """The MID this mouse answered with, or None if it never has.

        Remembered for the life of the driver object rather than the open:
        a mouse cannot change which model it is, and a read that fails later
        should not undo one that worked.  Not asked again once answered.
        """
        if self._mid is None:
            try:
                _cid, self._mid = self.get_model_ids()
            except Exception:
                return None
        return self._mid

    def refine_capabilities(self) -> bool:
        """Say which of the four this is, and drop what it has not got.

        The button table here is the X2A Wireless's, four thumb buttons and
        two per flank; the other three models on these PIDs have one flank
        (KM=10 against its 14).  Once the MID says which model answered, the
        name becomes that model's and a six-button mouse loses the pair it
        does not have, so the window stops offering rows for buttons that
        are not there - get_button()/set_button() refuse them in any case,
        which is what protects the CLI and an import.
        """
        rated = self._narrow_capabilities(polling_rates=self._link_rates())
        mid = self._model_mid()
        km = _model_km(mid)
        if km is None:
            return rated                    # it would not say
        model = MODELS_BY_MID.get(mid)
        changes = {'name': model[0]} if model else {}
        if km == 10:
            caps = self.capabilities
            changes['buttons'] = {n: i for n, i in caps.buttons.items()
                                  if n not in KM_RIGHT_FLANK}
            changes['button_labels'] = {
                n: l for n, l in (caps.button_labels or {}).items()
                if n not in KM_RIGHT_FLANK}
        return self._narrow_capabilities(**changes) or rated

    def model_name(self):
        """What the MID says this mouse is, or None if it will not say."""
        model = MODELS_BY_MID.get(self._model_mid())
        return model[0] if model else None

    def _refuse_absent_button(self, btn_id: int, name: str) -> None:
        """Raise for a button the model named by the MID does not have.

        NotImplementedError rather than ValueError: for the GUI that means
        "this driver has no such field", which leaves the row alone instead
        of counting the page as half-read (see gui._read_field).  Three of
        the four models on these PIDs are six-button - see KM_RIGHT_FLANK.
        """
        if name not in KM_RIGHT_FLANK:
            return
        mid = self._model_mid()
        if _model_km(mid) != 10:
            return      # a KM=14 mouse, or one that would not say
        model = MODELS_BY_MID.get(mid)
        whose = f"a {model[0]}" if model else f"this mouse (mid 0x{mid:02x})"
        raise NotImplementedError(
            f"{whose} has no {name}: it has five remappable buttons, and "
            f"that slot holds something else")

    def get_button(self, btn_id: int, profile: int) -> tuple[int, int, int]:
        self._ensure_profile(profile)
        btn_names = {v: k for k, v in self.capabilities.buttons.items()}
        name = btn_names.get(btn_id)
        if name is None:
            raise ValueError(f"Unknown button ID 0x{btn_id:02x}")
        self._refuse_absent_button(btn_id, name)
        addr = self._BUTTON_ADDRS[name]
        raw_type = self._mem.get(addr, 0)
        raw_a1 = self._mem.get(addr + 1, 0)
        raw_a2 = self._mem.get(addr + 2, 0)
        return self._translate_button(name, raw_type, raw_a1, raw_a2)

    def _translate_button(self, name, raw_type, a1, a2):
        """Translate Nordic button encoding to Sonix-compatible values."""
        if raw_type == BUTTON_MODE_MOUSE:
            return (BTN_TYPE_MOUSE, _NORDIC_MOUSE_TO_SONIX.get(a1, a1), a2)
        if raw_type == BUTTON_MODE_DPI_CHANGE:
            return (BTN_TYPE_DPI, a1, a2)
        if raw_type == BUTTON_MODE_PROFILE_CHANGE:
            return (BTN_TYPE_PROFILE, a1, a2)
        if raw_type == BUTTON_MODE_CUSTOM:
            ptr = (a1 << 8) | a2
            expected = _shortcut_addr(name, self._BUTTON_ADDRS)
            # Prefer the pointer in the slot; fall back to canonical address.
            sc_addr = ptr if ptr >= SHORTCUT_BASE else expected
            try:
                blob = self._mem_read_range(sc_addr, SHORTCUT_SIZE)
            except Exception:
                blob = b''
            # A keyboard shortcut or a media key - the record says which.
            return _parse_shortcut_blob(blob)
        if raw_type == BUTTON_MODE_DISABLED:
            return (BTN_TYPE_DISABLED, 0x00, 0x00)
        return (raw_type, a1, a2)

    def _write_shortcut(self, name: str, blob: bytes) -> tuple[int, int, int]:
        """Put one record in the shortcut table, and say what the slot needs.

        The record is padded with ff rather than 00, which is what Fusion
        leaves behind it (#30): a snapshot diff taken either side of one of
        our own writes then shows the binding and not 24 bytes of padding.
        """
        sc_addr = _shortcut_addr(name, self._BUTTON_ADDRS)
        # Clear the whole shortcut slot then write the blob.
        self._mem_write_bytes(
            sc_addr, blob + b'\xff' * (SHORTCUT_SIZE - len(blob)))
        return (BUTTON_MODE_CUSTOM, (sc_addr >> 8) & 0xff, sc_addr & 0xff)

    def set_button(self, btn_id: int, btn_type: int, a1: int, a2: int,
                   profile: int) -> None:
        """Write a button binding.

        Callers pass Sonix-style (btn_type, a1, a2) from hid.py. Nordic
        stores different mode bytes — without this mapping, keyboard
        shortcuts (Sonix type 0x02) are written as DPI_CHANGE (Nordic 0x02)
        and show up as dpi+/dpi(…) in the UI.

        Keyboard shortcuts and media keys also need a 32-byte record at
        SHORTCUT_BASE+32*index; the button slot only holds mode 0x05 plus
        a pointer to that record.
        """
        self._ensure_profile(profile)
        btn_names = {v: k for k, v in self.capabilities.buttons.items()}
        name = btn_names.get(btn_id)
        if name is None:
            raise ValueError(f"Unknown button ID 0x{btn_id:02x}")
        self._refuse_absent_button(btn_id, name)
        addr = self._BUTTON_ADDRS[name]

        if btn_type == BTN_TYPE_MOUSE:
            raw_type = BUTTON_MODE_MOUSE
            a1 = _SONIX_MOUSE_TO_NORDIC.get(a1, a1)
            a2 = 0x00
        elif btn_type == BTN_TYPE_KEYBOARD:
            raw_type, a1, a2 = self._write_shortcut(
                name, _build_shortcut_blob(a1, a2))
        elif btn_type == BTN_TYPE_MEDIA:
            # describe_button()/parse_button_function() carry the Consumer
            # usage as (low, high); the record wants it whole.
            raw_type, a1, a2 = self._write_shortcut(
                name, _build_media_blob(a1 | (a2 << 8)))
        elif btn_type == BTN_TYPE_DPI:
            raw_type = BUTTON_MODE_DPI_CHANGE
        elif btn_type == BTN_TYPE_PROFILE:
            raw_type = BUTTON_MODE_PROFILE_CHANGE
        elif btn_type == BTN_TYPE_DISABLED:
            raw_type = BUTTON_MODE_DISABLED
            a1 = a2 = 0
        else:
            raw_type = btn_type

        self._mem_write({
            addr: raw_type,
            addr + 1: a1,
            addr + 2: a2,
            addr + 3: self._checksum(raw_type, a1, a2),
        })

    # ── Factory reset ────────────────────────────────────────────────────

    def reset_to_defaults(self, profile: int) -> None:
        self._command(CMD_RESTORE)
        self._mem_read_all()

    # ── Nordic-specific: battery / power ─────────────────────────────────

    def get_power(self) -> dict:
        """Return battery status (Nordic wireless only)."""
        resp = self._command(CMD_POWER)
        return {
            'battery_percent': resp[6],
            'power_connected': bool(resp[7]),
            'battery_mv': struct.unpack('>H', bytes(resp[8:10]))[0],
        }

    # ── Unprompted reports ───────────────────────────────────────────────

    # The config interface's own node, where this family's unprompted
    # reports arrive.  It disappears while anything claims that interface
    # over USB, this driver included, so a listener has to cope with it
    # coming and going rather than opening it once.  See
    # PulsarDevice.find_hidraw() for why the match includes the PID.
    _HIDRAW_INTERFACE = '/input1'

    def parse_hidraw_event(self, data: bytes) -> Optional[dict]:
        if (len(data) != self.capabilities.report_size or data[0] != 0x08
                or data[1] != CMD_EVENT):
            return None
        if ((0x55 - sum(data[:16])) & 0xFF) != data[16]:
            return None
        kind = data[6]
        if kind == EVENT_DPI_CHANGED:
            return {'dpi_changed': True}
        if kind == EVENT_PROFILE_CHANGED:
            return {'profile_changed': True}
        # 0x40 turns up on its own every few minutes, meaning unknown; ignored
        # rather than guessed at.
        return None

    def get_autosleep(self, profile=None) -> int:
        """Return auto-sleep timeout in seconds."""
        self._tunable_profile(profile)
        return self._mem.get(ADDR_AUTOSLEEP, 0) * 10

    # Whether 0xAD carries this setting too.  Fusion writes both, with the
    # same value, in every X2 CrazyLight capture - so that driver says True
    # - but this base class no longer assumes it of the rest.  @bluesceada's
    # Xlite V3 held 0x06 at 0xAD and 0x12 at 0xB7 while Fusion showed three
    # minutes, which is 0xB7's; and @f-o-o-g-s pointed out that the
    # CrazyLight capture is a different app (DRV 1.31 against the 1.3.3 that
    # lists these models, which does not list the CrazyLight at all) and
    # that its own en/text.xml has strings for both an "Auto Sleep" and a
    # "Dormancy time", which would be two timers (#30).  So writing 0xAD
    # here is writing over something nobody has identified.  A capture of
    # the timer being changed in Fusion would settle it.
    _AUTOSLEEP_MIRROR = False

    def set_autosleep(self, seconds: int, profile=None) -> None:
        """Set the auto-sleep timeout.  Stored in units of 10 s."""
        if seconds % 10 or not 0 <= seconds <= 2550:
            raise ValueError("Auto-sleep must be 0–2550 s in steps of 10")
        self._tunable_profile(profile)
        units = seconds // 10
        if self._AUTOSLEEP_MIRROR:
            self._write_value(ADDR_AUTOSLEEP_ALT, units)
        self._write_value(ADDR_AUTOSLEEP, units)

    # Auto Sleep, as Fusion calls it, exposed through the same power-saving
    # API the Feinmann driver uses so that the CLI and GUI pick it up.  Here
    # rather than in x2_crazylight.py, where it was: the register is the
    # family's and this family had no sleep control at all (#30).  Each
    # driver's own power_saving_range says how far its slider goes - 10 min
    # here, 30 on the CrazyLight.

    def get_power_saving_timeout(self, profile=None) -> int:
        return self.get_autosleep(profile)

    def set_power_saving_timeout(self, seconds: int, profile=None) -> None:
        lo, hi, step = self.capabilities.power_saving_range
        stored = self.get_autosleep(profile)
        # The trap the wired polling rate fell into: a stored value outside
        # the exposed range comes back clamped in the GUI, and writing that
        # clamp would silently replace it.  Leave it unless a different
        # value was actually chosen.
        if not lo <= stored <= hi and seconds == min(max(stored, lo), hi):
            return
        if not lo <= seconds <= hi or (seconds - lo) % step:
            raise ValueError(
                f"Power saving must be {lo}–{hi} s in steps of {step}")
        self.set_autosleep(seconds, profile)

    # ── Nordic-specific: turbo mode ──────────────────────────────────────

    def get_turbo_mode(self, profile=None) -> bool:
        self._tunable_profile(profile)
        return bool(self._mem.get(ADDR_TURBO_MODE, 0))

    def set_turbo_mode(self, enabled: bool, profile=None) -> None:
        self._tunable_profile(profile)
        self._write_bool(ADDR_TURBO_MODE, enabled)
