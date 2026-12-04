"""RED first: the six directed classes, the named profiles and the packet-share check."""
import unittest

from sfpp import traffic


class DirectedProfiles(unittest.TestCase):
    def test_default_profile_is_directed_off(self):
        mix = traffic.mix_for_profile("default")
        self.assertEqual([c.name for c in mix if c.directed and c.per_hour], [])

    def test_westcoast_profile_has_the_six_classes(self):
        mix = traffic.mix_for_profile("westcoast")
        got = {c.name for c in mix if c.directed and (c.per_hour or c.reply_to)}
        self.assertEqual(got, {"nodeinfo_reply", "neighbourinfo", "pki_dm",
                               "traceroute", "routing_ack", "position_request"})

    def test_eastcoast_profile_directed_share_is_21_5_percent(self):
        shares = traffic.packet_shares(traffic.observed_mix("eastcoast"))
        self.assertAlmostEqual(sum(v for k, v in shares.items() if k in traffic.DIRECTED), 0.215, places=2)

    def test_westcoast_directed_share_is_12_2_percent(self):
        shares = traffic.packet_shares(traffic.observed_mix("westcoast"))
        self.assertAlmostEqual(sum(v for k, v in shares.items() if k in traffic.DIRECTED), 0.122, places=2)

    def test_replies_are_caused_by_the_request_not_a_timer(self):
        mix = {c.name: c for c in traffic.mix_for_profile("westcoast")}
        self.assertTrue(mix["nodeinfo_reply"].reply_to)
        self.assertTrue(mix["position_request"].reply_to)
        # per_hour records the captured count for the share check; the trigger is the reply_to.
        self.assertNotEqual(mix["nodeinfo_reply"].reply_to, "timer")


if __name__ == "__main__":
    unittest.main()
