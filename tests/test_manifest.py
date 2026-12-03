"""Static checks that mirror hassfest / HACS rules, so they fail locally first."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPONENT = ROOT / "custom_components" / "thermoshift"


def _manifest() -> dict:
    return json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))


def test_manifest_key_order() -> None:
    """hassfest: domain, name, then the remaining keys alphabetically."""
    keys = list(_manifest())
    assert keys[:2] == ["domain", "name"]
    assert keys[2:] == sorted(keys[2:])


def test_manifest_values() -> None:
    manifest = _manifest()
    assert manifest["domain"] == "thermoshift"
    assert manifest["iot_class"] == "calculated"
    assert manifest["integration_type"] == "service"
    assert "weather" in manifest["dependencies"]


def test_hacs_json() -> None:
    hacs = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))
    assert hacs["content_in_root"] is False
    assert "filename" not in hacs


def test_brand_icon_exists() -> None:
    assert (COMPONENT / "brand" / "icon.png").is_file()


def test_translations_match_strings() -> None:
    strings = (COMPONENT / "strings.json").read_text(encoding="utf-8")
    en = (COMPONENT / "translations" / "en.json").read_text(encoding="utf-8")
    assert json.loads(strings) == json.loads(en)
