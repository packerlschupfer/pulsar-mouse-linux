"""Opening an already-open device must do nothing, for every driver.

`cli.main()` opens the device once so it can refine its capabilities, then
the branches below it open again - see CLAUDE.md, "open() is a no-op on an
already-open device, which is what lets the branches below it open as they
always did".  A driver that claims its interface a second time locks itself
out: "[Errno 16] Resource busy" on every command, `--battery-json`
included, which is what an external panel polls when the GUI is not
running.

@harveywuk hit that on a Feinmann 8K dongle and fixed it in #50.  His test
pins that driver; this one pins the rule, because the guard has now been
needed three times - x2a.py and nordic.py each carry it with their own
EBUSY comment, and feinmann8k.py was simply missed when it was written.

No transport is simulated.  The handle is set first, so the device is
already open by its own reckoning, and then open() is asked to touch
nothing: any call into usb raises.  That is the whole invariant, and it
holds whether a driver opens hidraw (nordic.py) or claims an interface
over libusb (x2a.py, feinmann8k.py).
"""

import sys
import unittest
from unittest import mock

from pulsar_mouse.drivers import discover_all


def opens_in(cls):
    """The module defining this driver's open() - the one to patch."""
    owner = next(b for b in cls.__mro__ if 'open' in b.__dict__)
    return sys.modules[owner.__module__]


class OpenIsIdempotentTests(unittest.TestCase):
    def test_a_second_open_touches_no_usb(self):
        for name, cls in sorted(discover_all().items()):
            with self.subTest(driver=name):
                device = cls()
                # Already open, by whichever handle this driver checks.
                device._dev = object()
                if hasattr(device, '_fd'):
                    device._fd = 99
                usb = mock.Mock()
                usb.core.find.side_effect = AssertionError(
                    f'{name}: a second open() went looking for the device')
                usb.util.claim_interface.side_effect = AssertionError(
                    f'{name}: a second open() claimed the interface again')
                module = opens_in(cls)
                patches = ([mock.patch.object(module, 'usb', usb)]
                           if hasattr(module, 'usb') else [])
                for patch in patches:
                    patch.start()
                try:
                    device.open()
                finally:
                    for patch in patches:
                        patch.stop()

    def test_every_driver_was_actually_checked(self):
        # A discovery that silently returned nothing would make the test
        # above pass without asserting anything.
        self.assertGreaterEqual(len(discover_all()), 18)


if __name__ == '__main__':
    unittest.main()
