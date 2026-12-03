import unittest

from .campaign import Campaign


class AdminPending(unittest.TestCase):
    def test_a_session_still_in_flight_at_the_run_end_is_unfinished(self):
        # _schedule_admin_sessions starts a session up to duration_ms, so one beginning in the
        # last attempts x leg-timeout cannot finish. That is censored, not a lost reply: it must
        # not enter failed/failed_because, and success_rate must exclude it.
        class Fake:
            pass

        fake = Fake()
        fake.admin_sessions = {1: 1, 3: 3}
        fake.admin_completed = {1: 1, 3: 2}
        fake.admin_attempts = {1: 1, 3: 4}
        fake.admin_failure = {1: {}, 3: {}}
        fake.admin_delivered = {1: 1, 3: 2}
        fake.admin_on_attempt = {1: {1: 1}, 3: {1: 2}}
        report = Campaign._admin_report(fake)
        self.assertEqual(report["3"]["sessions"], 3)
        self.assertEqual(report["3"]["session_completed"], 2)
        self.assertEqual(report["3"]["failed"], 0)
        self.assertEqual(report["3"]["failed_because"], {})
        self.assertEqual(report["3"]["unfinished"], 1)
        self.assertEqual(report["3"]["success_rate"], 1.0, "2 of the 2 scored sessions")
        self.assertEqual(
            report["3"]["session_completed"]
            + report["3"]["failed"]
            + report["3"]["unfinished"],
            report["3"]["sessions"],
        )
        self.assertEqual(report["1"]["unfinished"], 0)
        self.assertEqual(report["1"]["success_rate"], 1.0)


if __name__ == "__main__":
    unittest.main()
