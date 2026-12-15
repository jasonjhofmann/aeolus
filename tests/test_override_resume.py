"""FR-L7 "then resume": when the manual-override window ends, Aeolus takes the
actuator back. A fan it was running that someone switched off is turned on
again if the Space still needs it. A fan someone switched ON stays theirs.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from fakes import FAN, FAN_B, FakeSwitches, keep_fresh, kinds, run, setup_zone
from homeassistant.core import HomeAssistant

from custom_components.aeolus.const import (
    CONF_ACTUATOR_ENTITIES,
    CONF_OVERRIDE_GRACE_MIN,
    SpaceMode,
)


async def _running(hass: HomeAssistant, **actuator):
    """A fan Aeolus has turned on for a Space with high CO2."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await setup_zone(hass, wired=True, **actuator)
    assert hass.states.get(FAN).state == "on"
    return dev, engine, aid


async def _switch_off_by_hand(hass: HomeAssistant, engine, aid) -> datetime:
    """Returns when the override window that starts now will end."""
    hass.states.async_set(FAN, "off")
    await hass.async_block_till_done()
    until = engine.actuator_runtime(aid).overridden_until
    assert until is not None
    return until


async def _evaluate(hass: HomeAssistant, engine, when: datetime) -> None:
    keep_fresh(engine, when)
    engine._evaluate(when)
    await hass.async_block_till_done()


async def test_fan_switched_off_by_hand_is_turned_back_on_when_the_window_ends(
    hass: HomeAssistant,
) -> None:
    dev, engine, aid = await _running(hass)
    sid = next(iter(engine.spaces))
    until = await _switch_off_by_hand(hass, engine, aid)

    await _evaluate(hass, engine, until - timedelta(minutes=1))
    assert hass.states.get(FAN).state == "off"  # still yielding
    assert dev.sent("turn_on") == 1

    resume = until + timedelta(seconds=1)
    await _evaluate(hass, engine, resume)
    assert hass.states.get(FAN).state == "on"
    assert dev.sent("turn_on") == 2
    assert kinds(engine)[:2] == ["actuator_on", "override_ended"]  # newest first
    assert engine.actuator_runtime(aid).on_since == resume
    assert "Mitigating" in engine.space_reason(sid, resume)


async def test_reason_names_the_override_while_yielding(hass: HomeAssistant) -> None:
    _, engine, aid = await _running(hass)
    sid = next(iter(engine.spaces))
    until = await _switch_off_by_hand(hass, engine, aid)

    mid = until - timedelta(minutes=10)
    await _evaluate(hass, engine, mid)
    reason = engine.space_reason(sid, mid)
    assert "manual override" in reason
    assert "Mitigating" not in reason  # the fan is off; do not claim otherwise
    assert engine.space_active_actuator_names(sid, mid) == []


async def test_nothing_is_sent_when_the_window_ends_without_demand(
    hass: HomeAssistant,
) -> None:
    dev, engine, aid = await _running(hass)
    sid = next(iter(engine.spaces))
    until = await _switch_off_by_hand(hass, engine, aid)
    engine.spaces[sid].mode = SpaceMode.MONITOR  # the Space stops asking for air

    await _evaluate(hass, engine, until + timedelta(seconds=1))
    assert hass.states.get(FAN).state == "off"
    assert dev.sent("turn_on") == 1
    assert dev.sent("turn_off") == 0  # it is off already
    assert engine.actuator_runtime(aid).commanded_on is False
    assert kinds(engine)[0] == "override_ended"


async def test_fan_switched_on_by_hand_stays_on_while_no_space_needs_it(
    hass: HomeAssistant,
) -> None:
    """Aeolus does not turn off a fan it is not using. See the next test for
    what happens once a Space does need it."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await setup_zone(hass, co2="650", wired=True)  # no demand
    assert hass.states.get(FAN).state == "off"

    hass.states.async_set(FAN, "on")  # switched on by hand
    await hass.async_block_till_done()
    until = engine.actuator_runtime(aid).overridden_until
    assert until is not None

    for after in (timedelta(seconds=1), timedelta(hours=1), timedelta(hours=6)):
        await _evaluate(hass, engine, until + after)
    assert dev.calls == []
    assert hass.states.get(FAN).state == "on"
    assert kinds(engine).count("override_ended") == 1


async def test_hand_started_fan_is_taken_over_once_a_space_needs_it(
    hass: HomeAssistant, freezer
) -> None:
    """The limit of "left alone": a fan someone started is left running only
    until Aeolus needs that fan itself. From then on it is run like any other,
    which includes switching it off when the air is clean again."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await setup_zone(hass, co2="650", wired=True)
    hass.states.async_set(FAN, "on")  # switched on by hand
    await hass.async_block_till_done()
    await run(hass, engine, freezer, 35, 650)  # the override window passes
    assert dev.calls == []

    await run(hass, engine, freezer, 15, 1200, step=5)  # now the Space needs it
    assert engine.actuator_runtime(aid).commanded_on is True
    assert kinds(engine)[0] == "actuator_on"

    await run(hass, engine, freezer, 30, 650, step=5)  # and then it does not
    assert hass.states.get(FAN).state == "off"
    assert dev.sent("turn_off") == 1


