"""Invisible traffic is on air and relayed but never enters the observer or type counts."""

import random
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
        opts = campaign.build_parser(length_defaults="legacy").parse_args([])
        self.assertEqual(opts.invisible_traffic_scale, 0.0)
        opts = campaign.build_parser(length_defaults="legacy").parse_args(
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


class _FakeProfile:
    congestion_model = "sf_bw"
    event_relay_hop_limit = None


class _FakeNode:
    def __init__(self, index):
        self.index = index
        self.role = "CLIENT"
        self.profile = _FakeProfile()
        self.relay_only = False
        self.originates_dm = True
        self.online = True

    def num_online(self, now):
        return 5

    def channel_utilization_percent(self, now):
        return 0.0

    def knows_key(self, peer):
        return False


class _FakeMesh:
    def __init__(self, nodes=8):
        self.nodes = [_FakeNode(i) for i in range(nodes)]
        self.conf = SimpleNamespace(current_preset={"sf": 8, "bw": 250000})
        self.now = 0.0
        self.events = []
        self.calls = []
        self._next_id = 0

    def at(self, when, callback):
        self.events.append((when, callback))

    def originate(self, node, portnum, length, **kwargs):
        self.calls.append(
            {"when": self.now, "node": node, "portnum": portnum, "length": length,
             **kwargs}
        )
        if not kwargs.get("invisible"):
            self._next_id += 1
        return SimpleNamespace(id=self._next_id)


class GeneratedStream(unittest.TestCase):
    """Generated invisible twins draw from their own stream, never the shared RNG."""

    def _run(self, scale, seed=7, duration=3_600_000.0):
        mesh = _FakeMesh(8)
        mix = campaign._add_invisible(
            (T.Class("position", T.POSITION_APP, 1.0, 20, 4, 1.0),
             T.Class("text", T.TEXT_MESSAGE_APP, 1.2, 53, 20, 0.4, archived=True)),
            scale,
        )
        rng = random.Random(seed)
        before = rng.getstate()
        generator = T.Generator(
            mesh, rng, bytes(range(16)), mix=mix, density=1.0,
            congestion_scaling=True, congestion_mode="adaptive", seed=seed,
        )
        after_init = rng.getstate()
        generator.schedule(duration)
        after_schedule = rng.getstate()
        events = sorted(mesh.events, key=lambda item: item[0])
        for when, callback in events:
            mesh.now = when
            callback()
        return mesh, events, before, after_init, after_schedule, rng.getstate()

    def test_scale_change_leaves_the_shared_rng_and_visible_traffic_untouched(self):
        base_mesh, _base_events, _before, base_init, base_schedule, base_emit = self._run(0.0)
        scaled_mesh, _events, _before, scaled_init, scaled_schedule, scaled_emit = self._run(1.5)
        self.assertEqual(scaled_init, base_init)
        self.assertEqual(scaled_schedule, base_schedule)
        self.assertEqual(scaled_emit, base_emit)
        visible = [call for call in scaled_mesh.calls if not call.get("invisible")]
        self.assertEqual(visible, base_mesh.calls)
        invisible = [call for call in scaled_mesh.calls if call.get("invisible")]
        self.assertGreater(len(invisible), 0)
        self.assertTrue(all(call["kind"].endswith("_invisible") for call in invisible))

    def test_generated_invisible_stream_is_repeatable(self):
        first_mesh, first_events, *_ = self._run(1.5)
        second_mesh, second_events, *_ = self._run(1.5)
        self.assertEqual([when for when, _ in first_events],
                         [when for when, _ in second_events])
        self.assertEqual(first_mesh.calls, second_mesh.calls)

    def test_the_generated_emitter_sample_does_not_touch_the_shared_rng(self):
        # text has node_fraction 0.4, so the invisible twin samples a real emitter subset.
        visible = T.Class("text", T.TEXT_MESSAGE_APP, 1.2, 53, 20, 0.4)
        invisible = T.Class("text_invisible", T.TEXT_MESSAGE_APP, 1.2, 53, 20, 0.4,
                            invisible=True)
        rng_a = random.Random(9)
        gen_a = T.Generator(_FakeMesh(20), rng_a, bytes(range(16)),
                            mix=(visible,), seed=9)
        rng_b = random.Random(9)
        gen_b = T.Generator(_FakeMesh(20), rng_b, bytes(range(16)),
                            mix=(visible, invisible), seed=9)
        self.assertEqual(rng_a.getstate(), rng_b.getstate())
        self.assertEqual(gen_a.emitters["text"], gen_b.emitters["text"])
        self.assertEqual(len(gen_b.emitters["text_invisible"]), 8)
        expected = set(gen_b._invisible_stream("emitters", "text_invisible").sample(
            range(20), 8))
        self.assertEqual(gen_b.emitters["text_invisible"], expected)


if __name__ == "__main__":
    unittest.main()
