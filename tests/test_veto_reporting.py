"""FR-G3 reporting: the veto log, the action history and diagnostics name the
Spaces the outdoor-air veto applies to, not every Space the actuator serves.

The veto itself is decided per (actuator, Space) pair, because each Space has
its own threshold. One fan serving a strict Space and a lenient one can be
blocked for the first and free for the second.
"""

from __future__ import annotations

import logging

import pytest
from homeassistant.config_entries import ConfigSubentry, ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.aeolus.const import (
    CONF_ACTUATOR_ENTITY,
    CONF_CO2_SENSORS,
    CONF_OUTDOOR_AQ_ENTITY,
    CONF_OUTDOOR_AQ_THRESHOLD,
    CONF_SERVED_SPACES,
    DOMAIN,
)
from custom_components.aeolus.diagnostics import async_get_config_entry_diagnostics

FAN = "input_boolean.fan"


def _space(title: str, sensor: str, threshold: float) -> ConfigSubentryData:
    return ConfigSubentryData(
        subentry_type="space",
        title=title,
        unique_id=None,
        data={
            CONF_CO2_SENSORS: [sensor],
            "target_ppm": 800,
            "high_ppm": 1000,
            CONF_OUTDOOR_AQ_ENTITY: "sensor.outdoor_pm",
            CONF_OUTDOOR_AQ_THRESHOLD: threshold,
        },
    )


async def _setup(
    hass: HomeAssistant,
    *,
    outdoor_pm: str = "20",
    co2_b: str = "650",
    serve: bool = True,
):
    """Room A (veto above 10) and Room B (veto above 50) share one exhaust fan."""
    await async_setup_component(hass, "input_boolean", {"input_boolean": {"fan": {}}})
    hass.states.async_set("sensor.a_co2", "650")
    hass.states.async_set("sensor.b_co2", co2_b)
    hass.states.async_set("sensor.outdoor_pm", outdoor_pm)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        data={},
        subentries_data=[
            _space("Room A", "sensor.a_co2", 10.0),
            _space("Room B", "sensor.b_co2", 50.0),
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    engine = entry.runtime_data.engine
    ids = {space.name: sid for sid, space in engine.spaces.items()}

    sub = ConfigSubentry(
        data={
            CONF_ACTUATOR_ENTITY: FAN,
            "mechanism": "exhaust",
            CONF_SERVED_SPACES: [ids["Room A"], ids["Room B"]] if serve else [],
        },
        subentry_type="actuator",
        title="Fan",
        unique_id=None,
    )
    hass.config_entries.async_add_subentry(entry, sub)
    await hass.async_block_till_done()
    return entry, engine, ids, sub.subentry_id


def _veto_actions(engine) -> list[tuple[str, list[str]]]:
    """(action, spaces) for veto records, oldest first."""
    return [
        (a.action, a.spaces)
        for a in reversed(engine.recent_actions)
        if a.action.startswith("veto_")
    ]


async def test_veto_names_only_the_space_it_applies_to(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="custom_components.aeolus"):
        _, engine, _, _ = await _setup(hass)  # outdoor 20: over A's 10, under B's 50

    assert _veto_actions(engine) == [("veto_engaged", ["Room A"])]
    record = next(a for a in engine.recent_actions if a.action == "veto_engaged")
    assert "Room A" in record.message
    assert "Room B" not in record.message

    veto_logs = [r.getMessage() for r in caplog.records if "veto" in r.getMessage()]
    assert veto_logs, "expected the veto to be logged"
    assert all("Room A" in line and "Room B" not in line for line in veto_logs)


async def test_each_space_engages_and_clears_on_its_own(hass: HomeAssistant) -> None:
    _, engine, _, _ = await _setup(hass)

    hass.states.async_set("sensor.outdoor_pm", "60")  # now over B's threshold too
    engine.request_evaluation()
    await hass.async_block_till_done()

    hass.states.async_set("sensor.outdoor_pm", "30")  # back under B's, still over A's
    engine.request_evaluation()
    await hass.async_block_till_done()

    hass.states.async_set("sensor.outdoor_pm", "5")  # clean
    engine.request_evaluation()
    await hass.async_block_till_done()

    assert _veto_actions(engine) == [
        ("veto_engaged", ["Room A"]),
        ("veto_engaged", ["Room B"]),
        ("veto_cleared", ["Room B"]),
        ("veto_cleared", ["Room A"]),
    ]


async def test_diagnostics_list_the_vetoed_spaces(hass: HomeAssistant) -> None:
    entry, _, _, _ = await _setup(hass)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    actuator = diag["actuators"][0]
    assert actuator["outdoor_air_vetoed"] is True
    assert actuator["outdoor_air_vetoed_spaces"] == ["Room A"]


async def test_veto_through_a_tier_only_link_is_reported(hass: HomeAssistant) -> None:
    """A tier can name an actuator that does not list the Space as served. The
    veto blocks that pairing too, so it has to be reported."""
    _, engine, ids, aid = await _setup(hass, serve=False)
    assert _veto_actions(engine) == []  # not wired to any Space yet

    engine.spaces[ids["Room A"]].metrics[0].tiers[0].setpoints[aid] = 100
    engine.request_evaluation()
    await hass.async_block_till_done()
    assert _veto_actions(engine) == [("veto_engaged", ["Room A"])]


async def test_space_that_is_not_vetoed_still_gets_ventilation(
    hass: HomeAssistant,
) -> None:
    """The veto on Room A must not stop the fan answering Room B's high CO2."""
    _, engine, _, _ = await _setup(hass, co2_b="1200")
    assert hass.states.get(FAN).state == "on"
    assert _veto_actions(engine) == [("veto_engaged", ["Room A"])]
