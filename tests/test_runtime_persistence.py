"""FR-L5d: command state survives an entry reload and a restart.

Aeolus used to keep "I turned this on" only in memory. After a reload (every
Space or Actuator edit causes one) or a restart it no longer knew which
devices it had started, so it never turned them off, restarted the runtime
cap, dropped an unanswered command and forgot a manual override.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from fakes import CO2, FAN, FakeSwitches, keep_fresh, kinds, setup_zone
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.aeolus.const import DOMAIN
from custom_components.aeolus.engine import AeolusEngine


async def _reload(hass: HomeAssistant, entry):
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    engine = entry.runtime_data.engine
    return engine, next(iter(engine.actuators))


async def _evaluate(hass: HomeAssistant, engine, when) -> None:
    keep_fresh(engine, when)
    engine._evaluate(when)
    await hass.async_block_till_done()


async def test_fan_started_before_a_reload_is_still_turned_off_after_it(
    hass: HomeAssistant,
) -> None:
    dev = FakeSwitches(hass, FAN)
    entry, engine, aid = await setup_zone(hass, wired=True)
    assert hass.states.get(FAN).state == "on"
    started = engine.actuator_runtime(aid).on_since

    # CO2 has come down into the hysteresis band: under the engage threshold but
    # not yet at release. Only the latch held by the running engine keeps the fan
    # on, and a reload starts without that latch.
    hass.states.async_set(CO2, "900")
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "on"

    engine2, aid2 = await _reload(hass, entry)
    rt = engine2.actuator_runtime(aid2)
    assert rt.commanded_on is True  # remembered
    assert rt.on_since == started
    assert hass.states.get(FAN).state == "on"  # min-on still holds it

    await _evaluate(hass, engine2, dt_util.utcnow() + timedelta(minutes=11))
    assert dev.sent("turn_off") == 1
    assert hass.states.get(FAN).state == "off"


async def test_runtime_cap_keeps_counting_across_a_reload(hass: HomeAssistant) -> None:
    dev = FakeSwitches(hass, FAN)
    entry, engine, aid = await setup_zone(hass, wired=True)
    started = engine.actuator_runtime(aid).on_since
    assert started is not None

    engine2, aid2 = await _reload(hass, entry)  # CO2 still high
    assert engine2.actuator_runtime(aid2).on_since == started
    assert dev.sent("turn_on") == 1  # not commanded a second time

    await _evaluate(hass, engine2, started + timedelta(minutes=121))
    assert "runtime_capped" in kinds(engine2)
    assert hass.states.get(FAN).state == "off"


async def test_fan_found_off_when_aeolus_loads_is_let_go_if_not_needed(
    hass: HomeAssistant,
) -> None:
    """Found off, and nobody is known to have switched it off: that is not a
    manual override. Once the "off" has held it is accepted, and with no demand
    the fan simply stays off."""
    dev = FakeSwitches(hass, FAN)
    entry, _, _ = await setup_zone(hass, wired=True)
    assert hass.states.get(FAN).state == "on"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(FAN, "off")  # went off while Aeolus was not running
    hass.states.async_set(CO2, "900")  # and the Space no longer asks for it
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    engine2 = entry.runtime_data.engine
    aid2 = next(iter(engine2.actuators))
    rt = engine2.actuator_runtime(aid2)
    assert rt.commanded_on is True  # an "off" this fresh is not acted on yet
    assert engine2.actuator_is_overridden(aid2, dt_util.utcnow()) is False

    await _evaluate(hass, engine2, dt_util.utcnow() + timedelta(minutes=11))
    assert rt.commanded_on is False
    assert rt.on_since is None
    assert rt.unconfirmed == frozenset()
    assert "override" not in kinds(engine2)
    assert dev.sent("turn_on") == 1  # never started again


async def test_fan_found_off_when_aeolus_loads_is_started_again_on_demand(
    hass: HomeAssistant,
) -> None:
    dev = FakeSwitches(hass, FAN)
    entry, _, _ = await setup_zone(hass, wired=True)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(FAN, "off")  # CO2 is still high
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    engine2 = entry.runtime_data.engine
    await _evaluate(hass, engine2, dt_util.utcnow() + timedelta(minutes=11))
    assert hass.states.get(FAN).state == "on"
    assert dev.sent("turn_on") == 2
    assert "override" not in kinds(engine2)


async def test_fan_someone_switched_on_is_untouched_by_a_reload_while_not_needed(
    hass: HomeAssistant,
) -> None:
    dev = FakeSwitches(hass, FAN, state="on")
    entry, _, _ = await setup_zone(hass, co2="650", wired=True)  # no demand

    engine2, _ = await _reload(hass, entry)
    for minutes in (1, 20, 60, 240):
        await _evaluate(hass, engine2, dt_util.utcnow() + timedelta(minutes=minutes))
    assert dev.calls == []
    assert hass.states.get(FAN).state == "on"


async def test_unanswered_off_is_still_retried_after_a_reload(
    hass: HomeAssistant,
) -> None:
    dev = FakeSwitches(hass, FAN)
    entry, engine, aid = await setup_zone(hass, wired=True)
    t0 = engine.actuator_runtime(aid).last_change
    hass.states.async_set(CO2, "900")  # no demand once reloaded
    await hass.async_block_till_done()

    dev.mode[FAN] = "raise"
    off_at = t0 + timedelta(seconds=601)  # past min-on
    engine.command_actuator(aid, False, off_at)
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "on"  # the off failed
    assert engine.actuator_runtime(aid).awaiting_confirm is True

    engine2, aid2 = await _reload(hass, entry)
    rt = engine2.actuator_runtime(aid2)
    assert rt.commanded_on is False
    assert rt.awaiting_confirm is True
    assert rt.send_attempts == 1

    dev.mode[FAN] = "ok"
    await _evaluate(hass, engine2, off_at + timedelta(seconds=61))
    assert dev.sent("turn_off") == 2
    assert hass.states.get(FAN).state == "off"


async def test_manual_override_is_still_respected_after_a_reload(
    hass: HomeAssistant,
) -> None:
    dev = FakeSwitches(hass, FAN)
    entry, engine, aid = await setup_zone(hass, wired=True)
    hass.states.async_set(FAN, "off")  # switched off by hand
    await hass.async_block_till_done()
    until = engine.actuator_runtime(aid).overridden_until
    assert until is not None

    engine2, aid2 = await _reload(hass, entry)  # CO2 still high
    assert hass.states.get(FAN).state == "off"
    assert dev.sent("turn_on") == 1  # not switched straight back on
    assert engine2.actuator_runtime(aid2).overridden_until == until
    assert engine2.actuator_is_overridden(aid2, dt_util.utcnow()) is True

    await _evaluate(hass, engine2, until + timedelta(seconds=1))
    assert hass.states.get(FAN).state == "on"


async def test_saved_state_that_cannot_be_used_is_ignored(
    hass: HomeAssistant, hass_storage
) -> None:
    FakeSwitches(hass, FAN)
    entry, engine, aid = await setup_zone(hass)
    key = f"{DOMAIN}.{entry.entry_id}.runtime"

    for data in (
        "nonsense",
        {"actuators": ["not", "a", "mapping"]},
        {
            "actuators": {
                "gone": {"commanded_setpoint": 100},  # actuator no longer exists
                aid: {"commanded_setpoint": "lots", "on_since": "yesterday-ish"},
            }
        },
        {"actuators": {aid: {"commanded_setpoint": 100, "on_since": "not a time"}}},
        {"actuators": {aid: {"commanded_setpoint": 250}}},
        {"actuators": {aid: {"commanded_setpoint": 100, "on_since": 1797324863}}},
        {  # a time without a UTC offset cannot be compared with the clock
            "actuators": {
                aid: {"commanded_setpoint": 100, "on_since": "2026-01-01T00:00:00"}
            }
        },
    ):
        hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": data}
        fresh = AeolusEngine(
            hass, entry.entry_id, dict(engine.spaces), dict(engine.actuators)
        )
        await fresh.async_load_runtime()
        fresh.async_start()
        try:
            rt = fresh.actuator_runtime(aid)
            assert rt is not None
            assert rt.commanded_setpoint == 0
            assert rt.on_since is None
            assert set(fresh._act_runtime) == {aid}
        finally:
            fresh.async_stop()


async def test_command_state_is_written_to_storage(
    hass: HomeAssistant, hass_storage
) -> None:
    FakeSwitches(hass, FAN)
    entry, engine, aid = await setup_zone(hass, wired=True)
    await engine.async_save_runtime()

    saved = hass_storage[f"{DOMAIN}.{entry.entry_id}.runtime"]["data"]["actuators"]
    assert saved[aid]["commanded_setpoint"] == 100
    assert saved[aid]["on_since"] is not None
    assert saved[aid]["unconfirmed"] == []
    assert saved[aid]["entities"] == [FAN]


async def test_storage_is_written_only_when_the_state_changes(
    hass: HomeAssistant,
) -> None:
    FakeSwitches(hass, FAN)
    _, engine, _ = await setup_zone(hass, wired=True)
    store = engine._runtime_store()

    with patch.object(
        store, "async_delay_save", wraps=store.async_delay_save
    ) as schedule:
        for seconds in (1, 61, 121, 181):
            await _evaluate(hass, engine, dt_util.utcnow() + timedelta(seconds=seconds))
        assert schedule.call_count == 0  # same state, no disk write

        hass.states.async_set(FAN, "off")  # a manual override changes it
        await hass.async_block_till_done()
        assert schedule.call_count == 1


async def test_device_not_reporting_yet_at_startup_keeps_its_saved_state(
    hass: HomeAssistant,
) -> None:
    """At startup the actuator's own integration is often not loaded yet."""
    dev = FakeSwitches(hass, FAN)
    entry, engine, aid = await setup_zone(hass, wired=True)
    started = engine.actuator_runtime(aid).on_since

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_remove(FAN)  # no state at all yet
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    engine2 = entry.runtime_data.engine
    aid2 = next(iter(engine2.actuators))
    rt = engine2.actuator_runtime(aid2)
    assert rt.commanded_on is True
    assert rt.on_since == started

    hass.states.async_set(FAN, "on")  # its integration loads; still running
    await hass.async_block_till_done()
    assert engine2.actuator_is_overridden(aid2, dt_util.utcnow()) is False
    assert "override" not in kinds(engine2)
    assert dev.sent("turn_on") == 1


def test_saved_wait_without_a_send_time_is_dropped() -> None:
    from custom_components.aeolus.runtime import ActuatorRuntime

    rt = ActuatorRuntime.from_store({"commanded_setpoint": 0, "unconfirmed": [FAN]})
    assert rt is not None
    assert rt.awaiting_confirm is False
