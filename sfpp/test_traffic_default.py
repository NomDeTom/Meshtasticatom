"""The neutral default: the checked-in capture profile, not the old broadcast-only mix."""
import unittest
from pathlib import Path

from sfpp import campaign as C
from sfpp import traffic


class NeutralDefault(unittest.TestCase):
    def test_parser_defaults_are_the_measured_profile(self):
        opts = C.build_parser(length_defaults="legacy").parse_args([])
        self.assertEqual(opts.traffic_profile, "default")
        self.assertFalse(opts.traffic_profile_named)
        self.assertTrue(opts.no_congestion_scaling)
        self.assertEqual(opts.hop_assign, "observed")
        self.assertEqual(opts.dm_per_hour, 0.0)
        self.assertIsNone(opts.text_per_hour)
        # The CLI keeps `default`; Campaign resolves it to `neutral` at fit time when it does
        # not fit the world.
        self.assertEqual(C.resolve_defaults(C.build_parser(length_defaults="legacy").parse_args([])).traffic_profile,
                         "default")
        self.assertEqual(
            C.resolve_defaults(
                C.build_parser(length_defaults="legacy").parse_args(["--topology", "uniform"])
            ).traffic_profile,
            "default",
        )

    def test_the_default_mix_is_the_checked_in_profile(self):
        doc = traffic.profile_document("westcoast-capture")
        mix = {c.name: c for c in traffic.mix_for_profile("default")}
        self.assertEqual(set(mix), {row["name"] for row in doc["classes"]})
        for row in doc["classes"]:
            cls = mix[row["name"]]
            self.assertAlmostEqual(cls.per_hour, row["per_hour"], places=6)
            self.assertEqual(cls.portnum, row["portnum"])
            self.assertEqual(cls.directed, bool(row.get("directed", False)))
            self.assertEqual(cls.nolora, bool(row.get("nolora", False)))
            self.assertEqual(cls.archived, bool(row.get("archived", False)))
            for role, rate in row["role_rates"].items():
                self.assertAlmostEqual(dict(cls.role_rates)[role], rate, places=6)

    def test_the_default_has_directed_and_nolora_traffic(self):
        mix = traffic.mix_for_profile("default")
        total = sum(c.per_hour for c in mix) or 1.0
        directed = sum(c.per_hour for c in mix if c.directed) / total
        nolora = sum(c.per_hour for c in mix if c.nolora) / total
        self.assertGreater(directed, 0.04)
        self.assertLess(directed, 0.12)
        self.assertGreater(nolora, 0.02)
        self.assertLess(nolora, 0.07)

    def test_broadcast_only_has_no_directed_or_nolora(self):
        mix = traffic.mix_for_profile("broadcast-only")
        self.assertFalse([c for c in mix if (c.directed or c.nolora) and c.per_hour])
        self.assertEqual({c.name for c in mix}, {"position", "telemetry", "nodeinfo", "text", "dm"})

    def test_text_rate_override_wins_over_the_role_table(self):
        opts = C.build_parser(length_defaults="legacy").parse_args(["--text-per-hour", "0.16"])
        mix = [C._traffic_class(opts, c) for c in traffic.mix_for_profile("default")]
        text = next(c for c in mix if c.name == "text")
        self.assertAlmostEqual(text.per_hour, 0.16)
        self.assertEqual(text.role_rates, ())

    def test_a_measured_directed_class_can_be_dropped(self):
        opts = C.build_parser(length_defaults="legacy").parse_args(
            ["--drop-class", "nodeinfo_directed,traceroute,neighbourinfo_nolora"])
        self.assertEqual(opts.drop_class,
                         [["nodeinfo_directed", "traceroute", "neighbourinfo_nolora"]])

    def test_position_nodeinfo_and_telemetry_use_per_node_rates(self):
        mix = {c.name: c for c in traffic.mix_for_profile("default")}
        for name in ("position", "nodeinfo", "telemetry"):
            cls = mix[name]
            self.assertTrue(cls.node_rates, name)
            self.assertAlmostEqual(
                sum(r for _n, r in cls.node_rates) / 314, cls.per_hour, places=4)
            # A node that never sends the class has no rate and contributes nothing.
            self.assertFalse(any(n < 0 for n, _r in cls.node_rates))

    def test_neighbourinfo_is_no_lora_or_zero_hop(self):
        mix = {c.name: c for c in traffic.mix_for_profile("default")}
        self.assertTrue(mix["neighbourinfo"].hop_limit_zero)
        self.assertTrue(mix["neighbourinfo"].nolora)
        self.assertTrue(mix["neighbourinfo_nolora"].nolora)

    def test_the_default_profile_carries_the_per_router_external_busy(self):
        busy = traffic.profile_external_busy("default")
        self.assertEqual(len(busy), 6)
        self.assertTrue(all(v >= 0 for v in busy.values()))
        self.assertTrue(traffic.profile_document("default").get("background_collision"))

    def test_filtered_no_bit_profiles_are_selectable(self):
        from sfpp import traffic
        for name in ("westcoast-capture-noexternal-nobit-filtered",
                     "westcoast-capture-outside-nobit-filtered",
                     "westcoast-capture-line8-a075-nobit-filtered"):
            self.assertIn(name, traffic.PROFILES)
            self.assertTrue(traffic.mix_for_profile(name))

    def test_default_profile_follows_the_world_it_fits(self):
        root = Path(__file__).resolve().parents[1]
        v43 = root / "sfpp" / "worlds" / "290_westcoast-v4-3-relays" / "topology.json"
        self.assertEqual(traffic.default_profile_for_world(str(v43)), "neutral")
        reference = root / "sfpp" / "worlds" / "reference" / "ne-reference-topology.json"
        self.assertEqual(traffic.default_profile_for_world(str(reference)), "neutral")
        # The parsed option is still `default`; only the fit changes it.
        opts = C.resolve_defaults(
            C.build_parser(length_defaults="legacy").parse_args(["--topology-file", str(reference)])
        )
        self.assertEqual(opts.traffic_profile, "default")

    def test_a_named_default_profile_is_not_overridden(self):
        opts = C.resolve_defaults(
            C.build_parser(length_defaults="legacy").parse_args(
                ["--topology", "uniform", "--traffic-profile", "default"]
            )
        )
        self.assertEqual(opts.traffic_profile, "default")
        self.assertTrue(opts.traffic_profile_named)

    def test_a_named_default_is_refused_on_a_generated_world(self):
        opts = C.build_parser(length_defaults="legacy").parse_args(
            ["--nodes", "6", "--hours", "0.01", "--no-charts", "--protocol", "none",
             "--traffic-profile", "default"]
        )
        with self.assertRaisesRegex(ValueError, "keyed to world.*neutral"):
            C.Campaign(opts, 1)

    def test_a_direct_generated_campaign_resolves_neutral(self):
        opts = C.build_parser(length_defaults="legacy").parse_args(
            ["--nodes", "6", "--hours", "0.01", "--no-charts", "--protocol", "none"]
        )
        campaign = C.Campaign(opts, 1)
        try:
            self.assertEqual(opts.traffic_profile, "neutral")
        finally:
            campaign.close()

    def test_the_neutral_profile_has_no_per_node_keys(self):
        doc = traffic.profile_document("neutral")
        self.assertIsNone(doc["world"])
        self.assertFalse(any(c.get("node_rates") for c in doc["classes"]))
        self.assertEqual(doc["external_busy"], {})

    def test_the_profile_hop_start_share_is_the_measured_one(self):
        doc = traffic.profile_document("westcoast-capture")
        share = {int(k): v for k, v in doc["hop_start_share"].items()}
        self.assertAlmostEqual(sum(share.values()), 1.0, places=3)
        self.assertGreater(share[7], 0.35)
        self.assertLess(share[7], 0.50)
        self.assertGreater(share[3], 0.12)
        self.assertLess(share[3], 0.25)


if __name__ == "__main__":
    unittest.main()
