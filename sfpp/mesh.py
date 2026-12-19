"""The radio underneath the sketch: nodes, links, airtime, collisions, managed flood.

The physics is Meshtasticator's - estimate_path_loss() for who hears whom, airtime() for how long a
packet holds the channel, and its empirical SNR-to-PER curve for marginal links - wrapped in an event
loop implementing the firmware's own rules: CAD before transmit, SNR-weighted rebroadcast delay,
duplicate suppression, and cancelling a pending rebroadcast on hearing someone else do it first.

Where each rule comes from: RadioInterface for the contention window and the retransmission timer,
MeshPacketQueue and RadioLibInterface for queue order and the deferred `tx_after` window,
FloodingRouter for who may cancel a dupe, Router::shouldDecrementHopLimit for when a hop is free,
NextHopRouter for directed delivery and its fallback to flooding.

Profile selects which release series' rules to obey - see Profile for what differs between them.
Everything the SR protocol sends goes through here and is charged for.
"""

import bisect
import hashlib
import heapq
import json
import math
import os
import random
import sys
from collections import OrderedDict, deque
from statistics import NormalDist

from .vendor import ensure_on_path

ensure_on_path()

from . import utilgate as UG
from .wire_lengths import routing_data_length, traceroute_payload_field_size
from .transactions import Transactions

BROADCAST = 0xFFFFFFFF
NO_NEXT_HOP_PREFERENCE = 0

# Roles, with the firmware's rebroadcast semantics: who relays early, who relays late, who relays
# only for a favourite, and who never relays at all. TRANSPORT.md.
CLIENT = "CLIENT"
ROUTER = "ROUTER"
ROUTER_LATE = "ROUTER_LATE"
CLIENT_BASE = "CLIENT_BASE"
CLIENT_HIDDEN = "CLIENT_HIDDEN"
CLIENT_MUTE = "CLIENT_MUTE"
REPEATER = "REPEATER"

# Roles the firmware treats as router-like for hop preservation (Router::shouldDecrementHopLimit)
# and for refusing to cancel a dupe (FloodingRouter::roleAllowsCancelingDupe).
ROUTER_LIKE = (ROUTER, ROUTER_LATE, CLIENT_BASE)

# config.device.rebroadcast_mode. Only the ones that change what gets relayed are modelled.
REBROADCAST_ALL = "ALL"
REBROADCAST_ALL_SKIP_DECODING = "ALL_SKIP_DECODING"
REBROADCAST_LOCAL_ONLY = "LOCAL_ONLY"
REBROADCAST_KNOWN_ONLY = "KNOWN_ONLY"
REBROADCAST_NONE = "NONE"
REBROADCAST_CORE_PORTNUMS_ONLY = "CORE_PORTNUMS_ONLY"

# Router.cpp: the portnums CORE_PORTNUMS_ONLY lets through - text (1, 7), position, nodeinfo, routing,
# admin, waypoint, alert, key verification, store-and-forward (65), telemetry and traceroute.
CORE_PORTNUMS = frozenset({1, 3, 4, 5, 6, 7, 8, 11, 12, 65, 67, 70})
# STORE_FORWARD_PLUSPLUS_APP joined that list in #9127 (v2.7.18); before it, a router in that mode
# dropped every SF++ advert and replay. Gated by the profile flag `core_portnums_sfpp`.
CORE_PORTNUM_SFPP = 35

# RadioInterface.h: the window is sized from SNR so the distant nodes go first. This tree's
# values; CW_BOUNDS and SNR_BOUNDS carry the earlier series.
CW_MIN, CW_MAX = 3, 8
SNR_MIN_DB, SNR_MAX_DB = -20.0, 10.0
# Per-packet SNR jitter. A link with its own observed spread uses that; everyone else uses this,
# which is close to the median of the observed NE links (1.3 dB) and off unless asked for.
SNR_JITTER_DEFAULT_SD_DB = 1.5
JITTER_SALT = 0x534E524A  # "SNRJ"

# RadioInterface.h: the CAD window is a property of the radio, not the region. The firmware's
# modern sub-GHz parts all scan four symbols (SX126x, LR11x0, LR20x0) and only the RF95/SX127x
# scans two; 2.4 GHz parts scan eight. The sim's platform names are MCUs, so every board in the
# census maps to the modern family; a test or a future board census can name an RF95 explicitly.
RADIO_CAD_SYMBOLS = {"sx126x": 4, "lr11x0": 4, "lr20x0": 4, "rf95": 2}
RADIO_CAD_WIDE_SYMBOLS = {"sx126x": 8, "lr11x0": 8, "lr20x0": 8, "rf95": 8}
PLATFORM_RADIO = {
    "stm32wl": "sx126x",  # STM32WL is the SX126x modem
    "nrf52840": "sx126x",
    "esp32s3_4mb": "sx126x",
    "esp32s3_8mb": "sx126x",
    "esp32s3_16mb": "sx126x",
}
DEFAULT_RADIO = "sx126x"

# meshtastic_MeshPacket_Priority: the values the queue order distinguishes. RESPONSE and HIGH
# are applied by Router::fixPriority to an UNSET client packet; see MeshPacketQueue.cpp:43-67.
PRIORITY_BACKGROUND = 10
PRIORITY_DEFAULT = 64
PRIORITY_RELIABLE = 70
PRIORITY_RESPONSE = 80
PRIORITY_HIGH = 100
PRIORITY_ACK = 120

# The release series a Profile can be named for, each carrying the rules of that series' final
# release. FEATURE_TAG records the release each mechanism shipped in. TRANSPORT.md.
VERSIONS = ("2.4", "2.5", "2.6", "2.7", "2.8")

# RadioInterface.h CWmin/CWmax per series and the SNR range getCWsize maps onto them. Both moved
# across 2.5 and 2.6, which shifts every rebroadcast delay on a strong link. TRANSPORT.md.
CW_BOUNDS = {"2.4": (2, 8), "2.5": (2, 7), "2.6": (3, 8), "2.7": (3, 8), "2.8": (3, 8)}
SNR_BOUNDS = {
    "2.4": (-20.0, 15.0),
    "2.5": (-20.0, 15.0),
    "2.6": (-20.0, 10.0),
    "2.7": (-20.0, 10.0),
    "2.8": (-20.0, 10.0),
}

# Behaviour no release turns on. A run with any of these engaged is measuring a proposal, not
# firmware, and `Profile.engaged_proposals` puts that in the report so it cannot be read as one.
PROPOSALS = {
    "extra_repeats": "the extra-repeats branch's RepeatScalingModule",
    "early_flood_on_unverified": "M4, compiled out at NEXTHOP_EARLY_FLOOD_ON_UNVERIFIED 0",
    "coding_rate_ladder": "on a branch",
    "coding_rate_var": "no release picks a coding rate per link",
    "tx_power_var": "no release picks a transmit power per packet",
    "exhaust_hops": "off in every profile, no release path",
    "event_relay_hop_limit": "None in every profile",
}

# The earliest series whose profile carries each mechanism, and the release it shipped in. Read off
# the tags in this repository rather than remembered. EXPECTED_TAG stands where the mechanism is in
# the tree and its series has not been released yet: "unknown" is not a state a register should
# have, and a bare None read as "unreleased forever" rather than "not tagged yet". Replace each with
# the real tag when the series ships - the test below pins that every value is one or the other.
# In this tree, in a series with no release yet. Not a claim that it shipped.
EXPECTED_TAG = "v2.8.0-expected"

FEATURE_TAG = {
    "core_portnums_mode": ("2.5", "v2.5.8"),
    "core_portnums_sfpp": ("2.7", "v2.7.18"),
    "queue_late_first": ("2.5", "v2.5.18"),
    "late_window": ("2.5", "v2.5.18"),
    "router_late_role": ("2.5", "v2.5.18"),
    "next_hop_routing": ("2.6", "v2.6.0"),
    "client_base_role": ("2.7", "v2.7.9"),
    "role_aware_cancel": ("2.7", "v2.7.10"),
    "preserve_hops": ("2.7", "v2.7.11"),
    "hop_upgrade": ("2.7", "v2.7.13"),
    "next_hop_learning": ("2.7", "v2.7.13"),
    "traceroute_learning": ("2.7", "v2.7.13"),
    "traceroute_corroboration": ("2.8", EXPECTED_TAG),
    "route_cache": ("2.8", EXPECTED_TAG),
    "adopt_hop_recommendation": ("2.8", EXPECTED_TAG),
    "resolve_ambiguity": ("2.8", EXPECTED_TAG),
    "route_health": ("2.8", EXPECTED_TAG),
    "warm_store": ("2.8", EXPECTED_TAG),
    "signing": ("2.8", EXPECTED_TAG),
    "hop_scaling": ("2.8", EXPECTED_TAG),
    "opaque_relay": ("2.8", EXPECTED_TAG),
    "congestion_clamp": ("2.8", EXPECTED_TAG),
}

# RadioInterface::getRetransmissionMsec - time to construct, process and reconstruct a packet.
PROCESSING_TIME_MSEC = 4500.0

# NextHopRouter.h. Broadcasts get three attempts, a directed delivery five.
NUM_RELIABLE_RETX = 3
NUM_RELIABLE_UNICAST_ATTEMPTS = 5

# NextHopRouter.h: a learned route not confirmed for this long, or failing this many directed
# deliveries in a row, decays back to flooding rather than being trusted on the next DM.
ROUTE_TTL_MSEC = 30 * 60 * 1000.0
ROUTE_FAILURE_THRESHOLD = 3
ROUTE_HEALTH_MAX = 32

# PacketHistory keeps up to three relayers per record; next-hop learning reads them.
MAX_RELAYERS = 3

# WarmNodeStore.h: the low WARM_META_BITS of `last_heard` carry role, protected category and the
# XEdDSA-signed flag, so the timestamp left in the high bits has a 128-second resolution.
WARM_META_BITS = 7
WARM_TIME_QUANTUM_MS = (1 << WARM_META_BITS) * 1000.0


def warm_quantise(last_heard_ms):
    """Drop the bits the warm tier's metadata occupies, as warmTimeOf() does."""
    return (last_heard_ms // WARM_TIME_QUANTUM_MS) * WARM_TIME_QUANTUM_MS


# WARM_NODE_COUNT, which keys on memory class where these platform names are flash-derived, so
# the two do not line up exactly. TRANSPORT.md; warm_num_nodes overrides it outright.
PLATFORM_WARM_STORE = {
    "stm32wl": 0,
    "esp32s3_4mb": 150,
    "nrf52840": 100,
    "esp32s3_8mb": 150,
    "esp32s3_16mb": 2000,
}

# TRAFFIC_MANAGEMENT_CACHE_SIZE, the cold tier: it can answer the inbound-decrypt path but is
# never authoritative. Keyed on memory class like the warm tier.
PLATFORM_COLD_CACHE = {
    "stm32wl": 0,
    "esp32s3_4mb": 500,
    "nrf52840": 250,
    "esp32s3_8mb": 500,
    "esp32s3_16mb": 2048,
}

# CryptoEngine.h and RadioInterface.h: 64 bytes plus two for the protobuf field, so a Data
# payload signs only under 173 bytes - the gate signedDataFits() applies. TRANSPORT.md.
XEDDSA_SIGNATURE_SIZE = 64
XEDDSA_SIGNATURE_FIELD_BYTES = XEDDSA_SIGNATURE_SIZE + 2
MAX_LORA_PAYLOAD_LEN = 255
MESHTASTIC_HEADER_LENGTH = 16

# config.security.packet_signature_policy, applied by the receiver.
SIGNATURE_POLICY_COMPATIBLE = "COMPATIBLE"
SIGNATURE_POLICY_BALANCED = "BALANCED"
SIGNATURE_POLICY_STRICT = "STRICT"


def signed_data_fits(length):
    """Router.cpp signedDataFits - would this payload still fit a frame with a signature on it?"""
    return (
        length + XEDDSA_SIGNATURE_FIELD_BYTES + MESHTASTIC_HEADER_LENGTH
        <= MAX_LORA_PAYLOAD_LEN
    )


# RepeatScalingModule, branch `extra-repeats`: text tolerates a second copy because it is the one
# class with no ACK behind it. The module's own thresholds, none of them validated.
# RepeatScalingModule::DUPE_COUNT_TRACKER_SIZE = MAX_TX_QUEUE (16) in the firmware branch.
REPEAT_TRACKER_SIZE = 16
REPEAT_THRESHOLD_TEXT = 2
REPEAT_THRESHOLD_DEFAULT = 1
BUSY_CHANNEL_UTIL_PERCENT = 10.0
BUSY_AIR_UTIL_TX_PERCENT = 4.0
BUSY_DIRECT_ACTIVE_NODES = 10
# mesh.proto: the periodic modules the firmware's channel-utilisation gate applies to.
PERIODIC_GATE_PORTNUMS = (3, 4, 67)  # POSITION_APP, NODEINFO_APP, TELEMETRY_APP
# The firmware's position dedup window, 6-minute cache tick and 4x TTL, and the sender's
# stationary floor (Default.h:26,46; TrafficManagementModule.h:201).
FIRMWARE_POSITION_DEDUP_MS = 6 * 60 * 60 * 1000.0
FIRMWARE_POS_TICK_MS = 360_000.0
FIRMWARE_POS_TTL_TICKS = 240
FIRMWARE_POSITION_FLOOR_S = 6 * 60 * 60 + 6 * 60
FIRMWARE_TRACKER_DEDUP_MS = 60 * 60 * 1000.0
FIRMWARE_LOST_FOUND_DEDUP_MS = 15 * 60 * 1000.0
# A gate-refused periodic send keeps its occurrence and comes back at the module's own tick:
# PositionModule.cpp:475 returns RUNONCE_INTERVAL (5 s), device telemetry returns its 60 s
# phone interval with the send stamp unchanged; NodeInfo waits a full interval (NodeInfoModule.cpp:242).
FIRMWARE_POSITION_RETRY_MS = 5_000.0
FIRMWARE_TELEMETRY_RETRY_MS = 60_000.0
PERIODIC_GATE_RETRY_MS = {
    "position": FIRMWARE_POSITION_RETRY_MS,
    "telemetry": FIRMWARE_TELEMETRY_RETRY_MS,
}
# TrafficManagementModule: 19-bit position precision is the firmware default, and
# 2^(32-19) * 1e-7 degrees is about 91 m at 111.32 km/degree. The sim world is planar metres,
# so the same cell is used on x/y; this is the one translation in the dedup model.
POSITION_PRECISION_CELL_M = (2 ** (32 - 19)) * 1e-7 * 111_320.0


def position_fingerprint(x, y):
    """TrafficManagementModule::computePositionFingerprint on the sim's planar coordinates.

    The firmware hashes the low four bits of the truncated latitude and longitude cell, with 0
    remapped to 0xFF as the "not seen" sentinel (TrafficManagementModule.cpp:1048-1068,
    1317-1323). A cell is about 91 m at the 19-bit default; a moved node crosses it.
    """
    lat_cell = int(math.floor(y / POSITION_PRECISION_CELL_M))
    lon_cell = int(math.floor(x / POSITION_PRECISION_CELL_M))
    fingerprint = ((lat_cell & 0xF) << 4) | (lon_cell & 0xF)
    return fingerprint or 0xFF


def unit_interval(*parts):
    """A deterministic draw in [0, 1) from the parts; stable across seeds."""
    digest = hashlib.sha256("|".join(str(part) for part in parts).encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64
# NextHopRouter.h: NUM_INTERMEDIATE_RETX, the attempts a relay gives a directed copy.
NUM_INTERMEDIATE_RETX = 3

# mesh.proto portnums the transport itself reads. NodeInfo is the one that carries a public key, so
# it is where a node learns whom it can encrypt to.
POSITION_PORTNUM = 3
NODEINFO_PORTNUM = 4
POSITION_PORTNUM = 3
ROUTING_PORTNUM = 5  # ROUTING_APP, which is what an ACK is
TELEMETRY_PORTNUM = 67
NEIGHBORINFO_PORTNUM = 71
KEY_VERIFICATION_PORTNUM = 12  # KEY_VERIFICATION_APP, exempt from STRICT like routing
TRACEROUTE_PORTNUM = 70  # TRACEROUTE_APP, whose payload is a RouteDiscovery
ADMIN_PORTNUM = 6  # ADMIN_APP. PKI-encrypted to the target, so it needs the target's key

# Baymesh 6 h hearings, per-packet mode of hop_start across observers (11.8 % of packets
# conflict; mode is used, max breaks a tie). 4,229 packets. The base builds one deterministic
# per-node limit from this; HopScaling may lower it per packet.
OBSERVED_HOP_START_MATRIX = {
    # Baymesh 6 h hearings, role x portnum class, mode hop_start across observers (11.8 % of
    # packets conflict). Percentages after dropping hs0/1/2 for every class except neighbour
    # info; the assignment renormalises the remaining values per row.
    ("ROUTER", "position"): (47, {3: 59.6, 5: 10.6, 6: 2.1, 7: 27.7}),
    ("ROUTER", "nodeinfo"): (112, {3: 36.6, 4: 4.5, 5: 11.6, 6: 3.6, 7: 41.1}),
    ("ROUTER", "telemetry"): (89, {3: 43.8, 4: 2.2, 5: 16.9, 6: 1.1, 7: 31.5}),
    ("ROUTER_LATE", "position"): (55, {3: 18.2, 5: 29.1, 6: 3.6, 7: 49.1}),
    ("ROUTER_LATE", "nodeinfo"): (44, {3: 15.9, 4: 6.8, 5: 15.9, 6: 2.3, 7: 56.8}),
    ("ROUTER_LATE", "telemetry"): (24, {3: 20.8, 4: 8.3, 5: 33.3, 7: 33.3}),
    ("CLIENT_BASE", "position"): (676, {3: 8.7, 4: 39.1, 5: 7.8, 6: 5.5, 7: 38.0}),
    ("CLIENT_BASE", "nodeinfo"): (235, {3: 9.4, 4: 18.3, 5: 15.3, 6: 12.3, 7: 43.8}),
    ("CLIENT_BASE", "telemetry"): (141, {3: 12.1, 4: 14.2, 5: 17.0, 6: 14.2, 7: 36.9}),
    ("CLIENT_BASE", "traceroute"): (29, {4: 37.9, 5: 31.0, 6: 6.9, 7: 24.1}),
    ("CLIENT_BASE", "neighborinfo"): (23, {4: 30.4, 5: 8.7, 6: 17.4, 7: 43.5}),
    ("CLIENT_BASE", "other"): (24, {7: 100.0}),
    ("CLIENT_MUTE", "position"): (101, {3: 23.8, 5: 9.9, 6: 6.9, 7: 55.4}),
    ("CLIENT_MUTE", "nodeinfo"): (194, {3: 10.3, 4: 4.6, 5: 4.1, 6: 37.1, 7: 41.2}),
    ("CLIENT_MUTE", "telemetry"): (86, {3: 25.6, 4: 1.2, 5: 7.0, 7: 65.1}),
    ("CLIENT", "position"): (897, {3: 23.1, 4: 12.9, 5: 20.6, 6: 6.6, 7: 35.5}),
    ("CLIENT", "nodeinfo"): (733, {3: 38.6, 4: 9.4, 5: 10.0, 6: 9.7, 7: 31.2}),
    ("CLIENT", "telemetry"): (331, {3: 30.5, 4: 16.0, 5: 15.4, 6: 4.5, 7: 32.6}),
    ("CLIENT", "traceroute"): (92, {3: 5.4, 5: 13.0, 6: 27.2, 7: 53.3}),
    ("CLIENT", "neighborinfo"): (46, {3: 56.5, 4: 19.6, 5: 4.3, 7: 19.6}),
    ("CLIENT", "other"): (25, {6: 4.0, 7: 96.0}),
    ("TRACKER", "position"): (74, {7: 100.0}),
}
# Inferred configured base (config.lora.hop_limit) from the per-node maximum hop_start over all
# packets: scaling only lowers, so the max is a lower bound on the base and, unlike a single
# unaffected sample, it is not distorted by a reduced-hop reply. Role-specific because the maxima
# are. Percentages after dropping the 0-2 filtering artifacts. The >=1-unaffected cross-check is
# 3 16.4 / 4 9.9 / 5 20.4 / 6 15.8 / 7 35.5; its single-sample bases are noisy (21.6 % of affected
# packets sit above them).
OBSERVED_CONFIGURED_HOP_BASE = {
    CLIENT: ((3, 18.9), (4, 13.6), (5, 16.4), (6, 8.6), (7, 42.5)),
    CLIENT_BASE: ((3, 10.5), (4, 14.0), (5, 15.1), (6, 11.6), (7, 48.8)),
    CLIENT_MUTE: ((3, 16.5), (4, 4.4), (5, 8.8), (6, 9.9), (7, 60.4)),
    ROUTER: ((3, 21.7), (4, 4.4), (5, 15.2), (6, 4.4), (7, 54.3)),
    ROUTER_LATE: ((3, 16.1), (5, 12.9), (6, 3.2), (7, 67.8)),
    "TRACKER": ((6, 50.0), (7, 50.0)),
}
OBSERVED_HOP_TARGET_NODES = 80
HOP_START_CLASS = {
    "position": "position",
    "position_request": "position",
    "position_reply": "position",
    "telemetry": "telemetry",
    "nodeinfo": "nodeinfo",
    "nodeinfo_reply": "nodeinfo",
    "neighbourinfo": "neighborinfo",
    "traceroute": "traceroute",
    "traceroute_reply": "traceroute",
}


# RouteDiscovery's route array. A traceroute that runs out of slots stops recording hops.
TRACEROUTE_MAX_HOPS = 8
# Each hop in the route is a 4-byte NodeNum plus a byte of SNR, on top of the request's own header.
TRACEROUTE_BYTES_PER_HOP = 5
TRACEROUTE_BASE_BYTES = 12
NODEINFO_TRIGGER_BYTES = 40  # the class's default NodeInfo length
ACK_PROOF_BYTES = 8  # meshtastic_Routing_ack_proof_t::bytes
TEXT_PORTNUMS = frozenset({1, 7})  # TEXT_MESSAGE_APP and TEXT_MESSAGE_COMPRESSED_APP (8 is WAYPOINT_APP)

# Router.cpp:483: the hop recommendation is applied to routine device broadcasts and to nothing
# else. A text message keeps whatever hop limit its operator set.
VARIABLE_HOP_PORTNUMS = frozenset({3, 4, 67, 71})  # POSITION, NODEINFO, TELEMETRY, NEIGHBORINFO

# HopScalingModule: reporting roles stay reachable on a dense mesh whatever the histogram says,
# and the infrastructure roles keep a floor of 3 (HopScalingModule.h:120, :451).
ROLE_HOP_FLOOR = {
    "TRACKER": 2,
    "TAK_TRACKER": 2,
    "SENSOR": 1,
    ROUTER: 3,
    ROUTER_LATE: 3,
    CLIENT_BASE: 3,
}

# HopScalingModule.cpp:392-407 - the recommendation is only applied while the smoothed channel
# utilisation is above the engage threshold, and released below the release threshold after three
# consecutive 5-minute ticks. The politeness numerator reads the same figure (:238-246).
HOP_CONGESTION_ENGAGE_PCT = 20
HOP_CONGESTION_RELEASE_PCT = 12
HOP_CONGESTION_CONFIRM_RUNS = 3
HOP_CONGESTION_STRICT_PCT = 25
HOP_TICK_SEC = 300

# 4/5 is the fastest the firmware's presets use and 4/8 the slowest, so a per-link choice moves
# inside the range a receiver can already demodulate - LoRa carries the coding rate in an explicit
# header, which is what makes any of this receivable at all.
CODING_RATE_FASTEST = 5
CODING_RATE_SLOWEST = 8
# Meshtastic's power setting is whole dB, so a policy that asks for fractions is asking for
# something no radio can be told. 15 dB is a floor on how far down it may go: past that the arm
# stops measuring a policy and starts measuring a different mesh.
TX_POWER_VAR_STEP_DB = 1.0
TX_POWER_VAR_MAX_DB = 15.0

# Legacy Routing payload size (Data envelope omitted).
ACK_PAYLOAD_BYTES = 2

# NodeDB.h LastByteResolution. Callers must treat anything but UNIQUE as untrustworthy.
RESOLUTION_NONE = "none"
RESOLUTION_UNIQUE = "unique"
RESOLUTION_AMBIGUOUS = "ambiguous"

# mesh-pb-constants.h. The hot store is platform-dependent, and everything routing knows is bounded
# by it: a node cannot resolve, route to, or count a peer it has evicted. A real mesh is a mix of
# these, so scaling questions have one answer per platform rather than one overall.
PLATFORM_HOT_STORE = {
    "stm32wl": 10,  # ARCH_STM32WL
    "esp32s3_4mb": 100,  # CONFIG_IDF_TARGET_ESP32S3, flash < 7 MB
    "nrf52840": 120,  # nRF52840 and generic ESP32, the compile-time default
    "esp32s3_8mb": 200,  # flash 7-15 MB
    "esp32s3_16mb": 250,  # flash >= 15 MB
}
MAX_NUM_NODES = PLATFORM_HOT_STORE["nrf52840"]

# The same table for the earlier series, keyed by Profile.hot_store_model: a flat 100 up to 2.5,
# the platform split in 2.6, and 120 with no nRF52 branch here. TRANSPORT.md.
#
# The `nrf52840` key stands for "nRF52840 and generic ESP32", which 2.6 and 2.7 do not treat alike:
# ARCH_NRF52 takes 80 there and a generic ESP32 falls through to 100. The nRF52 value is used.
PLATFORM_HOT_STORE_BY_VERSION = {
    "flat100": dict.fromkeys(PLATFORM_HOT_STORE, 100),
    "2.6": {
        "stm32wl": 10,
        "esp32s3_4mb": 100,
        "nrf52840": 80,
        "esp32s3_8mb": 200,
        "esp32s3_16mb": 250,
    },
    "2.8": PLATFORM_HOT_STORE,
}
PLATFORM_HOT_STORE_BY_VERSION["2.7"] = PLATFORM_HOT_STORE_BY_VERSION["2.6"]

# Which board every declared hardware model is, as a hot-store size, derived from this tree's own
# variants. Regenerate after a firmware bump - TRANSPORT.md.
#
# Note HELTEC_V3 is an 8 MB ESP32-S3 and so gets 200 slots, not the 120 of the compile-time default.
HARDWARE_STORE = {
    # 100 slots
    "CDEBYTE_EORA_S3": 100,
    "MINI_EPAPER_S3": 100,
    "THINKNODE_M2": 100,
    "THINKNODE_M5": 100,
    "TLORA_T3_S3": 100,
    # 120 slots
    "CANARYONE": 120,
    "DIY_V1": 120,
    "DR_DEV": 120,
    "HELTEC_HT62": 120,
    "HELTEC_MESH_NODE_T096": 120,
    "HELTEC_MESH_NODE_T1": 120,
    "HELTEC_MESH_NODE_T114": 120,
    "HELTEC_MESH_POCKET": 120,
    "HELTEC_MESH_SOLAR": 120,
    "HELTEC_MESH_TOWER_V2": 120,
    "HELTEC_V1": 120,
    "HELTEC_V2_0": 120,
    "HELTEC_V2_1": 120,
    "HELTEC_WIRELESS_TRACKER_V2": 120,
    "HYDRA": 120,
    "M5STACK": 120,
    "M5STACK_C6L": 120,
    "MESH_TRACKER_X1": 120,
    "MUZI_BASE": 120,
    "MUZI_R1_NEO": 120,
    "NANO_G1": 120,
    "NANO_G1_EXPLORER": 120,
    "NANO_G2_ULTRA": 120,
    "NOMADSTAR_METEOR_PRO": 120,
    "NRF52_PROMICRO_DIY": 120,
    "NRF54L15_DK": 120,
    "RADIOMASTER_900_BANDIT_NANO": 120,
    "RAK11200": 120,
    "RAK11310": 120,
    "RAK3401": 120,
    "RAK4631": 120,
    "RP2040_LORA": 120,
    "RPI_PICO": 120,
    "SEEED_SOLAR_NODE": 120,
    "SEEED_WIO_TRACKER_L1": 120,
    "SEEED_WIO_TRACKER_L1_EINK": 120,
    "STATION_G1": 120,
    "TBEAM": 120,
    "TBEAM_1_WATT": 120,
    "TBEAM_BPF": 120,
    "TBEAM_V0P7": 120,
    "THINKNODE_M1": 120,
    "THINKNODE_M3": 120,
    "THINKNODE_M6": 120,
    "THINKNODE_M8": 120,
    "TLORA_C6": 120,
    "TLORA_V1": 120,
    "TLORA_V2": 120,
    "TLORA_V2_1_1P6": 120,
    "TLORA_V2_1_1P8": 120,
    "TRACKER_T1000_E": 120,
    "T_ECHO": 120,
    "T_ECHO_LITE": 120,
    "T_ECHO_PLUS": 120,
    "T_IMPULSE_PLUS": 120,
    "WIO_WM1110": 120,
    "WISMESH_HUB": 120,
    "WISMESH_TAG": 120,
    "WISMESH_TAP": 120,
    "XIAO_NRF52_KIT": 120,
    # 200 slots
    "HELTEC_V3": 200,
    "HELTEC_VISION_MASTER_E213": 200,
    "HELTEC_VISION_MASTER_E290": 200,
    "HELTEC_VISION_MASTER_T190": 200,
    "HELTEC_WIRELESS_PAPER": 200,
    "HELTEC_WIRELESS_PAPER_V1_0": 200,
    "HELTEC_WIRELESS_TRACKER": 200,
    "HELTEC_WIRELESS_TRACKER_V1_0": 200,
    "HELTEC_WSL_V3": 200,
    "LILYGO_TBEAM_S3_CORE": 200,
    "PICOMPUTER_S3": 200,
    "SEEED_XIAO_S3": 200,
    "SENSECAP_INDICATOR": 200,
    "T_WATCH_S3": 200,
    "UNPHONE": 200,
    # 250 slots
    "CROWPANEL": 250,
    "HELTEC_V4": 250,
    "HELTEC_V4_R8": 250,
    "MESHNOLOGY_W10": 250,
    "MESHNOLOGY_W12": 250,
    "RAK3312": 250,
    "STATION_G2": 250,
    "STATION_G3": 250,
    "T_DECK": 250,
    "T_DECK_PRO": 250,
    "T_LORA_PAGER": 250,
    "WISMESH_TAP_V2": 250,
}

# Nothing declared maps to the 10-slot STM32WL tier, since those variants declare no slug. The
# `constrained` mix reaches it directly, as a stress test rather than a deployment.


def census_to_mix(census):
    """Turn a real hardware census, keyed by the slugs the firmware puts on the wire, into a mix.

    An unknown slug raises rather than becoming a share of the default. Weights sum to one.
    """
    by_store = {}
    total = 0.0
    for model, count in census.items():
        slug = model.upper().replace("-", "_").replace(" ", "_")
        if slug not in HARDWARE_STORE:
            raise ValueError(
                f"unknown hardware model {model!r}; add it to HARDWARE_STORE or drop it from "
                "the census deliberately"
            )
        store = HARDWARE_STORE[slug]
        by_store[store] = by_store.get(store, 0.0) + float(count)
        total += float(count)
    if total <= 0:
        raise ValueError("census has no nodes in it")

    store_to_platform = {size: name for name, size in PLATFORM_HOT_STORE.items()}
    return {
        store_to_platform[store]: weight / total for store, weight in by_store.items()
    }


# Named mixes. `uniform` puts every node on the 120-slot default; it is a control, not a deployment.
#
# `westcoast-mesh-2026-08` is a census of 1769 nodes on the westcoast-mesh mesh, exported from
# eastcoast-mesh.invalid/stats on 2026-08-17 and run through census_to_mix(). 87% mapped to a board in
# this tree; the 13% that did not is PORTDUINO (operator-set cap, no fixed tier), one unknown model
# id, and a long tail reported only as "Other". The weights are over the mapped share, and it is one
# regional mesh at one moment rather than the population of all meshes.
PLATFORM_MIXES = {
    "uniform": {"nrf52840": 1.0},
    "westcoast-mesh-2026-08": {
        "nrf52840": 0.616,  # RAK4631 24%, T1000-E 8%, WIO Tracker L1 4%, T114 4%, T-Echo 2%, ...
        "esp32s3_8mb": 0.192,  # Heltec V3 13%, T-Beam S3 Core, XIAO S3, Wireless Tracker
        "esp32s3_16mb": 0.192,  # Heltec V4 10%, Station G2 5%, T-Deck 2%
    },
    # Every node on the smallest store there is. No node in the census is on this tier, so it is a
    # stress test: what routing does when almost nothing fits.
    "constrained": {"stm32wl": 1.0},
}

# Role shares from the same 1769-node census. The ~1% tail folds into CLIENT: none of those roles
# changes a rebroadcast decision, which is all a role is read for here.
ROLE_MIXES = {
    "westcoast-mesh-2026-08": {
        CLIENT: 0.60,
        CLIENT_MUTE: 0.18,
        CLIENT_BASE: 0.16,
        ROUTER: 0.04,
        ROUTER_LATE: 0.03,
    },
    # The pre-census default, kept so earlier runs can be reproduced and compared against.
    "legacy-default": {CLIENT: 0.90, ROUTER: 0.10},
    # Adversarial, not a census: CLIENT_MUTE is what keeps a real mesh quiet, so removing it is
    # the cruellest realistic change to a role mix. Everything left relays.
    "no-mute": {CLIENT: 0.81, CLIENT_BASE: 0.16, ROUTER: 0.02, ROUTER_LATE: 0.01},
    # The same, with the router share inflated: every router rebroadcasts early and without the
    # contention-window offset a client pays, so a mesh of routers is a mesh with no backoff.
    "all-routers": {ROUTER: 1.0},
}


def packet_history_max(max_num_nodes):
    """PACKETHISTORY_MAX - twice the hot store, floored at 100."""
    return max(max_num_nodes * 2, 100)


# NodeDB.cpp:3330 and MeshTypes.h:51. Both two hours, and both narrow what can be resolved: a peer
# not heard inside the window is neither online for congestion scaling nor a usable next hop.
NUM_ONLINE_SECS = 60 * 60 * 2
NEXTHOP_NEIGHBOR_FRESH_MSEC = 60 * 60 * 2 * 1000.0

# Same-SF LoRa capture: a packet survives an overlap if it is this much stronger than the
# interferer, or loses if the interferer locked the preamble first and is not this much weaker.
CAPTURE_DB = 6.0

CAPTURE_LOCK_MODES = ("legacy", "consistent")


def validate_capture_lock(capture_lock="consistent"):
    """Reject an unknown receiver-lock capture mode."""
    if capture_lock not in CAPTURE_LOCK_MODES:
        raise ValueError(
            f"capture-lock must be one of {', '.join(CAPTURE_LOCK_MODES)}, "
            f"not {capture_lock!r}"
        )
    return capture_lock


DUPE_REACK_MODES = ("legacy", "firmware")


def validate_dupe_reack(mode="firmware"):
    """Reject an unknown duplicate re-ACK mode."""
    if mode not in DUPE_REACK_MODES:
        raise ValueError(
            f"dupe-reack must be one of {', '.join(DUPE_REACK_MODES)}, not {mode!r}"
        )
    return mode


RETRY_DEFER_QUEUED_MODES = ("legacy", "firmware")


def validate_retry_defer_queued(mode="firmware"):
    """Reject an unknown retry-while-queued mode."""
    if mode not in RETRY_DEFER_QUEUED_MODES:
        raise ValueError(
            f"retry-defer-queued must be one of {', '.join(RETRY_DEFER_QUEUED_MODES)}, "
            f"not {mode!r}"
        )
    return mode


PRUNE_OVERLAP_MODES = ("legacy", "firmware")


def validate_prune_overlap(mode="firmware"):
    """Reject an unknown transmission-prune mode."""
    if mode not in PRUNE_OVERLAP_MODES:
        raise ValueError(
            f"prune-overlap must be one of {', '.join(PRUNE_OVERLAP_MODES)}, not {mode!r}"
        )
    return mode


POSITION_DEDUP_ORDER_MODES = ("legacy", "firmware")


def validate_position_dedup_order(mode="firmware"):
    """Reject an unknown position-dedup ordering mode."""
    if mode not in POSITION_DEDUP_ORDER_MODES:
        raise ValueError(
            f"position-dedup-order must be one of {', '.join(POSITION_DEDUP_ORDER_MODES)}, "
            f"not {mode!r}"
        )
    return mode

# Fallback lookback for the overlap scan, used only before a Mesh has computed its own. Every live
# scan uses `mesh.max_airtime_ms`, derived from the preset actually in use - see _set_airtime_window.
#
# A flat 20 s sat under VERY_LONG_SLOW's 28.6 s full payload, and anything still in flight past
# the window left the interferer scan: 130 of 5669 transmissions, the longest. TRANSPORT.md.
MAX_AIRTIME_MS = 40000.0

# The longest payload a Meshtastic frame carries, which sizes the overlap window above.
MAX_PAYLOAD_BYTES = 237

# Overflow is the queue's only drop: setTransmitDelay reschedules indefinitely, so congestion is
# a full queue and latency rather than an evaporated packet. TRANSPORT.md.
QUEUE_DEPTH = 16

class Profile:
    """Which firmware's rules to obey, named for a release series and carrying its final release.

    `legacy` is **not a firmware version** - see TRANSPORT.md. Individual flags stay overridable.
    """

    __slots__ = (
        "name",
        "version",
        "cw_min",
        "cw_max",
        "snr_min",
        "snr_max",
        "early_rebroadcast",
        "router_offset",
        "router_cw_floor",
        "max_backoffs",
        "quantised_slots",
        "clamp_cw",
        "util_backoff",
        "queue_late_first",
        "queue_prefers_relayed",
        "role_aware_cancel",
        "router_late_role",
        "client_base_role",
        "core_portnums_mode",
        "core_portnums_sfpp",
        "late_window",
        "preserve_hops",
        "hop_upgrade",
        "next_hop_routing",
        "next_hop_learning",
        "traceroute_learning",
        "traceroute_corroboration",
        "route_cache",
        "resolve_ambiguity",
        "route_health",
        "reliable_retx",
        "broadcast_attempts",
        "unicast_attempts",
        "hot_store_model",
        "warm_store",
        "congestion_model",
        "congestion_clamp",
        "signing",
        "hop_scaling",
        "adopt_hop_recommendation",
        "nohop_portnums",
        "extra_repeats",
        "early_flood_on_unverified",
        "coding_rate_ladder",
        "coding_rate_var",
        "tx_power_var",
        "exhaust_hops",
        "event_relay_hop_limit",
        "opaque_relay",
    )

    def __init__(self, name="2.8", **overrides):
        if name in VERSIONS:
            self._firmware(name)
        elif name == "legacy":
            self._legacy()
        else:
            known = ", ".join(VERSIONS + ("legacy",))
            raise ValueError(f"unknown profile {name!r}; expected one of {known}")
        self.name = name

        for key, value in overrides.items():
            if key not in Profile.__slots__ or key in ("name", "version"):
                raise ValueError(f"unknown profile flag {key!r}")
            setattr(self, key, value)

    def at_least(self, version):
        """Is this profile's series `version` or newer? `legacy` is older than all of them."""
        if self.version is None:
            return False
        return VERSIONS.index(self.version) >= VERSIONS.index(version)

    def engaged_proposals(self):
        """The PROPOSALS this profile has on. Empty on any unmodified release profile."""
        return {
            flag: PROPOSALS[flag]
            for flag in PROPOSALS
            if getattr(self, flag, None) not in (False, None)
        }

    def _firmware(self, version):
        self.version = version
        self.cw_min, self.cw_max = CW_BOUNDS[version]
        self.snr_min, self.snr_max = SNR_BOUNDS[version]

        # RadioInterface::shouldRebroadcastEarlyLikeRouter, and the role test that preceded it:
        # who skips the router offset, which moved every series. TRANSPORT.md.
        if version == "2.7":
            self.early_rebroadcast = "router_repeater_favourite_base"
        elif version == "2.8":
            self.early_rebroadcast = "router"
        else:
            self.early_rebroadcast = "router_repeater"

        # The 2 * CWmax * slotTime a non-early rebroadcaster waits first. Present in every series
        # here; only `legacy` lacks it.
        self.router_offset = True
        self.router_cw_floor = False
        self.max_backoffs = None
        self.quantised_slots = True
        self.clamp_cw = False
        self.util_backoff = True

        # MeshPacketQueue::CompareMeshPacketFunc: a priority max-heap in 2.4, a sorted insert
        # from 2.5 that puts late-transmit last and prefers a relayed packet. TRANSPORT.md.
        self.queue_late_first = self.at_least("2.5")
        self.queue_prefers_relayed = self.at_least("2.5")

        self.router_late_role = self.at_least("2.5")
        self.client_base_role = self.at_least("2.7")
        self.core_portnums_mode = self.at_least("2.5")
        self.core_portnums_sfpp = self.at_least("2.7")
        self.late_window = self.at_least("2.5")
        self.role_aware_cancel = self.at_least("2.7")
        self.preserve_hops = self.at_least("2.7")
        self.hop_upgrade = self.at_least("2.7")
        self.next_hop_routing = self.at_least("2.6")
        self.next_hop_learning = self.at_least("2.7")

        # TraceRouteModule::updateNextHops, v2.7.13: a reply teaches a next hop for every node
        # beyond the learner. The corroboration guard is only in this tree. TRANSPORT.md.
        self.traceroute_learning = self.at_least("2.7")
        self.traceroute_corroboration = self.at_least("2.8")
        # The TrafficManagement overflow cache, which can hold a route for a node the hot store has
        # evicted or never held.
        self.route_cache = self.at_least("2.8")

        # NodeDB::resolveUniqueLastByte: before this tree a last-byte lookup took the first
        # match, so hop preservation and next-hop emission were ambiguity-blind. TRANSPORT.md.
        self.resolve_ambiguity = self.at_least("2.8")
        self.route_health = self.at_least("2.8")

        self.reliable_retx = True
        self.broadcast_attempts = NUM_RELIABLE_RETX
        self.unicast_attempts = (
            NUM_RELIABLE_UNICAST_ATTEMPTS if self.at_least("2.8") else NUM_RELIABLE_RETX
        )

        # mesh-pb-constants.h. 2.4 and 2.5 give every board 100 slots; 2.6 introduced the platform
        # split; this tree raised the default to 120 and sizes ESP32-S3 by flash.
        self.hot_store_model = "flat100" if not self.at_least("2.6") else version
        self.warm_store = self.at_least("2.8")

        # Default.h congestionScalingCoefficient: flat in 2.4, a per-preset table in 2.5 and 2.6,
        # an SF/BW curve from 2.7. MODEL.md carries all three.
        if not self.at_least("2.5"):
            self.congestion_model = "flat"
        elif not self.at_least("2.7"):
            self.congestion_model = "preset"
        else:
            self.congestion_model = "sf_bw"
        self.congestion_clamp = self.at_least("2.8")

        self.signing = self.at_least("2.8")
        self.hop_scaling = self.at_least("2.8")
        # The module's whole purpose, and unconditional in the firmware wherever it exists.
        # Separable here only so a sweep can hold the feedback loop open. TRANSPORT.md.
        self.adopt_hop_recommendation = self.at_least("2.8")
        # Portduino's nohop_ports: named portnums relayed at hop_limit 0. Operator configuration
        # rather than a release feature, so no version turns it on.
        self.nohop_portnums = frozenset()

        # Off unless the module or the build flag is on. `extra_repeats` is RepeatScalingModule,
        # which is on a branch rather than in any release, so no series turns it on by itself.
        self.extra_repeats = False
        # M4 is written and compiled out at NEXTHOP_EARLY_FLOOD_ON_UNVERIFIED 0, and the coding-rate
        # ladder is on a branch, so no release turns either on.
        self.early_flood_on_unverified = False
        self.coding_rate_ladder = False
        self.coding_rate_var = False
        self.tx_power_var = False
        self.exhaust_hops = False
        self.event_relay_hop_limit = None
        self.opaque_relay = self.at_least("2.8")

    def _legacy(self):
        self.version = None
        self.cw_min, self.cw_max = 2, 8
        self.snr_min, self.snr_max = -20.0, 15.0
        self.early_rebroadcast = "router"
        self.router_offset = False
        # Pinned a router to the bottom of the window and drew from 2^CWmin, where the firmware
        # keeps a router's window SNR-derived and halves the exponent to a doubling.
        self.router_cw_floor = True
        # The pre-fold-in CSMA loop discarded a packet that could not find a clear channel within
        # 400 backoffs. No firmware does this - setTransmitDelay reschedules indefinitely - but the
        # runs measured under this profile had it, so it stays.
        self.max_backoffs = 400
        self.quantised_slots = False
        self.clamp_cw = True
        self.util_backoff = False
        self.queue_late_first = False
        self.queue_prefers_relayed = False
        self.router_late_role = False
        self.client_base_role = False
        self.core_portnums_mode = False
        self.core_portnums_sfpp = False
        self.late_window = False
        self.role_aware_cancel = False
        self.preserve_hops = False
        self.hop_upgrade = False
        self.next_hop_routing = False
        self.next_hop_learning = False
        self.traceroute_learning = False
        self.traceroute_corroboration = False
        self.route_cache = False
        self.resolve_ambiguity = False
        self.route_health = False
        self.reliable_retx = False
        self.broadcast_attempts = NUM_RELIABLE_RETX
        self.unicast_attempts = NUM_RELIABLE_RETX
        self.hot_store_model = "2.8"
        self.warm_store = False
        self.congestion_model = "sf_bw"
        self.congestion_clamp = False
        self.signing = False
        self.hop_scaling = False
        self.adopt_hop_recommendation = False
        self.nohop_portnums = frozenset()
        self.exhaust_hops = False
        self.event_relay_hop_limit = None
        self.extra_repeats = False
        self.early_flood_on_unverified = False
        self.coding_rate_ladder = False
        self.coding_rate_var = False
        self.tx_power_var = False
        self.opaque_relay = False


def arduino_map(value, in_min, in_max, out_min, out_max):
    """Arduino's map(): long arithmetic, truncation toward zero, and no clamping.

    Neither detail is Python's default, and both change the answer - TRANSPORT.md.
    """
    value = int(
        value
    )  # truncates toward zero, as the implicit float -> long conversion does
    numerator = (value - int(in_min)) * (int(out_max) - int(out_min))
    denominator = int(in_max) - int(in_min)
    quotient = abs(numerator) // abs(denominator)
    if (numerator < 0) != (denominator < 0):
        quotient = -quotient
    return quotient + int(out_min)


class Packet:
    """One transmission's worth of payload, tracked from origin to wherever the flood dies."""

    __slots__ = (
        "id",
        "origin",
        "portnum",
        "length",
        "hop_limit",
        "hop_start",
        "kind",
        "payload",
        "destination",
        # The outer routing header. `relay_node` and `next_hop` are one byte on the wire - the last
        # byte of a 32-bit node number - so both are ambiguous whenever two known nodes share it.
        "relay_node",
        "next_hop",
        # rx_rssi / rx_snr are zero on a locally generated packet, which is how RadioLibInterface
        # tells the two apart when picking a transmit delay. Never fake them for our own traffic.
        "rx_rssi",
        "rx_snr",
        "priority",
        "want_ack",
        # MeshPacket.decoded.want_response: the sender asks the addressee for a reply. A module
        # that answers does so because it received this, not on its own timer.
        "want_response",
        "xeddsa_signed",
        "pki_encrypted",
        "coding_rate",
        # dB against this node's configured power, per transmission. Zero is "as configured", which
        # is every packet unless a proposal chose otherwise.
        "tx_power_delta",
        "route",
        # NOT ON THE WIRE: instrumentation only, so a cancellation can be attributed. No decision
        # may read it - that is the ambiguity resolve_unique_last_byte exists to model.
        "relay_index",
        # Two arrays, not one: mesh.proto tags 1 and 3. Conflating them taught return-leg relays
        # as forward hops on an asymmetric mesh. TRANSPORT.md.
        "route_back",
        "route_snr",
        "route_back_snr",
        "request_id",
        "reply_id",
        "opaque",
        "aead_channel",
        "channel",
        "preset",
        # NODENUM_BROADCAST_NO_LORA: the firmware does not put this packet on LoRa. It is an
        # uplink-only broadcast, so no relay and only the uplinking observer receives it.
        "no_lora",
        "proxy",
        "tail",
        # NOT ON THE WIRE: a synthetic emitter lifts an under-heard gateway's volume; it is
        # counted there and in busyness, never in the reach histogram.
        "synthetic",
        # NOT ON THE WIRE: invisible traffic is relayed and counted in chutil/airutil but never
        # uplinked, so it never enters observer_packets or the Target 1/3 counts.
        "invisible",
        # The origin's current 19-bit position cell token (dedup), set at originate() from
        # the node's measured change share; relay copies carry the same value.
        "position_cell",
        # NOT ON THE WIRE: outside replay rows can name a stable source key and change share so
        # position relay dedup is per source rather than per proxy/tail host; None is legacy.
        "position_key",
        "position_change_share",
        "fix_ms",
        # NOT ON THE WIRE: exact origin accounting. composer is the node that offered the frame;
        # origin_class is in_world/no_bit/proxy/tail/synthetic/invisible; source_ref is the
        # anonymised outside source id; replay_row is the replay schedule row; relay marks a
        # rebroadcast copy rather than an origination or originator retry.
        "composer",
        "origin_class",
        "source_ref",
        "replay_row",
        "relay",
    )

    def __init__(
        self,
        packet_id,
        origin,
        portnum,
        length,
        hop_limit=3,
        kind=None,
        payload=None,
        destination=BROADCAST,
        priority=None,
        want_ack=False,
        want_response=False,
        request_id=0,
        reply_id=0,
        opaque=False,
        aead_channel=False,
    ):
        self.id = packet_id
        self.origin = origin
        self.portnum = portnum
        self.length = length
        self.hop_limit = hop_limit
        self.hop_start = hop_limit
        self.kind = kind
        self.payload = payload
        self.destination = destination
        self.relay_node = 0
        self.next_hop = NO_NEXT_HOP_PREFERENCE
        self.rx_rssi = 0.0
        self.rx_snr = 0.0
        # Set by the sender when it attached a signature, and read by every receiver's policy.
        self.xeddsa_signed = False
        # A DM encrypted to the destination's key. It carries no signature - the encryption is the
        # authentication - so every receive policy passes it through untouched.
        self.pki_encrypted = False
        # A per-packet TX coding-rate override. None uses the preset's, which is what every packet
        # does unless the retransmission ladder has stepped this one.
        self.coding_rate = None
        self.tx_power_delta = 0.0
        # RouteDiscovery's route array, on a traceroute and nothing else. None means this packet is
        # not a traceroute; a list is the hops recorded so far, in order.
        self.route = None
        self.route_back = None
        self.route_snr = None
        self.route_back_snr = None
        self.relay_index = None
        self.priority = (
            priority
            if priority is not None
            else (PRIORITY_RELIABLE if want_ack else PRIORITY_DEFAULT)
        )
        self.want_ack = want_ack
        self.want_response = want_response
        self.request_id = request_id
        self.reply_id = reply_id
        # A packet this node cannot decrypt. It never enters packet history or the app layer; the
        # only thing 2.8 does with it is relay the outer header (NextHopRouter::relayOpaquePacket).
        self.opaque = opaque
        # An AES-CCM channel authenticates every packet, so Strict does not require a signature on
        # one and the sender does not add a redundant one (Router.cpp:722-726, :1246-1258).
        self.aead_channel = aead_channel
        self.channel = 0
        self.preset = None
        self.no_lora = False
        # Instrumentation: an outside source emitted through a replay proxy (matched or pooled tail).
        self.proxy = False
        self.tail = False
        self.position_cell = None
        self.position_key = None
        self.position_change_share = None
        # When the position in this packet was taken, set only under the common truth stream.
        self.fix_ms = None
        # A synthetic emitter added to lift an under-heard gateway's volume; counts in volume and
        # busyness, never in the reach histogram.
        self.synthetic = False
        # Invisible traffic: on air and relayed, but never uplinked or scored.
        self.invisible = False
        self.composer = origin
        self.origin_class = None
        self.source_ref = None
        self.replay_row = None
        self.relay = False

    def hops_taken(self):
        return self.hop_start - self.hop_limit

    def is_ack_or_reply(self):
        return bool(self.request_id or self.reply_id)

    def copy(self):
        """A relay copy. The firmware allocates from the packet pool; we just clone the header."""
        clone = Packet(
            self.id,
            self.origin,
            self.portnum,
            self.length,
            hop_limit=self.hop_limit,
            kind=self.kind,
            payload=self.payload,
            destination=self.destination,
            priority=self.priority,
            want_ack=self.want_ack,
            want_response=self.want_response,
            request_id=self.request_id,
            reply_id=self.reply_id,
            opaque=self.opaque,
            aead_channel=self.aead_channel,
        )
        clone.channel = self.channel
        clone.preset = self.preset
        clone.no_lora = self.no_lora
        clone.hop_start = self.hop_start
        clone.relay_node = self.relay_node
        clone.next_hop = self.next_hop
        clone.rx_rssi = self.rx_rssi
        clone.rx_snr = self.rx_snr
        clone.xeddsa_signed = self.xeddsa_signed
        clone.pki_encrypted = self.pki_encrypted
        clone.coding_rate = self.coding_rate
        clone.tx_power_delta = self.tx_power_delta
        clone.route = None if self.route is None else list(self.route)
        clone.route_back = None if self.route_back is None else list(self.route_back)
        clone.route_snr = None if self.route_snr is None else list(self.route_snr)
        clone.route_back_snr = (
            None if self.route_back_snr is None else list(self.route_back_snr)
        )
        clone.relay_index = self.relay_index
        clone.invisible = self.invisible
        clone.proxy = self.proxy
        clone.tail = self.tail
        clone.synthetic = self.synthetic
        clone.position_cell = self.position_cell
        clone.fix_ms = self.fix_ms
        clone.position_key = self.position_key
        clone.position_change_share = self.position_change_share
        clone.composer = self.composer
        clone.origin_class = self.origin_class
        clone.source_ref = self.source_ref
        clone.replay_row = self.replay_row
        clone.relay = self.relay
        return clone


class SeenRecord:
    """PacketHistory's record of one packet: what we relayed, who else did, and how far it can go.

    `highest_hop_limit` is what the upgrade path turns on - TRANSPORT.md.
    """

    __slots__ = (
        "highest_hop_limit",
        "our_tx_hop_limit",
        "relayed_by",
        "next_hop",
        "rx_time",
        "sender",
        "heard_from_sender",
    )

    def __init__(self, sender, hop_limit, next_hop, rx_time, heard_from_sender=False):
        self.sender = sender
        self.highest_hop_limit = hop_limit
        self.our_tx_hop_limit = 0
        self.relayed_by = []
        self.next_hop = next_hop
        self.rx_time = rx_time
        # PacketHistory's HEARD_FROM_SENDER bit: the first copy came straight from the originator.
        self.heard_from_sender = bool(heard_from_sender)

    def note_relayer(self, relay_byte):
        if relay_byte and relay_byte not in self.relayed_by:
            if len(self.relayed_by) < MAX_RELAYERS:
                self.relayed_by.append(relay_byte)

    def was_relayer(self, relay_byte):
        return bool(relay_byte) and relay_byte in self.relayed_by


class NodeRecord:
    """One `NodeInfoLite` in the hot store: what this node knows about a peer, and when it heard it.

    Everything routing can do is bounded by this record existing - TRANSPORT.md.
    """

    __slots__ = (
        "last_heard",
        "hops_away",
        "next_hop",
        "is_favourite",
        "is_ignored",
        "has_key",
        "xeddsa_signed",
        # The last RSSI this node heard the peer at, direct only. NodeInfoLite's own field in this
        # fork, and the only signal knowledge a node has: everything that chooses per link has to
        # decide from this, never from the transport's link matrix, which no node can read.
        "rssi",
    )

    def __init__(
        self,
        last_heard,
        hops_away=None,
        is_favourite=False,
        is_ignored=False,
        has_key=False,
        xeddsa_signed=False,
    ):
        self.last_heard = last_heard
        # None until we have heard a packet from this node with a usable hop count - `has_hops_away`
        # in the firmware. Zero means a direct neighbour, which is what next-hop resolution wants.
        self.hops_away = hops_away
        self.next_hop = NO_NEXT_HOP_PREFERENCE
        # Both live in the packed bitfield that replaced the separate booleans in NodeInfoLite.
        self.is_favourite = is_favourite
        # An ignored node is not a resolution candidate at all, so it can neither be routed through
        # nor collide with anyone else's last byte.
        self.is_ignored = is_ignored
        # The Curve25519 public key, as a fact rather than as bytes: without it a PKI DM to this
        # peer cannot be encrypted, and it is the one field the warm tier exists to preserve.
        self.has_key = has_key
        # Learned from verified traffic rather than from NodeInfo, so it survives a round trip
        # through the warm tier instead of being relearned from zero.
        self.xeddsa_signed = xeddsa_signed
        # Last direct reception's RSSI, or None while nothing has been heard at zero hops. Not
        # averaged: the firmware keeps the last one, and a mean would flatter a link that has since
        # gone.
        self.rssi = None

    @property
    def is_protected(self):
        """Protected records outrank recency when the store has to give something up."""
        return self.is_favourite


class HopScaling:
    """HopScalingModule: a sampled, capped, hash-collided estimate of how far the mesh is.

    Its counts are an estimate where the transport can compute the truth - TRANSPORT.md.
    """

    CAPACITY = 128
    DENOM_MIN = 1
    DENOM_MAX = 128
    MAX_HOP = 7
    FILL_HIGH_PCT = 80
    FILL_LOW_PCT = 20
    FILTER_DENOM_HOLD_ROLLS = 13
    HOURS_TRACKED = 13
    RUNS_PER_HOUR = 12
    TARGET_AFFECTED_NODES = 40
    MAX_TARGET_NODES = 80
    POLITENESS_DENOM = 4
    POLITENESS_GENEROUS = 4
    POLITENESS_DEFAULT = 2
    POLITENESS_STRICT = 1
    CONGESTION_ENGAGE_PCT = HOP_CONGESTION_ENGAGE_PCT
    CONGESTION_RELEASE_PCT = HOP_CONGESTION_RELEASE_PCT
    CONGESTION_CONFIRM_RUNS = HOP_CONGESTION_CONFIRM_RUNS
    CONGESTION_STRICT_PCT = HOP_CONGESTION_STRICT_PCT

    __slots__ = (
        "hash_seed",
        "target_affected_nodes",
        "max_target_nodes",
        "entries",
        "sampling_denominator",
        "filtering_denominator",
        "hold_rolls_remaining",
        "denominator_history",
        "last_per_hop",
        "last_total",
        "last_scaled_per_hop",
        "last_suggested_hop",
        "polite_numer",
        "rolls",
        "dropped_full",
        "congested",
        "congestion_confirm_runs",
        "utilization_avg",
    )

    def __init__(self, hash_seed=0, target_nodes=None, max_target_nodes=None):
        self.hash_seed = hash_seed & 0xFFFF
        # Literals in HopScalingModule, attributes here so a run can ask what a different target
        # would do. The ceiling follows the target, keeping the firmware's 40:80 ratio.
        self.target_affected_nodes = (
            self.TARGET_AFFECTED_NODES if target_nodes is None else int(target_nodes)
        )
        self.max_target_nodes = (
            self.target_affected_nodes * 2
            if max_target_nodes is None
            else int(max_target_nodes)
        )
        # hash -> [hops_away, seen bitmap], in insertion order, capped at CAPACITY.
        self.entries = {}
        self.sampling_denominator = self.DENOM_MIN
        self.filtering_denominator = self.DENOM_MIN
        self.hold_rolls_remaining = 0
        self.denominator_history = [0] * self.HOURS_TRACKED
        self.last_per_hop = [0] * (self.MAX_HOP + 1)
        self.last_total = 0
        self.last_scaled_per_hop = [0] * (self.MAX_HOP + 1)
        self.last_suggested_hop = self.MAX_HOP
        self.polite_numer = self.POLITENESS_GENEROUS
        self.rolls = 0
        self.dropped_full = 0
        # The gate is off at boot, as the firmware's is until three ticks see the channel busy.
        self.congested = False
        self.congestion_confirm_runs = 0
        self.utilization_avg = 0.0

    def hash_node_id(self, node_num):
        """Knuth's multiplicative hash, folded to 16 bits and seeded per node."""
        return (((node_num * 2654435761) >> 16) & 0xFFFF) ^ self.hash_seed

    @staticmethod
    def passes_filter(node_hash, denominator):
        """Subsample in hash space rather than by node number, so the choice is stable."""
        return denominator > 0 and (node_hash & (denominator - 1)) == 0

    @property
    def fill_percentage(self):
        return len(self.entries) * 100 // self.CAPACITY

    def sample(self, node_num, hops):
        """samplePacketForHistogram, called for every packet heard over the air."""
        node_hash = self.hash_node_id(node_num)
        if not self.passes_filter(node_hash, self.sampling_denominator):
            return False
        hops = min(max(0, hops), self.MAX_HOP)
        entry = self.entries.get(node_hash)
        if entry is not None:
            entry[0] = hops
            entry[1] |= 1  # markCurrentHour
            return True
        if self.fill_percentage >= self.FILL_HIGH_PCT:
            self.trim_if_needed()
        if len(self.entries) < self.CAPACITY:
            self.entries[node_hash] = [hops, 1]
            return True
        # Full at the coarsest denominator there is; the recommendation is skewed from here on.
        self.dropped_full += 1
        return False

    def trim_if_needed(self):
        """Drop everything unseen for 13 hours, then halve the sample rate if it is still full."""
        self.entries = {
            node_hash: entry for node_hash, entry in self.entries.items() if entry[1]
        }
        if (
            self.fill_percentage < self.FILL_HIGH_PCT
            or self.sampling_denominator >= self.DENOM_MAX
        ):
            return
        self.sampling_denominator = min(self.sampling_denominator * 2, self.DENOM_MAX)
        self.filtering_denominator = max(
            self.filtering_denominator, self.sampling_denominator
        )
        self.hold_rolls_remaining = self.FILTER_DENOM_HOLD_ROLLS
        self.denominator_history = [
            max(d, self.filtering_denominator) for d in self.denominator_history
        ]
        self.entries = {
            node_hash: entry
            for node_hash, entry in self.entries.items()
            if self.passes_filter(node_hash, self.sampling_denominator)
        }

    def update_congestion(self, util_pct):
        """HopScalingModule::updateCongestion - engage/release with a three-tick confirmation.

        The firmware samples this every runOnce() (5 minutes) and compares the rounded smoothed
        utilisation. The sim's channel-utilization ring is the same quantity without the vendored
        EMA, which is the one simplification here.
        """
        self.utilization_avg = float(util_pct)
        util = int(min(self.utilization_avg + 0.5, 255.0))
        wants_flip = (
            util <= self.CONGESTION_RELEASE_PCT
            if self.congested
            else util >= self.CONGESTION_ENGAGE_PCT
        )
        self.congestion_confirm_runs = (
            self.congestion_confirm_runs + 1 if wants_flip else 0
        )
        if self.congestion_confirm_runs >= self.CONGESTION_CONFIRM_RUNS:
            self.congested = not self.congested
            self.congestion_confirm_runs = 0

    def roll_hour(self):
        """The hourly pass: summarise, recommend, then shift every bitmap along by one hour."""
        self.denominator_history = [
            self.filtering_denominator
        ] + self.denominator_history[:-1]

        per_hop = [0] * (self.MAX_HOP + 1)
        total = 0
        for node_hash, (hops, seen) in self.entries.items():
            if not self.passes_filter(node_hash, self.filtering_denominator):
                continue
            if seen:
                per_hop[hops] += 1
                total += 1
        self.last_per_hop = per_hop
        self.last_total = total

        # Politeness reads the same smoothed utilisation as the gate (HopScalingModule.cpp:238-246):
        # busy means strict, the engage band means the midpoint, a quiet channel means generous.
        util = int(min(self.utilization_avg + 0.5, 255.0))
        if util >= self.CONGESTION_STRICT_PCT:
            self.polite_numer = self.POLITENESS_STRICT
        elif util >= self.CONGESTION_ENGAGE_PCT:
            self.polite_numer = self.POLITENESS_DEFAULT
        else:
            self.polite_numer = self.POLITENESS_GENEROUS

        self.last_suggested_hop = self._walk(per_hop, total)
        self.last_scaled_per_hop = [
            count * self.filtering_denominator for count in per_hop
        ]

        # Scale down when the sample has thinned out, holding the filtering denominator for 13
        # rolls so the buckets it scaled are not reinterpreted under a different one.
        if total * 100 < self.CAPACITY * self.FILL_LOW_PCT:
            if self.sampling_denominator > self.DENOM_MIN:
                self.sampling_denominator //= 2
        if self.filtering_denominator > self.sampling_denominator:
            if self.hold_rolls_remaining > 0:
                self.hold_rolls_remaining -= 1
            if self.hold_rolls_remaining == 0:
                self.filtering_denominator = max(
                    self.filtering_denominator // 2, self.sampling_denominator
                )

        for entry in self.entries.values():
            entry[1] = (entry[1] << 1) & 0x1FFF
        self.rolls += 1
        return self.last_suggested_hop

    def _walk(self, per_hop, total):
        """The recommendation: the first hop that reaches enough nodes, plus one if it is cheap.

        "Enough" and "cheap" are both scaled - TRANSPORT.md.
        """
        if total <= 0:
            return self.MAX_HOP
        suggested = self.MAX_HOP
        cumulative = 0
        for hop in range(self.MAX_HOP + 1):
            cumulative += per_hop[hop] * self.filtering_denominator
            if cumulative >= self.target_affected_nodes:
                suggested = hop
                break
        if suggested < self.MAX_HOP:
            at_next = per_hop[suggested + 1] * self.filtering_denominator
            gap = self.max_target_nodes - self.target_affected_nodes
            if (cumulative + at_next) * self.POLITENESS_DENOM <= (
                self.target_affected_nodes * self.POLITENESS_DENOM
                + gap * self.polite_numer
            ):
                suggested += 1
        return suggested


class WarmEntry:
    """One 40-byte `WarmNodeEntry`: node number, last_heard, and a Curve25519 public key.

    Flags packed into last_heard quantise warm recency to 128 s, which eviction sorts on.
    """

    __slots__ = ("last_heard", "has_key", "role", "xeddsa_signed", "is_protected")

    def __init__(
        self, last_heard, has_key=False, role=CLIENT, xeddsa_signed=False, is_protected=False
    ):
        self.last_heard = warm_quantise(last_heard)
        self.has_key = has_key
        self.role = role
        self.xeddsa_signed = xeddsa_signed
        self.is_protected = is_protected


class RouteHealth:
    """How fresh a learned next hop is, and how many directed deliveries to it have failed.

    RAM-only in the firmware too; it lets getNextHop() decay a dead hop back to flooding.
    """

    __slots__ = ("learned_at", "consecutive_failures", "last_next_hop")

    def __init__(self, learned_at, next_hop):
        self.learned_at = learned_at
        self.consecutive_failures = 0
        self.last_next_hop = next_hop


class QueueEntry:
    """A packet waiting for the channel.

    `tx_after` is an absolute deadline; the late-rebroadcast window is nothing more than setting it.
    """

    __slots__ = ("packet", "tx_after", "sent", "backoffs")

    def __init__(self, packet, tx_after=0.0):
        self.packet = packet
        self.tx_after = tx_after
        self.sent = False
        # Only read under the legacy profile, where exceeding a cap discarded the packet.
        self.backoffs = 0


BUSY_UNION_MODES = ("legacy", "exact")


def validate_busy_union(busy_union="exact"):
    """Reject an unknown busy-time union mode."""
    if busy_union not in BUSY_UNION_MODES:
        raise ValueError(
            f"busy-union must be one of {', '.join(BUSY_UNION_MODES)}, not {busy_union!r}"
        )
    return busy_union


def _roll_util_ring(radio, now):
    """Roll the 10 s busy ring forward to `now`, matching log_airtime."""
    elapsed = int((now - radio.util_epoch) // 10000.0)
    if elapsed > 0:
        if elapsed >= len(radio.util_ring):
            radio.util_ring = [0.0] * len(radio.util_ring)
            radio.util_cat = {k: [0.0] * len(radio.util_ring) for k in radio.util_cat}
            radio.util_index = 0
        else:
            for _ in range(elapsed):
                radio.util_index = (radio.util_index + 1) % len(radio.util_ring)
                radio.util_ring[radio.util_index] = 0.0
                for ring in radio.util_cat.values():
                    ring[radio.util_index] = 0.0
        radio.util_epoch += elapsed * 10000.0


def _credit_util_bucket(radio, t, ms, kind=None):
    """Credit `ms` to the 10 s bucket containing `t` if it is still in the ring."""
    bucket = int(math.floor(t / 10000.0))
    back = int(round((radio.util_epoch - bucket * 10000.0) / 10000.0))
    if back < 0 or back >= len(radio.util_ring):
        return
    index = (radio.util_index - back) % len(radio.util_ring)
    radio.util_ring[index] += ms
    if kind in radio.util_cat:
        radio.util_cat[kind][index] += ms


def _sense_busy_exact(radio, start, end, kind=None):
    """Merge [start, end] into recent intervals and credit only newly covered time."""
    if end <= start:
        return 0.0
    intervals = radio._busy_intervals
    portions = []
    cursor = start
    for s, e in intervals:
        if e <= cursor:
            continue
        if s >= end:
            break
        if s > cursor:
            portions.append((cursor, min(s, end)))
        cursor = max(cursor, e)
        if cursor >= end:
            break
    if cursor < end:
        portions.append((cursor, end))
    merged = []
    for s, e in sorted(intervals + [(start, end)]):
        if merged and s <= merged[-1][1]:
            if e > merged[-1][1]:
                merged[-1] = (merged[-1][0], e)
        else:
            merged.append((s, e))
    max_end = max(radio._busy_max_end, end)
    radio._busy_max_end = max_end
    horizon = max_end - radio.busy_history_ms
    radio._busy_intervals = [iv for iv in merged if iv[1] > horizon]
    if end > radio.sense_until:
        radio.sense_until = end
    charged = 0.0
    _roll_util_ring(radio, end)
    for a, b in portions:
        charged += b - a
        pos = a
        while pos < b:
            bucket = int(math.floor(pos / 10000.0))
            stop = min(b, (bucket + 1) * 10000.0)
            if stop <= pos:
                stop = b
            _credit_util_bucket(radio, pos, stop - pos, kind)
            pos = stop
    return charged


class RadioChannel:
    """A second radio's own busy time and utilisation rings. No shared state with channel A."""

    __slots__ = ("sense_until", "busy_until", "util_ring", "util_cat", "util_cat_index",
                 "util_index", "util_epoch", "tx_ring", "tx_index", "tx_epoch",
                 "busy_union", "busy_history_ms", "_busy_intervals", "_busy_max_end")

    def __init__(self, busy_union=False, history_ms=MAX_AIRTIME_MS):
        self.sense_until = 0.0
        self.busy_until = 0.0
        self.busy_union = bool(busy_union)
        self.busy_history_ms = float(history_ms)
        self._busy_intervals = []
        self._busy_max_end = 0.0
        self.util_ring = [0.0] * 6
        self.util_cat = {k: [0.0] * 6 for k in ("own_tx", "rx_first", "rx_dup", "rx_all", "background")}
        self.util_cat_index = 0
        self.util_index = 0
        self.util_epoch = 0.0
        self.tx_ring = [0.0] * 60
        self.tx_index = 0
        self.tx_epoch = 0.0

    def log_airtime(self, now, ms, kind=None):
        elapsed = int((now - self.util_epoch) // 10000.0)
        if elapsed > 0:
            if elapsed >= len(self.util_ring):
                self.util_ring = [0.0] * len(self.util_ring)
                self.util_cat = {k: [0.0] * len(self.util_ring) for k in self.util_cat}
                self.util_index = 0
            else:
                for _ in range(elapsed):
                    self.util_index = (self.util_index + 1) % len(self.util_ring)
                    self.util_ring[self.util_index] = 0.0
                    for ring in self.util_cat.values():
                        ring[self.util_index] = 0.0
            self.util_epoch += elapsed * 10000.0
        # The ring is the union of busy intervals (sense_busy); a typed entry is a breakdown of
        # that union, not an extra charge. Adding both was double-counting own TX and RX_ALL.
        if kind is None:
            self.util_ring[self.util_index] += ms
        if kind in self.util_cat:
            self.util_cat[kind][self.util_index] += ms

    def sense_busy(self, start, end, kind=None):
        if self.busy_union:
            return _sense_busy_exact(self, start, end, kind)
        charged = max(0.0, end - max(start, self.sense_until))
        if end > self.sense_until:
            self.sense_until = end
        if charged:
            self.log_airtime(end, charged)
            if kind in self.util_cat:
                self.util_cat[kind][self.util_index] += charged
        return charged

    def channel_utilization_percent(self, now):
        self.log_airtime(now, 0.0)
        return (sum(self.util_ring) / (len(self.util_ring) * 10000.0)) * 100.0

    def channel_utilization_breakdown(self, now):
        self.log_airtime(now, 0.0)
        scale = 100.0 / (len(self.util_ring) * 10000.0)
        return {k: round(sum(v) * scale, 4) for k, v in self.util_cat.items()}

    def log_tx_airtime(self, now, ms, kind="own_tx", write_category=True):
        if write_category:
            self.log_airtime(now, ms, kind=kind)
        else:
            self.log_airtime(now, 0.0)
        elapsed = int((now - self.tx_epoch) // 60000.0)
        if elapsed > 0:
            if elapsed >= len(self.tx_ring):
                self.tx_ring = [0.0] * len(self.tx_ring)
                self.tx_index = 0
            else:
                for _ in range(elapsed):
                    self.tx_index = (self.tx_index + 1) % len(self.tx_ring)
                    self.tx_ring[self.tx_index] = 0.0
            self.tx_epoch += elapsed * 60000.0
        self.tx_ring[self.tx_index] += ms


class Node:
    __slots__ = (
        "index",
        "x",
        "y",
        # Metres above sea level under the node, and antenna above that. Zero and the default
        # height with no terrain, so a flat run computes exactly what it always did.
        "ground_m",
        "antenna_height_m",
        "role",
        "is_server",
        "seen",
        "pending",
        "app",
        "busy_until",
        "sense_until",
        "background_busy_percent",
        "channel_b",
        "originates_dm",
        "queue_depth",
        # 2.8 state
        "node_num",
        "rebroadcast_mode",
        "favourites",
        "history",
        "queue",
        "tx_token",
        "nodedb",
        "warm",
        "cold_keys",
        "max_num_nodes",
        "warm_num_nodes",
        "cold_cache_size",
        "signature_policy",
        "history_max",
        "platform",
        "radio",
        "profile",
        "online",
        "offline_ms",
        "offline_since",
        "route_health",
        "reliable",
        "util_ring",
        "util_cat",
        "util_index",
        "util_epoch",
        "busy_union",
        "busy_history_ms",
        "_busy_intervals",
        "_busy_max_end",
        "tx_ring",
        "tx_index",
        "tx_epoch",
        "repeat_counts",
        "repeat_seq",
        "route_cache",
        "tm_rate",
        "tm_position",
        "position_sent_at",
        "position_sent_fp",
        "hop_scaling",
        "observed_hops",
        "required_hop",
        "relay_only",
        # Measured share of consecutive positions whose 19-bit cell changes (D2); 0 keeps
        # every repeat in the same cell, which is the firmware dedup case.
        "position_change_share",
    )

    def __init__(
        self,
        index,
        x,
        y,
        role=CLIENT,
        relay_only=False,
        node_num=None,
        max_num_nodes=MAX_NUM_NODES,
        warm_num_nodes=0,
        cold_cache_size=0,
        signature_policy=SIGNATURE_POLICY_COMPATIBLE,
        platform="nrf52840",
        profile=None,
    ):
        self.index = index
        self.x = x
        self.y = y
        # Filled by `Mesh._lift_to_terrain()` when a scenario carries ground. Until then the node is
        # at sea level with the path-loss model's own default antenna height, which is what every
        # run before terrain existed assumed without saying so.
        self.ground_m = 0.0
        self.antenna_height_m = None
        self.role = role
        # A population added to relay only: it originates nothing, so its offered rates are zero.
        self.relay_only = relay_only
        self.position_change_share = 0.0
        self.is_server = False
        self.seen = {}  # packet id -> time first heard, for duplicate suppression
        self.pending = (
            {}
        )  # packet id -> cancellation record, so a rebroadcast can be dropped
        self.app = None  # whatever the campaign attaches; the mesh never inspects it
        # Whether anyone ever types on this node. False is an unattended deployment - a solar
        # repeater, a sensor, a node whose owner reads and never writes - which still relays
        # everything and is still a valid destination, but never starts a conversation.
        self.originates_dm = True
        self.busy_until = 0.0  # a radio transmits one packet at a time
        # What the energy detector saw, ours and everyone else's, where busy_until is only our
        # own transmission. It exists so overlapping signals are charged once - TRAPS 5.
        self.sense_until = 0.0
        self.busy_union = False
        self.busy_history_ms = MAX_AIRTIME_MS
        self._busy_intervals = []
        self._busy_max_end = 0.0
        # A sensitivity arm: channel time occupied by traffic the capture cannot see. It is added
        # to the utilisation the node reports and to the gate that reads it; zero is byte-identical.
        self.background_busy_percent = 0.0
        self.channel_b = None
        self.queue_depth = 0

        # A real 32-bit node number, so two nodes can share a last byte as they do on a real mesh.
        # Routing detects that collision rather than being safe against it by construction, so the
        # detection cannot be exercised without real numbers.
        self.node_num = node_num if node_num is not None else (index + 1)
        self.rebroadcast_mode = REBROADCAST_ALL
        self.favourites = set()  # node indices this operator marked favourite
        # packet id -> SeenRecord (PacketHistory), bounded, oldest evicted. Ordered so the eviction
        # is a popitem rather than a scan for the minimum rx_time - see remember().
        self.history = OrderedDict()
        self.queue = []  # QueueEntry, MeshPacketQueue order
        self.tx_token = (
            None  # the single pending transmit timer, overwritten like the firmware's
        )
        # The hot store: node index -> NodeRecord. Bounded, and the bound is load-bearing - it caps
        # what can be resolved, routed to, or counted as online.
        self.nodedb = {}
        # Which board this is, and therefore how much of the mesh it can hold in RAM.
        self.platform = platform
        # Which radio family sits on that board. The platform name is an MCU, not a radio; every
        # board the census names is modelled as the modern SX126x family, whose CAD scan is what
        # RadioInterface.h:107-131 reports. A test can name an RF95 on one node.
        self.radio = PLATFORM_RADIO.get(platform, DEFAULT_RADIO)
        # Which firmware this node is running. Per-node, because a real mesh is never all on one
        # version.
        self.profile = profile if profile is not None else Profile("2.8")
        # False once the node has been taken down. An offline node neither transmits nor receives,
        # and its NodeDB goes stale in everyone else's store rather than being deleted from it.
        self.online = True
        self.offline_ms = 0.0
        self.offline_since = None
        self.max_num_nodes = max_num_nodes
        # The warm tier: node index -> WarmEntry, for peers evicted from the hot store. A node is
        # in one or the other, never both. Zero slots means the platform has no warm tier.
        self.warm = {}
        self.warm_num_nodes = warm_num_nodes
        # The cold tier: keys seen on the wire, usable on the inbound-decrypt path and never
        # authoritative, so nothing routes or resolves from it.
        self.cold_keys = set()
        self.cold_cache_size = cold_cache_size
        # config.security.packet_signature_policy. Only affects what this node accepts, never what
        # it sends: a node signs whatever it can whichever policy it runs.
        self.signature_policy = signature_policy
        self.history_max = packet_history_max(max_num_nodes)
        self.route_health = {}  # destination index -> RouteHealth
        self.reliable = {}  # packet id -> pending retransmission record

        # AirTime's 6 x 10 s ring of channel-busy milliseconds. Counts our own transmissions and
        # every packet we could hear, which is what channelUtilizationPercent() reports.
        self.util_ring = [0.0] * 6
        self.util_cat = {k: [0.0] * 6 for k in ("own_tx", "rx_first", "rx_dup", "rx_all", "background")}
        self.util_index = 0
        self.util_epoch = 0.0
        # AirTime's TX ring: 60 x 1 minute of our own transmit time, which is a different window
        # from the channel-utilisation ring above.
        self.tx_ring = [0.0] * 60
        self.tx_index = 0
        self.tx_epoch = 0.0
        # RepeatScalingModule's ring of (sender, id) duplicate counts, replaced round-robin and
        # small enough to thrash on a busy mesh - which is why its size is modelled.
        self.repeat_counts = [None] * REPEAT_TRACKER_SIZE
        self.repeat_seq = 0
        # TrafficManagementModule's overflow cache of next-hop hints, unbounded by the hot store,
        # so it can hold a route for a node the NodeDB evicted or never admitted.
        self.route_cache = {}
        # TrafficManagementModule's per-sender rate window: origin node number -> receive times.
        self.tm_rate = {}
        # TrafficManagementModule's position dedup: origin -> (fingerprint, time last let through).
        self.tm_position = {}
        # PositionModule's sender-side stationary floor: when this node last put a position on
        # the air and in which cell, so only an unchanged position is held to the floor.
        self.position_sent_at = None
        self.position_sent_fp = None
        # The firmware's estimator, when this node's release has it, and the exhaustive count the
        # transport can take for free. Reporting both is what says how far apart they are.
        self.hop_scaling = None
        self.observed_hops = {}
        # getLastRequiredHop: HOP_MAX until the module has rolled at least once with something in
        # it, then the walk's answer raised to this role's floor.
        self.required_hop = HopScaling.MAX_HOP

    @property
    def relay_byte(self):
        """NodeDB::getLastByteOfNodeNum - all of our number that fits in `relay_node`.

        A zero low byte goes out as 0xFF, so that value answers for twice as many nodes.
        """
        return (self.node_num & 0xFF) or 0xFF

    def position(self):
        return (self.x, self.y)

    def position3(self):
        """Where the antenna is, in three dimensions. Absolute altitude, not height above ground.

        Inert on flat ground and load-bearing over terrain - TRANSPORT.md.
        """
        return (self.x, self.y, self.altitude)

    @property
    def altitude(self):
        return self.ground_m + (
            self.antenna_height_m if self.antenna_height_m is not None else 0.0
        )

    def is_router_like(self):
        return self.role in ROUTER_LIKE

    @property
    def direct_neighbours(self):
        """Peers in the hot store recorded at zero hops away.

        The exact figure HopScalingModule's perHop[0] is a sampled estimate of.
        """
        return sum(1 for record in self.nodedb.values() if record.hops_away == 0)

    # ---- NodeDB (hot store) ------------------------------------------------------------

    def update_from(self, peer, now, hops_away=None):
        """NodeDB::updateFrom - note that we heard a peer, and how far away it is.

        "Never established" is not "zero hops", and re-admission does not restore routing.
        """
        record = self.nodedb.get(peer)
        if record is None:
            warm = self.warm_take(peer)
            record = NodeRecord(
                now,
                hops_away,
                is_favourite=peer in self.favourites,
                has_key=warm.has_key if warm else False,
                xeddsa_signed=warm.xeddsa_signed if warm else False,
            )
            self.nodedb[peer] = record
        else:
            record.last_heard = now
            if hops_away is not None:
                record.hops_away = hops_away
        return record

    def trim_nodedb(self):
        """Demote the stalest unprotected record when the store overflows, per record dropped.

        How a learned route dies with no expiry involved - TRANSPORT.md.
        """
        dropped = []
        while len(self.nodedb) > self.max_num_nodes:
            victim = min(
                self.nodedb,
                key=lambda peer: (
                    self.nodedb[peer].is_protected,
                    self.nodedb[peer].last_heard,
                ),
            )
            record = self.nodedb.pop(victim)
            dropped.append((record, self.warm_absorb(victim, record)))
        return dropped

    # ---- warm tier (WarmNodeStore) ----------------------------------------------------

    def warm_absorb(self, peer, record):
        """WarmNodeStore::absorb - keep an evicted node's identity, key and role, not its routing.

        The key is what the tier exists for, so keyless entries are evicted first. TRANSPORT.md.
        """
        if not self.warm_num_nodes:
            return "no_tier"
        entry = WarmEntry(
            last_heard=record.last_heard,
            has_key=record.has_key,
            role=self.role,
            xeddsa_signed=record.xeddsa_signed,
            is_protected=record.is_protected,
        )
        if peer in self.warm:
            self.warm[peer] = entry
            return "stored"
        outcome = "stored"
        if len(self.warm) >= self.warm_num_nodes:
            keyless = [p for p, e in self.warm.items() if not e.has_key]
            if not keyless and not entry.has_key:
                # A keyless candidate cannot displace a keyed entry, so it is simply not kept.
                return "refused"
            victim = min(
                keyless or list(self.warm), key=lambda p: self.warm[p].last_heard
            )
            del self.warm[victim]
            outcome = "replaced"
        self.warm[peer] = entry
        return outcome

    def warm_take(self, peer):
        """WarmNodeStore::take - re-admission to the hot store empties the warm slot.

        A node lives in hot or warm, never both, and routing does not come back with it.
        """
        return self.warm.pop(peer, None)

    def warm_key(self, peer):
        """`copyPublicKey`: hot first, then warm. Both are authoritative.

        A node always holds its own key, so it can verify its own relay coming back.
        """
        if peer == self.index:
            return True
        record = self.nodedb.get(peer)
        if record is not None and record.has_key:
            return True
        entry = self.warm.get(peer)
        if entry is not None and entry.has_key:
            return True
        return False

    def knows_key(self, peer):
        """`copyPublicKeyForDecrypt`: the authoritative tiers, or a key-proven cold-cache entry.

        The cold tier may answer this and may not claim an identity - TRANSPORT.md.
        """
        return self.warm_key(peer) or peer in self.cold_keys

    def knows(self, peer):
        """Is this peer in the hot store at all? KNOWN_ONLY and LOCAL_ONLY ask exactly this."""
        return peer in self.nodedb

    def num_online(self, now):
        """NodeDB::getNumOnlineMeshNodes - bounded by the store *and* by a two-hour window.

        The congestion coefficient's input, and so what bounds it to the store, not the mesh.
        """
        cutoff = now - NUM_ONLINE_SECS * 1000.0
        return sum(1 for r in self.nodedb.values() if r.last_heard >= cutoff)

    # ---- PacketHistory ----------------------------------------------------------------

    def remember(self, packet_id, record):
        """Insert a history record, evicting the oldest when the ring is full.

        Insertion order is rx_time order - `now` only moves forward - so the oldest is the front of
        the ring and eviction needs no search. It was a min() over every entry on every insertion,
        which on a full 300-entry ring was a fifth of a large run's whole CPU time.

        move_to_end is what makes that hold: re-remembering an id already present (the same packet
        heard again, mesh.py's _receive) updates its rx_time, and a plain assignment would leave it
        at its original position and evict it as though it were still the oldest.
        """
        self.history[packet_id] = record
        self.history.move_to_end(packet_id)
        self.seen[packet_id] = record.rx_time
        while len(self.history) > self.history_max:
            oldest, _ = self.history.popitem(last=False)
            # `seen` is the campaign-facing view of the same ring; letting it outlive the record
            # would restore the suppression the eviction just gave up.
            self.seen.pop(oldest, None)

    def log_airtime(self, now, ms, kind=None):
        """Add busy milliseconds to the current 10 s bucket, rolling the ring as time passes."""
        elapsed = int((now - self.util_epoch) // 10000.0)
        if elapsed > 0:
            if elapsed >= len(self.util_ring):
                self.util_ring = [0.0] * len(self.util_ring)
                self.util_cat = {k: [0.0] * len(self.util_ring) for k in self.util_cat}
                self.util_index = 0
            else:
                for _ in range(elapsed):
                    self.util_index = (self.util_index + 1) % len(self.util_ring)
                    self.util_ring[self.util_index] = 0.0
                    for ring in self.util_cat.values():
                        ring[self.util_index] = 0.0
            self.util_epoch += elapsed * 10000.0
        # The ring is the union of busy intervals (sense_busy); a typed entry is a breakdown of
        # that union, not an extra charge. Adding both was double-counting own TX and RX_ALL.
        if kind is None:
            self.util_ring[self.util_index] += ms
        if kind in self.util_cat:
            self.util_cat[kind][self.util_index] += ms

    def sense_busy(self, start, end, kind=None):
        """Charge the channel-busy time this radio could actually observe over [start, end].

        The union of busy stretches, not their sum: one detector cannot count transmitters. TRAPS 5.
        """
        if self.busy_union:
            return _sense_busy_exact(self, start, end, kind)
        charged = max(0.0, end - max(start, self.sense_until))
        if end > self.sense_until:
            self.sense_until = end
        if charged:
            self.log_airtime(end, charged)
            if kind in self.util_cat:
                self.util_cat[kind][self.util_index] += charged
        return charged

    def channel_utilization_percent(self, now):
        self.log_airtime(now, 0.0)  # roll the ring forward before reading it
        measured = (sum(self.util_ring) / (len(self.util_ring) * 10000.0)) * 100.0
        return min(100.0, measured + self.background_busy_percent)

    def channel_utilization_breakdown(self, now):
        self.log_airtime(now, 0.0)
        scale = 100.0 / (len(self.util_ring) * 10000.0)
        out = {k: round(sum(v) * scale, 4) for k, v in self.util_cat.items()}
        out["background"] = round(out.get("background", 0.0) + self.background_busy_percent, 4)
        return out

    def log_tx_airtime(self, now, ms, write_category=True):
        """AirTime's second ring: our own transmissions only, per minute over the last hour.

        A different window from channel utilisation, and the one the duty cycle binds against.
        """
        elapsed = int((now - self.tx_epoch) // 60000.0)
        if elapsed > 0:
            if elapsed >= len(self.tx_ring):
                self.tx_ring = [0.0] * len(self.tx_ring)
                self.tx_index = 0
            else:
                for _ in range(elapsed):
                    self.tx_index = (self.tx_index + 1) % len(self.tx_ring)
                    self.tx_ring[self.tx_index] = 0.0
            self.tx_epoch += elapsed * 60000.0
        self.tx_ring[self.tx_index] += ms
        # The firmware's channelUtilization also counts our own TX (airtime.cpp:42-52).
        # firmware-split charges it once at delivery through sense_busy; still roll the ring.
        if write_category:
            self.log_airtime(now, ms, kind="own_tx")
        else:
            self.log_airtime(now, 0.0)

    def utilization_tx_percent(self, now):
        """AirTime::utilizationTXPercent - the share of the last hour we spent transmitting."""
        self.log_tx_airtime(now, 0.0)
        return (sum(self.tx_ring) / (len(self.tx_ring) * 60000.0)) * 100.0


class Transmission:
    """A packet occupying the channel. Reception is decided when it ends."""

    __slots__ = ("packet", "tx_node", "start", "end", "sender_role", "uid", "channel",
                 "preset")

    def __init__(self, packet, tx_node, start, end, sender_role, uid=None,
                 channel=0, preset=None):
        self.packet = packet
        self.tx_node = tx_node
        self.start = start
        self.end = end
        self.sender_role = sender_role
        self.uid = uid
        self.channel = channel
        self.preset = preset


def place_nodes(count, area, rng, min_dist=300.0):
    """Poisson-disc-ish placement: uniform, rejecting anything too close to an existing node.

    The spacing stops stacked nodes making the mesh look better connected than a deployment.
    """
    points = []
    attempts = 0
    while len(points) < count and attempts < count * 4000:
        attempts += 1
        p = (rng.uniform(0, area), rng.uniform(0, area))
        if all(math.dist(p, q) >= min_dist for q in points):
            points.append(p)
    if len(points) < count:
        raise RuntimeError(f"could not place {count} nodes at {min_dist} m in {area} m")
    return points


def place_clustered(count, area, rng, min_dist, towns=4, spread=0.10):
    """Towns, with a thin scatter between them. What most regional meshes look like.

    Nine in ten nodes belong to a town; the rest hold the mesh together. TRANSPORT.md.
    """
    centres = [
        (rng.uniform(0.15, 0.85) * area, rng.uniform(0.15, 0.85) * area)
        for _ in range(towns)
    ]
    points, attempts = [], 0
    while len(points) < count and attempts < count * 4000:
        attempts += 1
        if rng.random() < 0.9:
            cx, cy = centres[rng.randrange(towns)]
            p = (rng.gauss(cx, spread * area), rng.gauss(cy, spread * area))
        else:
            p = (rng.uniform(0, area), rng.uniform(0, area))
        if not (0 <= p[0] <= area and 0 <= p[1] <= area):
            continue
        if all(math.dist(p, q) >= min_dist for q in points):
            points.append(p)
    if len(points) < count:
        raise RuntimeError("clustered placement could not converge")
    return points


def place_corridor(count, area, rng, min_dist, aspect=6.0):
    """A valley, a road, a coastline: long and thin, so the diameter is huge for the node count.

    Hop limit binds far harder than in a square, and placement is nearly one-dimensional.
    """
    length = area * math.sqrt(aspect)
    width = area / math.sqrt(aspect)
    points, attempts = [], 0
    while len(points) < count and attempts < count * 4000:
        attempts += 1
        p = (rng.uniform(0, length), rng.uniform(0, width))
        if all(math.dist(p, q) >= min_dist for q in points):
            points.append(p)
    if len(points) < count:
        raise RuntimeError("corridor placement could not converge")
    return points


def place_hub(count, area, rng, min_dist, spokes=6):
    """A dense core with radial arms. The core hears everything; the spoke ends hear almost nothing.

    Every well-connected node is in one place, so archives among them are maximally redundant.
    """
    centre = (area / 2, area / 2)
    points, attempts = [], 0
    core = max(1, count // 3)
    while len(points) < count and attempts < count * 4000:
        attempts += 1
        if len(points) < core:
            p = (rng.gauss(centre[0], 0.08 * area), rng.gauss(centre[1], 0.08 * area))
        else:
            angle = (rng.randrange(spokes) / spokes) * 2 * math.pi
            along = rng.uniform(0.1, 0.5) * area
            jitter = rng.gauss(0, 0.02 * area)
            p = (
                centre[0] + math.cos(angle) * along + jitter,
                centre[1] + math.sin(angle) * along + jitter,
            )
        if not (0 <= p[0] <= area and 0 <= p[1] <= area):
            continue
        if all(math.dist(p, q) >= min_dist for q in points):
            points.append(p)
    if len(points) < count:
        raise RuntimeError("hub placement could not converge")
    return points


def line_spacing(conf):
    """The spacing that puts a node in contact with its immediate neighbours and nobody else.

    Halfway in dB between the neighbour link and the second neighbour, because an octave of
    distance is all the room the budget has: at a suburban exponent that is about 13 dB, so
    either margin can only be half of it. Bisected on the run's own budget rather than tabulated,
    so the answer follows the preset, the power and the path-loss model.
    """
    import lib.phy as phy

    sensitivity = phy.effective_sensitivity(conf)

    def budget(d):
        return conf.PTX + 2 * conf.GL - phy.estimate_path_loss(conf, d, conf.FREQ)

    # budget() falls monotonically, so the sum of the two margins does too, and the crossing is
    # the spacing whose neighbour margin equals the second neighbour's deficit.
    def error(d):
        return budget(d) + budget(2 * d) - 2 * sensitivity

    lo, hi = 1.0, 1.0
    while error(hi) > 0 and hi < 1_000_000.0:
        hi *= 2
    for _ in range(80):
        mid = (lo + hi) / 2
        if error(mid) > 0:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def place_line(count, area, rng, min_dist, conf=None):
    """Nodes evenly spaced along a straight line, each in contact with its neighbours alone.

    A manufactured mesh rather than a shape a deployment has: the diameter is the node count, so
    every hop limit binds, and `--area` decides nothing because the spacing comes from the budget.
    """
    spacing = max(min_dist, line_spacing(conf) if conf is not None else area / max(1, count - 1))
    return [(i * spacing, area / 2) for i in range(count)]


def place_chain(count, area, rng, min_dist, towns=None, spread=0.035):
    """Towns strung out in a line, each linked to the next. A valley, a rail line, a coast road.

    A mesh that is long *and* connected, where a stretched uniform field fragments. TRANSPORT.md.
    """
    towns = towns or max(3, count // 8)
    # Span the diagonal so the chain has room; step is what keeps consecutive towns in contact.
    step = area * 1.35 / max(1, towns - 1)
    centres = [
        (0.06 * area + i * step * 0.70, 0.5 * area + rng.gauss(0, 0.05 * area))
        for i in range(towns)
    ]
    points, attempts = [], 0
    while len(points) < count and attempts < count * 6000:
        attempts += 1
        cx, cy = (
            centres[len(points) % towns]
            if rng.random() < 0.92
            else centres[rng.randrange(towns)]
        )
        p = (rng.gauss(cx, spread * area), rng.gauss(cy, spread * area))
        if all(math.dist(p, q) >= min_dist for q in points):
            points.append(p)
    if len(points) < count:
        raise RuntimeError("chain placement could not converge")
    return points


TOPOLOGIES = {
    "uniform": lambda c, a, r, m: place_nodes(c, a, r, m),
    "clustered": place_clustered,
    "corridor": place_corridor,
    "hub": place_hub,
    "chain": place_chain,
    "line": place_line,
}

# What `mixed` draws from, pinned rather than taken from TOPOLOGIES: the draw is an index into a
# sorted list, so adding a shape would have silently renamed every earlier `mixed` run's mesh.
# `line` is manufactured rather than a shape a mesh has, so it does not belong in the sample.
MIXED_TOPOLOGIES = ("chain", "clustered", "corridor", "hub", "uniform")


def place(topology, count, area, rng, min_dist=300.0, conf=None):
    """Place nodes by the named generator. `mixed` draws the generator from the same seed.

    So a sweep samples across mesh shapes rather than across draws of one shape.
    """
    if topology == "mixed":
        topology = MIXED_TOPOLOGIES[rng.randrange(len(MIXED_TOPOLOGIES))]
    generator = TOPOLOGIES[topology]
    # Only the line needs the budget: its whole definition is a distance in dB, not in metres.
    extra = {"conf": conf} if generator is place_line else {}
    return generator(count, area, rng, min_dist, **extra), topology


def _mix64(x):
    """SplitMix64's finaliser. Avalanches hard, so neighbouring lattice indices are unrelated."""
    x &= 0xFFFFFFFFFFFFFFFF
    x = ((x ^ (x >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
    x = ((x ^ (x >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
    return (x ^ (x >> 31)) & 0xFFFFFFFFFFFFFFFF


def _unit(*key):
    """A deterministic uniform in [0, 1) from an integer key. Draws nothing from any RNG."""
    h = 0x9E3779B97F4A7C15
    for k in key:
        h = _mix64(h ^ (int(k) & 0xFFFFFFFFFFFFFFFF))
    return h / 18446744073709551616.0


def _lattice_gauss(*key):
    """Approximately N(0, 1) at one lattice point. Irwin-Hall with four samples."""
    total = _unit(*key, 0) + _unit(*key, 1) + _unit(*key, 2) + _unit(*key, 3)
    return (total - 2.0) * 1.7320508075688772  # variance 1/3, so scale by sqrt(3)


class NoiseField:
    """A noise floor that moves, reported as an offset in dB. Positive is a worse band.

    Hashed rather than drawn, and three profiles deep - TRANSPORT.md. Lift belongs to `Ducting`.
    """

    MAX_SAMPLES = 64  # a 28.6 s VERY_LONG_SLOW frame at tau=500 ms would otherwise cost 57 hashes

    def __init__(
        self,
        seed,
        temporal=False,
        transient=False,
        periodic=False,
        sigma_db=3.0,
        tau_ms=500.0,
        transient_rate_per_hour=0.0,
        transient_db=8.0,
        transient_ms=30000.0,
        transient_radius_frac=0.35,
        pulse_interval_ms=10000.0,
        pulse_ms=200.0,
        area=8000.0,
    ):
        self.seed = int(seed) & 0xFFFFFFFF
        self.temporal = temporal
        self.transient = transient
        self.periodic = periodic
        self.pulse_interval_ms = max(1.0, pulse_interval_ms)
        self.pulse_ms = max(0.0, pulse_ms)
        self.sigma_db = sigma_db
        self.tau_ms = max(1.0, tau_ms)
        self.transient_rate = transient_rate_per_hour
        self.transient_db = transient_db
        self.transient_ms = max(1.0, transient_ms)
        self.transient_radius_frac = transient_radius_frac
        self.area = area

    def _smooth(self, lane, t_ms):
        """The field at one instant: lattice values a coherence time apart, smoothstepped between."""
        x = t_ms / self.tau_ms
        i0 = math.floor(x)
        frac = x - i0
        a = _lattice_gauss(self.seed, lane, i0)
        b = _lattice_gauss(self.seed, lane, i0 + 1)
        return a + (b - a) * (frac * frac * (3.0 - 2.0 * frac))

    def _temporal_db(self, lane, start, end):
        span = max(0.0, end - start)
        steps = min(self.MAX_SAMPLES, int(span / self.tau_ms) + 2)
        worst = self._smooth(lane, start)
        for k in range(1, steps):
            v = self._smooth(lane, start + span * k / (steps - 1))
            if v > worst:
                worst = v
        return self.sigma_db * worst

    def _event_db(self, window, pos):
        """Is there an excursion over this point in this window, and how deep?"""
        chance = min(1.0, self.transient_rate * self.transient_ms / 3600_000.0)
        if _unit(self.seed, 0x51, window) >= chance:
            return 0.0
        cx = _unit(self.seed, 0x52, window) * self.area
        cy = _unit(self.seed, 0x53, window) * self.area
        radius = self.transient_radius_frac * self.area * (0.5 + _unit(self.seed, 0x54, window))
        if math.dist(pos, (cx, cy)) > radius:
            return 0.0
        return self.transient_db * (0.5 + _unit(self.seed, 0x55, window))

    def _transient_db(self, pos, start, end):
        if self.transient_rate <= 0:
            return 0.0
        first = int(math.floor(start / self.transient_ms))
        last = int(math.floor(end / self.transient_ms))
        worst = 0.0
        for w in range(first, min(last, first + self.MAX_SAMPLES) + 1):
            amp = self._event_db(w, pos)
            # The deepest excursion the packet meets decides it, in either direction: one event
            # dominates rather than several averaging out.
            if abs(amp) > abs(worst):
                worst = amp
        return worst

    def wiped(self, start_ms, end_ms):
        """Was this packet in flight when a periodic emitter fired? Then it is simply gone.

        A hard loss, mesh-wide and unjittered, whose length penalty is pure geometry - TRANSPORT.md.
        """
        if not self.periodic or self.pulse_ms <= 0:
            return False
        interval = self.pulse_interval_ms
        first = int(math.floor(start_ms / interval))
        last = int(math.floor(end_ms / interval))
        # A frame longer than the interval always spans a whole pulse.
        if last > first + 1:
            return True
        for k in (first, last):
            pulse_start = k * interval
            if start_ms < pulse_start + self.pulse_ms and end_ms > pulse_start:
                return True
        return False

    def excursion_db(self, lane, pos, start_ms, end_ms):
        """dB to add to the floor for a packet occupying [start_ms, end_ms] at a receiver."""
        total = 0.0
        if self.temporal:
            total += self._temporal_db(lane, start_ms, end_ms)
        if self.transient:
            total += self._transient_db(pos, start_ms, end_ms)
        return total


class Ducting:
    """Tropospheric ducting: episodes when links far beyond normal range come alive.

    Not a gift - the interesting result is what the mesh does afterwards. TRANSPORT.md.
    """

    def __init__(
        self,
        seed,
        rate_per_hour=0.0,
        gain_db=20.0,
        duration_ms=1800000.0,
        area=8000.0,
    ):
        self.seed = int(seed) & 0xFFFFFFFF
        self.rate_per_hour = rate_per_hour
        self.gain_db = gain_db
        self.duration_ms = max(1.0, duration_ms)
        self.area = area

    def gain_db_at(self, t_ms):
        """The lift in dB in force at this instant, or 0.0 outside an episode.

        One figure for the whole mesh, which is the conservative simplification - TRANSPORT.md.
        """
        if self.rate_per_hour <= 0 or self.gain_db == 0:
            return 0.0
        window = int(math.floor(t_ms / self.duration_ms))
        chance = min(1.0, self.rate_per_hour * self.duration_ms / 3600_000.0)
        if _unit(self.seed, 0x7D, window) >= chance:
            return 0.0
        # Episodes are not all alike: half strength to full, so the marginal cases are represented
        # rather than every duct being the same textbook one.
        return self.gain_db * (0.5 + 0.5 * _unit(self.seed, 0x7E, window))


def stretch_points(points, factor):
    """Scale every distance in the mesh by `factor`, about the mesh's own centroid.

    Not the same as a bigger `--area`, which redraws the mesh entirely - TRANSPORT.md.
    """
    if factor == 1.0:
        return points
    if factor <= 0:
        raise ValueError(f"stretch must be positive, got {factor!r}")
    cx = sum(x for x, _ in points) / len(points)
    cy = sum(y for _, y in points) / len(points)
    return [(cx + (x - cx) * factor, cy + (y - cy) * factor) for x, y in points]


# Where a node is, as a gain offset in dB on every link it takes part in. NOT FROM THE FIRMWARE
# AND NOT MEASURED: a stated assumption, and a 26 dB span wide enough to move results. TRANSPORT.md.
SITINGS = {
    "roof": 6.0,
    "desk": 0.0,
    "pocket": -10.0,
    "basement": -20.0,
}

# Named mixes of the above. `local-typical` is the small deployment a hobbyist actually has; `event`
# is a field of people carrying nodes; `backbone` is a line of roof-mounted routers.
SITING_MIXES = {
    "uniform": {"desk": 1.0},
    "local-typical": {"roof": 0.15, "desk": 0.45, "pocket": 0.3, "basement": 0.1},
    "event": {"roof": 0.05, "desk": 0.15, "pocket": 0.8},
    "backbone": {"roof": 0.8, "desk": 0.2},
    # Adversarial. `basement-heavy` is the estate of indoor nodes nobody has re-sited; `worst-case`
    # is every node badly placed, which is not a deployment but is the floor a design has to clear.
    "basement-heavy": {"desk": 0.2, "pocket": 0.3, "basement": 0.5},
    "worst-case": {"pocket": 0.2, "basement": 0.8},
}

# (transmit dB, receive dB) on top of siting. NOT FROM THE FIRMWARE and not measured. The
# asymmetry is the point: watch cancelled_by_weaker_relay, not reach. TRANSPORT.md.
AMPLIFIERS = {
    "none": (0.0, 0.0),
    "modest": (8.0, 0.0),
    "high": (15.0, 0.0),
    # The bad one: a PA with a lossy front end, so it shouts and is slightly deafer than stock.
    "lossy": (15.0, -3.0),
}

AMPLIFIER_MIXES = {
    "none": {"none": 1.0},
    # A few enthusiasts on an otherwise stock mesh.
    "sprinkled": {"none": 0.9, "modest": 0.07, "high": 0.03},
    # The arms race: a third of the mesh amplified once one node starts.
    "arms-race": {"none": 0.65, "modest": 0.2, "high": 0.1, "lossy": 0.05},
}


# Presets no release has, for asking what a different point on the SF/bandwidth curve would buy.
# NOT UPSTREAM, and their sensitivity is extrapolated rather than derived - TRANSPORT.md.
EXTRA_PRESETS = {
    # SF12 at 500 kHz: the slowest spreading on the widest channel. Reach of a long preset with the
    # airtime penalty spread over four times the bandwidth.
    "EXTRA_LONG_TURBO": {
        "bw": 500e3,
        "cr": 8,
        "sf": 12,
        "sensitivity": -131.0,
        "cad_threshold": -134.0,
    },
    # SF5 at 500 kHz: the fastest thing the silicon will do, and the shortest range.
    "EXTRA_SHORT_TURBO": {
        "bw": 500e3,
        "cr": 5,
        "sf": 5,
        "sensitivity": -113.5,
        "cad_threshold": -116.5,
    },
    # SF12 at 250 kHz, for the preset-load SF sweep: a 16.38 ms symbol turns the radio's auto LDRO
    # on, so its airtime formula uses (sf - 2) payload symbols. kTB + 6 dB NF + the SF12 floor.
    "BW250_SF12": {
        "bw": 250e3,
        "cr": 5,
        "sf": 12,
        "sensitivity": -134.02,
        "cad_threshold": -137.02,
    },
}


# Boltzmann thermal noise in a bandwidth, at 290 K, plus a receiver noise figure. -174 dBm/Hz is
# kT at room temperature; 6 dB is the NF the vendored sensitivity table was calculated with.
THERMAL_NOISE_DBM_PER_HZ = -174.0
RECEIVER_NOISE_FIGURE_DB = 6.0


AVAILABILITY_KEY_MODES = ("fixed", "seed")


def validate_availability_key(mode="fixed"):
    """Reject an unknown availability draw-key mode."""
    if mode not in AVAILABILITY_KEY_MODES:
        raise ValueError(
            f"availability-key must be one of {', '.join(AVAILABILITY_KEY_MODES)}, not {mode!r}"
        )
    return mode


def _availability_uniform(tx, rx, packet_id, seed=None):
    """A deterministic per-(tx, rx, packet) draw; consumes no shared RNG."""
    key = f"{int(tx)}|{int(rx)}|{int(packet_id)}"
    if seed is not None:
        key = f"{int(seed)}|{key}"
    digest = hashlib.sha256(key.encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


RX_BUSY_MODES = ("legacy", "firmware-split")


def validate_rx_busy(rx_busy_mode="legacy", rx_crc_share=0.0):
    """Reject a receive busy accounting mode or CRC share that makes no sense."""
    if rx_busy_mode not in RX_BUSY_MODES:
        raise ValueError(
            f"rx-busy-mode must be one of {', '.join(RX_BUSY_MODES)}, not {rx_busy_mode!r}"
        )
    share = float(rx_crc_share)
    if not 0.0 <= share <= 1.0:
        raise ValueError(f"rx-crc-share must be in 0..1, not {rx_crc_share!r}")
    if rx_busy_mode == "legacy" and share != 0.0:
        raise ValueError(
            "--rx-crc-share is inert under --rx-busy-mode legacy; use firmware-split")
    return rx_busy_mode, share


def _rx_crc_uniform(tx_node, rx, packet_id, start, end, channel=0):
    """A deterministic per-frame CRC draw; consumes no shared RNG."""
    key = (
        f"rx-crc|{int(tx_node)}|{int(rx)}|{int(packet_id)}|"
        f"{float(start):.6f}|{float(end):.6f}|{int(channel)}"
    )
    digest = hashlib.sha256(key.encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


UNSEEN_TRAFFIC_FRAME_BYTES = 40


def validate_unseen_traffic(unseen_traffic_scale=0.0, unseen_traffic_targets=None):
    """Validate the unseen-traffic dial and its per-node target map (channel-time points)."""
    scale = float(unseen_traffic_scale)
    if not 0.0 <= scale <= 1.0:
        raise ValueError(f"unseen-traffic-scale must be in 0..1, not {unseen_traffic_scale!r}")
    targets = {}
    for key, value in (unseen_traffic_targets or {}).items():
        try:
            index = int(key)
        except (TypeError, ValueError):
            raise ValueError(f"unseen-traffic target node index is not an integer: {key!r}")
        val = float(value)
        if not math.isfinite(val) or not 0.0 <= val <= 100.0:
            raise ValueError(
                f"unseen-traffic target for node {index} must be in 0..100, not {value!r}"
            )
        targets[index] = val
    if scale > 0.0 and not targets:
        raise ValueError("unseen-traffic-scale > 0 needs a non-empty per-node target map")
    return scale, targets


def _unseen_uniform(node, frame_index):
    """A deterministic schedule draw for one receiver; consumes no shared RNG."""
    key = f"unseen-traffic|{int(node)}|{int(frame_index)}"
    digest = hashlib.sha256(key.encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


UNMEASURED_SHADOW_SD_DB = 18.728


def validate_unmeasured_links(
    unmeasured_links=False,
    unmeasured_density=1.0,
    unmeasured_fade_db=2.0,
    unmeasured_shadow_db=UNMEASURED_SHADOW_SD_DB,
):
    """Validate the load-only unmeasured-link dials."""
    enabled = bool(unmeasured_links)
    density = float(unmeasured_density)
    if not 0.0 <= density <= 1.0:
        raise ValueError(f"unmeasured-density must be in 0..1, not {unmeasured_density!r}")
    fade = float(unmeasured_fade_db)
    shadow = float(unmeasured_shadow_db)
    for name, value in (("unmeasured-fade-db", fade), ("unmeasured-shadow-db", shadow)):
        if not math.isfinite(value) or value < 0.0:
            raise ValueError(f"{name} must be a non-negative finite number, not {value!r}")
    if enabled and density <= 0.0:
        raise ValueError(
            "unmeasured-density must be greater than 0 when --unmeasured-links is on")
    if enabled and fade <= 0.0:
        raise ValueError(
            "unmeasured-fade-db must be greater than 0 when --unmeasured-links is on")
    return enabled, density, fade, shadow


def validate_path_loss_fit(fit):
    """Check that a topology carried the four parameters the unmeasured-link model needs."""
    if not isinstance(fit, dict):
        raise ValueError("unmeasured-links needs a topology with radio_model.path_loss")
    out = {}
    for key in ("n", "intercept"):
        if key not in fit:
            raise ValueError(f"radio_model.path_loss is missing {key}")
        try:
            value = float(fit[key])
        except (TypeError, ValueError):
            raise ValueError(f"radio_model.path_loss.{key} is not a number")
        if not math.isfinite(value):
            raise ValueError(f"radio_model.path_loss.{key} is not finite")
        out[key] = value
    if out["n"] <= 0.0:
        raise ValueError("radio_model.path_loss.n must be positive")
    for key in ("height_a", "height_b"):
        value = float(fit.get(key, 0.0) or 0.0)
        if not math.isfinite(value):
            raise ValueError(f"radio_model.path_loss.{key} is not finite")
        out[key] = value
    return out


def _unmeasured_unit(kind, tx_node, rx):
    """A deterministic per-pair draw; consumes no shared RNG."""
    digest = hashlib.sha256(f"unmeasured|{kind}|{int(tx_node)}|{int(rx)}".encode()).digest()
    u = int.from_bytes(digest[:8], "big") / 2**64
    return min(max(u, 2.0**-53), 1.0 - 2.0**-53)


def _phy():
    """lib.phy, imported lazily as everything else in this module does."""
    import lib.phy as phy

    return phy


def thermal_noise_floor(bw_hz, noise_figure_db=RECEIVER_NOISE_FIGURE_DB):
    """kTB + NF for one bandwidth. Doubling the bandwidth costs 3 dB."""
    return THERMAL_NOISE_DBM_PER_HZ + 10.0 * math.log10(bw_hz) + noise_figure_db


# The presets deployed meshes actually run. Nothing slower than LONG_MODERATE is, on a mesh of any
# size: a full LONG_SLOW payload is 14.3 s, and a few nodes exhaust the airtime budget on it.
DEPLOYED_PRESETS = (
    "SHORT_TURBO",
    "SHORT_FAST",
    "SHORT_SLOW",
    "MEDIUM_TURBO",
    "MEDIUM_FAST",
    "MEDIUM_SLOW",
    "LONG_TURBO",
    "LITE_FAST",
    "LITE_SLOW",
    "NARROW_FAST",
    "NARROW_SLOW",
    "LONG_FAST",
    "LONG_MODERATE",
)

# Above this node count, the slow presets stop being a choice anyone makes.
DEPLOYED_SIZE_LIMIT = 30


def preset_realism(preset, nodes):
    """Is this preset and node count a combination a real mesh would be in? None if it is.

    A line in the report, not a guard: a run may ask about anything, and the answer says so.
    """
    if preset in DEPLOYED_PRESETS:
        return None
    if nodes > DEPLOYED_SIZE_LIMIT:
        return (
            f"{preset} is slower than LONG_MODERATE and this mesh has {nodes} nodes. No mesh "
            f"above ~{DEPLOYED_SIZE_LIMIT} nodes runs a preset this slow; treat the result as a "
            f"question about the preset, not as evidence about a mesh of this size."
        )
    return f"{preset} is outside the range deployed meshes run (SHORT_FAST to LONG_MODERATE)."


# The LoRa demodulator's SNR limit by spreading factor: -7.5 dB at SF7 and 2.5 dB per step down.
DEMOD_SNR_LIMIT_DB = {
    5: -2.5,
    6: -5.0,
    7: -7.5,
    8: -10.0,
    9: -12.5,
    10: -15.0,
    11: -17.5,
    12: -20.0,
}

def snr_penalty_db(snr, avail, threshold, sd, offset=0.0, floor=0.02):
    """The quiet-channel SNR penalty that makes an inferred link succeed at `avail`.

    D = snr - threshold - sd * Phi^-1(avail), from P(snr - D + jitter > threshold) = avail.
    Clamped at 0 (never boost a link) and at the avail=floor value (the cap); the offset is the
    global knob that undoes the double counting. A measured (table) link never calls this.
    """
    if avail is None or avail >= 1.0:
        return 0.0
    p = min(max(float(avail), float(floor)), 0.999)
    d = float(snr) - float(threshold) - float(sd) * NormalDist().inv_cdf(p) + float(offset)
    return max(0.0, d)


def validate_availability(
    *,
    availability_k=None,
    availability_k_by_role=None,
    availability_first_hop_only=False,
    availability_after_first_hop=False,
    availability_k_first_hop=None,
    availability_k_after_first_hop=None,
    availability_h_first_hop=None,
    availability_j_after_first_hop=None,
    availability_model="exponent",
    snr_jitter=False,
    snr_jitter_default_sd=SNR_JITTER_DEFAULT_SD_DB,
    availability_uniform_sources=False,
    availability_scale=1.0,
    availability_constant=None,
    availability_class_scale=None,
):
    """The availability settings that would otherwise be ignored or draw nonsense.

    A per-hop exponent scopes the gate itself, so the single k, the role exponents and the
    two hop flags would silently do nothing beside it. The SNR-penalty model needs a spread
    to judge the link against, or its every offset is a hard threshold. The scale needs an
    exponent to multiply, and the constant is the null model: it replaces per-link structure
    and so cannot be combined with any of it.
    """
    per_hop = availability_k_first_hop is not None or availability_k_after_first_hop is not None
    if per_hop:
        conflicts = []
        if availability_k is not None:
            conflicts.append("--availability-k")
        if availability_k_by_role:
            conflicts.append("the per-role availability exponents")
        if availability_first_hop_only:
            conflicts.append("--availability-first-hop-only")
        if availability_after_first_hop:
            conflicts.append("--availability-after-first-hop")
        if conflicts:
            raise ValueError(
                "the per-hop availability exponents (--availability-k-first-hop, "
                "--availability-k-after-first-hop) take their own scope; drop "
                + ", ".join(conflicts)
            )
    named = {
        "--availability-k": availability_k,
        "--availability-k-first-hop": availability_k_first_hop,
        "--availability-k-after-first-hop": availability_k_after_first_hop,
        "--availability-h-first-hop": availability_h_first_hop,
        "--availability-j-after-first-hop": availability_j_after_first_hop,
    }
    for role, value in (availability_k_by_role or {}).items():
        named[f"the {role} role exponent"] = value
    for name, value in named.items():
        if value is not None and float(value) < 0.0:
            raise ValueError(f"availability exponents must be non-negative; {name} is {value}")
    class_scale = dict(availability_class_scale or {})
    scale = 1.0 if availability_scale is None else float(availability_scale)
    permit = {
        "--availability-uniform-sources": availability_uniform_sources,
        "--availability-scale": None if scale == 1.0 else scale,
        "--availability-constant": availability_constant,
        "the availability class scales": class_scale or None,
    }
    if availability_model == "snr-penalty":
        offenders = [name for name, value in permit.items() if value]
        if offenders:
            raise ValueError(
                "--availability-model snr-penalty judges links by a quiet-channel penalty; drop "
                + ", ".join(offenders)
            )
        if not snr_jitter:
            raise ValueError(
                "--availability-model snr-penalty needs --snr-jitter: without a spread every "
                "inferred link sits exactly on the decode threshold and no offset can judge it"
            )
        if float(snr_jitter_default_sd) <= 0.0:
            raise ValueError(
                "--availability-model snr-penalty needs a positive --snr-jitter-default-sd; "
                "0 gives every link without its own spread a hard threshold"
            )
    if availability_constant is not None:
        constant = float(availability_constant)
        if constant < 0.0 or constant > 1.0:
            raise ValueError(
                f"--availability-constant must be a probability between 0 and 1; it is {constant}")
        conflicts = []
        if availability_k is not None:
            conflicts.append("--availability-k")
        if any(value is not None for value in (availability_k_by_role or {}).values()):
            conflicts.append("the per-role availability exponents")
        for name, value in (
                ("--availability-k-first-hop", availability_k_first_hop),
                ("--availability-k-after-first-hop", availability_k_after_first_hop),
                ("--availability-h-first-hop", availability_h_first_hop),
                ("--availability-j-after-first-hop", availability_j_after_first_hop)):
            if value is not None:
                conflicts.append(name)
        if availability_uniform_sources:
            conflicts.append("--availability-uniform-sources")
        if scale != 1.0:
            conflicts.append("--availability-scale")
        if class_scale:
            conflicts.append("the availability class scales")
        if conflicts:
            raise ValueError(
                "--availability-constant is the null model: it replaces every per-link value and "
                "cannot be combined with " + ", ".join(conflicts)
            )
    else:
        for label, value in class_scale.items():
            if float(value) < 0.0:
                raise ValueError(
                    f"availability class scales must be non-negative; {label} is {value}")
        if scale < 0.0:
            raise ValueError(f"--availability-scale must be non-negative; it is {scale}")
        if scale != 1.0:
            exponents = [value for value in named.values() if value is not None]
            if not exponents:
                raise ValueError(
                    "--availability-scale needs an exponent to multiply: pass --availability-k, "
                    "a per-hop K, or H/J"
                )


def derived_sensitivity(bw_hz, sf):
    """Sensitivity as kTB + 6 dB NF + the demodulator limit for this spreading factor.

    Not a model of the vendored table but the table itself, to within 0.041 dB on every row.
    """
    return round(thermal_noise_floor(bw_hz) + DEMOD_SNR_LIMIT_DB[sf], 2)


def _preset(bw_hz, cr, sf):
    sens = derived_sensitivity(bw_hz, sf)
    return {"bw": bw_hz, "cr": cr, "sf": sf, "sensitivity": sens, "cad_threshold": sens - 3.0}


# The seven presets 2.8 added now ship in the vendored table, so nothing is overlaid here. The
# wideLora bandwidths are still absent: no region entry runs at 2.4 GHz.


# The single noise floor `lib/config.py` carried for every preset until it was made to derive one
# per bandwidth. Kept here as a named constant so `--noise-model fixed` still reproduces the runs
# that were measured against it, rather than silently following the new default.
VENDORED_FIXED_NOISE_DBM = -119.25


def make_config(
    preset="LONG_FAST",
    model="3gpp-suburban",
    phy_loss=True,
    tx_power=None,
    noise_model="thermal",
    shadowing=True,
    region="US",
    capture_collision=False,
):
    from lib.config import Config
    from lib.phy import path_loss_model_id

    conf = Config()
    # Off, the mesh keeps its long-standing capture rule. On, an overlap uses lib.phy's fuller
    # model: the preamble lock window and a tolerated payload tail, as well as capture.
    conf.CAPTURE_COLLISION_MODEL_ENABLED = bool(capture_collision)
    if region not in conf.regions:
        raise ValueError(f"unknown region {region!r}; known: {', '.join(sorted(conf.regions))}")
    conf.REGION = dict(conf.regions[region])
    conf.MODEM_PRESETS = dict(conf.MODEM_PRESETS)
    conf.MODEM_PRESETS.update(EXTRA_PRESETS)
    conf.MODEM_PRESET = preset
    # A name rather than the bare 5 this was pinned to. The choice sets the largest term in the link
    # budget, so a run that cannot name it cannot be compared with one that can.
    conf.MODEL = path_loss_model_id(model)
    conf.PHY_LOSS_MODEL_ENABLED = phy_loss
    # A per-preset thermal floor. The historical vendored constant was one figure for every preset,
    # which puts every usable link into the flat top of the PER curve - TRANSPORT.md.
    #
    # Both arms are set explicitly. `Config.NOISE_LEVEL` now *derives* the thermal floor when the
    # scenario has not pinned one, so leaving `fixed` to the default would have made it identical to
    # `thermal` and quietly turned a comparison arm into a duplicate - the same shape of defect as
    # TRAPS.md #14. `fixed` therefore names the constant it exists to reproduce.
    if noise_model == "thermal":
        conf.NOISE_LEVEL = thermal_noise_floor(conf.current_preset["bw"])
    elif noise_model == "fixed":
        conf.NOISE_LEVEL = VENDORED_FIXED_NOISE_DBM
    else:
        raise ValueError(f"unknown noise model {noise_model!r}")
    # Off, the link graph is decided by distance alone: no per-pair shadowing and no radio skew,
    # so a manufactured shape survives into the mesh the run actually has. A control, not a
    # deployment - real links are not that tidy.
    conf.MODEL_ASYMMETRIC_LINKS = bool(shadowing)
    if tx_power is not None:
        # The region's power limit is the ceiling an operator may use, not one they must. Turning it
        # down while leaving the geometry alone asks what the mesh costs when everyone is polite.
        conf.PTX = tx_power
    # FREQ is derived from the preset's bandwidth at construction, so changing the preset afterwards
    # leaves it stale.
    #
    # A preset this transport adds on top of the vendored table has no region profile to be legal
    # in, so fall back to the region's own default preset for slot selection when that happens.
    try:
        conf.FREQ = conf.frequency()
    except ValueError:
        conf.FREQ = conf.frequency(preset=conf.REGION["default_preset"])
    return conf


class _CalNode:
    """What `lib.link_model.calculate_link_budget` reads off a node, and nothing else.

    Built per direction, not per node: transmit and receive gain differ. TRANSPORT.md.
    """

    __slots__ = ("position", "antenna_gain", "antenna_height")

    def __init__(self, position, antenna_gain, antenna_height):
        self.position = position
        self.antenna_gain = antenna_gain
        self.antenna_height = antenna_height


class Mesh:
    """Event-driven flood over a fixed set of nodes, in milliseconds.

    The queue holds (time, sequence, callable), so ties break on insertion order.
    """

    def __init__(
        self,
        conf,
        nodes,
        rng,
        hop_limit=3,
        area=8000.0,
        extra_loss=0.0,
        burst_loss=0.0,
        burst_ms=60000.0,
        siting_gain=None,
        amplifier_gain=None,
        noise=None,
        ducting=None,
        profile="2.8",
        terrain=None,
        tm_rate_window_s=0.0,
        tm_rate_max_packets=0,
        firmware_position_floor=True,
        firmware_position_relay_dedup=True,
        firmware_position_relay_dedup_share=1.0,
        position_dedup_order="firmware",
        prune_overlap="firmware",
        retry_defer_queued="firmware",
        dupe_reack="firmware",
        firmware_relay_retx=False,
        firmware_reply_construction=False,
        firmware_nodeinfo_suppression=False,
        firmware_nodeinfo_direct=False,
        firmware_pki_failure=False,
        firmware_lengths=False,
        firmware_traceroute_response=False,
        observe_gate_retry=True,
        duty_cycle_percent=None,
        region_name="US",
        client_base_mode="develop",
        rebroadcast_timing="current",
        relay_order="snr",
        opaque_hop_cost="current",
        zero_hop_relay="current",
        fixed_links=None,
        link_reference_preset=None,
        link_availability=None,
        link_availability_source=None,
        sense=None,
        availability_k=None,
        availability_k_by_role=None,
        availability_model="exponent",
        availability_penalty_offset=0.0,
        availability_first_hop_only=False,
        availability_after_first_hop=False,
        availability_k_first_hop=None,
        availability_k_after_first_hop=None,
        availability_h_first_hop=None,
        availability_j_after_first_hop=None,
        background_busy_percent=0.0,
        background_collision=False,
        background_busy_by_node=None,
        node_noise_dbm=None,
        link_spread=None,
        ignore_relays=None,
        frame_trace=None,
        snr_jitter=False,
        snr_jitter_default_sd=SNR_JITTER_DEFAULT_SD_DB,
        jitter_seed=0,
        capture_lock="consistent",
        availability_uniform_sources=False,
        availability_scale=1.0,
        availability_constant=None,
        availability_class_scale=None,
        availability_key="fixed",
        availability_seed=None,
        rx_busy_mode="legacy",
        rx_crc_share=0.0,
        busy_union="exact",
        unseen_traffic_scale=0.0,
        unseen_traffic_targets=None,
        unmeasured_links=False,
        unmeasured_density=1.0,
        unmeasured_fade_db=2.0,
        unmeasured_shadow_db=UNMEASURED_SHADOW_SD_DB,
        unmeasured_path_loss_fit=None,
    ):
        self.conf = conf
        self.nodes = nodes
        self.rx_busy_mode, self.rx_crc_share = validate_rx_busy(
            rx_busy_mode, rx_crc_share
        )
        self.busy_union = validate_busy_union(busy_union)
        self.unseen_traffic_scale, self.unseen_traffic_targets = validate_unseen_traffic(
            unseen_traffic_scale, unseen_traffic_targets
        )
        for index in self.unseen_traffic_targets:
            if not 0 <= index < len(nodes):
                raise ValueError(
                    f"unseen-traffic target node index {index} outside 0..{len(nodes) - 1}"
                )
        self._unseen_rates = {}
        self.unseen_traffic_frame_ms = 0.0
        self._unseen_charged_ms = []
        self.unseen_traffic_horizon_ms = None
        (
            self.unmeasured_links,
            self.unmeasured_density,
            self.unmeasured_fade_db,
            self.unmeasured_shadow_db,
        ) = validate_unmeasured_links(
            unmeasured_links,
            unmeasured_density,
            unmeasured_fade_db,
            unmeasured_shadow_db,
        )
        self.unmeasured_path_loss_fit = (
            validate_path_loss_fit(unmeasured_path_loss_fit)
            if self.unmeasured_links
            else None
        )
        self.unmeasured_mode = "load-only" if self.unmeasured_links else None
        self.unmeasured_reach_mode = "unimplemented" if self.unmeasured_links else None
        self._unmeasured_by_tx = [[] for _ in range(len(nodes))]
        self._unmeasured_charged_ms = []
        # TrafficManagement dedups only on a well-known (public/default-PSK) channel. The v4
        # worlds run one MediumFast channel; the flag keeps the firmware rule testable.
        self.well_known_channel = True
        # Per origin, the current 19-bit cell token for the measured change-share model.
        self.position_cell = {}
        # The physical fingerprint each in-world origin had at its last report: a real move is a new cell.
        self.position_cell_physical = {}
        # "common" draws each origin's position changes from one stream keyed by origin and candidate
        # ordinal, so a suppressed or retried send cannot move the truth; "packet" draws from the id.
        self.position_truth = "packet"
        self.position_truth_ordinal = {}
        self.position_truth_cell = {}
        self.position_truth_physical = {}
        # Priming: until `end_priming`, every eligible relay records a shadow dedup history and each
        # sender records its stationary-floor state, but nothing is dropped or held back.
        self._priming_active = False
        self.on_position_truth = None
        self.on_position_received = None
        # Indices are converted to the bytes that travel in the header: firmware matches
        # IgnoreRelayNodes by the transmitted last byte, so two nodes sharing a byte collide.
        raw_ignore = list(ignore_relays or [])
        self.ignore_relays = [
            {
                nodes[j].relay_byte
                for j in (raw_ignore[i] if i < len(raw_ignore) else [])
                if 0 <= int(j) < len(nodes)
            }
            for i in range(len(nodes))
        ]
        # One ndjson line per transmission, only when the caller asks for it. The handle is owned
        # by the caller (Campaign), so a closed mesh does not close someone else's stream.
        self.frame_trace = frame_trace
        self.tx_bytes_by_node = [0] * len(nodes)
        self.sr_tx_bytes_by_node = [0] * len(nodes)
        # Output only, read by the report and never by a decision: each node's time on the air
        # (all traffic, and SF++ traffic alone), the sends its duty cycle refused, the intervals
        # it spent off the air, and the airtime by kind inside scenario phases.
        self.tx_airtime_ms_by_node = [0.0] * len(nodes)
        self.sr_tx_airtime_ms_by_node = [0.0] * len(nodes)
        self.duty_blocked_by_node = [0] * len(nodes)
        self.outage_log = [[] for _ in nodes]
        self.phase_edges_ms = []
        self.phase_airtime_ms = [{}]
        self.rng = rng
        self.hop_limit = hop_limit
        self.area = area
        # A grid, not a per-node height: the budget asks what is between two nodes, and an
        # elevation answers half of that. None is the flat world. TRANSPORT.md.
        self.terrain = terrain
        # Directed pair -> SNR in dB, when a topology file has already decided the link graph.
        self.fixed_links = fixed_links
        # v4 presence: a listed link decodes only when this draw passes, then the PER draw.
        validate_availability(
            availability_k=availability_k,
            availability_k_by_role=availability_k_by_role,
            availability_first_hop_only=availability_first_hop_only,
            availability_after_first_hop=availability_after_first_hop,
            availability_k_first_hop=availability_k_first_hop,
            availability_k_after_first_hop=availability_k_after_first_hop,
            availability_h_first_hop=availability_h_first_hop,
            availability_j_after_first_hop=availability_j_after_first_hop,
            availability_model=availability_model,
            snr_jitter=snr_jitter,
            snr_jitter_default_sd=snr_jitter_default_sd,
            availability_uniform_sources=availability_uniform_sources,
            availability_scale=availability_scale,
            availability_constant=availability_constant,
            availability_class_scale=availability_class_scale,
        )
        self.link_availability = dict(link_availability or {})
        # Where each pair's presence came from. Table-sourced presence already encodes the
        # capture's own per-opportunity rate, so H and J scale it, not k; unset H and J follow
        # that hop's K.
        self.link_availability_source = dict(link_availability_source or {})
        self.availability_k = availability_k
        self.availability_k_by_role = availability_k_by_role
        self.availability_model = str(availability_model or "exponent")
        self.availability_penalty_offset = float(availability_penalty_offset or 0.0)
        self.availability_first_hop_only = bool(availability_first_hop_only)
        self.availability_after_first_hop = bool(availability_after_first_hop)
        # Separate exponents for the origin's own transmission and for every later hop. When
        # either is set it names the scope itself; otherwise the single k and its flags apply.
        self.availability_k_first_hop = availability_k_first_hop
        self.availability_k_after_first_hop = availability_k_after_first_hop
        # Raw fitted availability for table/table-imputed links: H at the origin, J later.
        # Unset follows that hop's K, so the older specs keep their K 0 meaning.
        self.availability_h_first_hop = availability_h_first_hop
        self.availability_j_after_first_hop = availability_j_after_first_hop
        # Every source gated at that hop's K, H/J multiplying it, or the table-only exemption.
        self.availability_uniform_sources = bool(availability_uniform_sources)
        # A final multiplier on every gated link, and the null model that replaces the values.
        self.availability_scale = 1.0 if availability_scale is None else float(availability_scale)
        self.availability_constant = (
            None if availability_constant is None else float(availability_constant))
        # Per-source multipliers applied to the availability before the exponent.
        self.availability_class_scale = {
            str(label): float(value) for label, value in (availability_class_scale or {}).items()
        }
        self.availability_key = validate_availability_key(availability_key)
        self.availability_seed = availability_seed
        self.snr_penalty_links = set()
        self.background_busy_percent = float(background_busy_percent or 0.0)
        self.background_collision = bool(background_collision)
        self.background_busy_by_node = dict(background_busy_by_node or {})
        self.background_interferer_rssi = None
        self.b_neighbours = None
        self.b_tx_airtime_ms_by_node = None
        self.away_from_a = {}
        self.away_ms = []
        # A frames lost at a client while it was away on B. Counted only when client sessions ask.
        self.away_missed = None
        self.second_channel_preset = None
        self.pending_channel = None
        for node in self.nodes:
            node.background_busy_percent = float(
                self.background_busy_by_node.get(node.index, self.background_busy_percent))
        # Sense-only pairs (a, b, rssi_dbm): audible airtime, never a decode link.
        self.sense_pairs = list(sense or [])
        self.sense_only = set()
        self.sense_audience = {}
        # The topology's own preset: its link SNRs were observed at this bandwidth. None for
        # a synthetic world, which keeps the run preset's floor and the old behaviour.
        self.link_reference_preset = link_reference_preset
        # Per-packet SNR jitter: off by default, and each directed link draws from its own stream
        # so enabling it cannot move the run's shared RNG. `link_spread` is the sd from the link's
        # own observations; anything absent uses the stated default.
        self.link_spread = dict(link_spread or {})
        self.snr_jitter = bool(snr_jitter)
        self.snr_jitter_default_sd = float(snr_jitter_default_sd)
        self.jitter_seed = int(jitter_seed or 0)
        self.capture_lock = validate_capture_lock(capture_lock)
        self._jitter_rngs = {}
        self._lift_to_terrain()
        # The mesh-wide default. Individual nodes carry their own and may disagree with it; this
        # is what a node gets when nothing said otherwise, and what the report labels the run with.
        self.profile = profile if isinstance(profile, Profile) else Profile(profile)
        # TrafficManagementModule's per-sender rate limit, and the region duty cycle when a run
        # asks for it to be enforced rather than only reported.
        self.tm_rate_window_s = float(tm_rate_window_s or 0.0)
        self.tm_rate_max_packets = int(tm_rate_max_packets or 0)
        # The periodic send gates are on by default. The sender's stationary floor and the
        # relay-side position dedup both ship on in develop; each has its own control.
        self.firmware_position_floor = bool(firmware_position_floor)
        self.firmware_position_relay_dedup = bool(firmware_position_relay_dedup)
        # Share of relays running the 2.8.x dedup; the rest relay every position (pre-2.8).
        self.firmware_position_relay_dedup_share = min(
            1.0, max(0.0, float(firmware_position_relay_dedup_share))
        )
        self.position_dedup_order = validate_position_dedup_order(position_dedup_order)
        self.prune_overlap = validate_prune_overlap(prune_overlap)
        self.retry_defer_queued = validate_retry_defer_queued(retry_defer_queued)
        self.dupe_reack = validate_dupe_reack(dupe_reack)
        self._position_dedup_nodes = None
        self.firmware_relay_retx = bool(firmware_relay_retx)
        self.firmware_reply_construction = bool(firmware_reply_construction)
        self.firmware_nodeinfo_suppression = bool(firmware_nodeinfo_suppression)
        self.firmware_nodeinfo_direct = bool(firmware_nodeinfo_direct)
        self.firmware_pki_failure = bool(firmware_pki_failure)
        self.firmware_lengths = bool(firmware_lengths)
        self.origin_trace_lengths = False
        self.firmware_traceroute_response = bool(firmware_traceroute_response)
        # One pending gate retry per (node, kind): the firmware keeps one send per module.
        # The value is the first refusal time, so a delayed send can report how long it waited.
        self._gate_retry_pending = {}
        # The last successful periodic send per (node, kind) and whether it was a retry, so the
        # next ordinary send can be tallied when it lands inside one configured interval.
        self._last_periodic_send = {}
        # Counters only: True unless the equivalence test asks for the untallied path.
        self.observe_gate_retry = bool(observe_gate_retry)
        # Per-node reply/module state. Keyed by node index because the same Mesh serves every node.
        self.reply_timers = {}
        self.nodeinfo_seen = {}
        self.nodeinfo_cache = {}
        self.nodeinfo_reply_throttle = {}
        self.nodeinfo_direct_throttle = {}
        self.channel_generation = [0] * len(nodes)
        self.duty_cycle_percent = (
            None if duty_cycle_percent is None else float(duty_cycle_percent)
        )
        self.region_name = region_name
        # Role and rebroadcast arms; each defaults to current develop, with an older sim path or an
        # in-flight PR selectable so one run can compare them.
        self.client_base_mode = client_base_mode
        self.rebroadcast_timing = rebroadcast_timing
        self.relay_order = relay_order
        self.opaque_hop_cost = opaque_hop_cost
        self.zero_hop_relay = zero_hop_relay
        for node in nodes:
            if node.profile is None:
                node.profile = self.profile
        # A hook the traffic-management arm sets: fn(packet) -> bool, forcing one relay at
        # hop_limit 0 (TrafficManagementModule::shouldExhaustHops).
        self.should_exhaust_hops = None
        # Node indices outside the world's base in-world bit set; empty on generated worlds.
        self.no_bit_nodes = frozenset()
        # Hidden-population overlay nodes, appended after the base in-world nodes.
        self.hidden_nodes = frozenset()
        self.hidden_node_start = None
        # Called for a packet this node composed, before it reaches the air. The campaign uses it
        # to archive a server's own text, which no receive path can deliver to its originator.
        self.on_originate = None
        self.transactions = None
        # Called when a store-and-forward packet is lost on the air: fn(src, rx, kind). The Wsf
        # arm uses it to charge the loss to the archive that sent the packet.
        self.on_sr_loss = None
        # A flat loss floor on every reception, standing in for what the physics does not carry.
        # The knob the capacity-against-loss sweep turns. TRANSPORT.md.
        self.extra_loss = extra_loss
        # The two per-link policies' one knob each. Defaults chosen so a single arm is a result on
        # its own: 10 dB is roughly the band the PER curve flattens over, and 6 dB of headroom is
        # what a link needs to survive ordinary fading after the policy has spent the rest.
        self.coding_rate_var_margin_db = 10.0
        self.tx_power_var_headroom_db = 6.0
        self.tx_power_var_broadcast = False
        # Bursty deafness: a blocked antenna, a neighbour keying up, a radio busy elsewhere. A
        # different problem for a sketch than flat loss - TRANSPORT.md.
        self.burst_loss = burst_loss
        self.burst_ms = burst_ms
        # Per-node gain in dB from build()'s siting mix, moving both directions together where
        # amplification does not. Must arrive with the constructor: links are computed once.
        self.siting_gain = (
            list(siting_gain) if siting_gain is not None else [0.0] * len(nodes)
        )
        amp = list(amplifier_gain) if amplifier_gain is not None else None
        self.tx_gain = [
            self.siting_gain[i] + (amp[i][0] if amp else 0.0) for i in range(len(nodes))
        ]
        self.rx_gain = [
            self.siting_gain[i] + (amp[i][1] if amp else 0.0) for i in range(len(nodes))
        ]
        # Per-receiver noise floors. None is the run's single configured floor; when present, each
        # link is expressed in the reference floor's frame so the rest of the transport can keep
        # comparing one RSSI matrix against one sensitivity.
        self.node_noise_dbm = (
            list(node_noise_dbm) if node_noise_dbm is not None else None
        )
        # A per-node receiver noise-floor offset for the physical-noise dial; None is the base.
        self.receiver_noise_extra = None
        self._set_airtime_window()
        for node in nodes:
            node.busy_union = self.busy_union == "exact"
            node.busy_history_ms = self.max_airtime_ms
        # A moving noise floor, or None for the static one. See NoiseField.
        self.noise = noise
        self._static_noise_cache = {}
        self._dcr_airtime = {}
        # Tropospheric ducting, or None. See Ducting.
        self.ducting = ducting
        # Drawn on the first _build_links and kept, so a rebuild is deterministic. See _build_links.
        self._skew = None
        self._shadow = None
        self._deaf_until = [0.0] * len(nodes)
        self._deaf_checked = [0.0] * len(nodes)
        self.now = 0.0
        self._queue = []
        self._seq = 0
        self.events_processed = 0
        self._next_packet_id = 1
        self.transmissions = []  # chronological; pruned as the window moves
        self.stats = {
            "transmissions": 0,
            "airtime_ms": 0.0,
            "deferrals": 0,
            "queue_drops": 0,
            "rebroadcasts": 0,
            "rebroadcasts_queued": 0,
            "rebroadcasts_cancelled": 0,
            "cancelled_by_weaker_relay": 0,
            "cancelled_reach_lost": 0,
            "receptions": 0,
            "lost_to_collision": 0,
            "lost_to_background": 0,
            # Both sides of one draw: lost where a static floor would have delivered, and
            # delivered where it would have dropped. Neither costs an extra random number.
            "lost_to_noise_excursion": 0,
            "saved_by_quiet_band": 0,
            # The other way a band takes a packet: not a failed draw but a threshold the link no
            # longer clears. A static neighbour whose RSSI is under the floor it faces this frame is
            # not offered the packet at all, and without this counter that loss is invisible - the
            # reception simply never happens and nothing says why.
            "lost_to_noise_floor": 0,
            # Periodic interference caught the frame in flight: a hard loss, not a probability.
            "wiped_by_periodic": 0,
            # Receptions that happened only because a duct was open - the pair is not a link at rest.
            # The other side of the same coin is in lost_to_collision, which ducting also raises.
            "ducted_receptions": 0,
            "ducted_transmissions": 0,
            "lost_to_half_duplex": 0,
            "lost_to_phy": 0,
            "lost_to_availability": 0,
            "bytes_on_air": 0,
            # 2.8 paths, so a run can show whether any of them fired at all.
            "hop_upgrades": 0,
            "late_window_clamps": 0,
            "cancel_refused_by_role": 0,
            # Refusals split by receiver role and reason, so a run can be checked against
            # FloodingRouter::roleAllowsCancelingDupe: ROUTER/ROUTER_LATE never cancel, and a
            # CLIENT_BASE refuses only favourite traffic in the current (develop) firmware.
            "cancel_refused_ROUTER": 0,
            "cancel_refused_ROUTER_LATE": 0,
            "cancel_refused_CLIENT_BASE": 0,
            "cancel_refused_client_base_favourite": 0,
            "cancel_refused_client_base_pr12545": 0,
            "client_base_dupes_direct": 0,
            "client_base_fillins": 0,
            "favourite_late_clamps": 0,
            "hop_limit_preserved": 0,
            "next_hop_unicast": 0,
            "next_hop_learned": 0,
            "next_hop_ambiguous": 0,
            # No candidate at all, as against two of them: a byte this node has not learned.
            "next_hop_unresolved": 0,
            "next_hop_fallbacks": 0,
            "route_expired_ttl": 0,
            "route_expired_failures": 0,
            "routes_lost_to_eviction": 0,
            "nodedb_evictions": 0,
            # Demoted to the warm tier rather than forgotten, and re-admitted from it.
            "warm_demotions": 0,
            "warm_promotions": 0,
            "warm_evictions": 0,
            # A PKI DM that could not be encrypted because no tier held the peer's key.
            "dm_blocked_no_key": 0,
            # Signing, and the three ways a receive policy refuses a packet.
            "packets_signed": 0,
            "packets_too_large_to_sign": 0,
            "packets_refused_too_large_strict": 0,
            "dropped_unsigned_strict": 0,
            "dropped_unverifiable": 0,
            "dropped_downgrade": 0,
            "signature_bootstraps": 0,
            # A duplicate heard and tolerated rather than cancelled on, and the times the mesh was
            # too busy for that to be allowed.
            "extra_repeats_tolerated": 0,
            "extra_repeats_suppressed": 0,
            # M4 flooding a retry early, and retransmission chains that never got an ACK.
            "early_floods": 0,
            # Routing ACKs generated at a destination, and deliveries they confirmed.
            "acks_sent": 0,
            "acks_delivered": 0,
            # Traceroute: what was asked, what came back, what it taught, and what the
            # corroboration guard refused to learn from.
            "traceroutes_sent": 0,
            "traceroute_replies": 0,
            "traceroute_routes_learned": 0,
            "traceroute_uncorroborated": 0,
            # The overflow cache: hints written, and routes served from it that the hot store
            # could not have answered.
            "route_cache_writes": 0,
            "route_cache_hits": 0,
            # The hop-scaling estimator: packets it admitted, hourly rolls, and nodes it had to
            # drop because it was full at the coarsest sampling it has.
            "hop_samples": 0,
            "hop_rolls": 0,
            "hop_dropped_full": 0,
            "hop_congestion_ticks": 0,
            "hop_congested_rolls": 0,
            "hop_unthrottled_rolls": 0,
            # The recommendation actually taking effect, and the zero-hop list doing the same.
            "hop_limit_lowered": 0,
            "hop_limit_zeroed": 0,
            "cr_var_faster": 0,
            "cr_var_slower": 0,
            "cr_var_preset": 0,
            "cr_var_no_basis": 0,
            "dcr_changed": 0,
            "tx_power_var_reduced": 0,
            "tx_power_var_db_saved": 0.0,
            "tx_power_var_no_basis": 0,
            "tx_power_var_broadcast_kept": 0,
            "reliable_retx": 0,
            "reliable_failures": 0,
            "opaque_relays": 0,
            "hops_exhausted": 0,
            "rebroadcast_suppressed_by_mode": 0,
            "dropped_nonstandard_portnum": 0,
            "dropped_ignored_relay": 0,
            "tm_rate_limit_drops": 0,
            "channel_util_blocked_sends": 0,
            "firmware_gate_blocked_sends": 0,
            "firmware_gate_refused_occurrences": 0,
            "firmware_gate_coalesced_sends": 0,
            "delayed_sends": 0,
            "retry_attempts": 0,
            "delayed_then_close_sends": 0,
            "delayed_then_close_bytes": 0,
            "delayed_then_close_airtime_ms": 0.0,
            "max_retry_wait_s": 0.0,
            "nodeinfo_direct_replies": 0,
            "nodeinfo_triggers": 0,
            "pki_unknown_pubkey_naks": 0,
            "pki_nodeinfo_replies": 0,
            "reply_throttled": 0,
            "position_dedup_drops": 0,
            "position_floor_suppressed": 0,
            "relay_retransmissions": 0,
            "duty_blocked_sends": 0,
            "nodes_taken_down": 0,
            "nodes_brought_up": 0,
            "links_severed": 0,
            "sends_while_offline": 0,
            "dropped_to_backoff_cap": 0,
            # A role the node's own firmware series does not have, so it runs as CLIENT instead.
            "role_unavailable_in_version": 0,
        }
        self.airtime_by_kind = {}
        self.length_sources = None
        self.length_airtime = {}
        self.current_length_source = None
        self.collisions_by_kind = {}
        self.capture_wins_by_kind = {}
        # Packets and bytes on the air per kind, beside the airtime. Three different questions:
        # airtime is what the channel was occupied for, bytes are what was carried, and packets are
        # how many times the mesh had to contend for it at all.
        self.packets_by_kind = {}
        self.bytes_by_kind = {}
        # Per-hour airtime and bytes, all traffic and SF++ alone, for the busiest-hour share.
        # Output only; independent of --reception-bin-s.
        self.hourly_load = {}
        # Filled by build() when per-node hop limits are in play; None means everyone uses the same.
        self.node_hop_limit = None
        self.on_receive = (
            None  # callback(node, packet, rssi, snr) for the campaign's app layer
        )
        # callback(node, packet, snr) for the hearing record; called before the traffic
        # management drops consume a packet, so a deduped relay still records its reception.
        self.on_heard = None
        # SF++ relay dedupe: a relay drops an item frame it already relayed inside the window.
        self.sfpp_relay_dedupe = False
        self.sfpp_relay_dedupe_window_ms = 10_000.0
        self.sfpp_relay_dedupe_max = 8
        self.sfpp_relayed = {}
        self.on_sfpp_relay_dedupe = None
        # Output-only hooks: `on_transmit(transmission)` at every start of a send, and the
        # transmission being delivered while reception callbacks run. Nothing decides from them.
        self.on_transmit = None
        self.current_tx = None
        self.next_tx_uid = 0
        # Per-node samples of every adaptive quantity, filled by start_adaptive_trace().
        self.adaptive_trace = []
        self._build_links()
        self._init_unseen_traffic()
        self._init_unmeasured_links()

    # ---- link layer -------------------------------------------------------------------

    def _init_unseen_traffic(self):
        """Schedule load-only external busy frames at receivers with an unseen target."""
        if self.unseen_traffic_scale <= 0.0:
            return
        if not any(value > 0.0 for value in self.unseen_traffic_targets.values()):
            return
        for node in self.nodes:
            node.util_cat["rx_unseen"] = [0.0] * len(node.util_ring)
        self.stats["unseen_traffic_frames"] = 0
        self.stats["unseen_traffic_charged_ms"] = 0.0
        self._unseen_charged_ms = [0.0] * len(self.nodes)
        self.unseen_traffic_frame_ms = float(self.airtime_ms(UNSEEN_TRAFFIC_FRAME_BYTES))
        for index, target in sorted(self.unseen_traffic_targets.items()):
            rate = self.unseen_traffic_scale * target / 100.0
            if rate <= 0.0:
                continue
            self._unseen_rates[index] = rate
            self._unseen_schedule(index, 0, 0.0, rate)

    def _unseen_schedule(self, node, frame_index, last_end, rate):
        """Schedule the next external frame so counted busy time tracks rate x time."""
        frame_ms = self.unseen_traffic_frame_ms
        charged = self._unseen_charged_ms[node]
        base_end = (charged + frame_ms) / rate
        jitter = (_unseen_uniform(node, frame_index) - 0.5) * 0.5 * frame_ms
        end = max(last_end + frame_ms, base_end + jitter)
        start = end - frame_ms
        if (
            self.unseen_traffic_horizon_ms is not None
            and end > self.unseen_traffic_horizon_ms
        ):
            return
        self.at(
            end,
            lambda n=node, f=frame_index, s=start, e=end, r=rate: self._unseen_frame(
                n, f, s, e, r
            ),
        )

    def _unseen_frame(self, node, frame_index, start, end, rate):
        """Charge one external frame as load only; it never enters the receive path."""
        if (
            self.unseen_traffic_horizon_ms is not None
            and end > self.unseen_traffic_horizon_ms
        ):
            return
        charged = self.nodes[node].sense_busy(start, end, kind="rx_unseen")
        self._unseen_charged_ms[node] += charged
        self.stats["unseen_traffic_frames"] += 1
        self.stats["unseen_traffic_charged_ms"] += charged
        self._unseen_schedule(node, frame_index + 1, end, rate)

    def _init_unmeasured_links(self):
        """Build the deterministic load-only sub-noise pair population from the path-loss fit."""
        self._unmeasured_by_tx = [[] for _ in range(len(self.nodes))]
        self._unmeasured_charged_ms = [0.0] * len(self.nodes)
        if not self.unmeasured_links:
            return
        self.stats["unmeasured_link_frames"] = 0
        self.stats["unmeasured_link_charged_ms"] = 0.0
        density = self.unmeasured_density
        fade_db = self.unmeasured_fade_db
        if density <= 0.0 or fade_db <= 0.0:
            return
        conf = self.conf
        reference_floor = float(conf.NOISE_LEVEL)
        if self.link_reference_preset:
            reference = conf.MODEM_PRESETS.get(self.link_reference_preset)
            if reference:
                reference_floor -= (
                    thermal_noise_floor(conf.current_preset["bw"])
                    - thermal_noise_floor(reference["bw"])
                )
        threshold_snr = _phy().effective_sensitivity(conf) - reference_floor
        fit = self.unmeasured_path_loss_fit
        exponent = fit["n"]
        intercept = fit["intercept"]
        height_a = fit["height_a"]
        height_b = fit["height_b"]
        shadow_db = self.unmeasured_shadow_db
        normal = NormalDist()
        fixed = set(self.fixed_links or ())
        sense = set(self.sense_only)
        default_height = getattr(conf, "HM", 1.5)
        for tx_node in range(len(self.nodes)):
            a_node = self.nodes[tx_node]
            ax = float(a_node.x)
            ay = float(a_node.y)
            ha = max(
                0.1,
                a_node.antenna_height_m
                if a_node.antenna_height_m is not None
                else default_height,
            )
            for rx in range(len(self.nodes)):
                if tx_node == rx or (tx_node, rx) in fixed or (tx_node, rx) in sense:
                    continue
                if density < 1.0 and _unmeasured_unit("pair", tx_node, rx) >= density:
                    continue
                b_node = self.nodes[rx]
                hb = max(
                    0.1,
                    b_node.antenna_height_m
                    if b_node.antenna_height_m is not None
                    else default_height,
                )
                d_km = max(
                    0.05,
                    math.hypot(ax - float(b_node.x), ay - float(b_node.y)) / 1000.0,
                )
                mu = (
                    intercept
                    - 10.0 * exponent * math.log10(d_km)
                    + height_a * math.log10(ha / 1.5)
                    + height_b * math.log10(hb / 1.5)
                )
                if shadow_db > 0.0:
                    mu += shadow_db * normal.inv_cdf(_unmeasured_unit("shadow", tx_node, rx))
                if mu >= threshold_snr:
                    continue
                margin = threshold_snr - mu
                p_cross = 0.5 * math.erfc(margin / (fade_db * math.sqrt(2.0)))
                if p_cross <= 1e-12:
                    continue
                seed = int.from_bytes(
                    hashlib.sha256(
                        f"unmeasured-fade|{tx_node}|{rx}".encode()
                    ).digest()[:8],
                    "big",
                )
                rng = random.Random(seed)
                self._unmeasured_by_tx[tx_node].append((rx, rng.random, p_cross))

    def _lift_to_terrain(self):
        """Put every node on the ground, and its antenna above that ground.

        A no-op without terrain, and two separate numbers with it - TRANSPORT.md.
        """
        if self.terrain is None:
            return
        from . import terrain as terrain_mod

        default_height = getattr(self.conf, "HM", 1.0)
        for node in self.nodes:
            node.ground_m = terrain_mod.ground_elevation(self.terrain, node.x, node.y)
            if node.antenna_height_m is None:
                node.antenna_height_m = default_height

    def _success_threshold_rssi(self, length=40):
        """The RSSI where the quiet PER curve is 0.5, for the run preset and a reference packet."""
        cr = self.conf.current_preset["cr"]
        sf = self.conf.current_preset["sf"]
        lo = float(self.conf.NOISE_LEVEL) - 40.0
        hi = float(self.conf.NOISE_LEVEL) + 40.0
        for _ in range(60):
            mid = (lo + hi) / 2.0
            if self._length_loss_success(mid, length, cr, sf=sf) < 0.5:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2.0

    def _build_links(self):
        """RSSI for every ordered pair, once. 60 nodes is 3540 path-loss calls; it is not the cost."""
        import lib.phy as phy
        from lib.clutter import clutter_obstruction_loss
        from lib.link_model import calculate_link_budget
        from lib.terrain import terrain_obstruction_loss

        from . import terrain as terrain_mod

        conf = self.conf
        n = len(self.nodes)
        self.rssi = [[-999.0] * n for _ in range(n)]
        self.neighbours = [[] for _ in range(n)]
        # Observers that receive a NODENUM_BROADCAST_NO_LORA packet over the uplink. The
        # firmware does not put it on LoRa; one gateway sees it, so this set names the observers.
        self.nolora_observers = set()
        sensitivity = _phy().effective_sensitivity(conf)
        if self.fixed_links is not None:
            self.loss_terms = {
                "terrain_db": 0.0,
                "clutter_db": 0.0,
                "pairs": 0,
                "beyond_calibration": 0,
            }
            reference_floor = conf.NOISE_LEVEL
            if self.link_reference_preset:
                reference = conf.MODEM_PRESETS.get(self.link_reference_preset)
                if reference:
                    # The observed SNR is at the reference preset and its noise floor. Build the
                    # RSSI at the run's floor minus the bandwidth ratio, so the receiver SNR is
                    # snr_obs - 10*log10(BW_run/BW_ref) whatever floor the run uses; run == ref
                    # is the untouched floor.
                    shift = thermal_noise_floor(conf.current_preset["bw"]) - thermal_noise_floor(reference["bw"])
                    reference_floor = conf.NOISE_LEVEL - shift
            for (i, j), snr in self.fixed_links.items():
                self.rssi[i][j] = float(snr) + reference_floor
            if self.availability_model == "snr-penalty" and self.link_availability:
                threshold = self._success_threshold_rssi() - reference_floor
                for (i, j), avail in self.link_availability.items():
                    source = self.link_availability_source.get((i, j))
                    if source in ("table", "table-imputed"):
                        continue
                    snr = self.fixed_links.get((i, j))
                    if snr is None:
                        continue
                    sd = (
                        self.link_spread.get((i, j), self.snr_jitter_default_sd)
                        if self.snr_jitter else 0.0
                    )
                    penalty = snr_penalty_db(
                        snr, avail, threshold, sd, self.availability_penalty_offset
                    )
                    if penalty > 0.0:
                        self.rssi[i][j] -= penalty
                        self.snr_penalty_links.add((i, j))
            self._finish_link_graph(sensitivity)
            self._install_sense()
            return

        # Drawn ONCE for the life of the mesh, so a rebuild moves nothing it was not asked to
        # move and advances no shared stream. TRANSPORT.md.
        #
        # Two terms, because they are two different physical things. `_shadow` is shadowing on the
        # path: reciprocal, because the channel between two antennas is the same channel either
        # way, so it is drawn per unordered pair and added to both directions. `_skew` is radio
        # asymmetry - transmit power tolerance, antenna variation, receiver noise figure - which is
        # antisymmetric, one radio's advantage being the other's disadvantage.
        if self._skew is None:
            self._skew = [[0.0] * n for _ in range(n)]
            self._shadow = [[0.0] * n for _ in range(n)]
            if conf.MODEL_ASYMMETRIC_LINKS:
                for i in range(n):
                    for j in range(i + 1, n):
                        self._skew[i][j] = self.rng.gauss(
                            0.0, conf.MODEL_RADIO_ASYMMETRY_STDDEV
                        )
                        shadow = self.rng.gauss(
                            conf.MODEL_SHADOWING_MEAN, conf.MODEL_SHADOWING_STDDEV
                        )
                        self._shadow[i][j] = shadow
                        self._shadow[j][i] = shadow

        # Between antennas, not between map pins: identical to the flat model without terrain,
        # and with it a ridge makes two nodes further apart than the map says. TRANSPORT.md.
        points = [
            terrain_mod.Point(node.x, node.y, node.altitude) for node in self.nodes
        ]
        heights = [
            node.antenna_height_m if node.antenna_height_m is not None else conf.HM
            for node in self.nodes
        ]
        # Only where the scenario carried a fit, and only inside the distances it was trained on:
        # past its envelope the raw budget answers instead. TRANSPORT.md, TRAPS 4.
        calibrated = bool(getattr(conf, "LINK_CALIBRATION_MODEL_ENABLED", False))
        calibration_max = getattr(conf, "LINK_CALIBRATION_MAX_M", None)
        # Three loss terms kept apart so a result can price them apart. All return 0.0 with their
        # grid disabled, which is what keeps a no-terrain run bit-identical. TRANSPORT.md.
        self.loss_terms = {
            "terrain_db": 0.0,
            "clutter_db": 0.0,
            "pairs": 0,
            # Pairs the fit was asked about and refused, so a run can say how much of
            # its geometry the calibration actually covered.
            "beyond_calibration": 0,
        }

        reference_noise = conf.NOISE_LEVEL
        receiver_noise = self.node_noise_dbm
        for i in range(n):
            for j in range(i + 1, n):
                d = max(1.0, points[i].euclidean_distance(points[j]))
                # None defers to conf.HM inside the model, which is what an untouched flat run used.
                loss = phy.estimate_path_loss(
                    conf,
                    d,
                    conf.FREQ,
                    self.nodes[i].antenna_height_m,
                    self.nodes[j].antenna_height_m,
                )
                # Obstruction is a property of the path, so it is computed once for the unordered
                # pair and applied to both directions - unlike the gains and the skew below.
                terrain_db = terrain_obstruction_loss(conf, points[i], points[j], conf.FREQ)
                clutter_db = clutter_obstruction_loss(conf, points[i], points[j])
                self.loss_terms["terrain_db"] += terrain_db
                self.loss_terms["clutter_db"] += clutter_db
                self.loss_terms["pairs"] += 1
                base = conf.PTX + 2 * conf.GL - loss - terrain_db - clutter_db
                # i transmitting and j receiving, so i's transmit gain and j's receive gain. The
                # per-pair skew on top is the link's own asymmetry, drawn once above and reused.
                skew = self._skew[i][j]
                # Shadowing lowers the received level, so it subtracts from the budget.
                shadow = self._shadow[i][j]
                in_envelope = calibration_max is None or d <= calibration_max
                if calibrated and not in_envelope:
                    self.loss_terms["beyond_calibration"] += 1
                if calibrated and in_envelope:
                    # A fitted scenario measured what its links do, and the vendored function is
                    # called rather than reimplemented, so the number is the fitted one.
                    self.rssi[i][j] = (
                        calculate_link_budget(
                            conf,
                            _CalNode(points[i], conf.GL + self.tx_gain[i], heights[i]),
                            _CalNode(points[j], conf.GL + self.rx_gain[j], heights[j]),
                        ).rssi_dbm
                        + skew
                        - shadow
                    )
                    self.rssi[j][i] = (
                        calculate_link_budget(
                            conf,
                            _CalNode(points[j], conf.GL + self.tx_gain[j], heights[j]),
                            _CalNode(points[i], conf.GL + self.rx_gain[i], heights[i]),
                        ).rssi_dbm
                        - skew
                        - shadow
                    )
                else:
                    self.rssi[i][j] = base + self.tx_gain[i] + self.rx_gain[j] + skew - shadow
                    self.rssi[j][i] = base + self.tx_gain[j] + self.rx_gain[i] - skew - shadow
                if receiver_noise is not None:
                    # Put each receiver's floor on the run's reference scale. Everything
                    # downstream still subtracts `conf.NOISE_LEVEL`, so the SNR is the one that
                    # receiver actually saw without threading a second floor through the MAC.
                    self.rssi[i][j] += reference_noise - receiver_noise[j]
                    self.rssi[j][i] += reference_noise - receiver_noise[i]

        self._finish_link_graph(sensitivity)

    def _install_sense(self):
        """Fill rssi for sense-only pairs without adding them to the decode neighbours."""
        for a, b, rssi in self.sense_pairs:
            if (a, b) in self.fixed_links:
                continue
            self.rssi[a][b] = float(rssi)
            self.sense_only.add((a, b))
            self.sense_audience.setdefault(a, []).append(b)

    def _finish_link_graph(self, sensitivity):
        """Turn the directed RSSI matrix into neighbour and duct-reach lists."""
        n = len(self.nodes)
        # The widest lift any configured duct can produce, so a delivery filters a candidate set
        # rather than scanning every receiver per transmission.
        headroom = self.ducting.gain_db if self.ducting else 0.0
        self.duct_reach = [[] for _ in range(n)]
        for i in range(n):
            for j in range(n):
                if i == j:
                    continue
                if self.rssi[i][j] >= sensitivity:
                    self.neighbours[i].append(j)
                elif headroom and self.rssi[i][j] >= sensitivity - headroom:
                    self.duct_reach[i].append(j)

    def link_jitter(self, i, j):
        """One per-packet SNR offset in dB for the directed link i->j, or 0 when jitter is off.

        Each link owns a stream seeded from the run and the two node indices, so two runs of the
        same seed see the same sequence and no draw is taken from the mesh's shared RNG.
        """
        if not self.snr_jitter:
            return 0.0
        sd = float(self.link_spread.get((i, j), self.snr_jitter_default_sd) or 0.0)
        if sd <= 0.0:
            return 0.0
        key = (i, j)
        rng = self._jitter_rngs.get(key)
        if rng is None:
            seed = (
                (self.jitter_seed & 0xFFFFFFFFFFFFFFFF) * 0x9E3779B1
                ^ (int(i) * 0x85EBCA6B)
                ^ (int(j) * 0xC2B2AE35)
                ^ JITTER_SALT
            )
            rng = random.Random(seed & 0xFFFFFFFFFFFFFFFF)
            self._jitter_rngs[key] = rng
        return rng.gauss(0.0, sd)

    def delivery_probability(self, i, j, length=60, coding_rate=None):
        """P(the payload decodes) on the directed link i->j, at a reference length.

        Zero below sensitivity, where a pair is never offered a packet; the PER curve above it.
        """
        sensitivity = _phy().effective_sensitivity(self.conf)
        if self.rssi[i][j] < sensitivity:
            return 0.0
        if not self.conf.PHY_LOSS_MODEL_ENABLED:
            return 1.0
        import lib.radio_loss as radio_loss

        return radio_loss.payload_success_probability(
            self.conf,
            self.rssi[i][j],
            coding_rate or self.conf.current_preset["cr"],
            length,
        )

    def link_quality(self, length=60):
        """Every directed link graded twice: by dB margin, and by what it actually delivers.

        Read the per-thousand-pairs share, not the share of live links - TRANSPORT.md.
        """
        conf = self.conf
        sensitivity = _phy().effective_sensitivity(conf)
        bands = {"comfortable": 0, "adequate": 0, "fragile": 0}
        per_node_fragile = [0] * len(self.nodes)
        one_way = 0
        near_miss = 0
        sub_sensitivity = 0
        probs = []
        for i in range(len(self.nodes)):
            for j in range(len(self.nodes)):
                if i == j:
                    continue
                margin = self.rssi[i][j] - sensitivity
                if margin < 0:
                    sub_sensitivity += 1
                    if margin >= -6.0:
                        near_miss += 1
                    continue
                probs.append(self.delivery_probability(i, j, length))
                if margin >= 10.0:
                    bands["comfortable"] += 1
                elif margin >= 5.0:
                    bands["adequate"] += 1
                else:
                    bands["fragile"] += 1
                    per_node_fragile[i] += 1
                if self.rssi[j][i] < sensitivity:
                    one_way += 1
        total = max(1, sum(bands.values()))
        return {
            "directed_links": sum(bands.values()),
            "comfortable": bands["comfortable"],
            "adequate": bands["adequate"],
            # Under 5 dB of margin: a little fading and the link is gone.
            "fragile": bands["fragile"],
            "fragile_share": round(bands["fragile"] / total, 4),
            # Heard one way only. Zero unless transmit and receive gain differ, so this is the
            # amplifier signature: a node relaying into places whose replies cannot reach it.
            "one_way_links": one_way,
            "one_way_share": round(one_way / total, 4),
            # Within 6 dB below sensitivity: a link a real radio would sometimes make and this one
            # never does. The size of what the sensitivity cliff is hiding.
            "near_miss": near_miss,
            "nodes_mostly_fragile": sum(
                1
                for i, n in enumerate(per_node_fragile)
                if self.neighbours[i] and n >= 0.5 * len(self.neighbours[i])
            ),
            # Pairs the sensitivity threshold excluded outright, of which `near_miss` is the closest
            # band. The stretch sweep's other half: links do not degrade here so much as vanish.
            "sub_sensitivity": sub_sensitivity,
            "delivery": self._delivery_census(probs, length),
        }

    def _delivery_census(self, probs, length):
        """What the links actually deliver, at one reference length.

        `marginal` - a link that works sometimes - is the band a fixed noise floor left empty.
        """
        n = len(self.nodes)
        pairs = max(1, n * (n - 1))
        live = len(probs)
        if not live:
            return {"reference_length_bytes": length, "links": 0, "ordered_pairs": pairs}
        v = sorted(probs)
        below50 = sum(1 for p in v if p < 0.5)
        below90 = sum(1 for p in v if p < 0.9)
        marginal = sum(1 for p in v if 0.05 <= p <= 0.95)
        per_k = lambda c: round(1000.0 * c / pairs, 3)  # noqa: E731
        return {
            "reference_length_bytes": length,
            "links": live,
            "ordered_pairs": pairs,
            # A link that works sometimes - 5% to 95% of what it is offered.
            "marginal": marginal,
            "marginal_share_of_links": round(marginal / live, 4),
            "marginal_per_1000_pairs": per_k(marginal),
            # The figure to quote: links liable to 50% loss or worse.
            "below_50": below50,
            "below_50_share_of_links": round(below50 / live, 4),
            "below_50_per_1000_pairs": per_k(below50),
            "below_90": below90,
            "below_90_share_of_links": round(below90 / live, 4),
            "below_90_per_1000_pairs": per_k(below90),
            "worst": round(v[0], 4),
            "median": round(v[len(v) // 2], 4),
            "mean": round(sum(v) / live, 4),
        }

    def stretch_census(self, length=60):
        """What stretching this mesh did to the links it started with. The paired measurement.

        Denominated on the link set at stretch 1.0, and read at `lost_to_cliff` - TRANSPORT.md.
        """
        import lib.phy as phy

        factor = getattr(self, "stretch", 1.0)
        conf = self.conf
        sensitivity = phy.effective_sensitivity(conf)
        n = len(self.nodes)
        was_link = still = marginal = lost = 0
        for i in range(n):
            for j in range(n):
                if i == j:
                    continue
                d = max(1.0, math.dist(self.nodes[i].position(), self.nodes[j].position()))
                ref_loss = phy.estimate_path_loss(conf, max(1.0, d / factor), conf.FREQ)
                ref = (
                    conf.PTX
                    + 2 * conf.GL
                    - ref_loss
                    + self.tx_gain[i]
                    + self.rx_gain[j]
                    + (self._skew[i][j] if i < j else -self._skew[j][i])
                )
                if ref < sensitivity:
                    continue
                was_link += 1
                if self.rssi[i][j] < sensitivity:
                    lost += 1
                    continue
                still += 1
                p = self.delivery_probability(i, j, length)
                if 0.05 <= p <= 0.95:
                    marginal += 1
        if not was_link:
            return {"stretch": factor, "links_at_stretch_1": 0}
        return {
            "stretch": factor,
            "reference_length_bytes": length,
            # The fixed denominator: what the mesh had before it was stretched.
            "links_at_stretch_1": was_link,
            "still_links": still,
            # Degraded until the threshold deleted them. On this model, most of the damage.
            "lost_to_cliff": lost,
            "lost_to_cliff_share": round(lost / was_link, 4),
            # Survived as links, and now work only sometimes.
            "marginal_now": marginal,
            "marginal_now_share": round(marginal / was_link, 4),
            # Everything the stretch cost, however it was paid.
            "degraded_or_lost_share": round((lost + marginal) / was_link, 4),
        }

    def link_stats(self):
        degrees = [len(v) for v in self.neighbours]
        comps = self.components()
        largest = max((len(c) for c in comps), default=0)
        return {
            "links": sum(degrees) // 2,
            "mean_degree": sum(degrees) / len(degrees),
            "isolated": sum(1 for d in degrees if d == 0),
            # A diameter measured across a fragmented graph is the diameter of whichever fragment the
            # walk started in, which is not a diameter. Report the structure so it cannot be read as one.
            "components": len(comps),
            "largest_component": largest,
            "connected": len(comps) == 1,
        }

    def components(self):
        seen, out = set(), []
        for start in range(len(self.nodes)):
            if start in seen:
                continue
            stack, comp = [start], []
            seen.add(start)
            while stack:
                node = stack.pop()
                comp.append(node)
                for peer in self.neighbours[node]:
                    if peer not in seen:
                        seen.add(peer)
                        stack.append(peer)
            out.append(comp)
        return out

    def diameter(self):
        """Longest shortest-path within the largest component, and None if the mesh is fragmented."""
        comps = self.components()
        if len(comps) != 1:
            return None
        return max(max(self.hops_from([i]).values()) for i in range(len(self.nodes)))

    def hops_from(self, sources):
        """BFS over the link graph. Used for topology placement and for reporting depth."""
        depth = {s: 0 for s in sources}
        frontier = list(sources)
        while frontier:
            nxt = []
            for node in frontier:
                for peer in self.neighbours[node]:
                    if peer not in depth:
                        depth[peer] = depth[node] + 1
                        nxt.append(peer)
            frontier = nxt
        return depth

    # ---- event loop -------------------------------------------------------------------

    def at(self, time, fn):
        self._seq += 1
        token = [False]  # mutable so cancel() can reach it after scheduling
        heapq.heappush(self._queue, (time, self._seq, fn, token))
        return token

    @staticmethod
    def cancel(token):
        if token is not None:
            token[0] = True

    def run(self, until):
        while self._queue and self._queue[0][0] <= until:
            time, _, fn, token = heapq.heappop(self._queue)
            self.now = time
            self.events_processed += 1
            if not token[0]:
                fn()
        self.now = until

    def state_digest(self):
        """SHA-256 of `state_snapshot()`."""
        return hashlib.sha256(
            json.dumps(self.state_snapshot(), sort_keys=True, default=str).encode()).hexdigest()

    def state_snapshot(self):
        """The decision-relevant state: clock, event queue, RNG, queues and histories.

        An event is identified by its time, order, cancelled flag and callback name, plus the plain
        values and packet ids its closure holds, so two runs at the same boundary hash alike.
        """
        def stable(value):
            # Floats a closure holds can be wall-clock readings (the progress line), so only
            # exact values count; the event's own time is hashed separately.
            if isinstance(value, (int, str, bool, type(None))):
                return value
            if isinstance(value, float):
                return "float"
            if hasattr(value, "id") and isinstance(getattr(value, "id", None), int):
                return ["packet", value.id]
            if isinstance(value, (list, tuple)):
                return [stable(v) for v in value]
            return type(value).__name__

        def event(entry):
            when, seq, fn, token = entry
            held = [stable(v) for v in (getattr(fn, "__defaults__", None) or ())]
            held += [stable(c.cell_contents) for c in (getattr(fn, "__closure__", None) or ())
                     if not callable(getattr(c, "cell_contents", None))]
            return [when, seq, token[0], getattr(fn, "__qualname__", type(fn).__name__), held]

        nodes = []
        for node in self.nodes:
            nodes.append([
                node.index, node.online, node.busy_until, node.position_sent_at, node.position_sent_fp,
                sorted((str(k), list(v)) for k, v in node.tm_position.items()),
                sorted((k, r.last_heard, r.hops_away) for k, r in node.nodedb.items()),
                sorted((k, r.rx_time, r.highest_hop_limit) for k, r in node.history.items()),
                sorted(node.seen), sorted(node.pending),
                [(e.packet.id, e.tx_after, e.sent) for e in node.queue],
            ])
        state = {
            "now": self.now, "seq": self._seq, "processed": self.events_processed,
            "next_id": self._next_packet_id, "rng": repr(self.rng.getstate()),
            "events": sorted((event(e) for e in self._queue), key=lambda e: json.dumps(e, default=str)),
            "nodes": nodes,
            "stats": sorted((k, v) for k, v in self.stats.items() if isinstance(v, (int, float))),
            "cells": sorted((str(k), v) for k, v in self.position_cell.items()),
            "truth": sorted((str(k), v, self.position_truth_ordinal.get(k)) for k, v in self.position_truth_cell.items()),
        }
        return state

    def new_packet_id(self):
        # Meshtastic IDs are random, not sequential - that is exactly why a receiver cannot detect a
        # gap, which is the reason set reconciliation exists at all.
        self._next_packet_id += 1
        return self._next_packet_id

    # ---- transmission -----------------------------------------------------------------

    def airtime_ms(self, length, coding_rate=None):
        """How long a payload holds the channel. A slower coding rate is a longer packet."""
        import lib.phy as phy

        p = self.conf.current_preset
        return phy.airtime(
            self.conf, p["sf"], coding_rate or p["cr"], length, p["bw"]
        )

    def slot_time_ms(self, node=None):
        """RadioInterface::computeSlotTimeMsec. 0.2 + 0.4 + 7 ms of propagation, turnaround and MAC.

        The CAD term is the radio's own scan length (`getCadSymbolCountSubGhz()` /
        `...WideLora()`), not one constant: SX126x/LR11x0/LR20x0 scan four sub-GHz symbols and
        the RF95/SX127x scans two, while the 2.4 GHz parts scan eight. The wide-LoRa processing
        term is a float division in the firmware (RadioInterface.cpp:1483-1497).
        """
        radio = self.nodes[node].radio if node is not None else DEFAULT_RADIO
        p = self.conf.current_preset
        sf = p["sf"]
        symbol_ms = (2.0**sf) / (p["bw"] / 1000.0)
        if self._wide_lora():
            cad = RADIO_CAD_WIDE_SYMBOLS.get(radio, 8)
            return (cad + (2.0 * sf + 3) / 32.0) * symbol_ms + 7.6
        cad = RADIO_CAD_SYMBOLS.get(radio, 4)
        return max(2.25, cad + 0.5) * symbol_ms + 7.6

    def _wide_lora(self):
        """`myRegion->wideLora` - a property of the configured region, not of the bandwidth.

        Selecting on bandwidth would put the LONG_FAST slot at 40.4 ms rather than 28.1.
        """
        return bool(self.conf.REGION.get("wide_lora", False))

    # ---- contention window (RadioInterface.cpp:779-855) --------------------------------

    def cw_size(self, node, snr):
        """RadioInterface::getCWsize. Integer map, and no clamp - see arduino_map()."""
        profile = self.nodes[node].profile
        if self.relay_order == "flat":
            # A/B arm: drop the SNR ordering so only the random slot draw ranks the relays.
            snr = (profile.snr_min + profile.snr_max) / 2.0
        if self.rebroadcast_timing == "pr12544":
            # Reversed rings and a clamped SNR, as getCWsize does in the PR.
            clamped = min(profile.snr_max, max(profile.snr_min, snr))
            cw = arduino_map(
                clamped,
                profile.snr_min,
                profile.snr_max,
                profile.cw_max,
                profile.cw_min,
            )
        else:
            cw = arduino_map(
                snr, profile.snr_min, profile.snr_max, profile.cw_min, profile.cw_max
            )
        if profile.clamp_cw:
            cw = min(profile.cw_max, max(profile.cw_min, cw))
        return cw

    def _draw_slots(self, node, bound):
        """random(0, bound): integer and half-open, so `bound` itself never comes out.

        Continuous under `legacy`, which removes collisions only discrete slots can produce.
        """
        if self.nodes[node].profile.quantised_slots:
            bound = int(bound)
            return self.rng.randrange(0, bound) if bound > 0 else 0
        return self.rng.uniform(0, bound) if bound > 0 else 0.0

    def tx_delay_msec(self, node):
        """RadioInterface::getTxDelayMsec - the delay for something we composed ourselves.

        The window is sized from channel utilisation, so a busy mesh backs off harder.
        """
        profile = self.nodes[node].profile
        if not profile.util_backoff:
            return self.slot_time_ms(node) * self.rng.uniform(1, 4)
        util = self.nodes[node].channel_utilization_percent(self.now)
        cw = arduino_map(util, 0, 100, profile.cw_min, profile.cw_max)
        return self._draw_slots(node, 2**cw) * self.slot_time_ms(node)

    def _rebroadcasts_early(self, node, packet=None):
        """RadioInterface::shouldRebroadcastEarlyLikeRouter - who skips the router offset.

        ROUTER alone in this tree, and not in every earlier one - TRANSPORT.md.
        """
        me = self.nodes[node]
        mode = me.profile.early_rebroadcast
        if me.role == ROUTER:
            return True
        if me.role == CLIENT_BASE and me.profile.client_base_role:
            if self.client_base_mode == "pr12545":
                # The PR removes the favourite-only early branch.
                return False
            if self.client_base_mode == "develop":
                # RadioInterface.cpp:914-919: a favourite heard from the sender, not merely from
                # or to one. `hops_taken() == 0` is the direct-hearing bit here.
                return (
                    packet is not None
                    and packet.origin in me.favourites
                    and packet.hops_taken() == 0
                )
            if mode == "router_repeater_favourite_base" and packet is not None:
                return self._favourite_traffic(node, packet)
            return False
        if mode == "router":
            return False
        if me.role == REPEATER:
            return True
        return False

    def tx_delay_weighted(self, node, snr, packet=None):
        """RadioInterface::getTxDelayMsecWeighted - the delay for relaying someone else's packet.

        A loud packet means a close sender and a large window, and non-routers wait one out first.
        """
        profile = self.nodes[node].profile
        cw = self.cw_size(node, snr)
        slot = self.slot_time_ms(node)
        if self._rebroadcasts_early(node, packet):
            if self.rebroadcast_timing == "pr12544":
                # random(2*(CWmax-CWsize), 2*CWmax)
                low = 2 * (profile.cw_max - cw)
                return (low + self._draw_slots(node, 2 * cw)) * slot
            if profile.router_cw_floor:
                return self._draw_slots(node, 2**profile.cw_min) * slot
            return self._draw_slots(node, 2 * cw) * slot
        offset = 2 * profile.cw_max * slot if profile.router_offset else 0.0
        if self.rebroadcast_timing == "pr12544":
            # random(2^CWmax - 2^CWsize, 2^CWmax)
            low = 2**profile.cw_max - 2**cw
            return offset + (low + self._draw_slots(node, 2**cw)) * slot
        return offset + self._draw_slots(node, 2**cw) * slot

    def tx_delay_weighted_worst(self, node, snr):
        """RadioInterface::getTxDelayMsecWeightedWorst - the far end of a non-router's window.

        The whole definition of "late": ROUTER_LATE relays where everyone else has given up.
        """
        profile = self.nodes[node].profile
        slot = self.slot_time_ms(node)
        if self.rebroadcast_timing == "pr12544":
            return (2 * profile.cw_max + 2**profile.cw_max) * slot
        return (2 * profile.cw_max + 2 ** self.cw_size(node, snr)) * slot

    def retransmission_msec(self, node, packet):
        """RadioInterface::getRetransmissionMsec - long enough for a send and an ACK to come back.

        The worst window, a responder at half the SNR range, and 4.5 s of packet handling.
        """
        airtime = int(self.airtime_ms(packet.length, packet.coding_rate))
        util = self.nodes[node].channel_utilization_percent(self.now)
        profile = self.nodes[node].profile
        cw = arduino_map(util, 0, 100, profile.cw_min, profile.cw_max)
        slot = self.slot_time_ms(node)
        if self.rebroadcast_timing == "pr12544":
            return (
                2 * airtime
                + 2 * (2**profile.cw_max + profile.cw_max) * slot
                + PROCESSING_TIME_MSEC
            )
        return (
            2 * airtime
            + (
                2**cw
                + 2 * profile.cw_max
                + 2 ** ((profile.cw_max + profile.cw_min) // 2)
            )
            * slot
            + PROCESSING_TIME_MSEC
        )

    def _recent(self, since):
        """Transmissions that could still be on air, newest first. Starts are monotonic, ends are
        not, so the scan is bounded by start time rather than stopping at the first one that ended.
        """
        for t in reversed(self.transmissions):
            if t.start < since:
                return
            yield t

    def _channel_busy(self, node):
        """CAD: is anything audible at this node on the air right now?

        Judged against the band this node is in *now*, the same threshold `_deliver` charges its
        channel-busy time against. Reading the median here while reception read the band would let a
        node hear a channel as clear and then fail to decode what was on it.
        """
        threshold = self._cad_floor_at(node, self.now, self.now) - self.lift_db(self.now)
        for t in self._recent(self.now - self.max_airtime_ms):
            if t.end <= self.now:
                continue
            if t.tx_node != node and self.rssi[t.tx_node][node] >= threshold:
                return True
        return False

    # ---- TX queue (MeshPacketQueue.cpp, RadioLibInterface.cpp) -------------------------

    def send(self, node, packet, token=None):
        """RadioLibInterface::send - enqueue, then set the transmit delay.

        `token` is the caller's cancel handle: a dict of `sent`, `event` and `entry`.
        """
        radio = self.nodes[node]
        if not radio.online:
            self.stats["sends_while_offline"] += 1
            return None
        if not self._duty_allows(node):
            self.stats["duty_blocked_sends"] += 1
            self.duty_blocked_by_node[node] += 1
            return None
        entry = QueueEntry(packet)
        if len(radio.queue) >= QUEUE_DEPTH:
            # Something is dropped either way; only which packet is in question.
            # MeshPacketQueue::enqueue sets `dropped` before it knows, and txDrop counts that.
            self.stats["queue_drops"] += 1
            if not self._replace_lower_priority(radio, entry):
                return None
        else:
            self._enqueue(radio, entry)
        if token is not None:
            token["entry"] = entry
        self.set_transmit_delay(node)
        return entry

    def _replace_lower_priority(self, radio, entry):
        """MeshPacketQueue::replaceLowerPriorityPacket - make room, or refuse to.

        Three passes for something it would rather lose, from the back of the queue forward.
        """
        if not radio.queue:
            return False
        packet = entry.packet
        back = radio.queue[-1]

        # 1. The back is ready and worth less than the newcomer.
        if not back.tx_after and back.packet.priority < packet.priority:
            self._evict(radio, len(radio.queue) - 1)
            self._enqueue(radio, entry)
            return True

        if back.tx_after:
            # 2. The back is deferred, so look past the deferred tail for the last ready packet and
            #    take that instead - a deferred packet is not necessarily the cheapest thing to lose.
            index = len(radio.queue) - 1
            while index > 0 and radio.queue[index].tx_after:
                index -= 1
            candidate = radio.queue[index]
            if not candidate.tx_after and candidate.packet.priority < packet.priority:
                self._evict(radio, index)
                self._enqueue(radio, entry)
                return True

            # 3. Nothing ready to give up. Drop the back if its deadline has already passed: a
            #    ready packet always beats an overdue deferred one.
            #
            #    Unreachable today: send() is the only caller and always brings a fresh entry with
            #    tx_after 0.0. Kept because the firmware compares two overdue packets here.
            if self.now >= back.tx_after:
                new_goes_first = not entry.tx_after or (
                    self.now >= entry.tx_after
                    and (self.now - back.tx_after) < (self.now - entry.tx_after)
                )
                if new_goes_first:
                    self._evict(radio, len(radio.queue) - 1)
                    self._enqueue(radio, entry)
                    return True

        return False

    @staticmethod
    def _evict(radio, index):
        """Drop a queued packet to make room, and forget any relay record pointing at it."""
        evicted = radio.queue.pop(index)
        radio.pending.pop(evicted.packet.id, None)
        return evicted

    @staticmethod
    def _enqueue(radio, entry):
        """MeshPacketQueue::enqueue.

        A sorted insert from 2.5, a priority max-heap in 2.4 - TRANSPORT.md.
        """
        profile = radio.profile
        if not profile.queue_late_first:
            position = 0
            while position < len(radio.queue):
                other = radio.queue[position].packet
                if other.priority < entry.packet.priority or (
                    other.priority == entry.packet.priority
                    and other.id > entry.packet.id
                ):
                    break
                position += 1
            radio.queue.insert(position, entry)
            return

        if entry.tx_after:
            position = len(radio.queue)
            while position > 0:
                prev = radio.queue[position - 1]
                if not prev.tx_after or prev.tx_after <= entry.tx_after:
                    break
                position -= 1
        else:
            ours = entry.packet.origin == radio.index
            position = 0
            while position < len(radio.queue):
                other = radio.queue[position]
                if other.tx_after or other.packet.priority < entry.packet.priority:
                    break
                if (
                    profile.queue_prefers_relayed
                    and not ours
                    and other.packet.priority == entry.packet.priority
                    and other.packet.origin == radio.index
                ):
                    break
                position += 1
        radio.queue.insert(position, entry)

    def set_transmit_delay(self, node):
        """RadioLibInterface::setTransmitDelay - decide when to next look at the queue.

        A relayed packet is told from a composed one by the RSSI and SNR it arrived with.
        """
        radio = self.nodes[node]
        if not radio.queue:
            return
        entry = radio.queue[0]
        packet = entry.packet
        if entry.tx_after:
            add = (
                self.tx_delay_weighted(node, packet.rx_snr, packet)
                if packet.rx_rssi
                else self.tx_delay_msec(node)
            )
            entry.tx_after = min(
                max(entry.tx_after + add, self.now + add),
                self.now + 2 * self.tx_delay_weighted_worst(node, packet.rx_snr),
            )
            self._arm(node, entry.tx_after)
        elif packet.rx_snr == 0 and packet.rx_rssi == 0:
            self._arm(node, self.now + self.tx_delay_msec(node))
        else:
            self._arm(node, self.now + self.tx_delay_weighted(node, packet.rx_snr, packet))

    def _arm(self, node, when):
        """One transmit timer per radio, overwritten on each call (txTimerOverwrite)."""
        radio = self.nodes[node]
        self.cancel(radio.tx_token)
        radio.tx_token = self.at(max(when, self.now), lambda: self._service_queue(node))

    def _service_queue(self, node):
        """The TRANSMIT_DELAY_COMPLETED handler: send the front packet, or wait some more."""
        radio = self.nodes[node]
        radio.tx_token = None
        if not radio.queue:
            return
        entry = radio.queue[0]
        if entry.tx_after and self.now < entry.tx_after:
            self._arm(node, entry.tx_after)
            return
        if not radio.online:
            radio.queue.clear()
            return
        channel = int(getattr(entry.packet, "channel", 0) or 0)
        if channel == 0 and self.away_from_a.get(node, 0.0) > self.now:
            entry.tx_after = max(entry.tx_after or 0.0, self.away_from_a[node])
            self._arm(node, entry.tx_after)
            return
        busy_b = radio.channel_b is not None and radio.channel_b.busy_until > self.now
        if (channel == 1 and busy_b) or (
            channel == 0 and (self._channel_busy(node) or radio.busy_until > self.now)
        ):
            self.stats["deferrals"] += 1
            entry.backoffs += 1
            cap = radio.profile.max_backoffs
            if cap is not None and entry.backoffs > cap:
                # The pre-fold-in defect, faithfully reproduced: give up and drop it.
                radio.queue.pop(0)
                radio.pending.pop(entry.packet.id, None)
                self.stats["queue_drops"] += 1
                self.stats["dropped_to_backoff_cap"] += 1
                if radio.queue:
                    self.set_transmit_delay(node)
                return
            self.set_transmit_delay(node)
            return
        radio.queue.pop(0)
        entry.sent = True
        self._start_send(node, entry.packet)
        if radio.queue:
            self.set_transmit_delay(node)

    def _cancel_sending(self, node, packet_id, only_ready=False, only_late=False):
        """Router::cancelSending / MeshPacketQueue::remove. A packet already keying up is gone."""
        radio = self.nodes[node]
        for index, entry in enumerate(radio.queue):
            if entry.packet.id != packet_id:
                continue
            if only_ready and entry.tx_after:
                continue
            if only_late and not entry.tx_after:
                continue
            return radio.queue.pop(index)
        return None

    def clamp_to_late_rebroadcast_window(self, node, packet):
        """RadioLibInterface::clampToLateRebroadcastWindow.

        ROUTER_LATE does not cancel on hearing a relay; it moves to the back of the window.
        """
        entry = self._cancel_sending(node, packet.id, only_ready=True)
        if entry is None:
            return False
        entry.tx_after = self.now + self.tx_delay_weighted_worst(
            node, entry.packet.rx_snr
        )
        self._enqueue(self.nodes[node], entry)
        self.stats["late_window_clamps"] += 1
        self._arm(node, self.nodes[node].queue[0].tx_after or self.now)
        return True

    def _start_send(self, node, packet):
        channel = int(getattr(packet, "channel", 0) or 0)
        duration = (
            self.airtime_ms_b(packet.length, packet.coding_rate)
            if channel == 1 else self.airtime_ms(packet.length, packet.coding_rate)
        )
        radio = self.nodes[node]
        write_category = not self._firmware_split_busy()
        if channel == 1:
            radio.channel_b.busy_until = self.now + duration
            radio.channel_b.log_tx_airtime(
                self.now, duration, write_category=write_category
            )
            if self.b_tx_airtime_ms_by_node is not None:
                self.b_tx_airtime_ms_by_node[node] += duration
        else:
            radio.busy_until = self.now + duration
            # Air-util-TX is charged here because a radio never overlaps itself, so start time is
            # fine. Channel utilisation is charged in _deliver, with the receivers, so every
            # interval reaches sense_busy() in end order and the union is exact.
            radio.log_tx_airtime(self.now, duration, write_category=write_category)
            self.tx_airtime_ms_by_node[node] += duration
        phase_key = packet.kind or packet.portnum
        if str(packet.kind or "").startswith(("sr:", "chain:")):
            self.sr_tx_airtime_ms_by_node[node] += duration
        phase = bisect.bisect_right(self.phase_edges_ms, self.now)
        by_kind = self.phase_airtime_ms[phase]
        by_kind[phase_key] = by_kind.get(phase_key, 0.0) + duration
        packet.relay_node = radio.relay_byte
        packet.relay_index = node  # instrumentation only; see the slot comment
        self.next_tx_uid += 1
        channel = int(getattr(packet, "channel", 0) or 0)
        preset = getattr(packet, "preset", None)
        tx = Transmission(
            packet, node, self.now, self.now + duration, radio.role, self.next_tx_uid,
            channel=channel, preset=preset,
        )
        self.transmissions.append(tx)
        if self.on_transmit is not None:
            self.on_transmit(tx)
        self.stats["transmissions"] += 1
        # A relay copy is the one carrying the RSSI it was heard at. Counted here rather than when
        # it was queued, so `rebroadcasts` stays what it always was: relays that reached the air.
        if packet.rx_rssi:
            self.stats["rebroadcasts"] += 1
        self.stats["airtime_ms"] += duration
        self.stats["bytes_on_air"] += packet.length
        if self.tx_bytes_by_node is not None:
            self.tx_bytes_by_node[node] += packet.length
        if (
            self.sr_tx_bytes_by_node is not None
            and str(packet.kind or "").startswith(("sr:", "chain:"))
        ):
            self.sr_tx_bytes_by_node[node] += packet.length
        key = packet.kind or packet.portnum
        if self.length_sources is not None:
            sources = self.length_airtime.setdefault(str(key), {})
            source = self.length_sources.get(packet.id, "fallback")
            row = sources.setdefault(source, {"frames": 0, "ms": 0.0})
            row["frames"] += 1
            row["ms"] += duration
        self.airtime_by_kind[key] = self.airtime_by_kind.get(key, 0.0) + duration
        self.packets_by_kind[key] = self.packets_by_kind.get(key, 0) + 1
        self.bytes_by_kind[key] = self.bytes_by_kind.get(key, 0) + packet.length
        hour = self.hourly_load.setdefault(
            int(self.now // 3600_000.0),
            {"airtime_ms": 0.0, "bytes": 0, "sfpp_airtime_ms": 0.0, "sfpp_bytes": 0},
        )
        hour["airtime_ms"] += duration
        hour["bytes"] += packet.length
        if str(key).startswith(("sr:", "chain:")):
            hour["sfpp_airtime_ms"] += duration
            hour["sfpp_bytes"] += packet.length
        self.at(tx.end, lambda: self._deliver(tx))

    def _noise_excursion(self, node, start, end):
        """How many dB above its median this node's band sits over this frame. Zero without a field."""
        if self.noise is None:
            return 0.0
        return self.noise.excursion_db(node, self.nodes[node].position(), start, end)

    def _sensitivity_at(self, node, start, end):
        """The threshold this receiver actually has over this frame, band included."""
        conf = self.conf
        noise = conf.NOISE_LEVEL + self._static_noise(node, start) + self._noise_excursion(node, start, end)
        if self.receiver_noise_extra is not None:
            noise += self.receiver_noise_extra[node]
        return _phy().effective_sensitivity(conf, noise_dbm=noise)

    def _cad_floor_at(self, node, start, end):
        """Energy detection reaches below decodability by the preset table's own margin."""
        conf = self.conf
        noise = conf.NOISE_LEVEL + self._static_noise(node, start) + self._noise_excursion(node, start, end)
        if self.receiver_noise_extra is not None:
            noise += self.receiver_noise_extra[node]
        return _phy().effective_cad_threshold(conf, noise_dbm=noise)

    def _firmware_split_busy(self):
        return self.rx_busy_mode == "firmware-split"

    def _rx_crc_counted(self, tx, rx):
        """Whether a failing above-sensitivity frame is counted as payload-CRC busy time."""
        if self.rx_crc_share <= 0.0:
            return False
        if self.rx_crc_share >= 1.0:
            return True
        return _rx_crc_uniform(
            tx.tx_node,
            rx,
            tx.packet.id,
            tx.start,
            tx.end,
            getattr(tx, "channel", 0),
        ) < self.rx_crc_share

    def _overlapping(self, tx):
        """Every other transmission sharing air with this one. All of them started before it ended."""
        return [
            o
            for o in self._recent(tx.start - self.max_airtime_ms)
            if o is not tx and o.start < tx.end and o.end > tx.start
        ]

    def lift_db(self, t_ms):
        """The ducting lift in force at an instant. Zero unless a duct is configured and open."""
        return self.ducting.gain_db_at(t_ms) if self.ducting else 0.0

    def enable_second_channel(self, preset, archive_indexes, back_channel="none",
                              dual_radio_share=0.0, path_model=None, world_noise=None):
        """Turn on channel B: a separate slot, a faster preset, archives on both radios."""
        conf = self.conf
        self.second_channel_preset = preset
        self.b_preset = conf.MODEM_PRESETS[preset]
        self.b_sf = self.b_preset["sf"]
        self.b_cr = self.b_preset["cr"]
        from lib import phy as _p

        self.b_sens = _p.effective_sensitivity(conf, preset=self.b_preset)
        self.b_cad = _p.effective_cad_threshold(conf, preset=self.b_preset)
        self.archive_indexes = sorted(set(archive_indexes))
        share = max(0.0, min(1.0, float(dual_radio_share or 0.0)))
        self.dual_radio = {
            i for i in range(len(self.nodes))
            if ((i * 2654435761) % 1000) / 1000.0 < share
        }
        n = len(self.nodes)
        self.b_neighbours = []
        for tx in range(n):
            row = [rx for rx in self.neighbours[tx] if self.rssi[tx][rx] >= self.b_sens]
            self.b_neighbours.append(row)
        if back_channel in ("evidence", "designed"):
            archives = self.archive_indexes
            for a in archives:
                for b in archives:
                    if a >= b:
                        continue
                    linked = b in self.b_neighbours[a]
                    if not linked and back_channel == "designed":
                        pa = self.nodes[a].position()
                        pb = self.nodes[b].position()
                        d_m = max(1.0, math.hypot(pa[0] - pb[0], pa[1] - pb[1]))
                        if path_model:
                            # The world's own v4 fit, at archive router heights.
                            d_km = max(0.05, d_m / 1000.0)
                            ha = self.nodes[a].antenna_height_m or 1.5
                            hb = self.nodes[b].antenna_height_m or 1.5
                            snr = (float(path_model["intercept"])
                                   - 10.0 * float(path_model["n"]) * math.log10(d_km)
                                   + float(path_model["height_a"]) * math.log10(ha / 1.5)
                                   + float(path_model["height_b"]) * math.log10(hb / 1.5))
                            noise = conf.NOISE_LEVEL if world_noise is None else float(world_noise)
                            rssi = snr + noise
                        else:
                            loss = _p.estimate_path_loss(
                                conf, d_m, conf.FREQ,
                                self.nodes[a].antenna_height_m or 1.5,
                                self.nodes[b].antenna_height_m or 1.5)
                            rssi = conf.PTX + 2 * conf.GL - loss
                        linked = rssi >= self.b_sens
                    if linked:
                        if b not in self.b_neighbours[a]:
                            self.b_neighbours[a].append(b)
                        if a not in self.b_neighbours[b]:
                            self.b_neighbours[b].append(a)
        for node in self.nodes:
            node.channel_b = RadioChannel()
            node.channel_b.busy_union = node.busy_union
            node.channel_b.busy_history_ms = node.busy_history_ms
        self.b_tx_airtime_ms_by_node = [0.0] * len(self.nodes)
        self.away_ms = [0.0] * len(self.nodes)

    def away_on_a(self, index, until):
        """A single-radio client is on B until `until` and cannot hear A meanwhile."""
        if index in getattr(self, "dual_radio", ()):
            return
        previous = self.away_from_a.get(index, 0.0)
        if until > previous and self.away_ms:
            self.away_ms[index] += until - max(previous, self.now)
        self.away_from_a[index] = max(previous, until)

    def return_to_a(self, index):
        """End a channel-B session early: bill only the time actually spent away from A."""
        if index in getattr(self, "dual_radio", ()):
            return
        until = self.away_from_a.get(index, 0.0)
        if until > self.now and self.away_ms:
            self.away_ms[index] = max(0.0, self.away_ms[index] - (until - self.now))
        self.away_from_a[index] = min(until, self.now)

    def airtime_ms_b(self, length, coding_rate=None):
        from lib import phy as _p

        return _p.airtime(
            self.conf, self.b_sf, coding_rate or self.b_cr, length,
            self.b_preset["bw"])

    def _availability_draw(self, tx_node, rx, packet_id):
        """The per-link presence draw, salted by the run seed when asked."""
        seed = self.availability_seed if self.availability_key == "seed" else None
        return _availability_uniform(tx_node, rx, packet_id, seed=seed)

    def _availability_probability(self, tx_node, rx, hops_taken, single_k=None):
        """The presence-gate probability for one hop, or None when no draw applies.

        With `uniform_sources` every link source is gated at that hop's K, and H/J multiply
        it; without it table/table-imputed links use H at the origin and J later, an unset H
        or J follows that hop's K, and other sources keep K. A class scale multiplies a
        source's availability before the exponent, the scale multiplies the result, and the
        constant replaces it outright. Channel B (`single_k`) always draws raw.
        """
        k_first = self.availability_k_first_hop
        k_after = self.availability_k_after_first_hop
        per_hop = k_first is not None or k_after is not None
        uniform = self.availability_uniform_sources
        if per_hop:
            k = k_first if hops_taken == 0 else k_after
        else:
            k = single_k if single_k is not None else self.availability_k
            if k is None and not uniform and self.availability_constant is None:
                return None
            if single_k is None and self.availability_k_by_role and k is not None:
                k = self.availability_k_by_role.get(self.nodes[rx].role, k)
            if ((self.availability_first_hop_only and hops_taken != 0)
                    or (self.availability_after_first_hop and hops_taken == 0)):
                return None
        avail = self.link_availability.get((tx_node, rx))
        if avail is None:
            return None
        if single_k is not None:
            # Channel B drew at the raw probability before per-hop K existed and still does.
            return avail
        if self.availability_constant is not None:
            return self.availability_constant
        source = self.link_availability_source.get((tx_node, rx))
        if uniform:
            exponent = k if k is not None else 1.0
            factor = (self.availability_h_first_hop if hops_taken == 0
                      else self.availability_j_after_first_hop)
            if factor is not None:
                exponent *= factor
        elif source in ("table", "table-imputed"):
            exponent = (self.availability_h_first_hop if hops_taken == 0
                        else self.availability_j_after_first_hop)
            if exponent is None:
                exponent = k if per_hop else 1.0
        else:
            exponent = k
        if exponent is None or exponent <= 0.0:
            return 1.0
        probability = avail
        class_scale = self.availability_class_scale
        if class_scale:
            multiplier = class_scale.get(source)
            if multiplier is not None:
                probability = min(1.0, multiplier * avail)
        probability = probability ** exponent
        if self.availability_scale != 1.0:
            probability = min(1.0, self.availability_scale * probability)
        return probability

    def _deliver_b(self, tx):
        """Deliver one frame on the separate catch-up channel.

        Channel B is a designed deployment: its own collision domain, busy time and faster preset.
        It shares no busy time, airtime ring or interference with channel A.
        """
        packet = tx.packet
        interferers = [o for o in self._overlapping(tx) if getattr(o, "channel", 0) == 1]
        self._prune()
        transmitting = {o.tx_node for o in interferers}
        audience = self.b_neighbours[tx.tx_node]
        tx_rssi = self.rssi[tx.tx_node]
        split = self._firmware_split_busy()
        if split:
            self.nodes[tx.tx_node].channel_b.sense_busy(
                tx.start, tx.end, kind="own_tx"
            )
        else:
            self.nodes[tx.tx_node].channel_b.sense_busy(tx.start, tx.end)
        if not split:
            for rx in audience:
                if tx_rssi[rx] >= self.b_cad:
                    self.nodes[rx].channel_b.sense_busy(tx.start, tx.end)
        for rx in audience:
            rssi = tx_rssi[rx]
            if rssi < self.b_sens:
                self.stats["lost_to_noise_floor"] += 1
                continue
            if not self.nodes[rx].online or rx in transmitting:
                if rx in transmitting:
                    self.stats["lost_to_half_duplex"] += 1
                continue
            if (rx not in self.archive_indexes
                    and rx not in self.dual_radio
                    and self.away_from_a.get(rx, 0.0) <= tx.start):
                # A single-radio client is only on B during its catch-up session.
                continue
            if (tx.tx_node, rx) not in self.snr_penalty_links:
                probability = self._availability_probability(
                    tx.tx_node, rx, packet.hops_taken(), single_k=1.0)
                if probability is not None and (
                    probability <= 0.0 or self._availability_draw(
                        tx.tx_node, rx, packet.id
                    ) >= probability
                ):
                    self.stats["lost_to_availability"] += 1
                    continue
            if not self._survives_capture_b(tx, rssi):
                self.stats["lost_to_collision"] += 1
                if self.length_sources is not None:
                    key = str(packet.kind or packet.portnum)
                    self.collisions_by_kind[key] = self.collisions_by_kind.get(key, 0) + 1
                if split and self._rx_crc_counted(tx, rx):
                    self.nodes[rx].channel_b.sense_busy(
                        tx.start, tx.end, kind="rx_all"
                    )
                continue
            if self._lost_to_phy(
                rssi, packet.length, packet.coding_rate, rx, tx.start, tx.end,
                preset=tx.preset,
            ):
                self.stats["lost_to_phy"] += 1
                if split and self._rx_crc_counted(tx, rx):
                    self.nodes[rx].channel_b.sense_busy(
                        tx.start, tx.end, kind="rx_all"
                    )
                continue
            self.stats["receptions"] += 1
            if split:
                node = self.nodes[rx]
                kind = (
                    "rx_dup"
                    if packet.id in node.history or packet.id in node.seen
                    else "rx_first"
                )
                node.channel_b.sense_busy(tx.start, tx.end, kind=kind)
            previous_tx = self.current_tx
            self.current_tx = tx
            try:
                outcome = self._receive(rx, packet, rssi)
            finally:
                self.current_tx = previous_tx
            if outcome is not None:
                pass

    def _survives_capture_b(self, tx, rssi):
        """Channel B has no capture model: its own busy time decides only collisions."""
        return True

    def _deliver(self, tx):
        """Decide, at end of transmission, who actually received it."""
        if getattr(tx, "channel", 0) == 1:
            return self._deliver_b(tx)
        packet = tx.packet
        interferers = self._overlapping(tx)
        self._prune()

        # A radio cannot hear while it is keying up, so a router - relaying everything - spends a
        # large share of its time deaf, and the node beside it is the better listener.
        transmitting = {o.tx_node for o in interferers}

        # One lift for the whole transmission, taken at its start. It both admits new pairs and
        # makes existing links louder, which is what turns reach into contention. TRANSPORT.md.
        duct = self.lift_db(tx.start)
        # Two different dB, kept apart on purpose. `duct` is the channel improving for everyone on
        # the air at that instant, so an interferer gets it too; `power` is what this transmission
        # alone spent against its node's configured power, so nothing else may be judged by it.
        # `lift` is their sum and is only ever applied to this packet's own path.
        power = packet.tx_power_delta
        lift = duct + power
        audience = self.neighbours[tx.tx_node]
        if getattr(packet, "no_lora", False):
            # NODENUM_BROADCAST_NO_LORA is not sent over LoRa. Model the one uplinking gateway
            # as the best-connected observer, and let nobody else hear the frame.
            candidates = [rx for rx in audience if rx in self.nolora_observers]
            audience = ([max(candidates, key=lambda rx: self.rssi[tx.tx_node][rx])]
                        if candidates else [])
        trace = None
        if self.frame_trace is not None:
            trace = {
                "tx_node": tx.tx_node,
                "origin": packet.origin,
                "id": packet.id,
                "kind": packet.kind,
                "length": packet.length,
                "hop": packet.hops_taken(),
                "hop_start": packet.hop_start,
                "start": tx.start,
                "end": tx.end,
                "audience": {},
            }
        tx_rssi = self.rssi[tx.tx_node]
        if duct:
            self.stats["ducted_transmissions"] += 1
        if lift:
            audience = audience + [
                j
                for j in self.duct_reach[tx.tx_node]
                if tx_rssi[j] + lift >= self._sensitivity_at(j, tx.start, tx.end)
            ]

        split = self._firmware_split_busy()
        # Charged for every packet a receiver could hear, decoded or not, because that is what
        # sizes our own contention window. A duct raises it for everyone. TRANSPORT.md.
        cad_floor = self._cad_floor_at(tx.tx_node, tx.start, tx.end)
        # The transmitter first: its own transmission occupied its channel too, and charging it here
        # rather than at start keeps every interval arriving in end order.
        if split:
            self.nodes[tx.tx_node].sense_busy(tx.start, tx.end, kind="own_tx")
        else:
            self.nodes[tx.tx_node].sense_busy(tx.start, tx.end)
        # One band object per receiver for this frame: the CAD floor and the decode sensitivity
        # read the same static noise and excursion, so compute them together and reuse both.
        bands = {}
        for rx in audience:
            floor = self._cad_floor_at(rx, tx.start, tx.end)
            bands[rx] = (floor, self._sensitivity_at(rx, tx.start, tx.end))
            if not split and tx_rssi[rx] + lift >= floor:
                self.nodes[rx].sense_busy(tx.start, tx.end)

        for rx in audience:
            # A packet's own offset on this link, from the link's stream. Off means exactly the
            # at-rest RSSI, so a run without the flag is unchanged.
            rssi = tx_rssi[rx] + lift + self.link_jitter(tx.tx_node, rx)
            # The band this receiver is in for this frame, not the mesh's median. A NoiseField
            # excursion used to arrive only as an RSSI penalty inside the PER curve, so it could
            # fail a packet but never take a link down - the same asymmetry the vendored path had.
            sensitivity = bands[rx][1]
            if rssi < sensitivity:
                # A link at rest that this frame's band has taken away. Separated from a failed PER
                # draw because it is a different mechanism with a different remedy: no coding rate
                # rescues a packet the receiver never attempted.
                self.stats["lost_to_noise_floor"] += 1
                if trace is not None:
                    trace["audience"][str(rx)] = "noise_floor"
                self._note_sr_loss(tx.tx_node, rx, packet)
                continue
            if self.away_from_a.get(rx, 0.0) > tx.start and rx not in self.dual_radio:
                if self.away_missed is not None:
                    self.away_missed += 1
                if trace is not None:
                    trace["audience"][str(rx)] = "away_b"
                continue
            if not self.nodes[rx].online:
                if trace is not None:
                    trace["audience"][str(rx)] = "offline"
                continue
            if rx in transmitting:
                self.stats["lost_to_half_duplex"] += 1
                if trace is not None:
                    trace["audience"][str(rx)] = "half_duplex"
                continue
            if (tx.tx_node, rx) not in self.snr_penalty_links:
                probability = self._availability_probability(
                    tx.tx_node, rx, packet.hops_taken())
                if probability is not None and (
                    probability <= 0.0 or self._availability_draw(
                        tx.tx_node, rx, packet.id
                    ) >= probability
                ):
                    self.stats["lost_to_availability"] += 1
                    # A detected-but-undecoded frame still occupies the channel: RX_ALL
                    # (airtime.cpp:42-52). Above the preamble/CAD floor it is charged to the
                    # receiver's busy time and can block its TX gate; only below the floor
                    # does it leave no trace.
                    if (not split
                            and rssi >= self.conf.current_preset["cad_threshold"]):
                        self.nodes[rx].log_airtime(tx.end, max(0.0, tx.end - tx.start), kind="rx_all")
                    if trace is not None:
                        trace["audience"][str(rx)] = "availability"
                    self._note_sr_loss(tx.tx_node, rx, packet)
                    continue
            if not self._survives_capture(
                tx, rx, rssi, interferers, bands[rx][0], duct
            ):
                self.stats["lost_to_collision"] += 1
                if split and self._rx_crc_counted(tx, rx):
                    self.nodes[rx].sense_busy(tx.start, tx.end, kind="rx_all")
                if trace is not None:
                    trace["audience"][str(rx)] = "collision"
                continue
            if self.background_collision and self.background_interferer_rssi is not None:
                # The capture's channel carries traffic this run never composes. Its busy
                # fraction is the node's background_busy_percent; when an external frame is
                # in flight, a packet weaker than the interferer by the capture threshold is
                # lost. The interferer sits at the world's median link RSSI (data-derived),
                # so the loss falls on the weak/far links.
                duty = self.nodes[rx].background_busy_percent / 100.0
                if duty > 0 and self.rng.random() < duty and (
                    rssi
                    < self.background_interferer_rssi
                    + self.conf.COLLISION_CAPTURE_THRESHOLD_DB
                ):
                    self.stats["lost_to_background"] += 1
                    if split and self._rx_crc_counted(tx, rx):
                        self.nodes[rx].sense_busy(tx.start, tx.end, kind="rx_all")
                    if trace is not None:
                        trace["audience"][str(rx)] = "background"
                    continue
            if self.noise is not None and self.noise.wiped(tx.start, tx.end):
                # Periodic interference does not care what the link budget is.
                self.stats["wiped_by_periodic"] += 1
                self.stats["lost_to_phy"] += 1
                if split and self._rx_crc_counted(tx, rx):
                    self.nodes[rx].sense_busy(tx.start, tx.end, kind="rx_all")
                if trace is not None:
                    trace["audience"][str(rx)] = "phy"
                self._note_sr_loss(tx.tx_node, rx, packet)
                continue
            if (
                self._deaf(rx)
                or self._lost_to_phy(
                    rssi, packet.length, packet.coding_rate, rx, tx.start, tx.end
                )
                or (self.extra_loss and self.rng.random() < self.extra_loss)
            ):
                self.stats["lost_to_phy"] += 1
                if split and self._rx_crc_counted(tx, rx):
                    self.nodes[rx].sense_busy(tx.start, tx.end, kind="rx_all")
                if trace is not None:
                    trace["audience"][str(rx)] = "phy"
                self._note_sr_loss(tx.tx_node, rx, packet)
                continue
            self.stats["receptions"] += 1
            if split:
                node = self.nodes[rx]
                kind = (
                    "rx_dup"
                    if packet.id in node.history or packet.id in node.seen
                    else "rx_first"
                )
                node.sense_busy(tx.start, tx.end, kind=kind)
            if duct and tx_rssi[rx] < sensitivity:
                # This pair is not a link at rest. Everything the mesh learns from this reception -
                # the NodeDB entry, the relay byte, a next_hop - outlives the duct that carried it.
                self.stats["ducted_receptions"] += 1
            previous_tx = self.current_tx
            self.current_tx = tx
            try:
                outcome = self._receive(rx, packet, rssi)
            finally:
                self.current_tx = previous_tx
            if trace is not None:
                trace["audience"][str(rx)] = outcome or "received"

        # Sense-only receivers charge the same busy time; they never decode.
        if not split:
            for rx in self.sense_audience.get(tx.tx_node, ()):
                floor = self._cad_floor_at(rx, tx.start, tx.end)
                if tx_rssi[rx] + lift >= floor:
                    self.nodes[rx].sense_busy(tx.start, tx.end)

        if self.unmeasured_links:
            for rx, draw, p_cross in self._unmeasured_by_tx[tx.tx_node]:
                if draw() < p_cross:
                    charged = self.nodes[rx].sense_busy(
                        tx.start, tx.end, kind="rx_all"
                    )
                    self._unmeasured_charged_ms[rx] += charged
                    self.stats["unmeasured_link_frames"] += 1
                    self.stats["unmeasured_link_charged_ms"] += charged

        if trace is not None:
            self.frame_trace.write(json.dumps(trace, separators=(",", ":")) + "\n")

    def _survives_capture(self, tx, rx, rssi, interferers, cad_floor, lift=0.0):
        # Lifted too, being on the air at the same instant: leaving them out would deliver distant
        # packets into a channel that had gone magically quiet. `cad_floor` is this receiver's own
        # energy-detection threshold for this frame, band included - it used to be a mesh-wide
        # sensitivity minus three.
        # `lift` here is the duct only: an interferer's own power offset is its own, so each is
        # judged at what it spent rather than at what the packet under test spent.
        def heard(o):
            return self.rssi[o.tx_node][rx] + lift + o.packet.tx_power_delta

        audible = [o for o in interferers if o.tx_node != rx and heard(o) >= cad_floor]
        if not audible:
            return True
        survived = self._resolve_capture(tx, rssi, audible, heard)
        if survived and getattr(self, "length_sources", None) is not None:
            key = str(tx.packet.kind or tx.packet.portnum)
            self.capture_wins_by_kind[key] = self.capture_wins_by_kind.get(key, 0) + 1
        return survived

    def _resolve_capture(self, tx, rssi, audible, heard):
        if getattr(self.conf, "CAPTURE_COLLISION_MODEL_ENABLED", False):
            return self._survives_capture_detailed(tx, rssi, audible, heard)
        if getattr(self, "capture_lock", "consistent") == "consistent":
            return self._survives_capture_consistent(tx, rssi, audible, heard)
        # Whichever preamble arrived first holds the receiver. A later packet needs the capture
        # margin to break that lock; an earlier one keeps it unless something much louder arrives.
        earliest = min(audible, key=lambda o: o.start)
        if earliest.start < tx.start:
            # Both sides carry the same lift, so the margin comparison is unchanged by it.
            return rssi >= heard(earliest) + CAPTURE_DB
        return all(rssi >= heard(o) + CAPTURE_DB for o in audible)

    def _survives_capture_consistent(self, tx, rssi, audible, heard):
        """Resolve preamble lock across every audible frame in start-time order."""
        frames = [[o.start, o.end, heard(o)] for o in audible]
        frames.append([tx.start, tx.end, rssi])
        tx_index = len(frames) - 1
        lost = set()
        incumbent = None
        for start in sorted({f[0] for f in frames}):
            if incumbent is not None and frames[incumbent][1] <= start:
                incumbent = None
            starters = [i for i, f in enumerate(frames) if f[0] == start]
            if incumbent is None:
                if len(starters) == 1:
                    incumbent = starters[0]
                else:
                    winners = [
                        i for i in starters
                        if all(frames[i][2] >= frames[j][2] + CAPTURE_DB
                               for j in starters if j != i)
                    ]
                    if winners:
                        incumbent = winners[0]
                        lost.update(i for i in starters if i != incumbent)
                    else:
                        lost.update(starters)
                        incumbent = max(
                            starters, key=lambda i: (frames[i][2], frames[i][1])
                        )
                continue
            cands = [
                i for i in starters
                if frames[i][2] >= frames[incumbent][2] + CAPTURE_DB
            ]
            if not cands:
                lost.update(starters)
            elif len(cands) == 1 and all(
                frames[cands[0]][2] >= frames[j][2] + CAPTURE_DB
                for j in starters if j != cands[0]
            ):
                lost.add(incumbent)
                lost.update(i for i in starters if i != cands[0])
                incumbent = cands[0]
            else:
                lost.add(incumbent)
                lost.update(starters)
                incumbent = max(
                    starters, key=lambda i: (frames[i][2], frames[i][1])
                )
        return tx_index not in lost

    def _survives_capture_detailed(self, tx, rssi, audible, heard):
        """lib.phy's capture model: capture, the preamble lock window, and a tolerated short tail."""
        conf = self.conf
        preset = conf.current_preset
        symbols = max(1, conf.NPREAM - 5)
        lock_ms = symbols * (2 ** preset["sf"]) / preset["bw"] * 1000.0
        on_air = tx.end - tx.start
        for o in audible:
            if rssi - heard(o) >= conf.COLLISION_CAPTURE_THRESHOLD_DB:
                continue
            lock_end = min(tx.end, tx.start + lock_ms)
            if max(tx.start, o.start) < min(lock_end, o.end):
                self._count_capture("capture_lock_losses")
                return False
            covered = max(0.0, min(tx.end, o.end) - max(tx.start, o.start))
            if on_air <= 0 or covered / on_air >= conf.COLLISION_PAYLOAD_OVERLAP_LOSS_FRACTION:
                self._count_capture("capture_payload_losses")
                return False
            self._count_capture("capture_overlaps_tolerated")
        return True

    def _count_capture(self, key):
        self.stats[key] = self.stats.get(key, 0) + 1

    def _deaf(self, node):
        """Is this node inside a loss burst? Redrawn once per burst window, not per packet."""
        if not self.burst_loss:
            return False
        if self.now >= self._deaf_checked[node]:
            self._deaf_checked[node] = self.now + self.burst_ms
            if self.rng.random() < self.burst_loss:
                self._deaf_until[node] = self.now + self.burst_ms
        return self.now < self._deaf_until[node]

    def _note_sr_loss(self, tx_node, rx, packet):
        """Tell the campaign that a store-and-forward packet this transmitter sent was lost."""
        callback = self.on_sr_loss
        kind = getattr(packet, "kind", None)
        if callback is not None and kind and str(kind).startswith("sr:"):
            callback(tx_node, rx, kind)

    def _length_loss_success(self, level, length, coding_rate, sf=None):
        """The success probability for one RSSI level under the selected length-loss model."""
        import lib.radio_loss as radio_loss

        model = getattr(self, "length_loss_model", "sim")
        if model == "sim":
            return radio_loss.payload_success_probability(
                self.conf, level, coding_rate, length, sf=sf
            )
        reference = self.conf.PHY_LOSS_REFERENCE_PACKET_BYTES
        base = radio_loss.payload_success_probability(
            self.conf, level, coding_rate, reference, sf=sf
        )
        if model == "none":
            return base
        tau = float(getattr(self, "steep_loss_tau_s", 2.0) or 0.0)
        gamma = float(getattr(self, "steep_loss_exponent", 1.0) or 0.0)
        if tau <= 0.0 or gamma <= 0.0:
            return base
        airtime_s = self.airtime_ms(length, coding_rate) / 1000.0
        return base * math.exp(-((airtime_s / tau) ** gamma))

    def _lost_to_phy(self, rssi, length, coding_rate=None, rx=None, start=0.0, end=0.0,
                     preset=None):
        """The empirical SNR-to-PER curve. More redundancy survives a worse link.

        One draw whatever the profile, and noise arrives as an RSSI penalty - TRANSPORT.md.

        The length-loss model is a length-sensitivity lever. `sim` is the shipped gentle penalty;
        `none` evaluates the same curve at the 40-byte reference, removing the length term;
        `steep` uses the reference curve times exp(-(airtime/tau)**gamma), a crystal-drift
        survival that falls with airtime. The default is `sim`, so an arm that never asks for a
        model is byte-identical.
        """
        if not self.conf.PHY_LOSS_MODEL_ENABLED:
            return False
        cr = coding_rate or self.conf.current_preset["cr"]
        sf = (preset or self.conf.current_preset)["sf"]

        def success(level):
            return self._length_loss_success(level, length, cr, sf=sf)

        draw = self.rng.random()
        if self.noise is None or rx is None:
            return draw > success(rssi)
        excursion = self.noise.excursion_db(
            rx, self.nodes[rx].position(), start, end
        )
        lost = draw > success(rssi - excursion)
        if excursion:
            # What the band did, separated from what the link is. Free: the same draw judged against
            # the calm-band probability says whether the excursion is what decided this packet.
            calm = success(rssi)
            if lost and draw <= calm:
                self.stats["lost_to_noise_excursion"] += 1
            elif not lost and draw > calm:
                self.stats["saved_by_quiet_band"] += 1
        return lost

    # ---- breaking the mesh -------------------------------------------------------------

    def set_phase_edges(self, edges_ms):
        """Cut the run into phases at these times, so airtime by kind is also kept per phase.

        Call before the run starts. Output only: a transmission is added to the phase it starts in.
        """
        self.phase_edges_ms = sorted(float(e) for e in edges_ms)
        self.phase_airtime_ms = [{} for _ in range(len(self.phase_edges_ms) + 1)]

    def take_down(self, index):
        """Turn a node off. It stops transmitting and stops hearing anything.

        Not a deletion: the mesh keeps believing what it learned, because failure is not broadcast.
        """
        node = self.nodes[index]
        if not node.online:
            return False
        node.online = False
        node.offline_since = self.now
        self.outage_log[index].append([self.now, None])
        node.queue.clear()
        self.cancel(node.tx_token)
        node.tx_token = None
        node.busy_until = 0.0
        node.sense_until = 0.0
        self.stats["nodes_taken_down"] += 1
        return True

    def bring_up(self, index):
        """Turn a node back on, with everything it knew intact.

        The out-of-range case; `wipe` is the one that reboots.
        """
        node = self.nodes[index]
        if node.online:
            return False
        node.online = True
        if node.offline_since is not None:
            node.offline_ms += self.now - node.offline_since
            node.offline_since = None
        if self.outage_log[index] and self.outage_log[index][-1][1] is None:
            self.outage_log[index][-1][1] = self.now
        self.stats["nodes_brought_up"] += 1
        return True

    def wipe(self, index):
        """Forget everything this node learned - a factory reset, or a store that did not persist."""
        node = self.nodes[index]
        node.nodedb.clear()
        node.history.clear()
        node.seen.clear()
        node.route_health.clear()

    def sever(self, a, b):
        """Cut the link between two nodes in both directions, leaving the rest of the mesh intact.

        Two halves that each keep working, diverge, and reconcile when the link comes back.
        """
        self.rssi[a][b] = -999.0
        self.rssi[b][a] = -999.0
        if b in self.neighbours[a]:
            self.neighbours[a].remove(b)
        if a in self.neighbours[b]:
            self.neighbours[b].remove(a)

    def partition(self, group):
        """Sever every link crossing out of `group`, splitting the mesh in two.

        Returns the number of links cut; zero means the group was already disconnected.
        """
        inside = set(group)
        cut = 0
        # Both directions, because links are not reciprocal: scanning only outward would leave
        # every inbound-only link intact and the mesh connected through them.
        for a in range(len(self.nodes)):
            for b in list(self.neighbours[a]):
                if (a in inside) != (b in inside):
                    self.sever(a, b)
                    cut += 1
        self.stats["links_severed"] += cut
        return cut

    def articulation_nodes(self):
        """The nodes whose loss would split the mesh - the bridges worth breaking.

        Hopcroft-Tarjan; killing random nodes mostly does nothing on a well-connected mesh.
        """
        n = len(self.nodes)
        depth = [None] * n
        low = [0] * n
        parent = [None] * n
        found = set()

        for root in range(n):
            if depth[root] is not None:
                continue
            # Iterative, because a corridor topology can be deep enough to blow the stack.
            stack = [(root, iter(self.neighbours[root]))]
            depth[root] = low[root] = 0
            root_children = 0
            while stack:
                node, peers = stack[-1]
                advanced = False
                for peer in peers:
                    if depth[peer] is None:
                        parent[peer] = node
                        depth[peer] = low[peer] = depth[node] + 1
                        stack.append((peer, iter(self.neighbours[peer])))
                        if node == root:
                            root_children += 1
                        advanced = True
                        break
                    if peer != parent[node]:
                        low[node] = min(low[node], depth[peer])
                if advanced:
                    continue
                stack.pop()
                if stack:
                    up = stack[-1][0]
                    low[up] = min(low[up], low[node])
                    if up != root and low[node] >= depth[up]:
                        found.add(up)
            if root_children > 1:
                found.add(root)
        return sorted(found)

    def break_mesh(self, mode, count=3, rng=None):
        """Damage the mesh in a named way, and report what was done.

        Ordered by how targeted they are; `split` removes no node and always partitions.
        """
        rng = rng or self.rng
        live = [n.index for n in self.nodes if n.online]
        if mode == "none":
            return {"mode": mode, "taken_down": [], "links_cut": 0}

        if mode == "split":
            # Cut on the median x, so both halves are viable rather than one being a fragment.
            median = sorted(self.nodes[i].x for i in live)[len(live) // 2]
            west = {i for i in live if self.nodes[i].x < median}
            cut = self.partition(west)
            return {
                "mode": mode,
                "taken_down": [],
                "links_cut": cut,
                "sides": (len(west), len(live) - len(west)),
            }

        if mode == "bridge":
            targets = [i for i in self.articulation_nodes() if self.nodes[i].online]
            fell_back = not targets
            if fell_back:
                targets = sorted(live, key=lambda i: -len(self.neighbours[i]))
        elif mode == "routers":
            fell_back = False
            targets = sorted(
                (i for i in live if self.nodes[i].is_router_like()),
                key=lambda i: -len(self.neighbours[i]),
            )
        elif mode == "degree":
            fell_back = False
            targets = sorted(live, key=lambda i: -len(self.neighbours[i]))
        elif mode == "random":
            fell_back = False
            targets = rng.sample(live, min(count, len(live)))
        else:
            raise ValueError(f"unknown break mode {mode!r}")

        taken = [i for i in targets[:count] if self.take_down(i)]
        return {
            "mode": mode,
            "taken_down": taken,
            "links_cut": 0,
            "fell_back_to_degree": fell_back,
        }

    def note_heard(self, rx, peer, hops_away=None, rssi=None):
        """Record a peer in rx's hot store, trimming it if that pushed it over the cap.

        Counted here so eviction is visible: a route dropped this way never expires or fails.
        """
        node = self.nodes[rx]
        was_warm = peer in node.warm
        record = node.update_from(peer, self.now, hops_away=hops_away)
        # Only from a direct reception: a relayed packet's RSSI is the last relay's link, not the
        # origin's, and storing it against the origin would invent a link that does not exist.
        if rssi is not None and hops_away == 0:
            record.rssi = rssi
        if was_warm:
            self.stats["warm_promotions"] += 1
        for dropped, warm_outcome in node.trim_nodedb():
            self.stats["nodedb_evictions"] += 1
            if dropped.next_hop != NO_NEXT_HOP_PREFERENCE:
                self.stats["routes_lost_to_eviction"] += 1
            if warm_outcome in ("stored", "replaced"):
                self.stats["warm_demotions"] += 1
            if warm_outcome == "replaced":
                # The tier was full, so keeping this identity cost another one.
                self.stats["warm_evictions"] += 1
        return record

    def _signature_policy_admits(self, rx, packet):
        """Router::checkXeddsaReceivePolicy at d0f409678 - does this node accept the packet?

        Only Strict refuses an unsigned packet, and only for a portnum that is not routing or key
        verification; an AES-CCM channel overrides Strict. Balanced accepts the unsigned broadcast
        a known signer sends, since #12191 moved that guard to identity. The firmware's line for
        this is Router.cpp:720-789.
        """
        node = self.nodes[rx]
        if not node.profile.signing or packet.pki_encrypted:
            # PKI encryption authenticates the sender on its own, so no policy inspects it.
            return True
        policy = node.signature_policy
        strict = policy == SIGNATURE_POLICY_STRICT and not packet.aead_channel
        if packet.xeddsa_signed:
            if packet.origin == rx:
                # Our own relay coming back. We hold our own key, so it verifies, and there is no
                # peer record to update - a node does not keep a NodeDB entry about itself here.
                return True
            if node.warm_key(packet.origin):
                # Nothing here forges a signature. Remembering that the sender signs is what the
                # downgrade rule later reads; the record is created here, as getOrCreateMeshNode does.
                self.note_heard(rx, packet.origin).xeddsa_signed = True
                return True
            if packet.portnum == NODEINFO_PORTNUM:
                # verifyFirstContactNodeInfo: a signed NodeInfo verifies against itself, which is
                # how a mesh bootstraps under STRICT at all. TRANSPORT.md.
                record = self.note_heard(rx, packet.origin)
                record.has_key = True
                record.xeddsa_signed = True
                self._cache_cold_key(rx, packet.origin)
                self.stats["signature_bootstraps"] += 1
                return True
            # A signature we have no key to check. Strict refuses to guess.
            if strict:
                self.stats["dropped_unverifiable"] += 1
                return False
            return True
        if strict and packet.portnum not in (ROUTING_PORTNUM, KEY_VERIFICATION_PORTNUM):
            self.stats["dropped_unsigned_strict"] += 1
            return False
        # Compatible and Balanced both accept unsigned traffic. Balanced's old downgrade rule is
        # gone; NodeDB::refusesUnsignedIdentity guards a known signer's identity instead.
        return True

    def _cache_cold_key(self, rx, peer):
        """The cold tier: a key seen on the wire, kept for the decrypt path only.

        Evicted at random, since nothing here tracks the timestamps an LRU would need.
        """
        node = self.nodes[rx]
        if not node.cold_cache_size or peer == rx:
            return
        node.cold_keys.add(peer)
        while len(node.cold_keys) > node.cold_cache_size:
            node.cold_keys.pop()

    # ---- last-byte resolution (NodeDB::resolveLastByte) --------------------------------

    def resolve_last_byte(self, rx, relay_byte, require_direct_neighbour=False):
        """NodeDB::resolveLastByte. Returns (status, peer) - UNIQUE, AMBIGUOUS or NONE.

        Two gates, so a smaller store is less ambiguous - TRANSPORT.md, which notes the one gap.
        """
        if not relay_byte:
            return RESOLUTION_NONE, None
        me = self.nodes[rx]
        cutoff = self.now - NEXTHOP_NEIGHBOR_FRESH_MSEC
        match = None
        for peer, record in me.nodedb.items():
            if peer == rx or record.is_ignored:
                continue
            if self.nodes[peer].relay_byte != relay_byte:
                continue
            if require_direct_neighbour:
                relevant = record.hops_away == 0 and record.last_heard >= cutoff
            else:
                relevant = (
                    record.hops_away == 0
                    or record.is_favourite
                    or self.nodes[peer].is_router_like()
                )
            if not relevant:
                continue
            if not me.profile.resolve_ambiguity:
                return RESOLUTION_UNIQUE, peer
            if match is not None:
                # A second relevant candidate shares the byte. Nothing later can resolve that.
                self.stats["next_hop_ambiguous"] += 1
                return RESOLUTION_AMBIGUOUS, None
            match = peer
        if match is None:
            self.stats["next_hop_unresolved"] += 1
            return RESOLUTION_NONE, None
        return RESOLUTION_UNIQUE, match

    def resolve_unique_last_byte(self, rx, relay_byte, require_direct_neighbour=False):
        """NodeDB::resolveUniqueLastByte - the peer when exactly one answers to the byte, else None."""
        status, peer = self.resolve_last_byte(rx, relay_byte, require_direct_neighbour)
        return peer if status == RESOLUTION_UNIQUE else None

    # ---- routers (FloodingRouter.cpp, NextHopRouter.cpp) -------------------------------

    def core_portnum_allowed(self, node, packet):
        """Router.cpp:1605-1615 at d0f409678: the CORE_PORTNUMS_ONLY allow-list.

        A portnum outside the list is consumed at receive and not relayed or delivered. SF++'s 35
        joins the list only from v2.7.18 (`core_portnums_sfpp`), so a 2.5/2.6 router still drops it.
        """
        if (
            node.rebroadcast_mode != REBROADCAST_CORE_PORTNUMS_ONLY
            or not node.profile.core_portnums_mode
        ):
            return True
        return packet.portnum in CORE_PORTNUMS or (
            packet.portnum == CORE_PORTNUM_SFPP and node.profile.core_portnums_sfpp
        )

    def is_rebroadcaster(self, rx, packet=None):
        """FloodingRouter::isRebroadcaster, plus the portnum gates the modes imply."""
        node = self.nodes[rx]
        if packet is not None and getattr(packet, "no_lora", False):
            return False
        if node.role == CLIENT_MUTE or node.rebroadcast_mode == REBROADCAST_NONE:
            return False
        if packet is not None and not self.core_portnum_allowed(node, packet):
            self.stats["rebroadcast_suppressed_by_mode"] += 1
            return False
        if packet is not None and node.rebroadcast_mode == REBROADCAST_KNOWN_ONLY:
            # KNOWN_ONLY is the identity gate on decoded traffic (Router.cpp:988). LOCAL_ONLY
            # relays decoded traffic on the node's own channels and only gates opaque unicast.
            if not node.knows(packet.origin):
                self.stats["rebroadcast_suppressed_by_mode"] += 1
                return False
        return True

    def _favourite_traffic(self, rx, packet):
        node = self.nodes[rx]
        return packet.origin in node.favourites or packet.destination in node.favourites

    def role_allows_canceling_dupe(self, rx, packet):
        """FloodingRouter::roleAllowsCancelingDupe.

        A ROUTER never drops a queued relay: the role exists to be the copy that goes out.
        """
        if not self.nodes[rx].profile.role_aware_cancel:
            return True
        role = self.nodes[rx].role
        if role in (ROUTER, ROUTER_LATE):
            return False
        if role == CLIENT_BASE:
            if self.client_base_mode == "pr12545":
                return False  # never cancel a CLIENT_BASE duplicate
            return not self._favourite_traffic(rx, packet)
        return True

    def should_decrement_hop_limit(self, rx, packet):
        """Router::shouldDecrementHopLimit - when a relay is free.

        A hop between favourited routers is free, and the first hop always pays - TRANSPORT.md.
        """
        node = self.nodes[rx]
        if not node.profile.preserve_hops:
            return True
        if packet.hops_taken() == 0:
            return True
        if not node.is_router_like():
            return True
        if node.profile.resolve_ambiguity:
            resolved = self.resolve_unique_last_byte(rx, packet.relay_node)
            if resolved is None:
                return True
            if resolved in node.favourites and self.nodes[resolved].is_router_like():
                self.stats["hop_limit_preserved"] += 1
                return False
            return True
        for peer in node.favourites:
            if peer not in node.nodedb or peer == rx:
                continue
            if not self.nodes[peer].is_router_like():
                continue
            if self.nodes[peer].relay_byte == packet.relay_node:
                self.stats["hop_limit_preserved"] += 1
                return False
        return True

    def get_next_hop(self, rx, destination, relay_byte):
        """NextHopRouter::getNextHop. None means flood.

        A route decays on age or on three failures, health record permitting - TRANSPORT.md.
        """
        if destination == BROADCAST or not self.nodes[rx].profile.next_hop_routing:
            return None
        node = self.nodes[rx]
        record = node.nodedb.get(destination)
        stored = record.next_hop if record is not None else NO_NEXT_HOP_PREFERENCE
        if not stored:
            return self._next_hop_from_cache(rx, destination, relay_byte)
        health = node.route_health.get(destination)
        if health is not None and health.last_next_hop == stored:
            failed = health.consecutive_failures >= ROUTE_FAILURE_THRESHOLD
            aged = (self.now - health.learned_at) >= ROUTE_TTL_MSEC
            if failed or aged:
                record.next_hop = NO_NEXT_HOP_PREFERENCE
                node.route_health.pop(destination, None)
                # Split, because they answer different questions: TTL says the route went unused
                # or unconfirmed, failures say it was tried and did not work.
                self.stats[
                    "route_expired_failures" if failed else "route_expired_ttl"
                ] += 1
                return None
        if stored == relay_byte:
            return None
        if (
            self.resolve_unique_last_byte(rx, stored, require_direct_neighbour=True)
            is None
        ):
            return None
        return stored

    def _next_hop_from_cache(self, rx, destination, relay_byte):
        """The overflow cache, consulted once the hot store has no route to offer.

        For a node past the store's capacity whose record was evicted - TRANSPORT.md.
        """
        node = self.nodes[rx]
        if not node.profile.route_cache:
            return None
        hint = node.route_cache.get(destination)
        if not hint or hint == relay_byte:
            return None
        health = node.route_health.get(destination)
        if (
            health is not None
            and health.last_next_hop == hint
            and (self.now - health.learned_at) >= ROUTE_TTL_MSEC
        ):
            node.route_cache.pop(destination, None)
            node.route_health.pop(destination, None)
            self.stats["route_expired_ttl"] += 1
            return None
        if (
            self.resolve_unique_last_byte(rx, hint, require_direct_neighbour=True)
            is None
        ):
            return None
        self.stats["route_cache_hits"] += 1
        return hint

    def note_route_learned(self, rx, destination, next_hop):
        """NextHopRouter::noteRouteLearned - refresh a route, without forgiving it.

        The failure count clears only when the hop changes, so a dead hop still ages out.
        """
        node = self.nodes[rx]
        health = node.route_health.get(destination)
        if health is None:
            if len(node.route_health) >= ROUTE_HEALTH_MAX:
                oldest = min(
                    node.route_health, key=lambda d: node.route_health[d].learned_at
                )
                node.route_health.pop(oldest)
            node.route_health[destination] = RouteHealth(self.now, next_hop)
            return
        if health.last_next_hop != next_hop:
            health.last_next_hop = next_hop
            health.consecutive_failures = 0
        health.learned_at = self.now

    def note_route_success(self, rx, destination):
        """NextHopRouter::noteRouteSuccess - a directed delivery worked, so the route is fresh.

        Only a route we actually learned has health to refresh; nothing is created here.
        """
        health = self.nodes[rx].route_health.get(destination)
        if health is None:
            return
        health.consecutive_failures = 0
        health.learned_at = self.now

    def route_is_verified(self, rx, destination):
        """M4's test: a route we learned, never since failed, and not yet stale."""
        health = self.nodes[rx].route_health.get(destination)
        return (
            health is not None
            and health.consecutive_failures == 0
            and (self.now - health.learned_at) < ROUTE_TTL_MSEC
        )

    def note_route_failure(self, rx, destination):
        health = self.nodes[rx].route_health.get(destination)
        if health is None:
            self.note_route_learned(rx, destination, NO_NEXT_HOP_PREFERENCE)
            health = self.nodes[rx].route_health[destination]
        health.consecutive_failures += 1

    def _tm_rate_limited(self, rx, packet):
        """TrafficManagementModule.cpp:1168-1183 at d0f409678: per sender, ROUTING/ADMIN exempt.

        The firmware counts a packet against the sender's window and consumes it, so it is neither
        delivered nor relayed. The window is coarse in the firmware (5-minute ticks); the sim uses
        the exact receive times, which is the conservative side at a boundary.
        """
        if self.tm_rate_window_s <= 0 or self.tm_rate_max_packets <= 0:
            return False
        if packet.portnum in (ROUTING_PORTNUM, ADMIN_PORTNUM):
            return False
        window_ms = self.tm_rate_window_s * 1000.0
        seen = self.nodes[rx].tm_rate.setdefault(packet.origin, deque())
        cutoff = self.now - window_ms
        while seen and seen[0] <= cutoff:
            seen.popleft()
        if len(seen) >= self.tm_rate_max_packets:
            return True
        seen.append(self.now)
        return False

    def _duty_allows(self, node):
        """Router.cpp:492-514 at d0f409678: abort a send over the effective duty cycle.

        The limit is the region's own by default (`getEffectiveDutyCycle`); EU_866 gives a router
        10% and everything else 2.5% (`RadioInterface.cpp:783-798`). `--no-duty-cycle` disables it.
        """
        if self.duty_cycle_percent is None:
            return True
        duty = self.duty_cycle_percent
        if self.region_name == "EU_866" and self.nodes[node].role in (ROUTER, ROUTER_LATE):
            duty = max(duty, 10.0)
        return self.nodes[node].utilization_tx_percent(self.now) <= duty

    # ---- reception ---------------------------------------------------------------------

    def position_dedup_nodes(self):
        """The relays that run the 2.8.x position dedup, as a set of node indices.

        Relays (every role but CLIENT_MUTE) are ranked by a seed-free hash of their index and
        the first round(share x count) run it, so the sets nest as the share grows.
        """
        if self._position_dedup_nodes is None:
            relays = [i for i, n in enumerate(self.nodes) if n.role != CLIENT_MUTE]
            relays.sort(key=lambda i: unit_interval(i, "position-dedup-2.8"))
            take = int(round(self.firmware_position_relay_dedup_share * len(relays)))
            self._position_dedup_nodes = frozenset(relays[:take])
            self.stats["position_dedup_nodes"] = len(self._position_dedup_nodes)
        return self._position_dedup_nodes

    def _advance_position_truth(self, origin, position_key=None, position_change_share=None):
        """One position candidate for an origin: advance its common truth stream by one ordinal.

        Runs before any gate or floor, so the stream is the same whether the send is made, held
        back or retried. A physical move is a change; otherwise the share draw is keyed on the
        origin and ordinal.
        """
        node = self.nodes[origin]
        key = origin if position_key is None else position_key
        share = (
            float(getattr(node, "position_change_share", 0.0) or 0.0)
            if position_change_share is None
            else float(position_change_share)
        )
        ordinal = self.position_truth_ordinal.get(key, 0) + 1
        self.position_truth_ordinal[key] = ordinal
        previous = self.position_truth_cell.get(key)
        physical = position_fingerprint(node.x, node.y) if position_key is None else None
        moved = (physical is not None and key in self.position_truth_physical
                 and self.position_truth_physical[key] != physical)
        if physical is not None:
            self.position_truth_physical[key] = physical
        if previous is None or moved:
            cell = position_fingerprint(node.x, node.y)
        elif share > 0.0 and unit_interval(key, ordinal, "position-truth") < share:
            cell = 1 + int(unit_interval(key, ordinal, "position-truth-step") * 254)
            if cell == previous:
                cell = 1 + (cell % 255)
        else:
            cell = previous
        self.position_truth_cell[key] = cell
        if self.on_position_truth is not None:
            self.on_position_truth(key, cell, self.now, ordinal, previous is None or cell != previous)

    def _position_cell_for(self, origin, packet_id, position_key=None,
                           position_change_share=None):
        """The origin's current 19-bit cell token under the measured change share.

        A cell change is drawn deterministically from the packet id; a change always gets a
        token different from the last one, so the relay passes it and refreshes. Share 0 keeps
        the physical fingerprint, which is the firmware's stationary case. A replay row's
        position_key and position_change_share override the host node's identity and share.
        """
        node = self.nodes[origin]
        key = origin if position_key is None else position_key
        if self.position_truth == "common":
            cell = self.position_truth_cell.get(key)
            if cell is None:
                cell = self.position_truth_cell[key] = position_fingerprint(node.x, node.y)
            return cell
        share = (
            float(getattr(node, "position_change_share", 0.0) or 0.0)
            if position_change_share is None
            else float(position_change_share)
        )
        previous = self.position_cell.get(key)
        physical = position_fingerprint(node.x, node.y) if position_key is None else None
        moved = (physical is not None and key in self.position_cell_physical
                 and self.position_cell_physical[key] != physical)
        if physical is not None:
            self.position_cell_physical[key] = physical
        if previous is None or moved:
            cell = position_fingerprint(node.x, node.y)
        elif share > 0.0 and unit_interval(packet_id, "position-cell") < share:
            cell = 1 + int(unit_interval(packet_id, "position-cell-step") * 254)
            if cell == previous:
                cell = 1 + (cell % 255)
        else:
            cell = previous
        self.position_cell[key] = cell
        return cell

    def _position_dedup_drop(self, rx, packet, heard):
        """TrafficManagementModule position filter; True when the copy is consumed."""
        if self._priming_active:
            return self._position_dedup_shadow(rx, packet, heard)
        if not (
            self.firmware_position_relay_dedup
            and rx in self.position_dedup_nodes()
            and self.well_known_channel
            and packet.channel == 0
            and heard.portnum == POSITION_PORTNUM
            and packet.origin != rx
            and packet.destination != rx
        ):
            return False
        return self._position_dedup_record(rx, packet, enforce=True)

    def _position_dedup_shadow(self, rx, packet, heard):
        """Priming: every eligible relay keeps the dedup history, whatever its arm, and drops nothing."""
        if (
            self.well_known_channel
            and packet.channel == 0
            and heard.portnum == POSITION_PORTNUM
            and packet.origin != rx
            and packet.destination != rx
            and self.nodes[rx].role != CLIENT_MUTE
        ):
            self._position_dedup_record(rx, packet, enforce=False)
        return False

    def _position_dedup_record(self, rx, packet, enforce):
        """The filter's cache step. With `enforce` False a would-be drop is only counted."""
        node = self.nodes[rx]
        origin = self.nodes[packet.origin]
        fingerprint = packet.position_cell
        if fingerprint is None:
            fingerprint = position_fingerprint(origin.x, origin.y)
        window_ms = FIRMWARE_POSITION_DEDUP_MS
        if origin.role in ("TRACKER", "TAK_TRACKER"):
            window_ms = min(window_ms, FIRMWARE_TRACKER_DEDUP_MS)
        elif origin.role == "LOST_AND_FOUND":
            window_ms = min(window_ms, FIRMWARE_LOST_FOUND_DEDUP_MS)
        # The firmware's cache is quantised to 6-minute ticks with a uint8 window.
        window_ticks = min(255, max(1, int(window_ms // FIRMWARE_POS_TICK_MS)))
        now_tick = int(self.now // FIRMWARE_POS_TICK_MS) & 0xFF
        dedup_key = (
            packet.position_key
            if packet.position_key is not None
            else packet.origin
        )
        last = node.tm_position.get(dedup_key)
        if last is not None and (
            (now_tick - last[1]) & 0xFF
        ) >= FIRMWARE_POS_TTL_TICKS:
            last = None
        if (
            last is not None
            and last[0] == fingerprint
            and ((now_tick - last[1]) & 0xFF) < window_ticks
        ):
            # TrafficManagementModule: only an unchanged position inside the window is
            # consumed. A changed cell passes and refreshes the record.
            if not enforce:
                self.stats["position_dedup_shadow_hits"] = (
                    self.stats.get("position_dedup_shadow_hits", 0) + 1)
                return False
            self.stats["position_dedup_drops"] += 1
            self._cancel_sending(rx, packet.id)
            node.pending.pop(packet.id, None)
            return True
        node.tm_position[dedup_key] = (fingerprint, now_tick)
        return False

    def end_priming(self):
        """The treatment boundary: enforcement and the sender floor take effect from here."""
        self._priming_active = False
        self._position_dedup_nodes = None
        self.stats.pop("position_dedup_nodes", None)

    def _receive(self, rx, packet, rssi):
        node = self.nodes[rx]
        snr = rssi - self.conf.NOISE_LEVEL
        # A relay copy carries the RSSI and SNR it was heard at. Everything downstream - the
        # contention window, the late window, whether this looks locally generated - reads these.
        heard = packet.copy()
        heard.rx_rssi = rssi
        heard.rx_snr = snr

        # Router::perhapsHandleReceived drops a listed relay byte before dedup, decrypt and the
        # signature policy. The frame already spent the channel and was decoded, so it stays out
        # of the rest of receive only.
        if packet.relay_node in self.ignore_relays[rx]:
            self.stats["dropped_ignored_relay"] += 1
            return "ignored_relay"

        if not heard.opaque and not self._signature_policy_admits(rx, heard):
            # Neither delivered nor relayed, and deliberately not cancelling a queued rebroadcast
            # either - that would hand an attacker a way to silence a relay. TRANSPORT.md.
            return

        if heard.opaque:
            # Never enters history, NodeDB, or the app layer. The only thing 2.8 does with a packet
            # it cannot decrypt is relay the outer header and let hop exhaustion bound it.
            self._maybe_pki_failure(rx, heard)
            self._relay_opaque(rx, heard)
            return

        if not self.core_portnum_allowed(node, heard):
            # Router.cpp:1605-1615: consumed at receive, skipped and its queued relay cancelled.
            self.stats["dropped_nonstandard_portnum"] += 1
            self._cancel_sending(rx, packet.id)
            node.pending.pop(packet.id, None)
            return

        # A packet the node has already originated or heard goes down the history/dupe path
        # and never reaches on_receive; on_heard is the pre-dedup hearing record, not a
        # second count of a packet already in history (an originator's echo of its own
        # transmission included).
        if (self.on_heard is not None
                and packet.id not in node.history
                and packet.id not in node.seen):
            self.on_heard(node, packet, snr)

        if (
            self.position_dedup_order != "firmware"
            and self._position_dedup_drop(rx, packet, heard)
        ):
            return

        if self._tm_rate_limited(rx, heard):
            self.stats["tm_rate_limit_drops"] += 1
            self._cancel_sending(rx, packet.id)
            node.pending.pop(packet.id, None)
            return

        record = node.history.get(packet.id)
        if record is None and packet.id in node.seen:
            # Marked seen without going through originate(), as the campaign's DM walk does.
            # Treated as history, or we would relay our own packet back on overhearing it.
            record = SeenRecord(
                packet.origin,
                packet.hop_limit,
                packet.next_hop,
                node.seen[packet.id],
                heard_from_sender=packet.hops_taken() == 0,
            )
            node.remember(packet.id, record)

        if record is not None:
            # wasSeenRecently, the update half: the record tracks the best hop limit anyone has
            # shown us and everyone we have seen relay this, both of which later decisions read.
            upgraded = (
                node.profile.hop_upgrade and packet.hop_limit > record.highest_hop_limit
            )
            record.highest_hop_limit = max(record.highest_hop_limit, packet.hop_limit)
            record.note_relayer(packet.relay_node)
            we_were_next_hop = record.next_hop == node.relay_byte

            if upgraded and self._handle_upgraded(rx, heard):
                return
            self._handle_dupe(rx, heard, we_were_next_hop)
            return

        if (
            self.position_dedup_order == "firmware"
            and self._position_dedup_drop(rx, packet, heard)
        ):
            return

        # NodeDB::updateFrom. getHopsAway is hop_start - hop_limit, so a packet that has not been
        # relayed yet is what tells us a peer is a direct neighbour.
        was_known = packet.origin in node.nodedb
        record = self.note_heard(
            rx, packet.origin, hops_away=packet.hops_taken(), rssi=packet.rx_rssi
        )
        # NodeDB.cpp:3730 samples every packet heard over the air, clamping a negative hop count to
        # zero rather than rejecting it - the conservative direction for a recommendation.
        hops = max(0, packet.hops_taken())
        node.observed_hops[packet.origin] = hops
        if node.hop_scaling is not None:
            if node.hop_scaling.sample(self.nodes[packet.origin].node_num, hops):
                self.stats["hop_samples"] += 1
        if packet.portnum == NODEINFO_PORTNUM:
            # NodeInfo carries the key, so it is what makes a PKI DM possible. The cold cache
            # keeps a non-authoritative copy, so an evicted peer can still be read.
            record.has_key = True
            self._cache_cold_key(rx, packet.origin)
            self._nodeinfo_cache_store(
                rx, packet, record.has_key or packet.xeddsa_signed
            )
        fresh = SeenRecord(
            packet.origin,
            packet.hop_limit,
            packet.next_hop,
            self.now,
            heard_from_sender=packet.hops_taken() == 0,
        )
        fresh.note_relayer(packet.relay_node)
        node.remember(packet.id, fresh)

        if self.transactions is not None:
            if (self.transactions.is_hidden(packet.id) and packet.destination == rx
                    and not node.knows_key(packet.origin)):
                heard.opaque = True
                self._maybe_pki_failure(rx, heard, force=True)
                return
            self.transactions.delivered(rx, heard)
        self._sniff_ack_or_reply(rx, heard)
        self._traceroute_learn(rx, heard)
        if self.on_receive is not None:
            self.on_receive(node, packet, rssi, snr)
        if (self.on_position_received is not None and packet.fix_ms is not None
                and heard.portnum == POSITION_PORTNUM):
            self.on_position_received(rx, packet, self.now)
        self._perhaps_ack(rx, heard)
        if self._perhaps_nodeinfo_direct(rx, heard) is not None:
            return
        self._perhaps_nodeinfo_reply(rx, heard)
        self._perhaps_position_reply(rx, heard)
        self._perhaps_neighborinfo_reply(rx, heard)
        self._perhaps_traceroute_reply(rx, heard)
        self._maybe_nodeinfo_trigger(rx, packet.origin, was_known)
        self.perhaps_rebroadcast(rx, heard)

    # ---- extra repeats (RepeatScalingModule) -------------------------------------------

    def _mesh_too_busy_for_extra_repeats(self, rx):
        """meshTooBusyForExtraRepeats: three unvalidated constants, any one of which forces 1.

        The neighbour count is the hop histogram's zero-hop bucket scaled by its denominator, as
        the firmware reads it - not the raw sampled count.
        """
        node = self.nodes[rx]
        if node.channel_utilization_percent(self.now) > BUSY_CHANNEL_UTIL_PERCENT:
            return True
        if node.utilization_tx_percent(self.now) > BUSY_AIR_UTIL_TX_PERCENT:
            return True
        # HAS_VARIABLE_HOPS only: without the histogram the firmware skips the third test,
        # rather than falling back to the exact direct-neighbour count.
        if (
            node.hop_scaling is not None
            and node.hop_scaling.last_scaled_per_hop[0] > BUSY_DIRECT_ACTIVE_NODES
        ):
            return True
        return False

    def _repeat_find(self, node, key):
        """RepeatScalingModule::findEntry, keyed by (sender, id)."""
        for index, entry in enumerate(node.repeat_counts):
            if entry is not None and entry[0] == key:
                return index, entry
        return None, None

    def _repeat_claim(self, node, key):
        """RepeatScalingModule::claimEntry: a free slot, else the oldest claim."""
        free = None
        oldest_index = 0
        oldest_seq = None
        for index, entry in enumerate(node.repeat_counts):
            if entry is None:
                if free is None:
                    free = index
                continue
            if oldest_seq is None or entry[2] < oldest_seq:
                oldest_seq = entry[2]
                oldest_index = index
        index = free if free is not None else oldest_index
        node.repeat_seq += 1
        entry = [key, 0, node.repeat_seq, None]
        node.repeat_counts[index] = entry
        return index, entry

    def _repeat_lookup_portnum(self, node, key):
        """RepeatScalingModule::lookupNotedPortnum for an opaque duplicate."""
        _index, entry = self._repeat_find(node, key)
        return None if entry is None else entry[3]

    def _repeat_note_scheduled(self, node, packet):
        """RepeatScalingModule::noteScheduled: remember a queued relay's decoded portnum.

        A threshold-1 broadcast is already judged correctly by its header, so the firmware does
        not spend a slot on it. Anything else keeps its portnum for a later encrypted copy.
        """
        if packet.opaque:
            return
        portnum = packet.portnum
        if packet.destination == BROADCAST and portnum not in TEXT_PORTNUMS:
            return
        key = (packet.origin, packet.id)
        _index, entry = self._repeat_find(node, key)
        if entry is None:
            _index, entry = self._repeat_claim(node, key)
        node.repeat_seq += 1
        entry[2] = node.repeat_seq
        entry[3] = portnum

    def _dupe_cancel_threshold(self, rx, packet):
        """RepeatScalingModule::getDupeCancelThreshold. Text tolerates one heard copy; nothing else.

        An undecodable packet is classified from its cached portnum when we queued a relay of the
        same id, else from its plaintext header: only a non-broadcast flooded DM is text-like.
        """
        if packet.opaque:
            cached = self._repeat_lookup_portnum(
                self.nodes[rx], (packet.origin, packet.id)
            )
            if cached is not None:
                threshold = (
                    REPEAT_THRESHOLD_TEXT
                    if cached in TEXT_PORTNUMS
                    else REPEAT_THRESHOLD_DEFAULT
                )
            else:
                threshold = (
                    REPEAT_THRESHOLD_TEXT
                    if packet.destination != BROADCAST
                    and packet.next_hop == NO_NEXT_HOP_PREFERENCE
                    else REPEAT_THRESHOLD_DEFAULT
                )
        elif packet.portnum in TEXT_PORTNUMS:
            threshold = REPEAT_THRESHOLD_TEXT
        else:
            threshold = REPEAT_THRESHOLD_DEFAULT
        if threshold > 1 and self._mesh_too_busy_for_extra_repeats(rx):
            self.stats["extra_repeats_suppressed"] += 1
            return REPEAT_THRESHOLD_DEFAULT
        return threshold

    def _should_cancel_dupe(self, rx, packet):
        """RepeatScalingModule::shouldCancelDupe - count this copy, and say whether to give up.

        Without the module the answer is yes on the first duplicate, as every release does.
        Threshold 1 needs no slot; threshold 2 tolerates the first heard copy and cancels on the
        second. The slot is claimed by oldest claim, and noteScheduled() refreshes it.
        """
        node = self.nodes[rx]
        if not node.profile.extra_repeats:
            return True
        threshold = self._dupe_cancel_threshold(rx, packet)
        key = (packet.origin, packet.id)
        index, entry = self._repeat_find(node, key)
        if threshold <= 1:
            if entry is not None:
                node.repeat_counts[index] = None
            return True
        if entry is None:
            index, entry = self._repeat_claim(node, key)
        count = entry[1] + 1
        if count >= threshold:
            node.repeat_counts[index] = None
            return True
        entry[1] = count
        self.stats["extra_repeats_tolerated"] += 1
        return False

    def _favourite_may_have_missed(self, rx, packet):
        """FloodingRouter::favoriteMayHaveMissedBroadcast.

        A favourite direct neighbour that has not been heard relaying this broadcast may be out
        of the relayer's range, so a CLIENT_BASE fills in late instead of cancelling.
        """
        node = self.nodes[rx]
        if (
            self.client_base_mode != "develop"
            or node.role != CLIENT_BASE
            or packet.destination != BROADCAST
        ):
            return False
        record = node.history.get(packet.id)
        if record is None:
            return False
        for peer in node.favourites:
            known = node.nodedb.get(peer)
            if known is None or known.hops_away != 0:
                continue
            if not record.was_relayer(self.nodes[peer].relay_byte):
                return True
        return False

    def _client_base_late_duplicate(self, rx, packet):
        """pr12545: a duplicate CLIENT_BASE was already queueing never cancels.

        A direct copy moves to the late window at full power and normal hops. An indirect copy
        becomes a late -6 dB fill-in with hop_limit 0 and hop_start set to the hops it took.
        """
        node = self.nodes[rx]
        if not node.profile.late_window:
            return False
        record = node.history.get(packet.id)
        direct = bool(record and record.heard_from_sender)
        entry = self._cancel_sending(rx, packet.id, only_ready=True)
        if entry is None:
            return False
        if direct:
            entry.packet.tx_power_delta = 0.0
            self.stats["client_base_dupes_direct"] += 1
        else:
            taken = max(0, entry.packet.hops_taken())
            entry.packet.tx_power_delta = -6.0
            entry.packet.hop_start = taken
            entry.packet.hop_limit = 0
            self.stats["client_base_fillins"] += 1
        entry.tx_after = self.now + self.tx_delay_weighted_worst(
            rx, entry.packet.rx_snr
        )
        self._enqueue(node, entry)
        self._arm(rx, node.queue[0].tx_after or self.now)
        return True

    def _handle_dupe(self, rx, packet, we_were_next_hop):
        """FloodingRouter / NextHopRouter::shouldFilterReceived, the seen-recently branch."""
        node = self.nodes[rx]
        stopped = self._stop_retransmission(rx, packet.id)
        if stopped and self.transactions is not None:
            self.transactions.implicit(rx, packet)

        is_repeated = packet.hops_taken() == 0
        if is_repeated:
            # The originator is retrying, so its ACK never came back. If we no longer have a copy
            # queued we have to relay it again, or the retry buys nothing.
            if not any(e.packet.id == packet.id for e in node.queue):
                relayed = self.perhaps_rebroadcast(rx, packet)
                if (
                    not relayed
                    and self.dupe_reack == "firmware"
                    and packet.destination == rx
                    and packet.want_ack
                    and packet.origin != rx
                    and not any(
                        e.packet.kind == "ack" and e.packet.request_id == packet.id
                        for e in node.queue
                    )
                ):
                    self._perhaps_ack(rx, packet)
            return
        if we_were_next_hop:
            return  # we were explicitly asked to relay this; a dupe does not excuse us

        if not self.role_allows_canceling_dupe(rx, packet):
            self.stats["cancel_refused_by_role"] += 1
            key = "cancel_refused_" + node.role
            self.stats[key] = self.stats.get(key, 0) + 1
            if node.role == CLIENT_BASE:
                if self.client_base_mode == "pr12545":
                    self.stats["cancel_refused_client_base_pr12545"] += 1
                else:
                    self.stats["cancel_refused_client_base_favourite"] += 1
            if node.role == CLIENT_BASE and self.client_base_mode == "pr12545":
                self._client_base_late_duplicate(rx, packet)
        elif self._should_cancel_dupe(rx, packet):
            if node.role == CLIENT_BASE and self._favourite_may_have_missed(
                rx, packet
            ):
                # A favourite direct neighbour may not have heard it; fill in late rather than cancel.
                self.stats["favourite_late_clamps"] += 1
                self.clamp_to_late_rebroadcast_window(rx, packet)
                return
            entry = self._cancel_sending(rx, packet.id)
            if entry is not None:
                node.pending.pop(packet.id, None)
                self.stats["rebroadcasts_cancelled"] += 1
                # Who silenced whom. A relay heard by fewer nodes than the one it just cancelled
                # has suppressed a broadcast that would have travelled further than its own - the
                # badly-sited node in the middle of a well-connected cluster. Counting it separates
                # "duplicate suppression working" from "duplicate suppression backfiring".
                sender = packet.relay_index
                if sender is not None and sender != rx:
                    if len(self.neighbours[sender]) < len(self.neighbours[rx]):
                        self.stats["cancelled_by_weaker_relay"] += 1
                        self.stats["cancelled_reach_lost"] += len(
                            self.neighbours[rx]
                        ) - len(self.neighbours[sender])

        if node.profile.late_window and (
            node.role == ROUTER_LATE
            or (
                node.role == CLIENT_BASE
                and self.client_base_mode != "pr12545"
                and self._favourite_traffic(rx, packet)
            )
        ):
            self.clamp_to_late_rebroadcast_window(rx, packet)

    def _handle_upgraded(self, rx, packet):
        """FloodingRouter::perhapsHandleUpgradedPacket.

        A copy with more hops left came by a shorter route, so it replaces the queued one.
        """
        node = self.nodes[rx]
        if not (self.is_rebroadcaster(rx, packet) and packet.hop_limit > 0):
            return False
        replaced = False
        for index, entry in enumerate(list(node.queue)):
            if (
                entry.packet.id == packet.id
                and entry.packet.hop_limit < packet.hop_limit
            ):
                node.queue.pop(index)
                replaced = True
                break
        if not replaced:
            return False
        node.pending.pop(packet.id, None)
        self.stats["hop_upgrades"] += 1
        self.perhaps_rebroadcast(rx, packet)
        return True

    def _relay_opaque(self, rx, packet):
        """NextHopRouter::relayOpaquePacket - relay from the immutable outer header only."""
        node = self.nodes[rx]
        if not node.profile.opaque_relay:
            return
        mode = node.rebroadcast_mode
        if mode not in (
            REBROADCAST_ALL,
            REBROADCAST_ALL_SKIP_DECODING,
            REBROADCAST_CORE_PORTNUMS_ONLY,
            REBROADCAST_LOCAL_ONLY,
            REBROADCAST_KNOWN_ONLY,
        ):
            return
        if (
            packet.hop_limit == 0
            or rx == packet.origin
            or packet.destination == rx
            or not self.is_rebroadcaster(rx)
        ):
            return
        if packet.next_hop not in (NO_NEXT_HOP_PREFERENCE, node.relay_byte):
            return
        if mode in (REBROADCAST_LOCAL_ONLY, REBROADCAST_KNOWN_ONLY):
            # The only opaque frame carrying its parties in the header is a PKI-shaped unicast;
            # relay one only when a party is known (NextHopRouter.cpp:44-50). The sim has one
            # primary channel, so the channel==0 part is always true.
            if packet.destination == BROADCAST:
                return
            if not (
                node.knows(packet.origin) or node.knows(packet.destination)
            ):
                return
        relay = packet.copy()
        relay.relay = True
        if not (
            self.opaque_hop_cost == "pr12459"
            and not self.should_decrement_hop_limit(rx, packet)
        ):
            relay.hop_limit -= 1
        self._cap_event_hops(relay)
        self.stats["opaque_relays"] += 1
        self.send(rx, relay)

    def _cap_event_hops(self, packet):
        """NextHopRouter::capEventRelayHops - event mode bounds what a relay may pass on."""
        cap = (
            self.profile.event_relay_hop_limit
        )  # a mesh-wide build flag, not a per-node one
        if cap is None or packet.hop_limit <= cap:
            return
        reduction = packet.hop_limit - cap
        packet.hop_start = max(0, packet.hop_start - reduction)
        packet.hop_limit = cap

    def sfpp_relay_dedupe_drop(self, rx, packet):
        """True when this relay already carried this SF++ item frame inside the window.

        Keyed by the frame's message hash and frame position, so the parts of one object are not
        conflated. The firmware analogue is a small per-node table of (hash, frame) -> last relay.
        """
        if not self.sfpp_relay_dedupe or packet.kind != "sr:item_frame":
            return False
        payload = packet.payload if isinstance(packet.payload, dict) else {}
        message_hash = payload.get("hash")
        if message_hash is None:
            return False
        key = (bytes(message_hash), int(payload.get("frame", 0)))
        state = self.sfpp_relayed.setdefault(rx, {})
        now = self.now
        for old_key, at in list(state.items()):
            if now - at >= self.sfpp_relay_dedupe_window_ms:
                del state[old_key]
        if key in state:
            self.stats["sfpp_relay_dedupe_dropped"] = (
                self.stats.get("sfpp_relay_dedupe_dropped", 0) + 1
            )
            if self.on_sfpp_relay_dedupe is not None:
                self.on_sfpp_relay_dedupe(rx, packet)
            return True
        state[key] = now
        while len(state) > self.sfpp_relay_dedupe_max:
            state.pop(next(iter(state)))
        return False

    def perhaps_rebroadcast(self, rx, packet):
        """NextHopRouter::perhapsRebroadcast. True when a relay copy was queued."""
        node = self.nodes[rx]
        exhaust = bool(
            self.nodes[rx].profile.exhaust_hops
            and self.should_exhaust_hops is not None
            and self.should_exhaust_hops(packet)
        )
        if packet.destination == rx or rx == packet.origin:
            return False
        zero_cost_relay = (
            self.zero_hop_relay == "pr12289"
            and packet.hop_limit <= 0
            and not self.should_decrement_hop_limit(rx, packet)
        )
        if packet.hop_limit <= 0 and not exhaust and not zero_cost_relay:
            return False
        if not self.is_rebroadcaster(rx, packet):
            return False
        if packet.next_hop not in (NO_NEXT_HOP_PREFERENCE, node.relay_byte):
            return False

        if self.sfpp_relay_dedupe and self.sfpp_relay_dedupe_drop(rx, packet):
            return False

        relay = packet.copy()
        relay.relay = True
        self._record_traceroute_hop(rx, relay)
        if exhaust:
            relay.hop_limit = 0
            self.stats["hops_exhausted"] += 1
        elif self.should_decrement_hop_limit(rx, packet):
            relay.hop_limit -= 1
        self._cap_event_hops(relay)

        # A directed packet gets a next hop if we know one; otherwise it floods, which is what
        # NO_NEXT_HOP_PREFERENCE means on the wire.
        relay.next_hop = (
            self.get_next_hop(rx, relay.destination, packet.relay_node)
            or NO_NEXT_HOP_PREFERENCE
        )
        if relay.next_hop != NO_NEXT_HOP_PREFERENCE:
            self.stats["next_hop_unicast"] += 1

        node.history.setdefault(
            packet.id,
            SeenRecord(packet.origin, packet.hop_limit, packet.next_hop, self.now),
        ).our_tx_hop_limit = relay.hop_limit

        self.stats["rebroadcasts_queued"] += 1
        record = {"sent": False, "event": None, "entry": None}
        entry = self.send(rx, relay, token=record)
        if entry is not None:
            # send() returns an entry only when the radio accepted the packet; a duty or queue
            # refusal is None. That is the firmware's ERRNO_OK before noteScheduled().
            node.pending[packet.id] = record
            self._repeat_note_scheduled(node, relay)
            if (
                self.firmware_relay_retx
                and relay.destination != BROADCAST
                and relay.next_hop != NO_NEXT_HOP_PREFERENCE
                and node.profile.reliable_retx
                and (relay.hop_limit > 0 or relay.want_ack)
            ):
                # NextHopRouter::sendWithNextHop: an intermediate relay of a directed packet
                # starts its own retransmission ladder, not only the originator.
                self._start_retransmission(rx, relay, NUM_INTERMEDIATE_RETX)
                self.stats["relay_retransmissions"] += 1
        return entry is not None

    # ---- traceroute (TraceRouteModule) -------------------------------------------------

    def send_traceroute(self, src, destination, length=TRACEROUTE_BASE_BYTES):
        """Start a route discovery. Each relay appends itself; the destination replies.

        The reply is what teaches: a node in the returned route learns every node beyond it.
        """
        packet = self.originate(
            src,
            TRACEROUTE_PORTNUM,
            length,
            kind="traceroute",
            destination=destination,
        )
        if packet is not None:
            packet.route = []
            if self.firmware_traceroute_response:
                packet.route_snr = []
            self.stats["traceroutes_sent"] += 1
        return packet

    def _record_traceroute_hop(self, rx, relay):
        """alterReceivedProtobuf: a relay writes itself into the route before passing it on.

        The array is picked by direction, so a reply cannot append onto the outbound leg.
        """
        if relay.route is None:
            return
        outbound = not relay.request_id
        leg = relay.route if outbound else relay.route_back
        if leg is None or len(leg) >= TRACEROUTE_MAX_HOPS:
            return
        old_size = traceroute_payload_field_size(relay) if self.origin_trace_lengths else 0
        leg.append(rx)
        snr_leg = None
        if self.firmware_traceroute_response:
            snr_leg = relay.route_snr if outbound else relay.route_back_snr
            if snr_leg is not None:
                snr_leg.append(relay.rx_snr)
        # The packet grows with every hop either leg records, which is the airtime a traceroute
        # costs; both arrays ride the same RouteDiscovery.
        recorded = len(relay.route) + len(relay.route_back or [])
        if self.origin_trace_lengths:
            length = relay.length + traceroute_payload_field_size(relay) - old_size
            if length + MESHTASTIC_HEADER_LENGTH > MAX_LORA_PAYLOAD_LEN:
                leg.pop()
                if snr_leg is not None:
                    snr_leg.pop()
                return
            relay.length = length
        else:
            relay.length = TRACEROUTE_BASE_BYTES + recorded * TRACEROUTE_BYTES_PER_HOP

    # ---- reply / trigger helpers (gap items 4, 5, 6, 9) --------------------------------

    def _reply_allowed(self, rx, kind, window_ms):
        """A per-node module reply throttle; True and stamps only when the window is clear."""
        key = (rx, kind)
        last = self.reply_timers.get(key)
        if last is not None and (self.now - last) < window_ms:
            return False
        self.reply_timers[key] = self.now
        return True

    def _nodeinfo_cache_store(self, rx, packet, key_proven):
        """Remember the last NodeInfo identity this node heard, for a direct cache answer."""
        self.nodeinfo_cache[(rx, packet.origin)] = (
            self.now,
            packet.length,
            bool(key_proven),
        )

    def _nodeinfo_direct_allowed(self, rx, requester, target):
        """TrafficManagement's per-requester / per-target / 1 s global direct-response throttle."""
        if not self._reply_allowed(rx, ("nodeinfo_direct_req", requester), 60_000.0):
            return False
        if not self._reply_allowed(rx, ("nodeinfo_direct_tgt", target), 60_000.0):
            return False
        return self._reply_allowed(rx, ("nodeinfo_direct_global", 0), 1_000.0)

    def _perhaps_nodeinfo_direct(self, rx, packet):
        """TrafficManagementModule: a non-addressee answers a NodeInfo request from cache."""
        if (
            not self.firmware_nodeinfo_direct
            or packet.portnum != NODEINFO_PORTNUM
            or not packet.want_response
            or packet.destination == BROADCAST
            or packet.destination == rx
            or packet.origin == rx
        ):
            return None
        node = self.nodes[rx]
        max_hops = 1 if node.is_router_like() else 0
        hops_away = packet.hops_taken()
        if hops_away < 0 or hops_away > max_hops:
            return None
        cached = self.nodeinfo_cache.get((rx, packet.destination))
        if cached is None:
            return None
        heard_at, length, key_proven = cached
        if not key_proven or (self.now - heard_at) >= FIRMWARE_POSITION_DEDUP_MS:
            return None
        if not self._nodeinfo_direct_allowed(rx, packet.origin, packet.destination):
            return None
        reply = self.originate(
            rx,
            NODEINFO_PORTNUM,
            length,
            kind="nodeinfo_direct",
            destination=packet.origin,
            hop_limit=0,
            request_id=packet.id,
            spoof_origin=packet.destination,
        )
        if reply is not None:
            self.stats["nodeinfo_direct_replies"] = (
                self.stats.get("nodeinfo_direct_replies", 0) + 1
            )
        return reply

    def _maybe_nodeinfo_trigger(self, rx, origin, was_known):
        """MeshService sends our NodeInfo with wantReplies on a new node, half-empty store."""
        if not self.firmware_nodeinfo_suppression or was_known or origin == rx:
            return None
        node = self.nodes[rx]
        if len(node.nodedb) * 2 >= node.max_num_nodes:
            return None
        reply = self.originate(
            rx,
            NODEINFO_PORTNUM,
            NODEINFO_TRIGGER_BYTES,
            kind="nodeinfo_trigger",
            destination=origin,
            want_response=True,
        )
        if reply is not None:
            self.stats["nodeinfo_triggers"] = self.stats.get("nodeinfo_triggers", 0) + 1
        return reply

    def notify_channel_change(self, node):
        """NodeInfoModule's channel-generation change: send NodeInfo and ask for replies."""
        self.channel_generation[node] += 1
        return self.originate(
            node,
            NODEINFO_PORTNUM,
            NODEINFO_TRIGGER_BYTES,
            kind="nodeinfo_channel_change",
            destination=BROADCAST,
            want_response=True,
        )

    def _maybe_pki_failure(self, rx, packet, force=False):
        """ReliableRouter: unknown-key encrypted packet -> PKI_UNKNOWN_PUBKEY NAK + NodeInfo."""
        if (
            not (self.firmware_pki_failure or force)
            or not packet.opaque
            or packet.destination != rx
            or packet.origin == rx
            or self.nodes[rx].knows_key(packet.origin)
        ):
            return None
        self.originate(
            rx,
            ROUTING_PORTNUM,
            routing_data_length(35) if self.firmware_lengths else ACK_PAYLOAD_BYTES,
            kind="nak",
            destination=packet.origin,
            priority=PRIORITY_ACK,
            request_id=packet.id,
            length_source="calculated" if self.firmware_lengths else None,
        )
        self.stats["pki_unknown_pubkey_naks"] = (
            self.stats.get("pki_unknown_pubkey_naks", 0) + 1
        )
        reply = self.originate(
            rx,
            NODEINFO_PORTNUM,
            NODEINFO_TRIGGER_BYTES,
            kind="pki_nodeinfo",
            destination=packet.origin,
        )
        if reply is not None:
            self.stats["pki_nodeinfo_replies"] = (
                self.stats.get("pki_nodeinfo_replies", 0) + 1
            )
        return reply

    def _perhaps_nodeinfo_reply(self, rx, packet):
        """NodeInfoModule::allocReply at the addressee of a request that set want_response."""
        if (
            packet.portnum != NODEINFO_PORTNUM
            or not packet.want_response
            or packet.destination != rx
            or packet.origin == rx
        ):
            return None
        if self.firmware_nodeinfo_suppression:
            key = (rx, packet.origin)
            last = self.nodeinfo_seen.get(key)
            self.nodeinfo_seen[key] = self.now
            if last is not None and (self.now - last) < 12 * 60 * 60 * 1000.0:
                self.stats["reply_throttled"] += 1
                return None
        if (
            self.firmware_nodeinfo_suppression or self.firmware_reply_construction
        ) and not self._reply_allowed(rx, "nodeinfo_reply", 30 * 60 * 1000.0):
            self.stats["reply_throttled"] += 1
            return None
        if self.firmware_reply_construction:
            hop_limit = self.hop_limit_for_response(rx, packet)
            want_ack = packet.want_ack
            priority = PRIORITY_RELIABLE
        else:
            hop_limit = None  # the node's observed base; cad4a451 removed the fixed 3
            want_ack = False
            priority = None
        reply = self.originate(
            rx,
            NODEINFO_PORTNUM,
            packet.length,
            kind="nodeinfo_reply",
            destination=packet.origin,
            hop_limit=hop_limit,
            want_ack=want_ack,
            priority=priority,
        )
        if reply is not None:
            self.stats["nodeinfo_replies"] = self.stats.get("nodeinfo_replies", 0) + 1
        return reply

    def _perhaps_position_reply(self, rx, packet):
        """PositionModule::allocReply at the addressee of a position request."""
        if (
            packet.portnum != POSITION_PORTNUM
            or not packet.want_response
            or packet.destination != rx
            or packet.origin == rx
        ):
            return None
        if self.firmware_reply_construction:
            if not self._reply_allowed(rx, "position_reply", 3 * 60 * 1000.0):
                self.stats["reply_throttled"] += 1
                return None
            hop_limit = self.hop_limit_for_response(rx, packet)
            want_ack = packet.want_ack
            priority = PRIORITY_RELIABLE
        else:
            hop_limit = None  # the node's observed base; cad4a451 removed the fixed 3
            want_ack = False
            priority = None
        reply = self.originate(
            rx,
            POSITION_PORTNUM,
            packet.length,
            kind="position_reply",
            destination=packet.origin,
            hop_limit=hop_limit,
            want_ack=want_ack,
            priority=priority,
        )
        if reply is not None:
            self.stats["position_replies"] = self.stats.get("position_replies", 0) + 1
        return reply

    def _perhaps_neighborinfo_reply(self, rx, packet):
        """NeighborInfoModule::allocReply, 3 min throttle."""
        if (
            packet.portnum != NEIGHBORINFO_PORTNUM
            or not packet.want_response
            or packet.destination != rx
            or packet.origin == rx
        ):
            return None
        if self.firmware_reply_construction:
            if not self._reply_allowed(rx, "neighborinfo_reply", 3 * 60 * 1000.0):
                self.stats["reply_throttled"] += 1
                return None
            hop_limit = self.hop_limit_for_response(rx, packet)
            want_ack = packet.want_ack
            priority = PRIORITY_RELIABLE
        else:
            hop_limit = None  # the node's observed base; cad4a451 removed the fixed 3
            want_ack = False
            priority = None
        reply = self.originate(
            rx,
            NEIGHBORINFO_PORTNUM,
            packet.length,
            kind="neighborinfo_reply",
            destination=packet.origin,
            hop_limit=hop_limit,
            want_ack=want_ack,
            priority=priority,
        )
        if reply is not None:
            self.stats["neighborinfo_replies"] = (
                self.stats.get("neighborinfo_replies", 0) + 1
            )
        return reply

    def _perhaps_traceroute_reply(self, rx, packet):
        """The destination answers, carrying the route the request accumulated on the way out."""
        if packet.route is None or packet.request_id or packet.destination != rx:
            return None
        if self.firmware_traceroute_response:
            if packet.destination == BROADCAST and packet.hops_taken() > 0:
                return None
            hop_limit = self.hop_limit_for_response(rx, packet)
            want_ack = packet.want_ack
            priority = PRIORITY_RELIABLE
        else:
            hop_limit = None
            want_ack = False
            priority = None
        length = packet.length + (5 if self.origin_trace_lengths else 0)
        if self.origin_trace_lengths and length + MESHTASTIC_HEADER_LENGTH > MAX_LORA_PAYLOAD_LEN:
            return None
        reply = self.originate(
            rx,
            TRACEROUTE_PORTNUM,
            length,
            kind="traceroute_reply",
            destination=packet.origin,
            request_id=packet.id,
            hop_limit=hop_limit,
            want_ack=want_ack,
            priority=priority,
        )
        if reply is not None:
            reply.route = list(packet.route)
            # The way home is recorded separately, so the forward path stays exactly what the
            # request measured however the reply is routed back.
            reply.route_back = []
            if self.firmware_traceroute_response:
                reply.route_snr = list(packet.route_snr or [])
                reply.route_back_snr = []
            self.stats["traceroute_replies"] += 1
        return reply

    def _traceroute_learn(self, rx, packet):
        """TraceRouteModule::updateNextHops on a returning reply.

        A node learns every node beyond it, from a corroborated relay only - TRANSPORT.md.
        """
        node = self.nodes[rx]
        if not node.profile.traceroute_learning or packet.route is None:
            return
        if not packet.request_id:
            return  # a request on its way out teaches nobody
        route = packet.route
        if packet.destination == rx:
            index = 0
        elif rx in route:
            index = route.index(rx) + 1
        else:
            return
        next_hop_node = route[index] if index < len(route) else packet.origin
        if next_hop_node == rx:
            return
        next_hop_byte = self.nodes[next_hop_node].relay_byte

        if node.profile.traceroute_corroboration:
            if not packet.relay_node or next_hop_byte != packet.relay_node:
                self.stats["traceroute_uncorroborated"] += 1
                return

        for target in list(route[index:]) + [packet.origin]:
            if target == rx:
                continue
            self._maybe_set_next_hop(rx, target, next_hop_byte)

    def _maybe_set_next_hop(self, rx, target, next_hop_byte):
        """maybeSetNextHop: the hot store when it holds the target, and the overflow cache always.

        A full known route is the best source there is, so it is kept even without a record.
        """
        node = self.nodes[rx]
        record = node.nodedb.get(target)
        if record is not None and record.next_hop != next_hop_byte:
            record.next_hop = next_hop_byte
            self.note_route_learned(rx, target, next_hop_byte)
            self.stats["traceroute_routes_learned"] += 1
        if node.profile.route_cache and node.cold_cache_size:
            if node.route_cache.get(target) != next_hop_byte:
                self.stats["route_cache_writes"] += 1
            node.route_cache[target] = next_hop_byte
            while len(node.route_cache) > node.cold_cache_size:
                node.route_cache.pop(next(iter(node.route_cache)))

    def hop_limit_for_response(self, rx, packet):
        """RoutingModule::getHopLimitForResponse - answer over the distance the request came.

        The hops the request used plus a margin, and a zero-hop request is answered directly.
        """
        limit = self.hop_limit_for(rx)
        hops_used = packet.hops_taken()
        if hops_used >= 0:
            if hops_used > limit:
                return hops_used
            if packet.hop_start == 0:
                return 0
            if hops_used + 2 < limit:
                return hops_used + 2
        return limit

    def _apply_hop_policy(self, radio, packet):
        """Router.cpp:483 and the Portduino zero-hop list, applied to a packet we are composing.

        Routine broadcasts only, downward only, and hop_start moves with hop_limit - TRANSPORT.md.
        """
        profile = radio.profile
        if (
            profile.adopt_hop_recommendation
            and packet.destination == BROADCAST
            and packet.portnum in VARIABLE_HOP_PORTNUMS
            and radio.required_hop < packet.hop_limit
        ):
            self._lower_hop_limit(packet, radio.required_hop)
            self.stats["hop_limit_lowered"] += 1
        if packet.portnum in profile.nohop_portnums and packet.hop_limit > 0:
            self._lower_hop_limit(packet, 0)
            self.stats["hop_limit_zeroed"] += 1

    @staticmethod
    def _lower_hop_limit(packet, limit):
        """capEventRelayHops' arithmetic: take the same amount off hop_start as off hop_limit."""
        reduction = packet.hop_limit - limit
        packet.hop_start = max(0, packet.hop_start - reduction)
        packet.hop_limit = limit

    def _perhaps_ack(self, rx, packet):
        """ReliableRouter::sendAckNak at the destination of a packet that asked to be acknowledged.

        Only a want_ack packet gets an ACK. A plain request takes the response hop limit; a
        response (request_id/reply_id set) gets a 0-hop ACK only when it came directly or by a
        known next hop - otherwise the firmware sends no ACK. This matches ReliableRouter.cpp:126-147
        and NextHopRouter.cpp:164-171 at develop bbd48f730.
        """
        node = self.nodes[rx]
        if not node.profile.reliable_retx or not packet.want_ack:
            return None
        if packet.destination != rx or packet.origin == rx:
            return None
        is_response = bool(packet.request_id or packet.reply_id)
        if is_response:
            if packet.hops_taken() != 0 and packet.next_hop == NO_NEXT_HOP_PREFERENCE:
                return None
            hop_limit = 0
        else:
            hop_limit = self.hop_limit_for_response(rx, packet)
        proof = self.firmware_pki_failure and node.knows_key(packet.origin)
        ack_length = ACK_PAYLOAD_BYTES + (ACK_PROOF_BYTES if proof else 0)
        fallback = False
        if self.firmware_lengths:
            # Only out-of-range channel indices can be recognised as unavailable here.
            invalid_channel = not 0 <= packet.channel < 8
            fallback = invalid_channel and node.knows_key(packet.origin)
            if invalid_channel and not fallback:
                return None
            ack_length = routing_data_length(proof=proof, pki=fallback)
        ack = self.originate(
            rx,
            ROUTING_PORTNUM,
            ack_length,
            kind="ack",
            hop_limit=hop_limit,
            destination=packet.origin,
            priority=PRIORITY_ACK,
            request_id=packet.id,
            pki=fallback,
            invisible=fallback and self.transactions is not None,
            channel=packet.channel if self.firmware_lengths and not fallback else 0,
            length_source="calculated" if self.firmware_lengths else None,
        )
        if ack is not None:
            self.stats["acks_sent"] += 1
        return ack

    def _sniff_ack_or_reply(self, rx, packet):
        """NextHopRouter::sniffReceived - learn a route from a delivery that demonstrably worked.

        Two gates: it must have carried the original, and its byte must resolve to one node.
        """
        if self.transactions is not None and packet.portnum == ROUTING_PORTNUM:
            self.transactions.routing(rx, packet)
        if not self.nodes[rx].profile.next_hop_routing or not packet.is_ack_or_reply():
            return
        node = self.nodes[rx]
        original = node.history.get(packet.request_id or packet.reply_id)
        if original is not None:
            we_were_relayer = original.was_relayer(node.relay_byte)
            already_relayer = original.was_relayer(packet.relay_node)
            sole_relayer = original.relayed_by == [node.relay_byte]
            if (we_were_relayer and already_relayer) or (
                packet.hops_taken() == 0 and sole_relayer
            ):
                resolved = self.resolve_unique_last_byte(rx, packet.relay_node)
                if resolved is not None:
                    self.note_heard(rx, packet.origin).next_hop = packet.relay_node
                    self.note_route_learned(rx, packet.origin, packet.relay_node)
                    self.stats["next_hop_learned"] += 1

        if packet.destination == rx and packet.request_id:
            # The route we used is working, so refresh it without creating health for a route we
            # never learned, and stop retransmitting - which is the point of having asked.
            self.note_route_success(rx, packet.origin)
            if packet.portnum == ROUTING_PORTNUM:
                self.stats["acks_delivered"] += 1
            # Often already stopped: overhearing our own packet relayed is an implicit ACK, and it
            # usually beats the real one back.
            self._stop_retransmission(rx, packet.request_id)

        if packet.destination != rx:
            self._cancel_sending(rx, packet.request_id)
            self._stop_retransmission(rx, packet.request_id)

    # ---- reliable delivery (ReliableRouter, NextHopRouter::doRetransmissions) ----------

    def enable_transactions(self):
        if self.transactions is None:
            self.transactions = Transactions()

    def _start_retransmission(self, node, packet, attempts):
        if not self.nodes[node].profile.reliable_retx:
            return
        self.nodes[node].reliable[packet.id] = {
            "packet": packet,
            "left": attempts - 1,
            "initial": attempts - 1,
            "token": self.at(
                self.now + self.retransmission_msec(node, packet),
                lambda: self._do_retransmission(node, packet.id),
            ),
        }

    def _stop_retransmission(self, node, packet_id):
        record = self.nodes[node].reliable.pop(packet_id, None)
        if record is not None:
            self.cancel(record["token"])
        return record is not None

    def _do_retransmission(self, node, packet_id):
        radio = self.nodes[node]
        record = radio.reliable.get(packet_id)
        if record is None:
            return
        packet = record["packet"]
        if record["left"] <= 0:
            radio.reliable.pop(packet_id, None)
            self.stats["reliable_failures"] += 1
            if self.transactions is not None:
                self.transactions.exhausted(node, packet_id)
            return
        if self.retry_defer_queued == "firmware" and any(
            e.packet.id == packet_id and e.packet.origin == packet.origin
            for e in radio.queue
        ):
            # NextHopRouter::doRetransmissions: original still queued, defer the timer.
            record["token"] = self.at(
                self.now + self.retransmission_msec(node, packet),
                lambda: self._do_retransmission(node, packet_id),
            )
            return

        retry = packet.copy()
        attempt = record["initial"] - record["left"] + 1
        if radio.profile.coding_rate_ladder:
            # Branch `CRCRRCRRR`: a retry that already failed should not go out identical.
            # Keyed by (from, id), so every copy of one retransmission picks the same rate.
            retry.coding_rate = self._ladder_coding_rate(attempt)
        if packet.destination != BROADCAST and record["left"] == 1:
            # Last directed try. The route has not worked; record the failure, clear it, and let
            # this attempt flood, which is the only thing left that can still deliver.
            self._fall_back_to_flooding(node, packet, retry)
        elif (
            packet.destination != BROADCAST
            and radio.profile.early_flood_on_unverified
            and retry.next_hop != NO_NEXT_HOP_PREFERENCE
            and not self.route_is_verified(node, packet.destination)
        ):
            # M4, in no release: an unproven route gets no second directed attempt, so flooding
            # starts one retry sooner. TRANSPORT.md.
            self._fall_back_to_flooding(node, packet, retry)
            self.stats["early_floods"] += 1
        record["left"] -= 1
        self.stats["reliable_retx"] += 1
        self.send(node, retry)
        record["token"] = self.at(
            self.now + self.retransmission_msec(node, packet),
            lambda: self._do_retransmission(node, packet_id),
        )

    def _fall_back_to_flooding(self, node, packet, retry):
        """Clear the route in the packet, in the hot store, and in the health table, then flood."""
        self.note_route_failure(node, packet.destination)
        dest_record = self.nodes[node].nodedb.get(packet.destination)
        if dest_record is not None:
            dest_record.next_hop = NO_NEXT_HOP_PREFERENCE
        retry.next_hop = NO_NEXT_HOP_PREFERENCE
        self.stats["next_hop_fallbacks"] += 1

    # --- choosing per link, from what the node itself heard ---------------------------------------
    #
    # Both policies decide from NodeRecord.rssi, never from self.rssi: the link matrix is the
    # observer's and no node can read it. That also makes each proposal stand alone - a node with
    # nothing heard yet falls back to the profile's own coding rate and full power, which is the
    # 2.8 default, so neither arm has to be crossed with traceroutes or next-hop learning to say
    # something.

    def _known_margin(self, node, destination):
        """dB over sensitivity for the link this packet will actually use, as the sender sees it.

        For an addressed packet that is the destination's own record. For a broadcast it is the
        weakest direct neighbour, because a broadcast is only as good as the peer it loses first.
        Returns None when the node has heard nothing it can decide from.
        """
        radio = self.nodes[node]
        sensitivity = _phy().effective_sensitivity(self.conf)
        if destination != BROADCAST:
            record = radio.nodedb.get(destination)
            if record is None or record.rssi is None:
                return None
            return record.rssi - sensitivity
        heard = [
            record.rssi - sensitivity
            for record in radio.nodedb.values()
            if record.rssi is not None and record.hops_away == 0
        ]
        return min(heard) if heard else None

    def _var_coding_rate(self, node, destination):
        """A coding rate for this packet, or None to keep the preset's.

        One step toward the fast end where the link has margin to spend, one step toward the slow end
        where it does not. A step rather than a jump for the reason the retry ladder takes one: 4/8
        is nearly half again the airtime of 4/5, and a policy that reaches for it on a link two dB
        short of comfortable spends that on every packet.

        Which direction is available depends on the preset. Read off MeshRadio.h rather than
        assumed: 4/5 on SHORT_TURBO, SHORT_FAST, SHORT_SLOW, MEDIUM_FAST, MEDIUM_SLOW, MEDIUM_TURBO,
        LITE_FAST, LITE_SLOW and TINY_FAST; 4/6 on NARROW_FAST, NARROW_SLOW and TINY_SLOW; 4/8 on
        LONG_TURBO, LONG_MODERATE and LONG_SLOW. So a 4/5 preset can only buy redundancy here and a
        4/8 one can only save airtime, while the three 4/6 presets are the only ones with room both
        ways - which makes them where this proposal is actually decided. A step that lands back on
        the preset's own rate is counted as no decision rather than as one, because a run must not
        read as having changed something it did not.
        """
        margin = self._known_margin(node, destination)
        if margin is None:
            self.stats["cr_var_no_basis"] += 1
            return None
        base = self.conf.current_preset["cr"]
        if margin >= self.coding_rate_var_margin_db:
            target = max(CODING_RATE_FASTEST, base - 1)
        else:
            target = min(CODING_RATE_SLOWEST, base + 1)
        if target == base:
            self.stats["cr_var_preset"] += 1
            return None
        self.stats["cr_var_faster" if target < base else "cr_var_slower"] += 1
        return target

    def _var_tx_power_delta(self, node, destination):
        """dB to come down by, never up: the configured power is the ceiling a region allows.

        Addressed packets only, unless a run asks otherwise. A per-link policy needs a link, and a
        broadcast has none: the best a sender can do is size it to the weakest neighbour it has
        *heard*, which is not the weakest neighbour it has. Measured at 24 nodes over an hour that
        costs text reach 0.532 -> 0.079, every reduction pinned at the cap, because the peers a node
        has not heard yet are exactly the ones it then stops reaching. Kept as an arm rather than
        deleted - it is the honest measurement of the aggressive reading - but never the default.
        """
        if destination == BROADCAST and not self.tx_power_var_broadcast:
            self.stats["tx_power_var_broadcast_kept"] += 1
            return 0.0
        margin = self._known_margin(node, destination)
        if margin is None:
            self.stats["tx_power_var_no_basis"] += 1
            return 0.0
        spare = margin - self.tx_power_var_headroom_db
        if spare < TX_POWER_VAR_STEP_DB:
            return 0.0
        delta = -min(TX_POWER_VAR_MAX_DB, TX_POWER_VAR_STEP_DB * int(spare / TX_POWER_VAR_STEP_DB))
        self.stats["tx_power_var_reduced"] += 1
        self.stats["tx_power_var_db_saved"] += -delta
        return float(delta)

    def _ladder_coding_rate(self, attempt):
        """`if (retransmissionAttempt >= 2) return 8;` else base + 1 on the first retry."""
        base = self.conf.current_preset["cr"]
        if attempt >= 2:
            return 8
        if attempt == 1:
            return min(8, base + 1)
        return base

    def start_hop_scaling(self, first_roll_ms=None):
        """Arm the hourly roll and the 5-minute congestion ticks on every node with the module.

        Offset per node, since nothing synchronises boot times. The gate is sampled every
        HOP_TICK_SEC and the recommendation is applied only while congested; a quiet mesh hands a
        hop back one per roll rather than jumping to HOP_MAX (HopScalingModule.cpp:415-451).
        """
        hour = 3600_000.0
        tick = HOP_TICK_SEC * 1000.0
        for node in self.nodes:
            if node.hop_scaling is None:
                continue
            start = (
                self.rng.uniform(0, hour) if first_roll_ms is None else first_roll_ms
            )

            def congestion(index=node.index, at=start):
                target = self.nodes[index]
                if target.hop_scaling is None:
                    return
                target.hop_scaling.update_congestion(
                    target.channel_utilization_percent(self.now)
                )
                self.stats["hop_congestion_ticks"] += 1
                self.at(self.now + tick, congestion)

            def roll(index=node.index, at=start):
                target = self.nodes[index]
                if target.hop_scaling is None:
                    return
                hs = target.hop_scaling
                hs.roll_hour()
                self.stats["hop_rolls"] += 1
                if not hs.congested:
                    self.stats["hop_unthrottled_rolls"] += 1
                    if target.required_hop < HopScaling.MAX_HOP:
                        target.required_hop += 1
                else:
                    self.stats["hop_congested_rolls"] += 1
                    suggested = (
                        hs.last_suggested_hop
                        if hs.rolls > 0 and hs.entries
                        else HopScaling.MAX_HOP
                    )
                    target.required_hop = max(
                        suggested, ROLE_HOP_FLOOR.get(target.role, 0)
                    )
                self.stats["hop_dropped_full"] = sum(
                    n.hop_scaling.dropped_full
                    for n in self.nodes
                    if n.hop_scaling is not None
                )
                self.at(self.now + hour, roll)

            self.at(start, congestion)
            self.at(start, roll)

    def start_adaptive_trace(self, interval_ms=1800_000.0, generator=None):
        """Sample every adaptive quantity per node on a timer, and keep the series.

        A prerequisite for reading these results, not a follow-up to them - TRANSPORT.md.
        """
        self.adaptive_trace = []

        def sample():
            hour = self.now / 3600_000.0
            for node in self.nodes:
                row = {
                    "hours": round(hour, 3),
                    "node": node.index,
                    "required_hop": node.required_hop,
                    "hop_limit": self.hop_limit_for(node.index),
                    "neighbours": node.direct_neighbours,
                    "known": len(node.nodedb),
                    "online_seen": node.num_online(self.now),
                    "channel_util": round(
                        node.channel_utilization_percent(self.now), 2
                    ),
                }
                if node.hop_scaling is not None:
                    row["suggested_hop"] = node.hop_scaling.last_suggested_hop
                    row["entries"] = len(node.hop_scaling.entries)
                    row["sampling_denominator"] = node.hop_scaling.sampling_denominator
                if generator is not None:
                    row["congestion"] = round(generator.node_congestion(node.index), 3)
                self.adaptive_trace.append(row)
            self.at(self.now + interval_ms, sample)

        self.at(0.0, sample)

    def hop_report(self, index):
        """Truth, observation and estimate side by side for one node.

        All three indexed by `hops_away`, where a direct neighbour is zero - TRANSPORT.md.
        """
        node = self.nodes[index]
        truth = [0] * (HopScaling.MAX_HOP + 1)
        for peer, hops in self.hops_from([index]).items():
            if peer != index and 0 < hops <= HopScaling.MAX_HOP + 1:
                truth[hops - 1] += 1
        observed = [0] * (HopScaling.MAX_HOP + 1)
        for hops in node.observed_hops.values():
            observed[min(hops, HopScaling.MAX_HOP)] += 1
        report = {
            "node": index,
            "truth": truth,
            "truth_total": sum(truth),
            "observed": observed,
            "observed_total": sum(observed),
        }
        if node.hop_scaling is not None:
            module = node.hop_scaling
            report.update(
                {
                    "estimated": list(module.last_scaled_per_hop),
                    "estimated_total": module.last_total * module.filtering_denominator,
                    "entries": len(module.entries),
                    "sampling_denominator": module.sampling_denominator,
                    "filtering_denominator": module.filtering_denominator,
                    "suggested_hop": module.last_suggested_hop,
                    "rolls": module.rolls,
                    "dropped_full": module.dropped_full,
                }
            )
        return report

    def _set_airtime_window(self):
        """How far back an overlap scan looks: one maximum-length frame at this preset, plus a fifth.

        Derived, because the span across presets is two orders of magnitude - TRANSPORT.md.
        """
        self.max_airtime_ms = self.airtime_ms(MAX_PAYLOAD_BYTES) * 1.2

    def _prune(self):
        """Keep the transmission list bounded; nothing this old can overlap anything new."""
        if len(self.transmissions) < 4000:
            return
        cutoff = self.now - self.max_airtime_ms
        if self.prune_overlap == "firmware":
            inflight = [t.start for t in self.transmissions if t.end > self.now]
            if inflight:
                cutoff = min(inflight)
            self.transmissions = [t for t in self.transmissions if t.end > cutoff]
            return
        self.transmissions = [t for t in self.transmissions if t.start > cutoff]

    def hop_limit_for(self, node):
        """This node's configured hop limit. Operators do not all set 3."""
        return self.node_hop_limit[node] if self.node_hop_limit else self.hop_limit

    def _periodic_polite(self, radio, portnum):
        """The firmware's polite/impolite choice for a periodic module.

        NodeInfo is the one impolite originator (40%), position and telemetry are impolite only
        for the reporting roles, and neighbour-info is polite. A position/telemetry request or
        reply is phone traffic, not a periodic module send, and is not gated.
        """
        if portnum == NODEINFO_PORTNUM:
            return False
        if portnum == POSITION_PORTNUM:
            return radio.role not in ("TRACKER", "TAK_TRACKER")
        if portnum == TELEMETRY_PORTNUM:
            # DeviceTelemetry is impolite for SENSOR, ROUTER and ROUTER_LATE.
            return radio.role not in ("SENSOR", ROUTER, ROUTER_LATE)
        return True

    def _dynamic_coding_rate(self, node, packet):
        """DCR: the vendored scorer, with a mesh adapter for the packet and node it expects."""
        if not getattr(self.conf, "DCR_ENABLED", False):
            return None
        from types import SimpleNamespace

        from lib.dcr import choose_dynamic_coding_rate

        by_cr = self._dcr_airtime.setdefault(node.index, {})
        node_view = SimpleNamespace(
            conf=self.conf,
            channel_utilization_percent=lambda: node.channel_utilization_percent(self.now),
            transmitter=SimpleNamespace(queue=node.queue),
            dcrAirtimeByCr=by_cr,
            txAirUtilization=float(sum(node.tx_ring)),
        )
        base = self.conf.current_preset["cr"]
        packet_view = SimpleNamespace(
            isAck=packet.portnum == ROUTING_PORTNUM,
            maxRetransmissions=0,
            retransmissions=0,
            txNodeId=node.index,
            origTxNodeId=node.index,
            hopLimit=packet.hop_limit,
            destId=packet.destination,
            cr=packet.coding_rate or base,
            airtime_for_cr=lambda cr: self.airtime_ms(packet.length, cr),
        )
        decision = choose_dynamic_coding_rate(node_view, packet_view)
        if decision.cr != base:
            self.stats["dcr_changed"] += 1
        if decision.cr == 8:
            by_cr[8] = by_cr.get(8, 0.0) + self.airtime_ms(packet.length, decision.cr)
        return decision.cr if decision.cr != base else None

    def _dynamic_tx_power(self, node, packet, destination):
        """DTP: lower power on a strong addressed link, never above the configured ceiling."""
        conf = self.conf
        if not getattr(conf, "DTP_ENABLED", False) or destination == BROADCAST:
            return 0.0
        margin = self._known_margin(node, destination)
        if margin is None:
            return 0.0
        if margin >= conf.DTP_VERY_STRONG_LINK_MARGIN_DB:
            drop = 6
        elif margin >= conf.DTP_STRONG_LINK_MARGIN_DB:
            drop = 3
        else:
            return 0.0
        drop = min(drop, int(conf.DTP_MAX_POWER_DROP_DB))
        step = max(1, int(conf.DTP_POWER_STEP_DB))
        drop = (drop // step) * step
        if conf.DTP_MIN_TX_POWER_DBM is not None:
            drop = min(drop, max(0, int(conf.PTX) - int(conf.DTP_MIN_TX_POWER_DBM)))
        return float(-drop)

    def _static_noise(self, node, when):
        """NOISE_SIGMA_DB / NOISE_TAU_MSEC as a per-node, time-coherent floor offset."""
        conf = self.conf
        sigma = float(getattr(conf, "NOISE_SIGMA_DB", 0.0) or 0.0)
        if sigma <= 0:
            return 0.0
        tau = max(1.0, float(getattr(conf, "NOISE_TAU_MSEC", 60_000.0) or 60_000.0))
        bucket = int(when / tau)
        key = (node, bucket)
        value = self._static_noise_cache.get(key)
        if value is None:
            value = random.Random(
                f"{conf.SEED}:{node}:{bucket}:static-noise"
            ).gauss(0.0, sigma)
            self._static_noise_cache[key] = value
        return value

    def node_origin_class(self, node):
        """The origin class of a packet composed by this node: hidden, no_bit or in_world."""
        if node in getattr(self, "hidden_nodes", ()):
            return "hidden"
        return "no_bit" if node in self.no_bit_nodes else "in_world"

    def originate(
        self,
        node,
        portnum,
        length,
        kind=None,
        payload=None,
        hop_limit=None,
        destination=BROADCAST,
        want_ack=False,
        want_response=False,
        priority=None,
        request_id=0,
        reply_id=0,
        opaque=False,
        pki=False,
        assume_key=False,
        aead_channel=False,
        position_interval_s=None,
        periodic_interval_s=None,
        spoof_origin=None,
        gate_retry=False,
        channel=0,
        preset=None,
        no_lora=False,
        skip_hop_policy=False,
        proxy=False,
        tail=False,
        synthetic=False,
        origin_class=None,
        source_ref=None,
        replay_row=None,
        position_key=None,
        position_change_share=None,
        invisible=False,
        refusal=None,
        prepare_object=None,
        length_source=None,
    ):
        """Inject a packet from a node's application layer, as if it had composed it.

        Router::send, plus what `assume_key` and `pki` mean here - TRANSPORT.md.
        """
        if position_change_share is not None:
            try:
                share = float(position_change_share)
            except (TypeError, ValueError):
                raise ValueError(
                    f"position_change_share must be a number in 0..1, not {position_change_share!r}"
                )
            if not math.isfinite(share) or not 0.0 <= share <= 1.0:
                raise ValueError(
                    f"position_change_share must be in 0..1, not {position_change_share!r}"
                )
            position_change_share = share
        # A retry owns the one pending send for this (node, kind). Pop it before any early
        # return so the module is free to schedule again if this attempt is refused; keep the
        # first refusal time so a successful delayed send can report its wait.
        if (self.position_truth == "common" and not gate_retry and portnum == POSITION_PORTNUM
                and kind == "position"):
            self._advance_position_truth(node, position_key, position_change_share)
        refused_at = None
        if gate_retry:
            refused_at = self._gate_retry_pending.pop((node, kind), None)
            if self.observe_gate_retry:
                self.stats["retry_attempts"] += 1
        def _refuse(reason):
            if refusal is not None:
                refusal["reason"] = reason
            return None

        radio = self.nodes[node]
        if not radio.online:
            # The radio is off, so nothing is composed. Returning a packet anyway would let the
            # caller register a message that never existed.
            self.stats["sends_while_offline"] += 1
            return _refuse("offline")
        if (
            pki
            and destination != BROADCAST
            and not assume_key
            and not radio.knows_key(destination)
        ):
            self.stats["dm_blocked_no_key"] += 1
            return _refuse("dm_no_key")
        if not self._duty_allows(node):
            self.stats["duty_blocked_sends"] += 1
            self.duty_blocked_by_node[node] += 1
            return _refuse("duty")
        # The firmware keeps one pending send per module: a later periodic occurrence while a
        # refused send is waiting is dropped, not queued behind it.
        if (
            not gate_retry
            and getattr(self.conf, "CHANNEL_UTIL_TX_GATE_ENABLED", True)
            and (node, kind) in self._gate_retry_pending
        ):
            self.stats["firmware_gate_coalesced_sends"] += 1
            return _refuse("coalesced")
        if (
            getattr(self.conf, "CHANNEL_UTIL_TX_GATE_ENABLED", True)
            and kind not in ("position_request", "position_reply", "telemetry_reply")
            and portnum
            in (
                POSITION_PORTNUM,
                NODEINFO_PORTNUM,
                TELEMETRY_PORTNUM,
                NEIGHBORINFO_PORTNUM,
            )
        ):
            allowed, _reason = UG.check(
                self,
                node,
                self._periodic_polite(radio, portnum),
                # PositionModule.cpp:585 tests channel utilisation only; the other periodic
                # modules test last-hour TX against half the duty cycle as well.
                air=(portnum != POSITION_PORTNUM),
            )
            if not allowed:
                # A refused position/telemetry send is retried at the module's own tick with the
                # send stamp unchanged; NodeInfo waits a full interval. The attempt counters
                # include every retry; the occurrence counter is the distinct send the gate
                # refused, which is the denominator the smoke A/B reports.
                self.stats["channel_util_blocked_sends"] += 1
                self.stats["firmware_gate_blocked_sends"] += 1
                if not gate_retry:
                    self.stats["firmware_gate_refused_occurrences"] += 1
                retry_ms = PERIODIC_GATE_RETRY_MS.get(kind)
                if retry_ms is not None:
                    first = refused_at if gate_retry and refused_at is not None else self.now
                    self._gate_retry_pending[(node, kind)] = first
                    self.at(
                        self.now + retry_ms,
                        lambda: self.originate(
                            node,
                            portnum,
                            length,
                            kind=kind,
                            payload=payload,
                            hop_limit=hop_limit,
                            destination=destination,
                            want_ack=want_ack,
                            want_response=want_response,
                            priority=priority,
                            request_id=request_id,
                            reply_id=reply_id,
                            opaque=opaque,
                            pki=pki,
                            assume_key=assume_key,
                            aead_channel=aead_channel,
                            position_interval_s=position_interval_s,
                            spoof_origin=spoof_origin,
                            gate_retry=True,
                            skip_hop_policy=skip_hop_policy,
                            proxy=proxy,
                            tail=tail,
                            synthetic=synthetic,
                            origin_class=origin_class,
                            source_ref=source_ref,
                            replay_row=replay_row,
                            position_key=position_key,
                            position_change_share=position_change_share,
                            invisible=invisible,
                            no_lora=no_lora,
                            channel=channel,
                            preset=preset,
                            periodic_interval_s=periodic_interval_s,
                            refusal=refusal,
                        ),
                    )
                return _refuse("gate")
        if (
            self.firmware_position_floor
            and not self._priming_active
            and portnum == POSITION_PORTNUM
            and kind == "position"
            and position_interval_s is not None
        ):
            fingerprint = position_fingerprint(radio.x, radio.y)
            unchanged = radio.position_sent_fp == fingerprint
            interval_s = float(position_interval_s)
            if unchanged and radio.role != "LOST_AND_FOUND":
                interval_s = max(interval_s, FIRMWARE_POSITION_FLOOR_S)
            if (
                radio.position_sent_at is not None
                and (self.now - radio.position_sent_at) < interval_s * 1000.0
            ):
                self.stats["position_floor_suppressed"] += 1
                return _refuse("position_floor")
        if priority is None:
            # MeshPacketQueue.cpp:43-67 fixPriority: an UNSET client packet becomes RELIABLE when
            # it asks for an ACK, then text/admin are raised to HIGH, a response to RESPONSE, and
            # a request that wants a response to RELIABLE. The app sends text with UNSET (Android
            # CommandSenderImpl.sendNow), so this is the priority a real text queues at.
            priority = PRIORITY_RELIABLE if want_ack else PRIORITY_DEFAULT
            if portnum == ROUTING_PORTNUM:
                priority = PRIORITY_ACK
            elif portnum in TEXT_PORTNUMS or portnum == ADMIN_PORTNUM:
                priority = PRIORITY_HIGH
            elif request_id:
                priority = PRIORITY_RESPONSE
        signed = False
        # Router.cpp:1246-1264 at d0f409678: only a policy other than COMPATIBLE signs, never on an
        # AES-CCM channel, and a unicast only for NodeInfo/position (a licensed unicast is not
        # modelled). The 168-byte body cap leaves room for this signature.
        signable_destination = destination == BROADCAST or portnum in (
            NODEINFO_PORTNUM,
            3,  # POSITION_APP
            35,  # STORE_FORWARD_PLUSPLUS_APP: the archive protocol's addressed frames sign too
        )
        if (
            radio.profile.signing
            and radio.signature_policy != SIGNATURE_POLICY_COMPATIBLE
            and not pki
            and not aead_channel
            and signable_destination
            and portnum != TRACEROUTE_PORTNUM
        ):
            if signed_data_fits(length):
                signed = True
                length += XEDDSA_SIGNATURE_FIELD_BYTES
                self.stats["packets_signed"] += 1
            else:
                self.stats["packets_too_large_to_sign"] += 1
                # Router::perhapsEncode: Strict refuses a broadcast it cannot sign. A too-large
                # unicast is still sent unsigned, and Balanced sends both unsigned.
                if (
                    radio.signature_policy == SIGNATURE_POLICY_STRICT
                    and destination == BROADCAST
                ):
                    self.stats["packets_refused_too_large_strict"] += 1
                    return _refuse("signature_size")
        packet = Packet(
            self.new_packet_id(),
            node,
            portnum,
            length,
            hop_limit=self.hop_limit_for(node) if hop_limit is None else hop_limit,
            kind=kind,
            payload=payload,
            destination=destination,
            priority=priority,
            want_ack=want_ack,
            want_response=want_response,
            request_id=request_id,
            reply_id=reply_id,
            opaque=opaque,
            aead_channel=aead_channel,
        )
        packet.no_lora = bool(no_lora)
        packet.proxy = bool(proxy)
        packet.tail = bool(tail)
        packet.synthetic = bool(synthetic)
        packet.invisible = bool(invisible)
        packet.channel = int(channel or 0)
        packet.preset = preset
        packet.composer = node
        packet.source_ref = source_ref
        packet.replay_row = replay_row
        packet.position_key = position_key
        packet.position_change_share = position_change_share
        packet.relay = False
        if invisible:
            packet.origin_class = "invisible"
        elif origin_class is not None:
            packet.origin_class = origin_class
        elif proxy:
            packet.origin_class = "proxy"
        elif tail:
            packet.origin_class = "tail"
        elif synthetic:
            packet.origin_class = "synthetic"
        else:
            packet.origin_class = self.node_origin_class(node)
        if portnum == POSITION_PORTNUM:
            packet.position_cell = self._position_cell_for(
                node, packet.id, position_key, position_change_share
            )
            if self.position_truth == "common":
                packet.fix_ms = self.now
        if spoof_origin is not None:
            packet.origin = spoof_origin
        if not skip_hop_policy:
            self._apply_hop_policy(radio, packet)
        chosen_cr = self._dynamic_coding_rate(radio, packet)
        if chosen_cr is not None:
            packet.coding_rate = chosen_cr
        power_delta = self._dynamic_tx_power(node, packet, destination)
        if power_delta:
            packet.tx_power_delta = power_delta
        packet.xeddsa_signed = signed
        packet.pki_encrypted = bool(pki) and destination != BROADCAST
        # Per-link choices, each independent of the other and of everything else: a node with
        # nothing heard yet keeps the preset's coding rate and its configured power.
        if radio.profile.coding_rate_var:
            chosen = self._var_coding_rate(node, destination)
            if chosen is not None:
                packet.coding_rate = chosen
        if radio.profile.tx_power_var:
            packet.tx_power_delta = self._var_tx_power_delta(node, destination)
        packet.relay_node = radio.relay_byte
        packet.next_hop = (
            self.get_next_hop(node, destination, packet.relay_node)
            or NO_NEXT_HOP_PREFERENCE
        )
        if packet.next_hop != NO_NEXT_HOP_PREFERENCE:
            self.stats["next_hop_unicast"] += 1
        if self.length_sources is not None:
            self.length_sources[packet.id] = length_source or self.current_length_source or "fallback"
        if prepare_object is not None:
            prepare_object(packet)
        if self.transactions is not None:
            self.transactions.originated(packet, self.now)
        own = SeenRecord(node, packet.hop_limit, packet.next_hop, self.now)
        own.note_relayer(radio.relay_byte)
        radio.remember(packet.id, own)
        if want_ack:
            self._start_retransmission(
                node,
                packet,
                (
                    radio.profile.broadcast_attempts
                    if destination == BROADCAST
                    else radio.profile.unicast_attempts
                ),
            )
        sent = self.send(node, packet)
        if sent is not None:
            self._note_periodic_send(
                node,
                kind,
                packet,
                gate_retry,
                refused_at,
                position_interval_s,
                periodic_interval_s,
            )
        if (
            sent is not None
            and (self.firmware_position_floor or self._priming_active)
            and portnum == POSITION_PORTNUM
            and kind == "position"
        ):
            radio.position_sent_at = self.now
            radio.position_sent_fp = position_fingerprint(radio.x, radio.y)
        if refusal is not None:
            refusal["reason"] = None
        if self.on_originate is not None:
            self.on_originate(node, packet)
        return packet

    def _note_periodic_send(
        self,
        node,
        kind,
        packet,
        gate_retry,
        refused_at,
        position_interval_s,
        periodic_interval_s,
    ):
        """Tally the gate-retry spacing error. Output only; no decision reads these counters."""
        if not self.observe_gate_retry or kind not in ("position", "telemetry"):
            return
        key = (node, kind)
        if gate_retry:
            self.stats["delayed_sends"] += 1
            if refused_at is not None:
                wait_s = (self.now - refused_at) / 1000.0
                if wait_s > self.stats["max_retry_wait_s"]:
                    self.stats["max_retry_wait_s"] = wait_s
            self._last_periodic_send[key] = (self.now, True)
            return
        previous = self._last_periodic_send.get(key)
        interval_s = position_interval_s if kind == "position" else periodic_interval_s
        if (
            previous is not None
            and previous[1]
            and interval_s is not None
            and (self.now - previous[0]) < float(interval_s) * 1000.0
        ):
            self.stats["delayed_then_close_sends"] += 1
            self.stats["delayed_then_close_bytes"] += packet.length
            self.stats["delayed_then_close_airtime_ms"] += self.airtime_ms(
                packet.length, packet.coding_rate
            )
        self._last_periodic_send[key] = (self.now, False)


def assign_platforms(node_count, platform_mix, rng):
    """Draw a board for every node from a named mix.

    Drawn, not striped: a mesh whose one STM32WL is the bridge is what striping never makes.
    """
    if platform_mix in PLATFORM_HOT_STORE:
        return [platform_mix] * node_count  # a single-board mesh, named directly
    if platform_mix not in PLATFORM_MIXES:
        raise ValueError(f"unknown platform mix {platform_mix!r}")
    weights = PLATFORM_MIXES[platform_mix]
    names = sorted(weights)
    return rng.choices(names, weights=[weights[n] for n in names], k=node_count)


def assign_sitings(node_count, siting_mix, rng):
    """Draw a siting for every node from a named mix, or name one siting for the whole mesh.

    Drawn, not striped, for the reason assign_platforms is.
    """
    if siting_mix in SITINGS:
        return [siting_mix] * node_count
    if siting_mix not in SITING_MIXES:
        raise ValueError(f"unknown siting mix {siting_mix!r}")
    weights = SITING_MIXES[siting_mix]
    names = sorted(weights)
    return rng.choices(names, weights=[weights[n] for n in names], k=node_count)


def assign_amplifiers(node_count, amplifier_mix, rng):
    """Draw an amplifier for every node from a named mix, or name one for the whole mesh."""
    if amplifier_mix in AMPLIFIERS:
        return [AMPLIFIERS[amplifier_mix]] * node_count
    if amplifier_mix not in AMPLIFIER_MIXES:
        raise ValueError(f"unknown amplifier mix {amplifier_mix!r}")
    weights = AMPLIFIER_MIXES[amplifier_mix]
    names = sorted(weights)
    drawn = rng.choices(names, weights=[weights[n] for n in names], k=node_count)
    return [AMPLIFIERS[n] for n in drawn]


def _hop_distribution(role, cls):
    """One row's effective hop_start distribution, plus the sample size and its source."""
    cls = HOP_START_CLASS.get(cls, cls)
    if (role, cls) in OBSERVED_HOP_START_MATRIX:
        n, values = OBSERVED_HOP_START_MATRIX[(role, cls)]
        source = "row"
    else:
        # A missing role/class cell falls back to the role's pooled rows, then the class's pooled
        # rows, then the whole matrix. The report names which one was used.
        candidates = [
            (n, values)
            for (r, c), (n, values) in OBSERVED_HOP_START_MATRIX.items()
            if r == role
        ]
        source = "role-pooled"
        if not candidates:
            candidates = [
                (n, values)
                for (r, c), (n, values) in OBSERVED_HOP_START_MATRIX.items()
                if c == cls
            ]
            source = "class-pooled"
        if not candidates:
            candidates = list(OBSERVED_HOP_START_MATRIX.values())
            source = "matrix-pooled"
        n = sum(item[0] for item in candidates)
        values = {}
        for count, row in candidates:
            for hs, share in row.items():
                values[hs] = values.get(hs, 0.0) + share * count
    if cls != "neighborinfo":
        values = {hs: share for hs, share in values.items() if hs >= 3}
    if not values:
        values = {7: 1.0}
    total = sum(values.values())
    values = {hs: share / total for hs, share in values.items()}
    confidence = "high" if n >= 100 else ("medium" if n >= 30 else "low")
    return values, n, source, confidence


def _assign_configured_hop_base(mesh, node_count):
    """A deterministic per-node configured hop limit (config.lora.hop_limit), 3-7.

    The base is inferred from the per-node maximum hop_start in the hearings (scaling only
    lowers), by role. HopScaling then lowers the affected broadcasts; text and directed traffic
    keep this base. The role x class matrix is the validation target.
    """
    roles = sorted({node.role for node in mesh.nodes})
    fallback = OBSERVED_CONFIGURED_HOP_BASE[CLIENT]
    mesh.node_hop_limit = [3] * node_count
    mesh.configured_hop_base_setup = {
        "target_nodes": OBSERVED_HOP_TARGET_NODES,
        "negative_drop_rate": 0.216,
        "unaffected_check": {"3": 16.4, "4": 9.9, "5": 20.4, "6": 15.8, "7": 35.5},
    }
    for role in roles:
        indices = [i for i, node in enumerate(mesh.nodes) if node.role == role]
        if not indices:
            continue
        values = OBSERVED_CONFIGURED_HOP_BASE.get(role, fallback)
        total = sum(share for _, share in values)
        raw = {hs: share / total * len(indices) for hs, share in values}
        counts = {hs: int(value) for hs, value in raw.items()}
        order = sorted(raw, key=lambda hs: (-(raw[hs] - counts[hs]), hs))
        for hs in order[: max(0, len(indices) - sum(counts.values()))]:
            counts[hs] += 1
        salt = int.from_bytes(
            hashlib.blake2b(f"{role}:configured-hop-base".encode(), digest_size=4).digest(),
            "little",
        )
        ranked = sorted(
            indices, key=lambda i: ((i * 2654435761 + salt) & 0xFFFFFFFF, i)
        )
        cursor = 0
        for hs in sorted(counts):
            for _ in range(counts[hs]):
                mesh.node_hop_limit[ranked[cursor]] = hs
                cursor += 1
        mesh.configured_hop_base_setup[role] = {
            "nodes": len(indices),
            "distribution": {
                str(hs): round(share / total * 100.0, 2) for hs, share in values
            },
            "assigned": {str(hs): counts.get(hs, 0) for hs in sorted(counts)},
            "source": "per-node max, hearings",
        }


def build(
    conf,
    node_count,
    area,
    rng,
    hop_limit=3,
    min_dist=300.0,
    router_fraction=0.0,
    extra_loss=0.0,
    burst_loss=0.0,
    burst_ms=60000.0,
    hop_spread=False,
    hop_assign="centrality",
    topology="uniform",
    profile="2.8",
    legacy_fraction=0.0,
    old_profile="legacy",
    router_late_fraction=0.0,
    client_base_fraction=0.0,
    role_mix=None,
    force_role_mix=False,
    favourite_routers=False,
    rebroadcast_mode=None,
    max_num_nodes=None,
    warm_num_nodes=None,
    hop_target_nodes=None,
    coding_rate_var_margin_db=10.0,
    tx_power_var_headroom_db=6.0,
    tx_power_var_broadcast=False,
    signature_policy=SIGNATURE_POLICY_COMPATIBLE,
    platform_mix="uniform",
    siting_mix="uniform",
    role_placement="degree",
    amplifier_mix="none",
    amplify_worst=0.0,
    stretch=1.0,
    noise=None,
    ducting=None,
    scenario=None,
    terrain=None,
    fixed_links=None,
    link_availability=None,
    link_availability_source=None,
    sense=None,
    availability_k=None,
    availability_k_by_role=None,
    availability_model="exponent",
    availability_penalty_offset=0.0,
    availability_first_hop_only=False,
    availability_after_first_hop=False,
    availability_k_first_hop=None,
    availability_k_after_first_hop=None,
    availability_h_first_hop=None,
    availability_j_after_first_hop=None,
    availability_uniform_sources=False,
    availability_scale=1.0,
    availability_constant=None,
    availability_class_scale=None,
    availability_key="fixed",
    availability_seed=None,
    rx_busy_mode="legacy",
    rx_crc_share=0.0,
    busy_union="exact",
    unseen_traffic_scale=0.0,
    unseen_traffic_targets=None,
    unmeasured_links=False,
    unmeasured_density=1.0,
    unmeasured_fade_db=2.0,
    unmeasured_shadow_db=UNMEASURED_SHADOW_SD_DB,
    unmeasured_path_loss_fit=None,
    background_busy_percent=0.0,
    background_collision=False,
    background_busy_by_node=None,
    link_reference_preset=None,
    tm_rate_window_s=0.0,
    tm_rate_max_packets=0,
    firmware_position_floor=True,
    firmware_position_relay_dedup=True,
    firmware_position_relay_dedup_share=1.0,
    position_dedup_order="firmware",
    prune_overlap="firmware",
    retry_defer_queued="firmware",
    dupe_reack="firmware",
    firmware_relay_retx=False,
    firmware_reply_construction=False,
    firmware_nodeinfo_suppression=False,
    firmware_nodeinfo_direct=False,
    firmware_pki_failure=False,
    firmware_lengths=False,
    firmware_traceroute_response=False,
    observe_gate_retry=True,
    duty_cycle_percent=None,
    region_name="US",
    client_base_mode="develop",
    rebroadcast_timing="current",
    relay_order="snr",
    opaque_hop_cost="current",
    zero_hop_relay="current",
    link_spread=None,
    ignore_relays=None,
    frame_trace=None,
    snr_jitter=False,
    snr_jitter_default_sd=SNR_JITTER_DEFAULT_SD_DB,
    jitter_seed=0,
    capture_lock="consistent",
):
    """A mesh with positions drawn from `rng` and a share of the nodes promoted to ROUTER.

    Routers are chosen by degree, as a deployment does, and the other roles from the same ranking.
    """
    # Real geometry decides the node count: the place is the input, not a shape to fit a count
    # into. Stretching it is refused rather than ignored. TRANSPORT.md.
    if scenario is not None and scenario.fixed_geometry:
        if stretch != 1.0:
            raise ValueError(
                f"--stretch {stretch} cannot apply to `{scenario.name}`: it is real geometry"
            )
        points = list(scenario.points)
        node_count = len(points)
        resolved = f"scenario:{scenario.name}"
    else:
        points, resolved = place(topology, node_count, area, rng, min_dist, conf=conf)
        points = stretch_points(points, stretch)
    hidden_start = (
        int(getattr(scenario, "hidden_node_start", 0) or 0)
        if scenario is not None else 0)
    if hidden_start < 0 or hidden_start > node_count:
        raise ValueError(f"scenario hidden_node_start {hidden_start} outside 0..{node_count}")
    base_count = hidden_start if 0 < hidden_start < node_count else node_count
    hidden_count = node_count - base_count
    hidden_rng = (
        random.Random("hidden-population-v1|build") if hidden_count else None)
    # Real node numbers, so two nodes can share a last byte as they do on a real mesh; sequential
    # ids would hide the ambiguity path entirely. Hidden nodes use their own stream.
    node_nums = [rng.randrange(1, 1 << 32) for _ in range(base_count)]
    if hidden_count:
        node_nums += [hidden_rng.randrange(1, 1 << 32) for _ in range(hidden_count)]
    # A node's hot store is a property of the board, not of where it sits. `max_num_nodes` overrides
    # the mix outright, so a sweep can hold the store fixed and vary something else.
    platforms = assign_platforms(base_count, platform_mix, rng)
    if hidden_count:
        platforms += assign_platforms(hidden_count, platform_mix, hidden_rng)
    # Where each node physically is, as a gain offset on every link it takes part in. Drawn before
    # positions for the same reason boards are: a roof or a basement is a property of the node.
    sitings = assign_sitings(base_count, siting_mix, rng)
    if hidden_count:
        sitings += assign_sitings(hidden_count, siting_mix, hidden_rng)
    amplifiers = assign_amplifiers(base_count, amplifier_mix, rng)
    if hidden_count:
        amplifiers += assign_amplifiers(hidden_count, amplifier_mix, hidden_rng)
    siting_gain = [SITINGS[name] for name in sitings]
    # Measured antenna gain, when the place carries it, adds to the siting gain. Empty keeps the
    # generated-mesh population exactly as it was.
    if scenario is not None and scenario.antenna_gain:
        for i, gain in enumerate(scenario.antenna_gain):
            if gain is not None:
                siting_gain[i] += float(gain)
    node_noise = None
    if scenario is not None and scenario.noise_level:
        node_noise = [
            float(scenario.noise_level[i])
            if i < len(scenario.noise_level) and scenario.noise_level[i] is not None
            else conf.NOISE_LEVEL
            for i in range(node_count)
        ]
    # Firmware version per node, drawn at random rather than by degree: whether an owner has updated
    # is unrelated to how well sited the node is, and assuming otherwise would decide the result.
    default_profile = profile if isinstance(profile, Profile) else Profile(profile)
    # `legacy_fraction` of the nodes run `old_profile` instead - any release series, or `legacy`.
    older_profile = (
        old_profile if isinstance(old_profile, Profile) else Profile(old_profile)
    )
    stale = set()
    if legacy_fraction > 0:
        want = max(1, int(round(base_count * legacy_fraction)))
        stale = set(rng.sample(range(base_count), min(want, base_count)))
        if hidden_count:
            hwant = min(hidden_count, max(1, int(round(hidden_count * legacy_fraction))))
            stale |= {base_count + i for i in hidden_rng.sample(range(hidden_count), hwant)}
    nodes = []
    for i, (x, y) in enumerate(points):
        node_profile = older_profile if i in stale else default_profile
        nodes.append(
            Node(
                i,
                x,
                y,
                node_num=node_nums[i],
                platform=platforms[i],
                profile=node_profile,
                max_num_nodes=(
                    max_num_nodes
                    if max_num_nodes is not None
                    else PLATFORM_HOT_STORE_BY_VERSION[node_profile.hot_store_model][
                        platforms[i]
                    ]
                ),
                # No release before this tree has a warm tier at all, so an older node forgets an
                # evicted peer outright where a 2.8 one keeps its key.
                warm_num_nodes=(
                    0
                    if not node_profile.warm_store
                    else (
                        warm_num_nodes
                        if warm_num_nodes is not None
                        else PLATFORM_WARM_STORE[platforms[i]]
                    )
                ),
                cold_cache_size=(
                    PLATFORM_COLD_CACHE[platforms[i]] if node_profile.warm_store else 0
                ),
                signature_policy=signature_policy,
            )
        )
    explicit = getattr(conf, "_explicit_overrides", set())
    for i, node in enumerate(nodes):
        if scenario is not None and i < len(scenario.position_change_share):
            node.position_change_share = float(scenario.position_change_share[i] or 0.0)
        # The ring lengths are the firmware's window sizes; the defaults are the historical 6 x
        # 10 s and 60 x 1 min, so an unset Config leaves the baseline unchanged.
        node.util_ring = [0.0] * int(conf.CHANNEL_UTILIZATION_PERIODS)
        node.tx_ring = [0.0] * int(conf.UTILIZATION_TX_PERIODS)
        if "PACKET_HISTORY_MAX" in explicit:
            node.history_max = int(conf.PACKET_HISTORY_MAX)
        if node.profile.hop_scaling:
            # A per-node hash seed, so two nodes do not collide on the same pair of peers. The
            # firmware seeds it randomly at first boot and persists it.
            draw = rng if i < base_count else hidden_rng
            node.hop_scaling = HopScaling(
                hash_seed=draw.randrange(0, 1 << 16),
                target_nodes=hop_target_nodes,
            )
    mesh = Mesh(
        conf,
        nodes,
        rng,
        hop_limit=hop_limit,
        area=area,
        extra_loss=extra_loss,
        burst_loss=burst_loss,
        burst_ms=burst_ms,
        siting_gain=siting_gain,
        amplifier_gain=amplifiers,
        noise=noise,
        ducting=ducting,
        profile=profile,
        terrain=terrain,
        tm_rate_window_s=tm_rate_window_s,
        tm_rate_max_packets=tm_rate_max_packets,
        firmware_position_floor=firmware_position_floor,
        firmware_position_relay_dedup=firmware_position_relay_dedup,
        firmware_position_relay_dedup_share=firmware_position_relay_dedup_share,
        position_dedup_order=position_dedup_order,
        prune_overlap=prune_overlap,
        retry_defer_queued=retry_defer_queued,
        dupe_reack=dupe_reack,
        firmware_relay_retx=firmware_relay_retx,
        firmware_reply_construction=firmware_reply_construction,
        firmware_nodeinfo_suppression=firmware_nodeinfo_suppression,
        firmware_nodeinfo_direct=firmware_nodeinfo_direct,
        firmware_pki_failure=firmware_pki_failure,
        firmware_lengths=firmware_lengths,
        firmware_traceroute_response=firmware_traceroute_response,
        observe_gate_retry=observe_gate_retry,
        duty_cycle_percent=duty_cycle_percent,
        region_name=region_name,
        client_base_mode=client_base_mode,
        rebroadcast_timing=rebroadcast_timing,
        relay_order=relay_order,
        opaque_hop_cost=opaque_hop_cost,
        zero_hop_relay=zero_hop_relay,
        fixed_links=fixed_links,
        link_availability=link_availability,
        link_availability_source=link_availability_source,
        sense=sense,
        availability_k=availability_k,
        availability_k_by_role=availability_k_by_role,
        availability_model=availability_model,
        availability_penalty_offset=availability_penalty_offset,
        availability_first_hop_only=availability_first_hop_only,
        availability_after_first_hop=availability_after_first_hop,
        availability_k_first_hop=availability_k_first_hop,
        availability_k_after_first_hop=availability_k_after_first_hop,
        availability_h_first_hop=availability_h_first_hop,
        availability_j_after_first_hop=availability_j_after_first_hop,
        availability_uniform_sources=availability_uniform_sources,
        availability_scale=availability_scale,
        availability_constant=availability_constant,
        availability_class_scale=availability_class_scale,
        availability_key=availability_key,
        availability_seed=availability_seed,
        rx_busy_mode=rx_busy_mode,
        rx_crc_share=rx_crc_share,
        busy_union=busy_union,
        unseen_traffic_scale=unseen_traffic_scale,
        unseen_traffic_targets=unseen_traffic_targets,
        unmeasured_links=unmeasured_links,
        unmeasured_density=unmeasured_density,
        unmeasured_fade_db=unmeasured_fade_db,
        unmeasured_shadow_db=unmeasured_shadow_db,
        unmeasured_path_loss_fit=(
            unmeasured_path_loss_fit
            if unmeasured_path_loss_fit is not None
            else (getattr(scenario, "path_loss_fit", None) if scenario is not None else None)
        ),
        background_busy_percent=background_busy_percent,
        background_collision=background_collision,
        background_busy_by_node=background_busy_by_node,
        link_reference_preset=link_reference_preset,
        node_noise_dbm=node_noise,
        link_spread=(
            link_spread
            if link_spread is not None
            else (scenario.link_spread if scenario is not None else None)
        ),
        ignore_relays=ignore_relays,
        frame_trace=frame_trace,
        snr_jitter=snr_jitter,
        snr_jitter_default_sd=snr_jitter_default_sd,
        jitter_seed=jitter_seed,
        capture_lock=capture_lock,
    )
    # The per-link policies' knobs. Set here rather than in Mesh's signature: they belong to a
    # proposal, and a transport that has never been asked for one should not carry three more
    # constructor arguments for it.
    mesh.coding_rate_var_margin_db = float(coding_rate_var_margin_db)
    mesh.tx_power_var_headroom_db = float(tx_power_var_headroom_db)
    mesh.tx_power_var_broadcast = bool(tx_power_var_broadcast)
    # Measured heights, applied before the mesh is lifted onto the ground: mast against windowsill
    # decides more links than any generated mix does.
    if scenario is not None and scenario.antenna_height:
        for node, height in zip(mesh.nodes, scenario.antenna_height):
            if height is not None:
                node.antenna_height_m = float(height)
        mesh._lift_to_terrain()
        mesh._build_links()
    if mesh.unmeasured_links:
        mesh._init_unmeasured_links()
    mesh.scenario = scenario
    mesh.no_bit_nodes = frozenset(
        i for i, flag in enumerate(getattr(scenario, "nobit", ()) or ()) if flag
    )
    mesh.hidden_node_start = base_count if hidden_count else None
    mesh.hidden_nodes = frozenset(range(base_count, node_count)) if hidden_count else frozenset()
    mesh.topology = resolved
    mesh.stretch = stretch
    mesh.sitings = sitings
    mesh.hop_assign = hop_assign

    if hop_spread and hop_assign == "observed":
        _assign_configured_hop_base(mesh, node_count)
    elif hop_spread:
        # `centrality` reproduces how operators actually set this, and so confounds hop limit
        # with position; `random` breaks that correlation as a control. TRANSPORT.md.
        if hop_assign == "random":
            order = list(range(base_count))
            rng.shuffle(order)
        else:
            order = sorted(
                range(base_count),
                key=lambda i: -sum(1 for j in mesh.neighbours[i] if j < base_count))
        rank = {
            node: position / max(1, base_count - 1)
            for position, node in enumerate(order)
        }
        mesh.node_hop_limit = [
            min(7, 3 + int(rank[i] * 4 + rng.random() * 1.5)) for i in range(base_count)
        ]
        if hidden_count:
            mesh.node_hop_limit += [3] * hidden_count

    # `degree` is what an operator does, `inverse` is the adversarial control, `random` separates
    # the role from the siting that usually comes with it. TRANSPORT.md.
    if amplify_worst > 0:
        # The field pathology: the node nobody can hear gets an amplifier, fixing its outbound
        # reach and nothing else. Fitted after the links exist, since "hears worst" needs them.
        worst = sorted(range(node_count), key=lambda i: len(mesh.neighbours[i]))
        for i in worst[: int(round(node_count * amplify_worst))]:
            mesh.tx_gain[i] += AMPLIFIERS["high"][0]
            mesh.rx_gain[i] += AMPLIFIERS["high"][1]
        mesh._build_links()

    if background_collision:
        values = [
            mesh.rssi[i][j]
            for i in range(node_count)
            for j in mesh.neighbours[i]
            if i != j and mesh.rssi[i][j] > -900
        ]
        mesh.background_interferer_rssi = (
            sorted(values)[len(values) // 2] if values else None
        )

    by_degree = sorted(range(node_count), key=lambda i: -len(mesh.neighbours[i]))
    if role_placement == "inverse":
        by_degree = list(reversed(by_degree))
    elif role_placement == "random":
        rng.shuffle(by_degree)
    if role_mix:
        shares = ROLE_MIXES[role_mix] if isinstance(role_mix, str) else role_mix
        # Router-like roles take the head of that order; CLIENT_MUTE is drawn at random from the
        # rest, because handing muting to the worst-connected nodes would make it look free.
        taken = 0
        for role in (ROUTER, ROUTER_LATE, CLIENT_BASE):
            want = int(round(node_count * shares.get(role, 0.0)))
            for i in by_degree[taken : taken + want]:
                nodes[i].role = role
            taken += want
        rest = by_degree[taken:]
        rng.shuffle(rest)
        muted = int(round(node_count * shares.get(CLIENT_MUTE, 0.0)))
        for i in rest[:muted]:
            nodes[i].role = CLIENT_MUTE
        # The remaining share is CLIENT. Without this a topology whose recorded roles are not
        # CLIENT (NE is all REPEATER) keeps those roles and the router exemption never applies.
        if shares.get(CLIENT):
            for i in rest[muted:]:
                nodes[i].role = CLIENT
    else:
        taken = 0
        for fraction, role in (
            (router_fraction, ROUTER),
            (router_late_fraction, ROUTER_LATE),
            (client_base_fraction, CLIENT_BASE),
        ):
            if fraction <= 0:
                continue
            want = max(1, int(round(node_count * fraction)))
            for i in by_degree[taken : taken + want]:
                nodes[i].role = role
            taken += want

    # Recorded roles beat anything derived from degree. Applied over whichever guess ran, and
    # before the version filter, so an old-profile node still downgrades correctly.
    recorded_roles = (
        scenario.applied("roles") if scenario is not None and not force_role_mix else []
    )
    for node, role in zip(nodes, recorded_roles):
        if role:
            node.role = role
    # A record may mark a node relay-only: it hears, rebroadcasts and is a destination, but the
    # traffic generator never makes it a source.
    if scenario is not None:
        for node, flag in zip(nodes, getattr(scenario, "relay_only", []) or []):
            node.relay_only = bool(flag)
    # Per-node hop limits from the snapshot outrank --hop-spread for the same reason.
    recorded_limits = scenario.applied("hop-limits") if scenario is not None else []
    if recorded_limits:
        mesh.node_hop_limit = [int(h) for h in recorded_limits]

    # A role exists only from the release that introduced it - ROUTER_LATE v2.5.18, CLIENT_BASE
    # v2.7.9 - so a node on an older profile cannot be configured into one and runs as CLIENT.
    for node in nodes:
        if node.role == ROUTER_LATE and not node.profile.router_late_role:
            node.role = CLIENT
            mesh.stats["role_unavailable_in_version"] += 1
        elif node.role == CLIENT_BASE and not node.profile.client_base_role:
            node.role = CLIENT
            mesh.stats["role_unavailable_in_version"] += 1

    # NodeDB::installRoleDefaults at d0f409678: a ROUTER's factory mode is CORE_PORTNUMS_ONLY.
    # Applied after the role is final, because a recorded or version-filtered role decides it. An
    # explicit --rebroadcast-mode is a mesh-wide override for a sweep; the default is per role.
    for node in nodes:
        if rebroadcast_mode is not None:
            node.rebroadcast_mode = rebroadcast_mode
        elif node.role == ROUTER and node.profile.core_portnums_mode:
            node.rebroadcast_mode = REBROADCAST_CORE_PORTNUMS_ONLY
        elif node.role == CLIENT_HIDDEN:
            # NodeDB.cpp:1951-1962 installs LOCAL_ONLY for CLIENT_HIDDEN.
            node.rebroadcast_mode = REBROADCAST_LOCAL_ONLY
        else:
            node.rebroadcast_mode = REBROADCAST_ALL
    if scenario is not None:
        for node, mode in zip(nodes, getattr(scenario, "rebroadcast_modes", []) or []):
            if mode:
                node.rebroadcast_mode = mode

    if favourite_routers:
        # Hop preservation fires only between mutual favourites, so every router-like node
        # favouriting every other is the upper bound on how much relaying can be free.
        spine = [i for i in range(node_count) if nodes[i].is_router_like()]
        for i in spine:
            nodes[i].favourites = {j for j in spine if j != i}
    return mesh
