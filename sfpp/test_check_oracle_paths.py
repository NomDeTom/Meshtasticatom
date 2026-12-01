import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from . import check_oracle as CO


def _tree(root, *rels):
    for rel in rels:
        d = Path(root, rel)
        d.mkdir(parents=True, exist_ok=True)
        (d / "PinSketch.cpp").write_text("// stub\n")


class FirmwareSourceDir(unittest.TestCase):
    def test_a_checkout_after_the_refactor_is_found_under_src_sfpp(self):
        with tempfile.TemporaryDirectory() as root:
            _tree(root, "src/sfpp")
            self.assertEqual(CO.firmware_source_dir(root), os.path.join(root, "src", "sfpp"))

    def test_a_checkout_before_the_refactor_is_still_found_under_modules_native(self):
        with tempfile.TemporaryDirectory() as root:
            _tree(root, "src/modules/Native")
            self.assertEqual(
                CO.firmware_source_dir(root), os.path.join(root, "src", "modules", "Native")
            )

    def test_the_new_location_wins_when_both_hold_a_copy(self):
        with tempfile.TemporaryDirectory() as root:
            _tree(root, "src/sfpp", "src/modules/Native")
            self.assertEqual(CO.firmware_source_dir(root), os.path.join(root, "src", "sfpp"))

    def test_a_tree_without_pinsketch_has_no_source(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertIsNone(CO.firmware_source_dir(root))

    def test_a_named_post_refactor_root_is_accepted_not_refused(self):
        with tempfile.TemporaryDirectory() as root:
            _tree(root, "src/sfpp")
            with mock.patch.dict(os.environ, {"MESHTASTIC_FIRMWARE_ROOT": root}):
                self.assertEqual(CO.firmware_root(), root)
            self.assertEqual(CO.source_dir(root), os.path.join(root, "src", "sfpp"))


if __name__ == "__main__":
    unittest.main()
