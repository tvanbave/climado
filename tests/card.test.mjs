import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

// Exercise rendering decisions without requiring a browser.
const source = readFileSync(new URL("../custom_components/climado/frontend/climado-card.js", import.meta.url), "utf8")
  .replace(/import\s*\{[^}]+\}\s*from\s*"[^"]+";/, "");
const classes = new Map();
const flatten = (value) => Array.isArray(value) ? value.map(flatten).join("") : typeof value === "function" ? "" : String(value ?? "");
const template = (strings, ...values) => strings.reduce((text, part, i) => text + part + flatten(values[i]), "");
const context = vm.createContext({
  LitElement: class { requestUpdate() {} }, html: template, css: template,
  customElements: { define: (name, cls) => classes.set(name, cls) },
  window: {}, console: { info() {} },
});
vm.runInContext(source, context);

function card(attributes) {
  const card = new (classes.get("climado-card"))();
  card.setConfig({ entity: "select.climado_mode" });
  const states = {
    "select.climado_mode": { state: "sleep", attributes: {} },
    "sensor.climado_effective_mode": { state: "sleep", attributes },
    "sensor.climado_control_reason": { state: "manual_sleep", attributes: {} },
    "sensor.climado_resolved_target": { state: "unknown", attributes: {} },
  };
  card.hass = { states, entities: Object.fromEntries(Object.keys(states).map(id => [id, { device_id: "test" }])) };
  return card;
}

function electricCard() {
  const item = card({});
  const calls = [];
  const states = item.hass.states;
  const ids = {};
  const add = (domain, key, value, attributes) => {
    const id = ids[key] = domain + ".renamed_" + key;
    states[id] = {state:value, attributes:{climado_key:key, ...attributes}};
    item.hass.entities[id] = {platform:"climado", config_entry_id:"garage-entry", device_id:"garage"};
  };
  add("sensor", "effective_mode", "monitoring", {
    zone_type:"electric_heat", enabled:false, room_temperature:10.9, thermostat_target:9,
    hvac_action:"idle", hvac_mode:"heat", planned_target:7, reported_at:new Date().toISOString(),
  });
  add("sensor", "rate_tier", "On-peak", {
    profile:"weekday", tier_id:"on_peak", electricity_price:{status:"ready", per_kwh:0.377},
    plan:{weekday:[[0, 7, "ultra_low"], [7, 16, "mid_peak"], [16, 21, "on_peak"],
      [21, 23, "mid_peak"], [23, 24, "ultra_low"]]},
    next_rate_change:{target:8, at:new Date(Date.now()+3600000).toISOString()},
  });
  add("switch", "enabled", "off");
  add("number", "electric_day", "8.0", {min:7, max:9, step:0.5});
  add("number", "electric_peak", "7.0", {min:7, max:8, step:0.5});
  add("number", "electric_overnight", "9.0", {min:8, max:28, step:0.5});
  item.hass.devices = {garage:{name:"Climado Garage"}};
  item.hass.config = {time_zone:"America/Toronto"};
  item.hass.callService = async (...args) => calls.push(args);
  item.setConfig({entity:ids.effective_mode, rate_editor:true, climate:"climate.house"});
  return {item, calls, ids, states, eff:states[ids.effective_mode], e:item._entities()};
}

test("garage preview separates observed and scheduled targets and hides house controls", () => {
  const {item, e} = electricCard();
  const out = item.render();
  assert.match(out, /Garage/);
  assert.match(out, /Plan preview <b>7°/);
  assert.match(out, /class="target">9°/);
  assert.match(out, /37\.7¢\/kWh/);
  assert.doesNotMatch(out, /Heading Home|Climado control|Fuel|vacation|rate-settings|gear-toggle/i);
  assert.equal(e.mode, undefined);
});

test("garage is selectable even if it is the only zone and its sensor was renamed", () => {
  const {item, ids, states} = electricCard();
  const Editor = classes.get("climado-card-editor");
  const editor = new Editor();
  editor.hass = item.hass;
  editor.setConfig({entity:ids.effective_mode});
  assert.equal(editor._schema().length, 1);
  assert(editor._schema()[0].selector.entity.include_entities.includes(ids.effective_mode));
  editor.setConfig({entity:"select.climado_mode"});
  assert.equal(editor._schema().length, 3);
  delete states["select.climado_mode"];
  assert.equal(item.constructor.getStubConfig(item.hass).entity, ids.effective_mode);
});

test("garage controls send explicit, idempotent requests and wait for HA state", async () => {
  const {item, calls, e, ids, states, eff} = electricCard();
  const input = {value:"7.5"};
  await item._electricChange(e, "electric_peak", 7, input);
  assert.equal(input.value, "7");
  await item._electricChange(e, "enable", "off");
  states[ids.enabled].state = "on";
  eff.attributes.enabled = true;
  await item._electricChange(e, "enable", "off"); // obsolete click
  await item._electricChange(e, "enable", "on");
  assert.equal(JSON.stringify(calls), JSON.stringify([
    ["number", "set_value", {entity_id:ids.electric_peak, value:7.5}],
    ["switch", "turn_on", {entity_id:ids.enabled}],
    ["switch", "turn_off", {entity_id:ids.enabled}],
  ]));
});

for (const [name, change] of [
  ["stale feedback", ({eff}) => { eff.attributes.reported_at = new Date(Date.now()-600001).toISOString(); }],
  ["missing feedback", ({eff}) => { eff.attributes.reported_at = null; }],
  ["failed coordinator", ({eff}) => { eff.state = "unavailable"; }],
  ["missing sensor", ({ids, states}) => { delete states[ids.effective_mode]; }],
  ["command pending", ({eff}) => { eff.attributes.command_pending = true; }],
  ["device reassignment", ({item}) => { for (const r of Object.values(item.hass.entities)) r.device_id = "new"; }],
  ["zone reassignment", ({item}) => { for (const r of Object.values(item.hass.entities)) r.config_entry_id = "new"; }],
  ["non-Climado entity", ({item, ids}) => { item.hass.entities[ids.effective_mode].platform = "other"; }],
]) {
  test("garage ignores outdated changes after " + name, async () => {
    const fixture = electricCard();
    const {item, calls, e} = fixture;
    change(fixture);
    await item._electricChange(e, "enable", "off");
    await item._electricChange(e, "electric_peak", 7, {value:"7.5"});
    assert.deepEqual(calls, []);
  });
}

test("garage remains disarmable on stale data and never reports cached activity", async () => {
  const {item, ids, e, calls, states, eff} = electricCard();
  Object.assign(eff.attributes, {hvac_action:"heating", reported_at:new Date(Date.now()-620000).toISOString()});
  states[ids.enabled].state = "on";
  assert.match(item.render(), /stale/);
  assert.doesNotMatch(item.render(), /10\.9°|reports heating during peak|Following targets/);
  await item._electricChange(e, "enable", "on");
  assert.equal(calls.length, 1);
  assert.equal(calls[0][1], "turn_off");
});

test("garage rejects bad steps, out-of-order values, changed inputs and concurrent clicks", async () => {
  const {item, ids, e, calls, states} = electricCard();
  for (const value of ["", "null", "NaN", "6.5", "8.5", "7.25", "7"]) {
    await item._electricChange(e, "electric_peak", 7, {value});
  }
  await item._electricChange(e, "electric_peak", 8, {value:"7.5"});
  states[ids.electric_peak].attributes.step = 0;
  await item._electricChange(e, "electric_peak", 7, {value:"7.5"});
  assert.equal(calls.length, 0);
  await Promise.all([item._electricChange(e, "enable", "off"), item._electricChange(e, "enable", "off")]);
  assert.equal(calls.length, 1);
});

test("garage hides missing prices, day profiles and overdue transitions", async () => {
  const {item, calls, ids, e, states, eff} = electricCard();
  const rate = states[ids.rate_tier];
  rate.state = "unknown";
  rate.attributes.profile = null;
  eff.attributes.planned_target = null;
  assert.doesNotMatch(item.render(), /37\.7¢|class="electric-track"|Weekday/);
  assert.match(item.render(), /Workday sensor unavailable/);
  rate.attributes.next_rate_change.at = new Date(Date.now()-3600000).toISOString();
  assert.match(item.render(), /Waiting for the current schedule/);
  await item._electricChange(e, "enable", "off");
  assert.equal(calls.length, 0);
});

