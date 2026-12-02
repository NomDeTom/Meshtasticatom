"""The firmware's hole ledger, transcribed from SfppHoleLedger.{h,cpp}.

One entry per missing object, keyed by root and short ID. Adverts and listings only add holes or
sources; the ledger alone hands out due requests. This module takes the clock as an argument so a
test can drive it without the mesh.
"""

import random

BASE_BACKOFF_MS = 30 * 1000
MAX_BACKOFF_MS = 2 * 60 * 60 * 1000
DEFAULT_CAPACITY = 256
PEER_REQUESTS_PER_WINDOW = 12
PEER_WINDOW_MS = 10 * 60 * 1000
STRIKE_DECAY_MS = 60 * 60 * 1000
DEMOTE_STRIKES = 2
MAX_SOURCES_PER_HOLE = 8

OPEN = "open"
IN_FLIGHT = "in_flight"
QUARANTINED = "quarantined"

TIME_BASIS_EPOCH = "epoch"


def _wall_for_mono(mono_ms, now_mono_ms, now_wall_s):
    """SfppStoreHoles.cpp's wallForMono: sub-second deltas truncate toward zero."""
    delta_ms = int(mono_ms) - int(now_mono_ms)
    delta_s = delta_ms // 1000 if delta_ms >= 0 else -((-delta_ms) // 1000)
    return int(now_wall_s) + delta_s


def _mono_for_wall(wall_s, now_mono_ms, now_wall_s):
    """SfppStoreHoles.cpp's monoForWall, clamped to the 32-bit millis range."""
    delta_s = int(wall_s) - int(now_wall_s)
    mono = int(now_mono_ms) + delta_s * 1000
    if mono <= 0:
        return 0
    if mono >= 0xFFFFFFFF:
        return 0xFFFFFFFF
    return mono


def _record_for(hole):
    return {
        "root": hole.root,
        "sid": hole.sid,
        "first_seen_ms": hole.first_seen_ms,
        "age_at_seen_s": hole.age_at_seen_s,
        "sources": [dict(row) for row in hole.sources],
        "attempts": hole.attempts,
        "next_retry_ms": hole.next_retry_ms,
        "state": hole.state,
        "in_flight_peer": hole.in_flight_peer,
        "revived": hole.revived,
    }


class LedgerStore:
    """The persisted hole table: a hole and its sources are one record.

    save_hole writes the record as a transaction. A failed write rolls back to the previous record
    instead of leaving half a hole behind, as SfppStore::saveHole does.
    """

    def __init__(self):
        self.rows = {}
        self.last_epoch = 0
        self.fail_save = False
        self.saves = 0

    def save_hole(self, record, now_mono_ms, now_wall_s, time_basis):
        # A clockless archive never writes a hole; only good epoch time persists one.
        if int(now_wall_s) == 0 or time_basis != TIME_BASIS_EPOCH:
            return False
        key = (bytes(record["root"]), int(record["sid"]))
        staged = dict(self.rows)
        staged[key] = {
            "first_seen_wall_s": _wall_for_mono(
                record["first_seen_ms"], now_mono_ms, now_wall_s
            ),
            "age_at_seen_s": int(record["age_at_seen_s"]),
            "attempts": int(record["attempts"]),
            "next_retry_wall_s": _wall_for_mono(
                record["next_retry_ms"], now_mono_ms, now_wall_s
            ),
            "state": record["state"],
            "in_flight_peer": int(record["in_flight_peer"] or 0),
            "revived": bool(record["revived"]),
            "sources": [
                {
                    "peer": int(row["peer"]),
                    "attempts": int(row["attempts"]),
                    "struck": bool(row["struck"]),
                }
                for row in record["sources"]
            ],
        }
        if self.fail_save:
            self.fail_save = False
            return False  # rolled back: self.rows is untouched
        self.rows = staged
        self.last_epoch = int(now_wall_s)
        self.saves += 1
        return True

    def drop_hole(self, root, sid):
        self.rows.pop((bytes(root), int(sid)), None)

    def load_holes(self, now_mono_ms, now_wall_s, now_uptime_s):
        if int(now_wall_s) == 0:
            # A clockless boot dates the rows from the last epoch this store saw, as the
            # settled set does. No reference at all means start empty.
            if self.last_epoch == 0:
                return []
            now_wall_s = min(0xFFFFFFFF, self.last_epoch + int(now_uptime_s))
        out = []
        for (root, sid), row in self.rows.items():
            first_seen_ms = _mono_for_wall(
                row["first_seen_wall_s"], now_mono_ms, now_wall_s
            )
            # A stamp from the future belongs to the past: clamp rather than age backwards.
            if first_seen_ms > now_mono_ms:
                first_seen_ms = int(now_mono_ms)
            out.append(
                {
                    "root": root,
                    "sid": sid,
                    "first_seen_ms": first_seen_ms,
                    "age_at_seen_s": int(row["age_at_seen_s"]),
                    "attempts": int(row["attempts"]),
                    "next_retry_ms": _mono_for_wall(
                        row["next_retry_wall_s"], now_mono_ms, now_wall_s
                    ),
                    "state": row["state"],
                    "in_flight_peer": row["in_flight_peer"],
                    "revived": row["revived"],
                    "sources": [dict(source) for source in row["sources"]],
                }
            )
        return out


