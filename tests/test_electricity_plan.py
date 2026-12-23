"""Ontario schedules, dated prices, and persisted plan changes."""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.climado.rate import (
    default_tou_plan,
    default_ulo_plan,
    electricity_price,
)
from custom_components.climado.select import ClimadoElectricityPlanSelect

ZONE = ZoneInfo("America/Toronto")


@pytest.mark.parametrize("date,hour,tier", [
    ("2026-10-21", 6, "off_peak"), ("2026-10-21", 7, "mid_peak"),
    ("2026-10-21", 11, "on_peak"), ("2026-10-21", 17, "mid_peak"),
    ("2026-10-21", 19, "off_peak"), ("2026-11-02", 7, "on_peak"),
    ("2026-11-02", 11, "mid_peak"), ("2026-11-02", 17, "on_peak"),
    ("2026-11-02", 19, "off_peak"), ("2027-04-30", 12, "mid_peak"),
    ("2027-05-03", 12, "on_peak"),
])
def test_tou_summer_winter_boundaries(date, hour, tier):
    now = datetime.fromisoformat(date).replace(hour=hour, tzinfo=ZONE)
    assert default_tou_plan(now).tier_at(now, True).tier_id == tier
    assert default_tou_plan(now).tier_at(now, False).tier_id == "off_peak"


@pytest.mark.parametrize("plan,tier,before,after", [
    ("ULO", "ultra_low", .039, .037), ("ULO", "off_peak", .098, .091),
    ("ULO", "mid_peak", .157, .146), ("ULO", "on_peak", .391, .377),
    ("TOU", "off_peak", .098, .091), ("TOU", "mid_peak", .157, .146),
    ("TOU", "on_peak", .203, .189),
])
def test_november_prices_do_not_apply_early(plan, tier, before, after):
    edge = datetime(2026, 11, 1, tzinfo=ZONE)
    assert electricity_price(plan, tier, edge - timedelta(seconds=1))["per_kwh"] == before
    assert electricity_price(plan, tier, edge)["per_kwh"] == after


def test_unknown_expired_or_incompatible_prices_are_not_invented():
    for plan, tier, year in [("TOU", "ultra_low", 2026), ("invalid", "off_peak", 2026),
                              ("ULO", "mid_peak", 2028), ("ULO", "mid_peak", 2024)]:
        data = electricity_price(plan, tier, datetime(year, 1, 1, tzinfo=ZONE))
        assert data["status"] == "unavailable"
        assert data["per_kwh"] is None


async def test_tou_plan_and_price_remain_visible_with_climado_disabled(engine):
    e = engine
    e.entry.options["electricity_plan"] = "TOU"
    e.c.enabled = False
    e.clock.set("2026-10-21T12:00:00")
    data = await e.c._async_update_data()
    assert data["tier_id"] == "on_peak"
    assert data["electricity_price"]["per_kwh"] == .203
    assert data["electricity_price"]["basis"] == "energy_only"
    assert data["rate_plan"]["weekend"] == [[0, 24, "off_peak"]]
    assert data["heat_advisory"]["reason"] == "rate_plan_mismatch"


async def test_midnight_changes_rates_and_schedules_next_refresh(engine):
    e = engine
    e.c.enabled = False
    e.clock.set("2026-10-31T23:59:59")
    before = await e.c._async_update_data()
    assert before["electricity_price"]["per_kwh"] == .039
    assert e.timer.call_args.args[2] == e.clock.utcnow() + timedelta(seconds=1)
    e.clock.value += timedelta(seconds=1)
    after = await e.c._async_update_data()
    assert after["electricity_price"]["per_kwh"] == .037


async def test_select_persists_without_losing_options_and_disables_ulo_automation(engine, monkeypatch):
    e = engine
    e.entry.options["heat_cost"] = {"enabled": False}
    e.c.auto_fuel.enabled = True
    update = Mock(side_effect=lambda entry, options: setattr(entry, "options", options))
    e.c.async_request_refresh = AsyncMock()
    select = ClimadoElectricityPlanSelect(e.c, e.entry)
    assert select.current_option == "ULO"
    with monkeypatch.context() as patch:
        patch.setattr(e.hass, "config_entries", Mock(async_update_entry=update))
        await select.async_select_option("TOU")
        assert select.current_option == "TOU"
        assert e.entry.options["heat_cost"] == {"enabled": False}
        assert not e.c.auto_fuel.enabled
        assert (await e.c.auto_fuel._store.async_load())["enabled"] is False
        await select.async_select_option("ULO")
    assert not e.c.auto_fuel.enabled  # No implicit reactivation.
    e.service.assert_not_called()


