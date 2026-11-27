"""The all-pairs uk-mesh-region radio fit: its gradient, a planted network it must recover, and the topology rules.

Needs scipy and jax (sfpp/requirements.txt, optional); the suite skips without them.
"""

import json
import math
import tempfile
import unittest
from pathlib import Path

try:
    import numpy as np
    import scipy  # noqa: F401
    import jax  # noqa: F401
    HAVE_FIT = True
except ImportError:  # pragma: no cover - the optional fit dependencies are absent
    HAVE_FIT = False


def _planted(seed, nodes=40, level=-15.0, sigma=4.0, kappa=0.8, slope=-10.0, tau=4.0):
    """A small network on synthetic ground: positions, terrain tables and labels from known values."""
    from . import pairfit as P
    from . import pairfit3 as F

    rng = np.random.default_rng(seed)
    xy = rng.uniform(0, 40000, (nodes, 2))
    pairs = [(i, j) for i in range(nodes) for j in range(i + 1, nodes)]
    a = np.array([p[0] for p in pairs]); b = np.array([p[1] for p in pairs])
    dist = np.hypot(*(xy[a] - xy[b]).T)
    lh = np.log(P.HEIGHTS_M)
    obst = rng.exponential(12, len(pairs)) * (dist / 20000) ** 0.7
    terrain = np.clip(obst[:, None, None] - 5 * (lh[None, :, None] + lh[None, None, :] - 2 * math.log(10)), 0, 35)
    d = {"a": a, "b": b, "dist": dist, "fspl": 20 * np.log10(dist) + 20 * math.log10(P.T.FREQ_HZ) - 147.55,
         "terrain": terrain, "noise": np.full(len(pairs), -109.0), "nodes": nodes,
         "node_ground_m": np.zeros(nodes), "archive": np.zeros(nodes, bool),
         "label": np.zeros(len(pairs), int), "snr": np.full(len(pairs), np.nan)}
    d["lg"] = np.log10(dist / 10000.0)
    g = np.array([level, math.log(sigma), -2.5, 0.0, kappa, math.log(tau), math.log(1e4), slope])
    u = rng.normal(0, tau, nodes)
    h = np.full(nodes, F.DEFAULT_H)
    gen = F.Fitter(d, -10.0)
    snr = np.asarray(gen.mu(g, u, h)) + rng.normal(0, sigma, len(pairs))
    proven = (snr > -10.0) & (rng.random(len(pairs)) > 1 / (1 + math.exp(2.5)))
    lab = np.where(proven, 1, 0)
    observed = proven & ((a < 6) | (b < 6))
    lab[observed] = 2
    d["label"] = lab
    d["snr"] = np.where(lab == 2, np.minimum(snr, 13.0), np.nan)
    return d, g


@unittest.skipUnless(HAVE_FIT, "scipy and jax are optional; see sfpp/requirements.txt")
class Gradient(unittest.TestCase):
    def test_hand_gradient_matches_finite_differences(self):
        """pairfit's hand-written gradient, which every pairfit result rests on."""
        from scipy.optimize import approx_fprime

        from . import pairfit as P

        rng = np.random.default_rng(1)
        n = 10
        pairs = [(i, j) for i in range(n) for j in range(i + 1, n)]
        a = np.array([p[0] for p in pairs]); b = np.array([p[1] for p in pairs])
        dist = rng.uniform(500, 40000, len(pairs))
        lab = rng.choice([0, 1, 2], len(pairs), p=[0.6, 0.25, 0.15])
        d = {"a": a, "b": b, "dist": dist, "fspl": 20 * np.log10(dist) + 20 * math.log10(P.T.FREQ_HZ) - 147.55,
             "terrain": rng.uniform(0, 20, (len(pairs), 8, 8)), "label": lab,
             "snr": np.where(lab == 2, rng.uniform(-12, 14, len(pairs)), np.nan),
             "noise": np.full(len(pairs), -109.0), "archive": np.zeros(n, bool), "nodes": n}
        m = P.Model(d, np.ones(len(pairs), bool), True, True, eps_by_distance=True)
        p = np.concatenate([[28, 1.5, math.log(5), -10.5, -1.0, 0.8, -1.3], rng.normal(0, 3, n)])
        numeric = approx_fprime(p, lambda x: m.nll(x)[0], 1e-6)
        self.assertLess(np.max(np.abs(numeric - m.nll(p)[1])), 1e-3)


@unittest.skipUnless(HAVE_FIT, "scipy and jax are optional; see sfpp/requirements.txt")
class PlantedRecovery(unittest.TestCase):
    def test_laplace_fit_recovers_the_planted_globals(self):
        """Joint fitting of per-node terms once read the terrain scale 30-50% low; this would catch it."""
        from . import pairfit3 as F

        d, g = _planted(seed=3)
        f = F.Fitter(d, -10.0)
        gf, _, _ = f.fit(search_heights=False)
        self.assertAlmostEqual(gf[7], g[7], delta=3.0, msg="slope")
        self.assertAlmostEqual(math.exp(gf[1]), math.exp(g[1]), delta=1.2, msg="sigma")
        self.assertAlmostEqual(gf[4], g[4], delta=0.3, msg="kappa")
        self.assertAlmostEqual(gf[0], g[0], delta=3.0, msg="level")


@unittest.skipUnless(HAVE_FIT, "scipy and jax are optional; see sfpp/requirements.txt")
class TopologyRules(unittest.TestCase):
    def test_truncated_mean_is_above_the_floor(self):
        """A recorded hop is written at its expected SNR given that it decodes, so it always decodes."""
        from . import pairfit3 as F

        for mu in (-30.0, -10.0, 5.0):
            up = mu + 6.0 * float(F._lam((mu + 10.0) / 6.0))
            self.assertGreater(up, -10.0)
            self.assertGreaterEqual(up, mu)

    def test_writer_refuses_an_existing_file(self):
        """A topology file rewritten under a running campaign mixed two experiments (TRAPS 26)."""
        from . import pairfit3 as F

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "topology.json"
            out.write_text(json.dumps({"keep": True}))
            with self.assertRaises(FileExistsError):
                F.write_cal4({}, "unused.npz", out, -10.0)
            self.assertEqual(json.loads(out.read_text()), {"keep": True})


if __name__ == "__main__":
    unittest.main()
