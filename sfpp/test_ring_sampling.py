"""The 10 s and one-hour rings are sampled mid-bucket, as firmware telemetry sees them in expectation.

Firmware channelUtilizationPercent() sums six 10 s buckets including the partly filled current one.
A telemetry report arrives at an arbitrary phase in its current bucket: it sees the current partial
bucket plus five previous full buckets, so a steady busy fraction reads 11/12 of the true 60 s mean
on average. The sim used to sample at exact 10 s ticks, just after rolling to an empty bucket, and
read 5/6. Mid-bucket sampling also gives utilizationTXPercent() its firmware average phase: the 60
minute buckets carry the current partial minute plus 59 full minutes, averaging 119/120 of the hour.
"""

import random
import unittest

from . import campaign as C
from . import mesh as M


def _mesh():
    conf = M.make_config(preset="MEDIUM_FAST", region="US")
    return M.build(
        conf,
        2,
        2000.0,
        random.Random(1),
        min_dist=10.0,
        fixed_links={(0, 1): 20.0, (1, 0): 20.0},
    )


def _sampler(mesh, duration_ms):
    shell = object.__new__(C.Campaign)
    shell.mesh = mesh
    shell.duration_ms = duration_ms
    C.Campaign._start_util_sampling(shell, 10000.0)
    return shell


class MidBucketSampling(unittest.TestCase):
    def test_a_steady_busy_fraction_records_eleven_twelfths(self):
        duration = 120_000
        mesh = _mesh()
        receiver = mesh.nodes[1]
        # A 10 % duty cycle of 100 ms busy stretches with quiet gaps between them. Put the starts
        # mid-second so they do not coincide with the mid-bucket sampling ticks at t = 5 s + 10 s k.
        for start in range(500, duration, 1000):
            end = start + 100
            mesh.at(start, lambda s=start, e=end: receiver.sense_busy(s, e, kind="rx_first"))
        shell = _sampler(mesh, duration)
        mesh.run(duration)
        samples = shell._util_samples[1]
        self.assertEqual(len(samples), 12)
        # From t = 65 s onward the 60 s ring is fully warmed and sampled mid-bucket.
        steady = samples[6:]
        self.assertAlmostEqual(sum(steady) / len(steady), 10.0 * 11.0 / 12.0, places=2)
        breakdown = shell._util_breakdown_samples[1][6:]
        rx_first = [row["rx_first"] for row in breakdown]
        self.assertAlmostEqual(sum(rx_first) / len(rx_first), 10.0 * 11.0 / 12.0, places=2)
        self.assertAlmostEqual(
            sum(row["rx_first"] for row in breakdown) / len(breakdown),
            sum(steady) / len(steady),
            places=2,
        )

    def test_a_steady_hourly_tx_fraction_records_119_over_120(self):
        duration = 3_720_000   # 62 min, so the 60 minute ring is steady near the end
        mesh = _mesh()
        sender = mesh.nodes[0]
        # 10 ms of own TX every 1000 ms is a steady 1 % of the hour; put the events mid-second so a
        # tick mid-bucket sees exactly the elapsed share of the current minute.
        for start in range(500, duration, 1000):
            mesh.at(
                start,
                lambda s=start: sender.log_tx_airtime(s, 10.0, write_category=False),
            )
        shell = _sampler(mesh, duration)
        mesh.run(duration)
        samples = shell._tx_util_samples[0]
        steady = samples[-6:]
        self.assertAlmostEqual(sum(steady) / len(steady), 1.0 * 119.0 / 120.0, places=4)


if __name__ == "__main__":
    unittest.main()
