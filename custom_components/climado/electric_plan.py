"""Ontario ULO setpoints for a single, heat-only electric thermostat."""

from math import isfinite

from homeassistant.components.climate import ClimateEntityFeature

from .const import ELECTRIC_DAY, ELECTRIC_DEFAULTS, ELECTRIC_OVERNIGHT, ELECTRIC_PEAK
from .rate import default_ulo_plan, electricity_price, plan_to_dict

PLAN = default_ulo_plan(0, 0, 0)
TARGET_BY_TIER = {
    "ultra_low": ELECTRIC_OVERNIGHT,
    "off_peak": ELECTRIC_DAY,
    "mid_peak": ELECTRIC_DAY,
    "on_peak": ELECTRIC_PEAK,
}


def valid_target(value):
    return type(value) in (int, float) and 7 <= value <= 28 and value % 0.5 == 0


def valid_targets(targets):
    """All three values are Celsius. Never silently change another tier."""
    if not isinstance(targets, dict) or targets.keys() != ELECTRIC_DEFAULTS.keys():
        return False
    if not all(valid_target(v) for v in targets.values()):
        return False
    return targets[ELECTRIC_PEAK] <= targets[ELECTRIC_DAY] <= targets[ELECTRIC_OVERNIGHT]


def compatible(state, targets, *, system_unit):
    """Only accept a single-temperature Ecobee with exactly representable targets."""
    if state is None or state.state not in ("heat", "off") or not valid_targets(targets):
        return False
    a = state.attributes
    modes = a.get("hvac_modes")
    lo, hi, step = (a.get(key) for key in ("min_temp", "max_temp", "target_temp_step"))
    features = a.get("supported_features")
    return (
        # HA 2026.9 exposes climate readings in the configured unit and
        # omits temperature_unit. Explicitly conflicting units always fail.
        system_unit == "°C" and a.get("temperature_unit", system_unit) == "°C"
        and not a.get("restored")
        and isinstance(modes, (list, tuple)) and sorted(str(m) for m in modes) == ["heat", "off"]
        and isinstance(features, int) and not isinstance(features, bool) and features > 0
        and bool(features & ClimateEntityFeature.TARGET_TEMPERATURE)
        and all(type(v) is int or type(v) is float and isfinite(v) for v in (lo, hi, step))
        and step in (0.5, 1)
        and all(lo <= v <= hi and (v - lo) % step == 0 for v in targets.values())
    )


def electric_schedule(now, workday_state, targets):
    """Run the same wall-clock schedule used by the rest of Climado.

    A lost workday sensor cannot establish whether 16:00–21:00 is a
    holiday. Outside that interval both profiles agree on the setpoint,
    including the return to overnight heat. Never guess an energy price.
    """
    weekend = now.weekday() >= 5
    known = weekend or workday_state in ("on", "off")
    workday = not weekend and workday_state == "on"
    tier = PLAN.tier_at(now, workday).tier_id
    key = TARGET_BY_TIER[tier]
    if not known:
        other = PLAN.tier_at(now, True).tier_id
        if TARGET_BY_TIER[other] != key:
            key = None
        if other != tier:
            tier = None
    change = PLAN.next_change(now, workday, workday_sensor=True)
    if not known:
        weekday_change = PLAN.next_change(now, True, workday_sensor=True)
        if weekday_change != change:
            # The weekday profile also contains the two possible peak edges.
            change = {"at": weekday_change["at"], "label": "Check workday"}
    next_key = TARGET_BY_TIER.get(change.get("tier_id"))
    if not next_key and (tier == "ultra_low" or key is None):
        # At 07:00 and 21:00 both profiles share the daytime target even
        # if we don't know whether the price is mid-peak or off-peak.
        next_key = ELECTRIC_DAY
    return {
        "electricity_plan": "ULO",
        "tier": PLAN.tiers[tier].name if tier else None,
        "tier_id": tier,
        "is_workday": workday if known else None,
        "rate_profile": ("weekday" if workday else "weekend") if known else None,
        "rate_plan": plan_to_dict(PLAN),
        "electricity_price": electricity_price("ULO", tier, now),
        "next_rate_change": {**change, "target": targets.get(next_key)},
        "active_key": key,
        "target": targets.get(key),
    }
