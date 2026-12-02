"""The quarantine settle builds one local summary per peer and window, not per due row."""

import unittest
from types import SimpleNamespace

from . import campaign as C


class FakeSketch:
    def sketch(self):
        return self

    def decode(self):
        return [1]


class FakeLocal:
    count = 10
    checksum = 5

    def copy(self):
        return FakeLocal()

    def add(self, sid, checksum):
        pass

    def difference(self, peer):
        return [1]


class FakeLedger:
    def __init__(self):
        self.rows = [
            {"root": b"r", "sid": 1, "age_s": 0},
            {"root": b"r", "sid": 2, "age_s": 0},
        ]

    def collect_quarantined(self, now):
        return list(self.rows)

    def sources_for(self, root, sid):
        return [7]

    def quarantined(self, root, sid):
        return True


class SettleCache(unittest.TestCase):
    def test_two_due_rows_from_one_peer_build_one_summary(self):
        c = C.Campaign.__new__(C.Campaign)
        c.mesh = SimpleNamespace(now=1_000_000.0)
        c.mvp = True
        c.root_hash = b"root"
        c.window_ms = 24 * 3600_000.0
        c.window_margin_ms = 300_000.0
        c.peer_advert = {
            (4, 7): {
                "sketch": FakeSketch(),
                "capacity": 48,
                "count": 11,
                "checksum": 5,
                "window_ms": int(c.window_ms),
            }
        }
        c.hole_ledgers = {4: FakeLedger()}
        c._quantum_window_bounds = lambda *args: (0.0, c.mesh.now)
        calls = []

        def summary(*args, **kwargs):
            calls.append(args)
            return FakeLocal()

        c._range_summary = summary
        server = SimpleNamespace(index=4, settled_quarantined=[], held={})
        C.Campaign._settle_quarantined(c, server)
        self.assertEqual(len(calls), 1)
        self.assertEqual([row["sid"] for row in server.settled_quarantined], [1])

    def test_the_window_cache_survives_the_next_tick(self):
        c = C.Campaign.__new__(C.Campaign)
        c.mesh = SimpleNamespace(now=1_000_000.0)
        c.mvp = True
        c.root_hash = b"root"
        c.window_ms = 24 * 3600_000.0
        c.window_margin_ms = 300_000.0
        c.peer_advert = {
            (4, 7): {
                "sketch": FakeSketch(),
                "capacity": 48,
                "count": 10,
                "checksum": 5,
                "window_ms": int(c.window_ms),
            }
        }
        c.hole_ledgers = {4: FakeLedger()}
        c._quantum_window_bounds = lambda *args: (0.0, 600_000.0)
        calls = []

        def summary(*args, **kwargs):
            calls.append(args)
            return FakeLocal()

        c._range_summary = summary
        server = SimpleNamespace(index=4, settled_quarantined=[], held={})
        C.Campaign._settle_quarantined(c, server)
        c.mesh.now += 10_000.0
        C.Campaign._settle_quarantined(c, server)
        self.assertEqual(len(calls), 1)

    def test_two_peers_with_the_same_window_share_one_summary(self):
        c = C.Campaign.__new__(C.Campaign)
        c.mesh = SimpleNamespace(now=1_000_000.0)
        c.mvp = True
        c.root_hash = b"root"
        c.window_ms = 24 * 3600_000.0
        c.window_margin_ms = 300_000.0
        c.peer_advert = {
            (4, 7): {
                "sketch": FakeSketch(),
                "capacity": 48,
                "count": 10,
                "checksum": 5,
                "window_ms": int(c.window_ms),
            },
            (4, 8): {
                "sketch": FakeSketch(),
                "capacity": 48,
                "count": 10,
                "checksum": 5,
                "window_ms": int(c.window_ms),
            },
        }
        c.hole_ledgers = {4: FakeLedger()}
        c.hole_ledgers[4].sources_for = lambda root, sid: [7, 8]
        c._quantum_window_bounds = lambda *args: (0.0, 600_000.0)
        calls = []

        def summary(*args, **kwargs):
            calls.append(args)
            return FakeLocal()

        c._range_summary = summary
        server = SimpleNamespace(index=4, settled_quarantined=[], held={})
        C.Campaign._settle_quarantined(c, server)
        self.assertEqual(len(calls), 1)

    def test_a_new_row_updates_the_cache_without_a_rebuild(self):
        c = C.Campaign.__new__(C.Campaign)
        c.generator = SimpleNamespace(objects={})
        c.mesh = SimpleNamespace(now=1_000_000.0)
        c.mvp = True
        c.root_hash = b"root"
        c.window_ms = 24 * 3600_000.0
        c.window_margin_ms = 300_000.0
        c.peer_advert = {
            (4, 7): {
                "sketch": FakeSketch(),
                "capacity": 48,
                "count": 10,
                "checksum": 5,
                "window_ms": int(c.window_ms),
            }
        }
        c.hole_ledgers = {4: FakeLedger()}
        c._quantum_window_bounds = lambda *args: (0.0, 600_000.0)
        calls = []

        def summary(*args, **kwargs):
            calls.append(args)
            return FakeLocal()

        c._range_summary = summary
        server = SimpleNamespace(
            index=4, settled_quarantined=[], held={}, row_reference={}
        )
        C.Campaign._settle_quarantined(c, server)
        server.held[b"new"] = 1
        C.Campaign._settle_quarantined(c, server)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
