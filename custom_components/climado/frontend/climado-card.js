/**
 * Climado Card. All climate decisions and deadlines belong to Home Assistant.
 *
 * The card loads its bundled Lit module from the same Home Assistant path.
 * Keep both JavaScript files together when installing manually.
 *
 * Config:
 *   type: custom:climado-card
 *   entity: select.climado_main_floor_mode   # any Climado entity; siblings auto-discovered
 *   # For electric heat use sensor.climado_garage_effective_mode instead.
 *   # optional:
 *   # climate: climate.main_floor             # to show current room temp
 *   # rate_plan: { weekday: [[0,7,"ultra_low"],...], weekend: [...] }
 *   # rate_editor: true                       # advanced: edit/save both schedules
 *
 * The card ships inside the
 * integration and is served + auto-registered at /climado_static/climado-card.js;
 * rate-grid Save persists via the climado.set_rate_plan service.
 */
import {
  LitElement,
  html,
  css,
} from "./lit-3.1.0.js";

const TIERS = {
  ultra_low: { name: "Ultra-low", color: "#2e7d32" },
  off_peak: { name: "Off-peak", color: "#66bb6a" },
  mid_peak: { name: "Mid-peak", color: "#f9a825" },
  on_peak: { name: "On-peak", color: "#e53935" },
};

const TIER_CYCLE = ["ultra_low", "off_peak", "mid_peak", "on_peak"];
const EMPTY_STATES = new Set(["unknown", "unavailable", "none", ""]);

const DEFAULT_PLAN = {
  weekday: [
    [0, 7, "ultra_low"],
    [7, 16, "mid_peak"],
    [16, 21, "on_peak"],
    [21, 23, "mid_peak"],
    [23, 24, "ultra_low"],
  ],
  weekend: [
    [0, 7, "ultra_low"],
    [7, 23, "off_peak"],
    [23, 24, "ultra_low"],
  ],
};

// The Home Assistant entity ID is editable and can contain the zone name.
// Legacy matching is limited to complete role suffixes on the same device.
const NUMBER_LIMITS = {
  heat_home: [10, 28, 0.5], heat_sleep: [10, 28, 0.5], heat_away: [10, 28, 0.5],
  heat_vacation: [10, 28, 0.5], heat_prearrival: [10, 28, 0.5],
  prearrival_target: [10, 30, 0.5], prearrival_lead_minutes: [0, 360, 15],
};
const ELECTRIC_TARGETS = [
  ["electric_overnight", "Overnight", "11 pm – 7 am", "ultra_low"],
  ["electric_peak", "On-peak", "4 – 9 pm on workdays", "on_peak"],
  ["electric_day", "Other hours", "7 am – 11 pm outside peak", "mid_peak"],
];
const ROLES = [
  ["select", "mode", "mode", /_mode$/],
  ["select", "electricity_plan", "electricity_plan", /_electricity_plan$/],
  ["sensor", "fuel_recommendation", "fuel_recommendation", /_fuel_(?:cost_)?recommendation$/],
  ["sensor", "effective_mode", "effective_mode", /_effective_mode$/],
  ["sensor", "reason", "reason", /_(?:control_)?reason$/],
  ["sensor", "resolved_target", "target", /_resolved_target$/],
  ["sensor", "rate_tier", "tier", /_rate_tier$/],
  ["sensor", "presence", "presence", /_presence$/],
  ["switch", "enabled", "enable", /_climado_control$/],
  ["switch", "vacation", "vacation", /_vacation$/],
  ["switch", "windows_open", "windows", /_windows_open$/],
  ["switch", "heat_sleep_enabled", "heat_sleep_enabled"],
  ["button", "prearrival", "prearrival", /_heading_home(?:_pre_cool)?$/],
  ["button", "resume", "resume", /_resume(?:_clear_overrides)?$/],
  ...Object.keys(NUMBER_LIMITS).map(key => ["number", key, key]),
  ...ELECTRIC_TARGETS.map(([key]) => ["number", key, key]),
];

const MODES = ["auto", "home", "away", "sleep", "vacation"];
const MODE_ICON = {
  auto: "mdi:circle-slice-8",
  home: "mdi:home",
  away: "mdi:home-export-outline",
  sleep: "mdi:bed",
  vacation: "mdi:bag-suitcase",
};

function hoursEqual(a, b) {
  return Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((v, i) => v === b[i]);
}

function blocksToHours(blocks) {
  // -> array[24] of tier ids
  const hours = new Array(24).fill(TIER_CYCLE[0]);
  for (const [start, end, tier] of blocks) {
    for (let h = start; h < end; h++) hours[h] = tier;
  }
  return hours;
}

function hoursToBlocks(hours) {
  const blocks = [];
  let start = 0;
  for (let h = 1; h <= 24; h++) {
    if (h === 24 || hours[h] !== hours[start]) {
      blocks.push([start, h, hours[start]]);
      start = h;
    }
  }
  return blocks;
}

function cleanValue(value) {
  if (value === undefined || value === null) return null;
  const text = String(value);
  return EMPTY_STATES.has(text.toLowerCase()) ? null : value;
}

function numericValue(value) {
  const clean = cleanValue(value);
  if (typeof clean !== "number" && (typeof clean !== "string" || !clean.trim())) return null;
  const num = Number(clean);
  return Number.isFinite(num) ? num : null;
}

class ClimadoCard extends LitElement {
  static get properties() {
    return { hass: {}, _config: {}, _draft: { state: true }, _heatSource: { state: true }, _systemBusy: { state: true }, _systemError: { state: true }, _targetBusy: { state: true }, _editingTarget: { state: true }, _rateBusy: { state: true }, _rateError: { state: true }, _actionError: { state: true }, _saving: { state: true }, _saveError: { state: true }, _tripPending: { state: true }, _tripError: { state: true } };
  }

  static getConfigElement() {
    return document.createElement("climado-card-editor");
  }

  static getStubConfig(hass) {
    const ids = Object.keys(hass.states);
    const sel = ids.find(e => e.startsWith("select.") && (hass.states[e].attributes?.climado_key === "mode"
      || (e.includes("climado") && e.endsWith("_mode"))));
    const electric = ids.find(e => e.startsWith("sensor.") && hass.states[e].attributes?.zone_type === "electric_heat");
    return { entity: sel || electric || "" };
  }

  setConfig(config) {
    if (!config.entity) throw new Error("Set 'entity' to a Climado entity");
    this._config = config;
    this._tripPending = this._tripError = null;
    this._draft = this._draftEntry = this._revision = null;
    this._saving = this._saveError = this._actionError = null;
    this._awaitingPlan = null;
    this._sendingRequest = null;
    this._baseDraft = null;
    this._heatSource = "heat_pump";
    this._systemBusy = false;
    this._systemError = null;
    this._editingTarget = null;
    this._targetBusy = false;
    this._rateBusy = false;
    this._rateError = null;
  }

  getCardSize() {
    return 9;
  }

  connectedCallback() {
    super.connectedCallback();
    this._statusTimer = setInterval(() => {
      if (this.hass && this._config) this.requestUpdate();
    }, 1000);
  }

  disconnectedCallback() {
    clearInterval(this._statusTimer);
    super.disconnectedCallback();
  }

  _elapsed(iso) {
    const at = Date.parse(iso);
    if (!Number.isFinite(at)) return "";
    const seconds = Math.max(0, Math.floor((Date.now() - at) / 1000));
    return seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  }

  _systemStatus(system) {
    const request = this._systemBusy ? this._sendingRequest : system.request || system.pending;
    if (!request) return system.blocked_reason;
    const label = request.mode === "heat" ? `${this._fuelLabel(request.source)} heating` : request.mode === "cool" ? "Cooling" : "Off";
    const elapsed = this._elapsed(request.requested_at);
    if (this._systemBusy) return `Sending ${label.toLowerCase()} request`;
    if (request.status === "failed") return `${label} request not confirmed`;
    if (request.status === "confirmed") return `${label} mode confirmed (${request.confirmation_source || "Ecobee"})`;
    if (request.mode_confirmed_locally && request.mode === "heat") return `Heat mode confirmed locally; waiting for fuel confirmation${elapsed ? ` (${elapsed})` : ""}`;
    return `${label} requested${elapsed ? ` (${elapsed})` : ""}. Waiting for thermostat confirmation`;
  }

  _feedbackNote(feedback) {
    if (!feedback) return "";
    const age = this._elapsed(feedback.reported_at);
    const source = feedback.source === "local" ? "Local feedback" : "Ecobee cloud feedback";
    const fallback = feedback.local_status === "unavailable_or_stale" ? "Local feedback unavailable or stale. " : "";
    return `${fallback}${source}${age ? `: last report ${age} ago` : ""}${feedback.fresh ? "" : " (stale or unavailable)"}`;
  }

  // ---- entity discovery ----
  _entities() {
    // Reuse discovery only while rendering synchronously. Recheck the live
    // registry on every click, including after a device or entry was changed.
    if (this._renderEntities) return this._renderEntities;
    const reg = this.hass.entities || {};
    const anchor = reg[this._config.entity];
    const device = anchor?.device_id;
    if (!device || (anchor.platform && anchor.platform !== "climado")) return {};
    const ids = Object.keys(reg).filter(id => reg[id]?.device_id === device
      && (!anchor.config_entry_id || !reg[id].config_entry_id || reg[id].config_entry_id === anchor.config_entry_id)
      && (!reg[id].platform || reg[id].platform === "climado"));
    const found = { climate: this._config.climate };
    const roles = ids.map(id => ({ id, domain: id.split(".")[0], key: this._attr(id, "climado_key") }));
    const modern = roles.some(({key}) => key === "mode" || key === "effective_mode");
    for (const [domain, key, role, legacy] of ROLES) {
      const matches = roles.filter(r => r.domain === domain && (r.key === key
        || (!modern && !r.key && legacy?.test(r.id))));
      if (matches.length === 1) found[role] = matches[0].id;
    }
    const entry = this._attr(found.effective_mode, "system_control")?.entry_id;
    if (this._attr(found.effective_mode, "zone_type") === "electric_heat") {
      found.electricDevice = device;
      found.electricEntry = anchor.config_entry_id;
    }
    const registryEntry = reg[found.effective_mode]?.config_entry_id || anchor.config_entry_id;
    if (!registryEntry || registryEntry === entry) found.entry_id = entry;
    return found;
  }

  _state(id) {
    return id && this.hass.states[id] ? this.hass.states[id] : null;
  }

  _available(id) {
    const state = this._state(id);
    return !!state && cleanValue(state.state) !== null;
  }

  _callable(id) {
    const state = this._state(id);
    return !!state && state.state !== "unavailable";
  }

  _attr(id, key) {
    const s = this._state(id);
    return s && s.attributes ? cleanValue(s.attributes[key]) : undefined;
  }

  _backendPlan(e) {
    const attr = e && this._state(e.tier)?.attributes?.plan;
    const plan = attr || this._config.rate_plan || DEFAULT_PLAN;
    return plan?.weekday && plan?.weekend ? plan : DEFAULT_PLAN;
  }

  // ---- actions ----
  async _setElectricityPlan(e, plan) {
    if (this._entities().electricity_plan !== e.electricity_plan
      || !this._available(e.electricity_plan) || this._rateBusy || this._saving || !["ULO", "TOU"].includes(plan)
      || this._attr(e.effective_mode, "auto_fuel")?.phase) return;
    if (this._state(e.electricity_plan).state === plan) return;
    this._rateBusy = true;
    this._rateError = null;
    try {
      await this.hass.callService("select", "select_option", { entity_id: e.electricity_plan, option: plan });
    } catch (err) {
      this._rateError = err?.message || "Electricity plan could not be changed";
    } finally {
      this._rateBusy = false;
    }
  }

  _electricReport(e) {
    const state = this._state(e.effective_mode);
    const ready = this._available(e.effective_mode) && !!e.electricDevice;
    const a = ready ? state.attributes : {};
    const age = Date.now() - Date.parse(a.reported_at);
    const fresh = age >= 0 && age < 600000 && ["heat", "off"].includes(a.hvac_mode);
    const mode = !ready ? "unavailable" : a.hvac_mode && !fresh && !a.command_error ? "stale" : state.state;
    const enabled = this._state(e.enable)?.state;
    const change = this._attr(e.tier, "next_rate_change");
    const timely = Date.parse(change?.at) > Date.now();
    const canStart = timely && fresh && a.hvac_mode === "heat" && a.enabled === false && !a.command_pending
      && ["monitoring", "check_thermostat"].includes(mode);
    return {a, fresh, mode, enabled, canStart, change, timely};
  }

  _electricValues(e, key) {
    const id = e[key];
    if (!this._available(id)) return [];
    const [lo, hi, step] = ["min", "max", "step"].map(k => numericValue(this._attr(id, k)));
    if (!(lo >= 7 && hi >= lo && hi <= 28 && [0.5, 1].includes(step))) return [];
    return Array.from({length: Math.floor((hi - lo) / step) + 1}, (_, i) => lo + i * step);
  }

