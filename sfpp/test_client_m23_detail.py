"""M23 presentation: sessions, pairs, censoring and tau denominators, with windowed held credit."""

import types
import unittest

from . import campaign as C
from . import campaign_runner as R


class Dummy:
    _client_m23 = C.Campaign._client_m23
    _note_client_held = C.Campaign._note_client_held

    def __init__(self, sessions=None, now=0.0):
        self.client_sessions = sessions or []
        self.mesh = types.SimpleNamespace(now=now)


class ClientM23Detail(unittest.TestCase):
    def test_reviewer_three_session_fixture_reports_censoring_and_denominators(self):
        d = Dummy([
            {"client": 0, "start_ms": 0, "missing": [1], "held": {1: 10000}},
            {"client": 1, "start_ms": 0, "missing": list(range(10)), "held": {}},
            {"client": 2, "start_ms": 0, "missing": [], "held": {}},
        ])
        r = d._client_m23()
        self.assertEqual(r["sessions"], 3)
        self.assertEqual(r["sessions_total"], 3)
        self.assertEqual(r["sessions_nonempty"], 2)
        self.assertEqual(r["missing_pairs"], 11)
        self.assertEqual(r["held_pairs"], 1)
        self.assertEqual(r["sessions_reaching_50"], 1)
        self.assertEqual(r["sessions_reaching_90"], 1)
        self.assertEqual(r["sessions_reaching_100"], 1)
        self.assertEqual(r["censored_sessions"], 1)
        self.assertEqual(r["tau90_s"], 10.0)
        self.assertEqual(r["tau90_denominator"], 1)
        self.assertEqual(r["tau_90_denominator"], 1)
        self.assertEqual(r["tau50_s"], 10.0)
        self.assertEqual(r["tau50_denominator"], 1)
        self.assertEqual(r["tau100_s"], 10.0)
        self.assertEqual(r["tau100_denominator"], 1)
        self.assertAlmostEqual(r["completeness"], 0.5)
        self.assertAlmostEqual(r["completeness_all_pairs"], 0.0909)
        self.assertEqual(r["completeness_denominator"], 2)
        self.assertIn("1/2", r["tau90_summary"])
        self.assertIn("1 censored", r["tau90_summary"])

    def test_held_credit_stops_at_the_next_session_window(self):
        h = b"h" * 16
        a = {"client": 0, "start_ms": 0.0, "missing": {h}, "held": {}}
        b = {"client": 0, "start_ms": 1000.0, "missing": {h}, "held": {}}
        d = Dummy([a, b], now=2000.0)
        d._note_client_held(0, h)
        self.assertNotIn(h, a["held"])
        self.assertIn(h, b["held"])

    def test_held_credit_respects_an_explicit_session_end(self):
        h = b"h" * 16
        s = {"client": 0, "start_ms": 0.0, "end_ms": 500.0,
             "missing": {h}, "held": {}}
        d = Dummy([s], now=1000.0)
        d._note_client_held(0, h)
        self.assertNotIn(h, s["held"])
        d.mesh.now = 250.0
        d._note_client_held(0, h)
        self.assertIn(h, s["held"])

    def test_metrics_of_exports_the_m23_detail_fields(self):
        result = {"client": {"m23": {
            "sessions": 3, "sessions_total": 3, "sessions_nonempty": 2,
            "missing_pairs": 11, "held_pairs": 1, "sessions_reaching_90": 1,
            "censored_sessions": 1, "tau90_s": 10.0, "tau90_denominator": 1,
            "tau90_summary": "10.0 s (1/2 non-empty; 1 censored)",
            "completeness": 0.5, "completeness_all_pairs": 0.0909,
        }}}
        out = R.metrics_of(result)
        self.assertEqual(out["m23_sessions"], 3)
        self.assertEqual(out["m23_missing_pairs"], 11)
        self.assertEqual(out["m23_held_pairs"], 1)
        self.assertEqual(out["m23_sessions_reaching_90"], 1)
        self.assertEqual(out["m23_censored_sessions"], 1)
        self.assertEqual(out["m23_tau90_denominator"], 1)
        self.assertEqual(out["m23_completeness_all_pairs"], 0.0909)
        self.assertEqual(out["m23_tau90_summary"],
                         "10.0 s (1/2 non-empty; 1 censored)")
