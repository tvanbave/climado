"""Explicit return-home actions must leave away holds and respect HVAC guards."""
import asyncio
from datetime import timedelta

import pytest
from homeassistant.exceptions import ServiceValidationError


async def away_state(e, kind, hvac="cool"):
    e.entry.options["heating_enabled"] = True
    climate = e.hass.states.get("climate.test")
    e.hass.states.async_set("climate.test", hvac, {**climate.attributes, "temperature_unit": "°C"})
    e.hass.states.async_set("person.test", "not_home")
    if kind == "automatic_away":
        e.c._occupied = False
        e.c._absence_since = e.clock.utcnow() - timedelta(hours=1)
    elif kind == "vacation_switch":
        e.c.vacation = True
    else:
        e.c.set_manual_mode(kind)
    await e.c.async_refresh()


@pytest.mark.parametrize("hvac", ["heat", "cool"])
@pytest.mark.parametrize("kind", ["away", "automatic_away", "vacation", "vacation_switch"])
async def test_heading_home_leaves_away_hold_and_applies_seasonal_target(engine, kind, hvac):
    e = engine
    await away_state(e, kind, hvac)
    assert e.c.data["mode"] in ("away", "vacation")
    assert await e.c.async_heading_home()
    await e.c.async_refresh()
    assert e.c.data["mode"] == "pre_arrival"
    assert e.c.data["target"] == (20 if hvac == "heat" else 23)
    assert e.c.manual_mode == "auto"
    assert not e.c.vacation
    assert e.c.data["prearrival_active"]
    calls = e.service.await_count
    assert not await e.c.async_heading_home()  # An active timer cannot be extended by double clicks.
    assert e.service.await_count == calls
    e.clock.value += timedelta(hours=2)
    await e.c.async_refresh()
    assert not e.c.data["prearrival_active"]
    assert e.c.data["mode"] == "away"


@pytest.mark.parametrize("kind", ["home", "sleep", "auto"])
async def test_heading_home_cannot_start_from_home_or_sleep(engine, kind):
    e = engine
    e.c.set_manual_mode(kind)
    await e.c.async_refresh()
    e.service.reset_mock()
    assert not await e.c.async_heading_home()
    assert not e.c._prearrival_active()
    e.service.assert_not_called()


@pytest.mark.parametrize("blocked", ["disabled", "off", "windows", "pending", "fuel_transition", "mode_changed"])
async def test_heading_home_rechecks_guards_before_clearing_away(engine, blocked):
    e = engine
    await away_state(e, "away")
    if blocked == "disabled":
        e.c.enabled = False
    elif blocked == "off":
        e.hass.states.async_set("climate.test", "off")
    elif blocked == "windows":
        e.c.windows.manual = True
    elif blocked == "pending":
        e.c.system.pending = {"mode": "heat"}
    elif blocked == "fuel_transition":
        e.c.auto_fuel.phase = "stopping"
    else:
        e.c.set_manual_mode("home")  # The published away state has not refreshed yet.
    e.service.reset_mock()
    assert not await e.c.async_heading_home()
    assert not e.c._prearrival_active()
    assert e.c.manual_mode == ("home" if blocked == "mode_changed" else "away")
    e.service.assert_not_called()
    e.c.system.pending = None


@pytest.mark.parametrize("hvac,role,expected_away", [("heat", "heat_prearrival", 17), ("cool", "prearrival_target", 28)])
async def test_trip_keeps_original_target_and_adds_time_to_deadline(engine, hvac, role, expected_away):
    e = engine
    await away_state(e, "automatic_away", hvac)
    start = e.clock.utcnow()
    e.c.set_tunable("prearrival_lead_minutes", 180)
    e.c.set_tunable(role, 21.5)
    assert await e.c.async_heading_home()
    await e.c.async_refresh()
    old = e.c.data["prearrival_until"]
    assert old == (start + timedelta(hours=3)).isoformat()
    assert e.c.data["prearrival_away_target"] == expected_away
    e.clock.value += timedelta(minutes=143)
    e.c.set_tunable("prearrival_lead_minutes", 90)
    e.c.set_tunable(role, 22)
    await e.c.async_refresh()
    e.service.reset_mock()
    await e.c.async_extend_prearrival(old)
    await e.c.async_refresh()
    assert e.c.data["prearrival_started_at"] == start.isoformat()
    assert e.c.data["prearrival_target"] == e.c.data["target"] == 21.5
    assert e.c.data["prearrival_until"] == (start + timedelta(minutes=210)).isoformat()
    e.service.assert_not_called()
    e.clock.value += timedelta(minutes=37)
    await e.c.async_refresh()
    assert e.c.data["mode"] == "pre_arrival"
    e.clock.value += timedelta(minutes=30)
    await e.c.async_refresh()
    assert e.c.data["mode"] == "away" and e.c.data["target"] == expected_away
    assert e.c.data["prearrival_result"] == {"reason": "expired", "at": e.clock.utcnow().isoformat()}
    assert e.c.data["prearrival_started_at"] is e.c.data["prearrival_target"] is None
    assert await e.c.async_heading_home()
    await e.c.async_refresh()
    assert e.c.data["prearrival_result"] is None
    assert e.c.data["prearrival_target"] == 22
    assert e.c.data["prearrival_until"] == (e.clock.utcnow() + timedelta(minutes=90)).isoformat()