  async _electricChange(e, key, previous, input) {
    const current = this._entities();
    const id = e[key];
    const next = numericValue(input?.value);
    if (input) input.value = String(numericValue(this._state(id)?.state) ?? "");
    if (this._targetBusy || !e.electricDevice || current.electricDevice !== e.electricDevice
        || current.electricEntry !== e.electricEntry || current.effective_mode !== e.effective_mode
        || !id || current[key] !== id || !this._available(id)) return;
    const {a, fresh, enabled, canStart} = this._electricReport(current);
    let args;
    if (key === "enable") {
      if (enabled !== previous || !(enabled === "on" || (enabled === "off" && canStart))) return;
      args = ["switch", enabled === "on" ? "turn_off" : "turn_on", {entity_id:id}];
    } else {
      if (!fresh || a.command_pending || !ELECTRIC_TARGETS.some(([role]) => role === key)
          || previous !== numericValue(this._state(id)?.state) || previous === next
          || !this._electricValues(current, key).includes(next)) return;
      args = ["number", "set_value", {entity_id:id, value:next}];
    }
    const config = this._config;
    this._targetBusy = true;
    this._actionError = null;
    try {
      await this.hass.callService(...args);
    } catch (err) {
      if (config === this._config) this._actionError = err?.message || "Schedule change failed";
    } finally {
      if (config === this._config) this._targetBusy = false;
    }
  }

  _renderElectricityPlan(e) {
    const price = this._attr(e.tier, "electricity_price");
    if (!e.electricity_plan && !price) return html``;
    const selected = this._state(e.electricity_plan)?.state || this._attr(e.tier, "electricity_plan");
    return html`<div class="electricity-plan">
      ${e.electricity_plan ? html`<div class="segments rate-segments" role="group" aria-label="Electricity plan">
        ${["ULO", "TOU"].map(plan => html`<button class="segment ${selected === plan ? "selected" : ""}"
          aria-label=${`Electricity plan ${plan}`} aria-pressed=${selected === plan}
          title=${plan === "ULO" ? "Ultra-low overnight" : "Time-of-use"}
          ?disabled=${!this._available(e.electricity_plan) || this._rateBusy || !!this._attr(e.effective_mode, "auto_fuel")?.phase}
          @click=${() => this._setElectricityPlan(e, plan)}>${plan}</button>`)}
      </div>` : ""}
      <span class="energy-price">Energy only · CAD</span>
    </div>`;
  }

  _numberLimits(entity, role) {
    return ["min", "max", "step"].map((key, i) => numericValue(this._attr(entity, key)) ?? NUMBER_LIMITS[role][i]);
  }

  async _setHeatingTarget(entity, input, role = this._attr(entity, "climado_key")) {
    if (this._targetBusy || !Object.hasOwn(NUMBER_LIMITS, role) || !entity || this._entities()[role] !== entity) return;
    const setting = ["heat_prearrival", "prearrival_target", "prearrival_lead_minutes"].includes(role);
    const name = setting ? "Heading Home setting" : "Heating target";
    const observed = () => {
      const state = this._state(entity)?.state;
      return setting ? String(numericValue(state) ?? "") : state || "";
    };
    const value = input.value.trim() === "" ? NaN : Number(input.value);
    const [min, max, step] = this._numberLimits(entity, role);
    const steps = (value - min) / step;
    if (!this._available(entity) || !Number.isFinite(value) || value < min || value > max
        || step <= 0 || Math.abs(steps - Math.round(steps)) > 1e-6) {
      input.value = observed();
      this._systemError = `${name} is outside the supported range`;
      return;
    }
    this._targetBusy = true;
    try {
      await this.hass.callService("number", "set_value", { entity_id: entity, value });
      this._systemError = null;
    } catch (err) {
      input.value = observed();
      this._systemError = err?.message || `${name} could not be saved`;
    } finally {
      // Lit remembers the last property it assigned. Explicitly restore the
      // observed value while HA has yet to publish a successful number write.
      if (this._entities()[role] === entity) input.value = observed();
      this._editingTarget = null;
      this._targetBusy = false;
    }
  }

  async _setSleepTargetEnabled(entity, control) {
    if (this._entities().heat_sleep_enabled !== entity || !this._available(entity) || this._targetBusy) return;
    this._targetBusy = true;
    try {
      const service = this._state(entity).state === "on" ? "turn_off" : "turn_on";
      await this.hass.callService("switch", service, { entity_id: entity });
      this._systemError = null;
    } catch (err) {
      this._systemError = err?.message || "Sleep target control could not be changed";
    } finally {
      this._targetBusy = false;
      if (control && this._entities().heat_sleep_enabled === entity) control.checked = this._state(entity)?.state === "on";
    }
  }

  _systemState(e) {
    const current = this._attr(e.effective_mode, "system_control");
    if (!this._available(e.effective_mode) || !current || current.entry_id !== e.entry_id
      || this._entities().effective_mode !== e.effective_mode) return null;
    return current;
  }

  _canSetSystem(system, mode) {
    if (!system?.entry_id || !this.hass.services?.climado?.set_system_mode || !system.modes?.includes(mode)) return false;
    if (mode === "off") {
      const sendingStart = this._systemBusy && ["cool", "heat"].includes(this._sendingRequest?.mode);
      return !!(system.can_stop && (!this._systemBusy || sendingStart)
        && (system.hvac_mode !== "off" || (system.cloud_hvac_mode && system.cloud_hvac_mode !== "off")
          || system.pending || system.error || system.can_abandon || sendingStart));
    }
    const transition = this._attr(this._entities().effective_mode, "auto_fuel")?.phase;
    return !!(!transition && !this._systemBusy && !system.pending
      && system.can_start && (mode !== "heat" || system.source_available));
  }

  _canChooseHeatSource(system) {
    // Choosing a draft never commands equipment; starting Heat has separate guards.
    return !!(!this._attr(this._entities().effective_mode, "auto_fuel")?.phase && system?.entry_id && system.hvac_mode === "off"
      && (system.cloud_hvac_mode === undefined || system.cloud_hvac_mode === "off")
      && system.source_available && system.modes?.includes("heat")
      && !system.pending && !this._systemBusy);
  }

  _chooseHeatSource(e, source) {
    const system = this._systemState(e);
    if (!this._canChooseHeatSource(system) || !["heat_pump", "gas"].includes(source)) return;
    this._heatSource = source;
    this._systemError = null;
  }

  async _toggleFuelAutomation(e) {
    const system = this._systemState(e);
    if (!system?.entry_id || this._systemBusy || !this.hass.services?.climado?.set_fuel_automation) return;
    const automatic = this._attr(e.effective_mode, "auto_fuel");
    if (!automatic?.enabled && (system.hvac_mode !== "heat" || system.pending)) return;
    this._systemBusy = true;
    this._systemError = null;
    try {
      await this.hass.callService("climado", "set_fuel_automation", {
        entry_id: system.entry_id, enabled: !automatic?.enabled,
      });
    } catch (err) {
      this._systemError = err?.message || "Automatic fuel selection could not be changed";
    } finally {
      this._systemBusy = false;
    }
  }

  async _recoverFuelAutomation(e) {
    const system = this._systemState(e);
    if (!system?.entry_id || this._systemBusy || !this.hass.services?.climado?.recover_fuel_automation
      || !this._attr(e.effective_mode, "auto_fuel")?.recovery_ready) return;
    this._systemBusy = true;
    this._systemError = null;
    try {
      await this.hass.callService("climado", "recover_fuel_automation", {entry_id: system.entry_id});
    } catch (err) {
      this._systemError = err?.message || "Automatic could not be restored";
    } finally {
      this._systemBusy = false;
    }
  }

  async _setSystemMode(e, mode) {
    const system = this._systemState(e);
    if (!this._canSetSystem(system, mode)) return;
    this._systemBusy = true;
    const request = this._sendingRequest = { mode, source: mode === "heat" ? this._heatSource : null, requested_at: new Date().toISOString() };
    this._systemError = null;
    if (mode === "off" && ["heat_pump", "gas"].includes(system.heat_source)) this._heatSource = system.heat_source;
    const data = { entry_id: system.entry_id, hvac_mode: mode };
    if (mode === "heat") data.heat_source = this._heatSource;
    try {
      await this.hass.callService("climado", "set_system_mode", data);
    } catch (err) {
      if (this._sendingRequest === request) this._systemError = err?.message || "System command failed";
    } finally {
      if (this._sendingRequest === request) {
        this._systemBusy = false;
        this._sendingRequest = null;
      }
    }
  }

  async _action(role, entity, domain, service, fields = {}) {
    if (!entity || this._entities()[role] !== entity || !this._callable(entity)) return;
    this._actionError = null;
    try {
      await this.hass.callService(domain, service, { entity_id: entity, ...fields });
    } catch (err) {
      this._actionError = err?.message || "Home Assistant rejected this action";
    }
  }

  _setMode(e, mode) {
    if (!this._available(e.mode) || !MODES.includes(mode)) return;
    return this._action("mode", e.mode, "select", "select_option", { option: mode });
  }

  async _toggle(entity, role = "enable", control) {
    if (!this._available(entity) || !["enable", "windows", "vacation"].includes(role)) return;
    await this._action(role, entity, "switch", "toggle");
    if (control && this._entities()[role] === entity) control.checked = this._state(entity)?.state === "on";
  }

  _press(entity, role) {
    return this._action(role, entity, "button", "press");
  }

  _notify(message) {
    this.dispatchEvent(
      new CustomEvent("hass-notification", {
        detail: { message },
        bubbles: true,
        composed: true,
      })
    );
  }

  _editorSource(e) {
    // Do not seed an editable schedule from the display fallback or TOU.
    const state = this._state(e.tier);
    const entry = this._systemState(e)?.entry_id;
    if (!this._config?.rate_editor || !entry || !this._available(e.tier)
        || state.attributes?.electricity_plan !== "ULO"
        || (e.electricity_plan && this._state(e.electricity_plan)?.state !== "ULO")
        || this._attr(e.effective_mode, "electricity_plan") === "TOU") return null;
    const plan = state.attributes.plan;
    for (const profile of ["weekday", "weekend"]) {
      if (!Array.isArray(plan?.[profile])) return null;
      let at = 0;
      for (const row of plan[profile]) {
        if (!Array.isArray(row) || row.length !== 3 || row[0] !== at
            || !Number.isInteger(row[1]) || row[1] <= at || row[1] > 24
            || !TIER_CYCLE.includes(row[2])) return null;
        at = row[1];
      }
      if (at !== 24) return null;
    }
    return { entry, plan, revision: JSON.stringify([entry, "ULO", plan.weekday, plan.weekend]) };
  }

  _initDraft(e) {
    const source = this._editorSource(e);
    if (!source || this._saving) return;
    this._draftEntry = source.entry;
    this._revision = source.revision;
    this._awaitingPlan = this._saveError = null;
    this._baseDraft = this._draft = {
      weekday: blocksToHours(source.plan.weekday),
      weekend: blocksToHours(source.plan.weekend),
    };
  }

  _syncDraft(e) {
    const source = this._editorSource(e);
    if (!source) return null;
    if (source.revision === this._awaitingPlan) {
      this._revision = source.revision;
      this._awaitingPlan = null;
    }
    if (!this._saving && (!this._draft || this._draftEntry !== source.entry
        || (this._revision !== source.revision && !this._dirty()))) this._initDraft(e);
    return source;
  }

  _paint(profile, hour) {
    const e = this._entities();
    const source = this._syncDraft(e);
    if (!source || this._draftEntry !== source.entry || !this._draft
        || !["weekday", "weekend"].includes(profile) || !Number.isInteger(hour) || hour < 0 || hour > 23) return;
    const cur = this._draft[profile][hour];
    const next = TIER_CYCLE[(TIER_CYCLE.indexOf(cur) + 1) % TIER_CYCLE.length];
    this._draft = {
      ...this._draft,
      [profile]: this._draft[profile].map((t, i) => (i === hour ? next : t)),
    };
  }

  _canSave(e, source) {
    return !!(source && this._dirty() && !this._saving && !this._awaitingPlan && !this._rateBusy
      && this._available(e.mode) && this._available(e.effective_mode)
      && this._revision === source.revision && this._draftEntry === source.entry
      && !this._attr(e.effective_mode, "auto_fuel")?.phase && !this._systemState(e)?.pending
      && this.hass.services?.climado?.set_rate_plan);
  }

  async _save() {
    const e = this._entities();
    const source = this._editorSource(e);
    if (!this._canSave(e, source)) return;
    const submitted = this._saving = this._draft;
    this._saveError = null;
    const plan = {
      weekday: hoursToBlocks(submitted.weekday),
      weekend: hoursToBlocks(submitted.weekend),
    };
    try {
      await this.hass.callService("climado", "set_rate_plan", {
        entry_id: source.entry, plan, expected_plan: source.plan,
      });
      if (this._saving !== submitted) return;
      this._baseDraft = submitted; // New edits replace the draft immutably.
      this._awaitingPlan = JSON.stringify([source.entry, "ULO", plan.weekday, plan.weekend]);
      this._notify("Climado rate plan saved");
    } catch (err) {
      if (this._saving === submitted) this._saveError = err?.message || "Could not save this rate plan";
    } finally {
      if (this._saving === submitted) this._saving = null;
    }
  }

  _dirty() {
    return !!(
      this._draft &&
      this._baseDraft &&
      (!hoursEqual(this._draft.weekday, this._baseDraft.weekday) ||
        !hoursEqual(this._draft.weekend, this._baseDraft.weekend))
    );
  }

