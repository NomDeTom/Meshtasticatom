import unittest
from sfpp import gateway_backfill as G


class Backfill(unittest.TestCase):
    def test_counts_only_packets_also_uploaded_by_a_public_gateway(self):
        hearings = {1: {10}, 2: {10, 11}, 3: {11}}
        public = {1: {20}, 2: {20, 21}}
        out = G.backfill(hearings, public)
        self.assertEqual(out[10]["heard"], 2)
        self.assertEqual(out[10]["backfilled"], 2)
        self.assertEqual(out[11]["heard"], 2)
        self.assertEqual(out[11]["backfilled"], 1)
