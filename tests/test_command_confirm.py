"""FR-L5c command confirmation: a command the device never acts on is re-sent,
in both directions, and is not mistaken for a manual override.

The stand-in devices below can accept a command, raise on it, or drop it
without effect, which are the three ways a real device answers.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.const import SERVICE_CLOSE_COVER, SERVICE_OPEN_COVER
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
)

from custom_components.aeolus.const import (
    COMMAND_RETRY_BASE_SEC,
    COMMAND_RETRY_MAX_SEC,
    COMMAND_STALLED_ATTEMPTS,
    CONF_ACTUATOR_ENTITIES,
    CONF_ACTUATOR_ENTITY,
    CONF_CO2_SENSORS,
    CONF_OVERRIDE_GRACE_MIN,
    DOMAIN,
    Mechanism,
)
from custom_components.aeolus.diagnostics import async_get_config_entry_diagnostics
from custom_components.aeolus.engine import OVERRIDE_WINDOW, AeolusEngine
from custom_components.aeolus.models import Actuator

FAN = "input_boolean.fan"
FAN_B = "input_boolean.fan_b"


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


async def _setup(hass: HomeAssistant, **actuator: Any):
    """One Space with high CO2 and one exhaust actuator wired into its CO2 tier."""
    hass.states.async_set("sensor.z_co2", "1200")
    data: dict[str, Any] = {"mechanism": "exhaust", **actuator}
    if CONF_ACTUATOR_ENTITIES not in data:
        data.setdefault(CONF_ACTUATOR_ENTITY, FAN)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        data={},
        subentries_data=[
            ConfigSubentryData(
                subentry_type="space",
                title="Zone",
                unique_id=None,
                data={
                    CONF_CO2_SENSORS: ["sensor.z_co2"],
                    "target_ppm": 800,
                    "high_ppm": 1000,
                },
            ),
            ConfigSubentryData(
                subentry_type="actuator", title="Fan", unique_id=None, data=data
            ),
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    engine = entry.runtime_data.engine
    return entry, engine, next(iter(engine.actuators))


def _kinds(engine) -> list[str]:
    return [a.action for a in engine.recent_actions]


async def test_failed_on_command_is_resent_until_it_lands(hass: HomeAssistant) -> None:
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await _setup(hass)
    dev.mode[FAN] = "raise"
    t0 = dt_util.utcnow()

    engine.command_actuator(aid, True, t0)
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "off"  # the command failed
    assert dev.sent("turn_on") == 1

    engine.command_actuator(aid, True, t0 + timedelta(seconds=30))  # too soon
    await hass.async_block_till_done()
    assert dev.sent("turn_on") == 1

    dev.mode[FAN] = "ok"
    engine.command_actuator(aid, True, t0 + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert dev.sent("turn_on") == 2
    assert hass.states.get(FAN).state == "on"
    assert engine.actuator_is_overridden(aid, dt_util.utcnow()) is False

    kinds = _kinds(engine)
    assert kinds[0] == "command_confirmed"  # newest first
    assert kinds.count("command_retry") == 1
    assert "override" not in kinds
    retry = next(a for a in engine.recent_actions if a.action == "command_retry")
    assert "did not turn on" in retry.message

    engine.command_actuator(aid, True, t0 + timedelta(minutes=30))  # confirmed
    await hass.async_block_till_done()
    assert dev.sent("turn_on") == 2


async def test_failed_off_command_is_resent(hass: HomeAssistant) -> None:
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await _setup(hass)
    t0 = dt_util.utcnow()
    engine.command_actuator(aid, True, t0)
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "on"

    dev.mode[FAN] = "raise"
    t1 = t0 + timedelta(seconds=601)  # past min-on
    engine.command_actuator(aid, False, t1)
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "on"  # still running: the off failed
    assert engine.actuator_runtime(aid).commanded_on is False

    dev.mode[FAN] = "ok"
    engine.command_actuator(aid, False, t1 + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert dev.sent("turn_off") == 2
    assert hass.states.get(FAN).state == "off"
    assert engine.actuator_is_overridden(aid, dt_util.utcnow()) is False
    retry = next(a for a in engine.recent_actions if a.action == "command_retry")
    assert "did not turn off" in retry.message


async def test_silently_dropped_command_is_resent(hass: HomeAssistant) -> None:
    """No exception at all: the call returns and the device never moves."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await _setup(hass)
    dev.mode[FAN] = "drop"
    t0 = dt_util.utcnow()
    engine.command_actuator(aid, True, t0)
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "off"

    dev.mode[FAN] = "ok"
    engine.command_actuator(aid, True, t0 + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "on"


async def test_unconfirmed_command_is_not_a_manual_override(
    hass: HomeAssistant,
) -> None:
    """A device that never reached the commanded state was not overridden by
    anyone, even if it reports its old state again after a dropout."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await _setup(hass)
    dev.mode[FAN] = "drop"
    t0 = dt_util.utcnow()
    engine.command_actuator(aid, True, t0)
    await hass.async_block_till_done()

    hass.states.async_set(FAN, "unavailable")
    await hass.async_block_till_done()
    hass.states.async_set(FAN, "off")
    await hass.async_block_till_done()
    assert engine.actuator_is_overridden(aid, dt_util.utcnow()) is False
    assert "override" not in _kinds(engine)

    dev.mode[FAN] = "ok"
    engine.command_actuator(aid, True, t0 + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "on"


async def test_attribute_update_before_the_device_responds_is_not_an_override(
    hass: HomeAssistant,
) -> None:
    """A state report that only changes an attribute, while the command is still
    unanswered, says nothing about a person touching the device."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await _setup(hass)
    dev.mode[FAN] = "drop"
    engine.command_actuator(aid, True, dt_util.utcnow())
    await hass.async_block_till_done()

    hass.states.async_set(FAN, "off", {"signal": 1})  # same state, new attribute
    await hass.async_block_till_done()
    assert engine.actuator_is_overridden(aid, dt_util.utcnow()) is False
    assert "override" not in _kinds(engine)


async def test_manual_change_after_confirmation_still_overrides(
    hass: HomeAssistant,
) -> None:
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await _setup(hass)
    t0 = dt_util.utcnow()
    engine.command_actuator(aid, True, t0)
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "on"  # confirmed

    hass.states.async_set(FAN, "off")  # switched off by hand
    await hass.async_block_till_done()
    assert engine.actuator_is_overridden(aid, dt_util.utcnow()) is True

    engine.command_actuator(aid, True, t0 + timedelta(minutes=5))
    await hass.async_block_till_done()
    assert dev.sent("turn_on") == 1  # not fought


async def test_device_turned_on_by_hand_is_never_turned_off(
    hass: HomeAssistant,
) -> None:
    """Only Aeolus's own unconfirmed command is re-sent. A device someone turned
    on after a confirmed off stays on, even once the override window is over."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await _setup(hass)
    t0 = dt_util.utcnow()
    engine.command_actuator(aid, True, t0)
    await hass.async_block_till_done()
    engine.command_actuator(aid, False, t0 + timedelta(seconds=601))
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "off"  # confirmed off

    hass.states.async_set(FAN, "on")  # switched on by hand
    await hass.async_block_till_done()

    later = dt_util.utcnow() + OVERRIDE_WINDOW + timedelta(minutes=5)
    assert engine.actuator_is_overridden(aid, later) is False
    engine.command_actuator(aid, False, later)
    await hass.async_block_till_done()
    assert dev.sent("turn_off") == 1
    assert hass.states.get(FAN).state == "on"


async def test_never_commanded_device_is_left_alone(hass: HomeAssistant) -> None:
    dev = FakeSwitches(hass, FAN, state="on")
    _, engine, aid = await _setup(hass)
    t0 = dt_util.utcnow()
    for minutes in (0, 1, 20, 60):
        engine.command_actuator(aid, False, t0 + timedelta(minutes=minutes))
        await hass.async_block_till_done()
    assert dev.calls == []


async def test_retries_back_off_and_a_stalled_command_is_recorded_once(
    hass: HomeAssistant,
) -> None:
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await _setup(hass)
    dev.mode[FAN] = "raise"
    t0 = dt_util.utcnow()

    sends: list[int] = []
    for sec in range(0, 3601, 30):
        engine.command_actuator(aid, True, t0 + timedelta(seconds=sec))
        await hass.async_block_till_done()
        if dev.sent("turn_on") > len(sends):
            sends.append(sec)

    # 1 min, 2, 4, 8, then every 15 min.
    assert sends == [0, 60, 180, 420, 900, 1800, 2700, 3600]
    kinds = _kinds(engine)
    assert kinds.count("command_retry") == 1
    assert kinds.count("command_stalled") == 1
    assert "override" not in kinds
    stalled = next(a for a in engine.recent_actions if a.action == "command_stalled")
    assert f"{COMMAND_STALLED_ATTEMPTS} attempts" in stalled.message
    assert stalled.ts == t0 + timedelta(minutes=15)  # as the README says
    assert engine.actuator_runtime(aid).send_attempts == len(sends)


async def test_speed_change_during_the_wait_does_not_restart_it(
    hass: HomeAssistant,
) -> None:
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await _setup(hass)
    dev.mode[FAN] = "raise"
    t0 = dt_util.utcnow()
    engine.command_actuator(aid, 40, t0)
    await hass.async_block_till_done()
    engine.command_actuator(aid, 80, t0 + timedelta(seconds=10))  # new speed, still on
    await hass.async_block_till_done()
    rt = engine.actuator_runtime(aid)
    assert rt.awaiting_confirm is True
    assert rt.send_attempts == 1  # one wait, not two

    engine.command_actuator(aid, 80, t0 + timedelta(seconds=75))
    await hass.async_block_till_done()
    assert rt.send_attempts == 2
    assert _kinds(engine).count("command_retry") == 1


async def test_new_command_after_a_failed_one_starts_a_fresh_wait(
    hass: HomeAssistant,
) -> None:
    """ON never lands, demand ends, OFF is commanded: the device is already off,
    so there is nothing left to wait for."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await _setup(hass)
    dev.mode[FAN] = "raise"
    t0 = dt_util.utcnow()
    engine.command_actuator(aid, True, t0)
    await hass.async_block_till_done()
    assert engine.actuator_runtime(aid).awaiting_confirm is True

    engine.command_actuator(aid, False, t0 + timedelta(seconds=601))  # past min-on
    await hass.async_block_till_done()
    rt = engine.actuator_runtime(aid)
    assert rt.commanded_on is False
    assert rt.awaiting_confirm is False
    assert rt.send_attempts == 0


def test_retry_delay_is_bounded_for_any_number_of_attempts() -> None:
    """A device that never answers is retried for days; the delay must stay at
    the ceiling and never overflow."""
    act = Actuator(
        subentry_id="a", name="Fan", entity_id=FAN, mechanism=Mechanism.EXHAUST
    )
    assert AeolusEngine._retry_delay(act, 1) == timedelta(
        seconds=COMMAND_RETRY_BASE_SEC
    )
    for attempts in (5, 50, 100_000):
        assert AeolusEngine._retry_delay(act, attempts) == timedelta(
            seconds=COMMAND_RETRY_MAX_SEC
        )


async def test_matching_device_ends_the_wait_even_without_a_state_event(
    hass: HomeAssistant,
) -> None:
    """If the wait were ever left open while the device is where it should be,
    the next evaluation closes it instead of re-sending."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await _setup(hass)
    t0 = dt_util.utcnow()
    engine.command_actuator(aid, True, t0)
    await hass.async_block_till_done()
    rt = engine.actuator_runtime(aid)
    rt.awaiting_confirm, rt.send_attempts = True, 1  # as if the report was missed

    engine.command_actuator(aid, True, t0 + timedelta(minutes=5))
    await hass.async_block_till_done()
    assert rt.awaiting_confirm is False
    assert dev.sent("turn_on") == 1


async def test_unavailable_device_is_not_resent_until_it_returns(
    hass: HomeAssistant,
) -> None:
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await _setup(hass)
    hass.states.async_set(FAN, "unavailable")
    await hass.async_block_till_done()
    dev.mode[FAN] = "drop"
    t0 = dt_util.utcnow()

    engine.command_actuator(aid, True, t0)
    await hass.async_block_till_done()
    assert dev.sent("turn_on") == 1

    later = t0 + timedelta(minutes=10)
    engine.command_actuator(aid, True, later)  # still unavailable: nothing to send
    await hass.async_block_till_done()
    assert dev.sent("turn_on") == 1

    dev.mode[FAN] = "ok"
    hass.states.async_set(FAN, "off")  # back, and still off
    await hass.async_block_till_done()
    assert engine.actuator_is_overridden(aid, dt_util.utcnow()) is False
    engine.command_actuator(aid, True, later + timedelta(seconds=1))
    await hass.async_block_till_done()
    assert dev.sent("turn_on") == 2
    assert hass.states.get(FAN).state == "on"


async def test_override_grace_delays_the_first_retry(hass: HomeAssistant) -> None:
    """A device given a confirmation window for its slow state reports gets the
    same time before its command counts as unconfirmed."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await _setup(hass, **{CONF_OVERRIDE_GRACE_MIN: 2})
    dev.mode[FAN] = "raise"
    t0 = dt_util.utcnow()
    engine.command_actuator(aid, True, t0)
    await hass.async_block_till_done()

    engine.command_actuator(aid, True, t0 + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert dev.sent("turn_on") == 1

    engine.command_actuator(aid, True, t0 + timedelta(seconds=121))
    await hass.async_block_till_done()
    assert dev.sent("turn_on") == 2


async def test_device_already_in_the_commanded_state_needs_no_confirmation(
    hass: HomeAssistant,
) -> None:
    dev = FakeSwitches(hass, FAN, state="on")
    _, engine, aid = await _setup(hass)
    t0 = dt_util.utcnow()
    engine.command_actuator(aid, True, t0)
    await hass.async_block_till_done()
    assert engine.actuator_runtime(aid).awaiting_confirm is False

    engine.command_actuator(aid, True, t0 + timedelta(minutes=30))
    await hass.async_block_till_done()
    assert dev.sent("turn_on") == 1


async def test_group_is_resent_until_every_member_matches(hass: HomeAssistant) -> None:
    dev = FakeSwitches(hass, FAN, FAN_B)
    _, engine, aid = await _setup(hass, **{CONF_ACTUATOR_ENTITIES: [FAN, FAN_B]})
    dev.mode[FAN_B] = "raise"
    t0 = dt_util.utcnow()
    engine.command_actuator(aid, True, t0)
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "on"
    assert hass.states.get(FAN_B).state == "off"
    assert engine.actuator_runtime(aid).awaiting_confirm is True
    assert engine.actuator_is_overridden(aid, dt_util.utcnow()) is False

    dev.mode[FAN_B] = "ok"
    engine.command_actuator(aid, True, t0 + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert hass.states.get(FAN_B).state == "on"
    assert engine.actuator_runtime(aid).awaiting_confirm is False


async def test_cover_in_motion_is_not_resent(hass: HomeAssistant) -> None:
    opens = async_mock_service(hass, "cover", SERVICE_OPEN_COVER)
    async_mock_service(hass, "cover", SERVICE_CLOSE_COVER)
    hass.states.async_set("cover.window", "closed")
    _, engine, aid = await _setup(
        hass, **{CONF_ACTUATOR_ENTITY: "cover.window", "mechanism": "window"}
    )
    t0 = dt_util.utcnow()
    engine.command_actuator(aid, True, t0)
    await hass.async_block_till_done()
    assert len(opens) == 1

    hass.states.async_set("cover.window", "opening")
    await hass.async_block_till_done()
    engine.command_actuator(aid, True, t0 + timedelta(minutes=5))
    await hass.async_block_till_done()
    assert len(opens) == 1  # still travelling: no verdict yet

    hass.states.async_set("cover.window", "open")
    await hass.async_block_till_done()
    assert engine.actuator_runtime(aid).awaiting_confirm is False


async def test_control_loop_retries_a_failed_command(hass: HomeAssistant) -> None:
    """End to end through the controller, not just command_actuator."""
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await _setup(hass)
    sid = next(iter(engine.spaces))
    engine.spaces[sid].metrics[0].tiers[0].setpoints[aid] = 100
    dev.mode[FAN] = "raise"
    t0 = dt_util.utcnow()

    engine._evaluate(t0)
    await hass.async_block_till_done()
    assert dev.sent("turn_on") == 1
    assert hass.states.get(FAN).state == "off"

    dev.mode[FAN] = "ok"
    engine._evaluate(t0 + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert dev.sent("turn_on") == 2
    assert hass.states.get(FAN).state == "on"


async def test_paused_engine_does_not_retry(hass: HomeAssistant) -> None:
    dev = FakeSwitches(hass, FAN)
    _, engine, aid = await _setup(hass)
    sid = next(iter(engine.spaces))
    engine.spaces[sid].metrics[0].tiers[0].setpoints[aid] = 100
    dev.mode[FAN] = "raise"
    t0 = dt_util.utcnow()
    engine._evaluate(t0)
    await hass.async_block_till_done()
    assert dev.sent("turn_on") == 1

    engine.paused = True  # master switch off: hands off, devices left as they are
    engine._evaluate(t0 + timedelta(minutes=5))
    await hass.async_block_till_done()
    assert dev.sent("turn_on") == 1


async def test_diagnostics_show_an_unconfirmed_command(hass: HomeAssistant) -> None:
    dev = FakeSwitches(hass, FAN)
    entry, engine, aid = await _setup(hass)
    dev.mode[FAN] = "raise"
    engine.command_actuator(aid, True, dt_util.utcnow())
    await hass.async_block_till_done()

    diag = await async_get_config_entry_diagnostics(hass, entry)
    runtime = diag["actuators"][0]["runtime"]
    assert runtime["awaiting_confirm"] is True
    assert runtime["send_attempts"] == 1
