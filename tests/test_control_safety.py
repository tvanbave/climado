"""Regression checks based on the review of v0.4.0b12. Only simulated hardware."""

import asyncio
import sys
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util.file import WriteError
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from test_auto_fuel import arm, failed_controller, report
from test_system import setup_system

from custom_components.climado.config_flow import _build_schema
from custom_components.climado.coordinator import ClimadoCoordinator


def tick(e, **kwargs):
    e.clock.value += timedelta(**kwargs)


def climate(e, mode=None, **changes):
    current = e.hass.states.get("climate.test")
    e.hass.states.async_set(
        "climate.test",
        mode or current.state,
        {**current.attributes, **changes},
        timestamp=e.clock.utcnow().timestamp(),
    )


def commands(e):
    return [call.args[:3] for call in e.service.await_args_list]


def fail_write():
    return AsyncMock(side_effect=WriteError("simulated storage write failure"))


@pytest.fixture
def ecobee_adapter(engine, monkeypatch):
    """Exercise HA's actual Ecobee platform with only the network client stubbed."""
    from types import ModuleType, SimpleNamespace

    client = ModuleType("pyecobee")
    for key in (
        "ECOBEE_API_KEY",
        "ECOBEE_PASSWORD",
        "ECOBEE_REFRESH_TOKEN",
        "ECOBEE_USERNAME",
    ):
        setattr(client, key, key)
    for key in (
        "EcobeeAuthFailedError",
        "EcobeeAuthMfaRequiredError",
        "EcobeeAuthUnknownError",
        "ExpiredTokenError",
    ):
        setattr(client, key, Exception)
    client.Ecobee = Mock
    monkeypatch.setitem(sys.modules, "pyecobee", client)
    from homeassistant.components.ecobee.climate import Thermostat

    thermostat_data = {
        "identifier": "test",
        "settings": {
            "heatStages": 1,
            "hasHeatPump": True,
            "coolStages": 1,
            "holdAction": "indefinite",
            "hvacMode": "cool",
        },
        "program": {
            "climates": [
                {"name": "Home", "climateRef": "home"},
                {"name": "Sleep", "climateRef": "sleep"},
            ],
            "currentClimateRef": "home",
        },
        "events": [],
        "runtime": {
            "connected": True,
            "desiredHeat": 680,
            "desiredCool": 750,
            "actualTemperature": 750,
        },
    }
    thermostat = Thermostat(SimpleNamespace(ecobee=Mock()), 0, thermostat_data, engine.hass)
    thermostat.hass = engine.hass
    return thermostat


@pytest.mark.parametrize("when", ["startup", "boundary"])
async def test_native_vacation_protected_from_scheduled_sleep(engine, ecobee_adapter, when):
    e = engine
    t = ecobee_adapter
    if when == "boundary":
        e.clock.set("2026-11-03T22:00:00")
        await e.c.async_refresh()
        tick(e, minutes=10)
    else:
        e.clock.set("2026-11-03T23:02:00")
    t.thermostat["events"] = [{"running": True, "type": "vacation", "name": "Holiday"}]
    assert t.preset_mode == "vacation"
    climate(e, preset_mode=t.preset_mode, temperature=27)

    async def forward(domain, service, data, **kwargs):
        assert (domain, service) == ("climate", "set_preset_mode")
        t.set_preset_mode(data["preset_mode"])

    e.service.side_effect = forward
    if when == "boundary":
        await e.c.async_refresh()
        assert e.c.data["reason"] == "native_vacation"
        e.clock.set("2026-11-03T23:00:00")
    await e.c.async_refresh()
    assert e.c.data["reason"] == "native_vacation"
    assert commands(e) == []
    t.data.ecobee.delete_vacation.assert_not_called()
    t.data.ecobee.set_climate_hold.assert_not_called()
    # Protection survives the morning boundary, pre-arrival and disable.
    e.clock.set("2026-11-04T07:02:00")
    e.c.set_manual_mode("away")
    assert not e.c.start_prearrival(force=True)
    await e.c.async_refresh()
    e.c.enabled = False
    e.hass.services.async_register("ecobee", "resume_program", AsyncMock())
    await e.c.async_refresh()
    assert commands(e) == []
    e.c.enabled = True
    e.service.side_effect = e.echo
    climate(e, preset_mode="home")
    await e.c.async_refresh()
    assert e.c.data["mode"] == "away" and commands(e)[-1][1] == "set_temperature"


async def test_vacation_blocks_automatic_stop_and_control(engine):
    e = engine
    await arm(e)
    tick(e, minutes=31)
    report(e)
    climate(e, preset_mode="vacation")
    await e.c.async_refresh()
    assert e.c.data["reason"] == "native_vacation"
    assert not e.c.auto_fuel.phase and not commands(e)


@pytest.mark.parametrize("source", ["gas", "heat_pump"])
async def test_ha_logged_write_error_must_prevent_start(engine, monkeypatch, caplog, source):
    e = engine
    setup_system(e)
    e.service.side_effect = None
    store = e.c.system._store
    with monkeypatch.context() as patch:
        patch.setattr(store, "_async_write_data", fail_write())
        with pytest.raises(OSError):
            await e.c.async_set_system_mode("heat", source)
    assert "Error writing config for climado.test.system" in caplog.text
    assert not commands(e) and e.c.system.pending is None and e.c.system.error
    await e.c.system.async_save()
    assert (await store.async_load())["error"] == e.c.system.error
    await e.c.async_set_system_mode("heat", source)
    assert (await store.async_load())["pending"]["source"] == source
    assert len(commands(e)) == 1


