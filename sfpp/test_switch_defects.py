"""The DCR and channel-util switches reach originate with a node object, not its index."""

import unittest

from .campaign import Campaign, build_parser


def _campaign(*extra):
    opts = build_parser(length_defaults="legacy").parse_args(
        [
            "--nodes", "8", "--area", "1000", "--servers", "1",
            "--protocol", "enum", "--hours", "0.05", "--no-charts",
            "--traffic-profile", "neutral", *extra,
        ]
    )
    return Campaign(opts, 5)


class Defects(unittest.TestCase):
    def test_dcr_originate_uses_the_node_object(self):
        c = _campaign("--dcr")
        try:
            c.mesh.originate(0, 4, 40, kind="nodeinfo")
        finally:
            c.close()

    def test_channel_util_gate_originates_a_periodic_packet(self):
        c = _campaign("--channel-util-tx-limit-percent", "20")
        try:
            c.mesh.originate(0, 4, 40, kind="nodeinfo")
        finally:
            c.close()