  // ---- render ----
  render() {
    if (!this.hass || !this._config) return html``;
    this._renderEntities = this._entities();
    try {
      return this._renderCard(this._renderEntities);
    } finally {
      this._renderEntities = null;
    }
  }

  _renderCard(e) {
    if (e.electricDevice) return this._renderElectric(e);
    if (!e.mode) {
      return html`<ha-card
        ><div class="pad">Climado entity not found: ${this._config.entity}</div></ha-card
      >`;
    }
    this._syncTrip(e);
    const draftSource = this._syncDraft(e);

    const a = (k) => this._attr(e.effective_mode, k);
    const modeReady = this._available(e.mode);
    const effectiveReady = this._available(e.effective_mode);
    const electricityPlan = this._attr(e.tier, "electricity_plan") || "ULO";
    const editor = !!draftSource && this._draftEntry === draftSource.entry;
    const conflict = editor && !this._saving && this._revision !== draftSource.revision;
    const mode = cleanValue(this._state(e.mode)?.state) || "auto";
    const eff = cleanValue(this._state(e.effective_mode)?.state);
    const reason = cleanValue(this._state(e.reason)?.state);
    const target = numericValue(this._state(e.target)?.state);
    const tier = cleanValue(this._state(e.tier)?.state);
    const tierId = this._tierId(e, tier);
    const rateProfile = this._rateProfile(e);
    const presence = cleanValue(this._state(e.presence)?.state);
    const roomReadings = a("room_readings");
    const feedback = a("thermostat_feedback");
    const localFeedback = feedback?.source === "local" && feedback.fresh;
    const heating = (localFeedback ? feedback.hvac_mode : a("hvac_mode")) === "heat";
    const regulating = cleanValue(a("regulating"));
    const enableReady = this._available(e.enable);
    const vacationReady = this._available(e.vacation);
    const windowsReady = this._available(e.windows);
    const windowsOn = windowsReady && this._state(e.windows)?.state === "on";
    const autoWindows = a("auto_windows");
    const windowsLabel = autoWindows?.enabled ? "Manual windows pause" : "Windows open";
    const resumeReady = this._callable(e.resume);
    const enableOn = enableReady && this._state(e.enable)?.state === "on";
    const vacOn = vacationReady && this._state(e.vacation)?.state === "on";
    const preUntil = cleanValue(a("prearrival_until"));
    const holdActive = a("manual_hold_active");
    const holdUntil = holdActive ? a("manual_hold_until") : null;
    const holdVal = a("manual_hold_value");
    const holdTemp = eff === "manual_hold" && holdActive && Array.isArray(holdVal) && holdVal[0] === "temp" ? numericValue(holdVal[1]) : null;
    const nextT = a("next_transition");
    const overrideUntil = cleanValue(a("manual_override_until"));
    const unavailable = !effectiveReady;
    const off = eff === "disabled" || (enableReady && !enableOn);
    const dirty = this._dirty();
    const restoring = a("windows_restoring") === true;
    const restoration = a("windows_restoration");
    const localRestoreTarget = restoring && ["paused", "starting"].includes(restoration?.phase)
      && localFeedback && ["heat", "cool"].includes(restoration.mode)
      && feedback.hvac_mode === restoration.mode ? numericValue(feedback.target) : null;
    const showLocalTarget = !unavailable && holdTemp == null && target == null && localRestoreTarget != null;
    const bigTemp = holdTemp != null ? holdTemp : target ?? (showLocalTarget ? localRestoreTarget : null);
    const bigLabel = holdTemp != null ? "Hold" : target != null && (a("command_pending") || a("command_error")) ? "Requested" : eff === "thermostat_preset" ? "Thermostat target" : reason === "sleep/climado-target" ? "Sleep target" : regulating === "bedroom" ? "Bedroom target" : "Target";
    const restoreTitle = restoration?.phase === "pausing" ? "Finishing pause"
      : ({heat: "Restoring heating", cool: "Restoring cooling", off: "Restoring Off"})[restoration?.mode] || "Restoring thermostat";
    const title = unavailable ? "Unavailable" : restoring ? restoreTitle : reason === "fuel_transition" ? "Changing source" : reason === "thermostat_off" ? "System off" : reason === "system_mode_pending" ? "Waiting" : eff === "thermostat_preset" && holdVal?.[0] === "preset" ? `Thermostat ${this._humanMode(holdVal[1])}` : this._humanMode(eff);
    const subtitle = unavailable
      ? "Waiting for Climado to report its state"
      : this._humanReason(reason, heating);
    const timedOverride = overrideUntil && (mode === "home" || mode === "sleep");
    const controlLabel = mode === "auto"
      ? "Auto control"
      : `Override: ${this._humanMode(mode)}${timedOverride ? ` until ${this._fmt(overrideUntil)}` : ""}`;
    const system = this._systemState(e);
    const automatic = a("auto_fuel");
    const device = this.hass.devices?.[this.hass.entities?.[e.mode]?.device_id];
    const zone = (device?.name_by_user || device?.name || "").replace(/^Climado\s+/i, "");
    const paused = a("windows_open") || restoring;
    const routine = reason?.startsWith("home/tier:") || ["manual_away", "away", "vacation",
      "manual_sleep", "pre_arrival", "pre_arrival_heat"].includes(reason);
    const messages = [this._actionError, this._systemError, this._tripError, this._rateError,
      editor && this._saveError, a("command_error"), a("windows_error"), system?.error,
      automatic?.error, a("fuel_discovery_error")].filter(Boolean);
    const commandPending = a("command_pending") || a("windows_pending") || a("release_pending");
    const windowMessage = autoWindows?.enabled ? this._windowStatus(autoWindows, a("windows_manual"), a("windows_automatic")) : "";
    const monitoring = autoWindows?.status === "monitoring" && !windowsOn && !paused;
    const advisory = this._state(e.fuel_recommendation)?.attributes;
    const advisoryWarning = advisory && !["ready", "disabled"].includes(advisory.status);
    const reported = numericValue(a("thermostat_target"));
    const showResume = resumeReady && (holdActive || a("command_error") || (preUntil && !a("prearrival_started_at")));
    const rateChange = this._attr(e.tier, "next_rate_change");
    const nextComfort = nextT?.at && ["Sleep", "Day", "Pre-cool"].includes(nextT.label)
      && !preUntil && !holdUntil && !off && !paused && mode === "auto" && eff === "home";

    return html`
      <ha-card class="${off ? "off" : ""} ${unavailable ? "unavailable" : ""}">
        <div class="head">
          <ha-icon icon="mdi:home-outline"></ha-icon>
          ${zone ? html`<strong class="zone">${zone}</strong>` : ""}
          ${zone && eff === "pre_arrival" && a("prearrival_active") ? "" : html`<div class="mode">${title}</div>`}
          <time>${this._fmt(Date.now())}</time>
        </div>

        ${this._renderTemperatures(e, unavailable, regulating, roomReadings, feedback, zone,
          unavailable ? null : bigTemp, bigLabel)}
        ${unavailable ? "" : this._renderEquipment(e, system, automatic, feedback)}
        ${unavailable || !routine ? html`<div class="reason">${subtitle}</div>` : ""}
        ${timedOverride || (mode !== "auto" && mode !== eff) ? html`<div class="control-note">${controlLabel}</div>` : ""}
        ${nextComfort ? html`<div class="next">${this._nextText(nextT)}</div>` : ""}
        ${holdUntil ? html`<div class="control-note">${eff === "thermostat_preset" ? "Thermostat" : "Hold"} until ${this._fmt(holdUntil, true)}</div>` : ""}

        <div class="alerts">
          ${this.hass.connected === false ? html`<div role="alert" class="system-error">Disconnected from Home Assistant. Readings may be out of date.</div>` : ""}
          ${[...new Set(messages)].map(message => html`<div class="system-error" role="alert">${message}</div>`)}
          ${(a("heating_alerts")?.issues || []).map(issue => html`<div class="heating-alert" role="alert"><ha-icon icon="mdi:alert-outline"></ha-icon><span>${issue.message}</span></div>`)}
          ${a("heating_alerts")?.monitoring === "unavailable" ? html`<div class="warning">Heating monitoring unavailable. Indoor readings are missing or stale.</div>` : ""}
          ${a("presence_configured") === false ? html`<div class="warning">Add presence or occupancy sensors for automatic Away.</div>` : ""}
          ${commandPending && !a("command_error") && !a("windows_error")
            ? html`<div class="notice" role="status">${feedback?.target_confirmed_locally ? "Target confirmed locally; syncing Ecobee"
              : a("release_pending") ? "Waiting for the thermostat to release the hold" : "Waiting for thermostat confirmation"}</div>` : ""}
          ${(a("command_pending") || a("command_error")) && reported !== null && reported !== bigTemp
            ? html`<div class="notice">Thermostat reports ${this._temp(reported)}</div>` : ""}
          ${a("target_limited") ? html`<div class="warning">Requested ${this._temp(a("desired_target"))} · Thermostat limit ${this._temp(target)}</div>` : ""}
          ${showLocalTarget ? html`<div class="notice">Target reported locally; Ecobee confirmation pending</div>` : ""}
          ${restoring && restoration?.mode === "heat" && ["gas", "heat_pump"].includes(restoration.heat_source)
            ? html`<div class="notice">${restoration.phase === "pausing" ? "Will restore" : "Restoring"} ${this._fuelLabel(restoration.heat_source)} · awaiting Ecobee confirmation</div>` : ""}
          ${windowMessage && !monitoring ? html`<div class="warning" role="status">${windowMessage}</div>` : ""}
          ${this._renderSystemStatus(e, system, automatic, feedback)}
          ${advisoryWarning ? this._renderFuelAdvisory(advisory) : ""}
          ${conflict ? html`<div class="system-error" role="alert">Schedule changed. Reset to load the latest hours before editing again.</div>` : ""}
          ${editor && this._awaitingPlan && !conflict ? html`<div class="notice">Waiting for Home Assistant to report the saved plan.</div>` : ""}
        </div>

        ${effectiveReady ? this._renderTrip(e, eff, bigTemp) : ""}
        ${showResume ? html`<button class="action ghost resume" @click=${() => this._press(e.resume, "resume")}>
          <ha-icon icon="mdi:restart"></ha-icon>Resume${preUntil ? " and clear overrides" : ""}</button>` : ""}

        <div class="modes" role="group" aria-label="Comfort mode">
          ${MODES.map(m => html`<button class="modebtn ${modeReady && mode === m ? "sel" : ""}"
            aria-pressed=${modeReady && mode === m} ?disabled=${!modeReady}
            @click=${() => this._setMode(e, m)}>
            <ha-icon .icon=${MODE_ICON[m]}></ha-icon><span>${m}</span>
          </button>`)}
        </div>
        ${this._renderTripSettings(e)}

        <details class="rate-settings">
          <summary>${this._rateSummary(e, tier, tierId, electricityPlan)}
            ${dirty && editor ? html`<span class="unsaved">Unsaved changes</span>` : ""}
          </summary>
          <div class="section-body">
            <div class="grid-title">
              <span class="grid-main">Rate plan</span>
              <span class="hint">${editor ? "Tap an hour to change tier" : this._profileLabel(rateProfile)}</span>
            </div>
            ${this._renderElectricityPlan(e)}
            ${editor
              ? html`${this._grid("weekday", "Weekday", true)} ${this._grid("weekend", "Weekend / holiday", true)}`
              : this._grid(rateProfile, this._profileLabel(rateProfile), false)}
            <div class="legend">
              ${Object.entries(TIERS).filter(([id]) => electricityPlan !== "TOU" || id !== "ultra_low").map(
                ([id, t]) => html`<span class="lg"><i style="background:${t.color}"></i>${t.name}</span>`)}
            </div>
            ${editor ? html`<div class="row">
              <button class="action" ?disabled=${!this._canSave(e, draftSource)} @click=${() => this._save()}>
                <ha-icon icon="mdi:content-save"></ha-icon><span>Save rate plan</span>
              </button>
              <button class="action ghost" ?disabled=${!!this._saving || (!dirty && !conflict)} @click=${() => this._initDraft(e)}>
                <ha-icon icon="mdi:restore"></ha-icon><span>Reset</span>
              </button>
            </div>` : ""}
          </div>
        </details>

        <details class="equipment">
          <summary><span>System &amp; equipment</span><span class="summary-value">${off ? "Control off"
            : ({heat: "Heat", cool: "Cool", off: "Off"})[system?.hvac_mode ?? a("hvac_mode")] || ""}</span></summary>
          <div class="section-body">
            <div class="control-note">${controlLabel} · ${a("presence_configured") === false ? "Presence not configured"
              : presence ? this._humanMode(presence) : "Presence unavailable"}</div>
            ${routine ? html`<div class="control-note">${subtitle}</div>` : ""}
            ${nextT?.at && !nextComfort && nextT.at !== rateChange?.at
              ? html`<div class="next">${this._nextText(nextT)}</div>` : ""}
            <div class="row switches">
              <label class="tgl"><ha-switch aria-label="Climado control" .checked=${enableOn}
                .disabled=${!enableReady} @change=${event => this._toggle(e.enable, "enable", event.currentTarget)}></ha-switch>
                Climado control</label>
              ${e.windows ? html`<label class="tgl"><ha-switch aria-label="${windowsLabel}" .checked=${windowsOn}
                .disabled=${!windowsReady} @change=${event => this._toggle(e.windows, "windows", event.currentTarget)}></ha-switch>
                ${windowsLabel}</label>` : ""}
              <label class="tgl"><ha-switch aria-label="Vacation" .checked=${vacOn}
                .disabled=${!vacationReady} @change=${event => this._toggle(e.vacation, "vacation", event.currentTarget)}></ha-switch>
                Vacation</label>
            </div>
            ${monitoring ? html`<div class="control-note">${windowMessage}</div>` : ""}
            ${this._renderSystemControls(e)}
            ${feedback && !this._feedbackWarning(feedback) ? html`<div class="feedback-note">${this._feedbackNote(feedback)}</div>` : ""}
            ${advisoryWarning ? "" : this._renderFuelAdvisory(advisory)}
          </div>
        </details>
        ${this._renderHeatingTargets(e)}
      </ha-card>`;
  }