async def test_ha_logged_write_error_prevents_unsaved_window_pause(engine, monkeypatch):
    e = engine
    setup_system(e, mode="heat", aux="on")
    e.c.windows.aux_entity = e.c._aux_entity
    e.service.side_effect = None
    with monkeypatch.context() as patch:
        patch.setattr(e.c.windows._store, "_async_write_data", fail_write())
        with pytest.raises(OSError):
            await e.c.async_set_windows_open(True)
        assert not e.c.windows.busy
    await e.c.windows.async_set_active(True)
    with monkeypatch.context() as patch:
        patch.setattr(e.c.windows._store, "_async_write_data", fail_write())
        await e.c.async_refresh()
        assert e.c.windows.error and not e.c.windows.restore
    assert not commands(e)
    await e.c.async_refresh()
    assert (await e.c.windows._store.async_load())["restore"]["mode"] == "heat"
    assert commands(e)[0][2]["hvac_mode"] == "off"


async def test_ha_logged_write_error_cannot_reenable_automatic(engine, monkeypatch):
    e = engine
    await arm(e)
    with monkeypatch.context() as patch:
        patch.setattr(e.c.auto_fuel._store, "_async_write_data", fail_write())
        with pytest.raises(OSError):
            await e.c.auto_fuel.set_enabled(False)
    assert not e.c.auto_fuel.enabled and e.c.auto_fuel.error
    fresh = ClimadoCoordinator(e.hass, e.entry)
    try:
        await fresh.async_restore_runtime()
        assert not fresh.auto_fuel.enabled
    finally:
        await fresh.async_unload()
    assert not commands(e)


async def test_windows_waits_while_equipment_reports_heating(engine):
    e = engine
    e.service.side_effect = None
    setup_system(e, mode="heat", equipment="heatPump", action="heating", aux="off")
    e.c.windows.aux_entity = e.c._aux_entity
    await e.c.async_set_windows_open(True)
    tick(e, seconds=1)
    setup_system(e, mode="off", equipment="heatPump", action="heating", aux="off")
    await e.c.async_refresh()
    assert e.c.windows.restore["phase"] == "paused"
    tick(e, seconds=1)
    await e.c.async_set_windows_open(False)
    assert [x[2]["hvac_mode"] for x in commands(e)] == ["off"]
    assert e.c.data["running_source"] == "heat_pump"
    assert not e.c.data["system_control"]["can_start"]

    assert e.c.windows.busy and e.c.windows.error
    tick(e, seconds=5)
    setup_system(e)
    await e.c.async_refresh()
    assert [x[2]["hvac_mode"] for x in commands(e)] == ["off", "heat"]


async def test_windows_blocks_gas_when_local_is_cooling(engine):
    e = engine
    e.service.side_effect = None
    setup_system(e, mode="heat", aux="on")
    e.c.windows.aux_entity = e.c._aux_entity
    e.entry.options["local_feedback_entity"] = "climate.local"
    await e.c.async_set_windows_open(True)
    tick(e, seconds=1)
    setup_system(e, mode="off")
    e.hass.states.async_set(
        "climate.local",
        "cool",
        {"hvac_action": "cooling"},
        timestamp=e.clock.utcnow().timestamp(),
    )
    await e.c.async_refresh()
    await e.c.async_set_windows_open(False)
    assert e.c.data["thermostat_feedback"]["mode_disagreement"]

    assert len(commands(e)) == 1 and e.c.windows.busy
    tick(e, seconds=1)
    e.hass.states.async_set(
        "climate.local", "off", {"hvac_action": "idle"}, timestamp=e.clock.utcnow().timestamp()
    )
    await e.c.async_refresh()
    assert commands(e)[-1] == ("switch", "turn_on", {"entity_id": "switch.ecobee_aux"})


async def test_windows_never_repeats_unconfirmed_start(engine):
    e = engine
    e.service.side_effect = None
    setup_system(e, mode="heat", aux="on")
    e.c.windows.aux_entity = e.c._aux_entity
    await e.c.async_set_windows_open(True)
    tick(e, seconds=1)
    setup_system(e, mode="off")
    await e.c.async_refresh()
    await e.c.async_set_windows_open(False)
    for _ in range(4):
        tick(e, minutes=5)
        await e.c.async_refresh()

    assert [x[1] for x in commands(e)] == ["set_hvac_mode", "turn_on"]
    assert e.c.data["windows_restoring"] and e.c.data["windows_error"]
    assert e.c.data["heating_alerts"]["status"] == "command_failed"
    tick(e, seconds=1)
    setup_system(e)
    fresh = ClimadoCoordinator(e.hass, e.entry)
    try:
        await fresh.async_restore_runtime()
        await fresh.async_refresh()
        assert fresh.windows.busy and fresh.windows.error and len(commands(e)) == 2
        # A deliberate Off abandons a failed restoration without replay.
        await fresh.async_set_system_mode("off")
        assert not fresh.windows.busy
        assert commands(e)[-1][2]["hvac_mode"] == "off"
    finally:
        await fresh.async_unload()


