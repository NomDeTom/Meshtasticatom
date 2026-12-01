"""SF++ frames queue at BACKGROUND at the firmware (SfppExchange.cpp:85), under --mvp here."""

import unittest

from . import bench
from . import mesh as M

ARCHIVE, PEER = 4, 6


def _campaign(mvp):
    return bench._campaign(
        "enum", "SHORT_FAST", 1.0, 1, 60, extra=["--mvp"] if mvp else []
    )


def _priority(mvp, dst, kind="sr:advert"):
    c = _campaign(mvp)
    try:
        seen = []
        c.mesh.originate = lambda *args, **kwargs: seen.append(
            kwargs.get("priority")
        )
        c._sr_send(ARCHIVE, kind, {}, 10, dst=dst, check=False)
        return seen
    finally:
        c.close()


class FramePriority(unittest.TestCase):
    def test_an_mvp_broadcast_is_background(self):
        self.assertEqual(_priority(True, None), [M.PRIORITY_BACKGROUND])

    def test_an_mvp_addressed_frame_is_background(self):
        self.assertEqual(
            _priority(True, PEER, kind="sr:item_frame"),
            [M.PRIORITY_BACKGROUND],
        )

    def test_a_non_mvp_run_keeps_the_default(self):
        self.assertEqual(_priority(False, None), [None])


if __name__ == "__main__":
    unittest.main()
