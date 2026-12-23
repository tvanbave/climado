/**
 * Climado Card (M3 draft)
 * Alarmo-style control surface + TOU/ULO colored rate grid for the Climado
 * integration.
 *
 * The card loads its bundled Lit module from the same Home Assistant path.
 * Keep both JavaScript files together when installing manually.
 *
 * Config:
 *   type: custom:climado-card
 *   entity: select.climado_main_floor_mode   # any Climado entity; siblings auto-discovered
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
  ...["heat_home", "heat_sleep", "heat_away", "heat_vacation", "heat_prearrival"].map(key => ["number", key, key]),
];

const MODES = ["auto", "home", "away", "sleep", "vacation"];
const MODE_ICON = {
  auto: "mdi:circle-slice-8",
  home: "mdi:home",
  away: "mdi:weather-night",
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
  if (clean === null) return null;
  const num = Number(clean);
  return Number.isFinite(num) ? num : null;
}

class ClimadoCard extends LitElement {
  static get properties() {
    return { hass: {}, _config: {}, _draft: { state: true }, _heatSource: { state: true }, _systemBusy: { state: true }, _systemError: { state: true }, _targetBusy: { state: true }, _editingTarget: { state: true }, _rateBusy: { state: true }, _rateError: { state: true }, _actionError: { state: true }, _saving: { state: true }, _saveError: { state: true } };
  }

  static getConfigElement() {
    return document.createElement("climado-card-editor");
  }

  static getStubConfig(hass) {
    const sel = Object.keys(hass.states).find(
      (e) => e.startsWith("select.") && e.includes("climado") && e.includes("mode")
    );
    return { entity: sel || "" };
  }

  setConfig(config) {
    if (!config.entity) throw new Error("Set 'entity' to a Climado entity");
    this._config = config;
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
    return 6;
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
    found.entry_id = this._attr(found.effective_mode, "system_control")?.entry_id;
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

  _renderElectricityPlan(e) {
    const price = this._attr(e.tier, "electricity_price");
    if (!e.electricity_plan && !price) return html``;
    const selected = this._state(e.electricity_plan)?.state || this._attr(e.tier, "electricity_plan");
    const value = price?.status === "ready" ? numericValue(price.per_kwh) : null;
    return html`<div class="electricity-plan">
      ${e.electricity_plan ? html`<div class="segments rate-segments" role="group" aria-label="Electricity plan">
        ${["ULO", "TOU"].map(plan => html`<button class="segment ${selected === plan ? "selected" : ""}"
          aria-label=${`Electricity plan ${plan}`} aria-pressed=${selected === plan}
          title=${plan === "ULO" ? "Ultra-low overnight" : "Time-of-use"}
          ?disabled=${!this._available(e.electricity_plan) || this._rateBusy || !!this._attr(e.effective_mode, "auto_fuel")?.phase}
          @click=${() => this._setElectricityPlan(e, plan)}>${plan}</button>`)}
      </div>` : ""}
      <div class="energy-price"><strong>${value === null ? "Unavailable" : `${(value * 100).toFixed(1)}¢/kWh`}</strong>
        <span>Energy only · CAD</span></div>
    </div>${this._rateError ? html`<div class="system-error" role="alert">${this._rateError}</div>` : ""}`;
  }

  async _setHeatingTarget(entity, input, role = this._attr(entity, "climado_key")) {
    if (this._targetBusy || !["heat_home", "heat_sleep", "heat_away", "heat_vacation", "heat_prearrival"].includes(role)
      || this._entities()[role] !== entity) return;
    const value = input.value.trim() === "" ? NaN : Number(input.value);
    const min = numericValue(this._attr(entity, "min")) ?? 10;
    const max = numericValue(this._attr(entity, "max")) ?? 28;
    const step = numericValue(this._attr(entity, "step")) ?? 0.5;
    const steps = (value - min) / step;
    if (!this._available(entity) || !Number.isFinite(value) || value < min || value > max
        || step <= 0 || Math.abs(steps - Math.round(steps)) > 1e-6) {
      input.value = this._state(entity)?.state || "";
      this._systemError = "Heating target is outside the supported range";
      return;
    }
    this._targetBusy = true;
    try {
      await this.hass.callService("number", "set_value", { entity_id: entity, value });
      this._systemError = null;
    } catch (err) {
      input.value = this._state(entity)?.state || "";
      this._systemError = err?.message || "Heating target could not be saved";
    } finally {
      // Lit remembers the last property it assigned. Explicitly restore the
      // observed value while HA has yet to publish a successful number write.
      if (this._entities()[role] === entity) input.value = this._state(entity)?.state || "";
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
    const e = this._entities();
    if (!e.mode) {
      return html`<ha-card
        ><div class="pad">Climado entity not found: ${this._config.entity}</div></ha-card
      >`;
    }
    const draftSource = this._syncDraft(e);

    const a = (k) => this._attr(e.effective_mode, k);
    const modeReady = this._available(e.mode);
    const effectiveReady = this._available(e.effective_mode);
    const controlsReady = modeReady && effectiveReady;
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
    const mainT = numericValue(a("main_temp"));
    const bedT = numericValue(a("bedroom_temp"));
    const roomReadings = a("room_readings");
    const feedback = a("thermostat_feedback");
    const localFeedback = feedback?.source === "local" && feedback.fresh;
    const hvac = cleanValue(localFeedback ? feedback.hvac_action : a("hvac_action"));
    const cooling = hvac === "cooling";
    const heating = (localFeedback ? feedback.hvac_mode : a("hvac_mode")) === "heat";
    const regulating = cleanValue(a("regulating"));
    const enableReady = this._available(e.enable);
    const vacationReady = this._available(e.vacation);
    const prearrivalReady = this._canHeadHome(e);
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
    const holdTemp = Array.isArray(holdVal) && holdVal[0] === "temp" ? numericValue(holdVal[1]) : null;
    const nextT = a("next_transition");
    const overrideUntil = cleanValue(a("manual_override_until"));
    const unavailable = !effectiveReady;
    const off = eff === "disabled" || (enableReady && !enableOn);
    const dirty = this._dirty();
    const canResume = !!(holdUntil || preUntil || a("command_error"));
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
    const hvacInfo = this._hvacInfo(hvac);
    const running = a("running_source");
    const selected = a("selected_source");
    // HomeKit heating/idle is not evidence of which fuel is running.
    const equipmentLabel = localFeedback ? hvacInfo.label : running && running !== "unknown" ? this._fuelLabel(running) : hvacInfo.label;
    const advisory = this._state(e.fuel_recommendation)?.attributes;
    const commandPending = a("command_pending") === true || a("windows_pending") === true;
    const commandError = a("command_error") || a("windows_error");

    return html`
      <ha-card class="${off ? "off" : ""} ${unavailable ? "unavailable" : ""}">
        <div class="head">
          <div>
            <div class="mode">${title}</div>
            <div class="reason">
              <span class="dot ${cooling ? "cool" : ""}"></span>${subtitle}
            </div>
            <div class="control-note">${controlLabel}</div>
            ${this._actionError ? html`<div class="system-error" role="alert">${this._actionError}</div>` : ""}
            ${a("presence_configured") === false ? html`<div class="control-note">Add presence or occupancy sensors for automatic Away.</div>` : ""}
            ${commandError
              ? html`<div class="system-error" role="alert">${commandError}</div>`
              : commandPending
                ? html`<div class="control-note">${feedback?.target_confirmed_locally ? "Target confirmed locally; syncing Ecobee" : "Waiting for thermostat confirmation"}</div>`
                : ""}
          </div>
          <div class="temps">
            <div class="target">${this._temp(bigTemp)}</div>
            <div class="tlabel">${bigLabel}</div>
          </div>
        </div>

        ${showLocalTarget ? html`<div class="control-note">Target reported locally; Ecobee confirmation pending</div>` : ""}

        ${(a("heating_alerts")?.issues || []).map(issue => html`<div class="heating-alert" role="alert"><ha-icon icon="mdi:alert-outline"></ha-icon><span>${issue.message}</span></div>`)}
        ${a("heating_alerts")?.monitoring === "unavailable" ? html`<div class="control-note">Heating monitoring unavailable: indoor readings are missing or stale</div>` : ""}

        <div class="rooms">
          ${mainT != null || roomReadings?.main?.entity_id
            ? html`<div class="room ${regulating === "main" ? "reg" : ""}">
                <span class="rval">${this._temp(mainT)}</span><span class="rlbl">Main floor</span>
                ${this._roomStatus(roomReadings?.main)}
              </div>`
            : ""}
          ${bedT != null || roomReadings?.bedroom?.entity_id
            ? html`<div class="room ${regulating === "bedroom" ? "reg" : ""}">
                <span class="rval">${this._temp(bedT)}</span><span class="rlbl">Bedroom</span>
                ${this._roomStatus(roomReadings?.bedroom)}
              </div>`
            : ""}
          <div class="room">
            <span class="rval ${hvacInfo.active ? "cooling" : ""}">${equipmentLabel}</span>
            <span class="rlbl">${heating ? a("fuel_control") === "ulo" ? "ULO fuel control" : "Manual fuel" : a("hvac_mode") && a("hvac_mode") !== "cool" ? "HVAC" : "AC"}</span>
          </div>
        </div>

        ${restoring && restoration?.mode === "heat" && ["gas", "heat_pump"].includes(restoration.heat_source)
          ? html`<div class="control-note">${restoration.phase === "pausing" ? "Will restore" : "Restoring"} ${this._fuelLabel(restoration.heat_source)} · awaiting Ecobee confirmation</div>`
          : heating && feedback?.mode_disagreement
          ? html`<div class="control-note">Heating source: waiting for Ecobee confirmation</div>`
          : heating && selected
          ? html`<div class="control-note">Selected: ${this._fuelLabel(selected)} · ${a("fuel_control") === "ulo" ? "ULO fuel control" : "Manual fuel selection"}</div>`
          : ""}
        ${this._renderFuelAdvisory(advisory)}

        ${this._renderSystemControls(e)}
        ${this._renderHeatingTargets(e)}

        ${nextT && nextT.at
          ? html`<div class="next">${this._nextText(nextT)}</div>`
          : ""}

        <div class="chips">
          ${tier || tierId
            ? html`<span class="chip" style="--c:${TIERS[tierId]?.color || "#999"}">
                ${TIERS[tierId]?.name || tier}
              </span>`
            : html`<span class="chip muted">Rate tier unavailable</span>`}
          ${presence
            ? html`<span class="chip ${presence === "occupied" ? "ok" : "warn"}">${presence}</span>`
            : html`<span class="chip muted">Presence unavailable</span>`}
          ${preUntil
            ? html`<span class="chip pre">${heating ? "preheat" : "pre-cool"} → ${this._fmt(preUntil)}</span>`
            : ""}
          ${holdUntil
            ? html`<span class="chip hold">${eff === "thermostat_preset" ? "Thermostat until" : "hold →"} ${this._fmt(holdUntil)}</span>`
            : ""}
        </div>

        <div class="modes">
          ${MODES.map(
            (m) => html`<button
              class="modebtn ${mode === m ? "sel" : ""}"
              ?disabled=${!modeReady}
              @click=${() => this._setMode(e, m)}
            >
              <ha-icon .icon=${MODE_ICON[m]}></ha-icon><span>${m}</span>
            </button>`
          )}
        </div>

        <div class="row">
          ${e.windows ? html`<label class="tgl">
            <ha-switch
              aria-label="${windowsLabel}"
              .checked=${windowsOn}
              .disabled=${!windowsReady}
              @change=${event => this._toggle(e.windows, "windows", event.currentTarget)}
            ></ha-switch>
            ${windowsLabel}
          </label>` : ""}
          <label class="tgl">
            <ha-switch
              .checked=${enableOn}
              .disabled=${!enableReady}
              @change=${event => this._toggle(e.enable, "enable", event.currentTarget)}
            ></ha-switch>
            Climado control
          </label>
          <label class="tgl">
            <ha-switch
              .checked=${vacOn}
              .disabled=${!vacationReady}
              @change=${event => this._toggle(e.vacation, "vacation", event.currentTarget)}
            ></ha-switch>
            Vacation
          </label>
        </div>

        ${autoWindows?.enabled ? html`
          <div class="control-note" role="status">
            ${this._windowStatus(autoWindows, a("windows_manual"), a("windows_automatic"))}
          </div>
        ` : ""}

        <div class="row">
          <button class="action ${a("prearrival_active") === true ? "" : "ghost"}" ?disabled=${!prearrivalReady}
            aria-label="Heading home" title=${a("prearrival_active") === true ? "Heading home is active" : prearrivalReady ? "Start pre-arrival comfort" : "Available while Away or Vacation"}
            @click=${() => this._headingHome(e)}>
            <ha-icon icon="mdi:home-clock"></ha-icon><span>Heading home</span>
          </button>
          <button class="action ghost" ?disabled=${!resumeReady || !canResume} @click=${() => this._press(e.resume, "resume")}>
            <ha-icon icon="mdi:restart"></ha-icon><span>Resume</span>
          </button>
        </div>

        <div class="grid-title">
          <span class="grid-main">Rate plan</span>
          <span class="hint">${editor ? "tap an hour to change tier" : this._profileLabel(rateProfile)}</span>
          ${dirty && editor ? html`<span class="unsaved">Unsaved changes</span>` : ""}
        </div>
        ${this._renderElectricityPlan(e)}
        ${conflict ? html`<div class="system-error" role="alert">Schedule changed. Reset to load the latest hours before editing again.</div>` : ""}
        ${editor && this._saveError ? html`<div class="system-error" role="alert">${this._saveError}</div>` : ""}
        ${editor && this._awaitingPlan && !conflict ? html`<div class="control-note">Waiting for Home Assistant to report the saved plan.</div>` : ""}
        ${editor
          ? html`${this._grid("weekday", "Weekday", true)} ${this._grid("weekend", "Weekend / holiday", true)}`
          : this._grid(rateProfile, this._profileLabel(rateProfile), false)}

        <div class="legend">
          ${Object.entries(TIERS).filter(([id]) => electricityPlan !== "TOU" || id !== "ultra_low").map(
            ([id, t]) =>
              html`<span class="lg"><i style="background:${t.color}"></i>${t.name}</span>`
          )}
        </div>

        ${editor
          ? html`<div class="row">
              <button class="action" ?disabled=${!this._canSave(e, draftSource)} @click=${() => this._save()}>
                <ha-icon icon="mdi:content-save"></ha-icon><span>Save rate plan</span>
              </button>
              <button class="action ghost" ?disabled=${!!this._saving || (!dirty && !conflict)} @click=${() => this._initDraft(e)}>
                <ha-icon icon="mdi:restore"></ha-icon><span>Reset</span>
              </button>
            </div>`
          : ""}
      </ha-card>
    `;
  }

  _tierId(e, name) {
    // Prefer the backend's canonical tier_id (v0.3.5+); fall back to matching
    // the display-name prefix ("Ultra-low overnight" -> "Ultra-low").
    const id = this._state(e.tier)?.attributes?.tier_id;
    if (id && TIERS[id]) return id;
    const hit = Object.entries(TIERS).find(([, t]) => name && name.startsWith(t.name));
    return hit ? hit[0] : name;
  }

  _canHeadHome(e) {
    const a = key => this._attr(e.effective_mode, key);
    return this._callable(e.prearrival) && this._available(e.effective_mode)
      && ["away", "vacation"].includes(this._state(e.effective_mode)?.state)
      && this._available(e.enable) && this._state(e.enable).state === "on"
      && !a("prearrival_active") && !a("windows_open") && !a("windows_restoring")
      && !a("auto_fuel")?.phase && !a("system_control")?.pending;
  }

  async _headingHome(e) {
    if (this._canHeadHome(e)) await this._press(e.prearrival, "prearrival");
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
    const error = this._systemError || system.error;
    const status = this._systemStatus(system);
    const feedback = this._attr(e.effective_mode, "thermostat_feedback");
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
      ${this._renderAutomaticSource(e, system, automatic, feedback)}
      ${automatic?.missing_report ? html`<div class="control-note">${automatic.missing_report} · ${automatic.waiting_seconds}s${automatic.comfort_fallback ? " · Comfort fallback available" : ""}</div>` : ""}
      ${automatic?.phase ? html`<div class="control-note">Turning off Automatic now can leave heating off. Verify the thermostat before restarting.</div>` : ""}
      ${system.can_abandon ? html`<div class="control-note">Choose Off to cancel the failed window restoration.</div>` : ""}
      ${!system.source_available ? html`<div class="control-note">Heating source unavailable</div>` : ""}
      ${automatic?.enabled || automatic?.error ? html`<div class="control-note" role="status">${automatic.reason}${automatic.enabled && automatic.outdoor_c !== null ? ` · Outside ${this._temp(automatic.outdoor_c)}` : ""}</div>` : ""}
      ${!automatic?.enabled && (automatic?.error || system.error) && this.hass.services?.climado?.recover_fuel_automation ? html`
        <button class="action ghost recover-fuel" ?disabled=${this._systemBusy || !automatic?.recovery_ready}
          title=${automatic?.recovery_blocked_reason || "Validate current reports and restore Automatic"}
          @click=${() => this._recoverFuelAutomation(e)}>
          <ha-icon icon="mdi:check-circle-outline"></ha-icon><span>Acknowledge and restore Automatic</span>
        </button>
        ${automatic?.recovery_blocked_reason ? html`<div class="control-note">${automatic.recovery_blocked_reason}</div>` : ""}
      ` : ""}
      ${status ? html`<div class="control-note" role="status">${status}</div>` : ""}
      ${feedback ? html`<div class="feedback-note">${this._feedbackNote(feedback)}</div>` : ""}
      ${feedback?.mode_disagreement ? html`<div class="control-note">Local and cloud modes differ; comfort commands paused</div>` : ""}
      ${feedback?.refresh_error ? html`<div class="control-note">Status refresh delayed; no equipment command repeated</div>` : ""}
      ${error ? html`<div class="system-error" role="alert">${error}</div>` : ""}
    </section>`;
  }

  _renderAutomaticSource(e, system, automatic, feedback) {
    if (!automatic?.enabled) return html``;
    const a = key => this._attr(e.effective_mode, key);
    const validSource = source => ["gas", "heat_pump"].includes(source);
    let title = "Automatic · Source unconfirmed";
    let detail = "Waiting for Ecobee confirmation";
    let icon = "mdi:auto-mode";
    if (a("windows_open") || a("windows_restoring")) {
      title = "Automatic paused";
      detail = a("windows_restoring") ? "Restoring after windows pause" : "Windows open";
    } else if (automatic.phase) {
      title = validSource(automatic.target) ? `Switching to ${this._fuelLabel(automatic.target)}` : "Changing heating source";
      detail = "Waiting for source confirmation";
    } else if (system.hvac_mode === "off") {
      title = "Automatic paused";
      detail = "System off";
    } else if (system.hvac_mode === "heat" && system.source_available && !system.pending
      && !feedback?.mode_disagreement && validSource(system.heat_source)) {
      title = `Automatic · ${this._fuelLabel(system.heat_source)}`;
      const activity = feedback?.source === "local" && feedback.fresh ? feedback.hvac_action : a("hvac_action");
      detail = `Selected source · ${this._hvacInfo(activity).label}`;
      icon = system.heat_source === "gas" ? "mdi:fire" : "mdi:heat-pump";
    }
    return html`<div class="automatic-source" role="status" aria-label="Automatic heating source">
      <ha-icon .icon=${icon}></ha-icon><div><strong>${title}</strong><span>${detail}</span></div>
    </div>`;
  }

  _renderHeatingTargets(e) {
    const targets = [["heat_home", "Home"], ["heat_sleep", "Sleep"], ["heat_away", "Away"], ["heat_vacation", "Vacation"], ["heat_prearrival", "Pre-arrival"]].filter(([key]) => e[key]);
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
      away: "heat_away", vacation: "heat_vacation", pre_arrival: "heat_prearrival"})[mode] : null;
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
      ${this._systemError ? html`<div class="system-error" role="alert">${this._systemError}</div>` : ""}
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

  _fmt(iso) {
    try {
      return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    } catch (e) {
      return iso;
    }
  }

  _grid(profile, label, editable = false) {
    const hours = editable ? this._draft[profile] : blocksToHours(this._backendPlan(this._entities())[profile]);
    const nowHour = new Date().getHours();
    return html`
      <div class="gwrap ${editable ? "editable" : ""}">
        <div class="glabel">${label}</div>
        <div class="bar">
          ${hours.map(
            (tier, h) => html`<div
              class="cell ${h === nowHour ? "now" : ""}"
              style="background:${TIERS[tier]?.color}"
              title="${h}:00 — ${TIERS[tier]?.name}"
              @click=${editable ? () => this._paint(profile, h) : undefined}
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
      .heating-targets summary { cursor: pointer; font-size: 14px; font-weight: 600; padding: 6px 0; }
      .target-inputs { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; margin: 10px 0; }
      .target-inputs label { display: flex; flex-direction: column; gap: 4px; font-size: 13px; min-width: 0; }
      .sleep-target-toggle { display: flex; align-items: center; gap: 10px; font-size: 14px; margin: 10px 0; }
      .sleep-target-toggle ha-switch { flex: 0 0 auto; }
      .target-inputs input { box-sizing: border-box; width: 100%; min-width: 0; height: 40px; font: inherit; font-size: 16px; background: var(--card-background-color, white); color: var(--primary-text-color); border: 1px solid var(--divider-color); border-radius: 4px; padding: 6px; }
      .system-controls { padding: 12px 0; border-top: 1px solid var(--divider-color); border-bottom: 1px solid var(--divider-color); }
      .system-label { font-size: 13px; font-weight: 600; margin: 0 0 6px; }
      .automatic-source { display: flex; align-items: center; gap: 10px; margin: 4px 0 12px; }
      .automatic-source ha-icon { flex: 0 0 24px; color: var(--primary-color); }
      .automatic-source > div { display: flex; flex-direction: column; gap: 4px; min-width: 0; overflow-wrap: anywhere; }
      .automatic-source strong { font-size: 14px; }
      .automatic-source span { font-size: 12px; color: var(--secondary-text-color); }
      .recover-fuel { width: 100%; box-sizing: border-box; margin-top: 8px; }
      .recover-fuel span { min-width: 0; overflow-wrap: anywhere; }
      .segments { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); margin-bottom: 12px; border: 1px solid var(--divider-color); border-radius: 6px; overflow: hidden; }
      .electricity-plan { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; margin-bottom: 14px; }
      .rate-segments { grid-template-columns: repeat(2, minmax(0, 1fr)); width: 132px; flex: 0 0 132px; margin: 0; }
      .rate-segments .segment { min-height: 38px; padding: 8px; }
      .energy-price { display: flex; flex-direction: column; gap: 3px; margin-left: auto; text-align: right; }
      .energy-price strong { font-size: 16px; }
      .energy-price span { font-size: 12px; color: var(--secondary-text-color); }
      .segment { min-width: 0; min-height: 64px; border: 0; border-right: 1px solid var(--divider-color); border-radius: 0; padding: 8px 4px; background: var(--card-background-color, white); color: var(--primary-text-color); font: inherit; font-size: 13px; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 4px; cursor: pointer; }
      .segment:last-child { border-right: 0; }
      .segment ha-icon { --mdc-icon-size: 20px; width: 20px; height: 20px; }
      .segment span { overflow-wrap: anywhere; }
      .segment:disabled { cursor: default; color: var(--secondary-text-color); opacity: .65; }
      .segment.selected, .segment.selected:disabled { background: var(--primary-color); color: var(--text-primary-color, white); opacity: 1; }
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
      ha-card {
        padding: 16px;
        display: flex;
        flex-direction: column;
        gap: 12px;
      }
      .pad {
        padding: 16px;
      }
      .head {
        display: flex;
        justify-content: space-between;
        align-items: flex-start;
        gap: 14px;
      }
      .mode {
        font-size: 1.45em;
        font-weight: 600;
        text-transform: capitalize;
        line-height: 1.15;
        overflow-wrap: anywhere;
      }
      .head > div:first-child { min-width: 0; flex: 1; }
      .reason {
        color: var(--secondary-text-color);
        font-size: 0.85em;
      }
      .control-note {
        color: var(--secondary-text-color);
        font-size: 0.76em;
        margin-top: 4px;
      }
      ha-card.off {
        opacity: 0.6;
      }
      ha-card.unavailable {
        opacity: 0.78;
      }
      .temps {
        text-align: right;
        flex: 0 0 100px;
        min-width: 0;
      }
      .target {
        font-size: 1.9em;
        font-weight: 600;
        line-height: 1;
      }
      .tlabel {
        color: var(--secondary-text-color);
        font-size: 0.75em;
        text-transform: uppercase;
        letter-spacing: 0;
        overflow-wrap: anywhere;
      }
      .reason {
        display: flex;
        align-items: center;
        gap: 5px;
      }
      .dot {
        width: 8px;
        height: 8px;
        border-radius: 50%;
        background: var(--disabled-text-color, #999);
        display: inline-block;
        flex: none;
      }
      .dot.cool {
        background: #039be5;
        box-shadow: 0 0 0 3px rgba(3, 155, 229, 0.25);
      }
      .rooms {
        display: flex;
        gap: 8px;
      }
      .room {
        flex: 1;
        display: flex;
        flex-direction: column;
        align-items: center;
        gap: 1px;
        padding: 8px 4px;
        border-radius: 10px;
        background: var(--secondary-background-color);
      }
      .room.reg {
        outline: 2px solid var(--primary-color);
      }
      .room .rval {
        font-size: 1.15em;
        font-weight: 600;
        line-height: 1.2;
      }
      .room .rval.cooling {
        color: #039be5;
      }
      .room .rlbl {
        font-size: 0.72em;
        color: var(--secondary-text-color);
      }
      .next {
        font-size: 0.82em;
        color: var(--secondary-text-color);
      }
      .chips {
        display: flex;
        gap: 6px;
        flex-wrap: wrap;
      }
      .chip {
        border-radius: 12px;
        padding: 2px 10px;
        font-size: 0.8em;
        color: #fff;
        background: var(--c, #777);
      }
      .chip.ok {
        background: #2e7d32;
      }
      .chip.warn {
        background: #8d6e63;
      }
      .chip.muted {
        background: var(--disabled-text-color, #999);
      }
      .chip.pre {
        background: #1565c0;
      }
      .chip.hold {
        background: #6a1b9a;
      }
      .modes {
        display: grid;
        grid-template-columns: repeat(5, 1fr);
        gap: 6px;
      }
      .modebtn {
        display: flex;
        flex-direction: column;
        align-items: center;
        justify-content: center;
        gap: 4px;
        min-height: 58px;
        padding: 8px 4px;
        border: 1px solid var(--divider-color);
        border-radius: 10px;
        background: var(--card-background-color);
        color: var(--primary-text-color);
        cursor: pointer;
        text-transform: capitalize;
        font-size: 0.8em;
      }
      .modebtn ha-icon {
        --mdc-icon-size: 20px;
        color: var(--secondary-text-color);
      }
      .modebtn.sel {
        border-color: var(--primary-color);
        background: var(--primary-color);
        color: var(--text-primary-color, #fff);
      }
      .modebtn.sel ha-icon {
        color: currentColor;
      }
      .modebtn:disabled,
      .action:disabled {
        opacity: 0.45;
        cursor: not-allowed;
      }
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
      .grid-title .unsaved {
        border-radius: 12px;
        padding: 2px 8px;
        background: rgba(249, 168, 37, 0.16);
        color: #c17900;
        font-size: 0.72em;
        font-weight: 600;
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
      .gwrap.editable .cell {
        cursor: pointer;
      }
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
      @media (max-width: 520px) {
        ha-card {
          padding: 14px;
        }
        .head {
          align-items: stretch;
        }
        .modes {
          gap: 5px;
        }
        .modebtn {
          min-height: 54px;
          font-size: 0.72em;
        }
        .gwrap {
          align-items: stretch;
          flex-direction: column;
          gap: 5px;
        }
        .glabel {
          width: auto;
        }
        .row {
          gap: 8px;
        }
        .action {
          min-width: 135px;
        }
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
    return [
      { name: "entity", selector: { entity: { domain: "select" } } },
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
          entity: "Climado mode entity",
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
  description: "Presence + TOU/ULO rate control for Climado zones.",
  preview: true,
  documentation: "https://github.com/tvanbave/climado",
});

console.info("%c CLIMADO-CARD %c 0.4.0b13 ", "background:#1565c0;color:#fff", "");