@pytest.mark.parametrize("source,aux", [("heat_pump", "off"), ("gas", "on")])
async def test_cloud_heat_requires_post_request_aux(engine, source, aux):
    e = engine
    setup_system(e, aux=aux)
    e.service.side_effect = None
    e.entry.options["heating_enabled"] = True
    e.hass.states.async_set("switch.ecobee_aux", aux, timestamp=e.clock.utcnow().timestamp() - 3600)
    with pytest.raises(ServiceValidationError):
        await e.c.async_set_system_mode("heat", source)
    assert not commands(e)
    setup_system(e, aux=aux)
    await e.c.async_set_system_mode("heat", source)
    tick(e, seconds=1)
    climate(e, "heat", temperature=16)
    await e.c.async_refresh()
    assert len(commands(e)) == 1 and e.c.system.pending
    tick(e, seconds=1)
    e.hass.states.async_set("switch.ecobee_aux", aux, timestamp=e.clock.utcnow().timestamp())
    await e.c.async_refresh()
    assert e.c.data["system_control"]["request"]["status"] == "confirmed"
    assert commands(e)[-1][1] == "set_temperature"


async def test_expired_request_rejected_after_restart(engine):
    e = engine
    e.service.side_effect = None
    setup_system(e)
    await e.c.async_set_system_mode("heat", "gas")
    tick(e, hours=4)
    setup_system(e, mode="heat", aux="on")
    fresh = ClimadoCoordinator(e.hass, e.entry)
    try:
        await fresh.async_restore_runtime()
        await fresh.async_refresh()

        assert not fresh.system.pending and fresh.system.error
        assert not fresh.system.last_request.get("confirmation_source")
        assert fresh.data["heating_alerts"]["issues"] and len(commands(e)) == 1
    finally:
        await fresh.async_unload()


async def test_wrong_fuel_timeout_prevents_comfort_write(engine):
    e = engine
    setup_system(e)
    e.entry.options["heating_enabled"] = True
    e.service.side_effect = None
    await e.c.async_set_system_mode("heat", "gas")
    tick(e, seconds=1)
    setup_system(e, mode="heat", aux="off")
    climate(e, temperature=16)
    await e.c.async_refresh()
    assert e.c.system.pending and len(commands(e)) == 1
    tick(e, minutes=5)
    setup_system(e, mode="heat", aux="off")
    await e.c.async_refresh()
    assert e.c.system.error and e.c.data["selected_source"] == "heat_pump"

    assert len(commands(e)) == 1 and e.c.data["reason"] == "system_mode_unconfirmed"
    tick(e, minutes=1)
    await e.c.async_refresh()
    assert len(commands(e)) == 1
    await e.c.async_set_system_mode("off")
    assert commands(e)[-1][2]["hvac_mode"] == "off"


async def test_equipment_restarts_between_samples_during_rest(engine):
    e = engine
    await arm(e)
    tick(e, minutes=30)
    report(e)
    await e.c.async_refresh()
    tick(e, seconds=1)
    report(e, "heat_pump", "off")
    await e.c.async_refresh()
    assert e.c.auto_fuel.stopped == e.clock.utcnow()
    await e.c.async_setup_listeners()
    # An outdoor change refreshes the coordinator. Both equipment changes
    # then land inside HA's 10s request-refresh debounce, between 5s ticks.
    tick(e, minutes=4, seconds=55)
    e.hass.states.async_set(
        "sensor.outdoor",
        "6.1",
        {"unit_of_measurement": "°C"},
        timestamp=e.clock.utcnow().timestamp(),
    )
    await e.hass.async_block_till_done()
    tick(e, seconds=3)
    climate(e, "off", hvac_action="heating", equipment_running="heatPump,fan")
    await e.hass.async_block_till_done()
    tick(e, seconds=1)
    climate(e, "off", hvac_action="idle", equipment_running="")
    await e.hass.async_block_till_done()
    tick(e, seconds=1)
    await e.c.async_refresh()
    await e.hass.async_block_till_done()

    assert len(commands(e)) == 1 and not e.c.system.snapshot()["can_start"]
    tick(e, minutes=5)
    report(e, "heat_pump", "off")
    await e.c.async_refresh()
    assert commands(e)[-1][2]["hvac_mode"] == "heat"


async def test_manual_heat_during_rest(engine):
    e = engine
    await arm(e)
    tick(e, minutes=30)
    report(e)
    await e.c.async_refresh()
    tick(e, seconds=1)
    report(e, "heat_pump", "off")
    await e.c.async_refresh()
    assert e.c.auto_fuel.phase == "stopping" and e.c.auto_fuel.stopped
    tick(e, seconds=1)

    with pytest.raises(ServiceValidationError, match="rest"):
        await e.c.async_set_system_mode("heat", "heat_pump")
    assert e.c.auto_fuel.enabled and not e.c.system.snapshot()["can_start"]
    await e.c.async_set_fuel_automation(False)
    assert e.c.data["heating_alerts"]["status"] == "command_failed"
    with pytest.raises(ServiceValidationError, match="rest"):
        await e.c.async_set_system_mode("cool")
    assert len(commands(e)) == 1
    tick(e, minutes=2)
    fresh = ClimadoCoordinator(e.hass, e.entry)
    try:
        await fresh.async_restore_runtime()
        await fresh.async_refresh()
        tick(e, minutes=3)
        report(e, "heat_pump", "off")
        with pytest.raises(ServiceValidationError, match="rest"):
            await fresh.async_set_system_mode("heat", "heat_pump")
        tick(e, minutes=2)
        report(e, "heat_pump", "off")
        await fresh.async_set_system_mode("heat", "heat_pump")
        assert [call[2]["hvac_mode"] for call in commands(e)] == ["off", "heat"]
    finally:
        await fresh.async_unload()