async def test_runtime_cap_counts_from_the_resume(hass: HomeAssistant) -> None:
    """The fan was off during the override, so that time is not runtime."""
    _, engine, aid = await _running(hass)
    started = engine.actuator_runtime(aid).on_since
    until = await _switch_off_by_hand(hass, engine, aid)
    resume = until + timedelta(seconds=1)
    await _evaluate(hass, engine, resume)
    assert hass.states.get(FAN).state == "on"

    await _evaluate(hass, engine, started + timedelta(minutes=121))
    assert "runtime_capped" not in kinds(engine)
    assert hass.states.get(FAN).state == "on"

    await _evaluate(hass, engine, resume + timedelta(minutes=121))
    assert "runtime_capped" in kinds(engine)
    assert hass.states.get(FAN).state == "off"


async def test_fan_switched_back_on_by_hand_during_the_window_keeps_running(
    hass: HomeAssistant,
) -> None:
    dev, engine, aid = await _running(hass)
    started = engine.actuator_runtime(aid).on_since
    until = await _switch_off_by_hand(hass, engine, aid)
    hass.states.async_set(FAN, "on")  # changed their mind
    await hass.async_block_till_done()

    await _evaluate(hass, engine, until + timedelta(seconds=1))
    rt = engine.actuator_runtime(aid)
    assert hass.states.get(FAN).state == "on"
    assert dev.sent("turn_on") == 1  # nothing re-sent
    assert rt.commanded_on is True
    assert rt.on_since == started
    assert kinds(engine)[0] == "override_ended"


async def test_override_confirmed_after_a_grace_period_also_resumes(
    hass: HomeAssistant,
) -> None:
    dev, engine, aid = await _running(hass, **{CONF_OVERRIDE_GRACE_MIN: 2})
    hass.states.async_set(FAN, "off")
    await hass.async_block_till_done()
    since = engine.actuator_runtime(aid).divergence_since
    assert since is not None

    await _evaluate(hass, engine, since + timedelta(minutes=3))  # confirmed
    until = engine.actuator_runtime(aid).overridden_until
    assert until is not None
    assert hass.states.get(FAN).state == "off"
    assert dev.sent("turn_on") == 1

    await _evaluate(hass, engine, until + timedelta(seconds=1))
    assert hass.states.get(FAN).state == "on"


async def test_window_ending_while_paused_resumes_once_unpaused(
    hass: HomeAssistant,
) -> None:
    dev, engine, aid = await _running(hass)
    until = await _switch_off_by_hand(hass, engine, aid)

    engine.paused = True
    await _evaluate(hass, engine, until + timedelta(seconds=1))
    assert hass.states.get(FAN).state == "off"
    assert dev.sent("turn_on") == 1

    engine.paused = False
    await _evaluate(hass, engine, until + timedelta(minutes=2))
    assert hass.states.get(FAN).state == "on"


async def _group_with_one_member_switched_off(hass: HomeAssistant):
    dev = FakeSwitches(hass, FAN, FAN_B)
    _, engine, aid = await setup_zone(
        hass, wired=True, **{CONF_ACTUATOR_ENTITIES: [FAN, FAN_B]}
    )
    assert hass.states.get(FAN).state == hass.states.get(FAN_B).state == "on"
    hass.states.async_set(FAN_B, "off")  # one member switched off by hand
    await hass.async_block_till_done()
    until = engine.actuator_runtime(aid).overridden_until
    assert until is not None
    return dev, engine, aid, until


async def test_group_member_switched_off_comes_back_with_the_rest_still_on(
    hass: HomeAssistant,
) -> None:
    _, engine, aid, until = await _group_with_one_member_switched_off(hass)

    await _evaluate(hass, engine, until + timedelta(seconds=1))
    assert hass.states.get(FAN).state == "on"
    assert hass.states.get(FAN_B).state == "on"
    assert engine.actuator_runtime(aid).awaiting_confirm is False


async def test_group_is_turned_off_whole_when_the_demand_is_gone(
    hass: HomeAssistant,
) -> None:
    """The member still running was started by Aeolus, so Aeolus stops it."""
    _, engine, aid, until = await _group_with_one_member_switched_off(hass)
    sid = next(iter(engine.spaces))
    engine.spaces[sid].mode = SpaceMode.MONITOR

    await _evaluate(hass, engine, until + timedelta(seconds=1))
    assert hass.states.get(FAN).state == "off"
    assert hass.states.get(FAN_B).state == "off"
    assert engine.actuator_runtime(aid).commanded_on is False
