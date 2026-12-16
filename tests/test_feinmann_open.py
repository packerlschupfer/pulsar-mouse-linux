"""Regression tests for opening the Feinmann 8K dongle (feinmann8k.py):
cli.main() opens the device once and the branches below it open it again, so
a second open() has to do nothing.  It claimed the interface again instead,
and every command ended in "[Errno 16] Resource busy"."""

import unittest
from unittest import mock

from pulsar_mouse.drivers import feinmann8k
from pulsar_mouse.drivers.feinmann8k import PulsarFeinmann8K


class FakeUsb:
    """Stands in for pyusb, and refuses a second claim the way libusb does."""

    def __init__(self):
        self.claims = 0
        self.held = False
        self.core = mock.Mock()
        self.core.find.side_effect = lambda **_ids: mock.Mock()
        self.util = mock.Mock()
        self.util.claim_interface.side_effect = self._claim
        self.util.release_interface.side_effect = self._release

    def _claim(self, _dev, _iface):
        if self.held:
            raise OSError(16, 'Resource busy')
        self.held = True
        self.claims += 1

    def _release(self, _dev, _iface):
        self.held = False


class FeinmannOpenTests(unittest.TestCase):
    def setUp(self):
        self.usb = FakeUsb()
        patcher = mock.patch.object(feinmann8k, 'usb', self.usb)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_opening_an_open_device_does_nothing(self):
        mouse = PulsarFeinmann8K()
        mouse.open()
        mouse.open()
        self.assertEqual(self.usb.claims, 1)

    def test_it_opens_again_after_a_close(self):
        mouse = PulsarFeinmann8K()
        mouse.open()
        mouse.close()
        self.assertFalse(self.usb.held)
        mouse.open()
        self.assertEqual(self.usb.claims, 2)


if __name__ == '__main__':
    unittest.main()