async def test_start_guard_revalidated_after_persistence(engine, monkeypatch):
    e = engine
    setup_system(e)
    e.service.side_effect = None
    save = e.c.system.async_save

    async def report_during_save():
        await save()
        if e.c.system.pending:
            tick(e, seconds=1)
            setup_system(e, mode="cool", equipment="compCool1", action="cooling")

    monkeypatch.setattr(e.c.system, "async_save", report_during_save)

    with pytest.raises(ServiceValidationError):
        await e.c.async_set_system_mode("heat", "gas")
    assert e.c._hvac_mode() == "cool" and not e.c.system.pending
    assert not commands(e)
    assert (await e.c.system._store.async_load())["pending"] is None


async def test_cycle_begins_while_automatic_stop_is_being_saved(engine, monkeypatch):
    e = engine
    await arm(e)
    tick(e, minutes=30)
    report(e)
    save = e.c.auto_fuel.save

    async def wake_during_save():
        await save()
        if e.c.auto_fuel.phase == "stopping":
            tick(e, seconds=1)
            climate(e, "heat", hvac_action="heating", equipment_running="auxHeat1,fan")

    monkeypatch.setattr(e.c.auto_fuel, "save", wake_during_save)
    await e.c.async_refresh()
    assert e.c.data["running_source"] == "gas" and e.c.data["hvac_action"] == "heating"

    assert not commands(e) and not e.c.system.pending


async def test_missing_restart_service_keeps_current_source(engine):
    e = engine
    await arm(e, "heat_pump", 1)
    tick(e, minutes=30)
    report(e, "heat_pump", outdoor=1)
    e.hass.services.async_remove("switch", "turn_on")
    assert not e.hass.services.has_service("switch", "turn_on")
    await e.c.async_refresh()

    assert not commands(e) and not e.c.system.pending
    assert e.c.data["heating_alerts"]["status"] == "command_failed"


async def test_windows_rapid_clear_guards_delayed_start(engine):
    e = engine
    e.service.side_effect = None
    setup_system(e)
    await e.c.async_set_system_mode("heat", "gas")
    assert e.c.system.pending
    tick(e, seconds=1)
    await e.c.async_set_windows_open(True)

    assert e.c.system.pending["mode"] == "off"
    await e.c.async_set_windows_open(False)
    assert e.c.windows.busy
    tick(e, seconds=1)
    setup_system(e, mode="off")
    await e.c.async_refresh()
    assert e.c.windows.busy
    tick(e, seconds=10)
    setup_system(e, mode="heat", aux="on")
    await e.c.async_refresh()
    assert [x[1] for x in commands(e)] == ["turn_on", "set_hvac_mode", "set_hvac_mode"]
    assert all(x[2].get("hvac_mode") == "off" for x in commands(e)[1:])
    tick(e, seconds=1)
    setup_system(e, mode="off")
    await e.c.async_refresh()
    tick(e, minutes=5)
    await e.c.async_refresh()
    assert not e.c.windows.busy and not e.c.system.pending
    assert len(commands(e)) == 3


async def test_redundant_windows_off_preserves_pending_start(engine):
    e = engine
    setup_system(e)
    e.service.side_effect = None
    await e.c.async_set_system_mode("heat", "gas")
    assert e.c.system.pending and not e.c.windows.busy
    await e.c.async_set_windows_open(False)

    assert e.c.system.pending["mode"] == "heat"
    with pytest.raises(ServiceValidationError):
        await e.c.async_set_system_mode("cool")
    assert len(commands(e)) == 1


async def test_failed_system_validation_preserves_automatic(engine):
    e = engine
    await arm(e)
    with pytest.raises(ServiceValidationError):
        await e.c.async_set_system_mode("cool")
    assert e.c.auto_fuel.enabled
    assert (await e.c.auto_fuel._store.async_load())["enabled"] is True


async def test_disable_during_rest_retains_alert(engine):
    e = engine
    await arm(e)
    tick(e, minutes=30)
    report(e)
    await e.c.async_refresh()
    assert e.c.auto_fuel.phase == "stopping"
    tick(e, seconds=1)
    report(e, "heat_pump", "off")
    await e.c.async_refresh()
    assert e.c.auto_fuel.stopped and not e.c.system.pending
    assert not e.c.data["system_control"]["can_start"]
    await e.c.async_set_fuel_automation(False)
    tick(e, minutes=20)
    report(e, "heat_pump", "off")
    await e.c.async_refresh()
    assert e.c.data["hvac_mode"] == "off" and not e.c.auto_fuel.enabled
    assert e.c.data["heating_alerts"]["issues"]
    assert len(commands(e)) == 1


async def test_recover_skips_different_home_target(engine):
    e = engine
    await failed_controller(e)
    e.c.set_tunable("heat_home", 21.5)
    assert e.c.auto_fuel.snapshot()["recovery_ready"]
    await e.c.async_recover_fuel_automation()
    assert e.c.auto_fuel.enabled

    assert not commands(e)
    await e.c.async_refresh()
    assert commands(e)[0][2]["temperature"] == 21.5


async def test_rejected_recovery_never_writes_temperature(engine):
    e = engine
    await failed_controller(e)
    e.c.set_tunable("heat_home", 21.5)
    e.hass.states.async_remove("sensor.outdoor")
    with pytest.raises(ServiceValidationError):
        await e.c.async_recover_fuel_automation()
    assert not e.c.auto_fuel.enabled
    assert not commands(e)


