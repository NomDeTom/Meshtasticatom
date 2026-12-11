"""Scale one traffic profile into a load ladder.

Every rate the generator can read is multiplied by the same factor: per-node rates, role rates,
per-hour rates and role spreads. A class that carries both node rates and a role spread keeps the
node rates and loses the spread, because `Generator.class_rate` reads the spread first.
"""

import copy


def _scaled(mapping, factor):
    return {key: float(value) * factor for key, value in mapping.items()}


def scale_profile(profile, factor):
    """Return a copy of `profile` with every offered rate scaled by `factor`."""
    out = copy.deepcopy(profile)
    for cls in out.get("classes") or []:
        if cls.get("node_rates"):
            cls["node_rates"] = _scaled(cls["node_rates"], factor)
            cls["role_spread"] = {}
        elif cls.get("role_spread"):
            cls["role_spread"] = {
                role: [value[0], *(float(x) * factor for x in value[1:])]
                for role, value in cls["role_spread"].items()
            }
        if cls.get("role_rates"):
            cls["role_rates"] = _scaled(cls["role_rates"], factor)
        if cls.get("per_hour") is not None:
            cls["per_hour"] = float(cls["per_hour"]) * factor
        if cls.get("router_per_hour") is not None:
            cls["router_per_hour"] = float(cls["router_per_hour"]) * factor
    base = str(out.get("name") or "profile")
    out["name"] = f"{base}-line8-c{int(round(factor * 10)):02d}"
    out["source"] = (
        f"Scale ladder: {base} x{factor:g}; every offered rate is scaled by the same factor. "
        "Built by sfpp/profile_ladder.py; no raw capture paths or ids."
    )
    return out
