"""TOU/ULO rate engine for Climado.

Generalized model: an ordered set of price *tiers* (each with a relative
``rank``), a weekly time->tier schedule with separate weekday and
weekend/holiday profiles, a per-tier *coast* allowance (let the house drift in
the comfort-degrading direction during expensive tiers) and a per-tier
*pre-condition* (pre-cool/pre-heat before entering a more-expensive tier).

For M1 the schedule is the Ontario ULO layout; only the on-peak coast and
pre-cool knobs are user-tunable. M2/M3 generalize to a fully editable plan.

All offsets here are expressed in COOLING orientation:
    positive offset  => warmer target (coast)
    negative offset  => cooler target (pre-cool)
Heating profiles use zero offsets.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from itertools import pairwise

from .schedule import instant, wall_time


@dataclass(frozen=True)
class Tier:
    """A single price tier."""

    tier_id: str
    name: str
    rank: int  # higher == more expensive
    coast_offset: float = 0.0  # magnitude; warmer when cooling
    precool_lead: int = 0  # minutes before this tier starts
    precool_depth: float = 0.0  # magnitude; cooler when cooling


@dataclass(frozen=True)
class RatePlan:
    """A weekly rate plan."""

    tiers: dict[str, Tier]
    weekday: list[tuple[time, time, str]]  # (start, end-exclusive, tier_id)
    weekend: list[tuple[time, time, str]]

    def _blocks(self, is_workday: bool) -> list[tuple[time, time, str]]:
        return self.weekday if is_workday else self.weekend

    def transitions(self, when, is_workday):
        """A skipped block and its successor can share the same instant."""
        return {
            wall_time(when.date(), start, when.tzinfo): self.tiers[tier_id]
            for start, _end, tier_id in self._blocks(is_workday)
        }

    def tier_at(self, when: datetime, is_workday: bool) -> Tier:
        point = instant(when)
        return next(tier for start, tier in reversed(self.transitions(when, is_workday).items())
                    if start <= point)

    def next_higher_boundary(self, when: datetime, is_workday: bool):
        """Return the next more expensive tier today and elapsed seconds to it."""
        current, point = self.tier_at(when, is_workday), instant(when)
        for start, tier in self.transitions(when, is_workday).items():
            if start > point and tier.rank > current.rank:
                return tier, (start - point).total_seconds()
        return None

    def next_change(self, when: datetime, is_workday: bool, *, tou=False, workday_sensor=False):
        """The next different tier, independent of sleep and pre-cooling.

        A workday binary sensor only describes today. When tomorrow's
        profiles disagree, report just what is known until midnight.
        """
        current = self.tier_at(when, is_workday).tier_id
        point = instant(when)
        for days in range(8):
            day = when + timedelta(days=days)
            plan = default_tou_plan(day) if days and tou else self
            profiles = [is_workday] if not days else ([False, True] if workday_sensor else [day.weekday() < 5])
            changes = [
                next(((start, tier) for start, tier in plan.transitions(day, profile).items()
                      if start > point and tier.tier_id != current), None)
                for profile in profiles
            ]
            if not any(changes):
                continue
            if len(changes) > 1 and changes[0] != changes[1]:
                if all(changes) and changes[0][0] == changes[1][0]:
                    return {"at": changes[0][0].isoformat(), "label": "Rate change"}
                return {"at": wall_time(day.date(), time.min, day.tzinfo).isoformat(), "label": "Schedule refresh"}
            start, tier = changes[0]
            return {"at": start.isoformat(), "label": tier.name, "tier_id": tier.tier_id}
        return None


def rate_offset(plan: RatePlan, when: datetime, is_workday: bool) -> tuple[float, str]:
    """Resolve the cooling-oriented offset and a human reason at ``when``.

    Pre-condition (cooling deeper) takes precedence over the current tier's
    coast when we are inside the lead window before a more-expensive tier.
    """
    current = plan.tier_at(when, is_workday)
    nb = plan.next_higher_boundary(when, is_workday)
    if nb is not None:
        tier, seconds = nb
        if tier.precool_lead > 0 and 0 <= seconds <= tier.precool_lead * 60:
            return -abs(tier.precool_depth), f"precool:{tier.tier_id}"
    if current.coast_offset:
        return abs(current.coast_offset), f"coast:{current.tier_id}"
    return 0.0, f"tier:{current.tier_id}"


KNOWN_TIERS = ("ultra_low", "off_peak", "mid_peak", "on_peak")
_TIER_META = {
    "ultra_low": ("Ultra-low overnight", 0),
    "off_peak": ("Off-peak", 1),
    "mid_peak": ("Mid-peak", 2),
    "on_peak": ("On-peak", 3),
}
_EOD = time(23, 59, 59)


def _tiers(onpeak_coast: float, precool_lead: int, precool_depth: float) -> dict[str, Tier]:
    """The standard four tiers; on-peak carries the tunable coast/pre-cool."""
    out: dict[str, Tier] = {}
    for tid, (name, rank) in _TIER_META.items():
        if tid == "on_peak":
            out[tid] = Tier(
                tid, name, rank,
                coast_offset=onpeak_coast,
                precool_lead=precool_lead,
                precool_depth=precool_depth,
            )
        else:
            out[tid] = Tier(tid, name, rank)
    return out


def _hour_to_time(h) -> time:
    h = int(h)
    return _EOD if h >= 24 else time(h, 0)


def _time_to_hour(t: time) -> int:
    return 24 if (t.hour == 23 and t.minute >= 59) else t.hour


def normalize_schedule(rows) -> list[list]:
    """Validate [[start_hour, end_hour, tier_id], ...]; raise ValueError if bad.

    Returns the blocks sorted chronologically and requires full, gap-free
    coverage of 00-24 — ``tier_at``/``next_higher_boundary`` assume ordered,
    contiguous blocks.
    """
    out: list[list] = []
    for row in rows:
        if not isinstance(row, (tuple, list)) or len(row) != 3:
            raise ValueError(f"rate block must be [start, end, tier]: {row!r}")
        start, end, tid = row
        if any(type(value) is not int for value in (start, end)):
            raise ValueError("Rate boundaries must be whole hours from 0 to 24")
        if tid not in KNOWN_TIERS:
            raise ValueError(f"unknown tier {tid!r}")
        if not (0 <= start < end <= 24):
            raise ValueError(f"invalid hours {start}-{end}")
        out.append([start, end, tid])
    if not out:
        raise ValueError("empty schedule")
    out.sort(key=lambda r: r[0])
    if out[0][0] != 0 or out[-1][1] != 24:
        raise ValueError("schedule must cover 00:00-24:00")
    for prev, nxt in pairwise(out):
        if nxt[0] != prev[1]:
            raise ValueError(f"schedule gap/overlap at hour {nxt[0]}")
    return out


def plan_from_schedule(weekday, weekend, onpeak_coast, precool_lead, precool_depth) -> RatePlan:
    """Build a plan from arbitrary hour->tier schedules."""
    blocks = lambda rows: [(_hour_to_time(s), _hour_to_time(e), t) for s, e, t in rows]
    return RatePlan(
        tiers=_tiers(onpeak_coast, precool_lead, precool_depth),
        weekday=blocks(normalize_schedule(weekday)),
        weekend=blocks(normalize_schedule(weekend)),
    )


def plan_to_dict(plan: RatePlan) -> dict:
    """Serialize a plan's schedules back to hour-int blocks (for the UI)."""
    rows = lambda blocks: [[_time_to_hour(s), _time_to_hour(e), t] for s, e, t in blocks]
    return {"weekday": rows(plan.weekday), "weekend": rows(plan.weekend)}


