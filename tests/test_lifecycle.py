"""Isolated HA config-entry tests. Run from the checkout root, with no live devices.

The integration is discovered in a temp directory. Static routes are registered
in memory without binding a port. Thermostat calls are recorded locally.
"""

import asyncio
import json
import shutil
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest
from homeassistant import bootstrap, config_entries, loader
from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL, UrlManager
from homeassistant.components.http.server import (
    KEY_ALLOW_CONFIGURED_CORS,
    HomeAssistantHTTP,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

import custom_components.climado as module


@pytest.fixture
async def station(tmp_path):
    shutil.copytree(
        Path.cwd() / "custom_components" / "climado",
        tmp_path / "custom_components" / "climado",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    hass = HomeAssistant(str(tmp_path))
    hass.config.skip_pip = True
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    assert await bootstrap.async_load_base_functionality(hass)
    hass.config.components.add("climado")
    hass.http = HomeAssistantHTTP(hass, None, None, None, None, 0, [], "modern")
    hass.http.app[KEY_ALLOW_CONFIGURED_CORS] = lambda route: None
    hass.data[DATA_EXTRA_MODULE_URL] = UrlManager(lambda *args: None, [])
    hass.states.async_set(
        "climate.test",
        "cool",
        {
            "hvac_modes": ["heat", "cool", "off"],
            "min_temp": 7,
            "max_temp": 35,
            "target_temp_step": 0.5,
            "temperature": 23.5,
            "current_temperature": 22.5,
            "preset_mode": "temp",
            "equipment_running": "",
            "hvac_action": "idle",
        },
    )
    hass.states.async_set("sensor.main", "23", {"unit_of_measurement": "°C"})
    hass.states.async_set("person.test", "home")
    calls = []

    async def record(call):
        calls.append((call.domain, call.service, dict(call.data)))

    for domain, service in [
        ("climate", "set_temperature"),
        ("climate", "set_preset_mode"),
        ("climate", "set_hvac_mode"),
        ("ecobee", "resume_program"),
    ]:
        hass.services.async_register(domain, service, record)
    try:
        yield hass, calls
    finally:
        for en in hass.config_entries.async_entries("climado"):
            if en.state == config_entries.ConfigEntryState.LOADED:
                await hass.config_entries.async_unload(en.entry_id)
        await hass.async_stop(force=True)


def make_entry(climate="climate.test", name="Test", **overrides):
    return config_entries.ConfigEntry(
        version=1,
        minor_version=1,
        domain="climado",
        title=name,
        source="user",
        unique_id=climate,
        discovery_keys=MappingProxyType({}),
        subentries_data=[],
        data={
            "name": name,
            "climate_entity": climate,
            "main_temp_sensor": "sensor.main",
            "presence_entities": ["person.test"],
            "night_start": "00:00:00",
            "night_end": "00:00:00",
            "onpeak_coast_offset": 0,
            "precool_depth": 0,
            **overrides,
        },
        options={},
    )


async def test_real_ha(station):
    hass, calls = station
    en = make_entry()
    await hass.config_entries.async_add(en)
    await hass.async_block_till_done()
    assert en.state is config_entries.ConfigEntryState.LOADED
    states = {s.entity_id: s.state for s in hass.states.async_all() if "climado" in s.entity_id}
    assert len(states) == 44
    for entity in states:
        assert hass.states.get(entity).attributes.get("climado_key"), entity
    assert f"{module.CARD_URL}?v={module.VERSION}" in hass.data[DATA_EXTRA_MODULE_URL].urls
    assert any(
        resource.canonical == "/climado_static" for resource in hass.http.app.router.resources()
    )
    assert hass.data["climado"][en.entry_id].data["mode"] == "home"
    assert not calls
    opt = await hass.config_entries.options.async_init(en.entry_id)
    assert opt["type"] == "form"
    assert await hass.config_entries.async_reload(en.entry_id)
    await hass.async_block_till_done()
    assert set(states) == {s.entity_id for s in hass.states.async_all() if "climado" in s.entity_id}
    assert not calls
    assert await hass.config_entries.async_unload(en.entry_id)
    assert not hass.services.has_service("climado", "set_system_mode")


async def bind_thermostat(hass):
    """Create Ecobee registry entries without starting any network platform."""
    ecobee = config_entries.ConfigEntry(
        version=1,
        minor_version=1,
        domain="ecobee",
        title="Ecobee",
        source="user",
        unique_id="account",
        discovery_keys=MappingProxyType({}),
        subentries_data=[],
        data={},
        options={},
    )
    hass.config_entries._entries[ecobee.entry_id] = ecobee
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=ecobee.entry_id,
        identifiers={("ecobee", "unit")},
    )
    registry = er.async_get(hass)
    attrs = dict(hass.states.get("climate.test").attributes)
    hass.states.async_remove("climate.test")
    thermostat = registry.async_get_or_create(
        "climate",
        "ecobee",
        "unit",
        config_entry=ecobee,
        device_id=device.id,
        suggested_object_id="test",
    )
    aux = registry.async_get_or_create(
        "switch",
        "ecobee",
        "unit_aux_heat_only",
        config_entry=ecobee,
        device_id=device.id,
        suggested_object_id="original",
    )
    assert thermostat.entity_id == "climate.test" and aux.entity_id == "switch.original"
    hass.states.async_set("climate.test", "cool", attrs)
    hass.states.async_set("switch.original", "off")
    await hass.async_block_till_done()


async def electric_setup(hass, clock, monkeypatch):
    """Create a registered, heat-only Ecobee and a tariff calendar offline."""
    hass.config.components.update({"frontend", "http"})
    clock.set("2026-12-23 16:05")
    for name in ("electric", "feedback", "coordinator"):
        monkeypatch.setattr(
            f"custom_components.climado.{name}.async_track_point_in_time",
            Mock(side_effect=lambda *args: Mock()),
        )
    await bind_thermostat(hass)
    attrs = {
        **hass.states.get("climate.test").attributes,
        "temperature_unit": "°C", "hvac_modes": ["heat", "off"],
        "supported_features": 411, "current_temperature": 10.9, "temperature": 9,
        "climate_mode": "Home", "preset_mode": "home",
    }
    hass.states.async_set("climate.test", "heat", attrs, timestamp=clock.utcnow().timestamp())
    day = er.async_get(hass).async_get_or_create(
        "binary_sensor", "workday", "calendar", suggested_object_id="tariff"
    )
    hass.states.async_set(day.entity_id, "on")
    return {"name": "Garage", "climate_entity": "climate.test", "workday_sensor": day.entity_id}


async def electric_flow(hass, data):
    flow = hass.config_entries.flow
    form = await flow.async_init("climado", context={"source": "user"})
    assert form["type"] == "menu" and "electric" in form["menu_options"]
    form = await flow.async_configure(form["flow_id"], {"next_step_id": "electric"})
    assert form["step_id"] == "electric"
    result = await flow.async_configure(form["flow_id"], data)
    await hass.async_block_till_done()
    return result


@pytest.mark.parametrize(("preference", "hold"), [
    ("nextPeriod", "nextTransition"), ("indefinite", "indefinite"),
    ("useEndTime2hour", "holdHours"), ("useEndTime4hour", "holdHours"),
])
async def test_real_ecobee_climate_driver_offline(station, monkeypatch, preference, hold):
    """Real HA Climate and Ecobee services, stopping at the outbound HTTP boundary."""
    from homeassistant.components import ecobee
    from pyecobee import Ecobee

    hass, calls = station
    for service in ("set_temperature", "set_preset_mode", "set_hvac_mode"):
        hass.services.async_remove("climate", service)
    hass.services.async_remove("ecobee", "resume_program")
    hass.config.components.update({"frontend", "http"})
    # Use real state-report timestamps, but choose the local tariff period.
    tariff_time = Mock(wraps=dt_util)
    tariff_time.now.return_value = datetime(2026, 12, 23, 16, 0, tzinfo=ZoneInfo("America/Toronto"))
    monkeypatch.setattr("custom_components.climado.electric.dt_util", tariff_time)
    monkeypatch.setattr("custom_components.climado.electric.async_track_point_in_time",
                        Mock(side_effect=lambda *args: Mock()))
    thermostat = {
        "name": "Garage", "identifier": "simulated-garage", "modelNumber": "nikeSmart",
        "settings": {"heatStages": 1, "coolStages": 0, "hvacMode": "heat",
                     "holdAction": preference, "fanMinOnTime": 0},
        "program": {"currentClimateRef": "home", "climates": [
            {"name": name, "climateRef": name.lower(), "sensors": []}
            for name in ("Home", "Sleep", "Away")
        ]},
        "events": [], "equipmentStatus": "",
        "runtime": {"connected": True, "actualTemperature": 516, "desiredHeat": 482,
                    "desiredCool": 770, "desiredFanMode": "auto"},
    }
    api = object.__new__(Ecobee)
    api.thermostats = [thermostat, {**deepcopy(thermostat), "name": "Other", "identifier": "simulated-other"}]
    requests = []

    def respond(method, _endpoint, _message, *, body):
        assert method == "POST" and body["selection"]["selectionMatch"] == "simulated-garage"
        action, = body["functions"]
        requests.append(action)
        if action["type"] == "setHold":
            thermostat["runtime"]["desiredHeat"] = action["params"]["heatHoldTemp"]
            thermostat["events"] = [{"type": "hold", "running": True, "holdClimateRef": ""}]
        else:
            assert action["type"] == "resumeProgram"
            thermostat["runtime"]["desiredHeat"] = 482
            thermostat["events"] = []

    api._request_with_refresh = respond
    monkeypatch.setattr(ecobee, "Ecobee", Mock(return_value=api))
    monkeypatch.setattr(ecobee.EcobeeData, "refresh", AsyncMock(return_value=True))
    monkeypatch.setattr(ecobee.EcobeeData, "update", AsyncMock())
    monkeypatch.setattr(ecobee, "PLATFORMS", ["climate"])
    account = config_entries.ConfigEntry(
        version=1, minor_version=1, domain="ecobee", title="Offline test", source="user",
        unique_id="simulated-account", discovery_keys=MappingProxyType({}), subentries_data=[],
        data={"api_key": "simulated", "refresh_token": "simulated"}, options={},
    )
    await hass.config_entries.async_add(account)
    await hass.async_block_till_done()
    assert account.state == config_entries.ConfigEntryState.LOADED
    try:
        day = er.async_get(hass).async_get_or_create("binary_sensor", "workday", "tariff")
        hass.states.async_set(day.entity_id, "on")
        result = await electric_flow(hass, {
            "name": "Garage", "climate_entity": "climate.garage", "workday_sensor": day.entity_id,
        })
        assert result["type"] == "create_entry", (result.get("errors"), hass.states.async_all("climate"))
        en = result["result"]
        c = hass.data["climado"][en.entry_id]
        roles = card_fixture(hass, en)["roles"]
        switch = {"entity_id": roles["enabled"]}
        assert c.data["electric"]["thermostat_target"] == 9 and not requests
        for hour, target, fahrenheit_tenths in [(16, 7, 446), (21, 8, 464), (23, 9, 482)]:
            tariff_time.now.return_value = tariff_time.now.return_value.replace(hour=hour)
            if not c.enabled:
                await hass.services.async_call("switch", "turn_on", switch, blocking=True)
            else:
                await c.async_refresh()
            await hass.async_block_till_done()
            await c.async_refresh()
            assert requests[-1]["type"] == "setHold"
            params = requests[-1]["params"]
            assert params["heatHoldTemp"] == params["coolHoldTemp"] == fahrenheit_tenths
            assert params["holdType"] == hold
            if hold == "holdHours":
                assert params["holdHours"] == (2 if "2hour" in preference else 4)
            assert c.data["electric"]["thermostat_target"] == target
            assert c.data["electric"]["hold_owned"] and c.data["mode"] == "scheduled"
            assert hass.states.get("climate.other").attributes["temperature"] == 9
            if hour == 21:
                # The same change the card sends. Verify conversion, device
                # scope and read-back at a half degree on the active tier.
                await hass.services.async_call("number", "set_value", {
                    "entity_id": roles["electric_day"], "value": 8.5,
                }, blocking=True)
                await hass.async_block_till_done()
                await c.async_refresh()
                assert requests[-1]["params"]["heatHoldTemp"] == 473
                assert c.data["electric"]["thermostat_target"] == 8.5
                assert hass.states.get("climate.other").attributes["temperature"] == 9
        await hass.services.async_call("switch", "turn_off", switch, blocking=True)
        await hass.async_block_till_done()
        await c.async_refresh()
        assert len(requests) == 5 and not calls
        assert requests[-1] == {"type": "resumeProgram", "params": {"resumeAll": "false"}}
        assert c.data["mode"] == "monitoring" and not c.data["electric"]["hold_owned"]
        assert hass.states.get("climate.other").attributes["preset_mode"] == "home"
        await hass.config_entries.async_unload(en.entry_id)
    finally:
        await hass.config_entries.async_unload(account.entry_id)


@pytest.mark.parametrize("problem", ["name", "workday_sensor", "climate_entity", "units"])
async def test_electric_rejects_unsafe_setup(station, clock, monkeypatch, problem):
    hass, calls = station
    data = await electric_setup(hass, clock, monkeypatch)
    if problem == "units":
        hass.config.units = US_CUSTOMARY_SYSTEM
        problem = "climate_entity"
    elif problem == "climate_entity":
        attrs = dict(hass.states.get("climate.test").attributes)
        hass.states.async_set("climate.test", "heat", {**attrs, "hvac_modes": ["cool", "heat", "off"]})
    else:
        data[problem] = "  " if problem == "name" else "binary_sensor.motion"
    result = await electric_flow(hass, data)
    assert result["type"] == "form" and problem in result["errors"]
    assert not hass.config_entries.async_entries("climado") and not calls


async def test_electric_and_comfort_load_and_control_separately(station, clock, monkeypatch):
    hass, calls = station
    house = make_entry("climate.second", "Main Floor")
    data = await electric_setup(hass, clock, monkeypatch)
    attrs = dict(hass.states.get("climate.test").attributes)
    hass.states.async_set(
        "climate.second", "cool",
        {**attrs, "temperature": 23.5, "current_temperature": 22.5,
         "hvac_modes": ["heat", "cool", "off"], "preset_mode": "temp"},
        timestamp=clock.utcnow().timestamp(),
    )
    await hass.config_entries.async_add(house)
    await hass.async_block_till_done()
    assert house.state == config_entries.ConfigEntryState.LOADED
    assert len([s for s in hass.states.async_all() if "climado_main_floor" in s.entity_id]) == 44
    result = await electric_flow(hass, data)
    assert result["type"] == "create_entry"
    garage = result["result"]
    assert garage.state == config_entries.ConfigEntryState.LOADED
    assert (await electric_flow(hass, data))["reason"] == "already_configured"
    states = [s for s in hass.states.async_all() if "climado_garage" in s.entity_id]
    entities = {s.attributes["climado_key"]: s.entity_id for s in states}
    assert len(states) == 9 and set(entities) == {
        "effective_mode", "resolved_target", "rate_tier", "running_equipment", "electricity_price",
        "enabled", "electric_overnight", "electric_day", "electric_peak",
    }

    def state(key):
        return hass.states.get(entities[key])

    async def send(key, service, **kwargs):
        entity = entities[key]
        await hass.services.async_call(
            entity.split(".")[0], service, {"entity_id": entity, **kwargs}, blocking=True,
        )
        await hass.async_block_till_done()

    assert state("enabled").state == "off" and not calls
    assert state("effective_mode").state == "monitoring"
    assert state("effective_mode").attributes["thermostat_target"] == 9
    assert state("rate_tier").attributes["profile"] == "weekday"
    assert state("rate_tier").attributes["next_rate_change"]["target"] == 8
    assert float(state("resolved_target").state) == 7
    for service, fields in [
        ("start_pre_arrival", {}), ("clear_pre_arrival", {}),
        ("extend_pre_arrival", {"expected_until": "test"}),
        ("set_system_mode", {"hvac_mode": "off"}), ("set_rate_plan", {"plan": {}}),
        ("set_fuel_automation", {"enabled": True}), ("recover_fuel_automation", {}),
    ]:
        with pytest.raises(ServiceValidationError, match="electric heat"):
            await hass.services.async_call(
                "climado", service, {"entry_id": garage.entry_id, **fields}, blocking=True,
            )
    with pytest.raises(ServiceValidationError, match="entry_id"):
        await hass.services.async_call("climado", "start_pre_arrival", {}, blocking=True)
    await send("electric_day", "set_value", value=8.5)
    assert state("electric_peak").attributes["max"] == 8.5
    assert state("electric_overnight").attributes["min"] == 8.5 and not calls
    await send("enabled", "turn_on")
    assert calls == [("climate", "set_temperature", {"entity_id": "climate.test", "temperature": 7})]
    assert state("effective_mode").state == "waiting"
    hass.states.async_set("climate.test", "heat", {**attrs, "temperature": 7, "preset_mode": "temp"},
                          timestamp=clock.utcnow().timestamp())
    await hass.data["climado"][garage.entry_id].async_refresh()
    assert state("effective_mode").state == "scheduled"
    assert await hass.config_entries.async_reload(garage.entry_id)
    await hass.async_block_till_done()
    assert state("enabled").state == "on" and state("effective_mode").attributes["hold_owned"]
    assert float(state("electric_day").state) == 8.5 and len(calls) == 1
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": "number.climado_main_floor_home_comfort", "value": 22}, blocking=True,
    )
    await hass.data["climado"][house.entry_id].async_refresh()
    assert calls[1] == ("climate", "set_temperature", {"entity_id": "climate.second", "temperature": 22})
    await send("enabled", "turn_off")
    assert calls[2:] == [("ecobee", "resume_program", {"entity_id": "climate.test", "resume_all": False})]
    hass.states.async_set("climate.test", "heat", attrs, timestamp=clock.utcnow().timestamp())
    await hass.data["climado"][garage.entry_id].async_refresh()
    assert state("enabled").state == "off" and state("effective_mode").state == "monitoring"
    options = hass.config_entries.options
    form = await options.async_init(garage.entry_id)
    assert form["step_id"] == "electric"
    result = await options.async_configure(form["flow_id"], {
        "name": "Workshop", "workday_sensor": data["workday_sensor"],
    })
    await hass.async_block_till_done()
    assert result["type"] == "create_entry" and garage.options["name"] == "Workshop"
    assert state("enabled").state == "off" and len(calls) == 3
    assert await hass.config_entries.async_unload(garage.entry_id)
    assert hass.services.has_service("climado", "start_pre_arrival")
    assert hass.data["climado"][house.entry_id].enabled


