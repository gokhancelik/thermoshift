"""Pytest configuration and shared fixtures.

Two kinds of tests live here:

* Pure-logic tests (price adapters, planners, models). Those modules must not
  import ``homeassistant``, so they run anywhere, including on Windows
  without the HA test harness.
* Integration tests that need the real ``hass`` fixture from
  ``pytest-homeassistant-custom-component``. Mark them with
  ``pytestmark = requires_ha``; they are skipped when the harness is absent
  (it is always installed on CI).
"""

from __future__ import annotations

import pytest

try:
    import pytest_homeassistant_custom_component  # noqa: F401

    HAS_HA_FIXTURES = True
except ImportError:
    HAS_HA_FIXTURES = False

requires_ha = pytest.mark.skipif(
    not HAS_HA_FIXTURES,
    reason="needs pytest-homeassistant-custom-component",
)


if HAS_HA_FIXTURES:

    @pytest.fixture(autouse=True)
    def auto_enable_custom_integrations(  # type: ignore[misc]
        enable_custom_integrations,  # type: ignore[name-defined]
    ) -> None:
        """Enable custom component discovery for HA test fixtures."""