async def test_plan_cannot_change_during_handoff(engine):
    engine.c.auto_fuel.phase = "stopping"
    with pytest.raises(ServiceValidationError, match="finish"):
        await engine.c.async_set_electricity_plan("TOU")
    assert "electricity_plan" not in engine.entry.options


async def test_tou_cannot_enable_ulo_temperature_policy(engine):
    engine.entry.options["electricity_plan"] = "TOU"
    with pytest.raises(ServiceValidationError, match="ULO"):
        await engine.c.auto_fuel.set_enabled(True)
    engine.service.assert_not_called()


def test_ontario_hour_profiles_and_dated_prices():
    """Independent hourly cross-check for workday and nonworkday inputs."""
    zone = ZoneInfo("America/Toronto")
    ulo = default_ulo_plan(0, 0, 0)
    price_sets = [
        {"ultra_low": 0.039, "off_peak": 0.098, "mid_peak": 0.157, "on_peak": 0.391},
        {"ultra_low": 0.037, "off_peak": 0.091, "mid_peak": 0.146, "on_peak": 0.377},
    ]
    for d in range(365):
        date = datetime(2026, 1, 1, tzinfo=zone) + timedelta(days=d)
        tou = default_tou_plan(date)
        new = date.month >= 11
        summer = date.month in range(5, 11)
        for h in range(24):
            at = date + timedelta(hours=h, minutes=30)
            for workday in (True, False):
                overnight = h < 7 or h == 23
                expected = (
                    "ultra_low"
                    if overnight
                    else "off_peak"
                    if not workday
                    else "on_peak"
                    if h in range(16, 21)
                    else "mid_peak"
                )
                assert ulo.tier_at(at, workday).tier_id == expected
                assert (
                    electricity_price("ULO", expected, at)["per_kwh"]
                    == price_sets[int(new)][expected]
                )
                if not workday or h < 7 or h >= 19:
                    expected = "off_peak"
                else:
                    expected = "on_peak" if (11 <= h < 17) == summer else "mid_peak"
                assert tou.tier_at(at, workday).tier_id == expected
                expected_price = (
                    (0.189 if new else 0.203)
                    if expected == "on_peak"
                    else price_sets[int(new)][expected]
                )
                assert (
                    electricity_price("TOU", expected, at)["per_kwh"] == expected_price
                )


@pytest.mark.parametrize("stamp,tou,tier,expected", [
    ("2026-12-23T15:59", False, "on_peak", "2026-12-23T16:00"),
    ("2026-12-23T16:00", False, "mid_peak", "2026-12-23T21:00"),
    ("2026-12-25T23:15", False, "off_peak", "2026-12-26T07:00"),
    ("2026-12-27T23:15", False, "mid_peak", "2026-12-28T07:00"),
    ("2026-10-30T20:00", True, "on_peak", "2026-11-02T07:00"),
    ("2026-04-30T20:00", True, "mid_peak", "2026-05-01T07:00"),
    ("2026-03-07T23:55", False, "off_peak", "2026-03-08T07:00"),
    ("2026-10-31T23:55", False, "off_peak", "2026-11-01T07:00"),
])
async def test_card_next_rate_is_a_real_tier_change_across_nights_and_weekends(engine, stamp, tou, tier, expected):
    e = engine
    e.clock.set(stamp)
    e.entry.options["electricity_plan"] = "TOU" if tou else "ULO"
    e.c.enabled = False
    change = (await e.c._async_update_data())["next_rate_change"]
    assert change["tier_id"] == tier
    assert datetime.fromisoformat(change["at"]) == datetime.fromisoformat(expected).replace(tzinfo=ZONE)


async def test_next_rate_respects_external_workday_and_unpredictable_holidays(engine):
    e = engine
    e.clock.set("2026-12-23T23:10:00")
    e.entry.options["workday_sensor"] = "binary_sensor.workday"
    e.hass.states.async_set("binary_sensor.workday", "on")
    assert (await e.c._async_update_data())["next_rate_change"] == {
        "label": "Rate change", "at": "2026-12-24T12:00:00+00:00",
    }
    e.entry.options["electricity_plan"] = "TOU"
    assert (await e.c._async_update_data())["next_rate_change"] == {
        "label": "Schedule refresh", "at": "2026-12-24T05:00:00+00:00",
    }


async def test_custom_plan_skips_adjacent_equal_blocks_and_handles_flat_rates(engine):
    e = engine
    e.clock.set("2026-12-23T06:00:00")
    profile = [[0, 7, "off_peak"], [7, 17, "off_peak"], [17, 24, "on_peak"]]
    e.entry.options["rate_plan"] = {"weekday": profile, "weekend": profile}
    assert (await e.c._async_update_data())["next_rate_change"]["at"] == "2026-12-23T22:00:00+00:00"
    profile[-1][-1] = "off_peak"
    assert (await e.c._async_update_data())["next_rate_change"] is None
