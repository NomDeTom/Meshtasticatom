"""All-pairs uk-mesh-region radio fit with per-node antenna gain, height and site loss, estimated from pairings.

Extends `pairfit`: each node's antenna gain also sets its vertical beam width, so a high-gain node
loses links to nodes well above or below it; local clutter is a loss at each end that falls with
antenna height, not a loss that grows along the path; terrain is the knife-edge table scaled by a
fitted factor. Anything equal on all of a node's pairs (cable, enclosure, local clutter, boresight
gain beyond what the pattern shows) is one site term: only what differs between a node's pairs
(terrain clearance, elevation angle) can separate height and antenna gain from it. A residual distance slope stays in, penalised, as a check on what is still missing.
"""

import argparse
import json
import math
import sys
from pathlib import Path

import jax
import jax.numpy as jnp
import numpy as np
from jax.scipy.special import log_ndtr, ndtr
from scipy.optimize import minimize

from . import topology_real as T
from .pairfit import HEIGHTS_M, ROLE_HEIGHT_M, HEIGHT_PRIOR_SD_LOG, FOLDS, node_fold

jax.config.update("jax_enable_x64", True)

K_EARTH_R = T.EARTH_RADIUS_M * T.TERRAIN_EFFECTIVE_EARTH_RADIUS_MULTIPLIER
PATTERN_CAP_DB = 20.0
DEFAULT_H = int(np.argmin(abs(HEIGHTS_M - ROLE_HEIGHT_M)))

# Globals: level, log sigma, logit eps, eps distance slope, terrain scale, clutter at 0 m,
# log clutter height scale, log beam constant, residual distance slope.
G_NAMES = ["level", "log_sigma", "logit_eps", "eps_slope", "kappa", "clutter0_db",
           "log_clutter_h", "log_beam_k", "slope"]
NG = len(G_NAMES)


def load(path):
    z = np.load(path, allow_pickle=True)
    d = {k: z[k] for k in z.files}
    d["nodes"] = int(d["nodes"])
    d["lg"] = np.log10(d["dist"] / 10000.0)
    return d


class Spec:
    """Which mechanisms a variant switches on, and the priors."""

    def __init__(self, name, pattern, clutter, slope_sd, ant_fixed=3.0, ant_prior=(4.0, 3.0),
                 site_sd=6.0, heights=True):
        self.name = name
        self.pattern = pattern
        self.clutter = clutter
        self.slope_sd = slope_sd
        self.ant_fixed = ant_fixed
        self.ant_prior = ant_prior
        self.site_sd = site_sd
        self.heights = heights


