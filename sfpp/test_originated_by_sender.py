import types
import unittest

from sfpp import traffic as T


class OriginatedBySender(unittest.TestCase):
    def test_counts_are_kept_per_sender(self):
        g = T.Generator.__new__(T.Generator)
        g.originated = {}
        g.originated_by_role = {}
        g.originated_by_sender = {}
        g.warmup_until_ms = 0
        g.bin_ms = 0
        g.mesh = types.SimpleNamespace(now=0, nodes=[types.SimpleNamespace(role='CLIENT')])
        g._note_origination = lambda name: None
        T.Generator._count(g, 'position', 0)
        self.assertEqual(g.originated_by_sender['position'][0], 1)


if __name__ == '__main__':
    unittest.main()