test("electricity plan discovery survives rename without replacing the comfort selector", async () => {
  const item = card({electricity_plan:"ULO"});
  item.hass.states['select.utility_choice'] = {state:'ULO',attributes:{climado_key:'electricity_plan'}};
  item.hass.entities['select.utility_choice'] = {device_id:'test'};
  item.hass.states['sensor.climado_rate_tier'] = {state:'Mid-peak',attributes:{electricity_plan:'ULO',tier_id:'mid_peak',
    electricity_price:{status:'ready',per_kwh:.157,basis:'energy_only'}}};
  item.hass.entities['sensor.climado_rate_tier'] = {device_id:'test'};
  const e=item._entities();
  assert.equal(e.mode,'select.climado_mode');
  assert.equal(e.electricity_plan,'select.utility_choice');
  assert.match(item.render(),/15.7¢\/kWh/);
  assert.match(item.render(),/Energy only · CAD/);
  let call;
  item.hass.callService=async(...args)=>{call=args;};
  await item._setElectricityPlan(e,'TOU');
  assert.equal(JSON.stringify(call),JSON.stringify(['select','select_option',{entity_id:'select.utility_choice',option:'TOU'}]));
  assert.equal(item.hass.states['select.utility_choice'].state,'ULO');
  item.hass.states['sensor.climado_rate_tier'].attributes.electricity_price={status:'unavailable',per_kwh:null};
  assert.doesNotMatch(item.render(),/15.7¢\/kWh|0.0¢\/kWh/);
});

test("plan control is blocked during handoff and reports failed changes", async () => {
  const item=card({auto_fuel:{phase:'stopping'}});
  item.hass.states['select.climado_electricity_plan']={state:'ULO',attributes:{climado_key:'electricity_plan'}};
  item.hass.entities['select.climado_electricity_plan']={device_id:'test'};
  let called=false;
  item.hass.callService=async()=>{called=true;throw new Error('Could not save plan');};
  await item._setElectricityPlan(item._entities(),'TOU');
  assert.equal(called,false);
  item.hass.states['sensor.climado_effective_mode'].attributes.auto_fuel.phase=null;
  await item._setElectricityPlan(item._entities(),'TOU');
  assert.match(item.render(),/Could not save plan/);
  assert.equal(item._rateBusy,false);
});

test("pending Sleep shows an unconfirmed target and waiting status", () => {
  const view = card({ command_pending: true, regulating: "bedroom", hvac_action: "idle" }).render();
  assert.match(view, /Waiting for thermostat confirmation/);
  assert.match(view, /class="target">—</);
  assert.doesNotMatch(view, /command failed/);
});

test("failed command surfaces the exact error", () => {
  const view = card({ command_pending: true, command_error: "offline" }).render();
  assert.match(view, /offline/);
  assert.doesNotMatch(view, /Waiting for thermostat confirmation/);
});

test("morning gas wait shows the retained target rather than the saved increase", () => {
  const item = card({hvac_mode:"heat"});
  item.hass.states["sensor.climado_effective_mode"].state = "home";
  item.hass.states["sensor.climado_control_reason"].state = "home/waiting-for-gas";
  item.hass.states["sensor.climado_resolved_target"].state = "21";
  item.hass.states["number.saved_home"] = {state:"21.5",attributes:{climado_key:"heat_home"}};
  item.hass.entities["number.saved_home"] = {device_id:"test"};
  const view = item.render();
  assert.match(view, /Waiting for gas before raising the Home target/);
  assert.match(view, /class="target">21°/);
  assert.doesNotMatch(view, /Home \(°C\) · Active/);
});

test("external thermostat preset shows its target without claiming a manual change", () => {
  const item = card({manual_hold_active:true,manual_hold_value:["preset","home"],
    manual_hold_until:"2026-10-22T11:00:00Z"});
  item.hass.states["sensor.climado_effective_mode"].state = "thermostat_preset";
  item.hass.states["sensor.climado_control_reason"].state = "thermostat_preset";
  item.hass.states["sensor.climado_resolved_target"].state = "21";
  const view = item.render();
  assert.match(view, /Thermostat Home/);
  assert.match(view, /Thermostat target/);
  assert.match(view, /Following thermostat preset/);
  assert.match(view, /class="target">21°/);
  assert.doesNotMatch(view, /Manual hold|Respecting your manual change/);
});

test("Heading home is selectable only from Away or Vacation", async () => {
  const item = card({prearrival_active:false});
  for (const [id, state] of [["button.climado_heading_home", "unknown"], ["switch.climado_climado_control", "on"]]) {
    item.hass.states[id] = {state,attributes:{}};
    item.hass.entities[id] = {device_id:"test"};
  }
  let calls = 0;
  item.hass.callService = async()=>{calls++;};
  for (const mode of ["home", "sleep", "manual_hold", "thermostat_preset", "pre_arrival", "inactive", "disabled", "unavailable"]) {
    item.hass.states["sensor.climado_effective_mode"].state = mode;
    assert.equal(item._canHeadHome(item._entities()),false,mode);
    await item._headingHome(item._entities());
  }
  assert.equal(calls,0);
  for (const mode of ["away", "vacation"]) {
    item.hass.states["sensor.climado_effective_mode"].state = mode;
    assert.equal(item._canHeadHome(item._entities()),true);
    await item._headingHome(item._entities());
    assert.equal(item._canHeadHome(item._entities()),false,"Wait for HA before accepting another press");
    await item._headingHome(item._entities());
    item.hass.states["sensor.climado_effective_mode"].attributes.prearrival_active = true;
    item.render();
    item.hass.states["sensor.climado_effective_mode"].attributes.prearrival_active = false;
  }
  assert.equal(calls,2);
  assert.match(item.render(), /class="action start-trip"[^>]*aria-label="Heading home"/);
  item.hass.states["sensor.climado_effective_mode"].attributes.prearrival_active = true;
  assert.equal(item._canHeadHome(item._entities()),false);
  assert.match(item.render(), /Heading home is active/);
});

test("recovery is an explicit guarded service and errors remain visible until confirmed", async () => {
  const item = systemCard({hvac_mode:"heat",error:"Old timeout"});
  const attrs = item.hass.states['sensor.climado_effective_mode'].attributes;
  attrs.auto_fuel={enabled:false,error:'Old failure',recovery_ready:true};
  item.hass.services.climado.recover_fuel_automation={};
  assert.match(item.render(),/Acknowledge and restore Automatic/);
  await item._recoverFuelAutomation(item._entities());
  assert.equal(JSON.stringify(item.calls),JSON.stringify([['climado','recover_fuel_automation',{entry_id:'test'}]]));
  assert.equal(attrs.auto_fuel.enabled,false);
  assert.equal(attrs.system_control.error,'Old timeout');
  attrs.auto_fuel.recovery_ready=false;
  await item._recoverFuelAutomation(item._entities());
  assert.equal(item.calls.length,1);
  attrs.auto_fuel.recovery_ready=true;
  item.hass.callService=async()=>{throw new Error('Fresh fuel report required');};
  await item._recoverFuelAutomation(item._entities());
  assert.match(item.render(),/Fresh fuel report required/);
  assert.equal(item._systemBusy,false);
});

test("confirmed thermostat state replaces the waiting indicator", () => {
  const item = card({ command_pending: false, regulating: "bedroom", hvac_action: "cooling" });
  item.hass.states["sensor.climado_resolved_target"].state = "23.1";
  const view = item.render();
  assert.match(view, /class="target">23.1°</);
  assert.match(view, /Cooling/);
  assert.doesNotMatch(view, /Waiting for thermostat confirmation/);
});

test("missing equipment state is not represented as idle", () => {
  const item = card({});
  assert.equal(item._hvacInfo(undefined).label, "Unknown");
  assert.equal(item._hvacInfo("idle").label, "Idle");
});

test("heating labels do not claim cooling or automatic fuel selection", () => {
  const item = card({ hvac_mode: "heat", hvac_action: "heating", fuel_control: "manual" });
  item.hass.states["sensor.climado_control_reason"].state = "night/ecobee-sleep";
  const view = item.render();
  assert.match(view, /Manual fuel/);
  assert.match(view, /Overnight bedroom comfort/);
  assert.doesNotMatch(view, />AC<|cooling the bedroom/);
});

