"""--drop-class takes one traffic class off the air and leaves the others paired."""

import random
import unittest

from . import campaign as C
from . import mesh as M
from . import traffic as T

DURATION_MS = 3_600_000.0


def _emitted(drop=()):
    """Every origination a run attempts, as (time, node, class, size), in event order."""
    mesh = M.build(
        M.make_config(), 12, 6000.0, random.Random(5), hop_limit=3, profile="2.8"
    )
    gen = T.Generator(mesh, random.Random(7), bytes(range(16)), drop_classes=drop)
    calls = []
    originate = mesh.originate

    def record(node, portnum, size, **kwargs):
        calls.append((int(mesh.now), node, kwargs.get("kind"), size))
        return originate(node, portnum, size, **kwargs)

    mesh.originate = record
    gen.schedule(DURATION_MS)
    mesh.run(DURATION_MS)
    return calls, gen


class DropClass(unittest.TestCase):
    def test_a_dropped_class_sends_nothing_and_the_others_are_identical(self):
        baseline, base_gen = _emitted()
        dropped, drop_gen = _emitted(("position",))
        self.assertTrue([c for c in baseline if c[2] == "position"])
        self.assertFalse([c for c in dropped if c[2] == "position"])
        self.assertEqual(
            [c for c in baseline if c[2] != "position"],
            [c for c in dropped if c[2] != "position"],
            "every other class keeps its schedule",
        )
        self.assertEqual(base_gen.emitters, drop_gen.emitters, "the draws stay")

    def test_each_class_can_be_removed_without_moving_the_rest(self):
        baseline, _ = _emitted()
        for name in ("position", "telemetry", "nodeinfo", "text"):
            with self.subTest(name=name):
                dropped, _ = _emitted((name,))
                self.assertFalse([c for c in dropped if c[2] == name])
                self.assertEqual(
                    [c for c in baseline if c[2] != name],
                    [c for c in dropped if c[2] != name],
                )

    def test_a_comma_list_drops_each_named_class(self):
        baseline, _ = _emitted()
        dropped, _ = _emitted(("position", "telemetry"))
        self.assertFalse([c for c in dropped if c[2] in ("position", "telemetry")])
        self.assertEqual(
            [c for c in baseline if c[2] not in ("position", "telemetry")],
            [c for c in dropped if c[2] not in ("position", "telemetry")],
        )


class Parser(unittest.TestCase):
    def test_a_comma_list_is_flattened(self):
        opts = C.build_parser(length_defaults="legacy").parse_args(["--drop-class", "position,telemetry"])
        self.assertEqual(opts.drop_class, [["position", "telemetry"]])

    def test_an_unknown_class_is_a_parser_error(self):
        with self.assertRaises(SystemExit):
            C.build_parser(length_defaults="legacy").parse_args(["--drop-class", "position,bogus"])


if __name__ == "__main__":
    unittest.main()
