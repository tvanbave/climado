"""Constants for the Climado integration."""
from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "climado"
VERSION = "0.4.0b15"

PLATFORMS = [
    Platform.SELECT,
    Platform.SENSOR,
    Platform.BUTTON,
    Platform.SWITCH,
    Platform.NUMBER,
    Platform.TIME,
]

# ---- Config / options keys ----
CONF_NAME = "name"
CONF_ZONE_TYPE = "zone_type"
ELECTRIC_HEAT = "electric_heat"
ELECTRIC_PLATFORMS = [Platform.SENSOR, Platform.NUMBER, Platform.SWITCH]
ELECTRIC_PEAK = "electric_peak"
ELECTRIC_DAY = "electric_day"
ELECTRIC_OVERNIGHT = "electric_overnight"
ELECTRIC_DEFAULTS = {ELECTRIC_PEAK: 7.0, ELECTRIC_DAY: 8.0, ELECTRIC_OVERNIGHT: 9.0}
CONF_CLIMATE_ENTITY = "climate_entity"
CONF_LOCAL_FEEDBACK_ENTITY = "local_feedback_entity"
CONF_MAIN_TEMP_SENSOR = "main_temp_sensor"
CONF_BEDROOM_TEMP_SENSOR = "bedroom_temp_sensor"
CONF_PRESENCE_ENTITIES = "presence_entities"
CONF_OCCUPANCY_ENTITIES = "occupancy_entities"
CONF_WORKDAY_SENSOR = "workday_sensor"
CONF_AUTO_WINDOWS = "auto_windows_enabled"
CONF_WINDOW_CONTACTS = "window_contact_entities"
CONF_WINDOW_OPEN_DELAY = "window_open_delay_minutes"
CONF_WINDOW_CLOSE_DELAY = "window_close_delay_minutes"
DEFAULT_WINDOW_OPEN_DELAY = 5
DEFAULT_WINDOW_CLOSE_DELAY = 2
CONF_RATE_PLAN = "rate_plan"  # custom schedule {weekday:[[s,e,tier]...], weekend:[...]}
CONF_ELECTRICITY_PLAN = "electricity_plan"
CONF_HEATING_ENABLED = "heating_enabled"
CONF_AUX_HEAT_SWITCH = "aux_heat_switch"
CONF_OUTDOOR_TEMP_SENSOR = "outdoor_temp_sensor"
CONF_HEAT_COST = "heat_cost"
CONF_ALERTS_ENABLED = "heating_alerts_enabled"
CONF_ALERT_NOTIFICATIONS = "heating_alert_notifications"
CONF_ALERT_LOW_TEMP = "alert_low_temperature"
CONF_ALERT_DELAY = "alert_cold_delay_minutes"
CONF_ALERT_HEAT_MINUTES = "alert_heating_minutes"
CONF_ALERT_MIN_RISE = "alert_minimum_rise"
CONF_HEAT_HOME = "heat_home"
CONF_HEAT_SLEEP = "heat_sleep"
CONF_HEAT_SLEEP_ENABLED = "heat_sleep_enabled"
CONF_HEAT_AWAY = "heat_away"
CONF_HEAT_VACATION = "heat_vacation"
CONF_HEAT_PREARRIVAL = "heat_prearrival"

DEFAULT_HEAT_HOME = 20.0
DEFAULT_HEAT_SLEEP = 20.0
DEFAULT_HEAT_AWAY = 17.0
DEFAULT_HEAT_VACATION = 15.0
DEFAULT_HEAT_PREARRIVAL = 20.0

CONF_COMFORT_HOME = "comfort_home"
CONF_AWAY_TEMP = "away_temp"
CONF_VACATION_TEMP = "vacation_temp"

CONF_AWAY_DELAY = "away_delay_minutes"
CONF_NIGHT_START = "night_start"
CONF_NIGHT_END = "night_end"