def make_fns(d, spec, floor_db):
    a = jnp.asarray(d["a"]); b = jnp.asarray(d["b"]); dist = jnp.asarray(d["dist"])
    fspl = jnp.asarray(d["fspl"]); terr = jnp.asarray(d["terrain"]); lab = jnp.asarray(d["label"])
    y = jnp.asarray(np.nan_to_num(d["snr"])); noise = jnp.asarray(d["noise"])
    lg = jnp.asarray(d["lg"]); ground = jnp.asarray(d["node_ground_m"])
    H = jnp.asarray(HEIGHTS_M)
    N = d["nodes"]
    rows = jnp.arange(len(d["a"]))
    bulge_deg = jnp.degrees(dist / (2.0 * K_EARTH_R))

    def unpack(x):
        return x[:NG], x[NG:NG + N], x[NG + N:]

    def mu(x, hidx):
        g, ant, site = unpack(x)
        h = H[hidx]
        z = ground + h
        node = site
        if spec.clutter:
            node = node - g[5] * jnp.exp(-h / jnp.exp(g[6]))
        m = g[0] + node[a] + node[b] - fspl - g[4] * terr[rows, hidx[a], hidx[b]] - g[8] * lg - noise
        if spec.pattern:
            elev_ab = jnp.degrees(jnp.arctan2(z[b] - z[a], dist)) - bulge_deg
            elev_ba = jnp.degrees(jnp.arctan2(z[a] - z[b], dist)) - bulge_deg
            beam = jnp.exp(g[7]) * 10.0 ** (-ant / 10.0)  # half-power beam width, degrees

            def pat(theta, bw):
                return PATTERN_CAP_DB * (1.0 - jnp.exp(-12.0 * (theta / bw) ** 2 / PATTERN_CAP_DB))

            m = m + ant[a] + ant[b] - pat(elev_ab, beam[a]) - pat(elev_ba, beam[b])
        else:
            m = m + 2.0 * spec.ant_fixed
        return m

    def pair_nll(x, hidx):
        g = x[:NG]
        m = mu(x, hidx)
        s = jnp.exp(g[1])
        eps = jax.nn.sigmoid(g[2] + g[3] * lg)
        cap = (lab == 2) & (y >= T.SNR_CAP_DB)
        unc = (lab == 2) & (y < T.SNR_CAP_DB)
        z = (y - m) / s
        out = jnp.where(unc, 0.5 * z * z + g[1] + 0.5 * math.log(2 * math.pi), 0.0)
        out = out + jnp.where(cap, -log_ndtr((m - T.SNR_CAP_DB) / s), 0.0)
        out = out + jnp.where(lab == 1, -log_ndtr((m - floor_db) / s), 0.0)
        out = out + jnp.where(lab > 0, -jnp.log1p(-eps), 0.0)
        w = (floor_db - m) / s
        out = out + jnp.where(lab == 0, -jnp.log(ndtr(w) + eps * ndtr(-w)), 0.0)
        return out

    def prior(x, used):
        g, ant, site = unpack(x)
        p = 0.5 * jnp.sum(jnp.where(used, (site / spec.site_sd) ** 2, 0.0))
        if spec.pattern:
            mu0, sd0 = spec.ant_prior
            p = p + 0.5 * jnp.sum(jnp.where(used, ((ant - mu0) / sd0) ** 2, 0.0))
            p = p + 0.5 * ((g[7] - math.log(100.0)) / 0.5) ** 2
        p = p + 0.5 * (g[8] / spec.slope_sd) ** 2
        return p

    def total(x, hidx, mask, used):
        return jnp.sum(jnp.where(mask, pair_nll(x, hidx), 0.0)) + prior(x, used)

    return (jax.jit(jax.value_and_grad(total)), jax.jit(pair_nll), jax.jit(mu))


def bounds_for(spec, N, floor_db):
    gb = [(None, None), (math.log(0.5), math.log(30)), (-8, 4), (-6, 6), (0.0, 2.0),
          (0.0, 40.0) if spec.clutter else (0.0, 0.0),
          (0.0, math.log(60)) if spec.clutter else (math.log(10), math.log(10)),
          (math.log(20), math.log(400)) if spec.pattern else (math.log(100), math.log(100)),
          (-30, 30)]
    ab = [(0.0, 12.0)] * N if spec.pattern else [(spec.ant_fixed, spec.ant_fixed)] * N
    return gb + ab + [(-25, 25)] * N


def initial(spec, N):
    g = [T.PTX_DBM, math.log(5.0), -2.0, 0.0, 0.8, 10.0 if spec.clutter else 0.0, math.log(8.0),
         math.log(100.0), 0.0]
    ant = [spec.ant_prior[0] if spec.pattern else spec.ant_fixed] * N
    return np.array(g + ant + [0.0] * N, dtype=float)


def fit(d, spec, mask, floor_db, rounds=4, hidx=None):
    N = d["nodes"]
    vg, pair_nll, mu = make_fns(d, spec, floor_db)
    used = np.zeros(N, bool); used[d["a"][mask]] = True; used[d["b"][mask]] = True
    hidx = np.full(N, DEFAULT_H) if hidx is None else hidx.copy()
    x = initial(spec, N)
    bnds = bounds_for(spec, N, floor_db)
    jmask = jnp.asarray(mask); jused = jnp.asarray(used)

    def opt(x):
        f = lambda v: tuple(np.asarray(t, dtype=float) for t in vg(jnp.asarray(v), jnp.asarray(hidx), jmask, jused))
        r = minimize(f, x, jac=True, method="L-BFGS-B", bounds=bnds, options={"maxiter": 5000})
        return r.x, r

    x, res = opt(x)
    if spec.heights:
        for _ in range(rounds):
            changed = 0
            for n in np.flatnonzero(used):
                sel = mask & ((d["a"] == n) | (d["b"] == n))
                old = hidx[n]
                best, bk = None, old
                for k, h in enumerate(HEIGHTS_M):
                    hidx[n] = k
                    v = float(np.sum(np.asarray(pair_nll(jnp.asarray(x), jnp.asarray(hidx)))[sel]))
                    v += 0.5 * (math.log(h / ROLE_HEIGHT_M) / HEIGHT_PRIOR_SD_LOG) ** 2
                    if best is None or v < best:
                        best, bk = v, k
                changed += int(bk != old)
                hidx[n] = bk
            x, res = opt(x)
            if not changed:
                break
    return x, hidx, bool(res.success), mu