  _renderTemperatures(e, unavailable, regulating, rooms, feedback, zone, target, label) {
    const key = regulating === "bedroom" ? "bedroom" : regulating === "thermostat" ? "thermostat" : "main";
    const temps = {};
    for (const room of ["main", "bedroom"]) {
      const reading = rooms?.[room];
      temps[room] = unavailable || (reading && reading.status !== "ready") ? null
        : numericValue(this._attr(e.effective_mode, room + "_temp"));
    }
    const useThermostat = key === "thermostat" || (key === "main" && temps.main === null && !rooms?.main?.entity_id);
    const current = useThermostat ? (unavailable ? null : this._thermostatReading(e, feedback)) : temps[key];
    const caption = useThermostat ? "Thermostat now" : key === "bedroom" ? "Bedroom now"
      : zone ? "Room now" : "Main floor now";
    return html`<div class="measures">
      <div class="room"><div class="rlbl">${caption}</div><span class="rval">${this._temp(current)}</span>
        ${!useThermostat ? this._roomStatus(rooms?.[key]) : current === null && !unavailable
          ? html`<span class="room-status">Reading unavailable</span>` : ""}</div>
      <div class="temps"><div class="tlabel">${label}</div><div class="target">${this._temp(target)}</div></div>
    </div><div class="rooms">${["main", "bedroom"].map(room =>
      (!useThermostat && room === key) || (temps[room] === null && !rooms?.[room]?.entity_id) ? ""
        : html`<span class="room">${room === "main" ? "Main floor" : "Bedroom"}
          <span class="rval">${this._temp(temps[room])}</span> ${this._roomStatus(rooms?.[room])}</span>`)}
    </div>`;
  }

  _thermostatReading(e, feedback) {
    if (feedback?.fresh && numericValue(feedback.temperature) !== null) return numericValue(feedback.temperature);
    const climate = this._state(e.climate);
    const age = Date.now() - Date.parse(climate?.last_reported ?? climate?.last_updated);
    const unit = climate?.attributes?.temperature_unit ?? this.hass.config?.unit_system?.temperature;
    if (this._available(e.climate) && unit === "°C" && age >= 0 && age < 600000) {
      return numericValue(climate.attributes.current_temperature);
    }
    return null;
  }

  _electricTimeline(e) {
    const profile = this._attr(e.tier, "profile");
    const blocks = this._attr(e.tier, "plan")?.[profile];
    if (!["weekday", "weekend"].includes(profile) || !Array.isArray(blocks)) return "";
    const parts = this._zoneTime({hour:"numeric", minute:"2-digit", hourCycle:"h23", numberingSystem:"latn"})
      .formatToParts(Date.now());
    const part = type => Number(parts.find(p => p.type === type)?.value);
    const position = (part("hour") + part("minute") / 60) / 24 * 100;
    return html`<div class="electric-track" aria-hidden="true" dir="ltr">
      ${blocks.map(([from, to, tier]) => html`<span class="${tier}" style="flex:${to-from}">
        <small>${from % 12 || 12}${from < 12 ? "a" : "p"}</small></span>`)}
      <i style="left:${position}%"></i>
    </div>`;
  }

  _electricTarget(e, [key, title, period, tier], editable) {
    const values = this._electricValues(e, key);
    const value = numericValue(this._state(e[key])?.state);
    const ready = values.includes(value);
    return html`<label class="electric-setting">
      <i class="dot ${tier}"></i>
      <span>${title}<small>${period}</small></span>
      <select aria-label=${`${title} heating target`} ?disabled=${!ready || !editable}
        @change=${ev => this._electricChange(e, key, value, ev.currentTarget)}>
        ${ready ? values.map(n => html`<option value=${n} .selected=${n === value}>${n} °C</option>`)
          : html`<option>—</option>`}
      </select>
    </label>`;
  }

  _renderElectric(e) {
    const device = this.hass.devices?.[e.electricDevice];
    const zone = (device?.name_by_user || device?.name || "").replace(/^Climado\s+/i, "");
    const {a, fresh, mode, enabled, canStart, change, timely} = this._electricReport(e);
    const on = enabled === "on";
    const report = !fresh ? null : a.hvac_mode === "off" ? "off" : a.hvac_action;
    const heating = report === "heating";
    const activity = {heating:"Heating", idle:"Idle", fan:"Fan", off:"Off"}[report] || "No activity report";
    const tier = timely && this._available(e.tier) && this._attr(e.tier, "tier_id");
    const price = tier && this._attr(e.tier, "electricity_price");
    const amount = price?.status === "ready" ? numericValue(price.per_kwh) : null;
    const target = timely ? numericValue(a.planned_target) : null;
    const next = timely ? numericValue(change.target) : null;
    const warnings = {
      unavailable: "Climado is unavailable.",
      thermostat_unavailable: "Ecobee is unavailable. The last target may still apply.",
      stale: "Ecobee readings are stale. Waiting for a fresh report.",
      thermostat_changed: "Thermostat identity changed. Check the zone setup.",
      unsupported: "Check that the Ecobee supports Heat and these Celsius targets.",
      invalid_reading: "Waiting for valid Ecobee temperatures.",
      workday_unknown: "Workday sensor unavailable. No new peak target will be sent.",
      manual_hold: "Ecobee hold or preset takes priority over the schedule.",
      thermostat_off: "Ecobee is off. Climado will leave it off.",
      vacation: "Ecobee vacation is active. The schedule will wait.",
      waiting: "Waiting for Ecobee to confirm the new target.",
      releasing: "Waiting for Ecobee to resume its program.",
      check_thermostat: a.command_error || "Check the Ecobee before enabling the schedule.",
    };
    const message = warnings[mode] || (!timely ? "Waiting for the current schedule." :
      !tier ? "Workday sensor unavailable. Today’s rate is unknown." : "");
    const status = !["on", "off"].includes(enabled) ? "Control unavailable" :
      !on ? (a.hold_owned || a.command_pending ? "Off · Release pending" : "Off · Ecobee in control") :
      mode === "scheduled" && timely ? "On · Following targets" :
      mode === "waiting" ? "On · Waiting for Ecobee" : "On · Paused";
    const edit = fresh && !this._targetBusy && !a.command_pending;
    return html`<ha-card class="electric">
      <div class="head">
        <ha-icon icon="mdi:radiator"></ha-icon>
        ${zone ? html`<strong class="zone">${zone}</strong>` : ""}
        <div class="mode">Electric heat</div>
        <time>${this._fmt(Date.now())}</time>
      </div>
      <div class="measures">
        <div><div class="rlbl">Room</div><span class="rval">${this._temp(fresh ? a.room_temperature : null)}</span></div>
        <div class="temps"><div class="tlabel">Ecobee target</div>
          <div class="target">${this._temp(fresh && a.hvac_mode === "heat" ? a.thermostat_target : null)}</div></div>
      </div>
      <div class="equipment-status">
        ${fresh ? html`<span class="activity ${heating ? "hot" : ""}">
          <ha-icon icon=${heating ? "mdi:radiator" : "mdi:thermometer"}></ha-icon>${activity}
        </span>` : ""}
        ${!fresh ? "No current Ecobee reading" : Date.now() - Date.parse(a.reported_at) < 15000
          ? "Just reported" : `Reported ${this._elapsed(a.reported_at)} ago`}
      </div>
      <div class="alerts" role="status">
        ${message ? html`<div class=${mode === "check_thermostat" ? "system-error" : "notice"}>${message}</div>` : ""}
        ${heating && tier === "on_peak" ? html`<div class="warning">Ecobee reports heating during peak.</div>` : ""}
        ${this._actionError ? html`<div class="system-error">${this._actionError}</div>` : ""}
      </div>
      <div class="electric-plan">
        <div class="electric-line">
          <strong><i class="dot ${tier || ""}"></i>ULO · ${TIERS[tier]?.name || "Rate unknown"}</strong>
          ${amount === null ? "" : html`<span title="Energy only · CAD">${(amount * 100).toFixed(1)}¢/kWh</span>`}
        </div>
        <div class="electric-line electric-now">
          <span>${on ? "Scheduled now" : "Plan preview"} <b>${this._temp(target)}</b></span>
          ${!timely ? "" : html`<span>${next === null ? "Recheck" : this._temp(next)} at ${this._fmt(change.at, true)}</span>`}
        </div>
        ${timely ? this._electricTimeline(e) : ""}
      </div>
      <div class="electric-line electric-control">
        <span><strong>Electric schedule</strong><small>${status}</small></span>
        <button class="electric-toggle" type="button" role="switch" aria-label="Electric schedule" aria-checked=${on}
          ?disabled=${this._targetBusy || !(on || (enabled === "off" && canStart))}
          @click=${() => this._electricChange(e, "enable", enabled)}><span></span></button>
      </div>
      <details class="electric-targets">
        <summary>Heating targets<span class="summary-value">${this._attr(e.tier, "profile")
          ? this._profileLabel(this._attr(e.tier, "profile")) : ""}</span></summary>
        ${ELECTRIC_TARGETS.map(row => this._electricTarget(e, row, edit))}
        <div class="control-note">Ecobee can still heat during peak. Room temperature can fall below the target.</div>
        <div class="control-note">Times use Home Assistant’s time zone. Rates cover electricity only, in CAD.</div>
      </details>
    </ha-card>`;
  }

  _rateSummary(e, tier, tierId, plan) {
    const available = this._available(e.tier);
    const price = available && this._attr(e.tier, "electricity_price");
    const value = price?.status === "ready" ? numericValue(price.per_kwh) : null;
    const next = available && this._attr(e.tier, "next_rate_change");
    const label = TIERS[next?.tier_id]?.name || next?.label;
    return html`<span class="rate-summary">
      <span><i class="dot" style="background:${TIERS[tierId]?.color || "var(--secondary-text-color)"}"></i>
        ${available && tier ? `${plan} · ${TIERS[tierId]?.name || tier}` : "Rate tier unavailable"}</span>
      <strong>${value === null ? "Price unavailable" : `${(value * 100).toFixed(1)}¢/kWh`}</strong>
      ${label && Number.isFinite(Date.parse(next.at)) ? html`<span class="rate-next">${label} at ${this._fmt(next.at, true)}</span>` : ""}
    </span>`;
  }


  _tierId(e, name) {
    // Prefer the backend's canonical tier_id (v0.3.5+); fall back to matching
    // the display-name prefix ("Ultra-low overnight" -> "Ultra-low").
    const id = this._state(e.tier)?.attributes?.tier_id;
    if (id && TIERS[id]) return id;
    const hit = Object.entries(TIERS).find(([, t]) => name && name.startsWith(t.name));
    return hit ? hit[0] : name;
  }

  _duration(minutes) {
    if (!Number.isFinite(minutes) || minutes < 0) return "—";
    const hours = Math.floor(minutes / 60);
    const rest = minutes % 60;
    return [hours ? `${hours} h` : "", rest || !hours ? `${rest} min` : ""].filter(Boolean).join(" ");
  }

  _tripDefaults(e) {
    const hvac = this._attr(e.effective_mode, "hvac_mode");
    const heat = hvac === "heat";
    const target = heat ? e.heat_prearrival : hvac === "cool" ? e.prearrival_target : null;
    const temp = numericValue(this._state(target)?.state);
    const lead = numericValue(this._state(e.prearrival_lead_minutes)?.state);
    const summary = [temp !== null ? this._temp(temp) : "", lead !== null ? this._duration(lead) : ""]
      .filter(Boolean).join(" · ");
    return {heat, temp, lead, summary};
  }

  _canHeadHome(e) {
    const a = key => this._attr(e.effective_mode, key);
    const lead = this._tripDefaults(e).lead;
    return this.hass.connected !== false && !this._tripPending && !this._targetBusy
      && this._callable(e.prearrival) && this._available(e.effective_mode)
      && ["away", "vacation"].includes(this._state(e.effective_mode)?.state)
      && this._available(e.enable) && this._state(e.enable).state === "on"
      && (!e.prearrival_lead_minutes || (lead !== null && lead > 0))
      && !a("prearrival_active") && !a("windows_open") && !a("windows_restoring")
      && !a("auto_fuel")?.phase && !a("system_control")?.pending && !this._systemBusy;
  }