def default_ulo_plan(onpeak_coast: float, precool_lead: int, precool_depth: float) -> RatePlan:
    """Ontario ULO preset with user-tunable on-peak coast / pre-cool."""
    weekday = [
        [0, 7, "ultra_low"],
        [7, 16, "mid_peak"],
        [16, 21, "on_peak"],
        [21, 23, "mid_peak"],
        [23, 24, "ultra_low"],
    ]
    weekend = [
        [0, 7, "ultra_low"],
        [7, 23, "off_peak"],
        [23, 24, "ultra_low"],
    ]
    return plan_from_schedule(weekday, weekend, onpeak_coast, precool_lead, precool_depth)


def default_tou_plan(when, onpeak_coast=0, precool_lead=0, precool_depth=0):
    """Ontario TOU: winter Nov-Apr, summer May-Oct; holidays use weekend."""
    winter = when.month in (11, 12, 1, 2, 3, 4)
    morning, daytime = ("on_peak", "mid_peak") if winter else ("mid_peak", "on_peak")
    return plan_from_schedule(
        [[0, 7, "off_peak"], [7, 11, morning], [11, 17, daytime],
         [17, 19, morning], [19, 24, "off_peak"]],
        [[0, 24, "off_peak"]], onpeak_coast, precool_lead, precool_depth,
    )


# Energy-only RPP rates in CAD/kWh. Expire rather than silently extending rates.
# https://www.oeb.ca/consumer-information-and-protection/electricity-rates/historical-electricity-rates
# https://www.oeb.ca/newsroom/2026/ontario-energy-board-announces-changes-electricity-prices-households-small-businesses
ENERGY_RATES = (
    (date(2025, 11, 1), date(2026, 11, 1), {
        "ULO": dict(zip(KNOWN_TIERS, (0.039, 0.098, 0.157, 0.391))),
        "TOU": {"off_peak": 0.098, "mid_peak": 0.157, "on_peak": 0.203},
    }),
    (date(2026, 11, 1), date(2027, 11, 1), {
        "ULO": dict(zip(KNOWN_TIERS, (0.037, 0.091, 0.146, 0.377))),
        "TOU": {"off_peak": 0.091, "mid_peak": 0.146, "on_peak": 0.189},
    }),
)


def electricity_price(plan, tier, when):
    """Return dated energy prices, without delivery, tax or rebate estimates."""
    base = {"plan": plan, "tier_id": tier, "currency": "CAD", "basis": "energy_only",
            "per_kwh": None, "status": "unavailable"}
    for start, end, prices in ENERGY_RATES:
        if start <= when.date() < end and tier in prices.get(plan, {}):
            return {**base, "status": "ready", "per_kwh": prices[plan][tier],
                    "valid_from": start.isoformat(), "valid_until": end.isoformat()}
    return base
