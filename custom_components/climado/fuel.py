"""Read-only Ecobee fuel discovery and equipment status."""
from homeassistant.helpers import entity_registry as er

_PUMP = {"heatPump", "heatPump2", "heatPump3"}
_GAS = {"auxHeat1", "auxHeat2", "auxHeat3"}
_COOL = {"compCool1", "compCool2"}
_STAGES = _PUMP | _GAS | _COOL


def active_stage(equipment):
    """An unknown accessory cannot negate evidence of heating or cooling."""
    return isinstance(equipment, str) and any(
        token.strip() in _STAGES for token in equipment.split(",")
    )


def registry_key(hass, entity_id):
    """Track replacements even if an entity ID is reused across restarts."""
    if not entity_id:
        return None
    entry = er.async_get(hass).async_get(entity_id)
    if not entry:
        return [entity_id, None]
    return [
        entity_id, getattr(entry, "id", None), entry.config_entry_id,
        entry.device_id, entry.platform, entry.unique_id,
    ]


def find_aux_entity(hass, climate_entity):
    registry = er.async_get(hass)
    climate = registry.async_get(climate_entity)
    if (not climate or not climate.device_id or climate.platform != "ecobee"
            or climate.disabled_by is not None):
        return None
    matches = [
        entry.entity_id for entry in er.async_entries_for_device(registry, climate.device_id)
        if entry.domain == "switch" and entry.platform == "ecobee"
        and entry.config_entry_id == climate.config_entry_id
        and entry.unique_id == f"{climate.unique_id}_aux_heat_only" and entry.disabled_by is None
    ]
    if len(matches) > 1:
        raise ValueError("Cannot identify a unique auxiliary heat switch")
    return matches[0] if matches else None


def valid_aux_entity(hass, climate_entity, aux_entity):
    """An entity ID alone is never authorization to operate a switch."""
    try:
        return bool(aux_entity and find_aux_entity(hass, climate_entity) == aux_entity)
    except ValueError:
        return False


def aux_selection(hass, climate_entity, aux_entity=None):
    """A configured/discovered switch is authoritative, including unavailable."""
    if aux_entity:
        state = hass.states.get(aux_entity)
        return {"on": True, "off": False}.get(state.state) if state else None
    state = hass.states.get(climate_entity)
    value = state.attributes.get("aux_heat") if state else None
    if value is True or value == "on":
        return True
    if value is False or value == "off":
        return False
    return None


def selected_source(mode, aux):
    if mode == "off":
        return "off"
    if mode == "cool":
        return "cooling"
    if mode == "heat" and aux is not None:
        return "gas" if aux else "heat_pump"
    return "unknown"


def running_source(equipment, hvac_action):
    """Decode observed equipment only; selected mode never proves operation."""
    if not isinstance(equipment, str):
        return "unknown"
    tokens = {token.strip() for token in equipment.split(",") if token.strip()}
    pump = bool(tokens & _PUMP)
    gas = bool(tokens & _GAS)
    if pump and gas:
        return "mixed"
    if tokens - _STAGES - {"fan"}:
        return "unknown"
    if pump:
        return "heat_pump"
    if gas:
        return "gas"
    if tokens & _COOL:
        return "cooling"
    if tokens == {"fan"}:
        return "fan"
    return "idle" if not tokens and hvac_action in ("idle", "off") else "unknown"