def score(d, spec, x, hidx, mu_fn, idx, floor_db, held=None):
    N = d["nodes"]
    x = x.copy(); hidx = hidx.copy()
    if held is not None:
        x[NG + np.flatnonzero(held)] = spec.ant_prior[0] if spec.pattern else spec.ant_fixed
        x[NG + N + np.flatnonzero(held)] = 0.0
        hidx[held] = DEFAULT_H
    m = np.asarray(mu_fn(jnp.asarray(x), jnp.asarray(hidx)))[idx]
    g = x[:NG]
    s = math.exp(g[1])
    pa = 0.5 * (1 + np.vectorize(math.erf)((m - floor_db) / s / math.sqrt(2)))
    eps = 1 / (1 + np.exp(-(g[2] + g[3] * d["lg"][idx])))
    lab = d["label"][idx]; proven = lab > 0
    pl = (1 - eps) * pa
    r = np.argsort(np.argsort(np.concatenate([pl[proven], pl[~proven]])))
    npos, nneg = proven.sum(), (~proven).sum()
    auc = (r[:npos].sum() - npos * (npos - 1) / 2) / (npos * nneg)
    mm = (lab == 2) & (d["snr"][idx] < T.SNR_CAP_DB)
    res = d["snr"][idx][mm] - m[mm]
    return {"auc": float(auc), "brier": float(np.mean((pl - proven) ** 2)),
            "proven_predicted_audible": float(np.mean(pa[proven] > 0.5)),
            "silent_predicted_inaudible": float(np.mean(pa[~proven] < 0.5)),
            "snr_resid_mean": float(res.mean()) if len(res) else None,
            "snr_resid_rms": float(np.sqrt(np.mean(res ** 2))) if len(res) else None}


def summarise(d, spec, x, hidx):
    N = d["nodes"]
    g = x[:NG]; ant = x[NG:NG + N]; site = x[NG + N:]
    out = {k: float(v) for k, v in zip(G_NAMES, g)}
    out["sigma_db"] = math.exp(g[1])
    out["level_vs_ptx_db"] = float(g[0] - T.PTX_DBM)
    if spec.clutter:
        out["clutter_db_at_2_10_30_m"] = [float(g[5] * math.exp(-h / math.exp(g[6]))) for h in (2, 10, 30)]
    if spec.pattern:
        out["beam_deg_at_3_6_9_11_dbi"] = [float(math.exp(g[7]) * 10 ** (-a / 10)) for a in (3, 6, 9, 11)]
        out["ant_dbi_p5_50_95"] = [float(v) for v in np.percentile(ant, [5, 50, 95])]
        out["ant_dbi_counts"] = {f"{lo}-{lo + 3}": int(((ant >= lo) & (ant < lo + 3)).sum()) for lo in (0, 3, 6, 9)}
    out["site_db_p5_50_95"] = [float(v) for v in np.percentile(site, [5, 50, 95])]
    out["height_m_counts"] = {str(int(h)): int((HEIGHTS_M[hidx] == h).sum()) for h in HEIGHTS_M}
    return out


# Height-dependent end clutter is off in every variant: it is constant across a node's pairs, so it
# only duplicates the site term and lets height act as a free level offset.
SPECS = [
    Spec("site term only", pattern=False, clutter=False, slope_sd=6.0),
    Spec("+ antenna pattern", pattern=True, clutter=False, slope_sd=6.0),
]


def run_real(d, floor_db, out):
    M = len(d["label"])
    folds = np.array([node_fold(k) for k in range(d["nodes"])])
    report = {}
    for spec in SPECS:
        x, hidx, ok, mu_fn = fit(d, spec, np.ones(M, bool), floor_db)
        entry = {"converged": ok, "params": summarise(d, spec, x, hidx),
                 "in_sample": score(d, spec, x, hidx, mu_fn, np.arange(M), floor_db)}
        cv = []
        for k in range(FOLDS):
            held = folds == k
            train = ~held[d["a"]] & ~held[d["b"]]
            test = np.flatnonzero(held[d["a"]] | held[d["b"]])
            xk, hk, _, mk = fit(d, spec, train, floor_db)
            cv.append(score(d, spec, xk, hk, mk, test, floor_db, held=held))
        entry["held_out_nodes"] = {key: float(np.mean([c[key] for c in cv if c[key] is not None])) for key in cv[0]}
        report[spec.name] = entry
        print(spec.name, json.dumps(entry), flush=True)
        np.savez(Path(out).with_suffix(f".{len(report)}.npz"), x=x, hidx=hidx)
    Path(out).write_text(json.dumps(report, indent=1))


