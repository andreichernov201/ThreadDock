"""Pure check of the CI fixture's pre-write eligibility, not permission to restore or activate anything."""

import unittest
from unittest.mock import patch

from prototypes.crypto_lab import rollback_rehearsal as drill


class RollbackRehearsalTests(unittest.TestCase):
    def setUp(self):
        self.pins = drill.Pins("a" * 64, "b" * 64)

    def test_only_both_unchanged_trees_before_writer_admission(self):
        self.assertEqual(self.pins.rollback_target(self.pins, "closed"), self.pins.previous)
        for previous, selected in (("d", "b"), ("a", "c"), ("b", "a")):
            other = drill.Pins(previous * 64, selected * 64)
            self.assertIsNone(self.pins.rollback_target(other, "closed"))
        for state in ("issued", "", None, 0, "unknown"):
            self.assertIsNone(self.pins.rollback_target(self.pins, state))
        for bad in ("", "b" * 63, "G" * 64, "a" * 64):
            with self.assertRaises(ValueError):
                drill.Pins(self.pins.previous, bad)

    def test_invalid_or_missing_observations_are_not_successful_refusals(self):
        for phase, writer, current in (
            ("before", "closed", "c" * 64),
            ("fenced", "issued", "c" * 64),
            ("after", "issued", self.pins.selected),
            ("after", "closed", "d" * 64),
        ):
            with self.subTest(phase=phase, writer=writer):
                with patch.object(drill, "observe", side_effect=[self.pins.previous, current]):
                    with self.assertRaises(ValueError):
                        drill.rehearse(phase, writer, self.pins)
        with patch.object(drill, "observe", side_effect=OSError("unavailable")):
            with self.assertRaises(OSError):
                drill.rehearse("after", "issued", self.pins)
