"""Command-line switches over the simulation Config.

Every named switch and every `--conf NAME=VALUE` goes through `apply_overrides`, so there is one
place that validates a name, coerces a value to the attribute's own type and records what was set.
The campaign records the applied overrides in its report, and their fingerprint makes two runs that
differ only by a switch distinguishable even when the code stamp is identical.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass


class OverrideError(ValueError):
    """A --conf name or value the tree cannot accept."""


GROUPS = (
    "radio and channel",
    "collisions",
    "PHY loss",
    "noise",
    "links and shadowing",
    "timing and CAD",
    "world",
    "SF++ protocol",
    "setup overrides",
)


@dataclass(frozen=True)
class Switch:
    attr: str
    option: str
    help: str
    group: str
    parser_type: type | None = None
    negative: bool = False
    legacy_dest: str | None = None


SWITCHES = (
    # Radio and channel. Preset, region, tx power and path-loss model already have their own
    # flags and reach make_config; these are the remaining radio-setup knobs.
    Switch("CHANNEL_NUM", "--channel-num", "frequency slot, 1-based as the firmware's channel_num",
           "radio and channel", int),
    Switch("GL", "--antenna-gain-dbi", "antenna gain of every node in dBi",
           "radio and channel", float),
    Switch("HM", "--antenna-height-m", "antenna height of every node in m",
           "radio and channel", float),
    Switch("PTX", "--configured-tx-power", "the Config's own PTX after make_config; --tx-power already reaches it",
           "radio and channel", float),
    # Collisions.
    Switch("CAPTURE_COLLISION_MODEL_ENABLED", "--capture-collision",
           "same-SF capture: a stronger overlapping frame survives, a weaker one is lost",
           "collisions", negative=True),
    Switch("COLLISION_CAPTURE_THRESHOLD_DB", "--capture-threshold-db",
           "how many dB stronger a frame must be to capture the receiver",
           "collisions", float),
    Switch("COLLISION_PAYLOAD_OVERLAP_LOSS_FRACTION", "--payload-overlap-loss",
           "share of a payload-scoped collision still lost when capture applies",
           "collisions", float),
    # PHY loss.
    Switch("PHY_LOSS_MODEL_ENABLED", "--phy-loss",
           "enable the empirical SNR-to-PER payload-loss curve", "PHY loss",
           negative=True, legacy_dest="no_phy_loss"),
    Switch("PHY_LOSS_MODEL_NAME", "--phy-loss-model",
           "the payload-loss curve's own name", "PHY loss", str),
    Switch("PHY_LOSS_SNR_TRANSITION_DB", "--phy-loss-transition-db",
           "width of the curve's transition around its half-way point",
           "PHY loss", float),
    Switch("PHY_LOSS_REFERENCE_PACKET_BYTES", "--phy-loss-reference-bytes",
           "the packet size the curve's half-way point is quoted at", "PHY loss", int),
    Switch("PHY_LOSS_LONG_PACKET_PENALTY_DB_PER_100B",
           "--phy-loss-long-packet-db-per-100b",
           "extra loss the curve charges per 100 bytes over the reference",
           "PHY loss", float),
    Switch("PHY_LOSS_MIN_SUCCESS_PROB", "--phy-loss-min-success",
           "floor on the curve's success probability", "PHY loss", float),
    Switch("PHY_LOSS_MAX_SUCCESS_PROB", "--phy-loss-max-success",
           "ceiling on the curve's success probability", "PHY loss", float),
    # Noise.
    Switch("NOISE_LEVEL", "--noise-floor-dbm",
           "median noise floor in dBm; unset derives it from kTB for the preset's bandwidth",
           "noise", float),
    # Links and shadowing.
    Switch("MODEL_ASYMMETRIC_LINKS", "--link-shadowing",
           "per-pair shadowing and per-node radio skew; --no-link-shadowing is distance alone",
           "links and shadowing", negative=True, legacy_dest="no_link_shadowing"),
    Switch("MODEL_SHADOWING_MEAN", "--shadowing-mean-db",
           "mean of the per-link log-normal shadowing in dB",
           "links and shadowing", float),
    Switch("MODEL_SHADOWING_STDDEV", "--shadowing-stddev-db",
           "standard deviation of the per-link shadowing in dB",
           "links and shadowing", float),
    Switch("MODEL_RADIO_ASYMMETRY_STDDEV", "--radio-asymmetry-db",
           "per-node per-direction radio offset in dB", "links and shadowing", float),
    Switch("GAMMA", "--path-loss-gamma", "path-loss exponent used by the GAMMA/D0/LPLD0 model",
           "links and shadowing", float),
    Switch("D0", "--path-loss-d0-m", "reference distance of the D0/LPLD0 path-loss model in m",
           "links and shadowing", float),
    Switch("LPLD0", "--path-loss-lpld0-db",
           "reference path loss at D0 in the D0/LPLD0 model",
           "links and shadowing", float),
    Switch("PATH_LOSS_DISTANCE_FLOOR_M", "--path-loss-distance-floor-m",
           "shortest distance used by a path-loss model, in m", "links and shadowing", float),
    Switch("FSPL_EXCESS_N", "--fspl-excess-n",
           "exponent of the fspl-excess path-loss model", "links and shadowing", float),
    Switch("FSPL_EXCESS_DB", "--fspl-excess-db",
           "fitted level of the fspl-excess path-loss model", "links and shadowing", float),
    Switch("FSPL_EXCESS_SIGMA_DB", "--fspl-excess-sigma-db",
           "shadowing drawn by the fspl-excess path-loss model", "links and shadowing", float),
    Switch("REPORTED_SNR_MIN_DB", "--reported-snr-min-db",
           "lower clamp on a reported SNR, in dB", "links and shadowing", float),
    Switch("REPORTED_SNR_MAX_DB", "--reported-snr-max-db",
           "upper clamp on a reported SNR, in dB", "links and shadowing", float),
    # Interference.
    # Timing and CAD.
    Switch("NPREAM", "--preamble-symbols", "LoRa preamble symbols", "timing and CAD", int),
    # World.
    Switch("TERRAIN_MAX_LOSS_DB", "--terrain-max-loss-db",
           "largest excess loss terrain may add, in dB", "world", float),
    Switch("TERRAIN_PROFILE_SAMPLES", "--terrain-profile-samples",
           "samples along a terrain profile", "world", int),
    Switch("TERRAIN_FRESNEL_CLEARANCE", "--terrain-fresnel-clearance",
           "Fresnel radius fraction required for a clear link", "world", float),
    Switch("CLUTTER_URBAN_LOSS_DB_PER_KM", "--clutter-urban-loss-db-per-km",
           "urban land-cover excess loss per km", "world", float),
    Switch("CLUTTER_SUBURBAN_LOSS_DB_PER_KM", "--clutter-suburban-loss-db-per-km",
           "suburban land-cover excess loss per km", "world", float),
    Switch("CLUTTER_FOREST_LOSS_DB_PER_KM", "--clutter-forest-loss-db-per-km",
           "forest land-cover excess loss per km", "world", float),
    Switch("CLUTTER_OPEN_LOSS_DB_PER_KM", "--clutter-open-loss-db-per-km",
           "open land-cover excess loss per km", "world", float),
    Switch("CLUTTER_MAX_LOSS_DB", "--clutter-max-loss-db",
           "largest excess loss land cover may add, in dB", "world", float),
    # SF++ protocol and the coded/power proposals.
)


# Campaign options that change SF++ behaviour, or the firmware rules its packets travel under.
# They are moved into the "SF++ protocol" argument group so --help presents one model rather than
# two alphabetical lists. The guide catalogues each family with its default.
SFPP_OPTIONS = (
    # Arm and archive layout.
    "--protocol", "--baseline", "--servers", "--place", "--hops-apart", "--place-stride",
    "--bucket-mode", "--window-size", "--time-bucket-s", "--capacity", "--sketch-capacity",
    "--short-id-bits", "--short-id-salt", "--scratch-promotion", "--ground-collision",
    "--signed", "--trigger", "--resolve", "--chain-walk-cap", "--backlog-limit",
    "--rebroadcast-timeout-s", "--chain-scratch", "--chain-link-bytes", "--coded-interval-s",
    "--coordination", "--role-archives", "--role-authority", "--absent-busiest",
    # Adverts and exchange.
    "--advert-interval-s", "--advert-max-interval-s", "--advert-jitter-s", "--advert-cadence",
    "--advert-hop-limit", "--peer-expiry-s", "--advert-transport", "--advert-arm",
    "--advert-rotation", "--change-adverts", "--busy-adverts", "--bucket-slots",
    "--enum-advert-sketch", "--window-exchange", "--window-summary", "--window-aware-capacity",
    "--advert-window-capacity", "--elapsed-windows", "--pull-retry",
    # Windows, time and retention.
    "--object-time", "--retention-hours", "--retention-rows", "--window-hours",
    "--window-margin-s", "--row-age-uncertainty-s", "--no-time-reference-fraction",
    "--stamp-noise-s", "--tomb-margin-s", "--wage", "--wage-tomb", "--wage-standard-tiers",
    "--wage-window-hours", "--liar-archives", "--liar-offset-s", "--clock-skew-ms",
    "--clock-rise-h", "--track-detection", "--replay-ordering", "--joiner-after-h",
    "--joiner-old-h", "--joiner-past-w-h", "--joiner-objects", "--joiner-window-h",
    "--joiner-retention-h", "--preload-drop",
    # Serving, pacing and frames.
    "--serve-once", "--serve-cooldown-s", "--listing-cooldown-s", "--hole-ledger",
    "--pacer-interval-s", "--pacer-window-s", "--pacer-max-frames", "--pacer-budget",
    "--item-dedupe", "--shrink-on-loss", "--frame-body-max", "--frame-body-max-node",
    "--frame-ids-per-listing", "--frame-ids-per-request", "--archive-frame-slots",
    "--length-loss-model", "--steep-loss-tau-s", "--steep-loss-exponent",
    "--text-lengths-csv", "--reorder-ms",
    # Delivery and the client path.
    "--provide-transport", "--overhear-fraction", "--reply-hop-limit", "--observers",
    "--archive-dms", "--dm-transport", "--dm-mode", "--client-requests-per-hour",
    "--client-fraction", "--client-request-selection", "--client-outage-hours",
    "--client-outages", "--sr-retries", "--util-gate",
    # Firmware rules and in-flight PR switches the packets travel under.
    "--profile", "--old-profile", "--legacy-fraction", "--profile-flag", "--role-mix",
    "--role-placement", "--router-late-fraction", "--client-base-fraction",
    "--favourite-routers", "--client-base-mode", "--rebroadcast-mode", "--rebroadcast-timing",
    "--opaque-hop-cost", "--zero-hop-relay", "--extra-repeats", "--coding-rate-ladder",
    "--coding-rate-var", "--coding-rate-var-margin-db", "--tx-power-var",
    "--tx-power-var-headroom-db", "--tx-power-var-broadcast", "--signature-policy",
    "--archive-signature-policy", "--signing-policy-map", "--discard-unattested",
    "--warm-num-nodes", "--max-num-nodes", "--platform-mix", "--congestion-mode",
    "--no-congestion-scaling", "--hop-target-nodes", "--congestion-pivot",
    "--congestion-input", "--no-adopt-hop-recommendation", "--hop-limit", "--hop-spread",
    "--no-hop-spread", "--hop-assign",
    # PinSketch decoding.
    "--decoder",
)


def group_sfpp_arguments(parser):
    """Move the SF++ campaign options into the one group --help shows for them."""
    group = next(
        (g for g in parser._action_groups if g.title == "SF++ protocol"), None
    )
    if group is None:
        raise RuntimeError("the SF++ protocol argument group has not been created")
    keep, moved = [], []
    for action in list(parser._optionals._group_actions):
        if any(option in SFPP_OPTIONS for option in action.option_strings):
            group._group_actions.append(action)
            moved.append(action)
        else:
            keep.append(action)
    parser._optionals._group_actions[:] = keep
    return moved


def add_arguments(parser):
    """Add the named switches and --conf, grouped in --help."""
    groups = {}
    for name in GROUPS:
        groups[name] = parser.add_argument_group(name)

    for switch in SWITCHES:
        dest = f"setup_{switch.attr.lower()}"
        group = groups[switch.group]
        if switch.parser_type is None:
            if switch.negative and switch.legacy_dest:
                # Kept apart so existing report/opts consumers keep their key, and so a pair can be
                # told from neither being given.
                group.add_argument(
                    switch.option,
                    dest=dest,
                    action="store_true",
                    default=None,
                    help=switch.help,
                )
                parser.add_argument(
                    f"--no-{switch.option[2:]}",
                    dest=switch.legacy_dest,
                    action="store_true",
                    default=False,
                    help=argparse.SUPPRESS,
                )
            else:
                group.add_argument(
                    switch.option,
                    dest=dest,
                    action=argparse.BooleanOptionalAction,
                    default=None,
                    help=switch.help,
                )
        else:
            group.add_argument(
                switch.option,
                dest=dest,
                type=switch.parser_type,
                default=None,
                help=switch.help,
            )

    group = groups["setup overrides"]
    group.add_argument(
        "--conf",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="set any Config attribute after make_config, repeatable. A value is coerced to the "
        "attribute's own type; dict and list settings are refused here. Recorded in the run "
        "report and in its setup fingerprint",
    )


def _coerce(name, raw, current):
    if isinstance(current, bool):
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off"):
            return False
        raise OverrideError(f"--conf {name}={raw!r}: expected a boolean (true/false)")

    if isinstance(current, int):
        if isinstance(raw, bool):
            raise OverrideError(f"--conf {name}={raw!r}: expected an integer")
        try:
            return int(raw)
        except (TypeError, ValueError):
            raise OverrideError(f"--conf {name}={raw!r}: expected an integer") from None

    if isinstance(current, float):
        try:
            return float(raw)
        except (TypeError, ValueError):
            raise OverrideError(f"--conf {name}={raw!r}: expected a number") from None

    if isinstance(current, str):
        return str(raw)

    if current is None:
        if raw is None:
            return None
        text = str(raw).strip()
        if text.lower() in ("none", "null"):
            return None
        for kind in (int, float):
            try:
                return kind(text)
            except ValueError:
                pass
        return text

    if isinstance(current, (dict, list, tuple, set)):
        raise OverrideError(
            f"--conf cannot set {name}: it is a {type(current).__name__}. "
            "Use a named switch, a scenario/topology file, or a purpose-built flag"
        )

    raise OverrideError(
        f"--conf cannot set {name}: its type ({type(current).__name__}) is not bool, int, "
        "float, str or unset"
    )


def parse_conf(items):
    """Turn `NAME=VALUE` strings into (name, raw value) pairs."""
    overrides = []
    for item in items or []:
        if "=" not in item:
            raise OverrideError(f"--conf {item!r}: expected NAME=VALUE")
        name, raw = item.split("=", 1)
        name = name.strip()
        if not name:
            raise OverrideError(f"--conf {item!r}: the attribute name is empty")
        overrides.append((name, raw))
    return overrides


def collect(opts):
    """The named switches and --conf in the order they should be applied.

    Named switches carry their own already-coerced values. --conf comes last, so the general form
    still wins when both name the same attribute.
    """
    overrides = []
    for switch in SWITCHES:
        dest = f"setup_{switch.attr.lower()}"
        value = getattr(opts, dest, None)
        if switch.negative and switch.legacy_dest:
            legacy = bool(getattr(opts, switch.legacy_dest, False))
            if legacy and value:
                raise OverrideError(
                    f"{switch.option} and --no-{switch.option[2:]} contradict each other"
                )
            value = False if legacy else value
        if value is not None:
            overrides.append((switch.attr, value))
    overrides.extend(parse_conf(getattr(opts, "conf", None)))
    return overrides


def apply_overrides(conf, overrides):
    """Validate, coerce and set each override in turn; return the applied values by name."""
    applied = {}
    for name, raw in overrides:
        if name.startswith("_") or not hasattr(conf, name):
            raise OverrideError(f"--conf {name}: unknown Config attribute")
        current = getattr(conf, name)
        if callable(current):
            raise OverrideError(f"--conf cannot set {name}: it is a method, not a setting")
        value = _coerce(name, raw, current)
        try:
            setattr(conf, name, value)
        except (TypeError, ValueError) as exc:
            raise OverrideError(f"--conf {name}={raw!r}: {exc}") from None
        applied[name] = value
    if "MODEM_PRESET" in applied or "CHANNEL_NUM" in applied:
        # FREQ is derived at construction, so a later preset or slot change must recompute it.
        try:
            conf.FREQ = conf.frequency()
        except ValueError as exc:
            raise OverrideError(f"--conf frequency: {exc}") from None
    return applied


def fingerprint(applied):
    """A stable identity for one run's applied overrides.

    Sorted and JSON-encoded so the same overrides always hash the same, and no overrides hash the
    same as an empty set only when they *are* empty.
    """
    blob = json.dumps(
        {name: applied[name] for name in sorted(applied)},
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
