"""Position freshness per origin and receiver pair, measured from the common position truth.

An origin is an opaque key (a node index or a replay position key); a fix is dated by when the
origin took it, not when it arrived. A suppressed repeat is not a failed delivery: it leaves the
held fix to age, and the age is what is measured. Right-censored values are counted, not dropped.
"""
import math

THRESHOLDS_S = (900, 3600, 21600, 86400)
CHECK_EVERY_S = 900.0
AGE_STEP_S = 900.0
AGE_BUCKETS = 193  # 15-minute steps to 48 h, the last bucket open-ended


def _quantile(counts, q, step):
    total = sum(counts)
    if not total:
        return None
    target = q * total
    seen = 0
    for index, count in enumerate(counts):
        seen += count
        if seen >= target:
            return (index + 1) * step
    return len(counts) * step


def _percentiles(values):
    if not values:
        return {"n": 0, "p50": None, "p90": None, "mean": None}
    values = sorted(values)
    pick = lambda q: values[min(len(values) - 1, int(math.ceil(q * len(values))) - 1)]
    return {"n": len(values), "p50": round(pick(0.5), 3), "p90": round(pick(0.9), 3),
            "mean": round(sum(values) / len(values), 3)}


class PositionFreshness:
    """Collects fixes, truth changes and periodic checks, and reports them per stratum.

    `receivers` is the eligible receiver population and `strata` maps a stratum name to the subset
    of receivers in it (for example the weakly connected ones), both fixed before the treatment.
    """

    def __init__(self, receivers, strata=None, check_every_s=CHECK_EVERY_S, thresholds_s=THRESHOLDS_S):
        self.receivers = sorted(set(receivers))
        self.strata = {"all": set(self.receivers)}
        for name, members in (strata or {}).items():
            if name == "all":
                raise ValueError("stratum name 'all' is reserved")
            self.strata[name] = set(members) & set(self.receivers)
        self.check_every_ms = float(check_every_s) * 1000.0
        self.thresholds_s = tuple(thresholds_s)
        self.measure_start_ms = None
        self.end_ms = None
        self.first_candidate_ms = {}
        self.fixes = {rx: {} for rx in self.receivers}
        self.cells = {rx: {} for rx in self.receivers}
        # Origins and receivers' state at the start of measurement: pairs already holding a fix.
        self.pre_existing = set()
        self.first_fix_ms = {}
        self.changes = []  # [key, time_ms, cell, {rx: first receipt ms}]
        self._changes_by_key = {}
        self.checks = 0
        self._young = {name: [0] * len(self.thresholds_s) for name in self.strata}
        self._missing = {name: 0 for name in self.strata}
        self._pair_checks = {name: 0 for name in self.strata}
        self._ages = {name: [0] * AGE_BUCKETS for name in self.strata}

    # ---- events --------------------------------------------------------------------------

    def on_truth(self, key, cell, now_ms, ordinal, changed):
        """The origin's truth stream moved one candidate on; `changed` when its cell is new."""
        self.first_candidate_ms.setdefault(key, now_ms)
        if changed and ordinal > 1:
            event = [key, now_ms, cell, {}]
            self.changes.append(event)
            self._changes_by_key.setdefault(key, []).append(event)

    def on_received(self, rx, key, cell, fix_ms, now_ms):
        """A position fix taken at `fix_ms` reached a receiver's application at `now_ms`."""
        if rx not in self.fixes or key == rx:
            return
        if fix_ms >= self.fixes[rx].get(key, -1.0):
            self.fixes[rx][key] = fix_ms
            self.cells[rx][key] = cell
        self.first_fix_ms.setdefault((rx, key), now_ms)
        for event in self._changes_by_key.get(key, ()):
            if fix_ms >= event[1] and rx not in event[3]:
                event[3][rx] = now_ms

    def start_measurement(self, now_ms):
        """From here observations count; fixes held now are the pre-existing ones."""
        self.measure_start_ms = now_ms
        self.pre_existing = {(rx, key) for rx, held in self.fixes.items() for key in held}
        self.changes_before = len(self.changes)

    def check(self, now_ms):
        """Age of every held fix, and the missing ones, at one check time."""
        self.checks += 1
        origins = [key for key, first in self.first_candidate_ms.items() if first <= now_ms]
        for name, members in self.strata.items():
            held_total = 0
            for rx in members:
                held = self.fixes[rx]
                for key, fix in held.items():
                    age_s = (now_ms - fix) / 1000.0
                    held_total += 1
                    for i, limit in enumerate(self.thresholds_s):
                        if age_s < limit:
                            self._young[name][i] += 1
                    self._ages[name][min(AGE_BUCKETS - 1, int(age_s // AGE_STEP_S))] += 1
            pairs = sum(1 for rx in members for key in origins if key != rx)
            self._pair_checks[name] += pairs
            self._missing[name] += max(0, pairs - held_total)

    def finish(self, now_ms):
        self.end_ms = now_ms

    # ---- report --------------------------------------------------------------------------

    def _stratum(self, name):
        members = self.strata[name]
        start = self.measure_start_ms or 0.0
        end = self.end_ms if self.end_ms is not None else start
        origins = list(self.first_candidate_ms)
        pairs = [(rx, key) for rx in members for key in origins if key != rx]
        pre = [p for p in pairs if p in self.pre_existing]
        joined, never, delays = [], 0, []
        for pair in pairs:
            if pair in self.pre_existing:
                continue
            first = self.first_fix_ms.get(pair)
            if first is None or first < start:
                never += 1
                continue
            joined.append(pair)
            delays.append((first - max(start, self.first_candidate_ms[pair[1]])) / 1000.0)
        change_delays, censored, pair_events = [], 0, 0
        for key, when, _cell, got in self.changes:
            if when < start:
                continue
            for rx in members:
                if rx == key:
                    continue
                pair_events += 1
                at = got.get(rx)
                if at is None:
                    censored += 1
                else:
                    change_delays.append((at - when) / 1000.0)
        checks = self._pair_checks[name]
        total = checks or 1
        return {
            "pairs": len(pairs),
            "pairs_pre_existing": len(pre),
            "pairs_joined": len(joined),
            "pairs_never_reached": never,
            "never_reached_share": round(never / len(pairs), 6) if pairs else None,
            "first_fix_delay_s": _percentiles(delays),
            "pair_checks": checks,
            "missing_fix_share": round(self._missing[name] / total, 6) if checks else None,
            "young_share": {str(limit): (round(self._young[name][i] / total, 6) if checks else None)
                            for i, limit in enumerate(self.thresholds_s)},
            "age_s": {"p50": _quantile(self._ages[name], 0.5, AGE_STEP_S),
                      "p90": _quantile(self._ages[name], 0.9, AGE_STEP_S)},
            "changes": {"events": sum(1 for c in self.changes if c[1] >= start),
                        "pair_events": pair_events, "delivered": len(change_delays),
                        "censored": censored, "delay_s": _percentiles(change_delays)},
        }

    def report(self):
        return {
            "check_every_s": self.check_every_ms / 1000.0,
            "thresholds_s": list(self.thresholds_s),
            "checks": self.checks,
            "measure_start_ms": self.measure_start_ms,
            "end_ms": self.end_ms,
            "origins": len(self.first_candidate_ms),
            "receivers": len(self.receivers),
            "strata": {name: self._stratum(name) for name in self.strata},
        }


def check_common_boundary(rows):
    """Every arm of one world, lead and seed must reach the treatment boundary in one state.

    `rows` are dicts with `world`, `lead`, `seed` and the boundary `digest`; raises on a mismatch.
    """
    seen = {}
    for row in rows:
        if not row.get("digest"):
            raise ValueError("a run has no boundary digest")
        group = (row["world"], row["lead"], row["seed"])
        if seen.setdefault(group, row["digest"]) != row["digest"]:
            raise ValueError(f"arms of {group} reached the boundary in different states")
    return len(seen)