async def test_clearing_entity_field(station):
    hass, _calls = station
    await bind_thermostat(hass)
    en = make_entry()
    await hass.config_entries.async_add(en)
    await hass.async_block_till_done()
    form = await hass.config_entries.options.async_init(en.entry_id)
    cfg = dict(en.data)
    cfg.update(
        local_feedback_entity="climate.feedback",
        aux_heat_switch="switch.original",
        outdoor_temp_sensor="sensor.outside",
    )
    args = {
        k: v
        for k, v in cfg.items()
        if k
        in (
            "climate_entity",
            "main_temp_sensor",
            "name",
            "local_feedback_entity",
            "aux_heat_switch",
            "outdoor_temp_sensor",
        )
    }
    save = await hass.config_entries.options.async_configure(form["flow_id"], args)
    assert save["type"] == "create_entry"
    await hass.async_block_till_done()
    assert en.options["local_feedback_entity"] == "climate.feedback"
    form = await hass.config_entries.options.async_init(en.entry_id)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"],
        {
            "climate_entity": "climate.test",
            "main_temp_sensor": "sensor.main",
            "name": "Test",
        },
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    controller = hass.data["climado"][en.entry_id]
    for key in ("local_feedback_entity", "aux_heat_switch", "outdoor_temp_sensor"):
        assert en.options[key] is None and controller.opt(key) is None
    assert controller._aux_entity == "switch.original"  # validated auto-discovery
    assert not controller.feedback.snapshot()["configured_entity"]