test("unconfigured heating has an explicit inactive reason", () => {
  const item = card({ hvac_mode: "heat" });
  item.hass.states["sensor.climado_effective_mode"].state = "inactive";
  item.hass.states["sensor.climado_control_reason"].state = "heating_not_enabled";
  assert.match(item.render(), /Heating targets are not enabled/);
});

test("Windows open switch is discovered and shown with paused status", () => {
  const item = card({ windows_open: true, hvac_mode: "off" });
  item.hass.states["switch.climado_windows_open"] = { state: "on", attributes: {} };
  item.hass.entities["switch.climado_windows_open"] = { device_id: "test" };
  item.hass.states["sensor.climado_effective_mode"].state = "windows_open";
  item.hass.states["sensor.climado_control_reason"].state = "windows_open";
  assert.equal(item._entities().windows, "switch.climado_windows_open");
  assert.match(item.render(), /aria-label="Windows open"/);
  assert.match(item.render(), /Heating and cooling paused; fan unchanged/);
});

test("older installs do not show a nonfunctional window toggle", () => {
  assert.doesNotMatch(card({}).render(), /aria-label="Windows open"/);
});

test("automatic windows status is distinct from the manual pause switch", () => {
  const item = card({windows_automatic:true, windows_manual:false, auto_windows:{
    enabled:true, status:"paused", open_names:["Patio Door", "Dining Room Window"],
  }});
  item.hass.states["switch.climado_windows_open"] = {state:"off", attributes:{}};
  item.hass.entities["switch.climado_windows_open"] = {device_id:"test"};
  const view = item.render();
  assert.match(view, /aria-label="Manual windows pause"/);
  assert.match(view, /Auto windows: heating and cooling paused/);
  assert.match(view, /Patio Door, Dining Room Window/);
});

test("auto closure does not promise to clear a manual pause", () => {
  const item = card({});
  const state = {status:"waiting_to_resume",deadline:"2026-10-20T12:02:00-04:00"};
  assert.match(item._windowStatus(state,true,true), /manual pause remains/);
  assert.match(item._windowStatus(state,false,true), /resume at/);
  assert.match(item._windowStatus({status:"sensor_unavailable"},false,true), /pause retained/);
  assert.doesNotMatch(item._windowStatus({status:"sensor_unavailable"},false,false), /pause retained/);
  assert.match(item._windowStatus({status:"not_configured"},false,false), /no contacts selected/);
});

test("selected gas does not imply the furnace is running", () => {
  const item = card({ hvac_mode: "heat", hvac_action: "idle", selected_source: "gas", running_source: "idle" });
  const view = item.render();
  assert.match(view, /Gas furnace selected/);
  assert.match(view, />Idle<\/span>/);
  assert.doesNotMatch(view, />Gas furnace<\/span>/);
});

test("heat-cost recommendation shows a range and never claims automatic switching", () => {
  const item = card({ hvac_mode: "heat", selected_source: "gas", running_source: "gas" });
  item.hass.states["sensor.climado_fuel_cost_recommendation"] = { state: "heat_pump", attributes: {
    status: "ready", preferred_source: "heat_pump", heat_pump_per_kwh: .025,
    furnace_per_kwh_min: .03, furnace_per_kwh_max: .04, outdoor_c: 5, estimated_cop: 3,
    gas_usage_known: false,
  }};
  item.hass.entities["sensor.climado_fuel_cost_recommendation"] = { device_id: "test" };
  const view = item.render();
  assert.match(view, /Advisory only/);
  assert.match(view, /Heat pump estimated cheaper/);
  assert.match(view, /3.00–4.00/);
  assert.match(view, /Gas furnace selected/);
  assert.doesNotMatch(view, /Automatic fuel/);
});

test("missing advisory inputs are named without showing cached costs", () => {
  const item = card({});
  const view = item._renderFuelAdvisory({ status: "unavailable", reason: "missing_inputs", missing_inputs: ["cop_points", "electricity_prices"] });
  assert.match(view, /heat-pump performance table, electricity prices/);
  assert.doesNotMatch(view, /estimated cheaper|CAD cents/);
  assert.match(item._renderFuelAdvisory({ status: "unavailable", reason: "outdoor_stale" }), /Outdoor reading is stale/);
});

test("disabled cost advice exposes a collapsed setup checklist without estimates", () => {
  const item = card({});
  const view = item._renderFuelAdvisory({status: "disabled", setup: {
    status: "unavailable", reason: "missing_inputs", missing_inputs: ["cop_points", "electricity_prices"],
  }});
  assert.match(view, /<details class="fuel-advisory fuel-setup">/);
  assert.match(view, /Heating cost setup/);
  assert.match(view, /<li>heat-pump performance table<\/li>/);
  assert.doesNotMatch(view, /estimated cheaper|CAD cents|<details[^>]+open/);
  assert.match(item._renderFuelAdvisory({status: "disabled", setup: {status: "ready"}}), /Inputs valid; cost advice disabled/);
  assert.match(item._renderFuelAdvisory({status: "disabled", setup: {reason: "gas_tariff_expired"}}), /Gas prices outside their valid dates/);
  assert.equal(item._renderFuelAdvisory({status: "disabled"}), "");
});

test("stale rooms keep their labels and replace the old temperature with a status", () => {
  const view = card({main_temp: null, bedroom_temp: 21, room_readings: {
    main: {entity_id: "sensor.main", status: "stale"},
    bedroom: {entity_id: "sensor.bedroom", status: "ready"},
  }}).render();
  assert.match(view, /Main floor/);
  assert.match(view, /class="rval">—<\/span>/);
  assert.match(view, /Stale reading/);
  assert.match(view, /class="rval">21°<\/span>/);
  assert.equal(card({})._roomStatus({status: "not_configured"}), "");
});

function systemCard(overrides = {}) {
  const item = card({ system_control: {
    entry_id: "test", hvac_mode: "off", modes: ["off", "cool", "heat"],
    can_stop: true, can_start: true, source_available: true, ...overrides,
  }});
  item.hass.services = { climado: { set_system_mode: {} } };
  item.calls = [];
  item.hass.callService = async (...args) => item.calls.push(args);
  return item;
}

function restoringCard(overrides = {}) {
  const item = systemCard({hvac_mode:"heat",cloud_hvac_mode:"off",can_start:false,can_stop:false,heat_source:null});
  Object.assign(item.hass.states["sensor.climado_effective_mode"].attributes, {
    windows_restoring:true, windows_pending:true,
    windows_restoration:{mode:"heat",heat_source:"gas",phase:"paused"},
    thermostat_feedback:{source:"local",fresh:true,hvac_mode:"heat",hvac_action:"idle",target:21,mode_disagreement:true},
    ...overrides,
  });
  item.hass.states["sensor.climado_effective_mode"].state = "windows_open";
  item.hass.states["sensor.climado_control_reason"].state = "windows_restoring";
  return item;
}

test("Automatic identifies both selected sources independently of activity and next intent", () => {
  for (const [source, label] of [["gas", "Gas furnace"], ["heat_pump", "Heat pump"]]) {
    const item = systemCard({hvac_mode:"heat",heat_source:source});
    const attrs = item.hass.states["sensor.climado_effective_mode"].attributes;
    Object.assign(attrs, {auto_fuel:{enabled:true,target:source === "gas" ? "heat_pump" : "gas"},hvac_action:"idle"});
    const render = () => item._renderEquipment(item._entities(), attrs.system_control, attrs.auto_fuel, attrs.thermostat_feedback);
    assert.match(render(), new RegExp(`${label} selected · Automatic`));
    assert.match(render(), />Idle<\/span>/);
    attrs.thermostat_feedback = {source:"local",fresh:true,hvac_action:"heating"};
    assert.match(render(), />Heating<\/span>/);
    attrs.thermostat_feedback.hvac_action = "fan";
    assert.match(render(), />Fan only<\/span>/);
    attrs.auto_fuel.enabled = false;
    assert.match(render(), /selected · Manual/);
    assert.doesNotMatch(render(), /Automatic/);
  }
});

