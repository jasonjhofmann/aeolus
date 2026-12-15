"""Scenarios an adversarial review broke, kept as tests.

Unlike the focused suites, these run the way a house does: the real control
tick, sensors that report on their own, the real Management switch and Mode
select, more than one Space, and devices that are missing at startup and only
then report. Each one failed before its fix.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from fakes import (
    CO2,
    FAN,
    FAN_B,
    FakeSwitches,
    aeolus_entity,
    kinds,
    run,
    setup_zone,
    zone_id,
)
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    SERVICE_CLOSE_COVER,
    SERVICE_OPEN_COVER,
)
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.aeolus.const import (
    CONF_ACTUATOR_ENTITIES,
    CONF_ACTUATOR_ENTITY,
    CONF_OUTDOOR_AQ_ENTITY,
    CONF_OUTDOOR_AQ_THRESHOLD,
    CONF_OVERRIDE_GRACE_MIN,
    CONF_REARM_INTERVAL,
    DOMAIN,
    OFF_VERIFY_SEC,
)
from custom_components.aeolus.engine import OVERRIDE_WINDOW, AeolusEngine
from custom_components.aeolus.runtime import ActuatorRuntime

GROUP = {CONF_ACTUATOR_ENTITIES: [FAN, FAN_B]}


def _engine(entry):
    engine = entry.runtime_data.engine
    return engine, next(iter(engine.actuators))


async def _reload(hass: HomeAssistant, entry):
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    return _engine(entry)


async def _report(hass: HomeAssistant, entity_id: str, *states: str) -> None:
    for state in states:
        hass.states.async_set(entity_id, state)
        await hass.async_block_till_done()


async def _seconds(hass: HomeAssistant, engine, freezer, seconds: int) -> None:
    """Let less than a control tick's worth of time pass, then tick."""
    freezer.tick(timedelta(seconds=seconds))
    engine._async_tick(dt_util.utcnow())
    await hass.async_block_till_done()


async def _restart(
    hass: HomeAssistant,
    entry,
    *,
    fan: str | None,
    co2: str | None,
    gone: tuple[str, ...] = (FAN, CO2),
):
    """Stop Aeolus and start it again the way a Home Assistant restart does: the
    device and the sensor have no state yet when Aeolus sets up. `fan` and `co2`
    are what they report once their own integrations have loaded (None: nothing).
    """
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    for entity_id in gone:
        hass.states.async_remove(entity_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    engine, aid = _engine(entry)
    if fan is not None:
        await _report(hass, FAN, "unavailable", fan)
    if co2 is not None:
        hass.states.async_set(CO2, co2)
        await hass.async_block_till_done()
    return engine, aid


# --- command confirmation (FR-L5c) -------------------------------------------


async def _group_with_a_dead_member(hass: HomeAssistant):
    dev = FakeSwitches(hass, FAN, FAN_B)
    hass.states.async_set(FAN_B, "unavailable")
    dev.mode[FAN_B] = "drop"  # Home Assistant drops calls to an unavailable entity
    _, engine, aid = await setup_zone(hass, wired=True, **GROUP)
    assert hass.states.get(FAN).state == "on"
    return dev, engine, aid


async def test_dead_group_member_does_not_stop_a_hand_started_fan_being_respected(
    hass: HomeAssistant, freezer
) -> None:
    dev, engine, aid = await _group_with_a_dead_member(hass)
    await run(hass, engine, freezer, 30, 650, step=5)  # demand ends: Aeolus stops it
    assert hass.states.get(FAN).state == "off"
    await run(hass, engine, freezer, 120, 650, step=5)

    sent = len(dev.calls)
    hass.states.async_set(FAN, "on")  # someone switches it on
    await hass.async_block_till_done()
    assert engine.actuator_is_overridden(aid, dt_util.utcnow()) is True
    await run(hass, engine, freezer, 90, 650)
    assert hass.states.get(FAN).state == "on"
    assert dev.calls[sent:] == []


async def test_dead_group_member_does_not_stop_a_manual_off_being_respected(
    hass: HomeAssistant, freezer
) -> None:
    dev, engine, aid = await _group_with_a_dead_member(hass)
    await run(hass, engine, freezer, 5, 1200)

    sent = len(dev.calls)
    hass.states.async_set(
        FAN, "off"
    )  # someone switches it off; the room still needs it
    await hass.async_block_till_done()
    assert engine.actuator_is_overridden(aid, dt_util.utcnow()) is True
    await run(hass, engine, freezer, 20, 1200)
    assert hass.states.get(FAN).state == "off"
    assert dev.calls[sent:] == []


async def test_lost_off_at_the_runtime_cap_is_retried(
    hass: HomeAssistant, freezer
) -> None:
    dev = FakeSwitches(hass, FAN)
    _, engine, _ = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 119, 1200)

    dev.mode[FAN] = "drop"  # the command that matters is lost
    await run(hass, engine, freezer, 2, 1200)
    assert "runtime_capped" in kinds(engine)
    lost = dev.sent("turn_off")
    assert lost >= 1
    assert hass.states.get(FAN).state == "on"

    dev.mode[FAN] = "ok"  # the room still needs air, so an ON is waiting its turn
    await run(hass, engine, freezer, 3, 1200)
    assert dev.sent("turn_off") > lost
    assert hass.states.get(FAN).state == "off"


async def test_window_closed_by_hand_while_opening_is_an_override(
    hass: HomeAssistant,
) -> None:
    opens = async_mock_service(hass, "cover", SERVICE_OPEN_COVER)
    async_mock_service(hass, "cover", SERVICE_CLOSE_COVER)
    hass.states.async_set("cover.window", "closed")
    _, engine, aid = await setup_zone(
        hass, **{CONF_ACTUATOR_ENTITY: "cover.window", "mechanism": "window"}
    )
    t0 = dt_util.utcnow()
    engine.command_actuator(aid, True, t0)
    await hass.async_block_till_done()
    hass.states.async_set("cover.window", "opening")  # the opener acknowledges
    await hass.async_block_till_done()

    hass.states.async_set("cover.window", "closed")  # someone stops and closes it
    await hass.async_block_till_done()
    assert engine.actuator_is_overridden(aid, dt_util.utcnow()) is True
    engine.command_actuator(aid, True, t0 + timedelta(minutes=5))
    await hass.async_block_till_done()
    assert len(opens) == 1  # not re-opened


async def test_fan_offline_for_a_whole_cycle_is_left_alone_when_it_returns_on(
    hass: HomeAssistant, freezer
) -> None:
    """Aeolus never saw it run, so it has nothing to turn off."""
    dev = FakeSwitches(hass, FAN)
    hass.states.async_set(FAN, "unavailable")
    dev.mode[FAN] = "drop"
    _, engine, _ = await setup_zone(hass, wired=True)  # ON sent into the void
    await run(hass, engine, freezer, 30, 650, step=5)  # and then OFF
    await run(hass, engine, freezer, 240, 650, step=10)

    dev.mode[FAN] = "ok"
    sent = len(dev.calls)
    hass.states.async_set(FAN, "on")  # back online, running: someone's doing
    await hass.async_block_till_done()
    await run(hass, engine, freezer, 60, 650)
    assert hass.states.get(FAN).state == "on"
    assert dev.calls[sent:] == []


async def test_fan_that_went_offline_while_running_is_stopped_when_it_returns(
    hass: HomeAssistant, freezer
) -> None:
    """The other side of the same coin: Aeolus did see this one run."""
    dev = FakeSwitches(hass, FAN)
    _, engine, _ = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 15, 1200)
    assert hass.states.get(FAN).state == "on"

    hass.states.async_set(FAN, "unavailable")
    dev.mode[FAN] = "drop"
    await run(hass, engine, freezer, 30, 650, step=5)  # OFF is lost
    dev.mode[FAN] = "ok"
    hass.states.async_set(FAN, "on")  # back online, still running
    await hass.async_block_till_done()
    await run(hass, engine, freezer, 3, 650)
    assert hass.states.get(FAN).state == "off"


