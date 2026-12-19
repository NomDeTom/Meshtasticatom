"""The offered load: what a Meshtastic channel actually carries, not just the part SF++ archives.

Reconciliation cost only means something against the traffic it shares a channel with. A mesh whose
only packets are text messages would make an advert look expensive; a real one is mostly position
and telemetry, and the archived class is a minority of it. Rates below are per node per hour and
sized so text lands at roughly a seventh of originated packets - what a channel looks like with
telemetry on and a normal share of people talking.

Text is the only archived class. Everything else exists to contend for the channel, to be relayed,
and to be missed - which is what the baseline measures.
"""

import collections
import hashlib
import json
import math
import random
import statistics
from dataclasses import dataclass, replace
from pathlib import Path

from .wire_lengths import heartbeat_data_length

# Portnums, from mesh.proto.
TEXT_MESSAGE_APP = 1
POSITION_APP = 3
NODEINFO_APP = 4
TELEMETRY_APP = 67

# Role names, as mesh.py spells them. Duplicated rather than imported: this module deliberately does
# not depend on the transport, and they are wire-level strings that cannot change without the
# firmware changing.
CLIENT = "CLIENT"
CLIENT_MUTE = "CLIENT_MUTE"
CLIENT_BASE = "CLIENT_BASE"
ROUTER = "ROUTER"
ROUTER_LATE = "ROUTER_LATE"

HASH_SIZE = 16  # SFPP_HASH_SIZE
BROADCAST = 0xFFFFFFFF

INTERVAL_UNITS_MODES = ("legacy", "firmware")


def validate_interval_units(mode="firmware"):
    """Reject an unknown periodic interval helper mode."""
    if mode not in INTERVAL_UNITS_MODES:
        raise ValueError(
            f"interval-units must be one of {', '.join(INTERVAL_UNITS_MODES)}, not {mode!r}"
        )
    return mode


@dataclass(frozen=True)
class Class:
    name: str
    portnum: int
    per_hour: float
    mean_bytes: float
    sigma_bytes: float
    node_fraction: float  # share of nodes that emit this class at all
    archived: bool = False
    # Addressed to one peer rather than broadcast. A DM is PKI-encrypted and asks for an ack, so it
    # exercises next-hop routing and the retry ladder where a broadcast exercises the flood.
    directed: bool = False
    # Default.cpp:41-51 exempts the router roles (and SENSOR/TRACKER/TAK_TRACKER, which the mesh
    # here does not model) from the congestion coefficient. The nodeinfo broadcast is exempt for
    # every role (NodeInfoModule.cpp:131/171/249).
    congestion_scaled: bool = True
    # ROUTER/ROUTER_LATE's own default for position and telemetry (Default.h:19-20,84-87). None
    # leaves the class rate for every role; position is additionally clamped up to 12 h.
    router_per_hour: float | None = None
    # A directed class a reply to a named request is caused by that packet, not a timer.
    reply_to: str | None = None
    # Per-role rates where the capture separates them. Empty uses `per_hour` for every role; the
    # aggregate `per_hour` stays the captured mean the share check compares.
    role_rates: tuple = ()
    # Per-role (share, p50, p90, max, mean) for a class whose senders have a measured spread. The
    # Generator turns this into a deterministic per-node rate list; no RNG is drawn.
    role_spread: tuple = ()
    # NODENUM_BROADCAST_NO_LORA: the firmware does not put this class on LoRa. It is an uplink-only
    # broadcast, so one observer receives it and no relay carries it.
    nolora: bool = False
    # A per-node rate, keyed by world index. It wins over the role table: the capture's senders
    # are a subset of the nodes and each has its own apparent interval.
    node_rates: tuple = ()
    # An on-air broadcast that carries hop_limit 0: its direct neighbours hear it, no relay does.
    hop_limit_zero: bool = False
    # Traffic that is on air and relayed exactly like a visible class but is never uplinked, so it
    # never enters observer_packets or the Target 1/3 counts (private-channel / PKI / unflagged).
    invisible: bool = False


# Payload sizes are the Data protobuf, which is what airtime is charged on after the 16-byte header.
DEFAULT_MIX = (
    Class("position", POSITION_APP, 1.0, 20, 4, 1.0, router_per_hour=1.0 / 12),
    Class("telemetry", TELEMETRY_APP, 1.0, 24, 6, 1.0, router_per_hour=1.0 / 12),
    Class("nodeinfo", NODEINFO_APP, 0.33, 40, 8, 1.0, congestion_scaled=False),
    Class("text", TEXT_MESSAGE_APP, 1.2, 53, 20, 0.4, archived=True),
    # Direct messages. Rate 0 by default: --dm-per-hour turns them on, because every result
    # published before they existed was measured without them and they are not free.
    Class("dm", TEXT_MESSAGE_APP, 0.0, 53, 20, 0.4, directed=True, congestion_scaled=False),
)


# Empirical Data-payload lengths of text messages, from /home/user/mesh-corpus/corpus.ndjson
# (19,219 text lengths; mean 47.1 B, p50 28, p90 131, p99 182, max 232). The 225,870-packet log in
# the 2026-08-16 SF++ simulation gives the same on-air mean (52.9 B including the Data overhead).
# Index i is a length of i+1, so the tail that matters to a 168-byte frame cap is preserved exactly.
TEXT_LENGTH_COUNTS = (
    69, 139, 250, 2341, 322, 465, 1966, 301, 187, 174, 230, 217, 279, 188, 180, 207,
    197, 195, 207, 207, 157, 253, 159, 144, 165, 167, 175, 683, 129, 134, 111, 102,
    98, 112, 113, 123, 106, 112, 131, 79, 569, 125, 113, 99, 89, 102, 83, 75,
    98, 76, 83, 86, 73, 81, 74, 70, 63, 115, 113, 61, 49, 60, 46, 45,
    42, 41, 57, 58, 42, 40, 52, 44, 49, 28, 58, 62, 60, 35, 34, 32,
    41, 31, 37, 37, 38, 33, 19, 31, 39, 34, 46, 43, 49, 25, 30, 31,
    37, 30, 33, 31, 23, 33, 31, 35, 39, 24, 32, 52, 36, 27, 19, 14,
    16, 41, 11, 19, 12, 10, 12, 19, 22, 15, 8, 12, 16, 202, 334, 63,
    192, 458, 230, 143, 634, 13, 23, 20, 20, 19, 25, 13, 36, 192, 23, 22,
    17, 14, 13, 3, 13, 18, 20, 8, 13, 21, 8, 7, 8, 9, 5, 7,
    4, 4, 6, 10, 8, 10, 6, 8, 5, 10, 3, 7, 8, 7, 5, 7,
    11, 8, 6, 8, 6, 5, 3, 4, 3, 4, 6, 7, 6, 7, 13, 9,
    6, 9, 10, 5, 10, 19, 10, 13, 1, 1, 0, 1, 3, 1, 0, 10,
    0, 2, 0, 0, 1, 0, 1, 7, 1, 0, 0, 0, 2, 0, 2, 3,
    1, 2, 3, 2, 0, 0, 2, 2,
)

_TEXT_LENGTHS = tuple(range(1, len(TEXT_LENGTH_COUNTS) + 1))
_TEXT_TOTAL = sum(TEXT_LENGTH_COUNTS)


def message_hash_of(encrypted_bytes, to, frm, packet_id):
    """SHA-256(encrypted || to || from || id) truncated to 16 bytes - recalculateMessageHash()."""
    h = hashlib.sha256()
    h.update(encrypted_bytes)
    h.update(to.to_bytes(4, "little"))
    h.update(frm.to_bytes(4, "little"))
    h.update(packet_id.to_bytes(4, "little"))
    return h.digest()[:HASH_SIZE]


@dataclass
class TextObject:
    """An archived text broadcast, carrying the fields the SF++ store keeps."""

    destination: int
    sender: int
    packet_id: int
    rx_time: int
    root_hash: bytes
    encrypted_bytes: bytes
    message_hash: bytes
    commit_hash: bytes
    payload: str = ""
    stamp_ms: int | None = None
    # SfppStore's RowTime.margin beyond the global clock margin, in milliseconds. The same object
    # has the same margin at every archive, so both compute the same window set.
    age_margin_ms: int = 0
    # False for a row no clock can date. It takes part in no window comparison and is evicted first.
    has_reference: bool = True
    # The original's authentication evidence, decided at capture. Recovered objects are re-checked
    # from this rather than trusting the sending archive.
    signed: bool = False
    auth_class: str = "unsigned"
    # The traffic class this object belongs to. Text is the default, so every object made before
    # a second archived class existed keeps its old identity.
    kind: str = "text"

    @property
    def wire_size(self):
        return len(self.encrypted_bytes)


# Hourly weights, local time, index 0 = midnight. Normalised by the caller so the daily mean matches
# the configured rate whichever shape is chosen - a diurnal curve should move *when* traffic happens,
# not how much of it there is, or the shapes would not be comparable.
#
# `commuter` is the two-peak human pattern: a morning bump, a lull, a larger evening peak and a deep
# overnight trough. `sinusoid` is the single-peak version, kept for comparison. Both are drawn from
# how people behave rather than from a measured feed.
DIURNAL = {
    "flat": [1.0] * 24,
    "sinusoid": [
        1.0 + 0.7 * math.sin((h - 15) / 24.0 * 2 * math.pi) for h in range(24)
    ],
    "commuter": [
        0.25,
        0.18,
        0.14,
        0.12,
        0.15,
        0.30,  # 00-05 overnight trough
        0.70,
        1.30,
        1.55,
        1.20,
        1.00,
        0.95,  # 06-11 morning peak then settle
        1.05,
        1.00,
        0.95,
        1.00,
        1.35,
        1.85,  # 12-17 afternoon into the evening rise
        2.10,
        1.95,
        1.60,
        1.15,
        0.70,
        0.40,  # 18-23 evening peak and decline
    ],
}


