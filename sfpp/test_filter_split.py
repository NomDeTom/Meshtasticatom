import unittest
from sfpp import filter_split as F


class Split(unittest.TestCase):
    def test_role_and_firmware_counts(self):
        senders = [1, 2, 3]
        roles = {1: "CLIENT", 2: "ROUTER", 3: "CLIENT"}
        firmware = {1: "2.6", 2: "2.5"}
        out = F.split_by_role_firmware(senders, roles, firmware)
        self.assertEqual(out[("CLIENT", "2.6")], 1)
        self.assertEqual(out[("ROUTER", "2.5")], 1)
        self.assertEqual(out[("CLIENT", "unknown")], 1)