async def test_recovery_rejects_inflight_comfort_command(engine):
    e = engine
    await failed_controller(e)
    e.c.set_tunable("heat_home", 21.5)
    state = await e.c._async_update_data()

    assert state["command_pending"] and not state["auto_fuel"]["recovery_ready"]
    with pytest.raises(ServiceValidationError):
        await e.c.async_recover_fuel_automation()
    assert not e.c.auto_fuel.enabled and e.c._pending_command and len(commands(e)) == 1


async def test_windows_old_switch_blocked_after_remapping(engine):
    e = engine
    setup_system(e, mode="heat", aux="on")
    e.service.side_effect = None
    e.c.windows.aux_entity = e.c._aux_entity
    await e.c.async_set_windows_open(True)
    tick(e, seconds=5)
    climate(e, "off")
    await e.c.async_refresh()
    e.entry.options["aux_heat_switch"] = "switch.replacement"
    e.hass.states.async_set("switch.replacement", "off", timestamp=e.clock.utcnow().timestamp())
    fresh = ClimadoCoordinator(e.hass, e.entry)
    try:
        await fresh.async_restore_runtime()
        assert fresh._aux_entity == "switch.replacement"
        await fresh.async_set_windows_open(False)

        assert fresh.windows.error and fresh.windows.busy and len(commands(e)) == 1
    finally:
        await fresh.async_unload()


async def test_no_switch_never_assumes_heat_pump_on_restore(engine):
    e = engine
    e.service.side_effect = None
    e.hass.services.async_register("climate", "set_hvac_mode", AsyncMock())
    climate(
        e,
        "heat",
        aux_heat=True,
        equipment_running="",
        hvac_action="idle",
        hvac_modes=["heat", "cool", "off"],
    )
    await e.c.async_refresh()
    assert e.c.data["selected_source"] == "gas" and not e.c._aux_entity
    await e.c.async_set_windows_open(True)
    assert e.c.windows.restoration["heat_source"] is None
    tick(e, seconds=5)
    e.hass.services.async_register("climate", "set_hvac_mode", AsyncMock())
    climate(e, "off")
    await e.c.async_refresh()
    await e.c.async_set_windows_open(False)

    assert e.c.windows.error and len(commands(e)) == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("platform", "other"),
        ("unique_id", "test_ventilator_20m_timer"),
        ("disabled_by", "user"),
        ("device_id", "different"),
        ("config_entry_id", "different"),
    ],
)
async def test_only_thermostat_aux_can_be_controlled(engine, field, value):
    e = engine
    setup_system(e)
    setattr(e.registry["switch.ecobee_aux"], field, value)
    with pytest.raises(ServiceValidationError):
        await e.c.async_set_system_mode("heat", "gas")
    assert not commands(e) and not e.c.system.snapshot()["source_available"]