async def test_two_cards_can_only_extend_one_deadline_once(engine):
    e = engine
    await away_state(e, "automatic_away", "heat")
    e.c.set_tunable("prearrival_lead_minutes", 330)
    assert await e.c.async_heading_home()
    await e.c.async_refresh()
    deadline = e.c.data["prearrival_until"]
    results = await asyncio.gather(*(e.c.async_extend_prearrival(deadline) for _ in range(2)), return_exceptions=True)
    assert sum(isinstance(x, ServiceValidationError) for x in results) == 1
    assert results.count(None) == 1
    await e.c.async_refresh()
    assert e.c._prearrival_until == e.clock.utcnow() + timedelta(hours=6)
    with pytest.raises(ServiceValidationError, match="six hours"):
        await e.c.async_extend_prearrival(e.c.data["prearrival_until"])
    assert e.c.tune("prearrival_lead_minutes", 0) == 330
    assert e.c.start_prearrival(lead_minutes=720, force=True)  # Legacy service remains compatible.
    assert e.c._prearrival_until == e.clock.utcnow() + timedelta(hours=12)


@pytest.mark.parametrize("block", [
    "expired", "cancelled", "arrival", "presence_unknown", "windows", "fuel", "system",
    "disabled", "manual", "vacation", "new_mode", "stale_deadline", "off", "busy", "shutdown",
])
async def test_extension_rechecks_live_state_and_never_resurrects_a_trip(engine, block):
    e = engine
    await away_state(e, "automatic_away")
    assert await e.c.async_heading_home()
    await e.c.async_refresh()
    deadline = e.c.data["prearrival_until"]
    if block == "expired":
        e.clock.value += timedelta(hours=2)
    elif block == "cancelled":
        e.c.clear_prearrival("cancelled")
    elif block in ("arrival", "presence_unknown"):
        e.hass.states.async_set("person.test", "home" if block == "arrival" else "unknown")
    elif block == "windows":
        e.c.windows.manual = True
    elif block == "fuel":
        e.c.auto_fuel.phase = "stopping"
    elif block == "system":
        e.c.system.pending = {"mode": "heat"}
    elif block == "disabled":
        e.c.enabled = False
    elif block == "manual":
        e.c.set_manual_mode("away")
    elif block == "vacation":
        e.c.vacation = True
    elif block in ("new_mode", "off"):
        e.hass.states.async_set("climate.test", "off" if block == "off" else "heat")
    elif block == "busy":
        e.c.dispatch.request_stop()
    elif block == "shutdown":
        e.c.closed = True
    else:
        deadline = "yesterday"
    previous = (e.c._prearrival_target, e.c._prearrival_until, e.c.manual_mode, e.c.vacation)
    e.service.reset_mock()
    with pytest.raises(ServiceValidationError):
        await e.c.async_extend_prearrival(deadline)
    assert previous == (e.c._prearrival_target, e.c._prearrival_until, e.c.manual_mode, e.c.vacation)
    e.service.assert_not_called()
    e.c.closed = False
    e.c.system.pending = None
    if block == "busy":
        e.c.dispatch.finish_stop()


async def test_arrival_result_is_brief_and_per_zone(engine):
    e = engine
    await away_state(e, "automatic_away", "heat")
    assert await e.c.async_heading_home()
    e.clock.value += timedelta(minutes=1)
    e.hass.states.async_set("person.test", "home")
    await e.c.async_refresh()
    assert e.c.data["mode"] == "home"
    assert e.c.data["prearrival_result"] == {"reason": "arrived", "at": e.clock.utcnow().isoformat()}
    assert not e.c.data["prearrival_active"]
    e.clock.value += timedelta(minutes=46)
    await e.c.async_refresh()
    assert e.c.data["prearrival_result"]["reason"] == "arrived"
    e.clock.value += timedelta(minutes=14)
    await e.c.async_refresh()
    assert e.c.data["prearrival_result"] is None


async def test_zero_duration_does_not_drop_vacation(engine):
    e = engine
    await away_state(e, "vacation_switch")
    e.c.set_tunable("prearrival_lead_minutes", 0)
    assert not await e.c.async_heading_home()
    assert e.c.vacation and not e.c._prearrival_active()


async def test_do_not_predict_away_before_delay_or_during_an_occupied_night(engine):
    e = engine
    e.clock.set("2026-09-07T23:10:00")
    await away_state(e, "away", "heat")
    assert await e.c.async_heading_home()
    await e.c.async_refresh()
    assert e.c.data["mode"] == "pre_arrival"
    assert not e.c.data.get("prearrival_away_target")
    e.clock.value += timedelta(hours=2)
    await e.c.async_refresh()
    assert e.c.data["mode"] == "sleep"