async def test_thermostat_change_rejected(station):
    hass, calls = station
    one, two = make_entry(), make_entry("climate.second", "Other")
    hass.states.async_set(
        "climate.second", "cool", dict(hass.states.get("climate.test").attributes)
    )
    for entry in (one, two):
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()
    form = await hass.config_entries.options.async_init(two.entry_id)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"],
        {
            "climate_entity": "climate.test",
            "main_temp_sensor": "sensor.main",
            "name": "Other",
        },
    )
    assert result["type"] == "form" and result["errors"]["climate_entity"] == "thermostat_fixed"
    await hass.async_block_till_done()
    assert one.state == two.state == config_entries.ConfigEntryState.LOADED
    assert two.unique_id == "climate.second"
    assert {c.opt("climate_entity") for c in hass.data["climado"].values()} == {
        "climate.test",
        "climate.second",
    }
    for key, value in [("test", 22), ("other", 24)]:
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": f"number.climado_{key}_home_comfort", "value": value},
            blocking=True,
        )
    for c in list(hass.data["climado"].values()):
        await c.async_refresh()
    assert {a[2]["temperature"] for a in calls} == {22, 24}
    assert {a[2]["entity_id"] for a in calls} == {"climate.test", "climate.second"}


async def test_plan_across_entries(station):
    hass, _calls = station
    one, two = make_entry(), make_entry("climate.second", "Other")
    hass.states.async_set(
        "climate.second", "cool", dict(hass.states.get("climate.test").attributes)
    )
    for entry in (one, two):
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()
    assert not one.options and not two.options
    plan = {"weekday": [[0, 24, "mid_peak"]], "weekend": [[0, 24, "mid_peak"]]}
    with pytest.raises(ServiceValidationError, match="entry_id"):
        await hass.services.async_call("climado", "set_rate_plan", {"plan": plan}, blocking=True)
    assert not one.options and not two.options
    data = {"plan": plan, "entry_id": two.entry_id}
    c = hass.data["climado"][two.entry_id]
    c.auto_fuel.phase = "stopping"
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("climado", "set_rate_plan", data, blocking=True)
    c.auto_fuel.phase = None
    assert not one.options and not two.options
    await hass.services.async_call("climado", "set_rate_plan", data, blocking=True)
    await hass.async_block_till_done()
    assert not one.options and two.options["rate_plan"] == plan