  _canChangeTrip(e, action, until) {
    const a = key => this._attr(e.effective_mode, key);
    const system = this._systemState(e);
    const start = Date.parse(a("prearrival_started_at"));
    const end = Date.parse(until);
    const services = this.hass.services?.climado;
    if (!system?.entry_id || this.hass.connected === false || this._tripPending
        || a("prearrival_active") !== true || a("prearrival_until") !== until
        || !(start < end && Date.now() < end)) return false;
    if (action === "cancel") return !!services?.clear_pre_arrival;
    return !!(action === "extend" && services?.extend_pre_arrival
      && end - start <= 330 * 60000 && this._state(e.effective_mode).state === "pre_arrival"
      && this._state(e.enable)?.state === "on" && !this._systemBusy
      && !system.pending && !system.error && !a("windows_open") && !a("windows_restoring")
      && !a("auto_fuel")?.phase && !a("thermostat_feedback")?.mode_disagreement);
  }

  _headingHome(e) {
    return this._tripAction(e, "start");
  }

  async _tripAction(e, action, until) {
    const live = this._entities();
    if (e.effective_mode !== live.effective_mode || e.entry_id !== live.entry_id) return;
    const start = action === "start";
    if (start ? e.prearrival !== live.prearrival || !this._canHeadHome(live)
              : !this._canChangeTrip(live, action, until)) return;
    const request = this._tripPending = {
      action, until, entity: e.effective_mode, entry: e.entry_id, sent: Date.now(),
    };
    this._tripError = null;
    try {
      if (start) {
        await this.hass.callService("button", "press", {entity_id: live.prearrival});
      } else {
        const service = action === "extend" ? "extend_pre_arrival" : "clear_pre_arrival";
        await this.hass.callService("climado", service, {entry_id: live.entry_id, expected_until: until});
      }
      // Wait for HA's state, including when the websocket response comes first.
      this._syncTrip(this._entities());
    } catch (err) {
      if (this._tripPending === request) {
        this._tripPending = null;
        this._tripError = err?.message || "Home Assistant could not update Heading Home";
      }
    }
  }

  _syncTrip(e) {
    const request = this._tripPending;
    if (!request) return;
    const a = key => this._attr(e.effective_mode, key);
    if (request.entity !== e.effective_mode || request.entry !== e.entry_id) {
      this._tripPending = null;
      return;
    }
    const changed = request.action === "start"
      ? a("prearrival_active") === true || !["away", "vacation"].includes(this._state(e.effective_mode)?.state)
      : a("prearrival_until") !== request.until;
    if (changed && this._available(e.effective_mode)) {
      this._tripPending = null;
    } else if (Date.now() - request.sent >= 30000) {
      this._tripPending = null;
      this._tripError = "No confirmation for Heading Home. Check the current trip before trying again.";
    }
  }

  _tripResult(result, mode, target) {
    const at = Date.parse(result?.at);
    if (!Number.isFinite(at) || Date.now() - at >= 60 * 60000) return "";
    const label = {expired: "Heading Home expired", cancelled: "Heading Home cancelled",
      arrived: "Arrival detected", interrupted: "Heading Home ended"}[result.reason];
    if (!label) return "";
    const active = ["home", "sleep", "away", "vacation"].includes(mode);
    const next = active ? ` Now ${this._humanMode(mode)}${target != null ? ` · ${this._temp(target)}` : ""}.` : "";
    return html`<div class="trip-result" role="status">${label} at ${this._fmt(at)}.${next}</div>`;
  }

  _renderTrip(e, mode, target) {
    const a = key => this._attr(e.effective_mode, key);
    const {heat, lead, summary} = this._tripDefaults(e);
    const active = a("prearrival_active") === true;
    const until = a("prearrival_until");
    const start = Date.parse(a("prearrival_started_at"));
    const end = Date.parse(until);
    const now = Date.now();
    const action = heat ? "preheat" : a("hvac_mode") === "cool" ? "pre-cool" : "trip";
    const waiting = this._tripPending;
    const status = waiting ? html`<div class="control-note" role="status">Waiting for Heading Home confirmation…</div>` : "";
    if (!active) {
      const result = this._tripResult(a("prearrival_result"), mode, target);
      if (!["away", "vacation"].includes(mode)) return html`${result}${status}`;
      const ready = this._canHeadHome(e);
      const hasDuration = lead !== null && lead > 0;
      const preview = hasDuration ? this._fmt(now + lead * 60000, true) : "";
      return html`<section class="trip trip-start" aria-label="Heading Home">
        ${result}
        <button class="action start-trip" ?disabled=${!ready} aria-label="Heading home"
          aria-describedby="trip-preview" @click=${() => this._headingHome(e)}>
          <ha-icon icon="mdi:home-clock"></ha-icon>
          <span>Heading home${summary ? ` · ${summary}` : ""}</span>
        </button>
        <div class="trip-copy" id="trip-preview">${lead === 0
          ? "Choose a duration in Heading Home settings first."
          : !ready && !waiting ? "Heading Home is currently unavailable."
          : a("presence_configured") === false ? "Without presence sensors, Auto resumes immediately."
          : this._state(e.presence)?.state === "occupied" ? "Someone is already home. Auto will resume immediately."
          : `${heat ? "Preheat" : "Pre-cool"} until arrival${preview ? ` or ${preview}` : ""}.${mode === "vacation" ? " This ends Vacation." : ""}`}</div>
        ${status}
      </section>`;
    }
    const left = Math.ceil((end - now) / 60000);
    const remaining = !Number.isFinite(left) ? "Time unavailable" : left <= 0 ? "Ending…"
      : `${this._duration(left)} left`;
    const progress = start < end ? Math.max(0, Math.min(100, 100 * (now - start) / (end - start))) : null;
    const away = numericValue(a("prearrival_away_target"));
    const cap = end - start > 330 * 60000;
    const time = this._fmt(end, true);
    const focus = mode === "pre_arrival";
    const desc = !Number.isFinite(end) ? "Waiting for a valid trip deadline."
      : left <= 0 ? "Time is up. Waiting for Home Assistant to report the next mode."
      : !focus ? `Timer ends at ${time}. The current mode takes priority.`
      : away !== null ? `If still away at ${time}, the target returns to ${this._temp(away)}.`
      : `Ends on arrival or at ${time}. Climado then follows your current settings.`;
    return html`<section class="trip trip-active" aria-label="Heading home is active">
      <div class="trip-head"><strong><ha-icon icon="mdi:home-clock"></ha-icon>Heading home</strong>
        <span class="countdown" role="timer">${remaining}</span></div>
      ${progress === null ? "" : html`<progress max="100" .value=${progress} aria-label="Heading Home time elapsed"></progress>
        <div class="trip-ends"><span>${this._fmt(start, true)}</span><span>${time}</span></div>`}
      <div class="trip-copy">${desc}</div>
      <div class="row">
        <button class="action extend-trip" ?disabled=${!this._canChangeTrip(e, "extend", until)}
          @click=${() => this._tripAction(e, "extend", until)}>${cap ? "6 h limit" : "+30 min"}</button>
        <button class="action ghost end-trip" ?disabled=${!this._canChangeTrip(e, "cancel", until)}
          @click=${() => this._tripAction(e, "cancel", until)}>End ${action}</button>
      </div>
      ${status}
    </section>`;
  }

  _renderTripSettings(e) {
    const settings = [["heat_prearrival", "Heating target"], ["prearrival_target", "Cooling target"],
      ["prearrival_lead_minutes", "Duration"]].filter(([key]) => e[key]);
    if (!settings.length) return "";
    const {summary} = this._tripDefaults(e);
    return html`<details class="trip-settings">
      <summary><span>Heading Home settings</span><span class="summary-value">${summary}</span></summary>
      <div class="trip-inputs">${settings.map(([key, label]) => {
        const entity = e[key];
        const [min, max, step] = this._numberLimits(entity, key);
        const value = numericValue(this._state(entity)?.state);
        const count = Math.floor((max - min) / step) + 1;
        const options = count > 0 && count <= 100 ? Array.from({length: count}, (_, i) => min + step * i) : [];
        const duration = key === "prearrival_lead_minutes";
        return html`<label>${label}
          <select aria-label=${`${label} for future trips`}
            ?disabled=${!this._available(entity) || !options.length || this._targetBusy || !!this._tripPending}
            @change=${event => this._setHeatingTarget(entity, event.currentTarget, key)}>
            ${options.includes(value) ? "" : html`<option value="" selected disabled>Unavailable</option>`}
            ${options.map(v => html`<option value=${String(v)} .selected=${v === value}>
              ${duration ? (v === 0 ? "Off" : this._duration(v)) : `${v} °C`}</option>`)}
          </select>
        </label>`;
      })}</div>
      <div class="control-note">${this._attr(e.effective_mode, "prearrival_active")
        ? "Changes apply to the next trip. This trip keeps its original target and timer."
        : "Duration applies to both heating and cooling. Start from Away or Vacation."}</div>
    </details>`;
  }


  _rateProfile(e) {
    const profile = this._state(e.tier)?.attributes?.profile;
    return profile === "weekend" ? "weekend" : "weekday";
  }

  _profileLabel(profile) {
    return profile === "weekend" ? "Weekend / holiday" : "Weekday";
  }

  _round(v) {
    const n = Number(v);
    return Number.isFinite(n) ? Math.round(n * 10) / 10 : v;
  }

  _temp(v) {
    const n = numericValue(v);
    return n === null ? "—" : `${this._round(n)}°`;
  }

  _humanMode(m) {
    return (
      {
        pre_arrival: "Heading home",
        manual_hold: "Manual hold",
        thermostat_preset: "Thermostat preset",
        sleep: "Sleep",
        away: "Away",
        home: "Home",
        vacation: "Vacation",
        disabled: "Control disabled",
        unavailable: "Unavailable",
        inactive: "Inactive",
        windows_open: "Windows open",
      }[m] || (m || "").replace(/_/g, " ")
    );
  }

  _renderSystemControls(e) {
    const system = this._systemState(e);
    if (!system?.entry_id || !this.hass.services?.climado?.set_system_mode) return html``;
    const heating = system.hvac_mode === "heat";
    const automatic = this._attr(e.effective_mode, "auto_fuel");
    const source = automatic?.enabled ? "auto" : this._attr(e.effective_mode, "windows_restoring") === true
      ? null : heating ? system.heat_source : this._heatSource;
    const autoReady = !!this.hass.services?.climado?.set_fuel_automation && !this._systemBusy
      && (automatic?.enabled || (this._attr(e.effective_mode, "electricity_plan") !== "TOU" && heating && !system.pending && system.source_available
        && !system.error && !automatic?.error
        && !this._attr(e.effective_mode, "windows_open") && !this._attr(e.effective_mode, "windows_restoring")));
    const sourceReady = this._canChooseHeatSource(system);
    return html`<section class="system-controls" aria-label="System controls">
      <div class="system-label">System mode</div>
      <div class="segments" role="group" aria-label="System mode">
        ${[["off", "Off", "mdi:power"], ["cool", "Cool", "mdi:snowflake"], ["heat", "Heat", "mdi:fire"]].map(([value, label, icon]) => html`
          <button class="segment ${system.hvac_mode === value ? "selected" : ""}"
            aria-label=${`System ${label}`} aria-pressed=${system.hvac_mode === value}
            ?disabled=${!this._canSetSystem(system, value)}
            title=${value === "heat" ? `Start heating with ${this._fuelLabel(this._heatSource)}` : label}
            @click=${() => this._setSystemMode(e, value)}>
            <ha-icon .icon=${icon}></ha-icon><span>${label}</span>
          </button>`)}
      </div>
      <div class="system-label">${heating ? "Heating source" : "Next heating source"}</div>
      <div class="segments" role="group" aria-label="Heating source">
        ${[["heat_pump", "Heat pump", "mdi:heat-pump"], ["gas", "Gas furnace", "mdi:fire"], ["auto", "Automatic", "mdi:auto-mode"]].map(([value, label, icon]) => html`
          <button class="segment ${source === value ? "selected" : ""}"
            aria-label=${`Heating source ${label}`} aria-pressed=${source === value}
            ?disabled=${value === "auto" ? !autoReady : !sourceReady}
            title=${value === "auto" ? !this.hass.services?.climado?.set_fuel_automation ? "Automatic fuel selection is not available" : automatic?.enabled ? "Disable automatic fuel selection" : "Enable ULO fuel control" : label}
            @click=${() => value === "auto" ? this._toggleFuelAutomation(e) : this._chooseHeatSource(e, value)}>
            <ha-icon .icon=${icon}></ha-icon><span>${label}</span>
          </button>`)}
      </div>
      ${!system.source_available ? html`<div class="control-note">Heating source unavailable</div>` : ""}
      ${automatic?.enabled && !automatic.error && !automatic.missing_report && automatic.reason === "Keeping current heating source"
        ? html`<div class="control-note">${automatic.reason}${automatic.outdoor_c != null ? ` · Outside ${this._temp(automatic.outdoor_c)}` : ""}</div>` : ""}
      ${system.blocked_reason && !system.pending && !system.error && system.hvac_mode !== "off"
        ? html`<div class="control-note">${system.blocked_reason}</div>` : ""}
    </section>`;
  }