def diurnal_weight(shape, hour_of_day):
    weights = DIURNAL[shape]
    return weights[int(hour_of_day) % 24] / (sum(weights) / 24.0)


# Roles Default.cpp:41-51 leaves unscaled. The firmware also lists SENSOR, TRACKER and TAK_TRACKER;
# this mesh has no such roles, so the corpus tail is folded into CLIENT.
UNSCALED_ROLES = (ROUTER, ROUTER_LATE)

# Default.h congestionScalingCoefficient, 2.5 and 2.6: the per-node throttle depends on the modem
# preset, and the two shortest presets switch it off entirely rather than throttling at all.
PRESET_THROTTLING_FACTOR = {
    "MEDIUM_SLOW": 0.04,
    "MEDIUM_FAST": 0.02,
    "SHORT_SLOW": 0.01,
    "SHORT_FAST": None,
    "SHORT_TURBO": None,
}
PRESET_THROTTLING_DEFAULT = 0.075

# 2.5 through v2.7.16 shorten intervals on a small mesh instead of leaving them alone. Removed in
# v2.7.17, so the 2.7 profile - which is v2.7.21 - does not have it.
SMALL_MESH_SPEEDUP = ((10, 0.6), (20, 0.7), (30, 0.8))

# No firmware has this mode: busy-ness is mapped onto the same 40-node pivot the throttle
# turns at, as a stated assumption. MODEL.md.
UTILISATION_PIVOT_PERCENT = 40.0
UTILISATION_PIVOT_NODES = 40

# Default.h's literal 40 in `numOnlineNodes > 40`; below it every profile leaves the interval
# alone. A knob rather than a constant because moving it is how the advice gets tested.
CONGESTION_PIVOT = 40


def congestion_coefficient(
    node_count,
    sf,
    bw_hz,
    event_mode=False,
    model="sf_bw",
    preset="LONG_FAST",
    pivot=CONGESTION_PIVOT,
):
    """The firmware's own broadcast-interval scaling, Default.h congestionScalingCoefficient.

    A multiplier on every periodic broadcast interval; three models, one per era - MODEL.md.
    """
    if model == "preset":
        for bound, coefficient in SMALL_MESH_SPEEDUP:
            if node_count <= bound:
                return coefficient
    if node_count <= pivot:
        return 1.0
    if model == "flat":
        throttling_factor = PRESET_THROTTLING_DEFAULT
    elif model == "preset":
        throttling_factor = PRESET_THROTTLING_FACTOR.get(
            preset, PRESET_THROTTLING_DEFAULT
        )
        if throttling_factor is None:
            return 1.0
    else:
        divisor = 25.0 if event_mode else 100.0
        throttling_factor = (2.0**sf) / ((bw_hz / 1000.0) * divisor)
    return 1.0 + (node_count - pivot) * throttling_factor


def observed_senders(mesh, window_ms=7200_000.0):
    """Distinct senders heard recently, mesh-wide.

    Bounded by packet history rather than MAX_NUM_NODES, so hot-store saturation is visible.
    """
    now = mesh.now
    senders = set()
    for node in mesh.nodes:
        for packet_id, when in node.seen.items():
            if now - when > window_ms:
                continue
            record = node.history.get(packet_id)
            if record is not None:
                senders.add(record.sender)
    return len(senders)


