"""The client request run: page cap, client lane and M23 session catch-up."""

import unittest

from . import bench

OBSERVER, PEER, OTHER = 4, 6, 9


def _campaign(*flags):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        1.0,
        1,
        60,
        extra=[
            "--mvp",
            "--window-hours",
            "24",
            "--client-requests-per-hour",
            "6",
            "--client-fraction",
            "1.0",
            *flags,
        ],
    )


class PageCap(unittest.TestCase):
    def test_the_archive_serves_only_its_page_cap(self):
        c = _campaign("--client-page-cap", "20")
        try:
            c.mesh.now = 1_000.0
            server = c.servers[OBSERVER]
            for i in range(25):
                obj = c.generator._make_object(
                    OBSERVER, c.mesh.new_packet_id(), 10
                )
                obj.rx_time = int(c.mesh.now) + i
                c.generator.objects[obj.message_hash] = obj
                server.held[obj.message_hash] = i + 1
            served = []
            c._send_object = lambda srv, req, h, **k: served.append(h)
            c._sr_send = lambda *a, **k: None
            c._serve_client_request(
                server,
                {
                    "src": PEER,
                    "have": [],
                    "since_ms": 0,
                    "cursor": 0,
                    "max_items": 50,
                },
            )
            self.assertEqual(len(served), 20)
        finally:
            c.close()


class ClientLane(unittest.TestCase):
    def test_the_archive_lane_still_drains_when_the_client_lane_is_full(self):
        c = _campaign("--client-lane", "10")
        try:
            c.mesh.now = 1_000.0
            server = c.servers[OBSERVER]
            for _ in range(11):
                c._queue_served_frame(
                    server,
                    PEER,
                    "sr:item_frame",
                    {"src": server.index, "dst": PEER, "client": True},
                    10,
                    PEER,
                    None,
                    lane="client",
                )
            c._queue_served_frame(
                server,
                OTHER,
                "sr:item_frame",
                {"src": server.index, "dst": OTHER, "client": False},
                10,
                OTHER,
                None,
            )
            server.pacer.interval_ms = 1.0
            sent = []
            c._emit_sr = lambda *a, **k: sent.append(a[2])
            for _ in range(20):
                c.mesh.now += 20.0
                c._drain_serve_frame(server)
                if any(p.get("client") is False for p in sent):
                    break
            archive_at = next(
                i for i, p in enumerate(sent) if p.get("client") is False
            )
            self.assertLessEqual(archive_at, 10)
        finally:
            c.close()


class M23(unittest.TestCase):
    def test_a_session_window_starts_at_the_outage(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            node = next(i for i in range(len(c.mesh.nodes)) if i not in c.servers)
            server = c.servers[OBSERVER]
            old = c.generator._make_object(OBSERVER, c.mesh.new_packet_id(), 10)
            old.rx_time = 500
            new = c.generator._make_object(OBSERVER, c.mesh.new_packet_id(), 10)
            new.rx_time = 1_500
            for obj in (old, new):
                c.generator.objects[obj.message_hash] = obj
                server.held[obj.message_hash] = 1
            c.client_requests[node] = {
                "cursor": 0,
                "last_request_ms": 1_000.0,
                "pending_ms": None,
                "outage_until": 1_000.0,
            }
            c.mesh.now = 2_000.0
            c._client_request(node)
            session = c.client_sessions[-1]
            self.assertIn(new.message_hash, session["missing"])
            self.assertNotIn(old.message_hash, session["missing"])
        finally:
            c.close()

    def test_a_session_reports_tau90_and_completeness(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            missing = {b"a" * 16, b"b" * 16}
            c.client_sessions.append(
                {
                    "client": 0,
                    "start_ms": float(c.mesh.now),
                    "missing": missing,
                    "held": {},
                }
            )
            c.mesh.now = 2_000.0
            c._note_client_held(0, b"a" * 16)
            c.mesh.now = 3_000.0
            c._note_client_held(0, b"b" * 16)
            report = c._client_m23()
            self.assertEqual(report["sessions"], 1)
            self.assertEqual(report["tau90_s"], 2.0)
            self.assertEqual(report["completeness"], 1.0)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