  _feedbackWarning(feedback) {
    return feedback && (!feedback.fresh || feedback.mode_disagreement || feedback.refresh_error
      || feedback.local_status === "unavailable_or_stale");
  }

  _renderSystemStatus(e, system, automatic, feedback) {
    const status = system && this._systemStatus(system);
    const request = this._systemBusy || system?.pending || system?.request;
    const urgent = this._systemBusy || system?.pending || system?.error || system?.can_abandon || automatic?.phase;
    const needsOff = urgent && this._canSetSystem(system, "off");
    const caution = automatic?.enabled && automatic.reason && !automatic.error && !automatic.missing_report
      && automatic.reason !== "Keeping current heating source";
    return html`
      ${this._feedbackWarning(feedback) ? html`<div class="feedback-note warning">${this._feedbackNote(feedback)}</div>` : ""}
      ${feedback?.mode_disagreement ? html`<div class="warning">Local and cloud modes differ; comfort commands paused</div>` : ""}
      ${feedback?.refresh_error ? html`<div class="warning">Status refresh delayed; no equipment command repeated</div>` : ""}
      ${status && (request || system.hvac_mode === "off" || system.error || /unavailable|stale/i.test(status))
        ? html`<div class="notice" role="status">${status}</div>` : ""}
      ${automatic?.missing_report ? html`<div class="warning">${automatic.missing_report} · ${automatic.waiting_seconds}s${automatic.comfort_fallback ? " · Comfort fallback available" : ""}</div>` : ""}
      ${caution && automatic.reason !== status ? html`<div class="notice">${automatic.reason}</div>` : ""}
      ${automatic?.phase ? html`<div class="warning">Turning off Automatic now can leave heating off. Verify the thermostat before restarting.</div>` : ""}
      ${system?.can_abandon ? html`<div class="warning">Choose Off to cancel the failed window restoration.</div>` : ""}
      ${needsOff ? html`<button class="action ghost stop-now" @click=${() => this._setSystemMode(e, "off")}>
        <ha-icon icon="mdi:power"></ha-icon>${system.can_abandon ? "Off · Cancel restoration" : "Turn system off"}</button>` : ""}
      ${!automatic?.enabled && (automatic?.error || system?.error) && this.hass.services?.climado?.recover_fuel_automation ? html`
        <button class="action ghost recover-fuel" ?disabled=${this._systemBusy || !automatic?.recovery_ready}
          title=${automatic?.recovery_blocked_reason || "Validate current reports and restore Automatic"}
          @click=${() => this._recoverFuelAutomation(e)}>
          <ha-icon icon="mdi:check-circle-outline"></ha-icon><span>Acknowledge and restore Automatic</span>
        </button>
        ${automatic?.recovery_blocked_reason ? html`<div class="control-note">${automatic.recovery_blocked_reason}</div>` : ""}
      ` : ""}
    `;
  }

  _renderEquipment(e, system, automatic, feedback) {
    const a = key => this._attr(e.effective_mode, key);
    const mode = feedback?.fresh && feedback.hvac_mode || system?.hvac_mode || a("hvac_mode");
    const local = feedback?.source === "local" && feedback.fresh;
    const stale = feedback?.fresh === false || this.hass.connected === false;
    const action = stale ? null : local ? feedback.hvac_action : a("hvac_action");
    const auto = automatic?.enabled;
    const fuel = source => ["gas", "heat_pump"].includes(source);
    const source = system ? system.heat_source : a("selected_source");
    const heat = mode === "heat";
    const locked = system?.pending || system?.source_available === false || feedback?.mode_disagreement || stale;
    const confirmed = heat && !locked && fuel(source);
    // A local HomeKit heating report alone cannot identify the active fuel.
    // Use cloud stages only when fresh and consistent with the local action.
    const running = a("running_source");
    const cloudAge = Date.now() - Date.parse(a("thermostat_updated_at"));
    const evidence = !stale && !feedback?.mode_disagreement && a("hvac_action") === "heating"
      && (!local || (cloudAge >= 0 && cloudAge < 600000)) && action === "heating"
      && (fuel(running) || running === "mixed");
    const activity = evidence ? `${this._fuelLabel(running)} running` : this._hvacInfo(action).label;
    const policy = auto ? "Automatic" : "Manual";
    let choice = "";
    if (a("windows_open") || a("windows_restoring")) {
      choice = `${auto ? "Automatic paused · " : ""}${a("windows_restoring") ? "Restoring after windows pause" : "Windows open"}`;
    } else if (automatic?.phase) {
      choice = fuel(automatic.target) ? `Switching to ${this._fuelLabel(automatic.target)}` : "Changing heating source";
    } else if (mode === "off") {
      choice = auto ? "Automatic paused · System off" : "System off";
    } else if (confirmed) {
      choice = evidence && source === running ? `Selected · ${policy}` : `${this._fuelLabel(source)} selected · ${policy}`;
    } else if (heat || auto) {
      choice = `Source unconfirmed · ${auto ? policy : "Manual fuel"}`;
    } else if (mode === "cool") {
      choice = "Cool selected";
    }
    const icon = ({heating: "mdi:fire", cooling: "mdi:snowflake", fan: "mdi:fan",
      idle: "mdi:pause-circle-outline", off: "mdi:power"})[action] || "mdi:help-circle-outline";
    return html`<div class="equipment-status ${auto ? "automatic-source" : ""}" role="status">
      <span class="activity ${action === "heating" ? "hot" : action === "cooling" ? "cold" : ""}">
        <ha-icon .icon=${icon}></ha-icon><span>${activity}</span>
      </span>
      ${choice ? html`<span class="source">${choice}</span>` : ""}
    </div>`;
  }


  _renderHeatingTargets(e) {
    const targets = [["heat_home", "Home"], ["heat_sleep", "Sleep"], ["heat_away", "Away"], ["heat_vacation", "Vacation"]].filter(([key]) => e[key]);
    if (!targets.length) return html``;
    const sleepEnabled = this._state(e.heat_sleep_enabled)?.state === "on";
    const mode = this._state(e.effective_mode)?.state;
    const heating = this._attr(e.effective_mode, "hvac_mode") === "heat";
    const waitingForGas = this._state(e.reason)?.state === "home/waiting-for-gas";
    const a = key => this._attr(e.effective_mode, key);
    const reported = numericValue(a("thermostat_target"));
    const desired = numericValue(a("desired_target"));
    const activeTarget = numericValue(this._state(e.target)?.state);
    const attributes = this._state(e.effective_mode)?.attributes || {};
    const applied = numericValue(a("applied_setpoint"));
    const hasEvidence = !("applied_setpoint" in attributes)
      || (applied !== null && reported !== null && Math.abs(applied - reported) < 0.3);
    const confirmed = hasEvidence && heating && !waitingForGas && !a("command_pending") && !a("command_error")
      && !a("target_limited") && !a("thermostat_feedback")?.mode_disagreement && !a("windows_open")
      && !a("windows_restoring") && !a("system_control")?.pending && !a("system_control")?.error
      && activeTarget !== null && reported !== null && Math.abs(activeTarget - reported) < 0.3;
    const activeKey = confirmed ? ({home: "heat_home", sleep: sleepEnabled ? "heat_sleep" : null,
      away: "heat_away", vacation: "heat_vacation"})[mode] : null;
    return html`<details class="heating-targets"><summary>Heating targets</summary>
      ${confirmed ? html`<div class="control-note" role="status">Active: ${this._humanMode(mode)} · ${this._temp(reported)}${mode === "sleep" && !sleepEnabled ? " · Ecobee" : ""}</div>`
        : heating ? html`<div class="control-note" role="status">Thermostat target · ${this._temp(reported)}</div>` : ""}
      ${heating && a("target_limited") ? html`<div class="control-note">Saved ${this._temp(desired)} · Thermostat limit ${this._temp(activeTarget)}</div>` : ""}
      <div class="target-inputs">${targets.map(([key, label]) => html`<label>${label} (°C)${key === activeKey && key !== this._editingTarget && !this._targetBusy && numericValue(this._state(e[key])?.state) === activeTarget ? " · Active" : key === "heat_sleep" && !sleepEnabled ? " · Saved only" : ""}
        <input type="number" aria-label=${`Heating ${label} target`} .value=${this._available(e[key]) ? this._state(e[key]).state : ""}
          min=${this._attr(e[key], "min") ?? 10} max=${this._attr(e[key], "max") ?? 28} step=${this._attr(e[key], "step") ?? .5}
          @input=${() => { this._editingTarget = key; }}
          @blur=${() => { if (this._editingTarget === key) this._editingTarget = null; }}
          ?disabled=${!this._available(e[key]) || this._targetBusy} @change=${event => this._setHeatingTarget(e[key], event.target, key)}>
      </label>`)}</div>
      ${e.heat_sleep_enabled ? html`<label class="sleep-target-toggle">
        <ha-switch aria-label="Use Climado Sleep target" .checked=${sleepEnabled}
          .disabled=${!this._available(e.heat_sleep_enabled) || this._targetBusy}
          @change=${event => this._setSleepTargetEnabled(e.heat_sleep_enabled, event.currentTarget)}></ha-switch>
        <span>Use Climado Sleep target</span>
      </label>` : ""}
      <div class="control-note">${sleepEnabled ? "Sleep: Climado temperature hold · Ecobee sensor selection" : "Sleep: Ecobee comfort setting"}</div>
    </details>`;
  }

  _fuelLabel(source) {
    return ({ heat_pump: "Heat pump", gas: "Gas furnace", mixed: "Multiple sources",
      cooling: "Cooling", fan: "Fan only", idle: "Idle", off: "Off", unknown: "Unknown" })[source] || "Unknown";
  }

  _roomStatus(reading) {
    if (!reading || reading.status === "ready" || reading.status === "not_configured") return "";
    const label = ({
      stale: "Stale reading", future_report: "Check sensor clock",
      unsupported_unit: "Celsius required", invalid: "Invalid reading",
    })[reading.status] || "Unavailable";
    return html`<span class="room-status">${label}</span>`;
  }

  _renderFuelAdvisory(data) {
    if (!data || (data.status === "disabled" && !data.setup)) return "";
    const disabled = data.status === "disabled";
    const assessment = disabled ? data.setup : data;
    const labels = {
      outdoor_temp_sensor: "outdoor sensor", prices_consistent: "matching price basis",
      electricity_prices: "electricity prices", electricity_valid_from: "electricity start date",
      electricity_valid_until: "electricity end date", electricity_source: "electricity price source",
      gas_blocks: "gas prices", gas_valid_from: "gas start date", gas_valid_until: "gas end date",
      gas_source: "gas price source", gas_kwh_per_m3: "gas energy conversion",
      furnace_efficiency: "furnace efficiency", furnace_aux_kwh_per_heat_kwh: "blower electricity",
      cop_points: "heat-pump performance table", cop_source: "performance data source",
    };
    const reasons = {
      outdoor_unavailable: "Outdoor sensor unavailable", outdoor_stale: "Outdoor reading is stale",
      outdoor_unit: "Outdoor sensor must report Celsius", electricity_tariff_expired: "Electricity prices outside their valid dates",
      gas_tariff_expired: "Gas prices outside their valid dates", outside_cop_range: "Outside the performance table temperature range",
      rate_plan_mismatch: "Heating cost estimates are configured for ULO",
      invalid_inputs: "Cost inputs need attention",
    };
    if (disabled || data.status !== "ready") {
      const missing = assessment.reason === "missing_inputs" ? assessment.missing_inputs || [] : [];
      const message = assessment.status === "ready" ? "Inputs valid; cost advice disabled"
        : missing.length ? "Missing inputs"
        : reasons[assessment.reason] || "Cost estimate unavailable";
      if (disabled) {
        return html`<details class="fuel-advisory fuel-setup">
          <summary>Heating cost setup</summary>
          <div class="control-note">${message}</div>
          ${missing.length ? html`<ul>${missing.map(key => html`<li>${labels[key] || key}</li>`)}</ul>` : ""}
        </details>`;
      }
      const needed = missing.length ? `Needed: ${missing.map(key => labels[key] || key).join(", ")}` : message;
      return html`<section class="fuel-advisory"><div class="fuel-heading">Heating cost estimate</div><div class="control-note">${needed}</div></section>`;
    }
    const cost = value => numericValue(value) == null ? "—" : (Number(value) * 100).toFixed(2);
    const gas = data.furnace_per_kwh_min === data.furnace_per_kwh_max
      ? cost(data.furnace_per_kwh_min)
      : `${cost(data.furnace_per_kwh_min)}–${cost(data.furnace_per_kwh_max)}`;
    return html`<section class="fuel-advisory">
      <div class="fuel-heading">Heating cost estimate <span>Advisory only</span></div>
      <div class="fuel-costs"><div><span>Heat pump</span><strong>${cost(data.heat_pump_per_kwh)}</strong></div><div><span>Gas furnace</span><strong>${gas}</strong></div></div>
      <div class="control-note">CAD cents/kWh of delivered heat · Outside ${this._temp(data.outdoor_c)} · COP ${Number(data.estimated_cop).toFixed(2)}</div>
      <div class="fuel-result">${data.preferred_source ? `${this._fuelLabel(data.preferred_source)} estimated cheaper` : "Costs too close to favour a source"}</div>
      ${data.gas_usage_known === false ? html`<div class="control-note">Gas price range: billing-period usage unavailable</div>` : ""}
    </section>`;
  }