async def test_rearm_during_a_flap_inside_the_grace_period_is_not_an_override(
    hass: HomeAssistant,
) -> None:
    FakeSwitches(hass, FAN)
    _, engine, aid = await setup_zone(
        hass, **{CONF_OVERRIDE_GRACE_MIN: 5, CONF_REARM_INTERVAL: 1}
    )
    t0 = dt_util.utcnow()
    engine.command_actuator(aid, True, t0)
    await hass.async_block_till_done()

    hass.states.async_set(FAN, "off")  # a flap begins
    await hass.async_block_till_done()
    engine.command_actuator(aid, True, t0 + timedelta(minutes=2))  # re-arm re-sends
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "on"  # and the device is back

    engine._evaluate(t0 + timedelta(minutes=8))  # past the grace period
    assert engine.actuator_is_overridden(aid, t0 + timedelta(minutes=8)) is False
    assert "override" not in kinds(engine)


# --- override and resume (FR-L7) ---------------------------------------------


async def test_attribute_updates_do_not_keep_the_override_window_open(
    hass: HomeAssistant, freezer
) -> None:
    dev = FakeSwitches(hass, FAN)
    _, engine, _ = await setup_zone(hass, wired=True)
    hass.states.async_set(FAN, "off")  # switched off by hand
    await hass.async_block_till_done()

    for n in range(7):  # the device keeps reporting, state unchanged
        await run(hass, engine, freezer, 5, 1200)
        hass.states.async_set(FAN, hass.states.get(FAN).state, {"reports": n})
        await hass.async_block_till_done()
    assert kinds(engine).count("override") == 1
    assert "override_ended" in kinds(engine)
    assert hass.states.get(FAN).state == "on"
    assert dev.sent("turn_on") == 2


async def test_hand_started_fan_reporting_attributes_logs_one_override(
    hass: HomeAssistant, freezer
) -> None:
    dev = FakeSwitches(hass, FAN)
    _, engine, _ = await setup_zone(hass, co2="650", wired=True)
    hass.states.async_set(FAN, "on")  # switched on by hand
    await hass.async_block_till_done()

    for n in range(20):
        await run(hass, engine, freezer, 5, 650)
        hass.states.async_set(FAN, "on", {"reports": n})
        await hass.async_block_till_done()
    assert kinds(engine).count("override") == 1
    assert dev.calls == []


async def test_second_manual_change_restarts_the_override_window(
    hass: HomeAssistant, freezer
) -> None:
    """Thirty minutes from the last time someone touched it, not the first."""
    FakeSwitches(hass, FAN)
    _, engine, _ = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 15, 900)  # still needed (inside the deadband)
    assert hass.states.get(FAN).state == "on"
    hass.states.async_set(FAN, "off")  # switched off by hand
    await hass.async_block_till_done()

    await run(hass, engine, freezer, 29, 650)  # the air clears meanwhile
    hass.states.async_set(FAN, "on")  # switched on again, a minute before the end
    await hass.async_block_till_done()
    await run(hass, engine, freezer, 25, 650)
    assert hass.states.get(FAN).state == "on"  # still theirs

    await run(hass, engine, freezer, 8, 650)
    assert hass.states.get(FAN).state == "off"  # Aeolus has it back, and stops it