test("Automatic source status distinguishes handoff, pause and unconfirmed fuel", () => {
  const item = systemCard({hvac_mode:"heat",heat_source:"gas"});
  const attrs = item.hass.states["sensor.climado_effective_mode"].attributes;
  attrs.auto_fuel = {enabled:true,phase:"stopping",target:"heat_pump"};
  const render = () => item._renderEquipment(item._entities(), attrs.system_control, attrs.auto_fuel, attrs.thermostat_feedback);
  assert.match(render(), /Switching to Heat pump/);
  assert.doesNotMatch(render(), /selected ·/);
  attrs.windows_open = true;
  assert.match(render(), /Automatic paused/);
  assert.match(render(), /Windows open/);
  attrs.windows_open = false;
  attrs.auto_fuel.phase = null;
  for (const changes of [{source_available:false}, {pending:{mode:"heat"}}, {heat_source:null}]) {
    const previous = {...attrs.system_control};
    Object.assign(attrs.system_control, changes);
    assert.match(render(), /Source unconfirmed/);
    attrs.system_control = previous;
  }
  attrs.thermostat_feedback = {mode_disagreement:true};
  assert.match(render(), /Source unconfirmed/);
  attrs.system_control.hvac_mode = "off";
  assert.match(render(), /Automatic paused/);
  assert.match(render(), /System off/);
});

test("restoration shows locally reported target and saved fuel intent without confirming fuel", async () => {
  const item = restoringCard();
  const view = item.render();
  assert.match(view, /class="mode">Restoring heating/);
  assert.match(view, /class="target">21°/);
  assert.match(view, /Target reported locally; Ecobee confirmation pending/);
  assert.match(view, /Restoring Gas furnace · awaiting Ecobee confirmation/);
  assert.doesNotMatch(view, /Gas furnace selected/);
  assert.doesNotMatch(view, /class="mode">Windows open/);
  for (const source of ["Heat pump","Gas furnace","Automatic"]) {
    assert.match(view, new RegExp(`aria-label=Heating source ${source}\\s+aria-pressed=false`));
  }
  await item._setSystemMode(item._entities(), "heat");
  assert.equal(item.calls.length, 0);
});

test("local restoration target is hidden for stale, cloud, wrong-mode and invalid observations", () => {
  for (const feedback of [
    {source:"local",fresh:false,hvac_mode:"heat",target:21},
    {source:"cloud",fresh:true,hvac_mode:"heat",target:21},
    {source:"local",fresh:true,hvac_mode:"off",target:21},
    {source:"local",fresh:true,hvac_mode:"cool",target:21},
    {source:"local",fresh:true,hvac_mode:"heat",target:null},
    {source:"local",fresh:true,hvac_mode:"heat",target:Infinity},
  ]) {
    const view = restoringCard({thermostat_feedback:feedback}).render();
    assert.match(view, /class="target">—</);
    assert.doesNotMatch(view, /Target reported locally/);
  }
});

test("restoration never presents local target as a resolved Climado target", () => {
  const item = restoringCard();
  item.hass.states["sensor.climado_resolved_target"].state = "20";
  assert.match(item.render(), /class="target">20°/);
  assert.doesNotMatch(item.render(), /Target reported locally/);
  item.hass.states["sensor.climado_resolved_target"].state = "unknown";
  item.hass.states["sensor.climado_effective_mode"].attributes.windows_restoring = false;
  assert.match(item.render(), /class="target">—</);
});

test("saved fuel is not inferred from HomeKit and pending Off does not display a heating target", () => {
  const missing = restoringCard({windows_restoration:{mode:"heat",phase:"paused"}}).render();
  assert.doesNotMatch(missing, /Restoring Gas furnace|Restoring Heat pump/);
  const pausing = restoringCard({windows_restoration:{mode:"heat",heat_source:"gas",phase:"pausing"}}).render();
  assert.match(pausing, /Finishing pause/);
  assert.match(pausing, /Will restore Gas furnace/);
  assert.match(pausing, /class="target">—</);
});

test("cooling restoration uses local cooling target and no heating-source intent", () => {
  const view = restoringCard({
    windows_restoration:{mode:"cool",heat_source:null,phase:"paused"},
    thermostat_feedback:{source:"local",fresh:true,hvac_mode:"cool",target:23},
  }).render();
  assert.match(view, /Restoring cooling/);
  assert.match(view, /class="target">23°/);
  assert.doesNotMatch(view, /Restoring Gas furnace|Restoring Heat pump/);
});

test("source draft does not start equipment and Heat sends the explicit selected source", async () => {
  const item = systemCard();
  const e = item._entities();
  item._chooseHeatSource(e, "gas");
  assert.equal(item.calls.length, 0);
  assert.match(item.render(), /Next heating source/);
  await item._setSystemMode(e, "heat");
  assert.equal(JSON.stringify(item.calls), JSON.stringify([["climado", "set_system_mode", { entry_id: "test", hvac_mode: "heat", heat_source: "gas" }]]));
  assert.equal(item._systemState(e).hvac_mode, "off"); // No optimistic active mode.
});

test("cool and off commands never send an auxiliary switch toggle", async () => {
  const item = systemCard();
  await item._setSystemMode(item._entities(), "cool");
  assert.equal(item.calls[0][2].heat_source, undefined);
  const active = systemCard({ hvac_mode: "heat", can_start: false, heat_source: "gas" });
  active._chooseHeatSource(active._entities(), "heat_pump");
  await active._setSystemMode(active._entities(), "off");
  assert.equal(active.calls[0][2].hvac_mode, "off");
  assert.equal(active._heatSource, "gas");
  assert.match(active.render(), /Heating source/);
});

test("automatic, unavailable, Windows paused and unsupported modes do not dispatch", async () => {
  const item = systemCard({ can_start: false, can_stop: false });
  const e = item._entities();
  item._chooseHeatSource(e, "auto");
  for (const mode of ["heat", "cool", "off", "heat_cool"]) await item._setSystemMode(e, mode);
  assert.equal(item.calls.length, 0);
  assert.equal(item._heatSource, "heat_pump");
  assert.match(item.render(), /Automatic fuel selection is not available/);
});

test("Automatic is an explicit backend policy toggle, not a direct HVAC command", async () => {
  const item = systemCard({ hvac_mode: "heat", cloud_hvac_mode: "heat", heat_source: "gas", can_start: false });
  item.hass.services.climado.set_fuel_automation = {};
  const attrs = item.hass.states["sensor.climado_effective_mode"].attributes;
  attrs.auto_fuel = { enabled: false };
  await item._toggleFuelAutomation(item._entities());
  assert.equal(JSON.stringify(item.calls), JSON.stringify([["climado", "set_fuel_automation", {entry_id:"test", enabled:true}]]));
  assert.doesNotMatch(item.render(), /Heating source Automatic aria-pressed=true/);
  attrs.auto_fuel = { enabled: true, outdoor_c: 3, reason: "Keeping current heating source" };
  assert.match(item.render(), /Heating source Automatic aria-pressed=true/);
  assert.match(item.render(), /Keeping current heating source/);
  await item._toggleFuelAutomation(item._entities());
  assert.equal(item.calls[1][2].enabled, false);
});

test("Automatic backend failure is visible and does not claim activation", async () => {
  const item = systemCard({ hvac_mode: "heat", heat_source: "gas", can_start: false });
  item.hass.services.climado.set_fuel_automation = {};
  item.hass.callService = async () => { throw new Error("Configure outdoor temperature"); };
  await item._toggleFuelAutomation(item._entities());
  assert.equal(item._systemBusy, false);
  assert.match(item.render(), /Configure outdoor temperature/);
  assert.doesNotMatch(item.render(), /Heating source Automatic aria-pressed=true/);
});

test("pending confirmation blocks new starts but allows an explicit Off", async () => {
  const item = systemCard({ can_start: false, pending: { mode: "heat", source: "gas" } });
  assert.match(item.render(), /Waiting for thermostat confirmation/);
  await item._setSystemMode(item._entities(), "heat");
  assert.equal(item.calls.length, 0);
  await item._setSystemMode(item._entities(), "off");
  assert.equal(item.calls.length, 1);
});