  _windowStatus(state, manual, automatic) {
    const names = state.open_names?.join(", ");
    const until = state.deadline ? this._fmt(state.deadline) : "";
    const labels = {
      monitoring: "Auto windows: all closed",
      not_configured: "Auto windows: no contacts selected",
      waiting_to_pause: `Auto windows: pause at ${until}`,
      paused: "Auto windows: heating and cooling paused",
      waiting_to_resume: manual
        ? `Auto windows: clears at ${until}; manual pause remains`
        : `Auto windows: resume at ${until}`,
      sensor_unavailable: automatic
        ? "Auto windows: contact unavailable; pause retained"
        : "Auto windows: contact unavailable",
    };
    return `${labels[state.status] || "Auto windows"}${names ? ` (${names})` : ""}`;
  }

  _humanReason(reason, heating = false) {
    if (!reason) return "Waiting for Climado to report its state";
    const map = {
      vacation: "Vacation setback",
      system_mode_unconfirmed: "Check thermostat mode and fuel before restarting",
      equipment_call_pending: "Waiting for an earlier thermostat request",
      thermostat_changed: "Thermostat registration changed. Check the device configuration.",
      native_vacation: "Ecobee vacation active · Climado control paused",
      manual_away: "Away (manual)",
      away: "Away — nobody home",
      pre_arrival: "Pre-cooling for your arrival",
      pre_arrival_heat: "Preheating for your arrival",
      heating_not_enabled: "Heating targets are not enabled",
      system_mode_pending: "Waiting for thermostat mode confirmation",
      fuel_transition: "Changing heating source",
      feedback_mode_mismatch: "Waiting for local and cloud modes to agree",
      thermostat_off: "Thermostat is off",
      windows_open: "Heating and cooling paused; fan unchanged",
      windows_restoring: "Restoring thermostat mode",
      thermostat_mode_changed: "Thermostat mode changed",
      unsupported_hvac_mode: "Thermostat mode unavailable or unsupported",
      unsupported_temperature_unit: "Heating requires Celsius thermostat units",
      manual_hold: "Respecting your manual change",
      thermostat_preset: "Following thermostat preset until the next Climado transition",
      manual_sleep: "Sleep (manual)",
      "home/waiting-for-gas": "Waiting for gas before raising the Home target",
      "night/ecobee-sleep": heating ? "Overnight bedroom comfort" : "Overnight — cooling the bedroom",
      "sleep/climado-target": "Sleep heating comfort",
      "night/fallback": "Overnight",
      disabled: "Climado is off",
    };
    if (map[reason]) return map[reason];
    if (reason.startsWith("home/")) {
      const r = reason.slice(5);
      if (r.startsWith("coast:")) return "Coasting through on-peak";
      if (r.startsWith("precool:")) return "Pre-cooling before on-peak";
      if (r.startsWith("tier:")) return "Home comfort";
    }
    return reason;
  }

  _hvacInfo(hvac) {
    const value = cleanValue(hvac);
    if (value === "cooling") return { label: "Cooling", active: true };
    if (value === "fan") return { label: "Fan only", active: false };
    if (value === "idle") return { label: "Idle", active: false };
    if (value === "heating") return { label: "Heating", active: true };
    return { label: value ? String(value).replace(/_/g, " ") : "Unknown", active: false };
  }

  _nextText(next) {
    if (!next || !next.at) return "";
    const when = new Date(next.at);
    if (Number.isNaN(when.getTime())) return `Next: ${next.label}`;
    const diffMs = when.getTime() - Date.now();
    const minutes = Math.max(0, Math.round(diffMs / 60000));
    const time = this._fmt(next.at);
    const relative =
      minutes < 1
        ? "now"
        : minutes < 90
          ? `in ${minutes} min`
          : `in ${Math.round(minutes / 60)} hr`;
    return `${next.label} ${relative} · ${time}`;
  }

  _zoneTime(options) {
    const zone = this.hass?.config?.time_zone;
    const key = JSON.stringify([zone, options]);
    this._formats ??= new Map();
    if (!this._formats.has(key)) {
      let format;
      try {
        format = new Intl.DateTimeFormat([], {...options, timeZone: zone});
      } catch {
        format = new Intl.DateTimeFormat([], options);
      }
      this._formats.set(key, format);
    }
    return this._formats.get(key);
  }

  _fmt(iso, showDay = false) {
    const when = new Date(iso);
    if (!Number.isFinite(when.getTime())) return "—";
    const format = this._zoneTime({hour: "numeric", minute: "2-digit"});
    if (showDay) {
      const date = this._zoneTime({year: "numeric", month: "numeric", day: "numeric"});
      if (date.format(when) !== date.format(Date.now())) {
        return `${this._zoneTime({weekday: "short"}).format(when)} ${format.format(when)}`;
      }
    }
    return format.format(when);
  }

  _grid(profile, label, editable = false) {
    const hours = editable ? this._draft[profile] : blocksToHours(this._backendPlan(this._entities())[profile]);
    const nowHour = Number(this._zoneTime({hour: "numeric", hourCycle: "h23", numberingSystem: "latn"}).format(Date.now()));
    return html`
      <div class="gwrap ${editable ? "editable" : ""}">
        <div class="glabel">${label}</div>
        <div class="bar">
          ${hours.map(
            (tier, h) => editable ? html`<button type="button"
              class="cell ${h === nowHour && profile === this._rateProfile(this._entities()) ? "now" : ""}"
              style="--tier:${TIERS[tier]?.color}"
              title="${h}:00 — ${TIERS[tier]?.name}"
              aria-label=${`${label} ${h}:00, ${TIERS[tier]?.name}, change tier`}
              @click=${() => this._paint(profile, h)}>
              ${String(h).padStart(2, "0")}<small>${({ultra_low:"ULO", off_peak:"Off", mid_peak:"Mid", on_peak:"On"})[tier]}</small>
            </button>` : html`<div
              class="cell ${h === nowHour ? "now" : ""}"
              style="background:${TIERS[tier]?.color}"
              title="${h}:00 — ${TIERS[tier]?.name}"
            ></div>`
          )}
        </div>
      </div>
    `;
  }