async def test_structural_release(station):
    hass, calls = station
    en = make_entry(heating_enabled=True)
    attrs = dict(hass.states.get("climate.test").attributes)
    hass.states.async_set("climate.test", "heat", {**attrs, "temperature": 16})
    await hass.config_entries.async_add(en)
    await hass.async_block_till_done()
    c = hass.data["climado"][en.entry_id]
    assert calls[0][2]["temperature"] == 20
    hass.states.async_set("climate.test", "heat", {**attrs, "temperature": 20})
    await hass.async_block_till_done()
    await c.async_refresh()
    assert not c._released
    form = await hass.config_entries.options.async_init(en.entry_id)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"],
        {
            "climate_entity": "climate.test",
            "main_temp_sensor": "sensor.main",
            "name": "Test",
            "outdoor_temp_sensor": "sensor.outside",
            "heating_enabled": False,
        },
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    after = hass.data["climado"][en.entry_id]
    assert after is not c and after._released and after.data["reason"] == "heating_not_enabled"
    assert [call[2] for call in calls if call[1] == "resume_program"] == [
        {"entity_id": "climate.test", "resume_all": False}
    ]


async def test_zone_ids(station):
    hass, _calls = station
    en = make_entry(name="Control Room")
    await hass.config_entries.async_add(en)
    await hass.async_block_till_done()
    states = [s.entity_id for s in hass.states.async_all() if "climado" in s.entity_id]
    assert "switch.climado_control_room_climado_control" in states
    assert "switch.climado_control_room_windows_open" in states