# Rate engine (Ontario ULO preset knobs for M1; full tier editor is M2/M3)
CONF_ONPEAK_COAST = "onpeak_coast_offset"
CONF_PRECOOL_LEAD = "precool_lead_minutes"
CONF_PRECOOL_DEPTH = "precool_depth"

# Pre-arrival ("Early-On")
CONF_PREARRIVAL_LEAD = "prearrival_lead_minutes"
CONF_PREARRIVAL_TARGET = "prearrival_target"
CONF_PREARRIVAL_ONLY_IF_ABOVE = "prearrival_only_if_above"

# ---- Defaults (port of automation.ulo_climate_controller_main_floor) ----
DEFAULT_NAME = "Main Floor"
DEFAULT_COMFORT_HOME = 23.5
DEFAULT_AWAY_TEMP = 28.0
DEFAULT_VACATION_TEMP = 28.0
DEFAULT_AWAY_DELAY = 45
DEFAULT_NIGHT_START = "23:00:00"
DEFAULT_NIGHT_END = "07:00:00"
DEFAULT_ONPEAK_COAST = 2.0
DEFAULT_PRECOOL_LEAD = 90
DEFAULT_PRECOOL_DEPTH = 2.0
DEFAULT_PREARRIVAL_LEAD = 120
DEFAULT_PREARRIVAL_TARGET = 23.0
DEFAULT_PREARRIVAL_ONLY_IF_ABOVE = 25.0

# ---- Modes ----
MODE_AUTO = "auto"
MODE_HOME = "home"
MODE_AWAY = "away"
MODE_SLEEP = "sleep"
MODE_VACATION = "vacation"
MODE_PREARRIVAL = "pre_arrival"
MODE_MANUAL_HOLD = "manual_hold"
MODE_THERMOSTAT_PRESET = "thermostat_preset"
MODE_DISABLED = "disabled"

# Options offered by the manual-override select
SELECT_MODES = [MODE_AUTO, MODE_HOME, MODE_AWAY, MODE_SLEEP, MODE_VACATION]

# ---- Services ----
SERVICE_START_PREARRIVAL = "start_pre_arrival"
SERVICE_EXTEND_PREARRIVAL = "extend_pre_arrival"
SERVICE_CLEAR_PREARRIVAL = "clear_pre_arrival"
SERVICE_SET_RATE_PLAN = "set_rate_plan"
SERVICE_SET_SYSTEM_MODE = "set_system_mode"
SERVICE_SET_FUEL_AUTOMATION = "set_fuel_automation"
SERVICE_RECOVER_FUEL_AUTOMATION = "recover_fuel_automation"
ATTR_PLAN = "plan"

ATTR_LEAD_MINUTES = "lead_minutes"
ATTR_TARGET = "target"
ATTR_ONLY_IF_ABOVE = "only_if_above"
ATTR_ONLY_IF_BELOW = "only_if_below"
ATTR_FORCE = "force"