class Generator:
    """Schedules every node's originated traffic across the run, then hands it to the mesh.

    Poisson per class per node: synchronised senders would understate collisions. MODEL.md.
    """

    def __init__(
        self,
        mesh,
        rng,
        root_hash,
        mix=DEFAULT_MIX,
        text_scale=1.0,
        density=1.0,
        congestion_scaling=True,
        congestion_mode="adaptive",
        position_throttle=1,
        telemetry_throttle=1,
        online_cap=120,
        congestion_input="hotstore",
        broadcast_interval_s=None,
        interval_units="firmware",
        diurnal="flat",
        archive_dms=False,
        start_hour=8.0,
        congestion_pivot=CONGESTION_PIVOT,
        row_age_uncertainty_ms=0,
        no_time_reference_fraction=0.0,
        drop_classes=(),
        seed=None,
        traffic_node_count=None,
        origin_class=None,
        emitter_nodes=None,
    ):
        self.mesh = mesh
        self.rng = rng
        # The generated invisible classes draw from their own hash-seeded streams so
        # changing --invisible-traffic-scale leaves the visible traffic draws untouched.
        # Nothing here consumes the shared RNG.
        if seed is None:
            seed_token = hashlib.sha256(repr(rng.getstate()).encode("utf-8")).hexdigest()
        else:
            seed_token = str(int(seed))
        self._invisible_seed_token = seed_token
        self.traffic_node_count = (
            len(mesh.nodes) if traffic_node_count is None else int(traffic_node_count))
        self.origin_class = origin_class
        self._emitter_nodes = (
            None if emitter_nodes is None
            else frozenset(int(index) for index in emitter_nodes))
        self.root_hash = root_hash
        self.mix = mix
        self.text_scale = text_scale
        # Classes the run takes off the air. The emitter sample and every schedule draw stay on
        # the stream; only the emission is suppressed, so the other classes stay paired.
        self.drop_classes = frozenset(drop_classes or ())
        # The load axis: n times the senders on the same mesh. Rates are multiplied before the
        # congestion coefficient, and the coefficient is read at n x N_online, so a scaled class
        # rises by n x coef(N)/coef(nN) while an unscaled one rises exactly n x.
        self.density = max(0.0, float(density))
        preset = mesh.conf.current_preset
        # Device broadcasts stretch with mesh size and user text does not, under whichever era's
        # throttle the mesh's own profile carries. adaptive vs static: MODEL.md.
        profile = mesh.nodes[0].profile if mesh.nodes else None
        self.congestion_mode = congestion_mode if congestion_scaling else "off"
        self.congestion_model = (
            profile.congestion_model if profile is not None else "sf_bw"
        )
        self.preset_name = getattr(mesh.conf, "MODEM_PRESET", "LONG_FAST")
        self.sf = preset["sf"]
        self.bw = preset["bw"]
        self.online_cap = online_cap
        # Which quantity drives the throttle: the firmware's bounded hot store, the unbounded
        # ideal, or measured busy-ness. The arm round four exists to price - MODEL.md.
        self.congestion_input = congestion_input
        # Where the throttle starts. The firmware's 40 is a constant; moving it is the only way to
        # ask whether a mesh should begin throttling sooner or later than it does.
        self.congestion_pivot = congestion_pivot
        # Across every profile present, not just node zero's: candidates must be generated at
        # least as fast as anything later thinned from them. MODEL.md.
        models = {node.profile.congestion_model for node in mesh.nodes} or {
            self.congestion_model
        }
        self.congestion_floor = (
            min(c for _, c in SMALL_MESH_SPEEDUP) if "preset" in models else 1.0
        )
        self.congestion = (
            # getNumOnlineMeshNodes() iterates the hot store, so a node cannot count mesh members it
            # has evicted. The coefficient is bounded by MAX_NUM_NODES, not by mesh size.
            congestion_coefficient(
                (
                    len(mesh.nodes)
                    if congestion_input == "truesize"
                    else min(len(mesh.nodes), online_cap)
                )
                * self.density,
                self.sf,
                self.bw,
                model=self.congestion_model,
                pivot=self.congestion_pivot,
                preset=self.preset_name,
            )
            if congestion_scaling
            else 1.0
        )
        # Region profile multipliers, RegionProfile::positionThrottle / telemetryThrottle. Integer,
        # 1 is neutral, and applied on top of the congestion coefficient.
        self.throttle = {
            "position": max(1, position_throttle),
            "telemetry": max(1, telemetry_throttle),
        }
        # Text follows the clock because a person sends it. Telemetry and nodeinfo do not - a device
        # reports on a timer regardless of the hour. Position sits in between and is treated as
        # human-driven, since a node only has a new position when someone has moved it.
        # One interval for every device-originated class, the way an operator sets it. None keeps the
        # per-class mix. This is the denominator every SF++ airtime share is quoted against, so it
        # deserves to be a knob rather than an assumption.
        self.broadcast_interval_s = broadcast_interval_s
        self.interval_units = validate_interval_units(interval_units)
        self.diurnal = diurnal
        self.diurnal_classes = {"text", "position", "dm"}
        self.start_hour = start_hour
        self.emitters = {}
        self.objects = (
            {}
        )  # message_hash -> TextObject, the ground truth for the archive
        self.text_order = (
            []
        )  # text message hashes in origination order; the chain counter follows it
        # Every archived class, text included, in origination order. Text is also in text_order,
        # which stays the text-only denominator the coverage metrics were built on.
        self.class_order = {}
        self.originated = {c.name: 0 for c in mix if not c.invisible}
        self.warmup_until_ms = 0.0
        self.warmup_ids = set()
        self.replay_text_identity = False
        self.corrected_counts = False
        self.demand = None
        self.text_provenance = {}
        # The same count split by the emitting node's role, so the run can be compared with the
        # observed per-role send frequency instead of only the population mean.
        self.originated_by_role = {}
        self.originated_by_sender = {}
        # The denominator for reception-over-time: only the generator knows when it composed
        # something. A bin_ms of 0 leaves it inert, so a run without the series pays nothing.
        self.bin_ms = 0.0
        self.originated_bins = {}
        # LEGACY: the firmware deleted its direct-message archive path at dfeda13d9.
        self.archive_dms = archive_dms
        # Row-age uncertainty: an extra per-row margin and the share of rows no clock can date.
        # Both are drawn from the object hash, not the traffic stream, so the schedule is unchanged.
        self.row_age_uncertainty_ms = int(row_age_uncertainty_ms or 0)
        self.no_time_reference_fraction = float(no_time_reference_fraction or 0.0)
        # LEGACY direct-message witness (no firmware counterpart at dfeda13d9): packet id ->
        # (sender, target, sent_at), resolved at the recipient rather than by the flood.
        self.dm_sent = {}
        self.dm_no_key = 0
        self.dm_no_addressable = 0

        node_count = self.traffic_node_count
        traffic_nodes = list(mesh.nodes[:node_count])
        # Every node that is not router-like: nobody chats from a mast, and CLIENT_MUTE still
        # has a user even though it does not rebroadcast. MODEL.md.
        self.dm_pool = [
            i
            for i, node in enumerate(traffic_nodes)
            if node.role in (CLIENT, CLIENT_MUTE) and node.originates_dm
        ]
        # A node that receives but never starts one: an unattended sensor, a node whose owner reads
        # and never writes. It still relays, and it is still a destination.
        self.dm_targets = [
            i
            for i, node in enumerate(traffic_nodes)
            if node.role in (CLIENT, CLIENT_MUTE)
        ]
        for cls in mix:
            if cls.directed:
                # A class with no rate draws nothing, not even its emitter set: a sample() here
                # would shift every later schedule off the shared stream. A routing ACK is only
                # ever caused by a want-ack packet, so it has no timer of its own.
                if cls.per_hour <= 0 or cls.name == "routing_ack":
                    self.emitters[cls.name] = set()
                    continue
                # A DM comes from a person at a CLIENT/CLIENT_MUTE; a protocol request or a
                # neighbour-info comes from any role, routers included.
                pool = self.dm_pool if cls.name == "dm" else list(range(node_count))
                if not pool:
                    self.emitters[cls.name] = set()
                    continue
                count = min(len(pool), max(1, int(round(len(pool) * cls.node_fraction))))
                if cls.invisible:
                    chosen = self._invisible_stream("emitters", cls.name).sample(pool, count)
                else:
                    chosen = rng.sample(pool, count)
                self.emitters[cls.name] = set(chosen)
                continue
            count = max(1, int(round(node_count * cls.node_fraction)))
            if cls.invisible:
                chosen = self._invisible_stream("emitters", cls.name).sample(
                    range(node_count), count
                )
            else:
                chosen = rng.sample(range(node_count), count)
            self.emitters[cls.name] = set(chosen)
        if self._emitter_nodes is not None:
            for cls in mix:
                self.emitters[cls.name] = set(self._emitter_nodes)
        # The measured per-sender spread is laid onto the role's nodes once, deterministically,
        # so every seed sees the same per-node rates and the population quantiles are fixed.
        self.rate_by_node = {}
        self.role_rate_setup = {}
        for cls in mix:
            if cls.role_spread:
                by_node, setup = self._assign_role_spread(cls.name, cls.role_spread)
                self.rate_by_node[cls.name] = by_node
                self.role_rate_setup[cls.name] = setup

    def _invisible_stream(self, purpose, class_name, node=None):
        """The hidden class's own deterministic stream, keyed by seed, class and node."""
        key = "invisible-generated-v1|%s|%s|%s" % (
            self._invisible_seed_token, purpose, class_name)
        if node is not None:
            key += "|%d" % int(node)
        digest = hashlib.sha256(key.encode("utf-8")).digest()
        return random.Random(int.from_bytes(digest[:16], "little"))

    def _hidden_stream(self, purpose, class_name, node=None):
        """Hidden-population traffic's own stream, keyed by seed, class and node."""
        key = "hidden-population-traffic-v1|%s|%s|%s" % (
            self._invisible_seed_token, purpose, class_name)
        if node is not None:
            key += "|%d" % int(node)
        digest = hashlib.sha256(key.encode("utf-8")).digest()
        return random.Random(int.from_bytes(digest[:16], "little"))

    def _assign_role_spread(self, class_name, spread):
        """One deterministic rate per node, matching the measured share and quantiles.

        Senders take a rank envelope: the median rank is p50, the 90th percentile is p90, the top
        sender is max, and a middle exponent is solved by bisection so the all-node mean is the
        measured integral. The sender set and the ranks come from the node index, not the RNG.
        """
        by_node = {}
        setup = {}
        for role, (share, p50, p90, mx, mean_all) in spread:
            indices = [i for i, node in enumerate(self.mesh.nodes) if node.role == role]
            for i in indices:
                by_node[i] = 0.0
            n = len(indices)
            if n == 0:
                continue
            senders = min(n, max(1, int(round(share * n)))) if share > 0 else 0
            if senders == 0:
                setup[role] = {
                    "nodes": n, "senders": 0, "share": 0.0,
                    "p50": 0.0, "p90": 0.0, "max": 0.0, "mean": 0.0,
                    "observed_share": share, "observed_p50": p50,
                    "observed_p90": p90, "observed_max": mx, "observed_mean": mean_all,
                    "mean_residual": -mean_all,
                }
                continue
            r50 = senders // 2
            r90 = max(r50 + 1, min(senders - 2, int(math.ceil(0.9 * senders)) - 1))
            r90 = max(r50, min(r90, senders - 1))

            def rates_for(b):
                rates = [0.0] * senders
                for k in range(r50):
                    rates[k] = p50 * (k + 1) / r50
                rates[r50] = p50
                if r90 > r50:
                    rates[r90] = p90
                    for k in range(r50 + 1, r90):
                        t = (k - r50) / (r90 - r50)
                        rates[k] = p50 + (p90 - p50) * (t ** b)
                for k in range(r90 + 1, senders - 1):
                    rates[k] = p90
                rates[senders - 1] = mx
                return rates

            target = mean_all * n / senders
            lo, hi = 0.01, 200.0
            if sum(rates_for(hi)) / senders > target:
                b = hi
            elif sum(rates_for(lo)) / senders < target:
                b = lo
            else:
                for _ in range(60):
                    mid = (lo + hi) / 2.0
                    if sum(rates_for(mid)) / senders > target:
                        lo = mid
                    else:
                        hi = mid
                b = (lo + hi) / 2.0
            assigned = sorted(rates_for(b))
            salt = int.from_bytes(
                hashlib.blake2b(f"{class_name}:{role}".encode(), digest_size=4).digest(),
                "little",
            )
            order = sorted(
                indices, key=lambda i: ((i * 2654435761 + salt) & 0xFFFFFFFF, i)
            )
            for rank, i in enumerate(order[:senders]):
                by_node[i] = assigned[rank]
            sender_mean = sum(assigned) / senders
            all_mean = sender_mean * senders / n
            setup[role] = {
                "nodes": n,
                "senders": senders,
                "share": senders / n,
                "p50": statistics.median(assigned),
                "p90": assigned[r90],
                "max": assigned[-1],
                "mean": all_mean,
                "mean_senders": sender_mean,
                "observed_share": share,
                "observed_p50": p50,
                "observed_p90": p90,
                "observed_max": mx,
                "observed_mean": mean_all,
                "mean_residual": all_mean - mean_all,
            }
        return by_node, setup

    def _unscaled_role(self, node_index):
        """Whether this node's role is outside Default.cpp's congestion scaling."""
        return self.mesh.nodes[node_index].role in UNSCALED_ROLES

    def node_congestion(self, node_index):
        """The coefficient this node would apply right now, from its own view of the mesh.

        `congestion_input` chooses what that view is, which is the point of the arm - MODEL.md.
        A router role returns 1.0 before any mode: the firmware never scales it.
        """
        if self._unscaled_role(node_index):
            return 1.0
        if self.congestion_mode != "adaptive":
            return self.congestion
        node = self.mesh.nodes[node_index]
        if self.congestion_input == "truesize":
            online = len(self.mesh.nodes)
        elif self.congestion_input == "utilisation":
            busy = node.channel_utilization_percent(self.mesh.now)
            online = int(UTILISATION_PIVOT_NODES * busy / UTILISATION_PIVOT_PERCENT)
        else:
            online = min(node.num_online(self.mesh.now) + 1, self.online_cap)
        return congestion_coefficient(
            online * self.density,
            self.sf,
            self.bw,
            model=node.profile.congestion_model,
            preset=self.preset_name,
            pivot=self.congestion_pivot,
            event_mode=node.profile.event_relay_hop_limit is not None,
        )

    def configure_lengths(self, model):
        self.demand = hashlib.sha256()
        self._ordinals = collections.Counter()
        self.histograms = {}
        self.length_schema = model.get("schema")
        self.length_class_sources = model.get("class_sources", {})
        for node, classes in [(None, model.get("classes", {})), *model.get("nodes", {}).items()]:
            for name, counts in classes.items():
                rows = sorted((int(k), int(v)) for k, v in counts.items())
                if not rows or any(not 1 <= k <= 239 or v <= 0 for k, v in rows):
                    raise ValueError("invalid Data length histogram")
                if node is not None and sum(v for _, v in rows) < 20:
                    raise ValueError("insufficient node length samples")
                self.histograms[node, name] = tuple(zip(*rows))

    def configure_hidden_dm(self, model, size_scale=1.0):
        self.mesh.enable_transactions()
        self.hidden_sizes = sorted((int(k), float(v)) for k, v in model["size_weights"].items())
        self.hidden_size_scale = size_scale
        if self.demand is None:
            self.configure_lengths({})

    def _schedule_paired_dm(self, node, cls, when, key, dropped):
        tracker = self.mesh.transactions
        hidden = cls.name == "hidden_dm"
        candidates = range(self.traffic_node_count) if hidden else self.dm_targets
        pool = [i for i in candidates if i != node and not self.mesh.nodes[i].relay_only]
        target = random.Random("target|" + key).choice(pool) if pool else None
        sizes, weights = zip(*self.hidden_sizes)
        data = random.Random("size|" + key).choices(sizes, weights)[0]
        size = max(8, min(227, round(data * self.hidden_size_scale))) + 12
        intent = hashlib.sha256(key.encode()).hexdigest()
        tracker.offer(intent, node, target, when, size, hidden=hidden)

        def emit():
            if target is not None and not self.mesh.nodes[target].online:
                tracker.records[intent]["unavailable_recipient"] = True
            if dropped:
                tracker.refuse(intent, "dropped")
            elif target is None:
                tracker.refuse(intent, "no_target")
                if not hidden:
                    self.dm_no_addressable += 1
            elif not self.mesh.nodes[node].online:
                tracker.refuse(intent, "unavailable_sender")
            elif not self.mesh.nodes[node].knows_key(target):
                tracker.refuse(intent, "no_key")
                if not hidden:
                    self.dm_no_key += 1
            else:
                refusal = {}
                packet = self.mesh.originate(
                    node, TEXT_MESSAGE_APP, size, kind=cls.name, destination=target,
                    invisible=hidden or cls.invisible, want_ack=True, pki=True, refusal=refusal,
                    payload=None if hidden or self.archive_dms else b"",
                    prepare_object=lambda packet: tracker.compose(intent, packet),
                    length_source="inferred_dm",
                )
                if packet is None:
                    tracker.refuse(intent, refusal.get("reason", "refused"))
                else:
                    if not hidden:
                        self.dm_sent[packet.id] = (node, target, self.mesh.now)
                        if self.archive_dms:
                            obj = self._make_object(node, packet.id, size - 12, destination=target,
                                                    packet=packet, stream=random.Random("object|" + key))
                            packet.payload = obj.message_hash
                            self.objects[obj.message_hash] = obj
                            self.text_order.append(obj.message_hash)
                            self.class_order.setdefault("text", []).append(obj.message_hash)
                    self._count(cls.name, node)
        self.mesh.at(when, emit)

    def draw_length(self, cls, node, rng):
        if cls.name.startswith("routing_residual_"):
            source = "fallback" if cls.name.endswith(("route_request", "unknown")) else "calculated"
            return int(cls.mean_bytes), source
        if getattr(self.mesh, "firmware_lengths", False) and cls.portnum == 65 and not cls.directed:
            return heartbeat_data_length(), "calculated"
        name = cls.name.removesuffix("_invisible")
        if name in ("dm", "pki_dm") and (self.length_schema != "sfpp-length-v2" or (None, name) not in self.histograms):
            name = "text"
        for key, source in ((str(node), "empirical_node"), (None, "empirical_class")):
            if (key, name) in self.histograms:
                values, weights = self.histograms[key, name]
                if self.length_class_sources.get(name) == "calculated":
                    source = "calculated"
                return rng.choices(values, weights)[0], source
        return self._size(cls, rng), "fallback"

    def _size(self, cls, stream=None):
        if getattr(self.mesh, "firmware_lengths", False) and cls.portnum == 65 and not cls.directed:
            return heartbeat_data_length()
        rng = self.rng if stream is None else stream
        if cls.name in ("text", "dm"):
            # One empirical draw, not a normal: the 168-byte frame cap makes the tail decide how
            # many frames a message takes, and a normal centred on 53 B never reaches it.
            pick = rng.randrange(_TEXT_TOTAL)
            cumulative = 0
            for length, count in enumerate(TEXT_LENGTH_COUNTS, start=1):
                cumulative += count
                if pick < cumulative:
                    return length
            return len(TEXT_LENGTH_COUNTS)
        return max(8, int(rng.gauss(cls.mean_bytes, cls.sigma_bytes)))

    def position_interval_s(self, node_index):
        """The configured interval for one node's position, before density and throttle.

        The sender floor is applied at Meshtastic's originate path, where movement is known; the
        rate here stays the configured one so a moving node is not slowed.
        """
        cls = next(c for c in self.mix if c.name == "position")
        if self.interval_units == "firmware":
            if self.broadcast_interval_s:
                seconds = float(self.broadcast_interval_s)
                return max(seconds, 43200.0) if self._unscaled_role(node_index) else seconds
            if self._unscaled_role(node_index) and cls.router_per_hour is not None:
                return 3600.0 / cls.router_per_hour
            return 3600.0 / cls.per_hour
        if self._unscaled_role(node_index):
            if self.broadcast_interval_s:
                return max(float(self.broadcast_interval_s), 43200.0)
            if cls.router_per_hour is not None:
                return 1.0 / cls.router_per_hour
        if self.broadcast_interval_s:
            return float(self.broadcast_interval_s)
        return 3600.0 / cls.per_hour

    def telemetry_interval_s(self, node_index):
        """The configured interval for one node's device telemetry, before density and throttle.

        The observed per-role spread carries a per-node rate; otherwise the explicit interval or
        the class default is the configured one. Used only by the gate-retry spacing counter.
        """
        cls = next(c for c in self.mix if c.name == "telemetry")
        if "telemetry" in self.rate_by_node and node_index in self.rate_by_node["telemetry"]:
            rate = self.rate_by_node["telemetry"][node_index]
            if rate > 0:
                return 3600.0 / rate
        if self.interval_units == "firmware":
            if self.broadcast_interval_s:
                return float(self.broadcast_interval_s)
            if self._unscaled_role(node_index) and cls.router_per_hour is not None:
                return 3600.0 / cls.router_per_hour
            return 3600.0 / cls.per_hour
        if self._unscaled_role(node_index) and cls.router_per_hour is not None:
            return 1.0 / cls.router_per_hour
        if self.broadcast_interval_s:
            return float(self.broadcast_interval_s)
        return 3600.0 / cls.per_hour

    def class_rate(self, name, node_index):
        """The offered per-node rate for a class and node, before the congestion coefficient.

        A class with a per-role table sends at the node's observed role rate, which supersedes
        the firmware's router defaults. Without one, position and telemetry follow those defaults
        (ROUTER/ROUTER_LATE 12 h; an explicit position interval clamps up to 12 h on the default
        channel, Default.h:19-20,84-87; NodeDB.cpp:725-728). NodeInfo and DMs are unscaled user
        or device traffic; text is the archived user traffic. Density multiplies every rate by n.
        """
        cls = next(c for c in self.mix if c.name == name)
        # A relay-only node hears, rebroadcasts and is a destination, but never starts traffic.
        if getattr(self.mesh.nodes[node_index], "relay_only", False):
            return 0.0
        if name in self.rate_by_node and node_index in self.rate_by_node[name]:
            rate = self.rate_by_node[name][node_index]
            if name in ("position", "telemetry"):
                return rate * self.density / self.throttle.get(name, 1)
            return rate * self.density
        if cls.node_rates:
            rate = dict(cls.node_rates).get(node_index)
            if rate is not None:
                if name in ("position", "telemetry"):
                    return rate * self.density / self.throttle.get(name, 1)
                return rate * self.density
            return 0.0
        if cls.role_rates and not (cls.directed and cls.name == "dm"):
            rate = dict(cls.role_rates).get(self.mesh.nodes[node_index].role)
            if rate is not None:
                if name in ("position", "telemetry"):
                    return rate * self.density / self.throttle.get(name, 1)
                return rate * self.density
        if cls.archived:
            rate = cls.per_hour * (self.text_scale if name == "text" else 1.0) * self.density
        elif name in ("position", "telemetry") and self._unscaled_role(node_index):
            if self.broadcast_interval_s:
                seconds = float(self.broadcast_interval_s)
                if name == "position":
                    seconds = max(seconds, 43200.0)
                rate = 3600.0 / seconds * self.density / self.throttle.get(name, 1)
            elif cls.router_per_hour is not None:
                rate = cls.router_per_hour * self.density / self.throttle.get(name, 1)
            else:
                rate = (
                    3600.0 / self.broadcast_interval_s
                    if self.broadcast_interval_s
                    else cls.per_hour
                ) * self.density / self.throttle.get(name, 1)
        else:
            base = (
                3600.0 / self.broadcast_interval_s
                if self.broadcast_interval_s
                else cls.per_hour
            )
            rate = base * self.density / self.throttle.get(name, 1)
        return rate

    def schedule(self, duration_ms):
        """Lay every originated packet onto the mesh's event queue."""
        for cls in self.mix:
            adaptive = (
                self.congestion_mode == "adaptive"
                and not cls.archived
                and cls.congestion_scaled
            )
            diurnal = self.diurnal != "flat" and cls.name in self.diurnal_classes
            peak = (
                max(DIURNAL[self.diurnal]) / (sum(DIURNAL[self.diurnal]) / 24.0)
                if diurnal
                else 1.0
            )
            # Non-homogeneous Poisson by thinning: generate at peak, keep with weight(t)/peak.
            # The right arrival process, rather than a rescaled uniform one.
            dropped = cls.name in self.drop_classes
            emitters = (sorted(self.emitters[cls.name])
                        if cls.invisible or self.origin_class
                        else self.emitters[cls.name])
            for node in emitters:
                node_base = self.class_rate(cls.name, node)
                if node_base <= 0:
                    continue
                # adaptive lays candidates down at the most permissive rate and thins at emit
                # time; static divides the rate by one constant. MODEL.md.
                if cls.archived or not cls.congestion_scaled:
                    node_rate = node_base
                elif adaptive:
                    node_rate = node_base / self.congestion_floor
                else:
                    node_rate = node_base / (
                        1.0 if self._unscaled_role(node) else self.congestion
                    )
                mean_gap_ms = 3600_000.0 / (node_rate * peak)
                if cls.invisible:
                    stream = self._invisible_stream("schedule", cls.name, node)
                elif self.origin_class:
                    stream = self._hidden_stream("schedule", cls.name, node)
                else:
                    stream = None
                draw = self.rng if stream is None else stream
                if self.demand is not None:
                    draw = random.Random(f"schedule|{self._invisible_seed_token}|{self.origin_class}|{cls.name}|{node}")
                t = draw.expovariate(1.0 / mean_gap_ms)
                while t < duration_ms:
                    keep = True
                    if diurnal:
                        hour = (self.start_hour + t / 3600_000.0) % 24
                        keep = draw.random() < diurnal_weight(self.diurnal, hour) / peak
                    if keep:
                        self._schedule_one(
                            node, cls, t, adaptive=adaptive, dropped=dropped,
                            stream=stream,
                        )
                    t += draw.expovariate(1.0 / mean_gap_ms)

    def _emit_directed(self, node, cls, size, dropped, stream=None, entropy=None):
        """The trigger a directed class carries: a DM, a request, a probe or a broadcast.

        A reply class (nodeinfo_reply, routing_ack) is not emitted here - a request goes out and
        the receive path answers it.
        """
        if cls.name == "routing_ack":
            return
        rng = self.rng if stream is None else stream
        radio = self.mesh.nodes[node]
        if cls.name in ("dm", "pki_dm"):
            peers = [p for p in self.dm_targets if p != node and radio.knows_key(p)]
            if not peers:
                # Nobody addressable yet - early in a run, before nodeinfo has spread. A real
                # outcome, and the reason an operator's first DM on a fresh node fails.
                self.dm_no_addressable += 1
                return
            target = rng.choice(peers)
            if dropped:
                return
            packet = self.mesh.originate(
                node,
                cls.portnum,
                size,
                kind=cls.name,
                destination=target,
                want_ack=True,
                pki=True,
                payload=None if self.archive_dms else b"",
                invisible=cls.invisible,
                origin_class=self.origin_class,
            )
            if packet is None:
                # No key for the peer, so the firmware never composes it. Counted, because an
                # undeliverable DM is a real outcome and not the same as a lost one.
                self.dm_no_key += 1
                return
            self.dm_sent[packet.id] = (node, target, self.mesh.now)
            if self.archive_dms:
                obj = self._make_object(
                    node, packet.id, size, destination=target, packet=packet,
                    stream=entropy if entropy is not None else stream,
                )
                packet.payload = obj.message_hash
                self.objects[obj.message_hash] = obj
                self.text_order.append(obj.message_hash)
                self.class_order.setdefault("text", []).append(obj.message_hash)
            self._count(cls.name, node)
            return
        if cls.name == "neighbourinfo":
            if dropped:
                return
            packet = self.mesh.originate(
                node, cls.portnum, size, kind=cls.name, invisible=cls.invisible,
                origin_class=self.origin_class,
            )
            if packet is None:
                return
            self._count(cls.name, node)
            return
        if cls.name.startswith("routing_residual_"):
            peers = [p for p in range(self.traffic_node_count) if p != node]
        else:
            peers = [p for p in radio.nodedb if p != node and self.mesh.nodes[p].online]
        if not peers:
            return
        target = rng.choice(peers)
        if dropped:
            return
        if cls.name == "traceroute":
            packet = self.mesh.send_traceroute(node, target, size)
        elif cls.name == "nodeinfo_reply":
            packet = self.mesh.originate(
                node,
                cls.portnum,
                size,
                kind="nodeinfo_request",
                destination=target,
                want_response=True,
                hop_limit=3,
                origin_class=self.origin_class,
            )
        elif cls.name == "position_request":
            packet = self.mesh.originate(
                node,
                cls.portnum,
                size,
                kind="position_request",
                destination=target,
                want_response=True,
                hop_limit=3,
                origin_class=self.origin_class,
            )
        else:
            packet = self.mesh.originate(
                node, cls.portnum, size, kind=cls.name, destination=target,
                no_lora=cls.nolora, invisible=cls.invisible,
                origin_class=self.origin_class,
            )
        if packet is None:
            return
        self._count(cls.name, node)

    def _schedule_one(self, node, cls, when, adaptive=False, dropped=False,
                      stream=None):
        key = None
        if self.demand is None:
            size = self._size(cls, stream)
        else:
            slot = (cls.name, node, cls.invisible)
            self._ordinals[slot] += 1
            key = f"v1|{self._invisible_seed_token}|{self.origin_class}|{slot}|{self._ordinals[slot]}"
            self.demand.update(f"{when!r}|{key}\n".encode())
            if cls.name in ("hidden_dm", "dm", "pki_dm") and hasattr(self, "hidden_sizes"):
                self._schedule_paired_dm(node, cls, when, key, dropped)
                return
            size, source = self.draw_length(cls, node, random.Random("size|" + key))

        def emit(node=node, cls=cls, size=size):
            rng = self.rng if stream is None else stream
            entropy = stream
            if key is not None:
                rng = random.Random("gate|" + key)
                entropy = random.Random("object|" + key)
            if adaptive:
                # A candidate survives with probability floor/coefficient, so a node whose store
                # says the mesh is large sends proportionally less often.
                if rng.random() > self.congestion_floor / self.node_congestion(node):
                    return
            if cls.directed:
                self._emit_directed(node, cls, size, dropped,
                                    stream=random.Random("target|" + key) if key else stream,
                                    entropy=entropy)
                return
            if cls.archived:
                if dropped:
                    # The object entropy is drawn here too, so a dropped class leaves the stream
                    # where it would have been for every class after it.
                    rng.randbytes(size)
                    return
                if cls.name == "text" and (self.corrected_counts or self.replay_text_identity):
                    kwargs = {} if cls.invisible or self.origin_class == "hidden" else {
                        "prepare_object": lambda p: self.register_text(p, size, entropy)}
                    packet = self.mesh.originate(
                        node, cls.portnum, size, kind=cls.name, invisible=cls.invisible,
                        origin_class=self.origin_class, **kwargs)
                    if packet is not None and not cls.invisible:
                        self._count(cls.name, node)
                    return
                packet = self.mesh.originate(
                    node, cls.portnum, size, kind=cls.name, payload=None,
                    invisible=cls.invisible, origin_class=self.origin_class,
                )
                if packet is None:
                    return  # the node is offline; nothing was composed, so nothing is archived
                if self.warmup_until_ms and self.mesh.now < self.warmup_until_ms:
                    self.warmup_ids.add(packet.id)
                obj = self._make_object(
                    node, packet.id, size, packet=packet, kind=cls.name, stream=entropy
                )
                packet.payload = obj.message_hash
                self.objects[obj.message_hash] = obj
                self.class_order.setdefault(cls.name, []).append(obj.message_hash)
                if cls.name == "text":
                    self.text_order.append(obj.message_hash)
            else:
                if dropped:
                    return
                kwargs = (
                    {"position_interval_s": self.position_interval_s(node)}
                    if cls.name == "position"
                    else (
                        {"periodic_interval_s": self.telemetry_interval_s(node)}
                        if cls.name == "telemetry"
                        else {}
                    )
                )
                packet = self.mesh.originate(
                    node, cls.portnum, size, kind=cls.name, no_lora=cls.nolora,
                    hop_limit=0 if cls.hop_limit_zero else None,
                    skip_hop_policy=cls.hop_limit_zero, invisible=cls.invisible,
                    origin_class=self.origin_class, **kwargs
                )
                if packet is not None and self.warmup_until_ms and (
                    self.mesh.now < self.warmup_until_ms
                ):
                    self.warmup_ids.add(packet.id)
            if not cls.invisible:
                self._count(cls.name, node)

        if key is None:
            self.mesh.at(when, emit)
        else:
            def paired_emit():
                self.mesh.current_length_source = source
                try:
                    emit()
                finally:
                    self.mesh.current_length_source = None
            self.mesh.at(when, paired_emit)

    def _count(self, name, node):
        if self.warmup_until_ms and self.mesh.now < self.warmup_until_ms:
            return
        self.originated[name] = self.originated.get(name, 0) + 1
        role = self.mesh.nodes[node].role
        counts = self.originated_by_role.setdefault(name, {})
        counts[role] = counts.get(role, 0) + 1
        by_sender = self.originated_by_sender.setdefault(name, {})
        by_sender[node] = by_sender.get(node, 0) + 1
        self._note_origination(name)

    def role_counts(self):
        """How many nodes carry each role in this run."""
        counts = {}
        for node in self.mesh.nodes:
            counts[node.role] = counts.get(node.role, 0) + 1
        return counts

    def _note_origination(self, name):
        """Which time bin this packet was composed in. Inert unless `bin_ms` was set."""
        if not self.bin_ms:
            return
        slot = self.originated_bins.setdefault(int(self.mesh.now // self.bin_ms), {})
        slot[name] = slot.get(name, 0) + 1

    def _row_time_fields(self, message_hash):
        """The per-row margin and reference, drawn from the object's own hash.

        The hash is shared by every archive, so both compute the same window set; no draw is taken
        from the traffic stream, which would move the schedule.
        """
        digest = hashlib.blake2b(
            message_hash + b"SFPPROWAGE", digest_size=8
        ).digest()
        value = int.from_bytes(digest, "little")
        margin = 0
        if self.row_age_uncertainty_ms > 0:
            margin = value % (self.row_age_uncertainty_ms + 1)
        has_reference = True
        if self.no_time_reference_fraction > 0.0:
            share = (value >> 32) / float(1 << 32)
            has_reference = share >= self.no_time_reference_fraction
        return int(margin), has_reference

    def register_text(self, packet, size, stream, replayed=False):
        obj = self._make_object(packet.origin, packet.id, size, destination=packet.destination,
                                packet=packet, kind="text", stream=stream)
        packet.payload = obj.message_hash
        self.objects[obj.message_hash] = obj
        if self.mesh.now < self.warmup_until_ms:
            self.warmup_ids.add(packet.id)
            return
        self.text_provenance[packet.id] = (replayed, packet.origin_class, packet.replay_row)
        self.class_order.setdefault("text", []).append(obj.message_hash)
        self.text_order.append(obj.message_hash)

    def _make_object(
        self, node, packet_id, size, destination=BROADCAST, packet=None, kind="text",
        stream=None,
    ):
        """The object the archive would hold: ciphertext stands in at the same length.

        Length and uniqueness are all the hash needs, and the derivation is the firmware's.
        """
        encrypted = (self.rng if stream is None else stream).randbytes(size)
        message_hash = message_hash_of(encrypted, destination, node, packet_id)
        margin, has_reference = self._row_time_fields(message_hash)
        aead = bool(getattr(packet, "aead_channel", False))
        signed = bool(getattr(packet, "xeddsa_signed", False))
        if aead:
            auth_class = "aead"
        elif signed:
            auth_class = "verified"
        elif size + 66 + 16 > 255:
            auth_class = "too_long"
        else:
            auth_class = "unsigned"
        return TextObject(
            destination=destination,
            sender=node,
            packet_id=packet_id,
            rx_time=int(self.mesh.now),
            root_hash=self.root_hash,
            encrypted_bytes=encrypted,
            message_hash=message_hash,
            commit_hash=b"\x00" * HASH_SIZE,
            age_margin_ms=margin,
            has_reference=has_reference,
            signed=signed,
            auth_class=auth_class,
            kind=kind,
        )


# ---- directed classes (the westcoast/eastcoast captured mix) -----------------------------------------
# Rates are per node per hour from the westcoast capture; sizes are the eastcoast directed rows. A reply
# is caused by the packet it answers, so its own per_hour is 0 and `reply_to` names the request.
NEIGHBORINFO_APP = 71
ROUTING_APP = 5
TRACEROUTE_APP = 70

DIRECTED = ("nodeinfo_reply", "neighbourinfo", "pki_dm", "traceroute", "routing_ack", "position_request")

_WESTCOAST = (
    Class("nodeinfo_reply", NODEINFO_APP, 0.019, 105.5, 15, 1.0, directed=True,
          reply_to="nodeinfo", role_rates=(("CLIENT", 0.007), ("CLIENT_MUTE", 0.007),
          ("CLIENT_BASE", 0.004), ("ROUTER", 0.019), ("ROUTER_LATE", 0.019), ("REPEATER", 0.019))),
    Class("neighbourinfo", NEIGHBORINFO_APP, 0.0073, 42, 20, 1.0, directed=True,
          reply_to="neighbourinfo_periodic", role_rates=(("CLIENT", 0.002), ("CLIENT_MUTE", 0.002),
          ("CLIENT_BASE", 0.007), ("ROUTER", 0.025), ("ROUTER_LATE", 0.025), ("REPEATER", 0.025))),
    Class("pki_dm", TEXT_MESSAGE_APP, 0.0074, 76.9, 45, 1.0, directed=True,
          reply_to="user", role_rates=(("CLIENT", 0.0074), ("CLIENT_MUTE", 0.0074),
          ("CLIENT_BASE", 0.010), ("ROUTER", 0.021), ("ROUTER_LATE", 0.021), ("REPEATER", 0.0074))),
    Class("traceroute", TRACEROUTE_APP, 0.0046, 78.5, 35, 1.0, directed=True,
          reply_to="traceroute_request", role_rates=(("CLIENT", 0.0046), ("CLIENT_MUTE", 0.006),
          ("CLIENT_BASE", 0.0046), ("ROUTER", 0.010), ("ROUTER_LATE", 0.010), ("REPEATER", 0.0046))),
    Class("routing_ack", ROUTING_APP, 0.0034, 29.0, 0, 1.0, directed=True, reply_to="want_ack_packet"),
    Class("position_request", POSITION_APP, 0.0015, 45.1, 12, 1.0, directed=True,
          reply_to="position_request", role_rates=(("TRACKER", 0.002), ("TAK", 0.002))),
)
_EASTCOAST = (
    Class("nodeinfo_reply", NODEINFO_APP, 0.131, 105.5, 15, 1.0, directed=True, reply_to="nodeinfo"),
    Class("neighbourinfo", NEIGHBORINFO_APP, 0.000, 42, 20, 1.0, directed=True, reply_to="neighbourinfo_periodic"),
    Class("pki_dm", TEXT_MESSAGE_APP, 0.029, 76.9, 45, 1.0, directed=True, reply_to="user"),
    Class("traceroute", TRACEROUTE_APP, 0.032, 78.5, 35, 1.0, directed=True, reply_to="traceroute_request"),
    Class("routing_ack", ROUTING_APP, 0.013, 29.0, 0, 1.0, directed=True, reply_to="want_ack_packet"),
    Class("position_request", POSITION_APP, 0.004, 45.1, 12, 1.0, directed=True, reply_to="position_request"),
)

# Baymesh (westcoast) 21.7 d, mean per node per hour over all the role's nodes, so the share of a
# role that sends is already folded in. A role outside the table keeps its class's population rate.
OBSERVED_ROLE_SPREAD = {
    # share sending, p50 / p90 / max per hour among senders, and the all-node mean (the integral)
    "position": {
        CLIENT: (0.68, 0.17, 1.18, 6.6, 0.294),
        CLIENT_BASE: (0.75, 0.17, 1.57, 11.2, 0.524),
        CLIENT_MUTE: (0.47, 0.15, 0.62, 1.5, 0.126),
        ROUTER: (0.61, 0.08, 0.15, 1.1, 0.077),
        ROUTER_LATE: (0.67, 0.08, 1.27, 2.0, 0.243),
    },
    "telemetry": {
        CLIENT: (0.33, 0.15, 0.59, 2.1, 0.093),
        CLIENT_BASE: (0.39, 0.17, 0.64, 1.4, 0.111),
        CLIENT_MUTE: (0.26, 0.10, 0.52, 1.7, 0.050),
        ROUTER: (0.47, 0.17, 0.50, 2.0, 0.140),
        ROUTER_LATE: (0.49, 0.08, 0.46, 0.6, 0.092),
    },
    "nodeinfo": {
        CLIENT: (0.98, 0.12, 0.32, 1.7, 0.155),
        CLIENT_BASE: (0.99, 0.17, 0.33, 0.9, 0.191),
        CLIENT_MUTE: (0.96, 0.14, 0.32, 0.8, 0.165),
        ROUTER: (0.98, 0.27, 0.34, 1.9, 0.275),
        ROUTER_LATE: (0.95, 0.16, 0.33, 0.5, 0.171),
    },
}

# Broadcast classes as captured. These are the profile's own broadcast rates, so the share check
# reads the same mix a run uses. Text is the archived class and keeps DEFAULT_MIX's 40% emitters;
# its per_hour is the per-emitter rate that yields the captured per-node mean.
_OBSERVED = {
    "westcoast": (
                  Class("position", POSITION_APP, 0.155, 20, 4, 1.0, router_per_hour=1.0 / 12,
                        role_spread=tuple(OBSERVED_ROLE_SPREAD["position"].items())),
                  Class("telemetry", TELEMETRY_APP, 0.063, 24, 6, 1.0, router_per_hour=1.0 / 12,
                        role_spread=tuple(OBSERVED_ROLE_SPREAD["telemetry"].items())),
                  Class("nodeinfo", NODEINFO_APP, 0.086, 40, 8, 1.0, congestion_scaled=False,
                        role_spread=tuple(OBSERVED_ROLE_SPREAD["nodeinfo"].items())),
                  Class("text", TEXT_MESSAGE_APP, 0.0075, 53, 20, 0.4, archived=True)),
    "eastcoast": (Class("position", POSITION_APP, 0.196, 20, 4, 1.0, router_per_hour=1.0 / 12),
                  Class("telemetry", TELEMETRY_APP, 0.114, 24, 6, 1.0, router_per_hour=1.0 / 12),
                  Class("nodeinfo", NODEINFO_APP, 0.338, 40, 8, 1.0, congestion_scaled=False),
                  Class("text", TEXT_MESSAGE_APP, 0.2975, 53, 20, 0.4, archived=True)),
}
_PROFILE_DIR = Path(__file__).with_name("profiles")


ROUTING_RESIDUALS = ("ack", "nak_no_response", "nak_pki_unknown_pubkey",
                     "nak_no_channel", "nak_other_key", "nak_other", "route_request", "unknown")


def hidden_dm_mix(mix, model, nodes):
    """Replace independent routing offers with pooled transaction and residual rates."""
    if model.get("schema") != "sfpp-hidden-dm-v1" or model.get("nodes_count") != len(nodes):
        raise ValueError("hidden DM model does not match node count or schema")
    weights = model["size_weights"]
    if not weights or any(not 8 <= int(k) <= 227 or not math.isfinite(v) or v <= 0
                          for k, v in weights.items()):
        raise ValueError("invalid inferred DM length distribution")
    eligible = sum(not n.relay_only for n in nodes)
    if eligible < 2:
        raise ValueError("hidden DM model requires two eligible nodes")
    rates = {"hidden_dm": model["dm_per_hour"]}
    for kind, rate in model["residual_per_hour"].items():
        if kind not in ROUTING_RESIDUALS:
            raise ValueError("unknown residual routing outcome")
        rates["routing_residual_" + kind] = rate
    result = [cls for cls in mix if cls.name != "routing"]
    for name, rate in rates.items():
        if not math.isfinite(rate) or rate < 0:
            raise ValueError("invalid inferred routing rate")
        if rate == 0:
            continue
        dm = name == "hidden_dm"
        size = 48 if dm else 29 if name.endswith(("route_request", "unknown")) else 13
        result.append(Class(name, 1 if dm else 5, rate, size, 0, 1.0,
                            directed=True, invisible=dm, congestion_scaled=False,
                            node_rates=tuple((i, rate / eligible if not n.relay_only else 0)
                                             for i, n in enumerate(nodes))))
    return tuple(result)


def _class_from_json(row):
    return Class(
        name=row["name"],
        portnum=int(row["portnum"]),
        per_hour=float(row["per_hour"]),
        mean_bytes=float(row["mean_bytes"]),
        sigma_bytes=float(row["sigma_bytes"]),
        node_fraction=float(row.get("node_fraction", 1.0)),
        archived=bool(row.get("archived", False)),
        directed=bool(row.get("directed", False)),
        congestion_scaled=bool(row.get("congestion_scaled", True)),
        router_per_hour=row.get("router_per_hour"),
        reply_to=row.get("reply_to"),
        role_rates=tuple((k, float(v)) for k, v in (row.get("role_rates") or {}).items()),
        role_spread=tuple(
            (k, tuple(float(x) for x in v))
            for k, v in (row.get("role_spread") or {}).items()
        ),
        nolora=bool(row.get("nolora", False)),
        node_rates=tuple((int(k), float(v)) for k, v in (row.get("node_rates") or {}).items()),
        hop_limit_zero=bool(row.get("hop_limit_zero", False)),
    )


def _profile_file(name):
    return "westcoast-capture" if name == "default" else name


def load_profile(name):
    """The checked-in capture profile. The file is the source of truth for the neutral default."""
    path = _PROFILE_DIR / f"{_profile_file(name)}.json"
    data = json.loads(path.read_text())
    return tuple(_class_from_json(row) for row in data["classes"])


def profile_exists(name):
    return (_PROFILE_DIR / f"{_profile_file(name)}.json").exists()


def profile_document(name):
    return json.loads((_PROFILE_DIR / f"{_profile_file(name)}.json").read_text())


def profile_external_busy(name):
    """Per-world-node external busy remainder (points of channel time) from the profile."""
    path = _PROFILE_DIR / f"{_profile_file(name)}.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except Exception:
        return {}
    return {int(k): float(v) for k, v in (data.get("external_busy") or {}).items()}


_CAPTURE = load_profile("westcoast-capture")
_NOEXTERNAL = load_profile("westcoast-capture-noexternal")
_OUTSIDE = load_profile("westcoast-capture-outside")
_SCALE35 = load_profile("westcoast-capture-scale35")
_LINE3 = load_profile("westcoast-capture-noexternal-line3")
_NEUTRAL = load_profile("neutral")
_PROFILES = {
    "default": _CAPTURE,
    "neutral": _NEUTRAL,
    "westcoast-capture-noexternal": _NOEXTERNAL,
    "westcoast-capture-outside": _OUTSIDE,
    "westcoast-capture-scale35": _SCALE35,
    "westcoast-capture-noexternal-line3": _LINE3,
    "broadcast-only": tuple(DEFAULT_MIX),
    "westcoast": tuple(_OBSERVED["westcoast"]) + _WESTCOAST,
    "eastcoast": tuple(_OBSERVED["eastcoast"]) + _EASTCOAST,
}
for _lp in sorted((Path(__file__).resolve().parent / "profiles").glob("*line8-*.json")):
    _PROFILES[_lp.stem] = load_profile(_lp.stem)
for _lp in sorted((Path(__file__).resolve().parent / "profiles").glob("*nobit-filtered.json")):
    _PROFILES[_lp.stem] = load_profile(_lp.stem)
for _lp in sorted((Path(__file__).resolve().parent / "profiles").glob("*relays-measured.json")):
    _PROFILES[_lp.stem] = load_profile(_lp.stem)
for _lp in sorted((Path(__file__).resolve().parent / "profiles").glob("*fitpool.json")):
    _PROFILES[_lp.stem] = load_profile(_lp.stem)
PROFILES = tuple(_PROFILES)


def observed_mix(name):
    """The profile's own broadcast and directed classes (the share check and the run's mix)."""
    return mix_for_profile(name)


def _hop_map_index(value, label):
    if isinstance(value, bool):
        raise ValueError(f"source hop map {label} is not an integer: {value!r}")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"source hop map {label} is not an integer: {value!r}") from exc


def validate_source_hop_map(mapping, node_count):
    """Validate a dense-world index map and return (old_to_new, removed, in_world_new)."""
    if not isinstance(mapping, dict):
        raise ValueError("source hop map must be a JSON object")
    schema = mapping.get("schema")
    if schema is not None and schema != "sfpp-index-map-v1":
        raise ValueError(f"source hop map schema {schema!r} is not sfpp-index-map-v1")
    raw = mapping.get("old_to_new")
    if not isinstance(raw, dict) or not raw:
        raise ValueError("source hop map needs a non-empty old_to_new object")
    old_to_new = {}
    targets = set()
    for key, value in raw.items():
        old = _hop_map_index(key, "old index")
        new = _hop_map_index(value, f"new index for {old}")
        if old < 0:
            raise ValueError(f"source hop map old index {old} is negative")
        if new < 0 or new >= node_count:
            raise ValueError(
                f"source hop map new index {new} outside this world's {node_count} nodes")
        if old in old_to_new:
            raise ValueError(f"source hop map has duplicate old index {old}")
        if new in targets:
            raise ValueError(f"source hop map maps two old indices to new index {new}")
        old_to_new[old] = new
        targets.add(new)
    if "in_world_new" not in mapping:
        raise ValueError("source hop map needs in_world_new")
    in_world_new = _hop_map_index(mapping["in_world_new"], "in_world_new")
    if in_world_new <= 0 or in_world_new > node_count:
        raise ValueError(
            f"source hop map in_world_new {in_world_new} outside 1..{node_count}")
    raw_removed = mapping.get("removed_nobit_old") or []
    if not isinstance(raw_removed, list):
        raise ValueError("source hop map removed_nobit_old must be a list")
    removed = {_hop_map_index(x, "removed index") for x in raw_removed}
    if in_world_new != len(targets) or targets != set(range(in_world_new)):
        raise ValueError(
            "source hop map old_to_new does not cover 0..in_world_new-1 exactly once")
    if "in_world_old" in mapping:
        in_world_old = _hop_map_index(mapping["in_world_old"], "in_world_old")
        if in_world_old <= 0:
            raise ValueError(f"source hop map in_world_old {in_world_old} is not positive")
        if any(old >= in_world_old for old in old_to_new):
            raise ValueError(
                "source hop map maps an old index outside in_world_old")
        if any(old >= in_world_old for old in removed):
            raise ValueError(
                "source hop map removes an old index outside in_world_old")
        if removed & set(old_to_new):
            raise ValueError("source hop map both maps and removes an old index")
        mapped_in = {old for old in old_to_new if old < in_world_old}
        if len(mapped_in) != in_world_new:
            raise ValueError(
                f"source hop map in_world_new {in_world_new} does not match "
                f"{len(mapped_in)} mapped in-world old indices")
    return old_to_new, removed, in_world_new


def apply_source_fit(mesh, path, in_world=None, hop_map=None, profile=None):
    """Use the fit window's measured per-source hop_start and active-source set.

    The fit window is the only source: a held-out replay is refused. Sources absent from the
    window originate nothing (relay-only), and each active source's configured hop limit is the
    mode of its measured hop_limit (ties choose the lowest hop). A dense-world index map
    translates the replay's old src indices and drops removed senders; `in_world` then defaults
    to the map's new in-world count, else to the world's node count. A profile may declare
    `source_fit_active_senders` (the capture sender set that the profile's per-node rates
    cover); when present it replaces the replay-derived active set so senders with only
    non-broadcast capture traffic are not made relay-only. Profiles without that key keep the
    legacy replay-derived set byte-identical.
    """
    path = Path(path)
    if path.name.endswith("heldout-replay.json"):
        raise ValueError("source-fit must be the fit window, not the held-out replay")
    mapping = None
    map_hash = None
    old_to_new = {}
    removed = set()
    if hop_map is not None:
        mapping = hop_map
        old_to_new, removed, map_in_world = validate_source_hop_map(
            mapping, len(mesh.nodes))
        map_hash = hashlib.sha256(
            json.dumps(mapping, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if in_world is None:
            in_world = map_in_world
    if in_world is None:
        in_world = len(mesh.nodes)
    if isinstance(in_world, bool) or not isinstance(in_world, int) or not 0 < in_world <= len(mesh.nodes):
        raise ValueError(
            f"source-fit in_world {in_world!r} outside 1..{len(mesh.nodes)}")
    from . import replay as replay_mod
    data = replay_mod.load(path)
    if mapping is not None:
        declared = int(mapping.get("in_world_new") or 0)
        sources = [int(p["src"]) for p in data.get("packets") or []
                   if p.get("src") is not None and not p.get("proxy") and not p.get("tail")
                   and not p.get("synthetic")]
        if declared and declared == len(mesh.nodes) and sources and max(sources) < declared:
            raise ValueError(
                "source hop map is for a world-indexed replay: in_world_new "
                f"{declared} matches this world's {len(mesh.nodes)} nodes and every replay "
                "source already fits inside it; omit --source-hop-map")
    by_source = collections.defaultdict(list)
    for packet in data.get("packets") or []:
        if packet.get("proxy") or packet.get("tail"):
            continue
        src = packet.get("src")
        hop = packet.get("hop_limit")
        if src is None or hop is None:
            continue
        src = int(src)
        if mapping is not None:
            if src in removed:
                continue
            src = old_to_new.get(src)
            if src is None:
                continue
        if src >= in_world:
            continue
        by_source[src].append(int(hop))
    hops = {}
    for src, values in by_source.items():
        counts = collections.Counter(values)
        hops[src] = min(counts, key=lambda hop: (-counts[hop], hop))
    active = set(by_source)
    declared = None if profile is None else profile.get("source_fit_active_senders")
    if declared is not None:
        active = set()
        for value in declared:
            index = int(value)
            if index < 0 or index >= len(mesh.nodes):
                raise ValueError(
                    "source_fit_active_senders entry outside this world: "
                    f"{index} of {len(mesh.nodes)} nodes"
                )
            active.add(index)
    if mesh.node_hop_limit is None:
        mesh.node_hop_limit = [3] * len(mesh.nodes)
    for src, hop in hops.items():
        if src < len(mesh.nodes):
            mesh.node_hop_limit[src] = hop
    for index, node in enumerate(mesh.nodes):
        if index < in_world:
            node.relay_only = index not in active
    mesh.source_fit_setup = {
        "path": str(path),
        "active_sources": len(active),
        "source_hop_start": {str(src): hop for src, hop in sorted(hops.items())},
    }
    if map_hash is not None:
        mesh.source_fit_setup["source_hop_map_sha256"] = map_hash
    if declared is not None:
        mesh.source_fit_setup["active_senders_from_profile"] = True
    return mesh.source_fit_setup


def check_profile_world(mix, nodes, world=None):
    """Refuse per-node rates that this world cannot use.

    `class_rate` returns a class's `role_spread` first, so a class that carries a spread never
    reads its `node_rates`; those keys are checked here only when they are effective. A key must
    name a node in the world. Keys on relay-only nodes are allowed: `class_rate` returns zero for
    those nodes before it looks at any rate, and the outside worlds carry them by construction.
    """
    problems = []
    count = len(nodes)
    for cls in mix:
        if getattr(cls, "role_spread", ()) or not cls.node_rates:
            continue
        for index, _rate in cls.node_rates:
            if index < 0 or index >= count:
                problems.append(f"{cls.name}: node index {index} outside 0..{count - 1}")
    if problems:
        where = f" for {world}" if world else ""
        raise ValueError(
            "traffic profile does not match the world" + where + ": "
            + "; ".join(problems[:5])
        )


def node_table_hash(nodes):
    """A short hash of the world's node index/role table, stable across directory renames."""
    rows = []
    for node in nodes:
        if isinstance(node, dict):
            index = int(node["index"])
            role = str(node.get("role") or CLIENT)
        else:
            index = int(node.index)
            role = str(node.role)
        rows.append((index, role))
    rows.sort()
    return hashlib.sha256(
        "\n".join(f"{index}:{role}" for index, role in rows).encode()
    ).hexdigest()[:12]


def _profile_has_node_rates(profile):
    for cls in profile.get("classes") or []:
        if cls.get("role_spread"):
            continue
        if cls.get("node_rates"):
            return True
    return bool(profile.get("external_busy"))


def _profile_mapping(profile, nodes, world=None):
    """The profile's old-index space to this run's, or None when they already agree.

    Profiles are keyed by node count and the short hash of the node index/role table. A filtered
    world's index map carries its base world's count and table; matching those translates the
    profile's old indices to the run's dense ones. Anything else is refused, not dropped.
    """
    if not _profile_has_node_rates(profile):
        return None
    name = str(profile.get("name") or "<profile>")
    hint = str(profile.get("world") or "<undeclared>")
    count = profile.get("node_count")
    table = profile.get("node_table")
    if count is None or not table:
        raise ValueError(
            f"traffic profile {name!r} carries per-node rates but declares no "
            "node_count/node_table"
        )
    count = int(count)
    table = str(table)
    run_count = len(nodes)
    run_table = node_table_hash(nodes)
    if count == run_count and table == run_table:
        return None
    mapping = None
    base_count = None
    base_table = None
    if world:
        map_path = Path(world).parent / "index_map.json"
        if map_path.exists():
            data = json.loads(map_path.read_text(encoding="utf-8"))
            mapping = {
                int(key): int(value)
                for key, value in (data.get("old_to_new") or {}).items()
            }
            base_count = data.get("base_node_count")
            if base_count is None and mapping:
                base_count = max(mapping) + 1
            base_count = int(base_count) if base_count is not None else None
            base_table = data.get("base_node_table")
    if mapping is not None and count == base_count and table == str(base_table):
        return mapping
    run_where = repr(Path(world).name) if world else "a generated world"
    raise ValueError(
        f"traffic profile {name!r} is keyed to world {hint!r} "
        f"({count} nodes, table {table}); this run is {run_where} "
        f"({run_count} nodes, table {run_table}) and no index map connects them; "
        "use a profile keyed to this world or 'neutral'"
    )


def _fit_key(index, mapping, nodes, path, problems):
    if mapping is None:
        if index < 0 or index >= len(nodes):
            problems.append(f"{path}: node index {index} outside 0..{len(nodes) - 1}")
        return index
    if index not in mapping:
        problems.append(f"{path}: node index {index} removed from the filtered world")
        return None
    new_index = mapping[index]
    if new_index < 0 or new_index >= len(nodes):
        problems.append(f"{path}: node index {index} maps outside 0..{len(nodes) - 1}")
        return None
    return new_index


def _fit_problem(profile, problems):
    name = str(profile.get("name") or "<profile>")
    raise ValueError(
        f"traffic profile {name!r} does not fit the world: " + "; ".join(problems[:5])
    )


def default_profile_for_world(world=None):
    """The profile used when none is named: `default` only when it fits this world.

    A generated or scenario world has no file, and a world with a different node table cannot
    use the capture profile's per-node rates, so both fall back to the world-neutral `neutral`.
    """
    if not world:
        return "neutral"
    try:
        data = json.loads(Path(world).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "default"
    nodes = data.get("nodes") or []
    if not nodes:
        return "default"
    try:
        fit_profile_to_world(profile_document("default"), nodes, world=world)
    except ValueError:
        return "neutral"
    return "default"


def fit_profile_to_world(profile, nodes, world=None):
    """Copy a profile with its node_rates and external_busy keyed to this run's indices."""
    mapping = _profile_mapping(profile, nodes, world)
    out = json.loads(json.dumps(profile))
    problems = []
    for cls in out.get("classes") or []:
        rates = cls.get("node_rates") or {}
        if not rates or cls.get("role_spread"):
            continue
        new_rates = {}
        for key, rate in rates.items():
            new_index = _fit_key(int(key), mapping, nodes, cls.get("name"), problems)
            if new_index is not None:
                new_rates[str(new_index)] = rate
        cls["node_rates"] = new_rates
    busy = out.get("external_busy") or {}
    if busy:
        new_busy = {}
        for key, value in busy.items():
            new_index = _fit_key(int(key), mapping, nodes, "external_busy", problems)
            if new_index is not None:
                new_busy[str(new_index)] = value
        out["external_busy"] = new_busy
    if problems:
        _fit_problem(profile, problems)
    return out


def apply_profile_to_mix(mix, profile, nodes, world=None):
    """Translate an already-built Class tuple to this world's indices, or refuse."""
    mapping = _profile_mapping(profile, nodes, world)
    problems = []
    out = []
    for cls in mix:
        if getattr(cls, "role_spread", ()) or not cls.node_rates:
            out.append(cls)
            continue
        new_rates = []
        for index, rate in cls.node_rates:
            new_index = _fit_key(index, mapping, nodes, cls.name, problems)
            if new_index is not None:
                new_rates.append((new_index, rate))
        out.append(replace(cls, node_rates=tuple(new_rates)))
    if problems:
        _fit_problem(profile, problems)
    return tuple(out)


def mix_for_profile(name):
    """The named profile's classes. `default` is the checked-in capture profile; `broadcast-only`
    is the old position/telemetry/NodeInfo/text mix with no directed or NO_LORA traffic."""
    if name not in _PROFILES:
        raise ValueError(f"unknown traffic profile {name!r}; choose {sorted(_PROFILES)}")
    return tuple(_PROFILES[name])


def packet_shares(mix):
    """Share of originated packets per class, from the per-node rates and emitting share."""
    weight = {c.name: c.per_hour * c.node_fraction for c in mix}
    total = sum(weight.values()) or 1.0
    return {name: w / total for name, w in weight.items()}