async def test_override_ending_while_the_fan_is_unreachable_waits_for_it(
    hass: HomeAssistant, freezer
) -> None:
    """A fan that is unreachable when the window ends is not assumed to be off."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await setup_zone(hass, wired=True, **{CONF_OVERRIDE_GRACE_MIN: 2})
    started = engine.actuator_runtime(aid).on_since
    hass.states.async_set(FAN, "off")  # a cloud device drops out: off, then gone
    await hass.async_block_till_done()
    await run(hass, engine, freezer, 3, 1200)
    hass.states.async_set(FAN, "unavailable")
    await hass.async_block_till_done()
    await run(hass, engine, freezer, 35, 1200)  # the window ends meanwhile
    assert "override_ended" in kinds(engine)

    hass.states.async_set(FAN, "on")  # it was running all along
    await hass.async_block_till_done()
    rt = engine.actuator_runtime(aid)
    assert rt.commanded_on is True
    assert rt.on_since == started
    assert kinds(engine).count("override") == 1

    await run(hass, engine, freezer, 15, 650)  # so Aeolus still stops it
    assert hass.states.get(FAN).state == "off"
    assert dev.sent("turn_off") == 1


# --- restart and reload (FR-L5d) ---------------------------------------------


async def test_reload_with_two_spaces_leaves_a_running_fan_running(
    hass: HomeAssistant, freezer
) -> None:
    dev = FakeSwitches(hass, FAN)
    entry, engine, aid = await setup_zone(hass, wired=True, two_spaces=True)
    started = engine.actuator_runtime(aid).on_since
    await run(hass, engine, freezer, 15, 1200)

    engine2, aid2 = await _reload(hass, entry)
    assert dev.calls == [("turn_on", FAN)]
    assert hass.states.get(FAN).state == "on"
    assert engine2.actuator_runtime(aid2).on_since == started
    await run(hass, engine2, freezer, 5, 1200)
    assert dev.calls == [("turn_on", FAN)]


async def test_restart_leaves_a_running_fan_running_until_the_sensor_reports(
    hass: HomeAssistant, freezer
) -> None:
    dev = FakeSwitches(hass, FAN)
    entry, engine, aid = await setup_zone(hass, wired=True)
    started = engine.actuator_runtime(aid).on_since
    await run(hass, engine, freezer, 15, 1200)

    engine2, aid2 = await _restart(hass, entry, fan="on", co2=None)
    await run(hass, engine2, freezer, 5)  # the sensor's integration is slow
    assert dev.calls == [("turn_on", FAN)]
    assert hass.states.get(FAN).state == "on"
    assert engine2.space_reason(zone_id(engine2)) == (
        "Waiting for the first reading since start — keeping Fan running"
    )

    await run(hass, engine2, freezer, 5, 1200)  # first reading: still needed
    assert dev.calls == [("turn_on", FAN)]
    assert engine2.actuator_runtime(aid2).on_since == started

    await run(hass, engine2, freezer, 15, 650)  # and it is still Aeolus's to stop
    assert hass.states.get(FAN).state == "off"


async def test_restart_stops_a_running_fan_when_the_sensor_never_comes_back(
    hass: HomeAssistant, freezer
) -> None:
    """The hold after a restart is the stale-sensor timeout, not forever."""
    FakeSwitches(hass, FAN)
    entry, engine, _ = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 15, 1200)

    engine2, _ = await _restart(hass, entry, fan="on", co2=None)
    await run(hass, engine2, freezer, 29)
    assert hass.states.get(FAN).state == "on"
    await run(hass, engine2, freezer, 3)
    assert hass.states.get(FAN).state == "off"


async def test_fan_found_off_after_a_restart_is_started_again_not_yielded_to(
    hass: HomeAssistant, freezer
) -> None:
    dev = FakeSwitches(hass, FAN)
    entry, engine, _ = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 15, 1200)

    engine2, aid2 = await _restart(hass, entry, fan="off", co2="1200")
    assert "override" not in kinds(engine2)
    assert engine2.actuator_is_overridden(aid2, dt_util.utcnow()) is False
    await run(hass, engine2, freezer, 4, 1200)
    assert dev.sent("turn_on") == 1  # the "off" is not acted on until it has held
    await run(hass, engine2, freezer, 2, 1200)
    assert hass.states.get(FAN).state == "on"
    assert dev.sent("turn_on") == 2


async def test_hand_started_fan_seen_after_a_restart_is_not_a_new_override(
    hass: HomeAssistant, freezer
) -> None:
    dev = FakeSwitches(hass, FAN, state="on")  # on before Aeolus ever ran
    entry, engine, _ = await setup_zone(hass, co2="650", wired=True)
    await run(hass, engine, freezer, 5, 650)

    engine2, _ = await _restart(hass, entry, fan="on", co2="650")
    await run(hass, engine2, freezer, 60, 650, step=5)
    assert "override" not in kinds(engine2)
    assert dev.calls == []
    assert hass.states.get(FAN).state == "on"


async def test_management_off_is_honored_by_a_reload(
    hass: HomeAssistant, freezer
) -> None:
    dev = FakeSwitches(hass, FAN)
    entry, engine, _ = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 5, 1200)
    management = aeolus_entity(hass, "switch", f"{entry.entry_id}_management")
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": management}, blocking=True
    )
    await run(hass, engine, freezer, 30, 650, step=5)  # paused: fan left as it is
    assert dev.calls == [("turn_on", FAN)]

    engine2, _ = await _reload(hass, entry)
    assert engine2.paused is True
    await run(hass, engine2, freezer, 5, 650)
    assert dev.calls == [("turn_on", FAN)]


async def test_management_off_stops_a_reload_starting_a_fan(
    hass: HomeAssistant, freezer
) -> None:
    dev = FakeSwitches(hass, FAN)
    entry, engine, _ = await setup_zone(hass, co2="650", wired=True)
    management = aeolus_entity(hass, "switch", f"{entry.entry_id}_management")
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": management}, blocking=True
    )
    await run(hass, engine, freezer, 5, 1200)  # air gets bad while paused
    assert dev.calls == []

    engine2, _ = await _reload(hass, entry)
    await run(hass, engine2, freezer, 5, 1200)
    assert dev.calls == []


async def test_monitor_mode_stops_a_reload_starting_a_fan(
    hass: HomeAssistant, freezer
) -> None:
    dev = FakeSwitches(hass, FAN)
    entry, engine, _ = await setup_zone(hass, co2="650", wired=True)
    mode = aeolus_entity(hass, "select", f"{zone_id(engine)}_mode")
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": mode, "option": "monitor"},
        blocking=True,
    )
    await run(hass, engine, freezer, 5, 1200)
    assert dev.calls == []

    engine2, _ = await _reload(hass, entry)
    await run(hass, engine2, freezer, 5, 1200)
    assert dev.calls == []


async def test_manual_off_inside_the_grace_period_survives_a_reload(
    hass: HomeAssistant, freezer
) -> None:
    dev = FakeSwitches(hass, FAN)
    entry, engine, _ = await setup_zone(
        hass, wired=True, **{CONF_OVERRIDE_GRACE_MIN: 5}
    )
    await run(hass, engine, freezer, 15, 1200)
    hass.states.async_set(FAN, "off")  # switched off by hand
    await hass.async_block_till_done()
    await run(hass, engine, freezer, 1, 1200)

    engine2, aid2 = await _reload(hass, entry)  # before the override is confirmed
    await run(hass, engine2, freezer, 10, 1200)
    assert dev.sent("turn_on") == 1  # not switched back on
    assert engine2.actuator_is_overridden(aid2, dt_util.utcnow()) is True


async def test_actuator_pointed_at_another_device_does_not_claim_it(
    hass: HomeAssistant, freezer
) -> None:
    dev = FakeSwitches(hass, FAN, FAN_B)
    entry, engine, aid = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 15, 900)  # running, inside the deadband
    assert engine.actuator_runtime(aid).commanded_on is True
    hass.states.async_set(FAN_B, "on")  # a different fan, switched on by hand

    subentry = entry.subentries[aid]
    hass.config_entries.async_update_subentry(
        entry, subentry, data={**subentry.data, CONF_ACTUATOR_ENTITY: FAN_B}
    )
    await hass.async_block_till_done()
    engine2, aid2 = _engine(entry)
    assert engine2.actuators[aid2].entity_id == FAN_B
    assert engine2.actuator_runtime(aid2).commanded_on is False

    await run(hass, engine2, freezer, 60, 650, step=5)
    assert hass.states.get(FAN_B).state == "on"
    assert ("turn_off", FAN_B) not in dev.calls


async def test_saved_times_from_the_future_are_pulled_back(
    hass: HomeAssistant, hass_storage
) -> None:
    """A clock that was wrong when the state was saved must not pin an override
    open for decades or hide a running fan from the runtime cap."""
    FakeSwitches(hass, FAN, state="on")
    entry, _, aid = await setup_zone(hass, co2="650", wired=True)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    key = f"{DOMAIN}.{entry.entry_id}.runtime"
    record = hass_storage[key]["data"]["actuators"][aid]
    record.update(
        commanded_setpoint=100,
        on_since="2099-01-01T00:00:00+00:00",
        last_change="2099-01-01T00:00:00+00:00",
        overridden_until="2099-01-01T00:00:00+00:00",
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    engine2, aid2 = _engine(entry)
    rt = engine2.actuator_runtime(aid2)
    now = dt_util.utcnow()
    assert rt.on_since is not None and rt.on_since <= now
    assert rt.last_change is not None and rt.last_change <= now
    assert rt.overridden_until is not None
    assert rt.overridden_until <= now + OVERRIDE_WINDOW


# --- second review ------------------------------------------------------------


@pytest.mark.parametrize("grace", [0, 2])
async def test_placeholder_off_at_startup_does_not_orphan_a_running_fan(
    hass: HomeAssistant, freezer, grace: int
) -> None:
    """A wrapper entity (a template fan, a group) says "off" until the device
    behind it has loaded. That is not the fan having stopped."""
    dev = FakeSwitches(hass, FAN)
    entry, engine, aid = await setup_zone(
        hass, wired=True, **{CONF_OVERRIDE_GRACE_MIN: grace}
    )
    started = engine.actuator_runtime(aid).on_since
    await run(hass, engine, freezer, 15, 1200)

    engine2, aid2 = await _restart(hass, entry, fan="off", co2=None)
    await _seconds(hass, engine2, freezer, 120)  # a slow two minutes
    await _report(hass, FAN, "on")  # it never stopped
    rt = engine2.actuator_runtime(aid2)
    assert rt.commanded_on is True
    assert rt.on_since == started
    assert "override" not in kinds(engine2)
    assert dev.calls == [("turn_on", FAN)]  # nothing was sent meanwhile

    await run(hass, engine2, freezer, 30, 650, step=5)  # so Aeolus can still stop it
    assert hass.states.get(FAN).state == "off"
    assert dev.sent("turn_off") == 1


@pytest.mark.parametrize("grace", [0, 2])
async def test_off_sent_into_a_dropout_is_resent_when_the_device_blips_through_off(
    hass: HomeAssistant, freezer, grace: int
) -> None:
    """unavailable -> off -> on is how some cloud devices come back. The "off"
    is not the answer to a command Home Assistant never delivered."""
    dev = FakeSwitches(hass, FAN)
    _, engine, _ = await setup_zone(
        hass, wired=True, **{CONF_OVERRIDE_GRACE_MIN: grace}
    )
    await run(hass, engine, freezer, 15, 1200)
    await _report(hass, FAN, "unavailable")
    dev.mode[FAN] = "drop"
    await run(hass, engine, freezer, 30, 650, step=5)  # OFF goes into the dropout
    assert dev.sent("turn_off") == 1

    dev.mode[FAN] = "ok"
    await _report(hass, FAN, "off", "on")
    await run(hass, engine, freezer, 20, 650)
    assert hass.states.get(FAN).state == "off"
    assert dev.sent("turn_off") == 2
    assert "override" not in kinds(engine)


@pytest.mark.parametrize("grace", [0, 5])
async def test_retrying_one_group_member_leaves_a_hand_started_member_alone(
    hass: HomeAssistant, freezer, grace: int
) -> None:
    dev = FakeSwitches(hass, FAN, FAN_B)
    _, engine, aid = await setup_zone(
        hass, wired=True, **GROUP, **{CONF_OVERRIDE_GRACE_MIN: grace}
    )
    await run(hass, engine, freezer, 15, 1200)
    dev.mode[FAN_B] = "drop"  # stays on and ignores commands
    await run(hass, engine, freezer, 16, 650)
    assert engine.actuator_runtime(aid).unconfirmed == {FAN_B}

    sent = len(dev.calls)
    await _report(hass, FAN, "on")  # someone switches the other one on
    await run(hass, engine, freezer, 60, 650)
    assert ("turn_off", FAN) not in dev.calls[sent:]
    assert hass.states.get(FAN).state == "on"
    assert ("turn_off", FAN_B) in dev.calls[sent:]  # the deaf one is still retried


async def test_retrying_one_group_member_does_not_undo_a_manual_off_of_another(
    hass: HomeAssistant, freezer
) -> None:
    dev = FakeSwitches(hass, FAN, FAN_B)
    dev.mode[FAN_B] = "drop"  # stays off and ignores commands
    _, engine, aid = await setup_zone(
        hass, wired=True, **GROUP, **{CONF_OVERRIDE_GRACE_MIN: 5}
    )
    await run(hass, engine, freezer, 2, 1200)
    assert engine.actuator_runtime(aid).unconfirmed == {FAN_B}

    sent = len(dev.calls)
    await _report(hass, FAN, "off")  # switched off by hand
    await run(hass, engine, freezer, 4, 1200)  # still inside the grace period
    assert ("turn_on", FAN) not in dev.calls[sent:]
    assert hass.states.get(FAN).state == "off"


async def test_new_run_after_a_confirmed_stop_starts_a_new_runtime_clock(
    hass: HomeAssistant, freezer
) -> None:
    FakeSwitches(hass, FAN)
    _, engine, aid = await setup_zone(hass, wired=True)
    started = engine.actuator_runtime(aid).on_since
    await run(hass, engine, freezer, 60, 1200)
    await run(hass, engine, freezer, 20, 650)
    assert hass.states.get(FAN).state == "off"
    assert engine.actuator_runtime(aid).on_since is None

    await run(hass, engine, freezer, 10, 1200)
    assert engine.actuator_runtime(aid).on_since > started + timedelta(minutes=80)


async def test_group_found_off_after_a_restart_is_not_started_without_a_reading(
    hass: HomeAssistant, freezer
) -> None:
    dev = FakeSwitches(hass, FAN, FAN_B)
    entry, engine, _ = await setup_zone(hass, wired=True, **GROUP)
    await run(hass, engine, freezer, 15, 1200)
    original = list(dev.calls)

    engine2, _ = await _restart(
        hass, entry, fan="off", co2=None, gone=(FAN, FAN_B, CO2)
    )
    await run(hass, engine2, freezer, 2)  # one member has loaded, the other not
    await _report(hass, FAN_B, "unavailable", "off")
    await run(hass, engine2, freezer, 5)
    assert dev.calls == original  # no reading: nothing is started

    await run(hass, engine2, freezer, 4, 1200)  # the reading says it is needed
    assert hass.states.get(FAN).state == "on"
    assert hass.states.get(FAN_B).state == "on"


async def test_rearm_does_not_start_a_fan_after_a_restart_without_a_reading(
    hass: HomeAssistant, freezer
) -> None:
    dev = FakeSwitches(hass, FAN)
    entry, engine, _ = await setup_zone(hass, wired=True, **{CONF_REARM_INTERVAL: 1})
    await run(hass, engine, freezer, 15, 1200)
    original = list(dev.calls)

    engine2, _ = await _restart(hass, entry, fan=None, co2=None)
    await run(hass, engine2, freezer, 2)  # re-arm comes due before the fan loads
    await _report(hass, FAN, "unavailable", "off")
    await run(hass, engine2, freezer, 8)
    assert dev.calls == original
    assert hass.states.get(FAN).state == "off"


async def test_startup_hold_does_not_cover_a_fan_started_after_the_start(
    hass: HomeAssistant, freezer
) -> None:
    """A Space whose sensor is dead must not keep a fan running that another
    Space started and no longer needs."""
    FakeSwitches(hass, FAN)
    _, engine, _ = await setup_zone(
        hass,
        co2="650",
        wired=True,
        two_spaces=True,
        other_co2="unavailable",
        serves_other=True,
    )
    await run(hass, engine, freezer, 10, 1200)  # started well after the start
    assert hass.states.get(FAN).state == "on"
    await run(hass, engine, freezer, 15, 650)  # 25 min in: before the hold ends
    assert hass.states.get(FAN).state == "off"


async def test_startup_hold_gives_way_to_the_outdoor_air_veto(
    hass: HomeAssistant, freezer
) -> None:
    FakeSwitches(hass, FAN)
    hass.states.async_set("sensor.outdoor_pm", "5")
    entry, engine, _ = await setup_zone(
        hass,
        wired=True,
        space={
            CONF_OUTDOOR_AQ_ENTITY: "sensor.outdoor_pm",
            CONF_OUTDOOR_AQ_THRESHOLD: 30,
        },
    )
    await run(hass, engine, freezer, 15, 1200)

    hass.states.async_set("sensor.outdoor_pm", "80")  # smoke outside
    engine2, _ = await _restart(hass, entry, fan="on", co2=None)
    await run(hass, engine2, freezer, 2)
    assert hass.states.get(FAN).state == "off"


async def test_startup_hold_gives_way_to_a_metric_switched_to_monitor_only(
    hass: HomeAssistant, freezer
) -> None:
    FakeSwitches(hass, FAN)
    entry, engine, _ = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 15, 1200)

    engine2, _ = await _restart(hass, entry, fan="on", co2=None)
    engine2.set_metric_manage(zone_id(engine2), 0, False)
    await run(hass, engine2, freezer, 2)
    assert hass.states.get(FAN).state == "off"


async def test_pending_divergence_is_settled_when_the_grace_period_is_set_to_zero(
    hass: HomeAssistant, freezer
) -> None:
    FakeSwitches(hass, FAN)
    entry, engine, aid = await setup_zone(
        hass, wired=True, **{CONF_OVERRIDE_GRACE_MIN: 5}
    )
    await run(hass, engine, freezer, 15, 1200)
    await _report(hass, FAN, "off")  # switched off by hand; grace still running
    assert engine.actuator_runtime(aid).divergence_since is not None

    subentry = entry.subentries[aid]
    hass.config_entries.async_update_subentry(
        entry, subentry, data={**subentry.data, CONF_OVERRIDE_GRACE_MIN: 0}
    )
    await hass.async_block_till_done()
    engine2, aid2 = _engine(entry)
    await run(hass, engine2, freezer, 1, 1200)
    rt = engine2.actuator_runtime(aid2)
    assert rt.divergence_since is None
    assert engine2.actuator_is_overridden(aid2, dt_util.utcnow()) is True


async def test_override_ending_while_unreachable_then_found_off_is_started_again(
    hass: HomeAssistant, freezer
) -> None:
    dev = FakeSwitches(hass, FAN)
    _, engine, _ = await setup_zone(hass, wired=True)
    await _report(hass, FAN, "off", "unavailable")  # switched off, then unreachable
    await run(hass, engine, freezer, 35, 1200)  # the window ends meanwhile
    assert "override_ended" in kinds(engine)
    assert dev.sent("turn_on") == 1

    await _report(hass, FAN, "off")  # back, and still off
    await run(hass, engine, freezer, 7, 1200)
    assert hass.states.get(FAN).state == "on"
    assert kinds(engine).count("override") == 1


async def test_fan_that_came_back_on_before_its_on_was_delivered_is_still_stopped(
    hass: HomeAssistant,
) -> None:
    """Aeolus asked for it and it is running: Aeolus owes it an OFF, even though
    the ON itself was never delivered."""
    dev = FakeSwitches(hass, FAN)
    hass.states.async_set(FAN, "unavailable")
    dev.mode[FAN] = "drop"
    _, engine, aid = await setup_zone(hass)
    t0 = dt_util.utcnow()
    engine.command_actuator(aid, True, t0)  # goes nowhere
    await hass.async_block_till_done()
    await _report(hass, FAN, "on")  # it comes back running

    engine.command_actuator(aid, False, t0 + timedelta(seconds=601))  # dropped
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "on"
    dev.mode[FAN] = "ok"
    engine.command_actuator(aid, False, t0 + timedelta(seconds=700))
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "off"


async def test_saved_wait_for_an_entity_no_longer_controlled_is_dropped(
    hass: HomeAssistant, hass_storage
) -> None:
    FakeSwitches(hass, FAN, state="on")
    entry, engine, aid = await setup_zone(hass, co2="650", wired=True)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    key = f"{DOMAIN}.{entry.entry_id}.runtime"
    record = hass_storage[key]["data"]["actuators"][aid]
    record.update(
        commanded_setpoint=100,
        last_command_sent=dt_util.utcnow().isoformat(),
        unconfirmed=["input_boolean.removed"],
        undelivered=["input_boolean.removed"],
        send_attempts=3,
        entities=[FAN, "input_boolean.removed"],
    )
    assert ActuatorRuntime.from_store(record) is not None
    fresh = AeolusEngine(
        hass, entry.entry_id, dict(engine.spaces), dict(engine.actuators)
    )
    await fresh.async_load_runtime()
    rt = fresh._restored_runtime[aid]
    assert rt.commanded_on is True
    assert rt.unconfirmed == frozenset()
    assert rt.undelivered == frozenset()
    assert rt.send_attempts == 0


async def test_fan_found_off_at_startup_is_not_answered_with_an_on_at_once(
    hass: HomeAssistant, freezer
) -> None:
    """The sensor is already reporting high when the fan's placeholder "off"
    arrives. Aeolus gives the device a moment to say where it really is before
    sending anything."""
    dev = FakeSwitches(hass, FAN)
    entry, engine, _ = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 15, 1200)
    original = list(dev.calls)

    engine2, aid2 = await _restart(hass, entry, fan=None, co2="1200")
    await _report(hass, FAN, "unavailable", "off")
    engine2.request_evaluation()
    await hass.async_block_till_done()
    assert dev.calls == original
    await _report(hass, FAN, "on")  # it was running all along
    await run(hass, engine2, freezer, 5, 1200)
    assert dev.calls == original
    assert engine2.actuator_runtime(aid2).unconfirmed == frozenset()
    assert "command_retry" not in kinds(engine2)


async def test_runtime_cap_still_stops_a_fan_held_while_readings_are_awaited(
    hass: HomeAssistant, freezer
) -> None:
    FakeSwitches(hass, FAN)
    entry, engine, _ = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 115, 1200)

    engine2, _ = await _restart(hass, entry, fan="on", co2=None)
    await run(hass, engine2, freezer, 3)
    assert hass.states.get(FAN).state == "on"  # held: no reading yet
    await run(hass, engine2, freezer, 4)  # 122 min of running in all
    assert "runtime_capped" in kinds(engine2)
    assert hass.states.get(FAN).state == "off"


def test_saved_command_state_round_trips() -> None:
    now = dt_util.utcnow()
    rt = ActuatorRuntime(
        commanded_setpoint=66,
        on_since=now - timedelta(minutes=5),
        last_change=now - timedelta(minutes=5),
        last_command_sent=now - timedelta(minutes=1),
        overridden_until=now + timedelta(minutes=10),
        divergence_since=now - timedelta(seconds=30),
        unconfirmed=frozenset({FAN, FAN_B}),
        undelivered=frozenset({FAN_B}),
        reached=frozenset({FAN, FAN_B}),
        send_attempts=3,
    )
    assert ActuatorRuntime.from_store(rt.to_store()) == rt


async def test_off_never_delivered_is_sent_once_the_device_can_be_reached(
    hass: HomeAssistant, freezer
) -> None:
    """The OFF went out while the device was unreachable, so Home Assistant
    dropped it. The device comes back saying "off". That is not taken on trust:
    the OFF is delivered now that it can be, and only then is the matter closed."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 15, 1200)
    await _report(hass, FAN, "unavailable")
    dev.mode[FAN] = "drop"
    await run(hass, engine, freezer, 30, 650, step=5)
    assert dev.sent("turn_off") == 1
    assert engine.actuator_runtime(aid).undelivered == {FAN}

    dev.mode[FAN] = "ok"
    await _report(hass, FAN, "off")
    assert engine.actuator_runtime(aid).unconfirmed == {FAN}  # not believed yet
    await run(hass, engine, freezer, 20, 650)
    rt = engine.actuator_runtime(aid)
    assert dev.sent("turn_off") == 2
    assert rt.unconfirmed == frozenset()
    assert rt.undelivered == frozenset()
    assert rt.on_since is None