@pytest.mark.parametrize(
    "key,value",
    [
        ("min_temp", None),
        ("max_temp", "bad"),
        ("target_temp_step", 0),
        ("min_temp", ...),
        ("max_temp", ...),
        ("target_temp_step", ...),
        ("min_temp", "nan"),
        ("max_temp", "inf"),
        ("target_temp_step", True),
    ],
)
async def test_bad_limits_load_with_alert_and_recover(station, key, value):
    hass, calls = station
    en = make_entry()
    attrs = dict(hass.states.get("climate.test").attributes)
    broken = {**attrs, key: value, "temperature": 25}
    if value is ...:
        del broken[key]
    hass.states.async_set("climate.test", "cool", broken)
    await hass.config_entries.async_add(en)
    await hass.async_block_till_done()
    assert en.state == config_entries.ConfigEntryState.LOADED
    c = hass.data["climado"][en.entry_id]
    assert not calls and c.data["command_error"] and c.data["target"] is None
    hass.states.async_set("climate.test", "cool", {**attrs, "temperature": 25})
    # A repaired limit alone must wake the live listener.
    await hass.async_block_till_done()
    assert calls[-1][2]["temperature"] == 23.5


async def test_refresh_failure_cleans_up_and_retries(station, monkeypatch):
    hass, calls = station
    en = make_entry()
    seen = []

    async def fail_once(c):
        seen.append(c)
        raise RuntimeError("simulated first evaluation failure")

    with monkeypatch.context() as patch:
        patch.setattr(module.ClimadoCoordinator, "_evaluate", fail_once)
        await hass.config_entries.async_add(en)
        await hass.async_block_till_done()
    c = seen[0]
    assert en.state == config_entries.ConfigEntryState.SETUP_RETRY
    assert not c._unsub and not c._boundary_unsub
    assert en.entry_id not in hass.data.get("climado", {})
    assert not calls
    assert await hass.config_entries.async_reload(en.entry_id)
    await hass.async_block_till_done()
    fresh = hass.data["climado"][en.entry_id]
    assert en.state == config_entries.ConfigEntryState.LOADED and fresh is not c
    assert fresh._unsub and fresh._boundary_unsub and fresh.enabled
    assert hass.states.get("switch.climado_test_climado_control").state == "on"
    assert hass.states.get("number.climado_test_home_comfort").state == "23.5"
    assert not calls


async def test_mixed_prearrival_requires_explicit_entry(station):

    hass, calls = station
    one, two = make_entry(), make_entry("climate.second", "Other", heating_enabled=True)
    hass.states.async_set(
        "climate.second",
        "heat",
        {**hass.states.get("climate.test").attributes, "temperature": 20},
    )
    hass.states.async_set("person.test", "not_home")
    for entry in (one, two):
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()
    assert not calls
    with pytest.raises(ServiceValidationError, match="entry_id"):
        await hass.services.async_call(
            "climado",
            "start_pre_arrival",
            {"only_if_above": 20, "target": 22, "force": True},
            blocking=True,
        )
    await hass.async_block_till_done()
    assert not calls and not any(c._prearrival_active() for c in hass.data["climado"].values())
    args = {"only_if_above": 20, "target": 22, "force": True}
    with pytest.raises(ServiceValidationError, match="threshold"):
        await hass.services.async_call(
            "climado", "start_pre_arrival", {**args, "entry_id": two.entry_id}, blocking=True
        )
    assert not calls and not any(c._prearrival_active() for c in hass.data["climado"].values())
    await hass.services.async_call(
        "climado", "start_pre_arrival", {**args, "entry_id": one.entry_id}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.data["climado"][one.entry_id]._prearrival_active()
    assert not hass.data["climado"][two.entry_id]._prearrival_active()
    assert calls == [
        ("climate", "set_temperature", {"entity_id": "climate.test", "temperature": 22})
    ]

    with pytest.raises(ServiceValidationError, match="entry_id"):
        await hass.services.async_call("climado", "clear_pre_arrival", {}, blocking=True)
    assert hass.data["climado"][one.entry_id]._prearrival_active()
    await hass.services.async_call(
        "climado", "clear_pre_arrival", {"entry_id": one.entry_id}, blocking=True
    )
    assert not hass.data["climado"][one.entry_id]._prearrival_active()


async def test_frontend_registration_retries(station, monkeypatch):
    hass, _calls = station
    with monkeypatch.context() as patch:
        patch.setattr(
            hass.http,
            "async_register_static_paths",
            AsyncMock(side_effect=OSError("transient")),
        )
        with pytest.raises(OSError, match="transient"):
            await module._register_frontend(hass)
    actual = AsyncMock(wraps=hass.http.async_register_static_paths)
    monkeypatch.setattr(hass.http, "async_register_static_paths", actual)
    await asyncio.gather(*(module._register_frontend(hass) for _ in range(3)))
    actual.assert_awaited_once()
    assert hass.data["climado_frontend"] is True
    assert len(hass.data[DATA_EXTRA_MODULE_URL].urls) == 1
    assert any(r.canonical == "/climado_static" for r in hass.http.app.router.resources())


async def test_frontend_url_failure_reuses_path(station, monkeypatch):
    hass, _ = station
    actual = AsyncMock(wraps=hass.http.async_register_static_paths)
    monkeypatch.setattr(hass.http, "async_register_static_paths", actual)
    with monkeypatch.context() as patch:

        def fail(*args):
            raise RuntimeError("URL failure")

        patch.setattr(module, "add_extra_js_url", fail)
        with pytest.raises(RuntimeError):
            await module._register_frontend(hass)
    await module._register_frontend(hass)
    actual.assert_awaited_once()
    assert len(hass.data[DATA_EXTRA_MODULE_URL].urls) == 1


async def test_onboarding_without_presence_is_accepted(station):
    hass, _calls = station
    # The fixture provides the in-memory HTTP and frontend objects.
    hass.config.components.update({"frontend", "http"})
    form = await hass.config_entries.flow.async_init("climado", context={"source": "user"})
    assert form["type"] == "menu"
    form = await hass.config_entries.flow.async_configure(form["flow_id"], {"next_step_id": "comfort"})
    assert form["type"] == "form"
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"],
        {
            "climate_entity": "climate.test",
            "main_temp_sensor": "sensor.main",
            "night_start": "00:00:00",
            "night_end": "00:00:00",
            "precool_depth": 0,
            "onpeak_coast_offset": 0,
        },
    )
    await hass.async_block_till_done()
    assert result["type"] == "create_entry"
    en = result["result"]
    assert en.state == config_entries.ConfigEntryState.LOADED
    c = hass.data["climado"][en.entry_id]
    assert c.enabled and c.data["occupied"] and not c._absence_since
    assert c.opt("presence_entities") == c.opt("occupancy_entities") == []