# ---- Tunable config exposed as device entities (entity_category=config) ----
# (key, name, min, max, step, unit, icon, default)
NUMBER_TUNABLES = [
    (CONF_WINDOW_OPEN_DELAY, "Windows open delay", 1, 30, 1, "min", "mdi:timer-outline", DEFAULT_WINDOW_OPEN_DELAY),
    (CONF_WINDOW_CLOSE_DELAY, "Windows closed delay", 1, 15, 1, "min", "mdi:timer-outline", DEFAULT_WINDOW_CLOSE_DELAY),
    (CONF_ALERT_LOW_TEMP, "Window pause low temperature", 5, 22, 0.5, "°C", "mdi:thermometer-alert", 16),
    (CONF_ALERT_DELAY, "Window pause cold alert delay", 1, 120, 1, "min", "mdi:timer-alert-outline", 10),
    (CONF_ALERT_HEAT_MINUTES, "Heating progress check interval", 15, 180, 5, "min", "mdi:timer-alert-outline", 60),
    (CONF_ALERT_MIN_RISE, "Heating minimum temperature rise", 0.1, 3, 0.1, "°C", "mdi:thermometer-chevron-up", 0.3),
    (CONF_HEAT_HOME, "Heating Home", 10, 28, 0.5, "°C", "mdi:radiator", DEFAULT_HEAT_HOME),
    (CONF_HEAT_SLEEP, "Heating Sleep", 10, 28, 0.5, "°C", "mdi:bed", DEFAULT_HEAT_SLEEP),
    (CONF_HEAT_AWAY, "Heating Away", 10, 28, 0.5, "°C", "mdi:radiator", DEFAULT_HEAT_AWAY),
    (CONF_HEAT_VACATION, "Heating Vacation", 10, 28, 0.5, "°C", "mdi:radiator", DEFAULT_HEAT_VACATION),
    (CONF_HEAT_PREARRIVAL, "Heating pre-arrival", 10, 28, 0.5, "°C", "mdi:home-clock", DEFAULT_HEAT_PREARRIVAL),
    (CONF_COMFORT_HOME, "Home comfort", 10, 33.5, 0.5, "°C", "mdi:home-thermometer", DEFAULT_COMFORT_HOME),
    (CONF_AWAY_TEMP, "Away setpoint", 10, 33.5, 0.5, "°C", "mdi:home-export-outline", DEFAULT_AWAY_TEMP),
    (CONF_VACATION_TEMP, "Vacation setpoint", 10, 33.5, 0.5, "°C", "mdi:bag-suitcase", DEFAULT_VACATION_TEMP),
    (CONF_AWAY_DELAY, "Away delay", 5, 240, 5, "min", "mdi:timer-sand", DEFAULT_AWAY_DELAY),
    (CONF_ONPEAK_COAST, "On-peak coast", 0, 6, 0.5, "°C", "mdi:trending-up", DEFAULT_ONPEAK_COAST),
    (CONF_PRECOOL_LEAD, "Pre-cool lead", 0, 240, 15, "min", "mdi:snowflake-alert", DEFAULT_PRECOOL_LEAD),
    (CONF_PRECOOL_DEPTH, "Pre-cool depth", 0, 6, 0.5, "°C", "mdi:snowflake", DEFAULT_PRECOOL_DEPTH),
    (CONF_PREARRIVAL_LEAD, "Pre-arrival lead", 0, 360, 15, "min", "mdi:home-clock", DEFAULT_PREARRIVAL_LEAD),
    (CONF_PREARRIVAL_TARGET, "Pre-arrival target", 10, 30, 0.5, "°C", "mdi:home-import-outline", DEFAULT_PREARRIVAL_TARGET),
    (CONF_PREARRIVAL_ONLY_IF_ABOVE, "Pre-arrival only if above", 10, 40, 0.5, "°C", "mdi:thermometer-alert", DEFAULT_PREARRIVAL_ONLY_IF_ABOVE),
]

# (key, name, icon, default "HH:MM:SS")
TIME_TUNABLES = [
    (CONF_NIGHT_START, "Night start", "mdi:weather-night", DEFAULT_NIGHT_START),
    (CONF_NIGHT_END, "Night end", "mdi:weather-sunset-up", DEFAULT_NIGHT_END),
]

# Structural keys edited via the options flow (everything else is a device entity)
STRUCTURAL_KEYS = [
    CONF_AUTO_WINDOWS,
    CONF_WINDOW_CONTACTS,
    CONF_LOCAL_FEEDBACK_ENTITY,
    CONF_AUX_HEAT_SWITCH,
    CONF_OUTDOOR_TEMP_SENSOR,
    CONF_HEAT_COST,
    CONF_HEATING_ENABLED,
    CONF_NAME,
    CONF_CLIMATE_ENTITY,
    CONF_MAIN_TEMP_SENSOR,
    CONF_BEDROOM_TEMP_SENSOR,
    CONF_PRESENCE_ENTITIES,
    CONF_OCCUPANCY_ENTITIES,
    CONF_WORKDAY_SENSOR,
]