# --- third review ------------------------------------------------------------


async def test_window_stopped_while_closing_is_a_manual_change(
    hass: HomeAssistant,
) -> None:
    """A cover that has started closing has heard the command. If it ends up
    open, something stopped it, and Aeolus yields instead of closing it again
    on whoever did."""
    async_mock_service(hass, "cover", SERVICE_OPEN_COVER)
    closes = async_mock_service(hass, "cover", SERVICE_CLOSE_COVER)
    hass.states.async_set("cover.window", "closed")
    _, engine, aid = await setup_zone(
        hass, **{CONF_ACTUATOR_ENTITY: "cover.window", "mechanism": "window"}
    )
    t0 = dt_util.utcnow()
    engine.command_actuator(aid, True, t0)
    await hass.async_block_till_done()
    await _report(hass, "cover.window", "opening", "open")

    engine.command_actuator(aid, False, t0 + timedelta(minutes=11))
    await hass.async_block_till_done()
    await _report(hass, "cover.window", "closing", "open")
    assert engine.actuator_is_overridden(aid, dt_util.utcnow()) is True
    engine.command_actuator(aid, False, t0 + timedelta(minutes=13))
    await hass.async_block_till_done()
    assert len(closes) == 1


async def test_first_reading_while_a_wrapper_still_says_off_does_not_orphan_the_fan(
    hass: HomeAssistant, freezer
) -> None:
    """A restart late in a cycle: the first reading asks for nothing while the
    fan's entity still shows its placeholder "off". That is not taken for the
    fan having stopped; the OFF is sent again once the fan shows itself."""
    dev = FakeSwitches(hass, FAN)
    entry, engine, _ = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 15, 1200)
    await run(hass, engine, freezer, 10, 900)  # inside the deadband: still running
    assert hass.states.get(FAN).state == "on"

    dev.mode[FAN] = "drop"  # the device behind the wrapper has not loaded
    engine2, aid2 = await _restart(hass, entry, fan="off", co2="900")
    assert engine2.actuator_runtime(aid2).unconfirmed == {FAN}
    dev.mode[FAN] = "ok"
    await _report(hass, FAN, "on")  # it never stopped
    await run(hass, engine2, freezer, 10, 650)
    assert hass.states.get(FAN).state == "off"
    assert "override" not in kinds(engine2)