test("Windows pause permits a source draft but never starts heating", async () => {
  const item = systemCard({ cloud_hvac_mode: "off", can_start: false, can_stop: false,
    blocked_reason: "Windows open pause or restoration is active" });
  const e = item._entities();
  assert.equal(item._canChooseHeatSource(item._systemState(e)), true);
  item._chooseHeatSource(e, "gas");
  assert.equal(item._heatSource, "gas");
  assert.match(item.render(), /Heating source Gas furnace aria-pressed=true/);
  await item._setSystemMode(e, "heat");
  assert.equal(item.calls.length, 0);
  // Once the backend permits a start, Heat still needs an explicit click.
  item._systemState(e).can_start = true;
  assert.equal(item.calls.length, 0);
  await item._setSystemMode(e, "heat");
  assert.equal(item.calls.length, 1);
  assert.equal(item.calls[0][2].heat_source, "gas");
});

test("source drafting stays locked for active, conflicting, pending or unavailable systems", () => {
  for (const overrides of [
    { hvac_mode: "heat" }, { hvac_mode: "cool" }, { hvac_mode: null },
    { cloud_hvac_mode: "heat" }, { cloud_hvac_mode: null },
    { pending: { mode: "heat", source: "heat_pump" } },
    { source_available: false }, { modes: ["off", "cool"] },
  ]) {
    const item = systemCard(overrides);
    assert.equal(item._canChooseHeatSource(item._systemState(item._entities())), false);
    item._chooseHeatSource(item._entities(), "gas");
    assert.equal(item._heatSource, "heat_pump");
    assert.equal(item.calls.length, 0);
  }
  const item = systemCard();
  item._systemBusy = true;
  item._chooseHeatSource(item._entities(), "gas");
  assert.equal(item._heatSource, "heat_pump");
});

test("failed mode requests show the error and release the local busy guard", async () => {
  const item = systemCard();
  item.hass.callService = async () => { throw new Error("Thermostat offline"); };
  await item._setSystemMode(item._entities(), "heat");
  assert.equal(item._systemBusy, false);
  assert.match(item.render(), /Thermostat offline/);
});

test("older backends do not show unsupported system controls", () => {
  assert.doesNotMatch(card({}).render(), /aria-label="System controls"/);
  const item = systemCard();
  item.hass.services = {};
  assert.doesNotMatch(item.render(), /aria-label="System controls"/);
});

test("System off is distinct from disabled Climado control and scheduled Sleep", () => {
  const item = card({ hvac_mode: "off" });
  item.hass.states["sensor.climado_effective_mode"].state = "inactive";
  item.hass.states["sensor.climado_control_reason"].state = "thermostat_off";
  assert.match(item.render(), /class="mode">System off/);
  assert.equal(item._humanMode("disabled"), "Control disabled");
});

test("heating alerts are visible without enabling or changing equipment", () => {
  const item = card({ heating_alerts: { issues: [{ code: "windows_cold", message: "Heating remains paused" }] } });
  assert.match(item.render(), /class="heating-alert" role="alert"/);
  assert.match(item.render(), /Heating remains paused/);
});

test("heating targets use entity metadata even after an entity is renamed", async () => {
  const item = card({});
  item.hass.states["number.renamed_target"] = { state: "20", attributes: { climado_key: "heat_home", min: 10, max: 28, step: .5 } };
  item.hass.entities["number.renamed_target"] = { device_id: "test" };
  assert.equal(item._entities().heat_home, "number.renamed_target");
  assert.match(item.render(), /Heating Home target/);
  let call;
  item.hass.callService = async (...args) => { call = args; };
  await item._setHeatingTarget("number.renamed_target", { value: "20.5" });
  assert.equal(JSON.stringify(call), JSON.stringify(["number", "set_value", { entity_id: "number.renamed_target", value: 20.5 }]));
  call = undefined;
  const input = { value: "35" };
  await item._setHeatingTarget("number.renamed_target", input);
  assert.equal(call, undefined);
  assert.equal(input.value, "20");
});

test("Sleep target is explicit, rename-safe and distinguishes saved Home from active Sleep", async () => {
  const item = card({ hvac_mode: "heat", regulating: "thermostat", thermostat_target:21 });
  for (const [id, state, key] of [["number.night", "21.5", "heat_sleep"], ["number.day", "22", "heat_home"], ["switch.night_override", "off", "heat_sleep_enabled"]]) {
    item.hass.states[id] = {state, attributes:{climado_key:key}};
    item.hass.entities[id] = {device_id:"test"};
  }
  item.hass.states["sensor.climado_resolved_target"].state = "21";
  assert.equal(item._entities().heat_sleep, "number.night");
  assert.equal(item._entities().heat_sleep_enabled, "switch.night_override");
  assert.match(item.render(), /Active: Sleep · 21° · Ecobee/);
  assert.match(item.render(), /Sleep \(°C\) · Saved only/);
  assert.doesNotMatch(item.render(), /Home \(°C\) · Active/);
  const calls = [];
  item.hass.callService = async (...args) => calls.push(args);
  await item._setHeatingTarget("number.night", {value:"21.5"});
  await item._setSleepTargetEnabled("switch.night_override");
  assert.equal(JSON.stringify(calls), JSON.stringify([
    ["number","set_value",{entity_id:"number.night",value:21.5}],
    ["switch","turn_on",{entity_id:"switch.night_override"}],
  ]));
  assert.equal(item.hass.states["switch.night_override"].state, "off");
  item.hass.states["switch.night_override"].state = "on";
  item.hass.states["sensor.climado_control_reason"].state = "sleep/climado-target";
  item.hass.states["sensor.climado_resolved_target"].state = "21.5";
  item.hass.states["sensor.climado_effective_mode"].attributes.thermostat_target=21.5;
  assert.match(item.render(), /Sleep \(°C\) · Active/);
  assert.match(item.render(), /class="tlabel">Sleep target/);
  assert.doesNotMatch(item.render(), /Bedroom target|Saved only/);
  item.hass.callService = async () => {throw new Error("offline");};
  await item._setSleepTargetEnabled("switch.night_override");
  assert.equal(item._systemError, "offline");
  assert.equal(item._targetBusy, false);
  assert.equal(item.hass.states["switch.night_override"].state, "on");
});

test("local heat confirmation keeps fuel confirmation distinct and shows elapsed time", () => {
  const item = systemCard({ can_start: false, request: {
    mode: "heat", source: "gas", status: "pending", mode_confirmed_locally: true,
    requested_at: new Date(Date.now() - 65000).toISOString(),
  }});
  assert.match(item.render(), /Heat mode confirmed locally; waiting for fuel confirmation \(1m \d+s\)/);
  item._systemState(item._entities()).request = {
    mode: "heat", source: "gas", status: "confirmed", confirmation_source: "local + Ecobee fuel",
  };
  assert.match(item.render(), /Gas furnace heating mode confirmed \(local \+ Ecobee fuel\)/);
  assert.doesNotMatch(item.render(), /Gas furnace running/);
});

test("sending is immediate and does not optimistically change reported mode", async () => {
  const item = systemCard();
  let done;
  item.hass.callService = () => new Promise(resolve => { done = resolve; });
  const request = item._setSystemMode(item._entities(), "heat");
  assert.match(item.render(), /Sending heat pump heating request/);
  assert.equal(item._systemState(item._entities()).hvac_mode, "off");
  done();
  await request;
  assert.equal(item._systemBusy, false);
});

test("local activity and target confirmation do not infer running fuel or native Sleep", () => {
  const item = systemCard();
  Object.assign(item.hass.states["sensor.climado_effective_mode"].attributes, {
    hvac_action: "idle", running_source: "gas", command_pending: true,
    thermostat_feedback: { source: "local", fresh: true, hvac_mode: "heat", hvac_action: "heating", target_confirmed_locally: true,
      reported_at: new Date().toISOString(), local_status: "ready" },
  });
  const view = item.render();
  assert.match(view, /Target confirmed locally; syncing Ecobee/);
  assert.match(view, /Local feedback: last report \d+s ago/);
  assert.match(view, />Heating<\/span>/);
  assert.doesNotMatch(view, /class="rval[^"]*">Gas furnace<\/span>/);
  assert.doesNotMatch(view, /class="rlbl">AC<\/span>/);
});

