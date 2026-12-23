"""Heat-only ULO decisions in isolated HA, including stale readings and ownership."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest
from homeassistant.exceptions import ConfigEntryError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.climado.const import (
    ELECTRIC_DAY,
    ELECTRIC_DEFAULTS,
    ELECTRIC_HEAT,
    ELECTRIC_OVERNIGHT,
    ELECTRIC_PEAK,
)
from custom_components.climado.electric import ElectricHeatCoordinator
from custom_components.climado.electric_plan import compatible, electric_schedule, valid_targets

ZONE = ZoneInfo("America/Toronto")
ATTRS = {
    "current_temperature": 10.9, "temperature": 9.0,
    "min_temp": 7, "max_temp": 35, "target_temp_step": 0.5,
    "temperature_unit": "°C", "hvac_modes": ["heat", "off"],
    "preset_mode": "home", "climate_mode": "Home", "supported_features": 411,
    "hvac_action": "idle", "equipment_running": "",
}


@pytest.mark.parametrize(("day", "workday", "tier", "target", "next_time", "next_target"), [
    ("2026-12-23 00:00", "on", "ultra_low", 9, "07:00", 8),
    ("2026-12-23 06:59", "on", "ultra_low", 9, "07:00", 8),
    ("2026-12-23 07:00", "on", "mid_peak", 8, "16:00", 7),
    ("2026-12-23 15:59", "on", "mid_peak", 8, "16:00", 7),
    ("2026-12-23 16:00", "on", "on_peak", 7, "21:00", 8),
    ("2026-12-23 20:59", "on", "on_peak", 7, "21:00", 8),
    ("2026-12-23 21:00", "on", "mid_peak", 8, "23:00", 9),
    ("2026-12-23 22:59", "on", "mid_peak", 8, "23:00", 9),
    ("2026-12-23 23:00", "on", "ultra_low", 9, "07:00", 8),
    ("2026-12-25 18:00", "off", "off_peak", 8, "23:00", 9),
    ("2026-12-26 16:00", "on", "off_peak", 8, "23:00", 9),
    ("2026-12-27 17:00", "unavailable", "off_peak", 8, "23:00", 9),
    ("2026-12-28 20:59", "off", "off_peak", 8, "23:00", 9),
    ("2026-12-23 17:00", None, None, None, "21:00", 8),
    ("2026-12-23 15:59", "unknown", None, 8, "16:00", None),
    ("2026-12-23 21:00", "unavailable", None, 8, "23:00", 9),
    ("2026-12-23 23:00", None, "ultra_low", 9, "07:00", 8),
])
def test_schedule(day, workday, tier, target, next_time, next_target):
    now = datetime.fromisoformat(day).replace(tzinfo=ZONE)
    plan = electric_schedule(now, workday, ELECTRIC_DEFAULTS)
    assert (plan["tier_id"], plan["target"]) == (tier, target)
    change = plan["next_rate_change"]
    when = datetime.fromisoformat(change["at"])
    assert when > now and when.astimezone(ZONE).strftime("%H:%M") == next_time
    assert change["target"] == next_target
    assert (plan["electricity_price"]["per_kwh"] is None) == (tier is None)


@pytest.mark.parametrize(("start", "hours"), [("2026-03-07", 7), ("2026-10-31", 9)])
def test_overnight_covers_both_clock_changes(start, hours):
    point = datetime.fromisoformat(start + "T23:00").replace(tzinfo=ZONE).astimezone(UTC)
    for minutes in range(0, hours * 60 + 1, 5):
        now = (point + timedelta(minutes=minutes)).astimezone(ZONE)
        result = electric_schedule(now, "off", ELECTRIC_DEFAULTS)
        if minutes < hours * 60:
            assert result["target"] == 9
            assert datetime.fromisoformat(result["next_rate_change"]["at"]) == point + timedelta(hours=hours)
        else:
            assert result["target"] == 8


@pytest.mark.parametrize("value", [6, 6.5, 7.25, 8.5, float("nan"), float("inf"), "7", True, None])
def test_invalid_peak(value):
    assert not valid_targets({**ELECTRIC_DEFAULTS, ELECTRIC_PEAK: value})


@pytest.mark.parametrize("attrs", [
    {"hvac_modes": ["off", "cool", "heat"]}, {"hvac_modes": []}, {"temperature_unit": "°F"},
    {"min_temp": 8}, {"max_temp": 8.5}, {"target_temp_step": 2}, {"target_temp_step": 0},
    {"min_temp": True}, {"min_temp": float("nan")}, {"target_temp_step": None},
    {"supported_features": 0}, {"supported_features": None}, {"supported_features": True},
    {"supported_features": -1}, {"restored": True},
])
def test_no_wrong_equipment_or_rounding(attrs):
    assert not compatible(SimpleNamespace(state="heat", attributes={**ATTRS, **attrs}),
                          ELECTRIC_DEFAULTS, system_unit="°C")


def test_omitted_climate_unit_uses_ha_celsius_only():
    state = SimpleNamespace(state="heat", attributes={**ATTRS})
    del state.attributes["temperature_unit"]
    assert compatible(state, ELECTRIC_DEFAULTS, system_unit="°C")
    assert not compatible(state, ELECTRIC_DEFAULTS, system_unit="°F")
    state.attributes["temperature_unit"] = "°C"
    assert not compatible(state, ELECTRIC_DEFAULTS, system_unit="°F")


@pytest.fixture
async def garage(engine, monkeypatch):
    e = engine
    e.clock.set("2026-12-23 16:05")
    e.entry.data = {
        "zone_type": ELECTRIC_HEAT, "climate_entity": "climate.test", "workday_sensor": "binary_sensor.day",
    }
    e.registry["binary_sensor.day"] = SimpleNamespace(platform="workday", disabled_by=None)
    monkeypatch.setattr(er, "async_get", lambda _: SimpleNamespace(async_get=e.registry.get))
    e.hass.states.async_set("binary_sensor.day", "on")

    def report(mode="heat", **attrs):
        e.hass.states.async_set("climate.test", mode, {**ATTRS, **attrs},
                                force_update=True, timestamp=e.clock.utcnow().timestamp())

    report()
    e.report = report
    e.edge = Mock(side_effect=lambda *a: Mock())
    monkeypatch.setattr("custom_components.climado.electric.async_track_point_in_time", e.edge)
    e.zone = ElectricHeatCoordinator(e.hass, e.entry)
    await e.zone.async_restore_runtime()
    await e.zone.async_refresh()
    yield e
    await e.zone.async_unload()


async def test_observation_then_peak_target_and_release(garage):
    e, c = garage, garage.zone
    assert c.data["mode"] == "monitoring" and c.data["target"] == 7
    assert c.data["electric"]["thermostat_target"] == 9
    assert not c.enabled and not e.service.called
    await c.async_set_enabled(True)
    e.service.assert_awaited_once_with(
        "climate", "set_temperature", {"entity_id": "climate.test", "temperature": 7}, blocking=True,
    )
    assert c.data["electric"]["hold_owned"] and c.data["mode"] == "scheduled"
    await c.async_refresh()
    assert e.service.await_count == 1
    await c.async_set_enabled(False)
    assert e.service.await_count == 2
    assert e.service.await_args.args == (
        "ecobee", "resume_program", {"entity_id": "climate.test", "resume_all": False})
    assert not c.data["electric"]["hold_owned"]


async def test_exact_edges_and_rate_targets_do_not_change_mode_or_fan(garage):
    e, c = garage, garage.zone
    e.clock.set("2026-12-23 06:55")
    e.report(preset_mode="sleep", climate_mode="Sleep")
    await c.async_set_enabled(True)
    assert not e.service.called
    for hour, expected in [(7, 8), (16, 7), (21, 8), (23, 9)]:
        e.clock.set(f"2026-12-23 {hour:02d}:00")
        e.report(**dict(c.feedback.cloud().attributes))
        await c.async_refresh()
        assert c.data["electric"]["thermostat_target"] == expected
        assert c.data["electric"]["hold_owned"]
    assert [call.args[2] for call in e.service.await_args_list] == [
        {"entity_id": "climate.test", "temperature": t} for t in [8, 7, 8, 9]]


@pytest.mark.parametrize("state", ["off", "unknown", "unavailable", "cool", "heat_cool"])
async def test_must_be_in_heat_to_arm(garage, state):
    garage.report(state)
    with pytest.raises(ServiceValidationError):
        await garage.zone.async_set_enabled(True)
    assert not garage.service.called


@pytest.mark.parametrize("preset", ["away", "vacation", "away_indefinitely", "temp", "custom", None])
async def test_respects_manual_and_vacation_even_if_same_temperature(garage, preset):
    e, c = garage, garage.zone
    await c.async_set_enabled(True)
    e.service.reset_mock()
    e.report(preset_mode=preset, temperature=8 if preset == "temp" else 7)
    await c.async_refresh()
    assert c.data["mode"] in ("manual_hold", "vacation")
    await c.async_set_enabled(False)
    assert not e.service.called


async def test_preexisting_setpoint_not_owned(garage):
    e, c = garage, garage.zone
    e.report(preset_mode="temp", temperature=7)
    await c.async_set_enabled(True)
    assert c.data["mode"] == "manual_hold"
    await c.async_set_enabled(False)
    assert not e.service.called


async def test_stale_report_then_recovery_and_deferred_release(garage):
    e, c = garage, garage.zone
    e.clock.set("2026-12-23 16:15")
    await c.async_refresh()
    assert c.data["mode"] == "stale"
    assert c.data["electric"]["thermostat_target"] is None
    with pytest.raises(ServiceValidationError):
        await c.async_set_enabled(True)
    e.report()
    await c.async_set_enabled(True)
    assert e.service.await_count == 1
    e.report("unavailable")
    await c.async_set_enabled(False)
    assert c.data["mode"] == "thermostat_unavailable" and e.service.await_count == 1
    e.report(preset_mode="temp", temperature=7)
    await c.async_refresh()
    assert e.service.await_count == 2 and e.service.await_args.args[1] == "resume_program"


async def test_unknown_workday_never_assumes_peak(garage):
    e, c = garage, garage.zone
    e.hass.states.async_set("binary_sensor.day", "unavailable")
    await c.async_set_enabled(True)
    assert c.data["mode"] == "workday_unknown" and not e.service.called
    e.hass.states.async_set("binary_sensor.day", "off")
    await c.async_refresh()
    assert c.data["electric"]["thermostat_target"] == 8


async def test_verified_storage_precedes_writes(garage, monkeypatch):
    e, c = garage, garage.zone
    save = c._store.async_save

    async def refuse_pending(data):
        if data["pending"]:
            raise OSError("disk full")
        await save(data)

    monkeypatch.setattr(c._store, "async_save", refuse_pending)
    await c.async_set_enabled(True)
    assert not e.service.called and not c.last_update_success


@pytest.mark.parametrize("change", ["off", "preset", "thermostat", "time", "workday"])
async def test_recheck_after_async_save(garage, monkeypatch, change):
    e, c = garage, garage.zone
    save = c._store.async_save

    async def changed(data):
        await save(data)
        if data["pending"]:
            if change == "off":
                e.report("off")
            if change == "preset":
                e.report(preset_mode="vacation")
            if change == "thermostat":
                e.registry["climate.test"].unique_id = "replacement"
            if change == "time":
                e.clock.set("2026-12-23 21:00")
            if change == "workday":
                e.hass.states.async_set("binary_sensor.day", "off")

    monkeypatch.setattr(c._store, "async_save", changed)
    await c.async_set_enabled(True)
    assert not e.service.called and not c.data["electric"]["command_pending"]


async def test_waits_for_a_real_report_and_survives_duplicate_enable(garage):
    e, c = garage, garage.zone
    e.service.side_effect = None
    await asyncio.gather(c.async_set_enabled(True), c.async_set_enabled(True))
    assert c.data["mode"] == "waiting" and not c.data["electric"]["hold_owned"]
    with pytest.raises(ServiceValidationError):
        await c.async_set_target(ELECTRIC_DAY, 7.5)
    await c.async_refresh()
    assert e.service.await_count == 1
    e.clock.set("2026-12-23 16:08")
    e.report(temperature=7, preset_mode="temp")
    await c.async_refresh()
    assert c.data["mode"] == "scheduled" and c.data["electric"]["hold_owned"]


@pytest.mark.parametrize("failure", ["timeout", "exception", "no_echo", "different", "restart"])
async def test_uncertain_delivery_never_retries_or_takes_ownership(garage, failure):
    e, c = garage, garage.zone
    e.service.side_effect = {"timeout": TimeoutError, "exception": RuntimeError}.get(failure)
    await c.async_set_enabled(True)
    if failure == "no_echo":
        e.clock.set("2026-12-23 16:16")
        e.report()
    if failure == "different":
        e.report(temperature=11, preset_mode="temp")
    if failure == "restart":
        await c.async_unload()
        c = e.zone = ElectricHeatCoordinator(e.hass, e.entry)
        await c.async_restore_runtime()
    await c.async_refresh()
    e.report(temperature=7, preset_mode="temp")
    await c.async_refresh()
    assert c.data["mode"] == "check_thermostat" and not c.enabled
    assert not c.data["electric"]["hold_owned"] and e.service.await_count == 1


async def test_targets_preserved_and_validated_before_any_control(garage):
    e, c = garage, garage.zone
    await c.async_set_target(ELECTRIC_DAY, 8.5)
    for key, value in [(ELECTRIC_PEAK, 9), (ELECTRIC_OVERNIGHT, 7), ("other", 8), (ELECTRIC_DAY, 8.2)]:
        with pytest.raises(ServiceValidationError):
            await c.async_set_target(key, value)
    assert not e.service.called
    await c.async_unload()
    c = e.zone = ElectricHeatCoordinator(e.hass, e.entry)
    await c.async_restore_runtime()
    assert not c.enabled and c.targets == {**ELECTRIC_DEFAULTS, ELECTRIC_DAY: 8.5}
    c._store.async_load = AsyncMock(return_value={**c._state, "device": ["different"]})
    with pytest.raises(ConfigEntryError):
        await c.async_restore_runtime()


@pytest.mark.parametrize("bad", [
    {"owned": True}, {"owned": 6}, {"owned": 9.3}, {"enabled": "true"}, {"review": 1},
    {"review": True, "enabled": True}, {"review": True, "owned": 7},
    {"targets": {**ELECTRIC_DEFAULTS, ELECTRIC_PEAK: 12}},
])
async def test_corrupt_settings_cannot_claim_a_hold_or_arm(garage, bad):
    c = garage.zone
    c._store.async_load = AsyncMock(return_value={**c._state, **bad})
    with pytest.raises(ConfigEntryError):
        await c.async_restore_runtime()
    assert not garage.service.called


@pytest.mark.parametrize("attrs", [
    {"temperature": None}, {"temperature": float("nan")}, {"current_temperature": "unknown"},
    {"current_temperature": True}, {"current_temperature": float("inf")},
])
async def test_invalid_readings_pause_without_reporting_old_temperature(garage, attrs):
    e, c = garage, garage.zone
    e.report(**attrs)
    await c.async_refresh()
    assert c.data["mode"] == "invalid_reading" and not c.data["electric"]["room_temperature"]
    with pytest.raises(ServiceValidationError):
        await c.async_set_enabled(True)
    assert not e.service.called


async def test_whole_degree_equipment_does_not_round_to_a_different_target(garage):
    e, c = garage, garage.zone
    e.report(target_temp_step=1)
    with pytest.raises(ServiceValidationError, match="range and step"):
        await c.async_set_target(ELECTRIC_DAY, 8.5)
    assert c.targets == ELECTRIC_DEFAULTS and not e.service.called


@pytest.mark.parametrize("problem", ["off", "vacation", "replacement"])
async def test_conflict_during_delivery_stops_without_retry(garage, problem):
    e, c = garage, garage.zone
    e.service.side_effect = None
    await c.async_set_enabled(True)
    if problem == "replacement":
        e.registry["climate.test"].unique_id = "other"
    elif problem == "off":
        e.report("off")
    else:
        e.report(preset_mode="vacation")
    await c.async_refresh()
    e.report()
    await c.async_refresh()
    assert not c.enabled and e.service.await_count == 1
    assert c.data["mode"] == "check_thermostat" and not c.data["electric"]["hold_owned"]


async def test_immediate_native_cancellation_stops_a_hold_loop(garage):
    e, c = garage, garage.zone
    await c.async_set_enabled(True)
    e.report()
    for _ in range(3):
        await c.async_refresh()
    assert not c.enabled and c.data["mode"] == "check_thermostat" and e.service.await_count == 1
    await c.async_set_enabled(True)
    assert c.enabled and c.data["mode"] == "scheduled" and e.service.await_count == 2


async def test_disable_while_saving_a_hold_has_priority(garage, monkeypatch):
    e, c = garage, garage.zone
    saving, finish = asyncio.Event(), asyncio.Event()
    save = c._store.async_save

    async def delayed(data):
        if data["pending"]:
            saving.set()
            await finish.wait()
        await save(data)

    monkeypatch.setattr(c._store, "async_save", delayed)
    async with asyncio.timeout(5):
        arming = asyncio.create_task(c.async_set_enabled(True))
        await saving.wait()
        stop = asyncio.create_task(c.async_set_enabled(False))
        await asyncio.sleep(0)
        finish.set()
        await asyncio.gather(arming, stop)
    assert not e.service.called and not c.enabled and not c.data["electric"]["command_pending"]


async def test_disable_during_delivery_releases_only_after_a_matching_report(garage):
    e, c = garage, garage.zone
    e.service.side_effect = None
    await c.async_set_enabled(True)
    await c.async_set_enabled(False)
    await c.async_set_enabled(False)
    assert not c.enabled and e.service.await_count == 1
    e.report(preset_mode="temp", temperature=7)
    await c.async_refresh()
    assert e.service.await_count == 2 and e.service.await_args.args[1] == "resume_program"
    assert c.data["mode"] == "releasing"
    e.report()
    await c.async_refresh()
    assert c.data["mode"] == "monitoring" and e.service.await_count == 2


async def test_rate_edge_wakes_without_new_state_and_unload_cancels_all_timers(garage):
    e, c = garage, garage.zone
    e.clock.set("2026-12-23 15:59")
    e.report(temperature=8)
    await c.async_set_enabled(True)
    _, callback, due = e.edge.call_args.args
    assert due == datetime.fromisoformat("2026-12-23T21:00:00Z") and not e.service.called
    e.clock.set("2026-12-23 16:00")
    callback(due)
    await e.hass.async_block_till_done()
    assert e.service.await_count == 1 and e.service.await_args.args[2]["temperature"] == 7
    cancel = c._cancel
    await c.async_unload()
    cancel.assert_called_once()
    callback(due)
    c._observed(None)
    await c.async_refresh()
    with pytest.raises(ServiceValidationError):
        await c.async_set_enabled(False)
    await e.hass.async_block_till_done()
    assert e.service.await_count == 1


async def test_restored_reports_and_disconnected_calendar_do_not_authorize_commands(garage):
    e, c = garage, garage.zone
    e.report(restored=True)
    with pytest.raises(ServiceValidationError):
        await c.async_set_enabled(True)
    e.report()
    e.hass.states.async_set(c.workday, "on", {"restored": True})
    await c.async_set_enabled(True)
    assert c.data["mode"] == "workday_unknown" and not e.service.called
    e.hass.states.async_set(c.workday, "on")
    e.registry[c.workday].disabled_by = "user"
    await c.async_refresh()
    assert not e.service.called
    e.registry[c.workday].disabled_by = None
    await c.async_refresh()
    assert e.service.await_count == 1


async def test_offline_briefly_while_waiting_does_not_repeat_or_cancel_the_hold(garage):
    e, c = garage, garage.zone
    e.service.side_effect = None
    await c.async_set_enabled(True)
    e.report("unavailable")
    await c.async_refresh()
    assert c.data["electric"]["command_pending"] and c.enabled
    e.clock.set("2026-12-23 16:10")
    e.report(preset_mode="temp", temperature=7)
    await c.async_refresh()
    assert c.data["mode"] == "scheduled" and e.service.await_count == 1


async def test_unload_and_disable_interlock_prevent_dispatch(garage, monkeypatch):
    e, c = garage, garage.zone
    entered, finish = asyncio.Event(), asyncio.Event()
    save = c._store.async_save

    async def delayed(data):
        if data["pending"]:
            entered.set()
            await finish.wait()
        await save(data)

    monkeypatch.setattr(c._store, "async_save", delayed)
    async with asyncio.timeout(5):
        activate = asyncio.create_task(c.async_set_enabled(True))
        await entered.wait()
        unload = asyncio.create_task(c.async_unload())
        await asyncio.sleep(0)
        finish.set()
        await asyncio.gather(activate, unload)
    assert c.closed and not c._state["pending"] and not e.service.called
    await c._send(c.feedback.cloud(), 7)
    assert not e.service.called