async def test_unanswered_off_survives_a_restart_through_a_placeholder_off(
    hass: HomeAssistant, freezer
) -> None:
    dev = FakeSwitches(hass, FAN)
    entry, engine, aid = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 15, 1200)
    dev.mode[FAN] = "drop"  # stays on and ignores the OFF
    await run(hass, engine, freezer, 20, 650)
    assert engine.actuator_runtime(aid).unconfirmed == {FAN}

    engine2, aid2 = await _restart(hass, entry, fan="off", co2=None)
    assert engine2.actuator_runtime(aid2).unconfirmed == {FAN}  # not believed
    dev.mode[FAN] = "ok"
    await _report(hass, FAN, "on")
    await run(hass, engine2, freezer, 20, 650)
    assert hass.states.get(FAN).state == "off"
    assert "override" not in kinds(engine2)


@pytest.mark.parametrize("grace", [0, 2])
async def test_off_that_failed_is_resent_when_the_device_blips_through_off(
    hass: HomeAssistant, freezer, grace: int
) -> None:
    """The OFF was sent while the device still looked reachable, and the call
    failed. The outage then shows as unavailable, "off", and the true "on"."""
    dev = FakeSwitches(hass, FAN)
    _, engine, _ = await setup_zone(
        hass, wired=True, **{CONF_OVERRIDE_GRACE_MIN: grace}
    )
    await run(hass, engine, freezer, 15, 1200)
    dev.mode[FAN] = "raise"
    await run(hass, engine, freezer, 15, 650)
    assert hass.states.get(FAN).state == "on"

    await _report(hass, FAN, "unavailable", "off", "on")
    dev.mode[FAN] = "ok"
    await run(hass, engine, freezer, 30, 650)
    assert hass.states.get(FAN).state == "off"
    assert "override" not in kinds(engine)


