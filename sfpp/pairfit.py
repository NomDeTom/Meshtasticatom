"""Fit the uk-mesh-region radio model over every repeater pair, not only the pairs that were heard.

A proven pair carries its measured SNR (observer links) or just "above the floor" (recorded hops);
every other pair is an unknown reading below the floor. Path loss is free space plus terrain
knife-edge loss from the SRTM profile at each end's own antenna height, and each node has its own
gain, so terrain, height and gain have to explain which pairs can hear each other. A silent pair
may also be audible but unused by flood routing, which the fitted rate `eps` absorbs.
"""

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path

import numpy as np
from scipy.optimize import minimize
from scipy.special import log_ndtr, ndtr

from . import topology_real as T

HEIGHTS_M = np.array([2.0, 4.0, 7.0, 10.0, 15.0, 22.0, 32.0, 45.0])
ROLE_HEIGHT_M = 10.0
GAIN_PRIOR_SD_DB = 6.0
HEIGHT_PRIOR_SD_LOG = 0.8
PROFILE_STEP_M = 60.0
PROFILE_MAX_SAMPLES = 2000
MATCH_M = 100.0
LONG_HOP_TEST_M = 60000.0
FOLDS = 5
TERRAIN_DEM = Path("/home/user/mesh-corpus/uk-mesh-region/terrain")
NOMINAL_LEVEL_DB = T.PTX_DBM + 2.0 * T.ANTENNA_GAIN_DBI


# ---- terrain ---------------------------------------------------------------------------------


class Dem:
    """SRTM 1-arcsecond tiles as numpy arrays, bilinear, voids filled from the tile median."""

    def __init__(self, directory=TERRAIN_DEM):
        self.directory = Path(directory)
        self.tiles = {}

    def _tile(self, lat0, lon0):
        key = (lat0, lon0)
        if key not in self.tiles:
            name = f"{'N' if lat0 >= 0 else 'S'}{abs(lat0):02d}{'E' if lon0 >= 0 else 'W'}{abs(lon0):03d}"
            raw = np.fromfile(self.directory / f"{name}.hgt", dtype=">i2")
            side = int(round(math.sqrt(raw.size)))
            grid = raw.reshape(side, side).astype(np.float64)
            grid[grid < -1000] = np.median(grid[grid > -1000])
            self.tiles[key] = grid
        return self.tiles[key]

    def elevation(self, lat, lon):
        lat = np.asarray(lat, dtype=float)
        lon = np.asarray(lon, dtype=float)
        out = np.empty_like(lat)
        lat0 = np.floor(lat).astype(int)
        lon0 = np.floor(lon).astype(int)
        for key in set(zip(lat0.ravel().tolist(), lon0.ravel().tolist())):
            mask = (lat0 == key[0]) & (lon0 == key[1])
            grid = self._tile(*key)
            side = grid.shape[0] - 1
            r = (key[0] + 1 - lat[mask]) * side
            c = (lon[mask] - key[1]) * side
            r0 = np.clip(np.floor(r).astype(int), 0, side - 1)
            c0 = np.clip(np.floor(c).astype(int), 0, side - 1)
            fr, fc = r - r0, c - c0
            out[mask] = (
                grid[r0, c0] * (1 - fr) * (1 - fc)
                + grid[r0 + 1, c0] * fr * (1 - fc)
                + grid[r0, c0 + 1] * (1 - fr) * fc
                + grid[r0 + 1, c0 + 1] * fr * fc
            )
        return out


def knife_edge(v):
    """ITU-R single knife-edge approximation, vectorised; same formula as lib.terrain."""
    v = np.asarray(v)
    loss = 6.9 + 20.0 * np.log10(np.sqrt((v - 0.1) ** 2 + 1.0) + v - 0.1)
    return np.where(v <= -0.78, 0.0, loss)