test("stale local feedback falls back visibly and refresh errors are not command failures", () => {
  const item = systemCard();
  Object.assign(item.hass.states["sensor.climado_effective_mode"].attributes, {
    thermostat_feedback: { source: "cloud", fresh: false, local_status: "unavailable_or_stale",
      reported_at: new Date(Date.now() - 660000).toISOString(), refresh_error: "Cloud unavailable" },
  });
  const view = item.render();
  assert.match(view, /Local feedback unavailable or stale/);
  assert.match(view, /Ecobee cloud feedback: last report 11m/);
  assert.match(view, /Status refresh delayed; no equipment command repeated/);
  assert.doesNotMatch(view, /Thermostat command failed/);
});

test("Off remains available when the cloud disagrees with local Off", async () => {
  const item = systemCard({ hvac_mode: "off", cloud_hvac_mode: "heat", can_start: false });
  await item._setSystemMode(item._entities(), "off");
  assert.equal(item.calls.length, 1);
  assert.equal(item.calls[0][2].hvac_mode, "off");
});

test("cloud Off is not shown as the selected heating source during local mode disagreement", () => {
  const item = card({ hvac_mode: "off", selected_source: "off", thermostat_feedback: {
    source: "local", fresh: true, hvac_mode: "heat", hvac_action: "heating", mode_disagreement: true,
  }});
  assert.match(item.render(), /Source unconfirmed/);
  assert.doesNotMatch(item.render(), /Off selected|System off/);
});

function setup({ zone = "test", attributes = {}, plan, scheme = "ULO" } = {}) {
  const card = new (classes.get("climado-card"))();
  const states = {};
  const calls = [];
  const prefix = "climado_" + zone + "_";
  function add(domain, key, state, attrs = {}) {
    const id = domain + "." + prefix + key;
    states[id] = { state, attributes: attrs };
    return id;
  }
  const anchor = add("select", "mode", "auto");
  add("sensor", "effective_mode", "home", {system_control:{entry_id:"test"}, ...attributes});
  add("sensor", "control_reason", "home/tier:ultra_low");
  add("sensor", "resolved_target", "26");
  const tier = add("sensor", "rate_tier", "off_peak", { plan, electricity_plan: scheme });
  add("number", "heating_home", "26", { climado_key: "heat_home" });
  const master = add("switch", "climado_control", "on");
  add("switch", "vacation", "off");
  const windows = add("switch", "windows_open", "off");
  add("switch", "climado_sleep_heating_target", "off", { climado_key: "heat_sleep_enabled" });
  card.setConfig({ entity: anchor, rate_editor: true });
  card.hass = {
    states,
    entities: Object.fromEntries(Object.keys(states).map(id => [id, { device_id: "test" }])),
    services: { climado: { set_fuel_automation: {}, set_system_mode: {}, set_rate_plan: {} } },
    callService: async (domain, name, data) => { calls.push({ domain, name, data }); },
  };
  card._notify = () => {};
  return { card, states, tier, master, windows, calls };
}

const tou = {
  weekday: [[0,7,"off_peak"],[7,11,"on_peak"],[11,17,"mid_peak"],[17,19,"on_peak"],[19,24,"off_peak"]],
  weekend: [[0,24,"off_peak"]],
};
const ulo = {
  weekday: [[0,7,"ultra_low"],[7,16,"mid_peak"],[16,21,"on_peak"],[21,23,"mid_peak"],[23,24,"ultra_low"]],
  weekend: [[0,7,"ultra_low"],[7,23,"off_peak"],[23,24,"ultra_low"]],
};

test("Switching TOU to ULO starts a new draft and changes only the requested hour", async () => {
  const { card, states, tier, calls } = setup({ plan: tou, scheme: "TOU" });
  card.render();
  assert.equal(card._draft, null);
  states[tier].attributes = { electricity_plan: "ULO", plan: ulo };
  card.render();
  assert.equal(card._backendPlan(card._entities()).weekday[0][2], "ultra_low");
  card._paint("weekday", 12);
  await card._save();
  assert.equal(calls[0].name, "set_rate_plan");
  assert.equal(calls[0].data.plan.weekday[0][2], "ultra_low");
  assert.deepEqual(JSON.parse(JSON.stringify(calls[0].data.plan.weekend)), ulo.weekend);
  assert.equal(calls[0].data.entry_id, "test");
});

test("An edit during Save stays dirty until it has been submitted", async () => {
  const { card, calls } = setup({ plan: ulo });
  card.render();
  card._paint("weekday", 12);
  const save = card._save();
  card._paint("weekend", 5);
  await save;
  assert.equal(calls[0].data.plan.weekend[0][2], "ultra_low");
  assert.equal(card._draft.weekend[5], "off_peak");
  assert.equal(card._dirty(), true);
});

test("Control Room keeps master and Windows open distinct", () => {
  const { card, master, windows, calls } = setup({ zone: "control_room" });
  const entities = card._entities();
  assert.equal(entities.enable, master);
  assert.equal(entities.windows, windows);
  card._toggle(entities.enable);
  assert.equal(calls[0].name, "toggle");
  assert.equal(calls[0].data.entity_id, master);
});

test("A failed write shows the reported setpoint without claiming the requested target", () => {
  const { card } = setup({ attributes: {
    hvac_mode: "heat", thermostat_target: 22, command_pending: true, command_error: "timeout",
  } });
  const details = card._renderHeatingTargets(card._entities());
  assert.doesNotMatch(details, /Active/);
  assert.match(details, /22°/);
});

test("Rest locks manual start even when an older backend advertises can_start", async () => {
  const system = { entry_id: "test", hvac_mode: "off", cloud_hvac_mode: "off", source_available: true,
    modes: ["off", "heat", "cool"], can_start: true, pending: null };
  const { card, calls } = setup({ attributes: {
    system_control: system, auto_fuel: { enabled: true, phase: "stopping", reason: "Waiting for five-minute equipment rest" },
  } });
  assert.equal(card._canSetSystem(system, "heat"), false);
  await card._setSystemMode(card._entities(),"heat");
  assert.equal(calls.length,0);
});

test("Stable role metadata handles translations, registry order and ambiguous duplicates", async () => {
  const {card, master, windows, states, calls} = setup({zone:"control_room"});
  const move = (old, id, key, device_id="test") => {
    states[id]={state:"off",attributes:{climado_key:key}};
    card.hass.entities[id]={device_id};
    if (old) { delete states[old]; delete card.hass.entities[old]; }
  };
  move(master,"switch.salon","enabled");
  move(windows,"switch.fenetres","windows_open");
  move(null,"sensor.wrong_domain","enabled");
  move(null,"switch.other_device","enabled","other");
  card.hass.entities=Object.fromEntries(Object.entries(card.hass.entities).reverse());
  const e=card._entities();
  assert.equal(e.enable,"switch.salon");
  assert.equal(e.windows,"switch.fenetres");
  move(null,"switch.duplicate","enabled");
  assert.equal(card._entities().enable,undefined);
  await card._toggle(e.enable,"enable");
  assert.equal(calls.length,0);
  await card._toggle(e.windows,"windows");
  assert.equal(calls[0].data.entity_id,"switch.fenetres");
});

test("Rejected switch and selector actions surface the HA error", async () => {
  const {card}=setup();
  card.hass.callService=async()=>{throw new Error("rejected by HA");};
  const e=card._entities();
  await card._toggle(e.windows,"windows");
  assert.match(card.render(),/rejected by HA/);
  await card._setMode(e,"sleep");
  assert.match(card.render(),/rejected by HA/);
});

test("Clean plans refresh and dirty plans require a reset after external edits", async () => {
  const {card,states,tier,calls}=setup();
  card.render();
  assert.equal(card._draft,null);
  states[tier].attributes.plan=ulo;
  card.render();
  assert.equal(card._draft.weekend[0],"ultra_low");
  states[tier].attributes.plan={...ulo,weekend:[[0,24,"mid_peak"]]};
  card.render();
  assert.equal(card._draft.weekend[0],"mid_peak");
  card._paint("weekday",12);
  states[tier].attributes.plan=ulo;
  assert.match(card.render(),/schedule changed/i);
  await card._save();
  assert.equal(calls.length,0);
  card._initDraft(card._entities());
  card._paint("weekend",21);
  await card._save();
  assert.equal(calls.length,1);
  assert.deepEqual(JSON.parse(JSON.stringify(calls[0].data.expected_plan)),ulo);
});