async def test_off_after_a_dropout_is_believed_once_it_has_held(
    hass: HomeAssistant, freezer
) -> None:
    """The other side of the rule: a device that comes back off and stays off
    is off. The wait ends by itself, without another command."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 15, 1200)
    dev.mode[FAN] = "raise"
    await run(hass, engine, freezer, 15, 650)
    sent = dev.sent("turn_off")

    dev.mode[FAN] = "ok"
    await _report(hass, FAN, "unavailable", "off")
    rt = engine.actuator_runtime(aid)
    assert rt.unconfirmed == {FAN}
    await _seconds(hass, engine, freezer, OFF_VERIFY_SEC - 30)
    assert rt.unconfirmed == {FAN}
    await _seconds(hass, engine, freezer, 31)
    assert rt.unconfirmed == frozenset()
    assert dev.sent("turn_off") == sent
    assert "override" not in kinds(engine)


@pytest.mark.parametrize("reading", [None, 650])
async def test_fan_switched_on_by_hand_after_a_restart_found_it_off_is_left_alone(
    hass: HomeAssistant, freezer, reading: int | None
) -> None:
    dev = FakeSwitches(hass, FAN)
    entry, engine, _ = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 15, 1200)

    engine2, aid2 = await _restart(hass, entry, fan="off", co2=None)  # really off
    await run(hass, engine2, freezer, 4)
    assert engine2.actuator_runtime(aid2).commanded_on is True  # not believed yet
    await run(hass, engine2, freezer, 2)
    assert engine2.actuator_runtime(aid2).commanded_on is False  # accepted as off
    sent = len(dev.calls)
    await _report(hass, FAN, "on")  # someone switches it on
    assert engine2.actuator_is_overridden(aid2, dt_util.utcnow()) is True
    await run(hass, engine2, freezer, 40, reading)
    assert dev.calls[sent:] == []
    assert hass.states.get(FAN).state == "on"


async def test_fan_found_off_and_started_again_begins_a_new_run(
    hass: HomeAssistant, freezer
) -> None:
    FakeSwitches(hass, FAN)
    entry, engine, aid = await setup_zone(hass, wired=True)
    started = engine.actuator_runtime(aid).on_since
    await run(hass, engine, freezer, 100, 1200)

    engine2, aid2 = await _restart(hass, entry, fan="off", co2="1200")
    await run(hass, engine2, freezer, 7, 1200)
    assert hass.states.get(FAN).state == "on"
    assert engine2.actuator_runtime(aid2).on_since > started + timedelta(minutes=100)
    await run(hass, engine2, freezer, 30, 1200)  # 137 min after the first start
    assert "runtime_capped" not in kinds(engine2)
    assert hass.states.get(FAN).state == "on"


async def test_no_off_is_believed_while_home_assistant_is_still_starting(
    hass: HomeAssistant, freezer
) -> None:
    """A slow start: the wrapper says "off" for ten minutes before the device
    behind it has loaded. Nothing is concluded from that."""
    dev = FakeSwitches(hass, FAN)
    entry, engine, aid = await setup_zone(hass, wired=True)
    started = engine.actuator_runtime(aid).on_since
    await run(hass, engine, freezer, 15, 1200)

    hass.set_state(CoreState.starting)
    engine2, aid2 = await _restart(hass, entry, fan="off", co2=None)
    await run(hass, engine2, freezer, 10)
    rt = engine2.actuator_runtime(aid2)
    assert rt.commanded_on is True
    await _report(hass, FAN, "on")
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert rt.on_since == started
    assert "override" not in kinds(engine2)
    assert dev.calls == [("turn_on", FAN)]

    await run(hass, engine2, freezer, 30, 650, step=5)
    assert hass.states.get(FAN).state == "off"


async def test_fan_still_off_once_home_assistant_has_started_is_accepted_as_off(
    hass: HomeAssistant, freezer
) -> None:
    FakeSwitches(hass, FAN)
    entry, engine, _ = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 15, 1200)

    hass.set_state(CoreState.starting)
    engine2, aid2 = await _restart(hass, entry, fan="off", co2=None)
    await run(hass, engine2, freezer, 10)
    rt = engine2.actuator_runtime(aid2)
    assert rt.commanded_on is True

    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    await _seconds(hass, engine2, freezer, OFF_VERIFY_SEC - 30)
    assert rt.commanded_on is True  # the wait runs from the end of the start
    await _seconds(hass, engine2, freezer, 31)
    assert rt.commanded_on is False
    assert rt.on_since is None
    assert "override" not in kinds(engine2)


async def test_longer_confirmation_delay_lengthens_the_wait_before_an_off_is_believed(
    hass: HomeAssistant, freezer
) -> None:
    """A device known to report late: its override confirmation delay also sets
    how long a just-reported "off" has to hold."""
    dev = FakeSwitches(hass, FAN)
    entry, engine, aid = await setup_zone(
        hass, wired=True, **{CONF_OVERRIDE_GRACE_MIN: 8}
    )
    started = engine.actuator_runtime(aid).on_since
    await run(hass, engine, freezer, 15, 1200)

    engine2, aid2 = await _restart(hass, entry, fan="off", co2=None)
    await run(hass, engine2, freezer, 7)  # longer than the default wait
    rt = engine2.actuator_runtime(aid2)
    assert rt.commanded_on is True
    await _report(hass, FAN, "on")
    assert rt.on_since == started
    assert "override" not in kinds(engine2)
    assert dev.calls == [("turn_on", FAN)]


async def test_off_that_follows_on_is_believed_at_once(
    hass: HomeAssistant, freezer
) -> None:
    """Only an "off" straight after an unreadable state is held back. Once the
    device has shown itself, its next "off" is an ordinary answer."""
    FakeSwitches(hass, FAN)
    entry, engine, _ = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 15, 1200)

    engine2, aid2 = await _restart(hass, entry, fan="off", co2=None)
    await _seconds(hass, engine2, freezer, 30)
    await _report(hass, FAN, "on")  # the placeholder is over
    rt = engine2.actuator_runtime(aid2)
    await _seconds(hass, engine2, freezer, 30)
    engine2.command_actuator(aid2, False, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "off"
    assert rt.unconfirmed == frozenset()


# --- fourth review pass -----------------------------------------------------


async def _until_off_commanded(hass: HomeAssistant, engine, freezer, rt) -> None:
    for _ in range(40):
        await run(hass, engine, freezer, 1, 650)
        if not rt.commanded_on:
            return
    raise AssertionError("the OFF was never commanded")


async def _management(hass: HomeAssistant, entry, on: bool) -> None:
    entity = aeolus_entity(hass, "switch", f"{entry.entry_id}_management")
    await hass.services.async_call(
        "switch", "turn_on" if on else "turn_off", {"entity_id": entity}, blocking=True
    )
    await hass.async_block_till_done()


@pytest.mark.parametrize("rearm", [None, 5])
async def test_fan_that_dropped_out_mid_run_is_still_stopped_when_it_returns(
    hass: HomeAssistant, freezer, rearm
) -> None:
    """The fan answered the ON, then went offline while running. With a re-arm
    interval the ON is re-sent into the dropout and goes unanswered, which must
    not make the fan look as if it never ran: the OFF is still owed to it."""
    dev = FakeSwitches(hass, FAN)
    extra = {CONF_REARM_INTERVAL: rearm} if rearm else {}
    _, engine, aid = await setup_zone(hass, wired=True, **extra)
    await run(hass, engine, freezer, 15, 1200)
    rt = engine.actuator_runtime(aid)
    assert rt.unconfirmed == frozenset()  # the ON was answered

    hass.states.async_set(FAN, "unavailable")
    dev.mode[FAN] = "drop"
    await run(hass, engine, freezer, 10, 1200)
    if rearm:
        assert rt.unconfirmed == {FAN}  # the re-arm went into the dropout
    await run(hass, engine, freezer, 30, 650, step=5)  # the OFF is lost
    assert rt.commanded_on is False

    dev.mode[FAN] = "ok"
    hass.states.async_set(FAN, "on")  # back, and still running
    await run(hass, engine, freezer, 5, 650)
    assert hass.states.get(FAN).state == "off"
    assert "override" not in kinds(engine)


async def test_fan_that_took_the_on_then_dropped_out_before_reporting_is_stopped(
    hass: HomeAssistant, freezer
) -> None:
    """The ON went to a device that could be reached, which dropped offline
    before it reported on. Unlike a device that was offline for the whole run,
    this one may well be running: the OFF is owed to it when it returns."""
    dev = FakeSwitches(hass, FAN)
    dev.mode[FAN] = "drop"
    _, engine, aid = await setup_zone(hass, wired=True)
    rt = engine.actuator_runtime(aid)
    assert rt.unconfirmed == {FAN}
    assert rt.undelivered == frozenset()
    assert rt.reached == {FAN}

    await _report(hass, FAN, "unavailable")
    await run(hass, engine, freezer, 30, 650, step=5)
    assert rt.commanded_on is False
    dev.mode[FAN] = "ok"
    await _report(hass, FAN, "on")
    await run(hass, engine, freezer, 5, 650)
    assert hass.states.get(FAN).state == "off"
    assert "override" not in kinds(engine)


@pytest.mark.parametrize("reload", [False, True])
async def test_reload_between_an_on_and_its_answer_keeps_the_command(
    hass: HomeAssistant, freezer, reload
) -> None:
    """Editing the configuration reloads Aeolus. A slow device that has not yet
    reported on is still owed its answer afterwards: it is not taken to be off,
    so its late "on" is the answer, not someone's manual change."""
    dev = FakeSwitches(hass, FAN)
    freezer.tick(timedelta(minutes=30))  # off for a long time: a believed off
    dev.mode[FAN] = "drop"
    entry, engine, aid = await setup_zone(hass, wired=True)
    assert engine.actuator_runtime(aid).unconfirmed == {FAN}

    freezer.tick(timedelta(seconds=20))
    if reload:
        engine, aid = await _reload(hass, entry)
    rt = engine.actuator_runtime(aid)
    assert rt.commanded_on is True
    assert rt.unconfirmed == {FAN}
    freezer.tick(timedelta(seconds=20))
    await _report(hass, FAN, "on")  # the late answer
    dev.mode[FAN] = "ok"
    assert rt.unconfirmed == frozenset()
    assert "override" not in kinds(engine)

    await run(hass, engine, freezer, 40, 650)
    assert hass.states.get(FAN).state == "off"
    assert "override" not in kinds(engine)


