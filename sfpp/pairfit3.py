"""All-pairs uk-mesh-region radio fit with the per-node terms integrated out (Laplace approximation).

Fitting every node's term jointly with the global parameters lets the node terms soak up noise and
terrain, so the global spread and terrain scale come out biased low (seen on planted data). Here
the globals maximise the marginal likelihood: for each candidate set of globals, the node terms are
solved by Newton's method and integrated out with a Laplace term, and the node-term spread `tau` is
fitted rather than fixed. Antenna gain is not per node: planted tests showed pairings cannot separate
it from site loss, so the vertical pattern is one network-wide beam width, or off. Heights are per
node, chosen by coordinate search between global fits, because only terrain clearance and elevation
angle can identify them.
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
NOMINAL_ANT_DBI = 3.0

G_NAMES = ["level", "log_sigma", "logit_eps", "eps_slope", "kappa", "log_tau", "log_beam_deg", "slope"]
NG = len(G_NAMES)


def load(path):
    z = np.load(path, allow_pickle=True)
    d = {k: z[k] for k in z.files}
    d["nodes"] = int(d["nodes"])
    d["lg"] = np.log10(d["dist"] / 10000.0)
    return d


def bounds(pattern):
    return [(None, None), (math.log(0.5), math.log(30)), (-8, 4), (-6, 6), (0.0, 2.0),
            (math.log(0.3), math.log(20)),
            (math.log(2.0), math.log(120.0)) if pattern else (math.log(1e4), math.log(1e4)),
            (-30, 30)]


def initial(pattern):
    return np.array([T.PTX_DBM - 20.0, math.log(5.0), -2.0, 0.0, 0.8, math.log(4.0),
                     math.log(30.0) if pattern else math.log(1e4), 0.0])


class Fitter:
    def __init__(self, d, floor_db=-10.0, pattern=False):
        self.d = d
        self.floor = floor_db
        self.pattern = pattern
        a = jnp.asarray(d["a"]); b = jnp.asarray(d["b"]); dist = jnp.asarray(d["dist"])
        fspl = jnp.asarray(d["fspl"]); terr = jnp.asarray(d["terrain"]); lab = jnp.asarray(d["label"])
        y = jnp.asarray(np.nan_to_num(d["snr"])); noise = jnp.asarray(d["noise"])
        lg = jnp.asarray(d["lg"]); ground = jnp.asarray(d["node_ground_m"])
        H = jnp.asarray(HEIGHTS_M); rows = jnp.arange(len(d["a"]))
        bulge = jnp.degrees(dist / (2.0 * K_EARTH_R))
        floor = floor_db

        def mu(g, u, hidx):
            h = H[hidx]
            z = ground + h
            m = (g[0] + 2.0 * NOMINAL_ANT_DBI + u[a] + u[b] - fspl
                 - g[4] * terr[rows, hidx[a], hidx[b]] - g[7] * lg - noise)
            beam = jnp.exp(g[6])
            ang = jnp.degrees(jnp.arctan2(z[b] - z[a], dist))
            pat = lambda t: PATTERN_CAP_DB * (1.0 - jnp.exp(-12.0 * (t / beam) ** 2 / PATTERN_CAP_DB))
            return m - pat(ang - bulge) - pat(-ang - bulge)

        def pair_nll(g, u, hidx):
            m = mu(g, u, hidx)
            s = jnp.exp(g[1])
            eps = jax.nn.sigmoid(g[2] + g[3] * lg)
            cap = (lab == 2) & (y >= T.SNR_CAP_DB)
            unc = (lab == 2) & (y < T.SNR_CAP_DB)
            zz = (y - m) / s
            out = jnp.where(unc, 0.5 * zz * zz + g[1] + 0.5 * math.log(2 * math.pi), 0.0)
            out = out + jnp.where(cap, -log_ndtr((m - T.SNR_CAP_DB) / s), 0.0)
            out = out + jnp.where(lab == 1, -log_ndtr((m - floor) / s), 0.0)
            out = out + jnp.where(lab > 0, -jnp.log1p(-eps), 0.0)
            w = (floor - m) / s
            return out + jnp.where(lab == 0, -jnp.log(ndtr(w) + eps * ndtr(-w)), 0.0)

        def inner(u, g, hidx, mask, used):
            tau = jnp.exp(g[5])
            return (jnp.sum(jnp.where(mask, pair_nll(g, u, hidx), 0.0))
                    + jnp.sum(jnp.where(used, 0.5 * (u / tau) ** 2 + g[5] + 0.5 * math.log(2 * math.pi), 0.0)))

        self.mu = jax.jit(mu)
        self.pair_nll = jax.jit(pair_nll)
        self.inner = jax.jit(inner)
        self.inner_g = jax.jit(jax.grad(inner))
        self.inner_h = jax.jit(jax.hessian(inner))

    def solve_nodes(self, g, hidx, mask, used, u0):
        """Newton on the node terms for fixed globals; returns u-hat and the Laplace marginal."""
        u = jnp.asarray(u0); g = jnp.asarray(g); h = jnp.asarray(hidx)
        jm = jnp.asarray(mask); ju = jnp.asarray(used)
        f = self.inner(u, g, h, jm, ju)
        lam = 1e-3
        for _ in range(100):
            grad = self.inner_g(u, g, h, jm, ju)
            hess = self.inner_h(u, g, h, jm, ju)
            hess = hess + jnp.diag(jnp.where(ju, 0.0, 1.0))  # unused nodes: identity, stay at 0
            accepted = False
            while lam < 1e8:
                step = jnp.linalg.solve(hess + lam * jnp.eye(len(u)), grad)
                un = u - step
                fn = self.inner(un, g, h, jm, ju)
                if fn <= f:
                    accepted = True
                    lam = max(lam / 10.0, 1e-9)
                    break
                lam *= 10.0
            if not accepted:
                break
            done = float(jnp.max(jnp.abs(step))) < 1e-8
            u, f = un, fn
            if done:
                break
        hess = self.inner_h(u, g, h, jm, ju)
        sub = np.asarray(hess)[np.ix_(used, used)]
        sign, logdet = np.linalg.slogdet(sub)
        if sign <= 0:
            return np.asarray(u), float("inf")
        return np.asarray(u), float(f) + 0.5 * logdet - 0.5 * used.sum() * math.log(2 * math.pi)

    def fit(self, mask=None, rounds=6, hidx=None, search_heights=True):
        d = self.d; N = d["nodes"]; M = len(d["label"])
        mask = np.ones(M, bool) if mask is None else mask
        used = np.zeros(N, bool); used[d["a"][mask]] = True; used[d["b"][mask]] = True
        hidx = np.full(N, DEFAULT_H) if hidx is None else hidx.copy()
        state = {"u": np.zeros(N)}
        bnds = bounds(self.pattern)

        def marginal(g):
            u, v = self.solve_nodes(g, hidx, mask, used, state["u"])
            if math.isfinite(v):
                state["u"] = u
            return v if math.isfinite(v) else 1e12

        g = initial(self.pattern)
        history = []
        for r in range(rounds + 1):
            res = minimize(marginal, g, method="L-BFGS-B", bounds=bnds,
                           options={"maxiter": 400, "eps": 1e-5})
            g = res.x
            u, v = self.solve_nodes(g, hidx, mask, used, state["u"])
            history.append({"round": r, "neg_log_marginal": v, "converged": bool(res.success)})
            if r == rounds or not search_heights:
                break
            changed = 0
            for n in np.flatnonzero(used):
                sel = mask & ((d["a"] == n) | (d["b"] == n))
                old = hidx[n]
                best, bk = None, old
                for k, hm in enumerate(HEIGHTS_M):
                    hidx[n] = k
                    val = float(np.sum(np.asarray(self.pair_nll(jnp.asarray(g), jnp.asarray(u), jnp.asarray(hidx)))[sel]))
                    val += 0.5 * (math.log(hm / ROLE_HEIGHT_M) / HEIGHT_PRIOR_SD_LOG) ** 2
                    if best is None or val < best:
                        best, bk = val, k
                changed += int(bk != old)
                hidx[n] = bk
            history[-1]["heights_changed"] = changed
            if not changed:
                break
        self.g, self.u, self.hidx, self.history = g, u, hidx, history
        return g, u, hidx

    def score(self, idx, held=None):
        d = self.d
        u = self.u.copy(); hidx = self.hidx.copy()
        if held is not None:
            u[held] = 0.0
            hidx[held] = DEFAULT_H
        g = self.g
        m = np.asarray(self.mu(jnp.asarray(g), jnp.asarray(u), jnp.asarray(hidx)))[idx]
        s = math.exp(g[1])
        pa = 0.5 * (1 + np.vectorize(math.erf)((m - self.floor) / s / math.sqrt(2)))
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


def globals_dict(g):
    out = dict(zip(G_NAMES, map(float, g)))
    out["sigma_db"] = math.exp(g[1]); out["tau_db"] = math.exp(g[5]); out["beam_deg"] = math.exp(g[6])
    out["eps_at_2_10_40_km"] = [float(1 / (1 + math.exp(-(g[2] + g[3] * math.log10(k / 10))))) for k in (2, 10, 40)]
    return out


def synthetic(d, floor_db, seed, calib, pattern_true, pattern_fit, beam_true=25.0,
              plant_heights="random", fit_heights="search"):
    """Plant globals (from a real fit, for realistic sparsity), node terms and heights; refit."""
    rng = np.random.default_rng(seed)
    N = d["nodes"]; M = len(d["label"])
    real = np.load(calib)["x"]  # pairfit2 site-term-only result
    g = np.array([real[0] - 2.0 * NOMINAL_ANT_DBI + 2.0 * 3.0, real[1], real[2], real[3], real[4],
                  math.log(4.0), math.log(beam_true) if pattern_true else math.log(1e4), real[8]])
    u = rng.normal(0.0, 4.0, N)
    th = rng.integers(0, len(HEIGHTS_M), N)
    if plant_heights == "uniform":
        th = np.full(N, DEFAULT_H)
    gen = Fitter(d, floor_db, pattern=True)
    m = np.asarray(gen.mu(jnp.asarray(g), jnp.asarray(u), jnp.asarray(th)))
    snr = m + rng.normal(0, math.exp(g[1]), M)
    eps = 1 / (1 + np.exp(-(g[2] + g[3] * d["lg"])))
    proven = (snr > floor_db) & (rng.random(M) > eps)
    lab = np.where(proven, 1, 0)
    lab[proven & (d["label"] == 2)] = 2
    syn = dict(d); syn["label"] = lab; syn["snr"] = np.where(lab == 2, np.minimum(snr, 13.0), np.nan)
    f = Fitter(syn, floor_db, pattern=pattern_fit)
    if fit_heights == "true":
        gf, uf, hf = f.fit(hidx=th, search_heights=False)
    elif fit_heights == "role":
        gf, uf, hf = f.fit(search_heights=False)
    else:
        gf, uf, hf = f.fit()
    npr = np.bincount(np.concatenate([d["a"][lab > 0], d["b"][lab > 0]]), minlength=N)
    rep = {"pattern_true": pattern_true, "pattern_fit": pattern_fit, "seed": seed,
           "plant_heights": plant_heights, "fit_heights": fit_heights,
           "proven_share": float(np.mean(lab > 0)), "real_proven_share": float(np.mean(d["label"] > 0)),
           "true": globals_dict(g), "fit": globals_dict(gf), "history": f.history}
    for lo, hi in ((0, 3), (3, 10), (10, 10 ** 6)):
        k = (npr >= lo) & (npr < hi)
        if k.sum() >= 3:
            rep[f"nodes {lo}-{hi} proven (n={int(k.sum())})"] = {
                "node_term_corr": float(np.corrcoef(uf[k], u[k])[0, 1]),
                "height_corr": float(np.corrcoef(hf[k], th[k])[0, 1]) if np.std(hf[k]) > 0 else None,
                "height_within_one_step": float(np.mean(abs(hf[k] - th[k]) <= 1))}
    return rep


def run_real(d, floor_db, out, search_heights=True):
    """Fit the real pairs, then score node-held-out folds. Saves the fit beside the report."""
    M = len(d["label"]); N = d["nodes"]
    f = Fitter(d, floor_db)
    f.fit(search_heights=search_heights)
    rep = {"search_heights": search_heights, "globals": globals_dict(f.g), "history": f.history,
           "in_sample": f.score(np.arange(M)),
           "node_term_db_p5_50_95": [float(v) for v in np.percentile(f.u, [5, 50, 95])],
           "heights_m": {str(int(h)): int((HEIGHTS_M[f.hidx] == h).sum()) for h in HEIGHTS_M}}
    folds = np.array([node_fold(k) for k in range(N)])
    cv = []
    for k in range(FOLDS):
        held = folds == k
        train = ~held[d["a"]] & ~held[d["b"]]
        test = np.flatnonzero(held[d["a"]] | held[d["b"]])
        fk = Fitter(d, floor_db)
        fk.fit(mask=train, search_heights=search_heights)
        r = fk.score(test, held=held)
        gk = globals_dict(fk.g)
        r["globals"] = {key: gk[key] for key in ("sigma_db", "kappa", "slope", "tau_db", "level")}
        cv.append(r)
    keys = [key for key in cv[0] if key != "globals"]
    rep["held_out_nodes"] = {key: float(np.mean([c[key] for c in cv if c[key] is not None])) for key in keys}
    rep["fold_globals"] = [c["globals"] for c in cv]
    np.savez(Path(out).with_suffix(".npz"), g=f.g, u=f.u, hidx=f.hidx)
    Path(out).write_text(json.dumps(rep, indent=1))
    print(json.dumps(rep, indent=1))
    return f


def _lam(u):
    """phi(u) / Phi(u), the mean shift of a normal truncated below at -u standard deviations."""
    from scipy.special import log_ndtr as lnd
    return np.exp(-0.5 * u * u - 0.5 * math.log(2 * math.pi) - lnd(u))


def write_cal4(d, fit_npz, out, floor_db, report=None):
    """A deterministic topology: every pair gets one definite SNR, nothing is drawn.

    Measured links keep their measured median. A recorded hop gets its expected SNR given that it
    decodes. A silent pair is no link, unless the fit finds it more likely audible-but-unused, in
    which case it is audible at its expected SNR. A pair with a node outside the fit (companions,
    inactive repeaters with no evidence) gets the model mean, and is a link if that clears the floor.
    All SNRs are in the same coding-corrected space as the existing topology files.
    """
    from collections import Counter

    from scipy.special import ndtr as nd

    from .pairfit import Dem, terrain_table

    if Path(out).exists():
        # A campaign that reads a topology file while it is rewritten mixes two experiments.
        raise FileExistsError(f"{out} exists; topology files are written once, to a new name")
    z = np.load(fit_npz)
    g, u, hidx = z["g"], z["u"], z["hidx"]
    links = json.load(open(T.DEFAULT_LINKS)); core = json.load(open(T.DEFAULT_CORESCOPE))
    seg = json.load(open(T.DEFAULT_SEGMENTS))
    built = T.build_topology(links, core, segments=seg)
    ordered = built["ordered"]; n = len(ordered)
    uni = [int(v) for v in d["universe"]]
    pos = {o: k for k, o in enumerate(uni)}
    sigma = math.exp(g[1]); kappa = g[4]; slope = g[7]; level = g[0] + 2.0 * NOMINAL_ANT_DBI
    term = np.zeros(n); height = np.full(n, ROLE_HEIGHT_M)
    for i, node in enumerate(ordered):
        if i in pos:
            term[i] = u[pos[i]]; height[i] = HEIGHTS_M[hidx[pos[i]]]
        elif node["role"] == "CLIENT":
            term[i] = T.COMPANION_GAIN_DBI - NOMINAL_ANT_DBI; height[i] = 2.0
    f = Fitter(d, floor_db)
    mu_rows = np.asarray(f.mu(jnp.asarray(g), jnp.asarray(u), jnp.asarray(hidx)))
    row_of = {(int(d["a"][r]), int(d["b"][r])): r for r in range(len(d["a"]))}
    dem = Dem()
    directed = {}; kinds = Counter()
    for i in range(n):
        for j in range(i + 1, n):
            ni, nj = ordered[i], ordered[j]
            row = None
            if i in pos and j in pos:
                row = row_of.get(tuple(sorted((pos[i], pos[j]))))
            if row is not None:
                lab = int(d["label"][row]); mu = float(mu_rows[row])
                lg = float(d["lg"][row])
                eps = 1.0 / (1.0 + math.exp(-(g[2] + g[3] * lg)))
                up = mu + sigma * float(_lam((mu - floor_db) / sigma))
                if lab == 2:
                    snr, kind = float(d["snr"][row]), "measured"
                elif lab == 1:
                    snr, kind = up, "recorded"
                else:
                    w = (floor_db - mu) / sigma
                    post = eps * float(nd(-w)) / (float(nd(w)) + eps * float(nd(-w)))
                    if post < 0.5:
                        kinds["silent, no link"] += 1
                        continue
                    snr, kind = up, "silent but audible"
            else:
                dist = max(T._haversine_m(ni["lat"], ni["lon"], nj["lat"], nj["lon"]), 1.0)
                table = terrain_table(dem, (ni["lat"], ni["lon"]), (nj["lat"], nj["lon"]), dist)
                hi = int(np.argmin(abs(HEIGHTS_M - height[i]))); hj = int(np.argmin(abs(HEIGHTS_M - height[j])))
                fspl = 20.0 * math.log10(dist) + 20.0 * math.log10(T.FREQ_HZ) - 147.55
                noise = (ni["noise_dbm"] + nj["noise_dbm"]) / 2.0
                mu = (level + term[i] + term[j] - fspl - kappa * float(table[hi, hj])
                      - slope * math.log10(dist / 10000.0) - noise)
                if mu < floor_db:
                    kinds["unknown, no link"] += 1
                    continue
                snr, kind = mu, "unknown, model mean"
            directed[(i, j)] = snr; directed[(j, i)] = snr
            kinds[kind] += 1
    radio = {"selected": "pair-fit (all pairs, Laplace)", "deterministic": True,
             "noise_median_db": built["radio"].get("noise_median_db", -109.4),
             "floor_db": floor_db, "globals": globals_dict(g)}
    if report:
        radio["fit_report"] = report
        held = report.get("held_out_nodes", {})
        radio["gate"] = {
            "held_out_snr_resid_within_1db": abs(held.get("snr_resid_mean", 99)) < 1.0,
            "proven_audible_ge_0.8": held.get("proven_predicted_audible", 0) >= 0.8,
            "silent_inaudible_ge_0.8": held.get("silent_predicted_inaudible", 0) >= 0.8,
            "slope_within_6db_over_1_40km": abs(report["globals"]["slope"]) * math.log10(40) <= 6.0,
            "note": "observed pairs are written from observation; the model only fills nodes outside "
                    "the fit and the SNR margin of recorded hops",
        }
    payload = {
        "schema": "sfpp-topology-v2", "preset": "NARROW_SLOW", "region": "EU_N_868",
        "node_count": n, "archive_count": len(built["archives"]),
        "coding_correction_db": float(T.CODING_CORRECTION_DB),
        "radio_model": radio, "pair_kinds": dict(kinds),
        "link_counts": {"directed": len(directed), "pairs": len(directed) // 2},
        "nodes": [{"index": i, "x": round(node["x"], 2), "y": round(node["y"], 2), "role": node["role"],
                   "archive": i in set(built["archives"]), "height_m": float(height[i]),
                   "gain_db": round(NOMINAL_ANT_DBI + float(term[i]), 2),
                   "noise_dbm": round(float(node["noise_dbm"]), 2), "fitted": i in pos}
                  for i, node in enumerate(ordered)],
        "links": [{"a": int(a), "b": int(b), "snr": round(float(v), 3)}
                  for (a, b), v in sorted(directed.items())],
    }
    Path(out).write_text(json.dumps(payload, indent=1) + "\n")
    print("pair kinds:", dict(kinds), "links (directed):", len(directed))
    return payload


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pairs", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--floor-db", type=float, default=-10.0)
    ap.add_argument("--synthetic", type=int, help="seed: plant on the real geometry and refit")
    ap.add_argument("--calib", help="npz of a real pairfit2 site-term-only fit (planted globals)")
    ap.add_argument("--pattern-true", action="store_true")
    ap.add_argument("--pattern-fit", action="store_true")
    ap.add_argument("--plant-heights", choices=("random", "uniform"), default="random")
    ap.add_argument("--fit-heights", choices=("search", "true", "role"), default="search")
    ap.add_argument("--real", action="store_true", help="fit the real pairs (planted test must pass)")
    ap.add_argument("--no-heights", action="store_true", help="role height for every node")
    ap.add_argument("--write-topology", help="write the deterministic topology from --fit-npz")
    ap.add_argument("--fit-npz", help="a real fit's saved globals, node terms and heights")
    args = ap.parse_args(argv)
    d = load(args.pairs)
    if args.synthetic is not None:
        rep = synthetic(d, args.floor_db, args.synthetic, args.calib, args.pattern_true, args.pattern_fit,
                        plant_heights=args.plant_heights, fit_heights=args.fit_heights)
        print(json.dumps(rep, indent=1))
        Path(args.out).write_text(json.dumps(rep, indent=1))
    elif args.write_topology:
        rep = json.loads(Path(args.out).read_text()) if Path(args.out).exists() else None
        write_cal4(d, args.fit_npz, args.write_topology, args.floor_db, report=rep)
    elif args.real:
        run_real(d, args.floor_db, args.out, search_heights=not args.no_heights)
    else:
        raise SystemExit("say --synthetic, --real or --write-topology")


if __name__ == "__main__":
    sys.exit(main())