@pytest.mark.parametrize("expired", [False, True])
async def test_off_preempts_hung_start_and_reconciles_late_heat(engine, expired):
    e = engine
    setup_system(e)
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(domain, service, data, **kwargs):
        if service == "turn_on":
            entered.set()
            await release.wait()
            tick(e, seconds=1)
            setup_system(e, mode="heat", aux="on")
        else:
            assert data["hvac_mode"] == "off"
            tick(e, seconds=1)
            setup_system(e, mode="off")

    e.service.side_effect = delayed
    start = asyncio.create_task(e.c.async_set_system_mode("heat", "gas"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if expired:
            tick(e, minutes=6)
        await asyncio.wait_for(e.c.async_set_system_mode("off"), 2)
        await asyncio.wait_for(e.c.async_refresh(), 2)
        with pytest.raises(TimeoutError, match="Superseded"):
            await start
        assert [args[1] for args in commands(e)] == ["turn_on", "set_hvac_mode"]
        assert e.c.system.pending["mode"] == "off" and not e.c.system.snapshot()["can_start"]
        assert e.c.dispatch.starting
    finally:
        release.set()
        await asyncio.gather(start, return_exceptions=True)
    await asyncio.wait_for(e.hass.async_block_till_done(wait_background_tasks=True), 2)
    await e.c.async_refresh()
    assert [args[1] for args in commands(e)] == ["turn_on", "set_hvac_mode", "set_hvac_mode"]
    assert e.c._hvac_mode() == "off" and not e.c.system.pending
    assert not e.c.dispatch.busy


async def test_start_timeout_allows_evaluation_and_never_retries(engine, monkeypatch):
    e = engine
    setup_system(e)
    release = asyncio.Event()
    monkeypatch.setattr("custom_components.climado.dispatch.SERVICE_TIMEOUT", 0.015)

    async def slow(*args, **kwargs):
        await release.wait()

    e.service.side_effect = slow
    try:
        with pytest.raises(TimeoutError, match="Delivery is uncertain"):
            await asyncio.wait_for(e.c.async_set_system_mode("heat", "heat_pump"), 2)
        tick(e, minutes=6)
        await asyncio.wait_for(e.c.async_refresh(), 2)
        assert not e.c.system.pending and e.c.system.error
        assert e.c.data["heating_alerts"]["status"] == "command_failed"
        with pytest.raises(ServiceValidationError):
            await e.c.async_set_system_mode("heat", "heat_pump")
        assert len(commands(e)) == 1
    finally:
        release.set()
        await asyncio.wait_for(e.hass.async_block_till_done(wait_background_tasks=True), 2)


@pytest.mark.parametrize("kind", ["comfort", "restore", "pause"])
async def test_all_control_paths_have_a_bounded_wait(engine, monkeypatch, kind):
    e = engine
    setup_system(e, mode="cool")
    e.c.set_tunable("comfort_home", 22)
    if kind == "restore":
        await e.c.windows._record({"mode": "cool", "phase": "paused", "released": True})
        setup_system(e, mode="off")
    if kind == "pause":
        await e.c.windows.async_set_active(True)
    release = asyncio.Event()
    monkeypatch.setattr("custom_components.climado.dispatch.SERVICE_TIMEOUT", 0.015)

    async def slow(*args, **kwargs):
        await release.wait()

    e.service.side_effect = slow
    try:
        await asyncio.wait_for(e.c.async_refresh(), 2)
        assert len(commands(e)) == 1 and e.c.dispatch.busy
        assert e.c.data["heating_alerts"]["status"] == "command_failed"
        tick(e, minutes=2)
        await asyncio.wait_for(e.c.async_refresh(), 2)
        assert len(commands(e)) == 1
    finally:
        release.set()
        await asyncio.wait_for(e.hass.async_block_till_done(wait_background_tasks=True), 2)


async def test_real_adapter_fahrenheit_clamp(engine, ecobee_adapter):
    try:
        from homeassistant.components.climate import async_service_temperature_set
    except ImportError:  # HA 2026.12
        from homeassistant.components.climate.services import (
            _async_service_temperature_set as async_service_temperature_set,
        )
    from homeassistant.core import ServiceCall

    e = engine
    t = ecobee_adapter
    e.hass.config.units = US_CUSTOMARY_SYSTEM
    caps = t.capability_attributes
    climate(
        e,
        temperature=75,
        temperature_unit="°F",
        min_temp=caps["min_temp"],
        max_temp=caps["max_temp"],
        target_temp_step=caps["target_temp_step"],
    )

    async def forward(domain, service, data, **kwargs):
        assert (domain, service) == ("climate", "set_temperature")
        await async_service_temperature_set(
            t,
            ServiceCall(e.hass, domain, service, {"temperature": data["temperature"]}),
        )

    e.service.side_effect = forward
    await e.c.async_refresh()

    assert e.c.data["reason"] == "unsupported_temperature_unit"
    assert not commands(e)
    t.data.ecobee.set_hold_temp.assert_not_called()


@pytest.mark.parametrize("mode", ["heat", "cool"])
@pytest.mark.parametrize("units,reported", [(True, None), (False, "°F"), (True, "°C")])
async def test_unsupported_units_block_comfort_and_prearrival(engine, mode, units, reported):
    e = engine
    e.entry.options["heating_enabled"] = True
    setup_system(e, mode=mode)
    if units:
        e.hass.config.units = US_CUSTOMARY_SYSTEM
    climate(e, temperature=75, min_temp=65, max_temp=92, temperature_unit=reported)
    assert not e.c.start_prearrival(force=True)
    await e.c.async_refresh()
    assert e.c.data["reason"] == "unsupported_temperature_unit" and not commands(e)
    assert e.c.data["target"] is None


async def test_manual_hold_preserved_on_aux_unavailable(engine):
    e = engine
    report(e, "gas")
    await e.c.async_refresh()
    tick(e, minutes=6)
    climate(e, temperature=22)
    await e.c.async_refresh()
    assert e.c.data["manual_hold_active"] and not commands(e)
    e.hass.states.async_set("switch.ecobee_aux", "unavailable", timestamp=e.clock.utcnow().timestamp())
    await e.c.async_refresh()
    assert e.c.data["manual_hold_active"]
    assert not commands(e)

    tick(e, seconds=1)
    e.hass.states.async_set("switch.ecobee_aux", "on", timestamp=e.clock.utcnow().timestamp())
    await e.c.async_refresh()
    assert e.c.data["manual_hold_active"] and not commands(e)


async def test_manual_hold_preserved_on_coordinator_reload(engine):
    e = engine
    report(e, "gas")
    await e.c.async_refresh()
    tick(e, minutes=6)
    climate(e, temperature=22)
    await e.c.async_refresh()
    assert e.c.data["manual_hold_active"] and not commands(e)
    await e.c.async_unload()
    fresh = ClimadoCoordinator(e.hass, e.entry)
    try:
        await fresh.async_restore_runtime()
        await fresh.async_refresh()
        assert fresh.data["manual_hold_active"]
        assert not commands(e)
    finally:
        await fresh.async_unload()


async def test_disable_during_thermostat_outage_releases_owned_hold_when_back(engine):
    e = engine
    e.hass.services.async_register("ecobee", "resume_program", AsyncMock())
    e.c.set_tunable("comfort_home", 21)
    await e.c.async_refresh()
    assert commands(e)[0][1] == "set_temperature"
    assert not e.c._released
    climate(e, "unavailable")
    e.c.enabled = False
    await e.c.async_refresh()
    tick(e, minutes=10)
    climate(e, "cool")
    await e.c.async_refresh()
    assert e.c.data["thermostat_target"] == 21
    assert e.c._released and not e.c.data["command_error"]
    assert len(commands(e)) == 2
    assert commands(e)[1] == (
        "ecobee",
        "resume_program",
        {"entity_id": "climate.test", "resume_all": False},
    )
    await e.c.async_refresh()
    assert len(commands(e)) == 2


async def test_disable_respects_external_hold_never_set_by_climado(engine):
    e = engine
    e.hass.services.async_register("ecobee", "resume_program", AsyncMock())
    await e.c.async_refresh()
    tick(e, minutes=6)
    climate(e, temperature=22.0)
    await e.c.async_refresh()
    assert e.c.data["manual_hold_active"] and not commands(e)
    e.c.enabled = False
    await e.c.async_refresh()

    assert not commands(e)


@pytest.mark.parametrize("scenario", ["passive", "unconfirmed", "adjusted", "vacation"])
async def test_never_release_a_hold_without_matching_ownership(engine, scenario):
    e = engine
    e.hass.services.async_register("ecobee", "resume_program", AsyncMock())
    if scenario != "passive":
        e.c.set_tunable("comfort_home", 21.5)
    if scenario == "unconfirmed":
        e.service.side_effect = None
    await e.c.async_refresh()
    if scenario == "adjusted":
        climate(e, temperature=24)
    if scenario == "vacation":
        climate(e, preset_mode="vacation")
    e.c.enabled = False
    await e.c.async_refresh()
    assert all(cmd[1] != "resume_program" for cmd in commands(e))


async def test_nonfinite_thermostat_report_cannot_enter_manual_hold(engine):
    e = engine
    await e.c.async_refresh()
    tick(e, minutes=6)
    climate(e, temperature="nan", preset_mode="temp")
    await e.c.async_refresh()

    assert not e.c.data["manual_hold_active"] and e.c.data["target"] == 23.5


async def test_clamp_reports_bounded_target(engine):
    e = engine
    report(e)
    e.c.set_tunable("heat_home", 26)
    climate(e, max_temp=22)
    await e.c.async_refresh()
    assert commands(e)[0][2]["temperature"] == 22
    assert e.c.data["thermostat_target"] == e.c.data["applied"] == 22

    assert not e.c.data["command_pending"] and e.c.data["target"] == 22
    assert e.c.data["desired_target"] == 26 and e.c.data["target_limited"]


async def test_repeated_silent_comfort_failure_escalates_and_stops(engine):
    e = engine
    report(e)
    e.service.side_effect = None
    e.c.set_tunable("heat_home", 21)
    for n in range(13):
        report(e)
        data = await e.c._async_update_data()
        tick(e, minutes=5)

    assert len(commands(e)) == 3 and data["command_pending"]
    assert data["command_error"] and data["heating_alerts"]["status"] == "command_failed"
    assert data["command_attempts"] == 3 and data["command_pending_since"]
    climate(e, temperature=21)
    await e.c.async_refresh()
    assert e.c.data["applied"] == 21 and not e.c.data["command_error"]
    assert e.c.data["heating_alerts"]["status"] == "clear" and len(commands(e)) == 3


async def test_no_sources_keep_home(engine):
    e = engine
    cfg = _build_schema({})({"climate_entity": "climate.test", "main_temp_sensor": "sensor.main"})
    assert cfg["presence_entities"] == cfg["occupancy_entities"] == []
    e.entry.data = cfg
    first = await e.c._async_update_data()
    tick(e, minutes=45)
    last = await e.c._async_update_data()

    assert first["occupied"] and last["occupied"] and last["mode"] == "home"
    assert e.c._absence_since is None and e.c._is_occupied() is None
    assert not commands(e)


async def test_room_changes_reset_cold_timer(engine):
    e = engine
    for minute in range(11):
        for room, temp in zip(("main", "bedroom"), (15, 18) if minute < 6 else (18, 15), strict=True):
            e.hass.states.async_set(
                f"sensor.{room}",
                str(temp),
                {"unit_of_measurement": "°C"},
                timestamp=e.clock.utcnow().timestamp(),
            )
        data = e.c.alerts.update({"windows_open": True})
        tick(e, minutes=1)

    assert data["status"] == "clear"
    tick(e, minutes=5)
    assert e.c.alerts.update({"windows_open": True})["status"] == "windows_cold"


async def test_actual_heating_source_change_resets_alerts(engine):
    e = engine
    e.c.set_tunable("alert_heating_minutes", 15)
    for minute in range(16):
        report(
            e,
            "heat_pump",
            equipment="heatPump" if minute < 14 else "auxHeat1",
            action="heating",
        )
        climate(e, current_temperature=18)
        data = await e.c._async_update_data()
        tick(e, minutes=1)
    assert data["running_source"] == "gas" and data["selected_source"] == "heat_pump"
    assert data["heating_alerts"]["status"] == "clear"


@pytest.mark.parametrize("equipment", [None, "fan,humidifier", "alternating"])
async def test_one_five_minute_grace_for_missing_morning_reports(engine, equipment):
    e = engine
    await arm(e, "heat_pump")
    e.c.set_tunable("heat_home", 21.5)
    e.clock.set("2026-11-03T07:00:00")
    for minute in range(16):
        report(
            e,
            "heat_pump",
            equipment=None if equipment == "alternating" else equipment,
            action="fan" if equipment == "fan,humidifier" else "idle",
        )
        if equipment == "alternating" and minute % 5 != 4:
            e.hass.states.async_remove("sensor.outdoor")
        data = await e.c._async_update_data()
        assert data["auto_fuel"]["missing_report"]
        assert data["auto_fuel"]["waiting_seconds"] == 60 * minute
        if minute < 5:
            assert data["reason"] == "home/waiting-for-gas" and not commands(e)
        else:
            assert data["target"] == 21.5 and data["auto_fuel"]["comfort_fallback"]
        tick(e, minutes=1)
    assert all(x[1] == "set_temperature" for x in commands(e))
    assert 1 <= len(commands(e)) <= 3


async def test_protect_confirmed_heating_cycle_even_without_a_target(engine):
    e = engine
    await arm(e, "heat_pump")
    e.c.set_tunable("heat_home", 21.5)
    e.clock.set("2026-11-03T07:00:00")
    for _ in range(7):
        report(e, "heat_pump", equipment="heatPump,fan", action="heating")
        climate(e, temperature=None)
        await e.c.async_refresh()
        assert e.c.data["reason"] == "home/waiting-for-gas" and not commands(e)
        tick(e, minutes=1)
    report(e, "heat_pump")
    await e.c.async_refresh()
    assert commands(e)[0][2]["hvac_mode"] == "off"


async def test_fall_back_real_timer_bounded(engine, monkeypatch):
    """Guard against immediate callbacks from HA during the second 01:30."""
    import asyncio
    from types import SimpleNamespace

    from homeassistant.helpers import event

    e = engine
    e.clock.set("2026-11-01T01:30:00")
    e.clock.value = e.clock.value.replace(fold=1)
    report(e, "heat_pump")
    climate(e, preset_mode="sleep")
    monkeypatch.setattr(event, "time", SimpleNamespace(time=lambda: e.clock.utcnow().timestamp()))
    monkeypatch.setattr(event, "time_tracker_timestamp", lambda: e.clock.utcnow().timestamp())
    done = asyncio.Event()
    deadlines = []

    def bounded(hass, cb, when):
        deadlines.append(when)
        if len(deadlines) >= 5:
            done.set()
            return lambda: None
        return event.async_track_point_in_time(hass, cb, when)

    e.timer.side_effect = bounded
    await e.c.async_refresh()

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(done.wait(), 0.05)
    assert deadlines == [e.clock.utcnow() + timedelta(minutes=1)]


@pytest.mark.parametrize(
    "date,fold",
    [
        ("2026-11-01T01:59:50", 0),
        ("2026-11-01T01:30:00", 1),
        ("2026-03-08T01:59:50", 0),
        ("2026-03-08T03:00:00", 0),
        ("2026-10-01T01:30:00", 0),
    ],
)
async def test_dst_elapsed_deadlines_use_utc(engine, date, fold):
    e = engine
    e.clock.set(date)
    e.clock.value = e.clock.value.replace(fold=fold)
    report(e, "heat_pump")
    climate(e, preset_mode="sleep")
    await e.c.async_refresh()
    assert e.timer.call_args.args[2] == e.clock.utcnow() + timedelta(minutes=1)


@pytest.mark.parametrize(
    "mode,source,native",
    [
        ("heat", "gas", "auxHeatOnly"),
        ("heat", "heat_pump", "heat"),
        ("cool", None, "cool"),
        ("off", None, "off"),
    ],
)
async def test_real_ecobee_mode_and_aux_calls_reach_only_expected_mock_client(
    engine, ecobee_adapter, mode, source, native
):
    from homeassistant.components.ecobee.switch import EcobeeSwitchAuxHeatOnly

    e, t = engine, ecobee_adapter
    setup_system(e, mode="heat" if mode == "off" else "off")
    t.thermostat.update(modelNumber="test-model", name="Synthetic thermostat")
    t.thermostat["settings"]["hvacMode"] = "heat" if mode == "off" else "off"
    client = t.data.ecobee
    client.get_thermostat.return_value = t.thermostat
    aux = EcobeeSwitchAuxHeatOnly(t.data, 0)
    assert aux.unique_id == e.registry[e.c._aux_entity].unique_id
    assert t.unique_id == e.registry["climate.test"].unique_id

    async def forward(domain, service, data, **kwargs):
        if domain == "switch":
            assert service == "turn_on" and data["entity_id"] == e.c._aux_entity
            aux.turn_on()
        else:
            assert domain == "climate" and service == "set_hvac_mode"
            t.set_hvac_mode(data["hvac_mode"])

    e.service.side_effect = forward
    await e.c.async_set_system_mode(mode, source)
    client.set_hvac_mode.assert_called_once_with(0, native)
    assert e.c.system.pending
    tick(e, seconds=1)
    t.thermostat["settings"]["hvacMode"] = native
    setup_system(e, mode=mode, aux="on" if aux.is_on else "off")
    await e.c.async_refresh()
    assert not e.c.system.pending and not e.c.system.error
    assert len(commands(e)) == 1
    client.delete_vacation.assert_not_called()
    client.set_fan_min_on_time.assert_not_called()


async def test_ecobee_uses_single_hold_release_without_deleting_vacations(engine, ecobee_adapter):
    e, t = engine, ecobee_adapter
    e.hass.services.async_register("ecobee", "resume_program", AsyncMock())
    e.c.set_tunable("comfort_home", 22)
    await e.c.async_refresh()
    assert e.c.comfort.owned == ("temp", 22)

    async def forward(domain, service, data, **kwargs):
        assert (domain, service) == ("ecobee", "resume_program")
        assert data["entity_id"] == "climate.test"
        t.resume_program(data["resume_all"])

    e.service.side_effect = forward
    e.c.enabled = False
    await e.c.async_refresh()
    t.data.ecobee.resume_program.assert_called_once_with(0, "false")
    t.data.ecobee.delete_vacation.assert_not_called()