async def test_wait_on_an_unverified_off_closes_while_aeolus_is_paused(
    hass: HomeAssistant, freezer
) -> None:
    """Closing a wait sends nothing, so it happens while Aeolus is paused too.
    Otherwise the wait is still open when control resumes, and a fan someone
    has switched on since is switched off as if it had ignored the OFF."""
    dev = FakeSwitches(hass, FAN)
    entry, engine, aid = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 15, 1200)
    rt = engine.actuator_runtime(aid)
    dev.mode[FAN] = "drop"
    await _until_off_commanded(hass, engine, freezer, rt)
    await _report(hass, FAN, "unavailable", "off")  # off, but not believed yet
    assert rt.unconfirmed == {FAN}

    await _management(hass, entry, False)
    await run(hass, engine, freezer, 10, 650)
    assert rt.unconfirmed == frozenset()  # the off held: the wait is over

    dev.mode[FAN] = "ok"
    sent = len(dev.calls)
    await _report(hass, FAN, "on")  # by hand
    await run(hass, engine, freezer, 10, 650)
    await _management(hass, entry, True)
    await run(hass, engine, freezer, 5, 650)
    assert hass.states.get(FAN).state == "on"
    assert dev.calls[sent:] == []


async def test_device_that_blips_while_off_does_not_keep_the_wait_open(
    hass: HomeAssistant, freezer
) -> None:
    """A device that drops out for a moment every few minutes and comes back
    off was off before each dropout too. Only the first "off" needs verifying;
    the later ones must not restart the clock, or the wait never closes."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 15, 1200)
    rt = engine.actuator_runtime(aid)
    dev.mode[FAN] = "drop"
    await _until_off_commanded(hass, engine, freezer, rt)
    await _report(hass, FAN, "unavailable", "off")
    dev.mode[FAN] = "ok"
    for _ in range(3):  # a short dropout every 4 minutes
        await run(hass, engine, freezer, 4, 650)
        await _report(hass, FAN, "unavailable", "off")
    await run(hass, engine, freezer, 1, 650)
    assert rt.unconfirmed == frozenset()

    sent = len(dev.calls)
    await _report(hass, FAN, "on")  # by hand
    await run(hass, engine, freezer, 5, 650)
    assert hass.states.get(FAN).state == "on"
    assert dev.calls[sent:] == []


async def test_off_stays_unverified_across_a_dropout_inside_the_wait(
    hass: HomeAssistant, freezer
) -> None:
    """The other half of the rule above: a dropout does not make an "off" that
    is still being verified count as verified."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await setup_zone(hass, wired=True)
    await run(hass, engine, freezer, 15, 1200)
    rt = engine.actuator_runtime(aid)
    dev.mode[FAN] = "drop"
    await _until_off_commanded(hass, engine, freezer, rt)
    await _report(hass, FAN, "unavailable", "off")
    await _seconds(hass, engine, freezer, 60)
    await _report(hass, FAN, "unavailable", "off")  # blips inside the 5 minutes
    await _seconds(hass, engine, freezer, 60)
    assert rt.unconfirmed == {FAN}  # still not believed

    dev.mode[FAN] = "ok"
    await _report(hass, FAN, "on")  # it was running all along
    await run(hass, engine, freezer, 3, 650)
    assert hass.states.get(FAN).state == "off"
    assert "override" not in kinds(engine)