async def test_real_button_and_time_entities(station):
    """Positive control. Go through the actual HA service and entity layers."""
    hass, _calls = station
    en = make_entry()
    hass.states.async_set("person.test", "not_home")
    await hass.config_entries.async_add(en)
    await hass.async_block_till_done()
    c = hass.data["climado"][en.entry_id]

    async def press(domain, action, entity_id, **fields):
        await hass.services.async_call(
            domain, action, {"entity_id": entity_id, **fields}, blocking=True
        )
        await hass.async_block_till_done()
        await c.async_refresh()

    await press("select", "select_option", "select.climado_test_mode", option="away")
    assert c.data["mode"] == "away"
    await press("button", "press", "button.climado_test_heading_home_pre_cool")
    assert c.data["mode"] == "pre_arrival" and c.data["target"] == 23
    await press("button", "press", "button.climado_test_resume_clear_overrides")
    assert not c.data["prearrival_active"] and c.data["mode"] == "home"
    # Keep the night window empty at the end, independent of test wall time.
    await press("time", "set_value", "time.climado_test_night_start", time="21:15:00")
    await press("time", "set_value", "time.climado_test_night_end", time="21:15:00")
    assert c.tune("night_start") == c.tune("night_end") == "21:15:00"
    assert await hass.config_entries.async_reload(en.entry_id)
    await hass.async_block_till_done()
    fresh = hass.data["climado"][en.entry_id]
    assert fresh.tune("night_start") == fresh.tune("night_end") == "21:15:00"


@pytest.mark.parametrize("problem", ["switch", "units"])
async def test_onboarding_rejects_wrong_actuator_and_units(station, problem):
    hass, calls = station
    hass.config.components.update({"frontend", "http"})
    data = {"climate_entity": "climate.test", "main_temp_sensor": "sensor.main"}
    if problem == "switch":
        hass.states.async_set("switch.desk_lamp", "off")
        data["aux_heat_switch"] = "switch.desk_lamp"
    else:
        hass.config.units = US_CUSTOMARY_SYSTEM
    form = await hass.config_entries.flow.async_init("climado", context={"source": "user"})
    assert form["type"] == "menu"
    form = await hass.config_entries.flow.async_configure(form["flow_id"], {"next_step_id": "comfort"})
    result = await hass.config_entries.flow.async_configure(form["flow_id"], data)
    assert result["type"] == "form" and result["errors"]
    assert not hass.config_entries.async_entries("climado") and not calls


@pytest.mark.parametrize("value", [True, False, 7.25, 7.75, "7.5", float("inf"), float("nan")])
def test_strict_rate_hours(value):
    with pytest.raises(ValueError):
        module.normalize_schedule([[0, value, "mid_peak"], [value, 24, "off_peak"]])


async def test_real_registry_service_targets_linked_ecobee_and_confirms_both_reports(station):
    hass, calls = station
    await bind_thermostat(hass)
    attrs = dict(hass.states.get("climate.test").attributes)
    hass.states.async_set("climate.test", "off", attrs)
    entry = make_entry()
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()
    c = hass.data["climado"][entry.entry_id]
    assert entry.data["thermostat_registry_id"] == er.async_get(hass).async_get("climate.test").id
    assert c._aux_entity == "switch.original"

    async def turn_on(call):
        calls.append((call.domain, call.service, dict(call.data)))

    hass.services.async_register("switch", "turn_on", turn_on)
    await hass.services.async_call(
        "climado",
        "set_system_mode",
        {"entry_id": entry.entry_id, "hvac_mode": "heat", "heat_source": "gas"},
        blocking=True,
    )
    assert calls == [("switch", "turn_on", {"entity_id": "switch.original"})]
    hass.states.async_set("climate.test", "heat", attrs)
    await c.async_refresh()
    assert c.system.pending
    hass.states.async_set("switch.original", "on")
    await c.async_refresh()
    assert not c.system.pending and not c.system.error
    assert c.data["system_control"]["request"]["status"] == "confirmed"
    assert c.data["selected_source"] == "gas"
    assert len(calls) == 1


async def test_real_registry_blocks_reused_thermostat_after_initial_registration(station):
    hass, calls = station
    await bind_thermostat(hass)
    entry = make_entry()
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()
    c = hass.data["climado"][entry.entry_id]
    registry = er.async_get(hass)
    original = registry.async_get("climate.test")
    assert original.id == entry.data["thermostat_registry_id"]
    attrs = dict(hass.states.get("climate.test").attributes)
    registry.async_update_entity("climate.test", new_entity_id="climate.renamed")
    await hass.async_block_till_done()
    hass.states.async_remove("climate.test")
    other = registry.async_get_or_create("climate", "ecobee", "other", suggested_object_id="test")
    assert other.entity_id == "climate.test"
    hass.states.async_set("climate.test", "cool", {**attrs, "temperature": 18})
    await c.async_refresh()
    assert c.data["reason"] == "thermostat_changed"
    with pytest.raises(ServiceValidationError):
        await c.async_set_system_mode("off")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state == config_entries.ConfigEntryState.SETUP_ERROR
    assert not calls and entry.entry_id not in hass.data["climado"]