def terrain_table(dem, a, b, distance_m):
    """Worst knife-edge loss for one path at every (height at a, height at b) candidate."""
    n = int(min(PROFILE_MAX_SAMPLES, max(16, distance_m // PROFILE_STEP_M)))
    f = np.arange(1, n) / n
    lat = a[0] + (b[0] - a[0]) * f
    lon = a[1] + (b[1] - a[1]) * f
    ground = dem.elevation(lat, lon)
    ga, gb = dem.elevation(np.array([a[0], b[0]]), np.array([a[1], b[1]]))
    wavelength = 299792458.0 / T.FREQ_HZ
    radius = T.EARTH_RADIUS_M * T.TERRAIN_EFFECTIVE_EARTH_RADIUS_MULTIPLIER
    bulge = distance_m * distance_m / (2.0 * radius) * f * (1.0 - f)
    d1 = distance_m * f
    d2 = distance_m - d1
    fresnel = np.sqrt(wavelength * d1 * d2 / distance_m)
    base = ga + (gb - ga) * f - ground - bulge
    # clearance[s, ha, hb] = base + ha (1 - f) + hb f
    clearance = (
        base[:, None, None]
        + HEIGHTS_M[None, :, None] * (1.0 - f)[:, None, None]
        + HEIGHTS_M[None, None, :] * f[:, None, None]
    )
    v = -clearance * np.sqrt(2.0 * distance_m / (wavelength * d1 * d2))[:, None, None]
    loss = np.where(
        clearance >= T.TERRAIN_FRESNEL_CLEARANCE * fresnel[:, None, None], 0.0, knife_edge(v)
    )
    return np.minimum(loss.max(axis=0), T.TERRAIN_MAX_LOSS_DB)


# ---- data ------------------------------------------------------------------------------------


def load_pairs(dem):
    links = json.load(open(T.DEFAULT_LINKS))
    core = json.load(open(T.DEFAULT_CORESCOPE))
    seg = json.load(open(T.DEFAULT_SEGMENTS))
    built = T.build_topology(links, core, segments=seg)
    ordered = built["ordered"]

    # Recorded hops, re-matched here so the long ones the topology build drops are kept.
    xy = np.array([[n["lat"], n["lon"]] for n in ordered])
    hop_count = {}
    for s in seg.get("segments", []):
        ends = []
        for lat, lon in s["positions"]:
            d = np.array([T._haversine_m(lat, lon, p[0], p[1]) for p in xy])
            k = int(d.argmin())
            ends.append(k if d[k] <= MATCH_M else None)
        if None in ends or ends[0] == ends[1] or s["count"] < T.MIN_HOP_COUNT:
            continue
        pair = tuple(sorted(ends))
        hop_count[pair] = max(hop_count.get(pair, 0), int(s["count"]))
    measured = {tuple(sorted(p)): float(v) for p, v in built["measured_pair_snr"].items()}

    proven_nodes = {i for p in list(hop_count) + list(measured) for i in p}
    universe = [
        i for i, n in enumerate(ordered)
        if n["role"] != "CLIENT" and (n["active"] or i in proven_nodes)
    ]
    index = {i: k for k, i in enumerate(universe)}
    rows = []
    for a in range(len(universe)):
        for b in range(a + 1, len(universe)):
            i, j = universe[a], universe[b]
            ni, nj = ordered[i], ordered[j]
            d = T._haversine_m(ni["lat"], ni["lon"], nj["lat"], nj["lon"])
            if d < 1.0:
                continue
            pair = (i, j)
            if pair in measured:
                label, snr = 2, measured[pair]
            elif pair in hop_count:
                label, snr = 1, float("nan")
            else:
                label, snr = 0, float("nan")
            rows.append((a, b, d, label, snr, (ni["noise_dbm"] + nj["noise_dbm"]) / 2.0))
    a = np.array([r[0] for r in rows])
    b = np.array([r[1] for r in rows])
    dist = np.array([r[2] for r in rows])
    terrain = np.stack([
        terrain_table(dem, (ordered[universe[r[0]]]["lat"], ordered[universe[r[0]]]["lon"]),
                      (ordered[universe[r[1]]]["lat"], ordered[universe[r[1]]]["lon"]), r[2])
        for r in rows
    ])
    fspl = 20.0 * np.log10(dist) + 20.0 * np.log10(T.FREQ_HZ) - 147.55
    data = {
        "a": a, "b": b, "dist": dist, "fspl": fspl, "terrain": terrain,
        "label": np.array([r[3] for r in rows]), "snr": np.array([r[4] for r in rows]),
        "noise": np.array([r[5] for r in rows]),
        "archive": np.array([bool(ordered[i]["archive"]) for i in universe]),
        "universe": np.array(universe),
        "node_lat": np.array([ordered[i]["lat"] for i in universe]),
        "node_lon": np.array([ordered[i]["lon"] for i in universe]),
        "node_ground_m": dem.elevation(np.array([ordered[i]["lat"] for i in universe]),
                                       np.array([ordered[i]["lon"] for i in universe])),
        "nodes": len(universe),
        "inactive_with_evidence": sum(1 for i in universe if not ordered[i]["active"]),
        "measured_pairs": len(measured), "hop_pairs": len(hop_count),
    }
    return data


# ---- model -----------------------------------------------------------------------------------

# Parameter vector: c, clutter slope, log sigma, floor, logit eps, terrain scale, eps distance slope,
# then one gain per node.
NP = 7


def _lam(u):
    """phi(u) / Phi(u), stable."""
    return np.exp(-0.5 * u * u - 0.5 * math.log(2 * math.pi) - log_ndtr(u))


class Model:
    def __init__(self, data, mask, gains=True, terrain=True, heights=None, floor_db=-10.0,
                 eps_by_distance=False):
        self.floor_db = floor_db
        self.eps_by_distance = eps_by_distance
        self.d = data
        self.m = mask
        self.gains = gains
        self.terrain = terrain
        self.h = np.full(data["nodes"], int(np.argmin(abs(HEIGHTS_M - ROLE_HEIGHT_M))))
        if heights is not None:
            self.h = heights.copy()
        self.lg = np.log10(data["dist"] / 10000.0)

    def loss_terrain(self, idx=None):
        d = self.d
        if not self.terrain:
            return np.zeros(len(d["a"]) if idx is None else len(idx))
        sel = slice(None) if idx is None else idx
        return d["terrain"][sel][np.arange(len(d["a"][sel])), self.h[d["a"][sel]], self.h[d["b"][sel]]]

    def mu(self, p, idx=None):
        d = self.d
        sel = slice(None) if idx is None else idx
        g = p[NP:] if self.gains else np.zeros(d["nodes"])
        return (p[0] + g[d["a"][sel]] + g[d["b"][sel]] - d["fspl"][sel] - p[5] * self.loss_terrain(idx)
                - p[1] * self.lg[sel] - d["noise"][sel])

    def eps(self, p, sel=slice(None)):
        """Chance an audible pair is never recorded; may fall with distance (short pairs are
        usually siblings of the same upstream, so their copies are duplicates)."""
        return 1.0 / (1.0 + np.exp(-(p[4] + p[6] * self.lg[sel])))

    def pair_nll(self, p, idx):
        """Per-pair negative log-likelihood for a subset (used for height search)."""
        d = self.d
        mu = self.mu(p, idx)
        s = math.exp(p[2]); f = p[3]; eps = self.eps(p, idx)
        lab = d["label"][idx]; y = d["snr"][idx]
        out = np.zeros(len(idx))
        m2 = lab == 2
        cap = m2 & (y >= T.SNR_CAP_DB)
        unc = m2 & ~cap
        z = (y[unc] - mu[unc]) / s
        out[unc] = 0.5 * z * z + p[2] + 0.5 * math.log(2 * math.pi)
        out[cap] = -log_ndtr((mu[cap] - T.SNR_CAP_DB) / s)
        out[lab == 1] = -log_ndtr((mu[lab == 1] - f) / s)
        out[lab > 0] -= np.log(1.0 - eps[lab > 0])
        w = (f - mu[lab == 0]) / s
        out[lab == 0] = -np.log(ndtr(w) + eps[lab == 0] * ndtr(-w))
        return out

    def nll(self, p):
        d = self.d; m = self.m
        mu = self.mu(p)[m]
        s = math.exp(p[2]); f = p[3]
        eps = self.eps(p, m)
        lab = d["label"][m]; y = d["snr"][m]
        lg = self.lg[m]
        a = d["a"][m]; b = d["b"][m]
        total = 0.0
        dmu = np.zeros(len(mu))
        g_ls = 0.0; g_f = 0.0; g_e = 0.0

        m2 = lab == 2
        cap = m2 & (y >= T.SNR_CAP_DB)
        unc = m2 & ~cap
        z = (y[unc] - mu[unc]) / s
        total += np.sum(0.5 * z * z) + unc.sum() * (p[2] + 0.5 * math.log(2 * math.pi))
        dmu[unc] = -z / s
        g_ls += np.sum(1.0 - z * z)

        for sel, level in ((cap, T.SNR_CAP_DB), (lab == 1, None)):
            lv = f if level is None else level
            u = (mu[sel] - lv) / s
            total -= np.sum(log_ndtr(u))
            lam = _lam(u)
            dmu[sel] = -lam / s
            g_ls += np.sum(lam * u)
            if level is None:
                g_f += np.sum(lam / s)

        pv = lab > 0
        total -= np.sum(np.log(1.0 - eps[pv]))
        de = np.zeros(len(mu))  # d nll / d logit(eps) per pair
        de[pv] = eps[pv]
        sl = lab == 0
        w = (f - mu[sl]) / s
        Phi = ndtr(w); Q = ndtr(-w)
        es = eps[sl]
        prob = Phi + es * Q
        total -= np.sum(np.log(prob))
        phi = np.exp(-0.5 * w * w) / math.sqrt(2 * math.pi)
        dprob_dw = phi * (1.0 - es)
        dw = -dprob_dw / prob  # d nll / d w
        dmu[sl] = dw * (-1.0 / s)
        g_f += np.sum(dw / s)
        g_ls += np.sum(dw * (-w))
        de[sl] = (-Q / prob) * es * (1.0 - es)
        g_e = de.sum()
        grad_e1 = np.sum(de * lg)

        grad = np.zeros_like(p)
        grad[0] = dmu.sum()
        grad[1] = -np.sum(dmu * lg)
        grad[2] = g_ls
        grad[3] = g_f
        grad[4] = g_e
        grad[6] = grad_e1
        if self.terrain:
            grad[5] = -np.sum(dmu * self.loss_terrain()[m])
        if self.gains:
            gg = np.bincount(a, dmu, d["nodes"]) + np.bincount(b, dmu, d["nodes"])
            g = p[NP:]
            # Fixed weak prior: fitting tau jointly with the gains collapses to tau -> 0.
            tau = GAIN_PRIOR_SD_DB
            active = np.zeros(d["nodes"], bool); active[a] = True; active[b] = True
            total += np.sum(0.5 * (g[active] / tau) ** 2)
            grad[NP:] = gg + np.where(active, g / tau ** 2, 0.0)
        # Clutter slope is penalised towards zero: missing physics should have to fight for it.
        total += 0.5 * (p[1] / 6.0) ** 2
        grad[1] += p[1] / 36.0
        return total, grad

    def fit(self, p0=None, height_rounds=0):
        d = self.d
        p = np.zeros(NP + d["nodes"]) if p0 is None else p0.copy()
        if p0 is None:
            p[0] = NOMINAL_LEVEL_DB; p[2] = math.log(6.0); p[3] = self.floor_db; p[4] = -2.0; p[5] = 1.0
        bounds = [(None, None), (-30, 30), (math.log(0.5), math.log(30)), (self.floor_db, self.floor_db),
                  (-8.0, 3.0), (0.0, 2.0) if self.terrain else (1.0, 1.0),
                  (-10.0, 10.0) if self.eps_by_distance else (0.0, 0.0)] + [(-25, 25)] * d["nodes"]
        res = minimize(self.nll, p, jac=True, method="L-BFGS-B", bounds=bounds,
                       options={"maxiter": 3000})
        p = res.x
        train_nodes = np.zeros(d["nodes"], bool)
        train_nodes[d["a"][self.m]] = True; train_nodes[d["b"][self.m]] = True
        for _ in range(height_rounds):
            changed = 0
            for node in np.flatnonzero(train_nodes):
                idx = np.flatnonzero(self.m & ((d["a"] == node) | (d["b"] == node)))
                best, best_k = None, self.h[node]
                for k, h in enumerate(HEIGHTS_M):
                    self.h[node] = k
                    prior = 0.5 * (math.log(h / ROLE_HEIGHT_M) / HEIGHT_PRIOR_SD_LOG) ** 2
                    v = self.pair_nll(p, idx).sum() + prior
                    if best is None or v < best:
                        best, best_k = v, k
                changed += best_k != self.h[node]
                self.h[node] = best_k
            res = minimize(self.nll, p, jac=True, method="L-BFGS-B", bounds=bounds,
                           options={"maxiter": 3000})
            p = res.x
            if not changed:
                break
        self.p = p
        self.converged = bool(res.success)
        return p

    def p_audible(self, p, idx, zero_gain_nodes=None):
        q = p.copy()
        if zero_gain_nodes is not None and self.gains:
            q[NP:][zero_gain_nodes] = 0.0
        mu = self.mu(q, idx)
        return ndtr((mu - q[3]) / math.exp(q[2])), mu


# ---- evaluation ------------------------------------------------------------------------------


def node_fold(k):
    return int(hashlib.sha256(str(k).encode()).hexdigest(), 16) % FOLDS


def score(model, p, idx, held_nodes=None):
    d = model.d
    pa, mu = model.p_audible(p, idx, held_nodes)
    lab = d["label"][idx]
    eps = model.eps(p, idx)
    proven = lab > 0
    p_label = (1.0 - eps) * pa  # chance the pair shows up proven
    auc_pos = p_label[proven]; auc_neg = p_label[~proven]
    if len(auc_pos) and len(auc_neg):
        ranks = np.argsort(np.argsort(np.concatenate([auc_pos, auc_neg])))
        auc = (ranks[: len(auc_pos)].sum() - len(auc_pos) * (len(auc_pos) - 1) / 2) / (
            len(auc_pos) * len(auc_neg))
    else:
        auc = float("nan")
    m2 = (lab == 2) & (d["snr"][idx] < T.SNR_CAP_DB)
    resid = d["snr"][idx][m2] - mu[m2]
    return {
        "pairs": int(len(idx)), "proven": int(proven.sum()),
        "proven_predicted_audible": float(np.mean(pa[proven] > 0.5)) if proven.any() else None,
        "silent_predicted_inaudible": float(np.mean(pa[~proven] < 0.5)) if (~proven).any() else None,
        "brier": float(np.mean((p_label - proven) ** 2)),
        "auc": float(auc),
        "snr_resid_mean": float(resid.mean()) if len(resid) else None,
        "snr_resid_rms": float(np.sqrt(np.mean(resid ** 2))) if len(resid) else None,
        "snr_links": int(len(resid)),
    }


VARIANTS = {
    "distance-only": dict(gains=False, terrain=False, rounds=0, epsd=False),
    "gains": dict(gains=True, terrain=False, rounds=0, epsd=False),
    "gains+terrain@10m": dict(gains=True, terrain=True, rounds=0, epsd=False),
    "gains+terrain+heights": dict(gains=True, terrain=True, rounds=4, epsd=False),
    "distance-only, eps(d)": dict(gains=False, terrain=False, rounds=0, epsd=True),
    "gains+terrain+heights, eps(d)": dict(gains=True, terrain=True, rounds=4, epsd=True),
}


def summarise_params(model, p):
    d = model.d
    out = {
        "level_vs_nominal_db": float(p[0] - NOMINAL_LEVEL_DB),
        "clutter_db_per_decade": float(p[1]),
        "sigma_db": float(math.exp(p[2])),
        "floor_db": float(p[3]),
        "eps_unused_audible": float(1.0 / (1.0 + math.exp(-p[4]))),
        "eps_at_2_10_40_km": [float(1.0 / (1.0 + math.exp(-(p[4] + p[6] * math.log10(k / 10.0)))))
                              for k in (2.0, 10.0, 40.0)],
        "terrain_scale": float(p[5]) if model.terrain else None,
    }
    if model.gains:
        g = p[NP:]
        out["gain_prior_sd_db"] = GAIN_PRIOR_SD_DB
        out["gain_sd_db"] = float(np.std(g))
        out["gain_db_p05_p50_p95"] = [float(x) for x in np.percentile(g, [5, 50, 95])]
        out["gain_db_archives_mean"] = float(g[d["archive"]].mean())
    if model.terrain:
        h = HEIGHTS_M[model.h]
        out["height_m_counts"] = {str(int(k)): int((h == k).sum()) for k in HEIGHTS_M}
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", required=True)
    ap.add_argument("--cache", help="npz of the pair table, built once")
    ap.add_argument("--floor-db", type=float, default=-10.0,
                    help="decode floor, fixed: a free floor trades off against the level")
    args = ap.parse_args(argv)
    if args.cache and Path(args.cache).exists():
        z = np.load(args.cache, allow_pickle=True)
        data = {k: z[k] for k in z.files}
        for k in ("nodes", "inactive_with_evidence", "measured_pairs", "hop_pairs"):
            data[k] = int(data[k])
    else:
        data = load_pairs(Dem())
        if args.cache:
            np.savez_compressed(args.cache, **data)
    lab = data["label"]
    print(f"nodes {data['nodes']} (inactive but proven {data['inactive_with_evidence']}), "
          f"pairs {len(lab)}: measured {int((lab == 2).sum())}, hops {int((lab == 1).sum())}, "
          f"silent {int((lab == 0).sum())}", flush=True)
    long_hop = (lab > 0) & (data["dist"] > LONG_HOP_TEST_M)
    base = np.ones(len(lab), bool)
    report = {"counts": {"nodes": data["nodes"], "pairs": int(len(lab)),
                         "measured": int((lab == 2).sum()), "hops": int((lab == 1).sum()),
                         "silent": int((lab == 0).sum()), "long_hops_in_fit": int(long_hop.sum()),
                         "blocked_at_10m": float(np.mean(data["terrain"][:, 3, 3] > 6.0))},
              "variants": {}}
    folds = np.array([node_fold(k) for k in range(data["nodes"])])
    for name, v in VARIANTS.items():
        full = Model(data, base, v["gains"], v["terrain"], floor_db=args.floor_db, eps_by_distance=v["epsd"])
        p = full.fit(height_rounds=v["rounds"])
        entry = {"params": summarise_params(full, p), "converged": full.converged,
                 "in_sample": score(full, p, np.flatnonzero(base)),
                 "long_hops_audible": float(np.mean(full.p_audible(p, np.flatnonzero(long_hop))[0] > 0.5))
                 if long_hop.any() else None}
        cv = []
        for k in range(FOLDS):
            held = folds == k
            train = base & ~held[data["a"]] & ~held[data["b"]]
            test = np.flatnonzero(base & (held[data["a"]] | held[data["b"]]))
            m = Model(data, train, v["gains"], v["terrain"], floor_db=args.floor_db, eps_by_distance=v["epsd"])
            q = m.fit(height_rounds=v["rounds"])
            m.h[held] = int(np.argmin(abs(HEIGHTS_M - ROLE_HEIGHT_M)))
            cv.append(score(m, q, test, held_nodes=np.flatnonzero(held)))
        agg = {}
        for key in cv[0]:
            vals = [c[key] for c in cv if c[key] is not None]
            agg[key] = float(np.mean(vals)) if vals else None
        entry["held_out_nodes"] = agg
        report["variants"][name] = entry
        print(name, json.dumps(entry, indent=None), flush=True)
    Path(args.out).write_text(json.dumps(report, indent=1))


if __name__ == "__main__":
    sys.exit(main())
