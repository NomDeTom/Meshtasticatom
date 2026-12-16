"""Invisible traffic is on air and relayed but never enters the observer or type counts."""

import unittest
from types import SimpleNamespace

from . import campaign
from . import mesh as M
from . import traffic as T


class Invisible(unittest.TestCase):
    def test_twin_is_flagged_and_scaled(self):
        base = T.Class("position", 3, 1.0, 20, 4, 1.0,
                       node_rates=((0, 0.5), (1, 0.25)),
                       role_rates=(("CLIENT", 0.5),))
        mix = campaign._add_invisible((base,), 1.6)
        self.assertEqual(len(mix), 2)
        twin = mix[1]
        self.assertTrue(twin.invisible)
        self.assertEqual(twin.name, "position_invisible")
        self.assertAlmostEqual(twin.per_hour, 1.6)
        self.assertEqual(twin.node_rates, ((0, 0.8), (1, 0.4)))
        self.assertEqual(twin.role_rates, (("CLIENT", 0.8),))

    def test_scale_zero_is_a_noop(self):
        base = T.Class("position", 3, 1.0, 20, 4, 1.0)
        self.assertEqual(campaign._add_invisible((base,), 0.0), (base,))

    def test_the_default_scale_is_off_and_accepts_a_replay_clone_scale(self):
        opts = campaign.build_parser().parse_args([])
        self.assertEqual(opts.invisible_traffic_scale, 0.0)
        opts = campaign.build_parser().parse_args(
            ["--invisible-traffic-scale", "1.5"]
        )
        self.assertEqual(opts.invisible_traffic_scale, 1.5)

    def _dummy(self):
        return SimpleNamespace(
            warmup_ms=0.0,
            generator=SimpleNamespace(warmup_ids=set()),
            _target_observers={1}, _holdout_observers=set(),
            uptime_mask=None, uptime_window=None,
            observer_by_class={}, heard_by_class={},
            bin_ms=0.0, received_bins={}, hop_stats={},
            mesh=SimpleNamespace(now=0.0, hop_limit_for=lambda index: 3),
            _archive_indexes=lambda: set(),
        )

    def test_invisible_reception_is_not_censused(self):
        dummy = self._dummy()
        packet = M.Packet(1, 0, M.BROADCAST, 40)
        packet.kind = "position"
        packet.invisible = True
        campaign.Campaign._note_class_reception(dummy, SimpleNamespace(index=1), packet)
        self.assertEqual(dummy.observer_by_class, {})


if __name__ == "__main__":
    unittest.main()