test("No edit is sent to another entry or while a handoff is active", async()=>{
  const {card,states,calls}=setup({plan:ulo});
  card.render();
  card._paint("weekday",12);
  const attrs=states[card._entities().effective_mode].attributes;
  attrs.auto_fuel={phase:"stopping"};
  await card._save();
  assert.equal(calls.length,0);
  attrs.auto_fuel=null;
  attrs.system_control.entry_id="other";
  await card._save();
  assert.equal(calls.length,0);
});

test("A clamped profile is distinguished from the current setpoint",()=>{
  const {card,states}=setup({attributes:{hvac_mode:"heat",thermostat_target:22,desired_target:26,target_limited:true,applied_setpoint:22}});
  const e=card._entities();
  states[e.target].state="22";
  const view=card._renderHeatingTargets(e);
  assert.doesNotMatch(view,/Home \(°C\) · Active/);
  assert.match(view,/22°/);
  assert.match(view,/26°/);
});

test("Heating inputs and the Sleep switch reject stale bindings and off-step values",async()=>{
  const {card,states,calls}=setup();
  const e=card._entities();
  const input={value:"21.25"};
  await card._setHeatingTarget(e.heat_home,input,"heat_home");
  assert.equal(input.value,"26");
  states[e.heat_home].attributes.climado_key="heat_away";
  states[e.heat_sleep_enabled].attributes.climado_key="windows_open";
  await card._setHeatingTarget(e.heat_home,{value:"21.5"},"heat_home");
  await card._setSleepTargetEnabled(e.heat_sleep_enabled);
  assert.equal(calls.length,0);
});

test("A changed registry entry or a different Climado entry invalidates a rendered system button",async()=>{
  const item=systemCard({});
  const e=item._entities();
  const control=item.hass.states[e.effective_mode].attributes.system_control;
  control.entry_id="another";
  await item._setSystemMode(e,"cool");
  control.entry_id="test";
  item.hass.entities[e.effective_mode].device_id="other-device";
  await item._setSystemMode(e,"cool");
  assert.equal(item.calls.length,0);
});

test("The card requires affirmative applied evidence when the backend provides it",()=>{
  const {card,states}=setup({attributes:{hvac_mode:"heat",thermostat_target:26,applied_setpoint:null}});
  const e=card._entities();
  const attrs=states[e.effective_mode].attributes;
  for (const applied of [null,NaN,"unavailable",25]){
    attrs.applied_setpoint=applied;
    assert.doesNotMatch(card._renderHeatingTargets(e),/Active/);
  }
  attrs.applied_setpoint=26;
  assert.match(card._renderHeatingTargets(e),/Active/);
  attrs.thermostat_feedback={mode_disagreement:true};
  assert.doesNotMatch(card._renderHeatingTargets(e),/Active/);
});

test("Window recovery and cancelling Automatic show the consequences of Off",()=>{
  const system={entry_id:"test",hvac_mode:"off",modes:["heat","off"],can_abandon:true,can_stop:true};
  const {card}=setup({attributes:{system_control:system,auto_fuel:{phase:"stopping",enabled:true}}});
  assert.match(card.render(),/can leave heating off/);
  assert.match(card.render(),/Choose Off to cancel the failed window restoration/);
  assert.equal(card._canSetSystem(system,"off"),true);
});

function journey(extra = {}) {
  const {card: item, states, calls, tier} = setup({plan:ulo, attributes:{
    hvac_mode:"heat",hvac_action:"idle",prearrival_active:true,prearrival_target:21.5,
    prearrival_away_target:17,prearrival_started_at:new Date(Date.now()-7200000).toISOString(),
    prearrival_until:new Date(Date.now()+3600000).toISOString(),...extra,
  }});
  for (const [domain,key,value] of [
    ["number","heat_prearrival","21.5"],["number","prearrival_lead_minutes","180.0"],
    ["number","prearrival_target","23.0"],["button","prearrival","unknown"],["button","resume","unknown"],
  ]) {
    const id=domain+".renamed_"+key;
    states[id]={state:value,attributes:{climado_key:key}};
    item.hass.entities[id]={device_id:"test"};
  }
  item.hass.config={time_zone:"America/Toronto"};
  Object.assign(item.hass.services.climado,{extend_pre_arrival:{},clear_pre_arrival:{}});
  const e=item._entities();
  states[e.effective_mode].state="pre_arrival";
  states[e.target].state="21.5";
  states[e.reason].state="pre_arrival_heat";
  const attrs=states[e.effective_mode].attributes;
  return {item,states,calls,tier,e,attrs,until:attrs.prearrival_until};
}

test("Trip countdown comes from HA, with no action dispatched while rendering",()=>{
  const {item,attrs,calls}=journey();
  assert.match(item.render(), /1 h left/);
  assert.match(item.render(), /time elapsed/);
  assert.match(item.render(), /the target returns to 17°/);
  assert.match(item.render(), /End preheat/);
  attrs.prearrival_away_target=null;
  assert.match(item.render(), /then follows your current settings/);
  assert.doesNotMatch(item.render(), /returns to/);
  attrs.prearrival_until=new Date(Date.now()+59000).toISOString();
  assert.match(item.render(), /1 min left/);
  attrs.prearrival_until=new Date(Date.now()-1).toISOString();
  assert.match(item.render(), /Time is up/);
  assert.equal(calls.length,0);
});

test("An extension sends exactly one guarded request until HA acknowledges the new end", async()=>{
  const {item,e,until,calls,attrs}=journey();
  await Promise.all([item._tripAction(e,"extend",until),item._tripAction(e,"extend",until)]);
  await item._tripAction(e,"cancel",until);
  assert.equal(calls.length,1);
  assert.equal(calls[0].name,"extend_pre_arrival");
  assert.deepEqual({...calls[0].data},{entry_id:"test",expected_until:until});
  assert.equal(attrs.prearrival_until,until);
  assert.match(item.render(),/Waiting for Heading Home confirmation/);
  const next=attrs.prearrival_until=new Date(Date.parse(until)+1800000).toISOString();
  assert.match(item.render(),/1 h 30 min left/);
  assert.equal(item._tripPending,null);
  await item._tripAction(e,"cancel",until);
  assert.equal(calls.length,1);
  await item._tripAction(e,"cancel",next);
  assert.equal(calls[1].name,"clear_pre_arrival");
  assert.deepEqual({...calls[1].data},{entry_id:"test",expected_until:next});
  assert.equal(calls.length,2);
});

test("Extension cap never shortens a custom service timer and allows cancellation",async()=>{
  for(const minutes of [330,345,360,720]){
    const {item,e,attrs,until,calls}=journey();
    attrs.prearrival_started_at=new Date(Date.parse(until)-minutes*60000).toISOString();
    assert.equal(item._canChangeTrip(e,"extend",until),minutes===330);
    assert(item._canChangeTrip(e,"cancel",until));
    if(minutes>330) {
      assert.match(item.render(),/6 h limit/);
      await item._tripAction(e,"extend",until);
      assert.equal(calls.length,0);
    }
  }
});

test("Invalid or expired timers and disconnected clients cannot send trip actions",async()=>{
  for(const patch of [
    {prearrival_active:false},{prearrival_started_at:null},{prearrival_until:"invalid"},
    {prearrival_until:new Date(Date.now()-1).toISOString()},{prearrival_started_at:new Date(Date.now()+7200000).toISOString()},
  ]) {
    const {item,e,calls,until}=journey(patch);
    for(const action of ["extend","cancel","arbitrary"]) await item._tripAction(e,action,until);
    assert.equal(calls.length,0);
    assert.doesNotMatch(item.render(),/NaN|Invalid Date|Infinity/);
  }
  const {item,e,calls,until}=journey();
  item.hass.connected=false;
  await item._tripAction(e,"extend",until);
  await item._tripAction(e,"cancel",until);
  assert.equal(calls.length,0);
  assert.match(item.render(), /Disconnected/);
});

test("Only a matching active HA entry can change a trip, including after a registry change",async()=>{
  const {item,e,calls,attrs,until}=journey();
  for(const entry of [null,"changed"]){
    attrs.system_control.entry_id=entry;
    await item._tripAction(e,"extend",until);
    await item._tripAction(e,"cancel",until);
  }
  attrs.system_control.entry_id="test";
  item.hass.entities[e.effective_mode].config_entry_id="different";
  await item._tripAction(e,"cancel",until);
  await item._tripAction(item._entities(),"extend",until);
  assert.equal(calls.length,0);
});

