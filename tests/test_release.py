"""Keep HACS and frontend cache versions aligned."""

import ast
import json
from pathlib import Path


def test_release_versions_match():
    component = Path(__file__).resolve().parents[1] / "custom_components" / "climado"
    version = json.loads((component / "manifest.json").read_text())["version"]
    constants = ast.parse((component / "const.py").read_text())
    cache_version = next(
        ast.literal_eval(node.value)
        for node in constants.body
        if isinstance(node, ast.Assign)
        if any(isinstance(target, ast.Name) and target.id == "VERSION" for target in node.targets)
    )
    assert cache_version == version
    card = (component / "frontend" / "climado-card.js").read_text()
    assert f"CLIMADO-CARD %c {version} " in card


def test_home_assistant_validates_every_service_description():
    from homeassistant.helpers import service

    from custom_components.climado import const

    component = Path(__file__).resolve().parents[1] / "custom_components" / "climado"
    descriptions = service._SERVICES_SCHEMA(service.load_yaml_dict(str(component / "services.yaml")))
    services = {getattr(const, name) for name in dir(const) if name.startswith("SERVICE_")}
    assert set(descriptions) == services
    for name, description in descriptions.items():
        target = description["fields"]["entry_id"]
        assert target["selector"]["config_entry"]["integration"] == "climado"
        assert bool(target.get("required")) is (
            name in {"set_system_mode", "set_fuel_automation", "recover_fuel_automation", "extend_pre_arrival"}
        )


def test_frontend_dependencies_ship_locally_with_license():
    import re

    frontend = Path(__file__).resolve().parents[1] / "custom_components" / "climado" / "frontend"
    card = (frontend / "climado-card.js").read_text()
    imports = re.findall(r'\bfrom\s+"([^"]+)"\s*;', card)
    assert imports == ["./lit-3.1.0.js"]
    bundle = (frontend / imports[0]).read_text()
    assert re.search(r"\bimport\s*(\(|[{'\"])", bundle) is None
    assert "lit.LICENSE.txt" in bundle
    license_text = (frontend / "lit.LICENSE.txt").read_text()
    assert "BSD 3-Clause" in license_text and "Copyright" in license_text


def test_both_configuration_flows_have_clear_error_translations():
    component = Path(__file__).resolve().parents[1] / "custom_components" / "climado"
    translations = json.loads((component / "translations/en.json").read_text())
    for flow in ("config", "options"):
        errors = translations[flow]["error"]
        for key in ("invalid_aux", "thermostat_fixed", "same_feedback_entity", "unsupported_unit"):
            assert errors[key]