class Hole:
    def __init__(self, root, sid, first_seen_ms, age_at_seen_s):
        self.root = root
        self.sid = sid
        # The object's hash once known; the firmware keys only on the short ID.
        self.hash = None
        self.first_seen_ms = first_seen_ms
        self.age_at_seen_s = age_at_seen_s
        self.sources = []
        self.attempts = 0
        self.next_retry_ms = first_seen_ms
        self.state = OPEN
        self.in_flight_peer = None
        self.revived = False

    def source(self, peer):
        for row in self.sources:
            if row["peer"] == peer:
                return row
        return None

    def age_s(self, now_ms):
        elapsed = (now_ms - self.first_seen_ms) // 1000 if now_ms > self.first_seen_ms else 0
        return self.age_at_seen_s + elapsed


class PeerRecord:
    """One peer's request budget and strikes, from SfppHoleLedger's PeerRecord."""

    def __init__(self, peer):
        self.peer = peer
        self.strikes = 0
        self.last_strike_ms = 0
        self.window_start_ms = 0
        self.window_set = False
        self.used = 0
        self.loss_percent = 0
        self.rated = False
        self.samples = 0
        self.demoted = False


class HoleLedger:
    def __init__(
        self,
        capacity=DEFAULT_CAPACITY,
        base_backoff_ms=BASE_BACKOFF_MS,
        max_backoff_ms=MAX_BACKOFF_MS,
        mvp=False,
        retry_jitter=False,
        jitter_rng=None,
    ):
        self.capacity = capacity
        self.base_backoff_ms = base_backoff_ms
        self.max_backoff_ms = max_backoff_ms
        # The peer budget, loss ranking and strike decay are firmware behaviour the MVP preset
        # turns on; a ledger run without it keeps the original scheduling.
        self.mvp = mvp
        self.retry_jitter = bool(retry_jitter)
        self.jitter_rng = jitter_rng if jitter_rng is not None else random.Random(1)
        self.jitter_draws = 0
        self.holes = []
        self.peers = []
        self.store = None
        self.now_mono_ms = 0
        self.now_wall_s = 0
        self.time_basis = TIME_BASIS_EPOCH
        self.now_uptime_s = 0

    def attach_store(
        self, store, now_mono_ms, now_wall_s=0, time_basis=TIME_BASIS_EPOCH,
        now_uptime_s=0,
    ):
        """Attach the archive's hole table and restore what it saved."""
        self.store = store
        self.now_mono_ms = int(now_mono_ms)
        self.now_wall_s = int(now_wall_s)
        self.time_basis = time_basis
        self.now_uptime_s = int(now_uptime_s)
        self._load_stored_holes()

    def set_clock(self, now_mono_ms, now_wall_s=None, time_basis=None, now_uptime_s=None):
        self.now_mono_ms = int(now_mono_ms)
        if now_wall_s is not None:
            self.now_wall_s = int(now_wall_s)
        if time_basis is not None:
            self.time_basis = time_basis
        if now_uptime_s is not None:
            self.now_uptime_s = int(now_uptime_s)

    def _persist_hole(self, hole, now_ms):
        if self.store is None:
            return
        self.store.save_hole(
            _record_for(hole), now_ms, self.now_wall_s, self.time_basis
        )

    def _drop_stored_hole(self, hole):
        if self.store is not None:
            self.store.drop_hole(hole.root, hole.sid)

    def _load_stored_holes(self):
        if self.store is None:
            return
        for record in self.store.load_holes(
            self.now_mono_ms, self.now_wall_s, self.now_uptime_s
        ):
            if len(self.holes) >= self.capacity:
                break
            hole = Hole(
                record["root"],
                record["sid"],
                record["first_seen_ms"],
                record["age_at_seen_s"],
            )
            hole.sources = [dict(row) for row in record["sources"]]
            hole.attempts = record["attempts"]
            hole.next_retry_ms = record["next_retry_ms"]
            if record["state"] == IN_FLIGHT:
                # An in-flight request does not outlive the process that sent it.
                hole.state = OPEN
                hole.in_flight_peer = None
            else:
                hole.state = record["state"]
                hole.in_flight_peer = record["in_flight_peer"] or None
            hole.revived = record["revived"]
            self.holes.append(hole)

    def _find(self, root, sid):
        for hole in self.holes:
            if hole.sid == sid and hole.root == root:
                return hole
        return None

    def find(self, root, sid):
        return self._find(root, sid)

    def size(self):
        return len(self.holes)

    def backoff_ms(self, attempts):
        """The firmware's doubling delay, jittered inside [base, max] when the arm asks for it."""
        delay = self.base_backoff_ms
        i = 1
        while i < attempts and delay < self.max_backoff_ms:
            delay = (
                self.max_backoff_ms
                if delay > self.max_backoff_ms // 2
                else delay * 2
            )
            i += 1
        delay = min(delay, self.max_backoff_ms)
        if not self.retry_jitter or delay == 0:
            return delay
        span = delay // 4
        offset = self.jitter_rng.randrange(2 * span + 1)
        self.jitter_draws += 1
        return max(self.base_backoff_ms, min(self.max_backoff_ms, delay + offset - span))

    def _peer_record(self, peer):
        for record in self.peers:
            if record.peer == peer:
                return record
        if len(self.peers) >= self.capacity and self.peers:
            # Keep a spent budget and a demotion when another record can go.
            def rank(record):
                return (
                    (2 if record.window_set and record.used > 0 else 0)
                    + (1 if record.demoted else 0)
                )

            victim = self.peers[0]
            for record in self.peers[1:]:
                here, best = rank(record), rank(victim)
                if here < best or (
                    here == best and record.last_strike_ms < victim.last_strike_ms
                ):
                    victim = record
            self.peers.remove(victim)
        record = PeerRecord(peer)
        self.peers.append(record)
        return record

    def _find_peer(self, peer):
        for record in self.peers:
            if record.peer == peer:
                return record
        return None

    def decayed_strikes(self, peer, now_ms):
        """Strikes left after whole hours since the last one; the fraction is kept."""
        record = self._find_peer(peer)
        if record is None or record.strikes == 0:
            return 0
        decayed = int((now_ms - record.last_strike_ms) // STRIKE_DECAY_MS)
        return record.strikes - decayed if record.strikes > decayed else 0

    def note_peer_strike(self, peer, now_ms):
        record = self._peer_record(peer)
        decayed = (
            0
            if record.strikes == 0
            else int((now_ms - record.last_strike_ms) // STRIKE_DECAY_MS)
        )
        left = record.strikes - decayed if record.strikes > decayed else 0
        if left == 0:
            record.last_strike_ms = now_ms
            record.strikes = 1
        else:
            # Keep the fractional hour so the next decay is exact.
            record.last_strike_ms += decayed * STRIKE_DECAY_MS
            record.strikes = min(0xFFFF, int(left) + 1)
        record.demoted = record.strikes >= DEMOTE_STRIKES

    def peer_budget_left(self, peer, now_ms):
        record = self._find_peer(peer)
        if record is None:
            return PEER_REQUESTS_PER_WINDOW
        strikes = int(self.decayed_strikes(peer, now_ms))
        budget = max(1, PEER_REQUESTS_PER_WINDOW >> min(strikes, 3))
        window_open = (
            record.window_set
            and now_ms < record.window_start_ms + PEER_WINDOW_MS
        )
        used = record.used if window_open else 0
        return 0 if used >= budget else budget - used

    def peer_ready_at(self, peer, now_ms):
        if self.peer_budget_left(peer, now_ms) > 0:
            return now_ms
        return self._find_peer(peer).window_start_ms + PEER_WINDOW_MS

    def charge_peer(self, peer, now_ms):
        """One request went on air: it spends one of the peer's window budget."""
        record = self._peer_record(peer)
        if (
            not record.window_set
            or now_ms >= record.window_start_ms + PEER_WINDOW_MS
        ):
            record.window_start_ms = now_ms
            record.window_set = True
            record.used = 0
        if record.used < 0xFF:
            record.used += 1

    def set_peer_loss(self, peer, loss_percent, rated, samples=0):
        record = self._peer_record(peer)
        record.loss_percent = min(100, loss_percent)
        record.rated = rated
        record.samples = samples

    def note_peer_served(self, peer):
        """A successful exchange: the peer is serving again and leaves the demoted rank."""
        record = self._find_peer(peer)
        if record is not None:
            record.demoted = False

    def is_demoted(self, peer, now_ms):
        record = self._find_peer(peer)
        return (
            record is not None
            and record.demoted
            and self.decayed_strikes(peer, now_ms) >= DEMOTE_STRIKES
        )

    def ranked_loss(self, peer, now_ms):
        if self.is_demoted(peer, now_ms):
            return 101  # below every measured loss
        record = self._find_peer(peer)
        return record.loss_percent if record is not None and record.rated else 50

    def ranked_samples(self, peer):
        record = self._find_peer(peer)
        return 0 if record is None else record.samples

    def _evict_one(self, now_ms):
        def oldest(state):
            best = None
            for hole in self.holes:
                if hole.state != state:
                    continue
                if best is None or hole.age_s(now_ms) > best.age_s(now_ms):
                    best = hole
            return best

        victim = oldest(QUARANTINED)
        if victim is None:
            victim = oldest(OPEN)
        if victim is None:
            return False
        self._drop_stored_hole(victim)
        self.holes.remove(victim)
        return True

    def note_hole(self, root, sid, source, age_s, now_ms, delay_ms=0):
        """Add a missing object, or add a source to one. Never resets a backoff."""
        hole = self._find(root, sid)
        if hole is None:
            if len(self.holes) >= self.capacity and not self._evict_one(now_ms):
                return False
            hole = Hole(root, sid, now_ms, int(age_s))
            hole.next_retry_ms = now_ms + delay_ms
            self.holes.append(hole)
        if hole.source(source) is not None:
            return True
        if len(hole.sources) >= MAX_SOURCES_PER_HOLE:
            return True  # a spoofed sender cannot grow the list without bound
        hole.sources.append({"peer": source, "attempts": 0, "struck": False})
        if hole.state == QUARANTINED and not hole.revived:
            # One more attempt, at the same backoff rather than a reset.
            hole.state = OPEN
            hole.revived = True
            hole.next_retry_ms = now_ms + self.backoff_ms(hole.attempts)
        self._persist_hole(hole, now_ms)
        return True

    def next_due(self, now_ms):
        """The oldest due hole whose source has budget; marks it in flight.

        A hole whose unstruck sources are all out of budget waits; it is not quarantined. Only a
        hole with no unstruck source is quarantined.
        """
        skipped = []
        while True:
            due = None
            for hole in self.holes:
                if (
                    hole.state != OPEN
                    or hole.next_retry_ms > now_ms
                    or any(hole is other for other in skipped)
                ):
                    continue
                if due is None or hole.age_s(now_ms) > due.age_s(now_ms):
                    due = hole
            if due is None:
                return None
            unstruck = [row for row in due.sources if not row["struck"]]
            if not unstruck:
                due.state = QUARANTINED
                self._persist_hole(due, now_ms)
                return None
            affordable = [
                row
                for row in unstruck
                if self.peer_budget_left(row["peer"], now_ms) > 0
            ]
            if not affordable:
                skipped.append(due)
                continue
            source = affordable[0]
            for row in affordable[1:]:
                loss = self.ranked_loss(row["peer"], now_ms)
                best_loss = self.ranked_loss(source["peer"], now_ms)
                samples = self.ranked_samples(row["peer"])
                best_samples = self.ranked_samples(source["peer"])
                better = loss < best_loss or (
                    loss == best_loss
                    and (
                        samples > best_samples
                        or (
                            samples == best_samples
                            and row["attempts"] < source["attempts"]
                        )
                    )
                )
                if better:
                    source = row
            source["attempts"] += 1
            due.attempts += 1
            due.state = IN_FLIGHT
            due.in_flight_peer = source["peer"]
            self._persist_hole(due, now_ms)
            return {"root": due.root, "sid": due.sid, "peer": source["peer"]}

    def next_due_from(self, root, peer, now_ms):
        """The oldest due object hole this peer can be asked for, grouped into the same request."""
        due = None
        for hole in self.holes:
            if (
                hole.state != OPEN
                or hole.sid == 0
                or hole.root != root
                or hole.next_retry_ms > now_ms
            ):
                continue
            row = hole.source(peer)
            if row is None or row["struck"]:
                continue
            if due is None or hole.age_s(now_ms) > due.age_s(now_ms):
                due = hole
        if due is None:
            return None
        row = due.source(peer)
        row["attempts"] += 1
        due.attempts += 1
        due.state = IN_FLIGHT
        due.in_flight_peer = peer
        self._persist_hole(due, now_ms)
        return {"root": due.root, "sid": due.sid, "peer": peer}

    def release(self, root, sid):
        """The request never went out: the hole is due again and the attempt is not counted."""
        hole = self._find(root, sid)
        if hole is None or hole.state != IN_FLIGHT:
            return
        row = hole.source(hole.in_flight_peer)
        if row is not None and row["attempts"] > 0:
            row["attempts"] -= 1
        if hole.attempts > 0:
            hole.attempts -= 1
        hole.state = OPEN
        hole.in_flight_peer = None

    def filled(self, root, sid):
        hole = self._find(root, sid)
        if hole is not None:
            self._drop_stored_hole(hole)
            self.holes.remove(hole)

    def failed(self, root, sid, now_ms):
        hole = self._find(root, sid)
        if hole is None or hole.state != IN_FLIGHT:
            return
        peer = hole.in_flight_peer
        hole.state = OPEN
        hole.in_flight_peer = None
        record = self._find_peer(peer)
        loss = record.loss_percent if record is not None and record.rated else 0
        scaled = self.backoff_ms(hole.attempts) * (100 + loss) // 100
        hole.next_retry_ms = now_ms + min(scaled, self.max_backoff_ms)
        asked = hole.source(peer)
        other_left = any(
            row["peer"] != peer and not row["struck"] for row in hole.sources
        )
        if asked is not None and asked["attempts"] >= 2 and other_left:
            asked["struck"] = True
            if self.mvp:
                self.note_peer_strike(peer, now_ms)
        self._persist_hole(hole, now_ms)

    def strike(self, root, sid, peer, now_ms, against_peer=True):
        hole = self._find(root, sid)
        if hole is None:
            return
        any_left = False
        for row in hole.sources:
            if row["peer"] == peer and not row["struck"]:
                row["struck"] = True
                if self.mvp and against_peer:
                    self.note_peer_strike(peer, now_ms)
            any_left = any_left or not row["struck"]
        if hole.state == IN_FLIGHT and hole.in_flight_peer == peer:
            hole.state = OPEN
            hole.in_flight_peer = None
            hole.next_retry_ms = now_ms + self.backoff_ms(hole.attempts)
        if not any_left and hole.state != IN_FLIGHT:
            hole.state = QUARANTINED
            hole.next_retry_ms = now_ms + self.max_backoff_ms
        self._persist_hole(hole, now_ms)

    def quarantined(self, root, sid):
        hole = self._find(root, sid)
        return hole is not None and hole.state == QUARANTINED

    def collect_quarantined(self, now_ms):
        """Every quarantined object hole, for the store to settle against a peer's advert."""
        out = []
        for hole in self.holes:
            if hole.state != QUARANTINED or hole.sid == 0:
                continue
            out.append(
                {
                    "root": hole.root,
                    "sid": hole.sid,
                    "peer": hole.sources[0]["peer"] if hole.sources else 0,
                    "age_s": hole.age_s(now_ms),
                }
            )
        return out

    def sources_for(self, root, sid):
        hole = self._find(root, sid)
        if hole is None:
            return []
        return [row["peer"] for row in hole.sources]

    def quarantine(self, root, sid, now_ms):
        """Quarantine a hole directly (a collision probe whose checksum still differs)."""
        hole = self._find(root, sid)
        if hole is None:
            return
        hole.state = QUARANTINED
        hole.in_flight_peer = None
        hole.next_retry_ms = now_ms + self.max_backoff_ms
        self._persist_hole(hole, now_ms)

    def defer(self, root, sid, now_ms, delay_ms):
        """Reopen a due hole without counting the attempt (a listing cooldown defers it)."""
        hole = self._find(root, sid)
        if hole is None:
            return
        if hole.state == IN_FLIGHT:
            hole.attempts = max(0, hole.attempts - 1)
            row = hole.source(hole.in_flight_peer)
            if row is not None:
                row["attempts"] = max(0, row["attempts"] - 1)
        hole.state = OPEN
        hole.in_flight_peer = None
        hole.next_retry_ms = now_ms + delay_ms
        self._persist_hole(hole, now_ms)

    def has_holes_from(self, root, peer):
        """Whether this peer is an unstruck source of an open or in-flight hole."""
        for hole in self.holes:
            if hole.state == QUARANTINED:
                continue
            for row in hole.sources:
                if row["peer"] == peer and not row["struck"]:
                    return True
        return False

    def expire(self, now_ms, window_s):
        kept = []
        for hole in self.holes:
            if hole.age_s(now_ms) <= window_s:
                kept.append(hole)
            else:
                self._drop_stored_hole(hole)
        self.holes[:] = kept

    def note_hash(self, root, sid, message_hash):
        hole = self._find(root, sid)
        if hole is not None:
            hole.hash = message_hash

    def find_by_hash(self, message_hash):
        for hole in self.holes:
            if hole.hash == message_hash:
                return hole
        return None
