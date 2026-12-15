"""Stand-in devices and a one-Space setup shared by the command tests."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigSubentry, ConfigSubentryData
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.aeolus.const import (
    CONF_ACTUATOR_ENTITIES,
    CONF_ACTUATOR_ENTITY,
    CONF_CO2_SENSORS,
    CONF_SERVED_SPACES,
    DOMAIN,
)

FAN = "input_boolean.fan"
FAN_B = "input_boolean.fan_b"
CO2 = "sensor.z_co2"
CO2_OTHER = "sensor.a_co2"  # a second Space's sensor; sorts and seeds first


class FakeSwitches:
    """Stand-in on/off devices. Per entity, a command can work ("ok"), raise
    ("raise"), or return without changing anything ("drop").

    They live in the input_boolean domain because Aeolus sets up its own switch
    platform, which would replace handlers registered under `switch`."""

    def __init__(self, hass: HomeAssistant, *entity_ids: str, state: str = "off"):
        self.hass = hass
        self.mode: dict[str, str] = dict.fromkeys(entity_ids, "ok")
        self.calls: list[tuple[str, str]] = []
        for entity_id in entity_ids:
            hass.states.async_set(entity_id, state)
        hass.services.async_register("input_boolean", "turn_on", self._handle)
        hass.services.async_register("input_boolean", "turn_off", self._handle)

    async def _handle(self, call: ServiceCall) -> None:
        entity_id = call.data["entity_id"]
        self.calls.append((call.service, entity_id))
        mode = self.mode[entity_id]
        if mode == "raise":
            raise HomeAssistantError("device did not answer")
        if mode == "ok":
            self.hass.states.async_set(
                entity_id, "on" if call.service == "turn_on" else "off"
            )

    def sent(self, service: str) -> int:
        return sum(1 for name, _ in self.calls if name == service)


async def setup_zone(
    hass: HomeAssistant,
    *,
    co2: str = "1200",
    wired: bool = False,
    two_spaces: bool = False,
    other_co2: str = "600",
    serves_other: bool = False,
    space: dict[str, Any] | None = None,
    **actuator: Any,
):
    """One Space ("Zone") and one exhaust actuator ("Fan").

    Not wired (default): the actuator serves no Space, so nothing is commanded
    until the test does it. Wired: the actuator serves the Space, as a user
    would configure it, so the control loop drives it and the wiring survives a
    reload. With the default high CO2 a wired fan is commanded on at once.

    two_spaces puts a second Space ("Other", clean air, served by nothing) ahead
    of "Zone", as in any real house with more than one room configured.
    serves_other makes the fan serve that Space too; other_co2 is its sensor's
    state ("unavailable" for a dead sensor). `space` adds options to "Zone".
    """
    hass.states.async_set(CO2, co2)
    data: dict[str, Any] = {"mechanism": "exhaust", **actuator}
    if CONF_ACTUATOR_ENTITIES not in data:
        data.setdefault(CONF_ACTUATOR_ENTITY, FAN)
    zone = ConfigSubentryData(
        subentry_type="space",
        title="Zone",
        unique_id=None,
        data={
            CONF_CO2_SENSORS: [CO2],
            "target_ppm": 800,
            "high_ppm": 1000,
            **(space or {}),
        },
    )
    subentries = [zone]
    if two_spaces:
        hass.states.async_set(CO2_OTHER, other_co2)
        subentries.insert(
            0,
            ConfigSubentryData(
                subentry_type="space",
                title="Other",
                unique_id=None,
                data={
                    CONF_CO2_SENSORS: [CO2_OTHER],
                    "target_ppm": 800,
                    "high_ppm": 1000,
                },
            ),
        )
    if not wired:
        subentries.append(
            ConfigSubentryData(
                subentry_type="actuator", title="Fan", unique_id=None, data=data
            )
        )
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=DOMAIN, data={}, subentries_data=subentries
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    engine = entry.runtime_data.engine
    if wired:
        served = [zone_id(engine)]
        if serves_other:
            served += [sid for sid in engine.spaces if sid not in served]
        hass.config_entries.async_add_subentry(
            entry,
            ConfigSubentry(
                data={**data, CONF_SERVED_SPACES: served},
                subentry_type="actuator",
                title="Fan",
                unique_id=None,
            ),
        )
        await hass.async_block_till_done()
    return entry, engine, next(iter(engine.actuators))


def kinds(engine) -> list[str]:
    """Recorded action kinds, newest first."""
    return [a.action for a in engine.recent_actions]


def zone_id(engine) -> str:
    """The id of the Space the fan serves."""
    return next(sid for sid, space in engine.spaces.items() if space.name == "Zone")


def keep_fresh(engine, when) -> None:
    """Stamp the CO2 reading as seen at a simulated time, so a test that jumps
    the clock forward is not stopped by the stale-sensor guard."""
    engine.metric_runtime(zone_id(engine), 0).member_seen[CO2] = when


async def run(hass, engine, freezer, minutes: int, co2=None, *, step: int = 1) -> None:
    """Let `minutes` pass the way they do in a running system: the clock moves,
    every sensor reports, and the engine's own control tick fires. `co2` sets
    the Zone's reading; None leaves the sensors silent."""
    for _ in range(0, minutes, step):
        freezer.tick(timedelta(minutes=step))
        if co2 is not None:
            hass.states.async_set(CO2, str(co2), force_update=True)
            other = hass.states.get(CO2_OTHER)
            if other is not None and other.state != "unavailable":
                hass.states.async_set(CO2_OTHER, other.state, force_update=True)
        engine._async_tick(dt_util.utcnow())
        await hass.async_block_till_done()


def aeolus_entity(hass: HomeAssistant, domain: str, unique_id: str) -> str:
    """Entity id of one of Aeolus's own entities, e.g. the Management switch."""
    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, unique_id)
    assert entity_id is not None, unique_id
    return entity_id