  static get styles() {
    return css`
      .heating-alert { display: flex; align-items: flex-start; gap: 8px; padding: 10px 0; border-top: 2px solid var(--warning-color, #b57600); font-size: 13px; overflow-wrap: anywhere; }
      .heating-alert ha-icon { flex: 0 0 24px; color: var(--warning-color, #b57600); }
      .target-inputs { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; margin: 10px 0; }
      .target-inputs label { display: flex; flex-direction: column; gap: 4px; font-size: 13px; min-width: 0; }
      .sleep-target-toggle { display: flex; align-items: center; gap: 10px; font-size: 14px; margin: 10px 0; }
      .sleep-target-toggle ha-switch { flex: 0 0 auto; }
      .system-controls { padding: 12px 0; border-top: 1px solid var(--divider-color); border-bottom: 1px solid var(--divider-color); }
      .system-label { font-size: 13px; font-weight: 600; margin: 0 0 6px; }
      .recover-fuel { width: 100%; box-sizing: border-box; margin-top: 8px; }
      .recover-fuel span { min-width: 0; overflow-wrap: anywhere; }
      .segments { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); margin-bottom: 12px; border: 1px solid var(--divider-color); border-radius: 6px; overflow: hidden; }
      .electricity-plan { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; margin-bottom: 14px; }
      .rate-segments { grid-template-columns: repeat(2, minmax(0, 1fr)); width: 132px; flex: 0 0 132px; margin: 0; }
      .rate-segments .segment { min-height: 38px; padding: 8px; }
      .energy-price { margin-inline-start: auto; font-size: 12px; color: var(--muted); }
      .segment { min-width: 0; min-height: 64px; border: 0; border-right: 1px solid var(--divider-color); border-radius: 0; padding: 8px 4px; background: var(--card-background-color, white); color: var(--primary-text-color); font: inherit; font-size: 13px; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 4px; cursor: pointer; }
      .segment:last-child { border-right: 0; }
      .segment ha-icon { --mdc-icon-size: 20px; width: 20px; height: 20px; }
      .segment span { overflow-wrap: anywhere; }
      .segment:disabled { cursor: default; color: var(--secondary-text-color); opacity: .65; }
      .segment.selected, .segment.selected:disabled { background: var(--accent); color: var(--surface); opacity: 1; }
      .segment:focus-visible { outline: 2px solid var(--primary-text-color); outline-offset: -3px; }
      .system-error { font-size: 13px; color: var(--error-color, #b71c1c); overflow-wrap: anywhere; margin-top: 6px; }
      .feedback-note { font-size: 12px; color: var(--secondary-text-color); overflow-wrap: anywhere; margin-top: 6px; }
      .fuel-advisory { border-top: 1px solid var(--divider-color); border-bottom: 1px solid var(--divider-color); padding: 12px 0; margin: 12px 0; overflow-wrap: anywhere; }
      .room-status { font-size: 12px; color: var(--secondary-text-color); overflow-wrap: anywhere; }
      .fuel-setup summary { cursor: pointer; font-weight: 600; }
      .fuel-setup ul { margin: 8px 0 0; padding-left: 20px; font-size: 13px; color: var(--secondary-text-color); }
      .fuel-heading { font-size: 14px; font-weight: 600; display: flex; flex-wrap: wrap; gap: 8px; justify-content: space-between; }
      .fuel-heading span { font-weight: 400; color: var(--secondary-text-color); }
      .fuel-costs { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; margin: 10px 0; }
      .fuel-costs > div { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
      .fuel-costs span { color: var(--secondary-text-color); font-size: 13px; }
      .fuel-costs strong { font-size: 18px; }
      .fuel-result { margin-top: 8px; font-size: 14px; }
      :host {
        display: block;
        container-type: inline-size;
        --surface: var(--card-background-color, white);
        --ink: var(--primary-text-color, #202529);
        --muted: var(--secondary-text-color, #536067);
        --line: var(--divider-color, #dbe1e4);
        --accent: color-mix(in srgb, #008ca8 61%, var(--ink));
        --tint: color-mix(in srgb, #00a4c3 10%, var(--surface));
        --subtle: color-mix(in srgb, var(--ink) 5%, var(--surface));
        --warm: color-mix(in srgb, #e07814 54%, var(--ink));
        --warm-bg: color-mix(in srgb, #f49732 11%, var(--surface));
      }
      *, *::before { box-sizing: border-box; }
      ha-card {
        display: block;
        color: var(--ink);
        background: var(--ha-card-background, var(--surface));
        padding: 16px 18px 6px;
        font-size: 14px;
        line-height: 1.4;
        font-variant-numeric: tabular-nums;
        overflow-wrap: anywhere;
      }
      .pad { padding: 16px; }
      .head, .equipment-status, .rooms, .trip-head, .trip-ends, .trip-head strong, .activity {
        display: flex; align-items: center; flex-wrap: wrap; gap: 6px;
      }
      ha-icon { --mdc-icon-size: 19px; display: inline-flex; align-items: center; justify-content: center; }
      .head { font-size: 16px; line-height: 1.25; gap: 7px; }
      .head ha-icon { color: var(--accent); }
      .head time { margin-inline-start: auto; color: var(--muted); font-size: 13px; }
      .mode { font-weight: 600; }
      .zone + .mode { color: var(--muted); font-size: 14px; font-weight: 500; border-inline-start: 1px solid var(--line); padding-inline-start: 8px; }
      .measures { display: grid; grid-template-columns: repeat(2,minmax(0,1fr)); text-align: center; margin: 18px 0 7px; }
      .temps { border-inline-start: 1px solid var(--line); }
      .rlbl, .tlabel, .rooms, .reason, .control-note, .next, .trip-ends {
        color: var(--muted); font-size: 13px;
      }
      .measures .rval, .target {
        font-size: clamp(32px, 12cqi, 46px);
        font-weight: 550;
        display: block;
        line-height: 1.15;
        letter-spacing: -0.035em;
        margin-top: 2px;
      }
      .target { color: var(--accent); }
      .rooms, .equipment-status { justify-content: center; gap: 4px 12px; }
      .rooms:empty, .alerts:empty { display: none; }
      .room-status { display: inline-block; color: var(--warm); font-weight: 600; }
      .reason, .next { text-align: center; margin-block: 6px; }
      .control-note, .feedback-note { margin-block: 5px; }
      .equipment-status { color: var(--muted); margin: 11px 0; font-size: 13px; }
      .activity { padding: 5px 10px; border-radius: 20px; background: var(--subtle); font-weight: 550; color: var(--ink); }
      .activity ha-icon { --mdc-icon-size: 16px; }
      .electric .equipment-status { margin: 11px 0 16px; }
      .electric-plan { border-radius: 14px; padding: 13px 14px; background: var(--subtle); }
      .electric-line {
        display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap;
        gap: 3px 9px; font-size: 14px;
      }
      .electric-line strong { font-size: 15px; font-weight: 600; }
      .electric-now { color: var(--muted); margin-top: 6px; font-size: 13px; }
      .electric-now b { color: var(--ink); font-size: 15px; margin-inline-start: 3px; }
      .electric .dot { background: var(--muted); }
      .electric :is(.dot, .electric-track span).ultra_low { background: #118d95; }
      .electric :is(.dot, .electric-track span):is(.mid_peak, .off_peak) { background: #889ead; }
      .electric :is(.dot, .electric-track span).on_peak { background: #d77529; }
      .electric-track { display: flex; position: relative; margin: 15px 0 20px; height: 9px; }
      .electric-track span { position: relative; border-right: 1px solid var(--surface); }
      .electric-track span:first-child { border-radius: 4px 0 0 4px; }
      .electric-track span:nth-last-child(2) { border-radius: 0 4px 4px 0; border: none; }
      .electric-track small {
        position: absolute; left: 0; top: 13px; white-space: nowrap;
        transform: translateX(-50%); font-size: 11px; color: var(--muted);
      }
      .electric-track span:first-child small { transform: none; }
      .electric-track i {
        position: absolute; width: 11px; height: 17px; top: -4px; transform: translateX(-50%);
        border: 2px solid var(--surface); border-radius: 6px; background: var(--ink);
      }
      .electric-control { margin: 14px 0; }
      .electric-control small, .electric-setting small { display: block; color: var(--muted); font-size: 13px; margin-top: 2px; }
      .electric-toggle {
        padding: 6px 0 6px 8px; min-height: 44px; border: 0; cursor: pointer;
        background: transparent; border-radius: 22px; display: grid; place-items: center;
      }
      .electric-toggle span {
        display: flex; align-items: center; padding: 3px; width: 46px; height: 27px; border-radius: 20px;
        background: var(--muted);
      }
      .electric-toggle span::before { content: ""; width: 21px; height: 21px; border-radius: 50%; background: var(--surface); }
      .electric-toggle[aria-checked=true] span { background: var(--accent); justify-content: end; }
      .electric-toggle:disabled, .electric-setting select:disabled { opacity: .55; cursor: not-allowed; }
      .electric-setting {
        display: grid; grid-template-columns: auto minmax(0, 1fr) 90px; gap: 6px;
        align-items: center; padding-block: 6px; font-weight: 550;
      }
      .electric-setting small { font-weight: 400; }
      .electric-setting select {
        border: 1px solid var(--line); border-radius: 9px; height: 44px; padding: 6px;
        color: var(--ink); background: var(--surface); font: inherit; font-size: 16px;
      }
      .hot { background: var(--warm-bg); color: var(--warm); }
      .cold { background: var(--tint); color: var(--accent); }
      .alerts > * { margin: 7px 0; }
      .warning, .notice, .system-error, .heating-alert, .trip-result {
        font-size: 13px; line-height: 1.4; background: var(--subtle);
        border-radius: 8px; padding: 9px 11px; color: var(--ink);
      }
      .warning, .heating-alert { color: var(--warm); background: var(--warm-bg); border: none; }
      .system-error { border-inline-start: 3px solid var(--error-color, #c03727); background: color-mix(in srgb, #de3a29 9%, var(--surface)); }
      .trip-result { background: var(--tint); margin-block: 10px; }
      .trip .trip-result { background: transparent; margin: 0 0 9px; padding: 0; }
      .trip { padding: 14px; border-radius: 14px; margin: 13px 0; background: var(--tint); }
      .trip-head, .trip-ends { justify-content: space-between; }
      .trip-head strong { font-size: 16px; }
      .trip-head ha-icon, .countdown { color: var(--accent); }
      .countdown { font-weight: 600; }
      .trip-copy { font-size: 14px; margin: 10px 0; }
      .trip-start .trip-copy { margin-bottom: 0; font-size: 13px; text-align: center; }
      progress {
        display: block; width: 100%; height: 6px; appearance: none; border-radius: 10px;
        background: color-mix(in srgb, var(--accent) 18%, transparent);
        border: none; overflow: hidden; margin: 14px 0 5px;
      }
      progress::-webkit-progress-bar { background: transparent; }
      progress::-webkit-progress-value { border-radius: 10px; background: var(--accent); }
      progress::-moz-progress-bar { border-radius: 10px; background: var(--accent); }
      .modes { display: grid; grid-template-columns: repeat(5, minmax(0,1fr)); gap: 5px; margin: 13px 0; }
      .modebtn {
        display: flex; min-width: 0; flex-direction: column; align-items: center;
        justify-content: center; gap: 4px; min-height: 58px; padding: 7px 1px;
        border: 1px solid transparent; border-radius: 10px; background: var(--subtle);
        color: var(--ink); cursor: pointer; text-transform: capitalize; font: inherit; font-size: 13px;
      }
      .modebtn ha-icon { --mdc-icon-size: 20px; color: var(--muted); }
      .modebtn.sel { background: var(--tint); border-color: var(--accent); color: var(--accent); font-weight: 600; }
      .modebtn.sel ha-icon { color: currentColor; }
      .modebtn:disabled, .action:disabled { opacity: .56; cursor: not-allowed; }
      details { border-top: 1px solid var(--line); }
      details[open] { padding-bottom: 12px; }
      summary, .heating-targets summary {
        display: flex; align-items: center; gap: 10px; cursor: pointer;
        font-size: 14px; font-weight: 550; padding: 11px 0; min-height: 46px; list-style: none;
      }
      summary::-webkit-details-marker { display: none; }
      summary::before {
        content: ""; width: 8px; height: 8px; flex: none; border: solid var(--muted);
        border-width: 0 1.5px 1.5px 0; transform: rotate(-45deg); margin-inline: 1px 4px;
      }
      details[open] > summary::before { transform: rotate(45deg); }
      .summary-value { color: var(--muted); font-weight: 400; margin-inline-start: auto; font-size: 13px; text-align: end; }
      .section-body { display: grid; gap: 9px; grid-template-columns: minmax(0,1fr); }
      .section-body .control-note { margin: 0; }
      .trip-inputs { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(118px,100%), 1fr)); gap: 9px; margin: 4px 0 10px; }
      .trip-inputs label { font-size: 13px; display: grid; gap: 4px; }
      .trip-inputs select, .target-inputs input {
        min-width: 0; width: 100%; background: var(--surface); color: var(--ink);
        height: 44px; border: 1px solid var(--line); border-radius: 8px; padding: 6px; font: inherit; font-size: 16px;
      }
      .rate-summary { display: flex; flex-wrap: wrap; flex: 1; justify-content: space-between; align-items: baseline; gap: 3px 6px; }
      .rate-summary strong { font-size: 15px; font-weight: 600; }
      .dot { display: inline-block; border-radius: 50%; width: 9px; height: 9px; margin-inline-end: 3px; }
      .rate-next { color: var(--muted); font-size: 13px; font-weight: 400; flex-basis: 100%; }
      .unsaved { font-size: 12px; color: var(--warm); }
      .switches label { min-height: 42px; }
      .resume, .stop-now, .start-trip { width: 100%; }
      :is(button, select, summary, input):focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }

      .row {
        display: flex;
        gap: 12px;
        align-items: center;
        flex-wrap: wrap;
      }
      .tgl {
        display: flex;
        align-items: center;
        gap: 8px;
        font-size: 0.9em;
      }
      .action {
        flex: 1;
        display: inline-flex;
        align-items: center;
        justify-content: center;
        gap: 8px;
        min-height: 44px;
        padding: 10px;
        border: none;
        border-radius: 10px;
        background: var(--primary-color);
        color: var(--text-primary-color, #fff);
        cursor: pointer;
        font-size: 0.9em;
      }
      .action ha-icon {
        --mdc-icon-size: 18px;
      }
      .action.ghost {
        background: var(--secondary-background-color);
        color: var(--primary-text-color);
      }
      .grid-title {
        display: flex;
        align-items: center;
        gap: 10px;
        flex-wrap: wrap;
        font-weight: 600;
        margin-top: 4px;
      }
      .grid-title .hint {
        font-weight: 400;
        color: var(--secondary-text-color);
        font-size: 0.8em;
      }
      .gwrap {
        display: flex;
        align-items: center;
        gap: 8px;
      }
      .glabel {
        width: 110px;
        font-size: 0.8em;
        color: var(--secondary-text-color);
      }
      .bar {
        display: grid;
        grid-template-columns: repeat(24, 1fr);
        flex: 1;
        height: 26px;
        min-height: 26px;
        border-radius: 6px;
        overflow: hidden;
      }
      .cell {
        border-right: 1px solid rgba(0, 0, 0, 0.12);
      }
      .gwrap.editable { align-items: stretch; flex-direction: column; }
      .gwrap.editable .glabel { width: auto; font-size: 13px; }
      .editable .bar { grid-template-columns: repeat(6,minmax(0,1fr)); height: auto; gap: 4px; overflow: visible; }
      .editable .cell {
        cursor: pointer; border: none; border-top: 5px solid var(--tier);
        background: var(--subtle); color: var(--ink); border-radius: 5px;
        min-height: 48px; min-width: 0; padding: 2px; font: inherit; font-size: 14px;
      }
      .editable .cell small { display: block; color: var(--muted); font-size: 11px; }
      .cell.now {
        box-shadow:
          inset 0 0 0 2px rgba(255, 255, 255, 0.85),
          inset 0 0 0 4px rgba(0, 0, 0, 0.45);
      }
      .legend {
        display: flex;
        gap: 12px;
        flex-wrap: wrap;
        font-size: 0.8em;
        color: var(--secondary-text-color);
      }
      .lg {
        display: flex;
        align-items: center;
        gap: 4px;
      }
      .lg i {
        width: 12px;
        height: 12px;
        border-radius: 3px;
        display: inline-block;
      }
      .action { background: var(--accent); color: var(--surface); font-family: inherit; font-weight: 550; font-size: 14px; min-width: 0; }
      .action.ghost { color: var(--accent); background: var(--surface); border: 1px solid color-mix(in srgb, var(--accent) 36%, var(--surface)); }
      .trip .row { gap: 8px; }
      .rate-segments .segment { min-height: 44px; }
      @container (max-width: 520px) {
        ha-card { padding: 14px 14px 5px; }
        .gwrap { align-items: stretch; flex-direction: column; gap: 5px; }
        .glabel { width: auto; }
        .row { gap: 8px; }
        .modebtn { font-size: 12px; }
      }
      @container (max-width: 359px) {
        .electric-plan { padding: 11px 9px; }
        .electric-track small { font-size: 10px; }
        .electric-track span:nth-last-child(2) small { transform: translateX(-41%); }
        ha-card { padding-inline: 11px; }
        summary, .heating-targets summary { gap: 7px; font-size: 13px; }
        .modes { gap: 3px; }
        .modebtn { font-size: 11px; }
        .trip { padding: 11px; }
        .trip .action { padding: 8px 4px; font-size: 13px; }
        .equipment-status { gap: 5px; font-size: 12px; }
        .segment { font-size: 12px; }
        .editable .bar { grid-template-columns: repeat(4,minmax(0,1fr)); }
      }
      @container (max-width: 408px) {
        .trip-inputs label:last-child:nth-child(odd) { grid-column: 1/-1; }
      }
    `;
  }
}

class ClimadoCardEditor extends LitElement {
  static get properties() {
    return { hass: {}, _config: {} };
  }

  setConfig(config) {
    this._config = config;
  }

  _schema() {
    const states = this.hass.states;
    const zones = Object.keys(states).filter(id => {
      const a = states[id].attributes || {};
      return (id.startsWith("select.") && (a.climado_key === "mode" ||
        (this.hass.entities?.[id]?.platform === "climado" && id.endsWith("_mode")))) ||
        (id.startsWith("sensor.") && a.zone_type === "electric_heat");
    });
    const entity = {name:"entity", selector:{entity:zones.length ? {include_entities:zones} :
      {filter:{domain:["select", "sensor"], integration:"climado"}}}};
    if (states[this._config.entity]?.attributes?.zone_type === "electric_heat") return [entity];
    return [
      entity,
      { name: "climate", selector: { entity: { domain: "climate" } } },
      { name: "rate_editor", selector: { boolean: {} } },
    ];
  }

  _valueChanged(ev) {
    this.dispatchEvent(
      new CustomEvent("config-changed", {
        detail: { config: ev.detail.value },
        bubbles: true,
        composed: true,
      })
    );
  }

  render() {
    if (!this.hass || !this._config) return html``;
    return html`<ha-form
      .hass=${this.hass}
      .data=${this._config}
      .schema=${this._schema()}
      .computeLabel=${(s) =>
        ({
          entity: "Climado zone",
          climate: "Thermostat (optional)",
          rate_editor: "Enable rate-plan editor",
        }[s.name] || s.name)}
      @value-changed=${this._valueChanged}
    ></ha-form>`;
  }
}

customElements.define("climado-card", ClimadoCard);
customElements.define("climado-card-editor", ClimadoCardEditor);

window.customCards = window.customCards || [];
window.customCards.push({
  type: "climado-card",
  name: "Climado Card",
  description: "Home comfort and electric heating schedules for Climado zones.",
  preview: true,
  documentation: "https://github.com/tvanbave/climado",
});

console.info("%c CLIMADO-CARD %c 0.4.0b15 ", "background:#1565c0;color:#fff", "");