async def test_single_zone_legacy_services_and_optimistic_rate_conflict(station):
    hass, _calls = station
    entry = make_entry()
    hass.states.async_set("person.test", "not_home")
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()
    c = hass.data["climado"][entry.entry_id]

    async def call(action, **args):
        await hass.services.async_call("climado", action, args, blocking=True)
        await hass.async_block_till_done()

    await call("start_pre_arrival", force=True, target=22)
    assert c._prearrival_active()
    await call("clear_pre_arrival")
    assert not c._prearrival_active()
    confirmed = module.plan_to_dict(c._plan())
    plan = {"weekday": [[0, 24, "off_peak"]], "weekend": [[0, 24, "mid_peak"]]}
    await call("set_rate_plan", plan=plan, expected_plan=confirmed)
    assert entry.options["rate_plan"] == plan
    with pytest.raises(ServiceValidationError, match="Schedule changed"):
        await call("set_rate_plan", plan=confirmed, expected_plan=confirmed)
    assert entry.options["rate_plan"] == plan
    for bad in ({}, {"weekday": None}, {"weekday": [[0, 2.5, "off_peak"]]}):
        with pytest.raises(ServiceValidationError):
            await call("set_rate_plan", plan=bad)
    await c.async_set_electricity_plan("TOU")
    with pytest.raises(ServiceValidationError, match="ULO"):
        await call("set_rate_plan", plan=confirmed)
    assert entry.options["rate_plan"] == plan
    with pytest.raises(ServiceValidationError):
        await call("clear_pre_arrival", entry_id="unloaded")


async def test_unload_detaches_services_and_timers_after_final_storage_fault(
    station, monkeypatch, caplog
):
    hass, calls = station
    entry = make_entry()
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()
    c = hass.data["climado"][entry.entry_id]
    monkeypatch.setattr(c.system, "async_save", AsyncMock(side_effect=OSError("storage fault")))
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert "could not save final state" in caplog.text
    assert not hass.services.has_service("climado", "set_system_mode")
    assert not c._unsub and not c._boundary_unsub and c.closed
    assert not calls


def card_fixture(hass, en):
    """Export the actual HA roles, states and device bindings for offline browser checks."""
    registry = er.async_get(hass)
    entities, states, roles = {}, {}, {}
    for state in hass.states.async_all():
        item = registry.async_get(state.entity_id)
        if not item or item.config_entry_id != en.entry_id:
            continue
        role = state.attributes["climado_key"]
        assert role not in roles
        entity = state.entity_id
        roles[role] = entity
        states[entity] = {"state": state.state, "attributes": dict(state.attributes)}
        entities[entity] = {
            "device_id": item.device_id,
            "config_entry_id": item.config_entry_id,
            "platform": item.platform,
        }
    assert len({d["device_id"] for d in entities.values()}) == 1
    return {"states": states, "entities": entities, "roles": roles}


async def test_card_fixture_from_real_ha(station, tmp_path):
    """Export synthetic HA states to pytest's temp dir for the optional browser run."""
    hass, calls = station
    await bind_thermostat(hass)
    en = make_entry(name="Control Room", heating_enabled=True)
    attrs = dict(hass.states.get("climate.test").attributes)
    hass.states.async_set("climate.test", "heat", {**attrs, "temperature": 20})
    await hass.config_entries.async_add(en)
    await hass.async_block_till_done()
    fixture = card_fixture(hass, en)
    states, roles = fixture["states"], fixture["roles"]
    assert len(states) == 44
    assert states[roles["effective_mode"]]["attributes"]["applied_setpoint"] == 20
    assert not calls
    (tmp_path / "ha-card-fixture.json").write_text(json.dumps(fixture, default=str, allow_nan=False))


async def test_card_fixture_from_real_ha_electric(station, tmp_path, clock, monkeypatch):
    """Run complete frames through the coordinator and all HA entity serializers."""
    hass, calls = station
    data = await electric_setup(hass, clock, monkeypatch)
    en = (await electric_flow(hass, data))["result"]
    c = hass.data["climado"][en.entry_id]
    attrs = dict(hass.states.get(c.climate).attributes)
    frames = {}

    async def capture(name, expected):
        await c.async_refresh()
        await hass.async_block_till_done()
        frame = card_fixture(hass, en)
        assert len(frame["states"]) == 9
        mode = frame["states"][frame["roles"]["effective_mode"]]
        assert mode["state"] == expected
        frames[name] = {**frame, "at": clock.utcnow().isoformat()}

    def report(time, target, **changes):
        clock.set(time)
        hass.states.async_set(c.climate, "heat", {
            **attrs, "temperature": target, "preset_mode": "temp", **changes,
        }, timestamp=clock.utcnow().timestamp(), force_update=True)

    await capture("preview", "monitoring")
    assert not calls
    await c.async_set_enabled(True)
    await capture("waiting", "waiting")
    report("2026-12-23 16:06", 7)
    await capture("peak", "scheduled")
    report("2026-12-23 18:24", 7, current_temperature=6.7, hvac_action="heating")
    await capture("heating", "scheduled")
    clock.set("2026-12-23 18:34")
    await capture("stale", "stale")
    for name, time, target in [("evening", "21:00", 8), ("night", "23:00", 9)]:
        report("2026-12-23 " + time, c.data["target"])
        await c.async_refresh()
        report("2026-12-23 " + time, target)
        await capture(name, "scheduled")
    hass.states.async_set(c.workday, "off")
    report("2026-12-25 17:23", 9)
    await c.async_refresh()
    report("2026-12-25 17:24", 8)
    await capture("holiday", "scheduled")
    report("2026-12-25 17:25", 12)
    await capture("manual", "manual_hold")
    assert [args[2]["temperature"] for args in calls] == [7, 8, 9, 8]
    (tmp_path / "electric-card-fixture.json").write_text(json.dumps(frames, default=str, allow_nan=False))


