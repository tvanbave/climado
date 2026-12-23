"""Upgrade, restart and fault recovery using simulated hardware and HA stores."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.storage import Store
from test_auto_fuel import arm, report
from test_control_safety import climate, commands, fail_write, tick
from test_system import setup_system

from custom_components.climado.coordinator import ClimadoCoordinator


async def old_store(e, key, data):
    """b12 used HA Store v1 directly, without a revision field."""
    await Store(e.hass, 1, f"climado.test.{key}").async_save(data)


async def test_b12_away_with_ulo_and_local_feedback_through_morning(engine):
    """Upgrade with the observed controller settings and an overnight absence."""
    e = engine
    e.clock.set("2026-12-23T03:15:00")
    e.entry.options.update(local_feedback_entity="climate.local", electricity_plan="ULO")
    e.hass.states.async_set("person.test", "not_home")
    e.service.side_effect = None

    def observe(mode, source="heat_pump", local=None):
        report(e, source, mode, outdoor=4.5, equipment="fan", action="fan")
        climate(e, temperature=17, temperature_unit="°C")
        e.hass.states.async_set(
            "climate.local",
            local or mode,
            {"hvac_action": "idle", "temperature": 17, "current_temperature": 19},
            timestamp=e.clock.utcnow().timestamp(),
        )

    observe("heat")
    await old_store(
        e,
        "runtime",
        {
            "context": e.c._runtime_context(),
            "occupied": False,
            "absence_since": (e.clock.utcnow() - timedelta(days=1)).isoformat(),
            "night_window_start": "2026-12-23T04:00:00+00:00",
            "night_away_allowed": True,
        },
    )
    await old_store(
        e,
        "system",
        {
            "climate_entity": "climate.test",
            "aux_entity": "switch.ecobee_aux",
            "pending": None,
            "reported_at": None,
            "aux_reported_at": None,
            "local_entity": "climate.local",
            "error": None,
        },
    )
    await old_store(
        e,
        "auto_fuel",
        {
            "context": ["climate.test", "switch.ecobee_aux", "sensor.outdoor"],
            "enabled": True,
            "phase": None,
            "expected": "heat_pump",
            "error": None,
        },
    )
    await old_store(
        e,
        "windows",
        {
            "climate_entity": "climate.test",
            "manual": False,
            "automatic": False,
            "active": False,
            "restore": None,
        },
    )
    fresh = ClimadoCoordinator(e.hass, e.entry)
    try:
        await fresh.async_restore_runtime()
        await fresh.async_refresh()
        assert fresh.last_update_success
        assert fresh.data["mode"] == "away" and fresh.data["target"] == 17
        assert fresh.data["auto_fuel"]["enabled"] and fresh.data["selected_source"] == "heat_pump"
        assert (
            fresh.data["running_source"] == "fan"
            and fresh.data["heating_alerts"]["status"] == "clear"
        )
        assert fresh.comfort.owned is None and not commands(e)
        e.clock.set("2026-12-23T07:00:00")
        observe("heat")
        await fresh.async_refresh()
        assert commands(e) == [
            ("climate", "set_hvac_mode", {"entity_id": "climate.test", "hvac_mode": "off"})
        ]
        tick(e, seconds=5)
        observe("off")
        await fresh.async_refresh()
        tick(e, minutes=4, seconds=59)
        observe("off")
        await fresh.async_refresh()
        assert len(commands(e)) == 1 and not fresh.system.snapshot()["can_start"]
        tick(e, seconds=1)
        observe("off")
        await fresh.async_refresh()
        assert commands(e)[1] == ("switch", "turn_on", {"entity_id": "switch.ecobee_aux"})
        tick(e, seconds=5)
        observe("off", local="heat")
        await fresh.async_refresh()
        assert fresh.system.pending and fresh.auto_fuel.phase == "starting"
        tick(e, seconds=5)
        observe("heat", "gas")
        await fresh.async_refresh()
        assert not fresh.system.pending and not fresh.auto_fuel.phase
        assert fresh.data["mode"] == "away" and fresh.data["target"] == 17
        assert fresh.data["selected_source"] == "gas" and fresh.data["running_source"] == "fan"
        assert len(commands(e)) == 2
    finally:
        await fresh.async_unload()


@pytest.mark.parametrize(
    "malformation", ["bad_date", "undispatched", "missing_source", "other_aux", "wrong_type"]
)
async def test_broken_request_never_confirms_or_dispatches(engine, malformation):
    e = engine
    setup_system(e, mode="heat", aux="on")
    e.entry.options["heating_enabled"] = True
    now = e.clock.utcnow()
    request = {
        "mode": "heat",
        "source": "gas",
        "until": (now + timedelta(minutes=4)).isoformat(),
        "requested_at": (now - timedelta(minutes=1)).isoformat(),
    }
    if malformation == "bad_date":
        request["until"] = "not a timestamp"
    if malformation == "undispatched":
        request["preparing"] = True
    if malformation == "missing_source":
        request.pop("source")
    if malformation == "wrong_type":
        request = "invalid"
    await old_store(
        e,
        "system",
        {
            "climate_entity": "climate.test",
            "aux_entity": "switch.old" if malformation == "other_aux" else "switch.ecobee_aux",
            "pending": request,
            "reported_at": (now - timedelta(minutes=2)).isoformat(),
        },
    )
    fresh = ClimadoCoordinator(e.hass, e.entry)
    try:
        await fresh.async_restore_runtime()
        await fresh.async_refresh()
        assert fresh.last_update_success and not commands(e)
        assert fresh.system.unconfirmed and not fresh.system.pending and fresh.system.error
        assert fresh.data["heating_alerts"]["status"] == "command_failed"
    finally:
        await fresh.async_unload()


async def test_first_startup_with_unavailable_aux_is_recoverable(engine):
    e = engine
    report(e, "heat_pump")
    e.hass.states.async_set("switch.ecobee_aux", "unavailable")
    fresh = ClimadoCoordinator(e.hass, e.entry)
    try:
        await fresh.async_restore_runtime()
        await fresh.async_refresh()
        assert fresh.last_update_success
        assert fresh.data["selected_source"] == "unknown"
        tick(e, minutes=1)
        report(e, "heat_pump")
        await fresh.async_refresh()
        assert fresh.data["selected_source"] == "heat_pump" and fresh.last_update_success
    finally:
        await fresh.async_unload()


async def test_automatic_explicit_disable_storage_and_delete_both_fail(engine, monkeypatch):
    e = engine
    await arm(e)
    with monkeypatch.context() as patch:
        patch.setattr(e.c.auto_fuel._store, "_async_write_data", fail_write())
        patch.setattr(
            e.c.auto_fuel._store, "async_remove", AsyncMock(side_effect=OSError("read only"))
        )
        with pytest.raises(OSError):
            await e.c.async_set_fuel_automation(False)
    assert not e.c.auto_fuel.enabled
    assert await e.c.auto_fuel._revocation.async_load()
    # Simulate loss of all volatile fault tracking during a cold HA restart.
    e.hass.data.pop("climado_storage_faults", None)
    fresh = ClimadoCoordinator(e.hass, e.entry)
    try:
        await fresh.async_restore_runtime()
        assert not fresh.auto_fuel.enabled and fresh.auto_fuel.error
        await fresh.auto_fuel.set_enabled(False)
        assert not (await fresh.auto_fuel._store.async_load())["enabled"]
        assert await fresh.auto_fuel._revocation.async_load() is None
    finally:
        await fresh.async_unload()
    assert not commands(e)


async def test_vacation_appearing_during_comfort_save_prevents_sleep(engine, monkeypatch):
    e = engine
    e.clock.set("2026-11-12T23:01:00")
    saved = e.c.comfort.save

    async def interrupt():
        await saved()
        if e.c._pending_command:
            climate(e, preset_mode="vacation")

    monkeypatch.setattr(e.c.comfort, "save", interrupt)
    await e.c.async_refresh()
    assert e.c.native_vacation() and not commands(e)
    await e.c.async_refresh()
    assert e.c.data["reason"] == "native_vacation" and not commands(e)


async def test_ownership_waits_for_delayed_different_hold_on_disable(engine):
    e = engine
    e.hass.services.async_register("ecobee", "resume_program", AsyncMock())
    e.c.set_tunable("comfort_home", 22)
    await e.c.async_refresh()
    assert e.c.comfort.owned == ("temp", 22)
    tick(e, seconds=1)
    e.c.set_tunable("comfort_home", 21)
    e.service.side_effect = None
    await e.c.async_refresh()
    assert e.c._pending_command == ("temp", 21)
    e.c.enabled = False
    await e.c.async_refresh()
    assert [a[1] for a in commands(e)] == ["set_temperature", "set_temperature"]
    tick(e, minutes=1)
    climate(e, temperature=21)
    e.service.side_effect = e.echo
    await e.c.async_refresh()
    assert [a[1] for a in commands(e)] == ["set_temperature", "set_temperature", "resume_program"]
    assert not commands(e)[-1][2]["resume_all"]


async def test_pending_comfort_and_retry_budget_survive_restart(engine):
    e = engine
    e.entry.options["comfort_home"] = 22
    e.service.side_effect = None
    for count in range(1, 6):
        c = ClimadoCoordinator(e.hass, e.entry)
        try:
            await c.async_restore_runtime()
            await c.async_refresh()
            assert c.last_update_success and c._pending_command == ("temp", 22)
            assert c.comfort.attempts == min(count, 3)
            assert len(commands(e)) == min(count, 3)
            tick(e, minutes=5)
        finally:
            await c.async_unload()
    assert c._command_error


async def test_intervening_manual_change_supersedes_a_pending_command(engine):
    e = engine
    e.c.set_tunable("comfort_home", 21)
    e.service.side_effect = None
    await e.c.async_refresh()
    tick(e, minutes=1)
    climate(e, temperature=24)
    await e.c.async_refresh()
    assert e.c.data["manual_hold_active"] and not e.c.data["command_pending"]
    assert not e.c.comfort.owned and len(commands(e)) == 1


async def test_no_release_retry_after_timeout_or_restart(engine, monkeypatch):
    e = engine
    e.hass.services.async_register("ecobee", "resume_program", AsyncMock())
    e.c.set_tunable("comfort_home", 21)
    await e.c.async_refresh()
    e.c.enabled = False
    release = asyncio.Event()

    async def delayed(*args, **kwargs):
        await release.wait()

    e.service.side_effect = delayed
    monkeypatch.setattr("custom_components.climado.dispatch.SERVICE_TIMEOUT", 0.02)
    try:
        await e.c.async_refresh()
        assert e.c.comfort.releasing and e.c.data["command_error"]
    finally:
        release.set()
        await asyncio.wait_for(e.hass.async_block_till_done(wait_background_tasks=True), 2)
    tick(e, minutes=2)
    fresh = ClimadoCoordinator(e.hass, e.entry)
    fresh.enabled = False
    try:
        await fresh.async_restore_runtime()
        await fresh.async_refresh()
        assert fresh.comfort.releasing and fresh.data["command_error"]
        assert [a[1] for a in commands(e)] == ["set_temperature", "resume_program"]
    finally:
        await fresh.async_unload()


async def test_local_observation_changed_during_mode_save_cannot_confirm_start(engine, monkeypatch):
    e = engine
    setup_system(e)
    e.entry.options["local_feedback_entity"] = "climate.local"
    e.service.side_effect = None
    save = e.c.system.async_save

    async def race():
        await save()
        if e.c.system.pending and e.c.system.pending.get("preparing"):
            tick(e, seconds=1)
            e.hass.states.async_set(
                "climate.local",
                "cool",
                {"hvac_action": "cooling"},
                timestamp=e.clock.utcnow().timestamp(),
            )

    monkeypatch.setattr(e.c.system, "async_save", race)
    with pytest.raises(ServiceValidationError):
        await e.c.async_set_system_mode("heat", "gas")
    assert not commands(e) and not e.c.system.pending


@pytest.mark.parametrize("case", ["malformed", "legacy", "unknown_phase", "bad_guard"])
async def test_uncertain_window_snapshot_never_restarts_equipment(engine, case):
    e = engine
    setup_system(e)
    restore = {"mode": "heat", "phase": "paused", "aux_entity": "switch.ecobee_aux", "aux": True}
    if case == "malformed":
        restore = ["bad"]
    elif case == "unknown_phase":
        restore["phase"] = "other"
    elif case == "bad_guard":
        restore.update(phase="pausing", guard_until="tomorrow")
    await old_store(
        e,
        "windows",
        {
            "climate_entity": "climate.test",
            "restore": restore,
            "active": False,
        },
    )
    await e.c.windows.async_load()
    await e.c.async_refresh()
    assert e.c.last_update_success and e.c.windows.error and e.c.windows.busy
    assert not commands(e)
    assert e.c.system.snapshot()["can_abandon"]
    await e.c.async_set_system_mode("off")
    assert [x[2]["hvac_mode"] for x in commands(e)] == ["off"]
    assert not e.c.windows.busy


@pytest.mark.parametrize("replace", ["thermostat", "switch"])
async def test_saved_window_start_cannot_address_reused_entity_names(engine, replace):
    e = engine
    setup_system(e, "heat", aux="on")
    e.c.windows.aux_entity = e.c._aux_entity
    e.service.side_effect = None
    await e.c.async_set_windows_open(True)
    tick(e, seconds=1)
    setup_system(e, "off")
    await e.c.async_refresh()
    assert e.c.windows.restore["phase"] == "paused"
    if replace == "thermostat":
        e.registry["climate.test"].unique_id = "second"
        e.registry["switch.ecobee_aux"].unique_id = "second_aux_heat_only"
    else:
        e.registry["switch.ecobee_aux"].id = "another"
    fresh = ClimadoCoordinator(e.hass, e.entry)
    try:
        await fresh.async_restore_runtime()
        assert fresh.system.aux_ready()  # valid pairing, changed identity
        await fresh.async_set_windows_open(False)
        assert fresh.windows.error and fresh.windows.busy
        assert [x[1] for x in commands(e)] == ["set_hvac_mode"]
    finally:
        await fresh.async_unload()


async def test_reused_switch_registration_during_start_save(engine, monkeypatch):
    e = engine
    setup_system(e)
    save = e.c.system.async_save

    async def replace():
        await save()
        e.registry["switch.ecobee_aux"].id = "new"

    monkeypatch.setattr(e.c.system, "async_save", replace)
    with pytest.raises(ServiceValidationError):
        await e.c.async_set_system_mode("heat", "gas")
    assert not commands(e) and not e.c.system.pending


async def test_automatic_permission_does_not_travel_to_replacement_switch(engine):
    e = engine
    await arm(e)
    e.registry["switch.ecobee_aux"].id = "replacement"
    fresh = ClimadoCoordinator(e.hass, e.entry)
    try:
        await fresh.async_restore_runtime()
        assert fresh.auto_fuel.error and not fresh.auto_fuel.enabled
        assert (await fresh.auto_fuel._store.async_load())["enabled"] is False
    finally:
        await fresh.async_unload()


async def test_b12_interrupted_handoff_requires_fresh_full_rest(engine):
    e = engine
    report(e, "heat_pump", "off")
    await old_store(
        e,
        "auto_fuel",
        {
            "context": ["climate.test", "switch.ecobee_aux", "sensor.outdoor"],
            "enabled": True,
            "phase": "stopping",
            "expected": "heat_pump",
            "error": None,
        },
    )
    await e.c.async_restore_runtime()
    await e.c.async_refresh()
    assert not e.c.auto_fuel.enabled and e.c.system.rest_required
    tick(e, minutes=4, seconds=59)
    with pytest.raises(ServiceValidationError, match="rest"):
        await e.c.async_set_system_mode("heat", "gas")
    assert not commands(e)
    tick(e, seconds=1)
    await e.c.async_set_system_mode("heat", "gas")
    assert [a[1] for a in commands(e)] == ["turn_on"]


async def test_window_pause_preempts_wait_for_heat(engine):
    e = engine
    setup_system(e)
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(domain, service, data, **kwargs):
        if service == "turn_on":
            started.set()
            await release.wait()
            tick(e, seconds=1)
            setup_system(e, mode="heat", aux="on")
        elif service == "set_hvac_mode":
            assert data["hvac_mode"] == "off"
            tick(e, seconds=1)
            setup_system(e)

    e.service.side_effect = delayed
    start = asyncio.create_task(e.c.async_set_system_mode("heat", "gas"))
    try:
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(e.c.async_set_windows_open(True), 2)
        with pytest.raises(TimeoutError):
            await start
        assert [x[1] for x in commands(e)] == ["turn_on", "set_hvac_mode"]
        assert e.c.windows.busy and e.c.system.pending["waiting_for_start"]
    finally:
        release.set()
        await asyncio.wait_for(e.hass.async_block_till_done(wait_background_tasks=True), 2)
    await e.c.async_refresh()
    assert e.c._hvac_mode() == "off" and len(commands(e)) == 3
    assert not e.c.system.pending and e.c.windows.active


async def test_late_lookalike_target_does_not_create_release_authority(engine):
    e = engine
    e.hass.services.async_register("ecobee", "resume_program", AsyncMock())
    e.c.set_tunable("comfort_home", 21)
    e.service.side_effect = None
    await e.c.async_refresh()
    assert e.c._pending_command
    tick(e, hours=2)
    climate(e, temperature=21)
    e.c.enabled = False
    await e.c.async_refresh()
    assert not e.c.comfort.owned and not e.c._pending_command
    assert [a[1] for a in commands(e)] == ["set_temperature"]


async def test_first_manual_adjustment_after_timely_confirmation_is_respected(engine):
    e = engine
    e.c.set_tunable("comfort_home", 21)
    await e.c.async_refresh()
    assert e.c.comfort.owned
    tick(e, seconds=5)
    climate(e, temperature=23)
    await e.c.async_refresh()
    assert not e.c.comfort.owned and e.c._manual_hold == ("temp", 23)
    assert len(commands(e)) == 1


async def test_undispatched_comfort_snapshot_cannot_claim_external_hold(engine):
    e = engine
    e.hass.services.async_register("ecobee", "resume_program", AsyncMock())
    e.c._sync_hvac_context()
    assert e.c.comfort.begin(("temp", 22))
    await e.c.comfort.save()
    tick(e, seconds=1)
    climate(e, temperature=22)
    fresh = ClimadoCoordinator(e.hass, e.entry)
    fresh.enabled = False
    try:
        await fresh.async_restore_runtime()
        await fresh.async_refresh()
        assert not fresh.comfort.owned and not commands(e)
    finally:
        await fresh.async_unload()


@pytest.mark.parametrize("origin", ["cloud", "local", "local_equipment"])
async def test_morning_retry_waits_for_running_cycle(engine, origin):
    e = engine
    await arm(e, "heat_pump")
    e.c.set_tunable("heat_home", 21.5)
    e.clock.set("2026-11-03T07:00:00")
    report(e, "heat_pump")
    e.hass.states.async_remove("sensor.outdoor")
    await e.c.async_refresh()
    tick(e, minutes=5)
    await e.c.async_refresh()
    assert [a[1] for a in commands(e)] == ["set_temperature"]
    tick(e, minutes=5)
    report(
        e,
        "heat_pump",
        action="heating" if origin == "cloud" else "idle",
        equipment="heatPump" if origin == "cloud" else "",
    )
    if origin != "cloud":
        e.entry.options["local_feedback_entity"] = "climate.local"
        attrs = (
            {"hvac_action": "heating"}
            if origin == "local"
            else {"hvac_action": "idle", "equipment_running": "heatPump"}
        )
        e.hass.states.async_set(
            "climate.local", "heat", attrs, timestamp=e.clock.utcnow().timestamp()
        )
    await e.c.async_refresh()
    assert e.c.data["reason"] == "home/waiting-for-gas" and len(commands(e)) == 1
    tick(e, minutes=1)
    report(e, "heat_pump")
    if origin != "cloud":
        e.hass.states.async_set(
            "climate.local", "heat", {"hvac_action": "idle"}, timestamp=e.clock.utcnow().timestamp()
        )
    await e.c.async_refresh()
    assert [a[1] for a in commands(e)] == ["set_temperature", "set_temperature"]


async def test_disabled_missing_reports_are_cleared_without_any_actuator_call(engine):
    e = engine
    await arm(e, "heat_pump")
    e.clock.set("2026-11-03T07:00:00")
    report(e, "heat_pump", equipment=None)
    await e.c.async_refresh()
    assert e.c.auto_fuel.missing_report
    await e.c.auto_fuel.set_enabled(False)
    e.c._publish_observation()
    assert not e.c.data["auto_fuel"]["missing_report"]
    assert not commands(e)


async def test_manual_intent_rejected_before_dispatch_keeps_automatic(engine, monkeypatch):
    e = engine
    await arm(e)
    with monkeypatch.context() as m:
        m.setattr(e.c.system._store, "_async_write_data", fail_write())
        with pytest.raises(OSError):
            await e.c.async_set_system_mode("off")
    assert not commands(e) and e.c.auto_fuel.enabled and not e.c.system.pending
    assert (await e.c.auto_fuel._store.async_load())["enabled"]
    await e.c.auto_fuel.step("ultra_low")
    assert e.c.auto_fuel.enabled


async def test_unload_keeps_late_service_busy_and_cancels_old_timer(engine):
    e = engine
    setup_system(e)
    entered, release = asyncio.Event(), asyncio.Event()

    async def stuck(*args, **kwargs):
        entered.set()
        await release.wait()

    e.service.side_effect = stuck
    request = asyncio.create_task(e.c.async_set_system_mode("heat", "gas"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(e.c.async_unload(), 2)
        with pytest.raises(TimeoutError):
            await request
        assert e.c.closed and not e.c._boundary_unsub
        fresh = ClimadoCoordinator(e.hass, e.entry)
        e.hass.data["climado"] = {"test": fresh}
        await fresh.async_restore_runtime()
        await fresh.async_refresh()
        assert fresh.dispatch.busy and fresh.system.pending
        assert len(commands(e)) == 1
    finally:
        release.set()
        await asyncio.wait_for(e.hass.async_block_till_done(wait_background_tasks=True), 2)
    try:
        assert not fresh.dispatch.busy and not e.c._boundary_unsub
        assert not fresh.system.snapshot()["can_start"]
        assert len(commands(e)) == 1
    finally:
        await fresh.async_unload()


async def test_no_storage_permission_anywhere_reports_manual_repair_before_restart(
    engine, monkeypatch
):
    e = engine
    await arm(e)
    with monkeypatch.context() as m:
        m.setattr(e.c.auto_fuel._store, "_async_write_data", fail_write())
        m.setattr(e.c.auto_fuel._store, "async_remove", AsyncMock(side_effect=OSError("read only")))
        m.setattr(e.c.auto_fuel._revocation, "_async_write_data", fail_write())
        with pytest.raises(OSError, match="before restart"):
            await e.c.async_set_fuel_automation(False)
        assert (
            not e.c.auto_fuel.enabled and e.c.data["heating_alerts"]["status"] == "command_failed"
        )
        assert not commands(e)
    # A new disable after repair verifies the durable state.
    await e.c.auto_fuel.set_enabled(False)
    assert not (await e.c.auto_fuel._store.async_load())["enabled"]


async def test_b12_error_without_unconfirmed_flag_requires_acknowledgment(engine):
    e = engine
    report(e, "heat_pump")
    climate(e, temperature=16)
    await old_store(
        e,
        "system",
        {
            "climate_entity": "climate.test",
            "aux_entity": "switch.ecobee_aux",
            "pending": None,
            "error": "Thermostat did not confirm the requested mode",
        },
    )
    await e.c.async_restore_runtime()
    await e.c.async_refresh()
    assert not commands(e) and e.c.system.unconfirmed
    assert e.c.data["reason"] == "system_mode_unconfirmed"


@pytest.mark.parametrize("attrs", [{}, {"hvac_action": "idle", "equipment_running": "unknown"}])
async def test_missing_local_action_cannot_starve_morning_home(engine, attrs):
    e = engine
    await arm(e, "heat_pump")
    e.entry.options["local_feedback_entity"] = "climate.local"
    e.c.set_tunable("heat_home", 21.5)
    e.clock.set("2026-11-03T07:00:00")
    for minute in (0, 4, 5):
        e.clock.set(f"2026-11-03T07:0{minute}:00")
        report(e, "heat_pump")
        e.hass.states.async_set(
            "climate.local", "heat", attrs, timestamp=e.clock.utcnow().timestamp()
        )
        await e.c.async_refresh()
        if minute < 5:
            assert not commands(e)
        assert "local" in (e.c.auto_fuel.missing_report or "")
    assert [a[1] for a in commands(e)] == ["set_temperature"]


async def test_equipment_restarts_while_saving_morning_fallback(engine, monkeypatch):
    e = engine
    await arm(e, "heat_pump")
    e.c.set_tunable("heat_home", 21.5)
    e.clock.set("2026-11-03T07:00:00")
    report(e, "heat_pump")
    e.hass.states.async_remove("sensor.outdoor")
    await e.c.async_refresh()
    assert not commands(e)
    save = e.c.comfort.save

    async def restart():
        await save()
        if e.c._pending_command:
            tick(e, seconds=1)
            climate(e, hvac_action="heating", equipment_running="heatPump")

    with monkeypatch.context() as m:
        m.setattr(e.c.comfort, "save", restart)
        tick(e, minutes=5)
        await e.c.async_refresh()
    assert not commands(e) and not e.c._pending_command
    tick(e, seconds=1)
    climate(e, hvac_action="idle", equipment_running="")
    await e.c.async_refresh()
    assert [a[1] for a in commands(e)] == ["set_temperature"]


@pytest.mark.parametrize("stage", ["window", "system"])
async def test_vacation_at_window_pause_save_blocks_automatic_off(engine, monkeypatch, stage):
    e = engine
    setup_system(e, "heat")
    e.c.windows.aux_entity = e.c._aux_entity
    owner, method = (e.c.windows, "_save") if stage == "window" else (e.c.system, "async_save")
    save = getattr(owner, method)

    async def vacation():
        await save()
        if e.c.windows.restore:
            climate(e, preset_mode="vacation")

    with monkeypatch.context() as m:
        m.setattr(owner, method, vacation)
        await e.c.async_set_windows_open(True)
    assert not commands(e) and not e.c.system.pending
    await e.c.async_refresh()
    assert e.c.data["reason"] == "native_vacation" and not commands(e)


async def test_device_limit_change_before_dispatch_recomputes_target(engine, monkeypatch):
    e = engine
    e.c.set_tunable("comfort_home", 26)
    save = e.c.comfort.save

    async def change_limits():
        await save()
        if e.c._pending_command:
            climate(e, max_temp=24)

    with monkeypatch.context() as m:
        m.setattr(e.c.comfort, "save", change_limits)
        await e.c.async_refresh()
    assert not commands(e) and not e.c._pending_command
    await e.c.async_refresh()
    assert [a[2]["temperature"] for a in commands(e)] == [24]
    assert e.c.data["target_limited"]


@pytest.mark.parametrize("phase", ["stopping", "starting"])
@pytest.mark.parametrize("journal", ["auto_fuel", "system"])
async def test_disable_before_automatic_dispatch_cancels_saved_intent(
    engine, monkeypatch, phase, journal
):
    """A disable can arrive while a handoff owns the evaluation lock."""
    e = engine
    await arm(e, "heat_pump", 1)
    e.c.set_tunable("heat_sleep_enabled", True)
    e.c.set_tunable("heat_sleep", 20)
    tick(e, minutes=30)
    report(e, "heat_pump", outdoor=1)
    if phase == "starting":
        await e.c.async_refresh()
        tick(e, seconds=1)
        report(e, "heat_pump", "off", outdoor=1)
        await e.c.async_refresh()
        tick(e, minutes=5)
        report(e, "heat_pump", "off", outdoor=1)
        assert e.c.system.idle_since
    before = commands(e)
    pending_disable = None
    owner = getattr(e.c, journal)
    method = "async_save" if journal == "system" else "save"
    save = getattr(owner, method)

    async def interrupt():
        nonlocal pending_disable
        await save()
        if pending_disable is None and e.c.auto_fuel.phase == phase:
            pending_disable = asyncio.create_task(e.c.async_set_fuel_automation(False))
            await asyncio.sleep(0)
            assert not pending_disable.done()

    with monkeypatch.context() as m:
        m.setattr(owner, method, interrupt)
        await e.c.async_refresh()
        assert pending_disable
        await asyncio.wait_for(pending_disable, 2)
    assert not e.c.auto_fuel.enabled and not e.c.system.pending
    assert not (await e.c.auto_fuel._store.async_load())["enabled"]
    assert commands(e) == before
    if phase == "starting":
        assert e.c.system.rest_required and e.c.data["heating_alerts"]["issues"]


@pytest.mark.parametrize("change", ["unit", "age", "enabled"])
async def test_hold_release_rechecks_authority_after_saving(engine, monkeypatch, change):
    e = engine
    e.hass.services.async_register("ecobee", "resume_program", AsyncMock())
    e.c.set_tunable("comfort_home", 22)
    await e.c.async_refresh()
    assert e.c.comfort.owned == ("temp", 22)
    e.c.enabled = False
    save = e.c.comfort.save

    async def interrupt():
        await save()
        if e.c.comfort.releasing:
            if change == "age":
                tick(e, minutes=10)
            else:
                e.c.enabled = True

    with monkeypatch.context() as m:
        if change == "unit":
            climate(e, temperature_unit="°F")
        else:
            m.setattr(e.c.comfort, "save", interrupt)
        await e.c.async_refresh()
    assert e.c.comfort.owned == ("temp", 22) and not e.c.comfort.releasing
    assert [a[1] for a in commands(e)] == ["set_temperature"]
    tick(e, minutes=1)
    e.c.enabled = False
    climate(e, temperature_unit="°C")
    await e.c.async_refresh()
    assert [a[1] for a in commands(e)] == ["set_temperature", "resume_program"]


@pytest.mark.parametrize("token", ["heatPump", "auxHeat1", "compCool2"])
async def test_known_activity_alongside_unknown_accessory_protects_cycle(engine, token):
    e = engine
    await arm(e, "heat_pump")
    e.c.set_tunable("heat_home", 21.5)
    e.clock.set("2026-11-03T07:00:00")
    for _ in range(7):
        report(e, "heat_pump", equipment=f"fan,{token},humidifier", action=None)
        await e.c.async_refresh()
        assert not commands(e) and e.c.data["reason"] == "home/waiting-for-gas"
        tick(e, minutes=1)
    report(e, "heat_pump", equipment="fan,humidifier", action="fan")
    await e.c.async_refresh()
    assert [a[1] for a in commands(e)] == ["set_temperature"]


@pytest.mark.parametrize(
    "delay",
    ["expiry", "report", "both", "reload", "reported_off", "vacation", "too_late", "replaced"],
)
async def test_late_start_after_protective_off_handles_independent_delays(engine, delay):
    """The I/O completion, actual mode report and stop deadline are independent."""
    e = engine
    setup_system(e)
    entered, release = asyncio.Event(), asyncio.Event()
    c = e.c

    async def delayed(domain, service, data, **kwargs):
        if service == "turn_on":
            entered.set()
            await release.wait()
            if delay in ("expiry", "reload", "vacation"):
                tick(e, seconds=1)
                setup_system(e, "heat", aux="on")
                if delay == "vacation":
                    climate(e, preset_mode="vacation")
        else:
            assert data["hvac_mode"] == "off"
            tick(e, seconds=1)
            setup_system(e, "off")

    e.service.side_effect = delayed
    start = asyncio.create_task(c.async_set_system_mode("heat", "gas"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(c.async_set_system_mode("off"), 2)
        with pytest.raises(TimeoutError):
            await start
        if delay == "reload":
            await c.async_unload()
            c = ClimadoCoordinator(e.hass, e.entry)
            e.hass.data["climado"] = {"test": c}
            await c.async_restore_runtime()
            await c.async_refresh()
        if delay in ("expiry", "both"):
            tick(e, minutes=6)
            await c.async_refresh()
            assert c.system.unconfirmed and c.data["heating_alerts"]["status"] == "command_failed"
        assert not c.system.snapshot()["can_start"]
        assert len(commands(e)) == 2
    finally:
        release.set()
        await asyncio.gather(start, return_exceptions=True)
        await asyncio.wait_for(e.hass.async_block_till_done(wait_background_tasks=True), 2)
    try:
        await c.async_refresh()
        if delay in ("report", "both", "reported_off", "too_late", "replaced"):
            assert len(commands(e)) == 2 and not c.system.snapshot()["can_start"]
            tick(e, seconds=300 if delay == "too_late" else 10)
            if delay == "reported_off":
                setup_system(e, "off")
                await c.async_refresh()
                assert not c.system.pending and not c.system.unconfirmed
            tick(e, seconds=1)
            setup_system(e, "heat", aux="on")
            if delay == "replaced":
                e.registry["climate.test"].device_id = "different_device"
            await c.async_refresh()
        if delay in ("too_late", "replaced"):
            assert c.system.unconfirmed and len(commands(e)) == 2
            return
        if delay in ("reported_off", "vacation"):
            assert len(commands(e)) == 2
            return
        assert [a[1] for a in commands(e)] == ["turn_on", "set_hvac_mode", "set_hvac_mode"]
        assert commands(e)[-1][2]["hvac_mode"] == "off"
        assert not c.system.pending and not c.system.unconfirmed and c._hvac_mode() == "off"
        tick(e, seconds=1)
        setup_system(e, "heat", aux="on")
        await c.async_refresh()
        assert len(commands(e)) == 3
    finally:
        if c is not e.c:
            await c.async_unload()


@pytest.mark.parametrize(
    "condition", ["active", "new_off", "vacation", "service_removed", "restarted"]
)
async def test_protective_off_survives_accepted_but_unconfirmed_start(
    engine, monkeypatch, condition
):
    """A successful service return alone does not prove a start is finished."""
    e = engine
    setup_system(e)
    e.service.side_effect = None
    await e.c.async_set_system_mode("heat", "gas")
    tick(e, seconds=1)
    await e.c.async_set_system_mode("off")
    assert e.c.system.pending["mode"] == "off"
    tick(e, seconds=1)
    if condition == "new_off":
        setup_system(e, "off")
        await e.c.async_refresh()
        assert not e.c.system.pending
        tick(e, seconds=1)
    setup_system(e, "heat", aux="on")
    if condition == "restarted":
        fresh = ClimadoCoordinator(e.hass, e.entry)
        try:
            await fresh.async_restore_runtime()
            await fresh.async_refresh()
            assert fresh.system.unconfirmed and fresh.data["heating_alerts"]["issues"]
            assert len(commands(e)) == 2
        finally:
            await fresh.async_unload()
        return
    if condition == "service_removed":
        e.hass.services.async_remove("climate", "set_hvac_mode")
    if condition == "vacation":
        save = e.c.system.async_save

        async def begin_vacation():
            await save()
            if e.c.system.pending and e.c.system.pending["owner"] == "protective":
                climate(e, preset_mode="vacation")

        monkeypatch.setattr(e.c.system, "async_save", begin_vacation)
    await e.c.async_refresh()
    assert e.c.last_update_success
    if condition in ("vacation", "service_removed"):
        assert e.c.system.unconfirmed and e.c.data["heating_alerts"]["issues"]
        assert len(commands(e)) == 2
        return
    if condition == "new_off":
        assert len(commands(e)) == 2
        return
    assert [a[1] for a in commands(e)] == ["turn_on", "set_hvac_mode", "set_hvac_mode"]
    assert commands(e)[-1][2]["hvac_mode"] == "off"
    tick(e, seconds=10)
    setup_system(e, "heat", aux="on")
    await e.c.async_refresh()
    assert len(commands(e)) == 3
    tick(e, seconds=1)
    setup_system(e, "off")
    await e.c.async_refresh()
    assert not e.c.system.unconfirmed and not e.c.system.pending


@pytest.mark.parametrize("season", ["heat", "cool"])
async def test_disappearing_limits_hold_back_writes_without_resetting_confirmation(engine, season):
    e = engine
    e.service.side_effect = None
    e.entry.options.update(heating_enabled=True, comfort_home=22, heat_home=22)
    climate(e, season, temperature=20)
    await e.c.async_refresh()
    assert e.c._pending_command == ("temp", 22) and e.c.comfort.attempts == 1
    tick(e, minutes=1)
    attrs = dict(e.hass.states.get("climate.test").attributes)
    del attrs["min_temp"]
    e.hass.states.async_set("climate.test", season, attrs, timestamp=e.clock.utcnow().timestamp())
    await e.c.async_refresh()
    assert e.c.data["command_error"] and e.c.data["target"] is None
    assert e.c._pending_command == ("temp", 22) and e.c.comfort.attempts == 1
    tick(e, minutes=1)
    climate(e, min_temp=7)
    await e.c.async_refresh()
    assert len(commands(e)) == 1
    tick(e, seconds=1)
    climate(e, temperature=22)
    await e.c.async_refresh()
    assert e.c.data["applied"] == 22 and not e.c.data["command_error"]
    assert len(commands(e)) == 1 and not e.c._pending_command