test("System and fuel transitions prevent extension without disabling a guarded cancel",()=>{
  for (const attrs of [{windows_open:true},{windows_restoring:true},{auto_fuel:{phase:"stopping"}},
    {thermostat_feedback:{mode_disagreement:true}},{system_control:{entry_id:"test",pending:{mode:"heat"}}},
    {system_control:{entry_id:"test",error:"timeout"}}]) {
    const {item,e,until}=journey(attrs);
    assert.equal(item._canChangeTrip(e,"extend",until),false);
    assert(item._canChangeTrip(e,"cancel",until));
  }
});

test("Heading Home settings use the active season, including a shared zero-duration guard",async()=>{
  const {item,e,states,attrs,calls}=journey({prearrival_active:false,prearrival_until:null});
  states[e.effective_mode].state="vacation";
  assert.match(item.render(), /Heading home · 21.5° · 3 h/);
  assert.match(item.render(), /This ends Vacation/);
  attrs.hvac_mode="cool";
  assert.match(item.render(), /Heading home · 23° · 3 h/);
  assert.match(item.render(), /Pre-cool until arrival/);
  states[e.prearrival_lead_minutes].state="0";
  assert.match(item.render(), /Choose a duration/);
  await item._headingHome(e);
  assert.equal(calls.length,0);
  assert.equal(item._duration(195),"3 h 15 min");
  assert.equal(item._duration(60),"1 h");
  assert.equal(item._duration(15),"15 min");
});

test("Heading Home settings reject invalid numbers, step mismatches, wrong roles and renames",async()=>{
  const {item,e,calls,states}=journey();
  for(const [role,value] of [["heat_prearrival","28.5"],["prearrival_target","8"],["heat_prearrival","NaN"],
    ["prearrival_target","22.3"],["prearrival_lead_minutes","181"],["prearrival_lead_minutes","375"],
    ["prearrival_lead_minutes",""],["prearrival_lead_minutes","Infinity"]]) {
    await item._setHeatingTarget(e[role],{value},role);
  }
  await item._setHeatingTarget(e.heat_prearrival,{value:"23"},"prearrival_target");
  assert.equal(calls.length,0);
  await item._setHeatingTarget(e.prearrival_target,{value:"30"},"prearrival_target");
  await item._setHeatingTarget(e.prearrival_lead_minutes,{value:"195"},"prearrival_lead_minutes");
  assert.deepEqual(calls.map(c=>[c.domain,c.name,c.data.entity_id,c.data.value]),[
    ["number","set_value",e.prearrival_target,30],["number","set_value",e.prearrival_lead_minutes,195],
  ]);
  states[e.prearrival_lead_minutes].attributes.climado_key="different";
  await item._setHeatingTarget(e.prearrival_lead_minutes,{value:"120"},"prearrival_lead_minutes");
  assert.equal(calls.length,2);
});

test("A trip service rejection leaves the observed timer in place and permits a retry",async()=>{
  const {item,e,until,attrs}=journey();
  item.hass.callService=async()=>{throw new Error("Trip no longer current")};
  await item._tripAction(e,"extend",until);
  const view=item.render();
  assert.match(view,/Trip no longer current/);
  assert(view.indexOf("Trip no longer current")<view.indexOf("<details"));
  assert.equal(attrs.prearrival_until,until);
  assert(item._canChangeTrip(e,"extend",until));
});

test("Lost trip confirmation times out visibly without automatically resending",async()=>{
  const {item,e,until,calls}=journey();
  await item._tripAction(e,"extend",until);
  item._tripPending.sent-=31000;
  assert.match(item.render(),/No confirmation for Heading Home/);
  assert.equal(item._tripPending,null);
  assert.equal(calls.length,1);
});

test("Trip results cover late arrivals for an hour and never infer arrival from the mode",()=>{
  const {item}=journey();
  for (const [reason,label] of [["expired","expired"],["arrived","Arrival detected"],["cancelled","cancelled"],["interrupted","ended"]]) {
    const result={reason,at:new Date().toISOString()};
    const message=item._tripResult(result,"sleep",21);
    assert(message.includes(label));
    assert.match(message,/Now Sleep · 21°/);
    if(reason!=="arrived") assert.doesNotMatch(message,/Arrival detected/);
    result.at=new Date(Date.now()-46*60000).toISOString();
    assert.match(item._tripResult(result,"away",17),/Now Away/);
    result.at=new Date(Date.now()-3600000).toISOString();
    assert.equal(item._tripResult(result,"away",17),"");
  }
  assert.equal(item._tripResult(null,"home",21),"");
});

test("Toronto clock formatting uses HA's zone through daylight-saving gaps and folds",()=>{
  const {item}=journey();
  assert.match(item._fmt("2026-03-08T06:30:00Z"),/1:30/);
  assert.match(item._fmt("2026-03-08T07:30:00Z"),/3:30/);
  assert.equal(item._fmt("2026-11-01T05:30:00Z"),item._fmt("2026-11-01T06:30:00Z"));
  assert.equal(item._fmt("not-a-date"),"—");
});

test("A stale or contradictory stage report never claims gas is running",()=>{
  const {item,attrs}=journey({hvac_action:"heating",running_source:"gas",
    system_control:{entry_id:"test",hvac_mode:"heat",heat_source:"gas",source_available:true},
    thermostat_feedback:{source:"local",fresh:true,hvac_action:"idle"},
    thermostat_updated_at:new Date().toISOString(),auto_fuel:{enabled:true}});
  assert.match(item.render(),/Gas furnace selected · Automatic/);
  assert.doesNotMatch(item.render(),/Gas furnace running/);
  attrs.thermostat_feedback.hvac_action="heating";
  attrs.thermostat_updated_at=new Date(Date.now()-650000).toISOString();
  assert.doesNotMatch(item.render(),/Gas furnace running/);
  attrs.thermostat_updated_at=new Date().toISOString();
  assert.match(item.render(),/Gas furnace running/);
  attrs.thermostat_feedback.fresh=false;
  assert.doesNotMatch(item.render(),/Gas furnace running/);
});

test("Unavailable and stale observations never become a zero or a cached temperature",()=>{
  const {item,e,attrs,states}=journey({main_temp:21.2,room_readings:{main:{status:"stale",entity_id:"sensor.room"}}});
  assert.match(item.render(), /Stale reading/);
  assert.doesNotMatch(item.render(),/21.2°/);
  for (const temp of [false,true," ","unknown",null,"NaN",Infinity]) assert.equal(item._temp(temp),"—");
  states[e.effective_mode].state="unavailable";
  assert.doesNotMatch(item.render(),/class="target">21.5°/);
  attrs.main_temp=null;
  item._config.climate="climate.example";
  const climate=states["climate.example"]={state:"heat",last_updated:new Date().toISOString(),
    attributes:{temperature_unit:"°C",current_temperature:19.8}};
  assert.equal(item._thermostatReading(item._entities(),null),19.8);
  climate.attributes.temperature_unit="°F";
  assert.equal(item._thermostatReading(item._entities(),null),null);
  climate.attributes.temperature_unit="°C";
  climate.last_updated=new Date(Date.now()-650000).toISOString();
  assert.equal(item._thermostatReading(item._entities(),null),null);
});

test("The next price transition is independent of comfort and stays visible before the grid",()=>{
  const {item,attrs,tier,states}=journey();
  const rate=states[tier].attributes;
  rate.electricity_price={status:"ready", per_kwh:0.146};
  rate.next_rate_change={label:"On-peak",at:new Date(Date.now()+3600000).toISOString()};
  attrs.next_transition={label:"Sleep",at:new Date(Date.now()+600000).toISOString()};
  const view=item.render();
  const summary=view.slice(view.indexOf('class="rate-settings"'),view.indexOf('class="section-body"'));
  assert.match(summary,/14.6¢\/kWh/);
  assert.match(summary,/On-peak at/);
  assert.doesNotMatch(summary,/Sleep/);
  states[tier].state="unavailable";
  assert.doesNotMatch(item.render(),/14.6¢\/kWh|On-peak at/);
});
