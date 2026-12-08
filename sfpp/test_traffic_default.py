"""The neutral default: the checked-in capture profile, not the old broadcast-only mix."""
import unittest

from sfpp import campaign as C
from sfpp import traffic


class NeutralDefault(unittest.TestCase):
    def test_parser_defaults_are_the_measured_profile(self):
        opts = C.build_parser().parse_args([])
        self.assertEqual(opts.traffic_profile, "default")
        self.assertTrue(opts.no_congestion_scaling)
        self.assertEqual(opts.hop_assign, "observed")
        self.assertEqual(opts.dm_per_hour, 0.0)
        self.assertIsNone(opts.text_per_hour)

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
        self.assertGreater(directed, 0.05)
        self.assertLess(directed, 0.12)
        self.assertGreater(nolora, 0.02)
        self.assertLess(nolora, 0.07)

    def test_broadcast_only_has_no_directed_or_nolora(self):
        mix = traffic.mix_for_profile("broadcast-only")
        self.assertFalse([c for c in mix if (c.directed or c.nolora) and c.per_hour])
        self.assertEqual({c.name for c in mix}, {"position", "telemetry", "nodeinfo", "text", "dm"})

    def test_text_rate_override_wins_over_the_role_table(self):
        opts = C.build_parser().parse_args(["--text-per-hour", "0.16"])
        mix = [C._traffic_class(opts, c) for c in traffic.mix_for_profile("default")]
        text = next(c for c in mix if c.name == "text")
        self.assertAlmostEqual(text.per_hour, 0.16)
        self.assertEqual(text.role_rates, ())

    def test_a_measured_directed_class_can_be_dropped(self):
        opts = C.build_parser().parse_args(
            ["--drop-class", "nodeinfo_directed,traceroute,neighbourinfo_nolora"])
        self.assertEqual(opts.drop_class,
                         [["nodeinfo_directed", "traceroute", "neighbourinfo_nolora"]])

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
