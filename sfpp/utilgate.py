"""The firmware's SF++ utilisation gate, modelled after its exchange-retry fixes.

AirTime's thresholds (src/airtime.h at the gate commit): channel utilisation under 25% for traffic
SF++ starts and under 40% for every send, and the last hour's TX under half the region's duty
cycle for both. A refused send is not put on the air. It is counted by node and traffic kind and
retried at the drain tick by the path that owns it, without spending a serve-budget token or
charging a failed pull.
"""

POLITE_CHANNEL_PERCENT = 25.0
CHANNEL_PERCENT = 40.0
DUTY_SHARE = 0.5
# The firmware's default EnumDrainMs: how often a refused frame is tried again.
DRAIN_RETRY_MS = 20_000.0


def channel_limit(polite, mesh=None):
    """The channel-utilisation ceiling this kind of traffic has to stay under.

    The firmware constants are the defaults; an explicit --channel-util-*-limit-percent
    override on the run's Config is honoured so the periodic modules and SF++ share one gate.
    """
    if mesh is not None:
        conf = getattr(mesh, "conf", None)
        if conf is not None:
            name = (
                "CHANNEL_UTIL_POLITE_TX_LIMIT_PERCENT"
                if polite
                else "CHANNEL_UTIL_TX_LIMIT_PERCENT"
            )
            default = POLITE_CHANNEL_PERCENT if polite else CHANNEL_PERCENT
            return float(getattr(conf, name, default))
    return POLITE_CHANNEL_PERCENT if polite else CHANNEL_PERCENT


def effective_duty_percent(mesh, node):
    """getEffectiveDutyCycle for one node, or None when the region has no duty limit.

    EU_866 raises a router to 10%; every other region uses its own duty cycle (RadioInterface.cpp).
    An explicit duty override sets the firmware's override_duty_cycle, which bypasses the air gate.
    """
    if getattr(mesh, "override_duty_cycle", False):
        return None
    duty = mesh.duty_cycle_percent
    if duty is None:
        return None
    if getattr(mesh, "region_name", None) == "EU_866":
        from .mesh import ROUTER, ROUTER_LATE

        if mesh.nodes[node].role in (ROUTER, ROUTER_LATE):
            duty = max(float(duty), 10.0)
    return float(duty)


def air_limit(duty):
    """Half the duty cycle, which is what the gate compares the last hour's TX against."""
    if duty is None or duty >= 100.0:
        return None
    return duty * DUTY_SHARE


def check(mesh, node, polite, air=True):
    """(allowed, reason) at this instant, using the node's own two airtime rings.

    `air=False` skips the last-hour TX ring: PositionModule.cpp:585 tests channel utilisation
    only, while telemetry, NodeInfo and neighbour-info test both.
    """
    radio = mesh.nodes[node]
    limit = channel_limit(polite, mesh)
    if radio.channel_utilization_percent(mesh.now) >= limit:
        return False, "channel"
    if air:
        ceiling = air_limit(effective_duty_percent(mesh, node))
        if ceiling is not None and radio.utilization_tx_percent(mesh.now) >= ceiling:
            return False, "air"
    return True, None


def record(refusals, node, kind, reason):
    """Add one refusal to a node -> kind -> {reason: count} table."""
    by_kind = refusals.setdefault(node, {})
    by_reason = by_kind.setdefault(kind, {})
    by_reason[reason] = by_reason.get(reason, 0) + 1


def closed_share(channel_samples, tx_samples, polite, duty):
    """Share of sampled instants a gate at this threshold would have been closed."""
    if not channel_samples:
        return None
    limit = channel_limit(polite)
    ceiling = air_limit(duty)
    total = 0
    closed = 0
    for index, channel in enumerate(channel_samples):
        total += 1
        tx = tx_samples[index] if tx_samples and index < len(tx_samples) else None
        if channel >= limit or (ceiling is not None and tx is not None and tx >= ceiling):
            closed += 1
    return closed / total if total else None
