"""ITM loss tables for every pair in a pairfit table, with the Meshtastic Site Planner's engine.

The engine is SPLAT!'s classic ITM, `point_to_point_ITM` in `itwom3.0.cpp`, the function the
Meshtastic Site Planner runs (meshtastic/meshtastic-site-planner, `engine/driver.cpp`). Build it as a
shared library with a C entry point `itm_p2p` (see `--help`) and pass its path. Profiles come from
the same 1-arcsecond SRTM tiles and the same sampling as the knife-edge tables. As in the planner, a
uniform clutter height is added to every interior profile point and not to the ends.

Per pair the output holds the median loss on the antenna-height grid, and, at 10 m both ends, the
shift from the median to each time quantile: how much better the path is for that fraction of time.
"""

import argparse
import ctypes
import math
import sys
import time
from pathlib import Path

import numpy as np

from . import topology_real as T
from .pairfit import HEIGHTS_M, PROFILE_MAX_SAMPLES, PROFILE_STEP_M, Dem

# The planner's defaults (src/store.ts): ground, refractivity, vertical polarisation, 1 m clutter.
PLANNER = {"eps": 15.0, "sgm": 0.005, "ns": 301.0, "pol": 1, "clutter_m": 1.0}
CLIMATES = {"continental_temperate": 5, "maritime_temperate_land": 6, "maritime_temperate_sea": 7}
TIME_QUANTILES = (0.01, 0.1, 0.5)
REF_H = int(np.argmin(abs(HEIGHTS_M - 10.0)))

BUILD = (
    "g++ -O2 -fPIC -shared -w -o libitm.so itm_wrap.cpp <site-planner>/splat/itwom3.0.cpp, where "
    "itm_wrap.cpp defines extern \"C\" double itm_p2p(double *elev, double tht_m, double rht_m, "
    "double eps, double sgm, double ns, double frq_mhz, int climate, int pol, double conf, "
    "double rel, int *err) calling point_to_point_ITM"
)


class Itm:
    def __init__(self, lib_path):
        lib = ctypes.CDLL(str(lib_path))
        lib.itm_p2p.restype = ctypes.c_double
        lib.itm_p2p.argtypes = ([ctypes.POINTER(ctypes.c_double)] + [ctypes.c_double] * 6
                                + [ctypes.c_int] * 2 + [ctypes.c_double] * 2 + [ctypes.POINTER(ctypes.c_int)])
        self.lib = lib

    def loss(self, elev, h1, h2, climate, conf=0.5, rel=0.5):
        err = ctypes.c_int()
        value = self.lib.itm_p2p(elev.ctypes.data_as(ctypes.POINTER(ctypes.c_double)), h1, h2,
                                 PLANNER["eps"], PLANNER["sgm"], PLANNER["ns"], T.FREQ_HZ / 1e6,
                                 climate, PLANNER["pol"], conf, rel, ctypes.byref(err))
        return value, err.value


def profile(dem, a, b, distance_m, clutter_m):
    """ITM's elev[] array: points - 1, spacing, then ground heights with clutter inside the path."""
    n = int(min(PROFILE_MAX_SAMPLES, max(16, distance_m // PROFILE_STEP_M)))
    f = np.arange(0, n + 1) / n
    ground = dem.elevation(a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f)
    ground[1:-1] += clutter_m
    return np.concatenate([[n, distance_m / n], ground]).astype(float)


def build(pairs_npz, lib_path, climates, out, clutter_m=PLANNER["clutter_m"]):
    from .pairfit import load_pairs  # noqa: F401  (documents where the pair table comes from)

    z = np.load(pairs_npz, allow_pickle=True)
    lat, lon = z["node_lat"], z["node_lon"]
    a, b, dist = z["a"], z["b"], z["dist"]
    M = len(a)
    engine = Itm(lib_path)
    dem = Dem()
    result = {}
    for name in climates:
        code = CLIMATES[name]
        median = np.zeros((M, len(HEIGHTS_M), len(HEIGHTS_M)))
        shift = np.zeros((M, len(TIME_QUANTILES)))
        errors = np.zeros(M, int)
        t = time.time()
        for r in range(M):
            elev = profile(dem, (lat[a[r]], lon[a[r]]), (lat[b[r]], lon[b[r]]), dist[r], clutter_m)
            for i, hi in enumerate(HEIGHTS_M):
                for j, hj in enumerate(HEIGHTS_M[i:], start=i):
                    v, e = engine.loss(elev, hi, hj, code)
                    median[r, i, j] = v
                    errors[r] = max(errors[r], e)
            # ITM is reciprocal for the median; mirror the triangle rather than recompute it.
            iu = np.triu_indices(len(HEIGHTS_M), 1)
            median[r][(iu[1], iu[0])] = median[r][iu]
            ref = median[r, REF_H, REF_H]
            for q, rel in enumerate(TIME_QUANTILES):
                v, _ = engine.loss(elev, HEIGHTS_M[REF_H], HEIGHTS_M[REF_H], code, rel=rel)
                shift[r, q] = ref - v
            if r % 2000 == 0:
                print(f"{name}: {r}/{M} pairs, {time.time() - t:.0f} s", flush=True)
        result[f"itm_median_{name}"] = median
        result[f"itm_shift_{name}"] = shift
        result[f"itm_errors_{name}"] = errors
        print(f"{name}: done in {time.time() - t:.0f} s; error codes {np.bincount(errors).tolist()}", flush=True)
    result["itm_time_quantiles"] = np.array(TIME_QUANTILES)
    result["itm_heights_m"] = HEIGHTS_M
    result["itm_clutter_m"] = np.array(clutter_m)
    np.savez_compressed(out, **result)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, epilog="Build: " + BUILD)
    ap.add_argument("--pairs", required=True, help="a pairfit pair table (.npz, with node_lat/node_lon)")
    ap.add_argument("--lib", required=True, help="the ITM shared library")
    ap.add_argument("--climate", action="append", choices=sorted(CLIMATES))
    ap.add_argument("--clutter-m", type=float, default=PLANNER["clutter_m"],
                    help="uniform clutter height on the interior profile (planner default 1 m)")
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    build(args.pairs, args.lib, args.climate or ["continental_temperate"], args.out, args.clutter_m)


if __name__ == "__main__":
    sys.exit(main())
