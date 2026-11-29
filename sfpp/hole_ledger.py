"""The firmware's hole ledger, transcribed from SfppHoleLedger.{h,cpp}.

One entry per missing object, keyed by root and short ID. Adverts and listings only add holes or
sources; the ledger alone hands out due requests. This module takes the clock as an argument so a
test can drive it without the mesh.
"""

BASE_BACKOFF_MS = 30 * 1000
MAX_BACKOFF_MS = 2 * 60 * 60 * 1000
DEFAULT_CAPACITY = 256

OPEN = "open"
IN_FLIGHT = "in_flight"
QUARANTINED = "quarantined"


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
        return self.age_at_seen_s + (now_ms - self.first_seen_ms) // 1000


class HoleLedger:
    def __init__(
        self,
        capacity=DEFAULT_CAPACITY,
        base_backoff_ms=BASE_BACKOFF_MS,
        max_backoff_ms=MAX_BACKOFF_MS,
    ):
        self.capacity = capacity
        self.base_backoff_ms = base_backoff_ms
        self.max_backoff_ms = max_backoff_ms
        self.holes = []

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
        """The firmware's doubling delay: base at one attempt, capped at the maximum."""
        delay = self.base_backoff_ms
        i = 1
        while i < attempts and delay < self.max_backoff_ms:
            delay = (
                self.max_backoff_ms
                if delay > self.max_backoff_ms // 2
                else delay * 2
            )
            i += 1
        return min(delay, self.max_backoff_ms)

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
        hole.sources.append({"peer": source, "attempts": 0, "struck": False})
        if hole.state == QUARANTINED and not hole.revived:
            # One more attempt, at the same backoff rather than a reset.
            hole.state = OPEN
            hole.revived = True
            hole.next_retry_ms = now_ms + self.backoff_ms(hole.attempts)
        return True

    def next_due(self, now_ms):
        """The oldest open hole that is due, and the source asked least; marks it in flight."""
        due = None
        for hole in self.holes:
            if hole.state != OPEN or hole.next_retry_ms > now_ms:
                continue
            if due is None or hole.age_s(now_ms) > due.age_s(now_ms):
                due = hole
        if due is None:
            return None
        source = None
        for row in due.sources:
            if row["struck"]:
                continue
            if source is None or row["attempts"] < source["attempts"]:
                source = row
        if source is None:
            due.state = QUARANTINED
            return None
        source["attempts"] += 1
        due.attempts += 1
        due.state = IN_FLIGHT
        due.in_flight_peer = source["peer"]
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
            self.holes.remove(hole)

    def failed(self, root, sid, now_ms):
        hole = self._find(root, sid)
        if hole is None or hole.state != IN_FLIGHT:
            return
        peer = hole.in_flight_peer
        hole.state = OPEN
        hole.in_flight_peer = None
        hole.next_retry_ms = now_ms + self.backoff_ms(hole.attempts)
        asked = hole.source(peer)
        other_left = any(
            row["peer"] != peer and not row["struck"] for row in hole.sources
        )
        if asked is not None and asked["attempts"] >= 2 and other_left:
            asked["struck"] = True

    def strike(self, root, sid, peer, now_ms):
        hole = self._find(root, sid)
        if hole is None:
            return
        any_left = False
        for row in hole.sources:
            if row["peer"] == peer:
                row["struck"] = True
            any_left = any_left or not row["struck"]
        if hole.state == IN_FLIGHT and hole.in_flight_peer == peer:
            hole.state = OPEN
            hole.in_flight_peer = None
            hole.next_retry_ms = now_ms + self.backoff_ms(hole.attempts)
        if not any_left and hole.state != IN_FLIGHT:
            hole.state = QUARANTINED
            hole.next_retry_ms = now_ms + self.max_backoff_ms

    def quarantined(self, root, sid):
        hole = self._find(root, sid)
        return hole is not None and hole.state == QUARANTINED

    def quarantine(self, root, sid, now_ms):
        """Quarantine a hole directly (a collision probe whose checksum still differs)."""
        hole = self._find(root, sid)
        if hole is None:
            return
        hole.state = QUARANTINED
        hole.in_flight_peer = None
        hole.next_retry_ms = now_ms + self.max_backoff_ms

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
        self.holes[:] = [
            hole for hole in self.holes if hole.age_s(now_ms) <= window_s
        ]

    def note_hash(self, root, sid, message_hash):
        hole = self._find(root, sid)
        if hole is not None:
            hole.hash = message_hash

    def find_by_hash(self, message_hash):
        for hole in self.holes:
            if hole.hash == message_hash:
                return hole
        return None