@pytest.mark.parametrize("flap", [False, True])
async def test_group_member_found_off_is_started_despite_a_flap_on_the_other(
    hass: HomeAssistant, freezer, flap
) -> None:
    """One member of a group is found off after a restart. A dropout on the
    other member, inside its confirmation delay, must not make Aeolus forget
    the first: it is still started again once its "off" is believed."""
    FakeSwitches(hass, FAN, FAN_B)
    entry, engine, _ = await setup_zone(
        hass, wired=True, **GROUP, **{CONF_OVERRIDE_GRACE_MIN: 8}
    )
    await run(hass, engine, freezer, 15, 1200)
    engine2, aid2 = await _restart(
        hass, entry, fan="on", co2="1200", gone=(FAN, FAN_B, CO2)
    )
    await _report(hass, FAN_B, "unavailable", "off")  # this one really is off
    assert aid2 in engine2._found_off
    await run(hass, engine2, freezer, 2, 1200)
    if flap:
        await _report(hass, FAN, "unavailable", "off")
        await run(hass, engine2, freezer, 1, 1200)
        assert aid2 in engine2._found_off  # not forgotten while that is timed
        await _report(hass, FAN, "on")  # back inside the confirmation delay
    await run(hass, engine2, freezer, 15, 1200)
    assert hass.states.get(FAN_B).state == "on"
    assert aid2 not in engine2._found_off
    assert "override" not in kinds(engine2)


async def test_group_member_back_from_a_dropout_is_not_kept_waiting_by_the_other(
    hass: HomeAssistant, freezer
) -> None:
    """One member ignores the OFF, so its retries have backed off to 15 minutes.
    The other was unreachable when the OFF went out. Nothing has been sent to
    it yet, so when it returns, still running, it gets the OFF at once."""
    dev = FakeSwitches(hass, FAN, FAN_B)
    _, engine, aid = await setup_zone(hass, wired=True, **GROUP)
    await run(hass, engine, freezer, 15, 1200)
    rt = engine.actuator_runtime(aid)
    hass.states.async_set(FAN_B, "unavailable")
    dev.mode[FAN_B] = "drop"
    dev.mode[FAN] = "drop"
    await _until_off_commanded(hass, engine, freezer, rt)
    assert rt.unconfirmed == {FAN, FAN_B}
    assert rt.undelivered == {FAN_B}
    await run(hass, engine, freezer, 20, 650)
    assert rt.send_attempts >= 4  # the deaf member's retries have backed off

    dev.mode[FAN_B] = "ok"
    await _report(hass, FAN_B, "on")  # reachable again, still running
    await run(hass, engine, freezer, 1, 650)
    assert hass.states.get(FAN_B).state == "off"
    assert rt.unconfirmed == {FAN}
    assert rt.undelivered == frozenset()


async def test_group_member_found_off_while_the_other_still_owes_an_answer(
    hass: HomeAssistant, freezer
) -> None:
    """After a restart one member is found off while the other has still not
    answered the ON from before. The command is kept, so the late "on" from the
    second is its answer and not someone's manual change, and both are stopped
    when the space no longer needs them."""
    dev = FakeSwitches(hass, FAN, FAN_B)
    freezer.tick(timedelta(minutes=30))
    dev.mode[FAN_B] = "drop"  # slow to act on the ON
    entry, engine, aid = await setup_zone(hass, wired=True, **GROUP)
    await run(hass, engine, freezer, 12, 1200)
    assert engine.actuator_runtime(aid).unconfirmed == {FAN_B}

    engine2, aid2 = await _restart(hass, entry, fan="off", co2=None, gone=(FAN, CO2))
    rt = engine2.actuator_runtime(aid2)
    assert rt.unconfirmed == {FAN_B}
    await run(hass, engine2, freezer, 6)  # no reading yet: nothing is sent
    assert rt.commanded_on is True
    assert rt.unconfirmed == {FAN, FAN_B}  # the one found off is owed the ON too

    dev.mode[FAN_B] = "ok"
    await _report(hass, FAN_B, "on")  # the late answer
    assert "override" not in kinds(engine2)
    await run(hass, engine2, freezer, 5, 650)
    assert hass.states.get(FAN_B).state == "off"
    assert hass.states.get(FAN).state == "off"
    assert "override" not in kinds(engine2)


async def test_fan_that_returned_running_then_dropped_out_again_is_still_stopped(
    hass: HomeAssistant, freezer
) -> None:
    """The ON went out while the fan was unreachable; it came back running, so
    the command counts as answered and the run is Aeolus's. If it then drops out
    again and a re-arm goes unanswered, the OFF is still owed to it."""
    dev = FakeSwitches(hass, FAN)
    hass.states.async_set(FAN, "unavailable")
    dev.mode[FAN] = "drop"
    _, engine, aid = await setup_zone(hass, wired=True, **{CONF_REARM_INTERVAL: 5})
    rt = engine.actuator_runtime(aid)
    assert rt.undelivered == {FAN}
    assert rt.reached == frozenset()

    await _report(hass, FAN, "on")  # back, and running
    assert rt.unconfirmed == frozenset()
    assert rt.reached == {FAN}
    await run(hass, engine, freezer, 12, 1200)

    hass.states.async_set(FAN, "unavailable")
    await run(hass, engine, freezer, 10, 1200)
    assert rt.unconfirmed == {FAN}  # the re-arm went into the dropout
    await run(hass, engine, freezer, 30, 650, step=5)
    assert rt.commanded_on is False

    dev.mode[FAN] = "ok"
    hass.states.async_set(FAN, "on")
    await run(hass, engine, freezer, 5, 650)
    assert hass.states.get(FAN).state == "off"
    assert "override" not in kinds(engine)


async def test_new_run_does_not_inherit_what_the_last_run_reached(
    hass: HomeAssistant, freezer
) -> None:
    """Which devices an ON reached is counted per run. A fan that ran last time
    but is offline for the whole of this run is left alone when it returns."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await setup_zone(hass, wired=True)
    rt = engine.actuator_runtime(aid)
    await run(hass, engine, freezer, 15, 1200)
    await run(hass, engine, freezer, 30, 650)  # first run over, fan off
    assert hass.states.get(FAN).state == "off"
    assert rt.commanded_on is False

    hass.states.async_set(FAN, "unavailable")
    dev.mode[FAN] = "drop"
    await run(hass, engine, freezer, 20, 1200)  # second run: never reaches it
    assert rt.commanded_on is True
    assert rt.reached == frozenset()
    await run(hass, engine, freezer, 30, 650, step=5)
    assert rt.commanded_on is False

    dev.mode[FAN] = "ok"
    sent = len(dev.calls)
    await _report(hass, FAN, "on")  # someone else switched it on
    await run(hass, engine, freezer, 5, 650)
    assert hass.states.get(FAN).state == "on"
    assert dev.calls[sent:] == []


async def test_off_from_before_the_last_command_is_verified_afresh_after_a_dropout(
    hass: HomeAssistant, freezer
) -> None:
    """The exception for a device that blips while off covers only an "off"
    seen since the last command. Here the fan was off, was sent an ON it took
    without reporting, dropped out, and was sent the OFF while unreachable. The
    "off" it shows on the way back is not the answer: it has been running."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await setup_zone(hass, wired=True)
    rt = engine.actuator_runtime(aid)
    await run(hass, engine, freezer, 15, 1200)
    dev.mode[FAN] = "drop"
    await _until_off_commanded(hass, engine, freezer, rt)
    await _report(hass, FAN, "unavailable", "off")  # first run ends via a dropout
    await run(hass, engine, freezer, 20, 650)
    assert rt.unconfirmed == frozenset()  # that off held, and was believed

    await run(hass, engine, freezer, 12, 1200)  # second run: the ON goes out
    assert rt.commanded_on is True
    assert rt.reached == {FAN}
    await _report(hass, FAN, "unavailable")  # drops out before reporting on
    await run(hass, engine, freezer, 30, 650, step=5)
    assert rt.commanded_on is False

    dev.mode[FAN] = "ok"
    await _report(hass, FAN, "off")  # back, through off ...
    assert rt.unconfirmed == {FAN}
    await _report(hass, FAN, "on")  # ... to running
    await run(hass, engine, freezer, 3, 650)
    assert hass.states.get(FAN).state == "off"
    assert "override" not in kinds(engine)