async def test_real_ha_switches_control_only_their_intended_roles(station):
    hass, calls = station
    await bind_thermostat(hass)
    en = make_entry(name="Control Room")
    attrs = dict(hass.states.get("climate.test").attributes)

    async def echo(call):
        calls.append((call.domain, call.service, dict(call.data)))
        old = hass.states.get("climate.test")
        if call.service == "set_hvac_mode":
            hass.states.async_set("climate.test", call.data["hvac_mode"], dict(old.attributes))
        elif call.service == "set_temperature":
            hass.states.async_set(
                "climate.test", old.state, {**attrs, "temperature": call.data["temperature"]}
            )

    for service in ("set_hvac_mode", "set_temperature"):
        hass.services.async_register("climate", service, echo)
    await hass.config_entries.async_add(en)
    await hass.async_block_till_done()
    c = hass.data["climado"][en.entry_id]

    async def toggle(key, enabled):
        entity = "switch.climado_control_room_" + key
        await hass.services.async_call(
            "switch", "turn_on" if enabled else "turn_off", {"entity_id": entity}, blocking=True
        )
        await hass.async_block_till_done()
        await c.async_refresh()
        assert hass.states.get(entity).state == ("on" if enabled else "off")

    await toggle("climado_control", False)
    assert not c.enabled and not c.windows.active and not calls
    await toggle("climado_control", True)
    assert c.enabled and not c.windows.active and not calls
    await toggle("climado_sleep_heating_target", True)
    assert c.tune("heat_sleep_enabled") is True and not calls
    await toggle("climado_sleep_heating_target", False)
    assert not c.tune("heat_sleep_enabled") and not calls
    await toggle("windows_open", True)
    assert c.enabled and c.windows.active and c._hvac_mode() == "off"
    await toggle("windows_open", False)
    assert c.enabled and not c.windows.busy and c._hvac_mode() == "cool"
    assert [a[2]["hvac_mode"] for a in calls] == ["off", "cool"]
    await toggle("vacation", True)
    assert c.vacation and c.data["mode"] == "vacation"
    await toggle("vacation", False)
    assert not c.vacation and c.data["mode"] == "home"
    assert [a[1] for a in calls] == [
        "set_hvac_mode",
        "set_hvac_mode",
        "set_temperature",
        "set_temperature",
    ]
    assert all(a[2]["entity_id"] == "climate.test" for a in calls)


async def test_failed_second_entry_setup_does_not_publish_as_service_target(station, monkeypatch):
    hass, calls = station
    first = make_entry()
    await hass.config_entries.async_add(first)
    await hass.async_block_till_done()
    second = make_entry("climate.second", "New")
    hass.states.async_set(
        "climate.second", "cool", dict(hass.states.get("climate.test").attributes)
    )
    started, release = asyncio.Event(), asyncio.Event()
    original = module.ClimadoCoordinator._evaluate

    async def interrupt(c):
        if c.entry == second:
            started.set()
            await release.wait()
            raise RuntimeError("first refresh failed")
        return await original(c)

    monkeypatch.setattr(module.ClimadoCoordinator, "_evaluate", interrupt)
    adding = asyncio.create_task(hass.config_entries.async_add(second))
    try:
        await asyncio.wait_for(started.wait(), 3)
        with pytest.raises(ServiceValidationError):
            await asyncio.wait_for(
                hass.services.async_call(
                    "climado",
                    "set_system_mode",
                    {"entry_id": second.entry_id, "hvac_mode": "off"},
                    blocking=True,
                ),
                2,
            )
    finally:
        release.set()
        await adding
        await hass.async_block_till_done()
    assert not calls and second.entry_id not in hass.data["climado"]
    assert hass.services.has_service("climado", "set_system_mode")
    assert first.entry_id in hass.data["climado"]
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("climado", "clear_pre_arrival", {}, blocking=True)


async def test_heading_home_ha_service_routing_expiry_guards_and_settings(station):
    from datetime import datetime, timedelta

    hass, calls = station
    hass.states.async_set("person.test", "not_home")
    en = make_entry(prearrival_lead_minutes=180)
    await hass.config_entries.async_add(en)
    await hass.async_block_till_done()
    c = hass.data["climado"][en.entry_id]
    roles = {s.attributes["climado_key"]: s.entity_id for s in hass.states.async_all()
             if s.attributes.get("climado_key")}
    assert hass.services.has_service("climado", "extend_pre_arrival")
    assert hass.states.get(roles["rate_tier"]).attributes["next_rate_change"]["at"]

    async def action(domain, service, **data):
        await hass.services.async_call(domain, service, data, blocking=True)
        await hass.async_block_till_done()
        await c.async_refresh()

    def trip():
        return hass.states.get(roles["effective_mode"]).attributes

    await action("select", "select_option", entity_id=roles["mode"], option="away")
    await action("button", "press", entity_id=roles["prearrival"])
    start, first = trip()["prearrival_started_at"], trip()["prearrival_until"]
    assert datetime.fromisoformat(first) - datetime.fromisoformat(start) == timedelta(hours=3)
    await action("number", "set_value", entity_id=roles["prearrival_lead_minutes"], value=60)
    await action("number", "set_value", entity_id=roles["prearrival_target"], value=24)
    with pytest.raises(ServiceValidationError):
        await action("climado", "extend_pre_arrival", entry_id="stale", expected_until=first)
    calls.clear()
    await action("climado", "extend_pre_arrival", entry_id=en.entry_id, expected_until=first)
    second = trip()["prearrival_until"]
    assert datetime.fromisoformat(second) - datetime.fromisoformat(first) == timedelta(minutes=30)
    assert trip()["prearrival_started_at"] == start and trip()["prearrival_target"] == 23
    assert not calls
    for service in ("extend_pre_arrival", "clear_pre_arrival"):
        with pytest.raises(ServiceValidationError, match="changed or ended"):
            await action("climado", service, entry_id=en.entry_id, expected_until=first)
    assert trip()["prearrival_active"]
    assert not calls
    await action("climado", "clear_pre_arrival", entry_id=en.entry_id, expected_until=second)
    assert trip()["prearrival_result"]["reason"] == "cancelled"
    assert not trip()["prearrival_active"]
    await action("select", "select_option", entity_id=roles["mode"], option="vacation")
    await action("button", "press", entity_id=roles["prearrival"])
    assert trip()["prearrival_target"] == 24
    assert datetime.fromisoformat(trip()["prearrival_until"]) - datetime.fromisoformat(
        trip()["prearrival_started_at"]
    ) == timedelta(hours=1)
    with pytest.raises(ServiceValidationError):
        await action("climado", "clear_pre_arrival", entry_id=en.entry_id, expected_until=second)
    assert trip()["prearrival_active"]
    await hass.config_entries.async_unload(en.entry_id)
    assert not hass.services.has_service("climado", "extend_pre_arrival")