def run_synthetic(d, floor_db, out, seed, calib):
    """Plant gains, heights and site losses on the real geometry, then see what comes back.

    The globals come from a real fit (`calib`, a site-term-only result), so the planted network is
    as sparse as the real one; the planted antennas' mean gain is taken back out of the level.
    """
    rng = np.random.default_rng(seed)
    N = d["nodes"]; M = len(d["label"])
    spec = SPECS[-1]
    real = np.load(calib)["x"]
    true = initial(spec, N)
    true[:NG] = real[:NG]
    true[5] = 0.0; true[7] = math.log(100.0)
    ant = rng.uniform(2.0, 11.0, N)
    true[NG:NG + N] = ant
    true[0] -= 2.0 * (ant.mean() - spec.ant_fixed)
    true[NG + N:] = rng.normal(0.0, float(np.std(real[NG + N:])), N)
    th = rng.integers(0, len(HEIGHTS_M), N)
    _, _, mu_fn = make_fns(d, spec, floor_db)
    m = np.asarray(mu_fn(jnp.asarray(true), jnp.asarray(th)))
    snr = m + rng.normal(0, 4.0, M)
    eps = 1 / (1 + math.exp(2.5))
    proven = (snr > floor_db) & (rng.random(M) > eps)
    lab = np.where(proven, 1, 0)
    lab[proven & (d["label"] == 2)] = 2  # measured where the real data has an observer link
    syn = dict(d); syn["label"] = lab; syn["snr"] = np.where(lab == 2, np.minimum(snr, 13.0), np.nan)
    x, hidx, ok, _ = fit(syn, spec, np.ones(M, bool), floor_db)
    ant, site = x[NG:NG + N], x[NG + N:]
    npr = np.bincount(np.concatenate([d["a"][lab > 0], d["b"][lab > 0]]), minlength=N)
    rep = {"converged": ok, "globals_true": dict(zip(G_NAMES, map(float, true[:NG]))),
           "globals_fit": dict(zip(G_NAMES, map(float, x[:NG]))),
           "proven_share": float(np.mean(lab > 0)), "real_proven_share": float(np.mean(d["label"] > 0)),
           "fitted_height_counts": {str(int(h)): int((HEIGHTS_M[hidx] == h).sum()) for h in HEIGHTS_M}}
    for lo, hi in ((0, 3), (3, 10), (10, 1000)):
        k = (npr >= lo) & (npr < hi)
        if k.sum() < 3:
            continue
        rep[f"nodes with {lo}-{hi} proven pairs (n={int(k.sum())})"] = {
            "ant_corr": float(np.corrcoef(ant[k], true[NG:NG + N][k])[0, 1]),
            "ant_rms_err_db": float(np.sqrt(np.mean((ant[k] - true[NG:NG + N][k]) ** 2))),
            "site_corr": float(np.corrcoef(site[k], true[NG + N:][k])[0, 1]),
            "height_within_one_step": float(np.mean(abs(hidx[k] - th[k]) <= 1)),
            "height_corr": float(np.corrcoef(hidx[k], th[k])[0, 1]) if np.std(hidx[k]) > 0 else None,
            "site_plus_ant_corr": float(np.corrcoef(site[k] + ant[k], true[NG + N:][k] + true[NG:NG + N][k])[0, 1]),
        }
    print(json.dumps(rep, indent=1))
    Path(out).write_text(json.dumps(rep, indent=1))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pairs", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--floor-db", type=float, default=-10.0)
    ap.add_argument("--synthetic", type=int, help="seed: plant parameters on the real geometry")
    ap.add_argument("--calib", help="npz of a real site-term-only fit, for the planted globals")
    args = ap.parse_args(argv)
    d = load(args.pairs)
    if args.synthetic is not None:
        run_synthetic(d, args.floor_db, args.out, args.synthetic, args.calib)
    else:
        run_real(d, args.floor_db, args.out)


if __name__ == "__main__":
    sys.exit(main())
