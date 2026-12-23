"""Verify elapsed time and local daily rules across daylight saving transitions."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.climado.rate import plan_from_schedule, rate_offset
from custom_components.climado.schedule import next_wall, wall_time, window_start

ZONE = ZoneInfo("America/Toronto")


def local(y, m, d, h=0, minute=0, fold=0):
    return datetime(y, m, d, h, minute, tzinfo=ZONE, fold=fold)


@pytest.mark.parametrize("which", ["spring", "autumn"])
def test_every_minute_near_toronto_change_has_a_future_wakeup_and_one_night_end(which):
    # Traverse in real elapsed time, including both occurrences of 01:00.
    if which == "autumn":
        start = local(2026, 11, 1)
        boundary = time(1, 30)
        cutoff = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    else:
        start = local(2026, 3, 8)
        boundary = time(2, 30)
        cutoff = datetime(2026, 3, 8, 7, tzinfo=UTC)
    for minute in range(6 * 60):
        instant = start.astimezone(UTC) + timedelta(minutes=minute)
        now = instant.astimezone(ZONE)
        awake = next_wall(now, boundary)
        assert awake > instant
        assert awake == cutoff if instant < cutoff else awake.date() > cutoff.date()
        assert (window_start(now, time(22), boundary) is not None) == (instant < cutoff)
        for edge in (time(0), time(1), time(1, 15), time(2), time(2, 59), time(3), time(6, 45)):
            assert next_wall(now, edge) > instant


def test_autumn_fold_does_not_replay_hour_or_prematurely_precool():
    rows = [[0, 1, "ultra_low"], [1, 2, "off_peak"], [2, 24, "on_peak"]]
    plan = plan_from_schedule(rows, rows, 1, 30, 2)
    first, second = (local(2026, 11, 1, 1, 45, fold) for fold in (0, 1))
    for now, seconds in ((first, 4500), (second, 900)):
        assert plan.tier_at(now, True).tier_id == "off_peak"
        assert plan.next_higher_boundary(now, True)[1] == seconds
    assert rate_offset(plan, first, True) == (0, "tier:off_peak")
    assert rate_offset(plan, second, True) == (-2, "precool:on_peak")
    assert window_start(second, time(1, 20), time(1, 40)) is None


async def test_skipped_peak_never_precools_or_appears_on_card(engine):
    e = engine
    e.clock.set("2026-03-08T01:55:00")
    rows = [[0, 2, "ultra_low"], [2, 3, "on_peak"], [3, 24, "off_peak"]]
    e.entry.options["rate_plan"] = {"weekday": rows, "weekend": rows}
    e.c.tunables.update(night_start="00:00:00", night_end="00:00:00", precool_lead=30, precool_depth=2)
    plan = e.c._plan()
    assert rate_offset(plan, e.clock.value, True) == (0, "tier:ultra_low")
    for profile in (True, False):
        tier, seconds = plan.next_higher_boundary(e.clock.value, profile)
        assert tier.tier_id == "off_peak" and seconds == 300
        assert plan.tier_at(local(2026, 3, 8, 3), profile).tier_id == "off_peak"
    await e.c.async_refresh()
    assert e.c.data["next_transition"] == {"label": "Off-peak", "at": "2026-03-08T07:00:00+00:00"}
    assert e.timer.call_args.args[2] == e.clock.utcnow() + timedelta(minutes=5)


def test_partial_hour_gap_uses_first_representable_wall_minute():
    zone = ZoneInfo("Australia/Lord_Howe")
    result = wall_time(date(2026, 10, 4), time(2, 15, 30), zone)
    assert result.astimezone(zone).time() == time(2, 30)


@pytest.mark.parametrize(
    "rows",
    [
        [[0, 1.5, "off_peak"], [1.5, 24, "mid_peak"]],
        [[0, 1, "ultra_low"], [2, 24, "off_peak"]],
        [[0, 10, "off_peak"], [9, 24, "off_peak"]],
        [[False, 24, "ultra_low"]],
        [[0, 24, "bogus"]],
    ],
)
def test_corrupt_stored_schedule_cannot_enter_transition_calculations(rows):
    with pytest.raises(ValueError):
        plan_from_schedule(rows, rows, 1, 30, 2)


@pytest.mark.parametrize("mode,boundary", [("home", "night_start"), ("sleep", "night_end")])
async def test_timed_override_expires_on_first_occurrence_and_does_not_return(engine, mode, boundary):
    e = engine
    e.clock.set("2026-11-01T00:30:00")
    e.c.set_tunable(boundary, "01:30:00")
    e.c.set_manual_mode(mode)
    expiry = e.c.manual_mode_until
    assert expiry == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    e.clock.value = local(2026, 11, 1, 1, 30, 0)
    await e.c.async_refresh()
    assert e.c.manual_mode == "auto"
    e.clock.value = local(2026, 11, 1, 1, 5, 1)
    e.c.restore_manual_mode(mode, expiry)
    assert e.c.manual_mode == "auto"
    e.c.set_manual_mode(mode)
    assert e.c.manual_mode_until == datetime(2026, 11, 2, 6, 30, tzinfo=UTC)