@pytest.mark.parametrize("day,wall_hour", [("2026-03-08", 4), ("2026-11-01", 2)])
async def test_extended_trip_uses_real_elapsed_time_through_clock_changes(engine, day, wall_hour):
    e = engine
    e.clock.set(day + "T00:30:00")
    # Establish absence before the night latch, then depart for home at 00:30.
    e.clock.value -= timedelta(hours=2)
    await away_state(e, "automatic_away", "heat")
    e.clock.value += timedelta(hours=2)
    await e.c.async_refresh()
    assert e.c.data["mode"] == "away"
    start = e.clock.utcnow()
    assert await e.c.async_heading_home()
    await e.c.async_refresh()
    await e.c.async_extend_prearrival(e.c.data["prearrival_until"])
    await e.c.async_refresh()
    deadline = e.c._prearrival_until
    assert deadline - start == timedelta(minutes=150)
    assert deadline.astimezone(e.clock.value.tzinfo).hour == wall_hour
    e.clock.value = (deadline - timedelta(seconds=1)).astimezone(e.clock.value.tzinfo)
    await e.c.async_refresh()
    assert e.c.data["mode"] == "pre_arrival"
    assert e.timer.call_args.args[2] == deadline
    e.clock.value = deadline.astimezone(e.clock.value.tzinfo)
    await e.c.async_refresh()
    assert e.c.data["prearrival_result"] == {"reason": "expired", "at": deadline.isoformat()}
    assert e.c.data["mode"] == "away"


async def test_night_without_established_absence_cannot_start_from_sleep(engine):
    e = engine
    e.clock.set("2026-11-01T00:30:00")
    await away_state(e, "automatic_away", "heat")  # Departure at 23:30, after bedtime.
    assert e.c.data["mode"] == "sleep" and not e.c.data["night_away_allowed"]
    assert not await e.c.async_heading_home()


async def test_extension_replaces_the_scheduled_boundary_and_preserves_custom_target(engine):
    e = engine
    await away_state(e, "automatic_away")
    assert e.c.start_prearrival(lead_minutes=5, target=24.5, force=True)
    await e.c.async_refresh()
    original = e.c._prearrival_until
    assert e.timer.call_args.args[2] == original
    e.clock.value += timedelta(minutes=4, seconds=59)
    await e.c.async_extend_prearrival(original.isoformat())
    await e.c.async_refresh()
    e.clock.value += timedelta(seconds=1)
    await e.c.async_refresh()
    assert e.c.data["target"] == 24.5
    assert e.c.data["prearrival_target"] == 24.5
    e.clock.value += timedelta(minutes=29)
    await e.c.async_refresh()
    assert e.timer.call_args.args[2] == original + timedelta(minutes=30)
    e.clock.value += timedelta(minutes=1)
    await e.c.async_refresh()
    assert not e.c.data["prearrival_active"] and e.c.data["mode"] == "away"


async def test_no_away_promise_during_short_trip_or_unknown_presence(engine):
    e = engine
    await away_state(e, "away")
    e.c.set_tunable("prearrival_lead_minutes", 15)
    assert await e.c.async_heading_home()
    await e.c.async_refresh()
    assert e.c.data["mode"] == "pre_arrival"
    assert not e.c.data.get("prearrival_away_target")
    e.hass.states.async_set("person.test", "unknown")
    await e.c.async_refresh()
    assert not e.c.data.get("prearrival_away_target")
    assert not e.c.data.get("prearrival_result")


async def test_preview_is_bounded_without_mutating_the_thermostat_command(engine):
    e = engine
    await away_state(e, "automatic_away", "heat")
    e.c.set_tunable("heat_away", 12)
    climate = e.hass.states.get("climate.test")
    e.hass.states.async_set("climate.test", "heat", {**climate.attributes, "min_temp": 16})
    assert await e.c.async_heading_home()
    await e.c.async_refresh()
    assert e.c.data["prearrival_away_target"] == 16 and e.c.data["target"] == 20
    previous = e.c._command_error
    assert e.c._bounded_target(float("nan"), preview=True) is None
    assert e.c._command_error == previous


async def test_a_real_hvac_interruption_is_distinct_from_expiry_or_arrival(engine):
    e = engine
    await away_state(e, "automatic_away", "heat")
    assert await e.c.async_heading_home()
    await e.c.async_refresh()
    e.hass.states.async_set("climate.test", "off")
    e.service.reset_mock()
    await e.c.async_refresh()
    assert e.c.data["prearrival_result"]["reason"] == "interrupted"
    assert not e.c.data["prearrival_active"]
    assert e.c.data["prearrival_until"] is None
    e.service.assert_not_called()
