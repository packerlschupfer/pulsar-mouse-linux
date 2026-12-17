"""The 4K receiver (3554:f509) carries 2000 and 4000 Hz; other links don't."""

import unittest

from pulsar_mouse.drivers.nordic import ADDR_POLLING_RATE, PulsarNordic

BASE = [125, 250, 500, 1000]


def mouse(pid, stored=0x01):
    m = PulsarNordic()
    m._pid = pid
    m._mem = {ADDR_POLLING_RATE: stored}
    m._mid = 13
    m._tunable_profile = lambda profile: None
    m.written = []
    m._write_value = lambda addr, value: m.written.append((addr, value))
    return m


class FourKReceiverTests(unittest.TestCase):
    def test_the_4k_receiver_offers_and_writes_2k_and_4k(self):
        m = mouse(0xF509)
        self.assertTrue(m.refine_capabilities())
        self.assertEqual(m.capabilities.polling_rates, BASE + [2000, 4000])
        self.assertFalse(m.refine_capabilities())
        m.set_polling_rate(2000)
        m.set_polling_rate(4000)
        self.assertEqual(m.written, [(0, 0x10), (0, 0x20)])

    def test_other_links_stop_at_1k(self):
        for pid in (0xF507, 0xF508, None):
            m = mouse(pid)
            m.refine_capabilities()
            self.assertEqual(m.capabilities.polling_rates, BASE)
            with self.assertRaises(ValueError):
                m.set_polling_rate(2000)

    def test_a_stored_4k_rate_survives_the_cable(self):
        m = mouse(0xF507, stored=0x20)
        self.assertEqual(m.get_polling_rate(), 1000)
        m.set_polling_rate(1000)
        self.assertEqual(m.written, [])
        m.set_polling_rate(500)
        self.assertEqual(m.written, [(0, 0x02)])

    def test_the_rates_follow_the_link_on_reopen(self):
        m = mouse(0xF509)
        m.refine_capabilities()
        m._pid = 0xF507
        self.assertTrue(m.refine_capabilities())
        self.assertEqual(m.capabilities.polling_rates, BASE)


if __name__ == '__main__':
    unittest.main()
