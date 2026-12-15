"""The Aeolus engine — push-based, NOT a DataUpdateCoordinator.

Owns the influence graph + per-space EMA/slope state + per-actuator command
state, subscribes to source CO2 sensors AND actuator entities, and runs a
bounded control tick. The control *algorithm* lives in controller.py (imported
lazily to avoid a cycle); the safety vetoes live in safety.py.
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.const import (
    SERVICE_CLOSE_COVER,
    SERVICE_OPEN_COVER,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_CLOSING,
    STATE_ON,
    STATE_OPEN,
    STATE_OPENING,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    EventStateReportedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import controller
from .const import (
    ACTION_LOG_MAXLEN,
    ACTION_STORE_SAVE_DELAY_SEC,
    ACTION_STORE_VERSION,
    COMMAND_RETRY_BASE_SEC,
    COMMAND_RETRY_MAX_SEC,
    COMMAND_STALLED_ATTEMPTS,
    CONVERGENCE_SLOPE_PPM_PER_MIN,
    DEFAULT_C_OUT_PPM,
    DEFAULT_CONTROL_TICK_SEC,
    DEFAULT_HALFLIFE_SEC,
    DEFAULT_MAX_ALPHA,
    DEFAULT_MIN_OFF_SEC,
    DEFAULT_MIN_ON_SEC,
    DEFAULT_RELEASE_FRACTION,
    DOMAIN,
    EVENT_AEOLUS_ACTION,
    METRIC_FLOOR,
    METRIC_LABEL,
    Aggregation,
    MetricKind,
    SpaceMode,
)
from .ema import SlopeTracker, TimeAwareEMA
from .estimator import effective_ach, time_to_target_min
from .models import Actuator, Metric, Space
from .runtime import ActuatorRuntime, AeolusAction, MetricRuntime, SpaceRuntime
from .safety import is_stale, max_runtime_exceeded, outdoor_air_vetoed


def _aggregate(values: list[float], aggregation: Aggregation) -> float:
    """Combine a metric's member-sensor values (FR-M1). MAX = 'if ANY exceeds'."""
    if aggregation is Aggregation.MAX:
        return max(values)
    if aggregation is Aggregation.MIN:
        return min(values)
    if aggregation is Aggregation.MEDIAN:
        ordered = sorted(values)
        mid = len(ordered) // 2
        if len(ordered) % 2:
            return ordered[mid]
        return (ordered[mid - 1] + ordered[mid]) / 2.0
    return sum(values) / len(values)  # MEAN


_LOGGER = logging.getLogger(__name__)

# How long to yield control after a detected manual override (FR-L7).
OVERRIDE_WINDOW = timedelta(minutes=30)

# States that say nothing about whether an actuator is on: unknown/unavailable,
# and a cover's opening/closing, which it passes through while carrying out
# Aeolus's own command.
_UNSETTLED_STATES = (STATE_UNKNOWN, STATE_UNAVAILABLE, STATE_OPENING, STATE_CLOSING)


def signal_space_update(entry_id: str, space_id: str) -> str:
    """Dispatcher signal a Space entity listens on."""
    return f"{DOMAIN}_{entry_id}_space_{space_id}"


def signal_space_added(entry_id: str) -> str:
    """Dispatcher signal carrying a newly-added Space subentry_id, so each platform
    can create that Space's entities live — without reloading the entry
    (dynamic-devices)."""
    return f"{DOMAIN}_{entry_id}_space_added"


# Runtime state dataclasses live in `runtime.py` (a leaf module safety.py can also
# import without a cycle). Re-exported here so `engine.MetricRuntime` etc. keep
# resolving for existing callers/tests.


class AeolusEngine:
    """Owns the graph + runtime; subscribes to sources; drives actuators."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        spaces: dict[str, Space],
        actuators: dict[str, Actuator],
        *,
        c_out_ppm: float = DEFAULT_C_OUT_PPM,
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.spaces = spaces
        self.actuators = actuators
        self.c_out_ppm = c_out_ppm
        self.min_on = timedelta(seconds=DEFAULT_MIN_ON_SEC)
        self.min_off = timedelta(seconds=DEFAULT_MIN_OFF_SEC)
        self.paused = False  # master enable (switch); paused → controller no-ops
        self._runtime: dict[str, SpaceRuntime] = {}
        self._space_available: dict[str, bool] = {}
        self._act_runtime: dict[str, ActuatorRuntime] = {}
        # Bounded ring of recent decisions (FR-U2): newest last. Surfaced in
        # diagnostics and mirrored to the aeolus_action HA event. Persisted to
        # .storage (debounced) so the history survives a restart.
        self._actions: deque[AeolusAction] = deque(maxlen=ACTION_LOG_MAXLEN)
        # Created lazily (a load/save call site) so the engine can still be
        # constructed without a real hass — Store() needs a live instance.
        self._action_store: Store[list[dict[str, Any]]] | None = None
        # sensor_id → [(space_id, metric_index)] it feeds (FR-P).
        self._sensor_to_metric: dict[str, list[tuple[str, int]]] = {}
        self._actuator_by_entity: dict[str, str] = {}
        # Source/actuator state-tracking subscriptions are re-established whenever a
        # Space/Actuator is added or removed at runtime (dynamic-devices); the control
        # tick lives in _unsubs and is set up once.
        self._unsubs: list[Callable[[], None]] = []
        self._source_unsubs: list[Callable[[], None]] = []
        self._actuator_unsub: Callable[[], None] | None = None

    # --- lifecycle -------------------------------------------------------
    def _init_space_runtime(self, space_id: str, space: Space) -> None:
        """Build the per-Space derived-state runtime and index its source sensors."""
        mruns: list[MetricRuntime] = []
        primary = 0
        for midx, metric in enumerate(space.metrics):
            mruns.append(
                MetricRuntime(
                    kind=metric.kind,
                    ema=TimeAwareEMA(DEFAULT_HALFLIFE_SEC, max_alpha=DEFAULT_MAX_ALPHA),
                    slope=SlopeTracker(smoothing_halflife_sec=DEFAULT_HALFLIFE_SEC),
                    floor=METRIC_FLOOR.get(metric.kind, 0.0),
                )
            )
            if metric.kind is MetricKind.CO2:
                primary = midx
            for sensor_id in metric.sensors:
                self._sensor_to_metric.setdefault(sensor_id, []).append(
                    (space_id, midx)
                )
        self._runtime[space_id] = SpaceRuntime(metrics=mruns, primary=primary)

    def _init_actuator_runtime(self, act_id: str, act: Actuator) -> None:
        self._act_runtime[act_id] = ActuatorRuntime()
        for entity_id in act.entities or [act.entity_id]:
            self._actuator_by_entity[entity_id] = act_id  # multi-entity (FR-P8)

    @callback
    def _resubscribe_sources(self) -> None:
        """(Re)subscribe to the current set of source sensors (dynamic-devices)."""
        for unsub in self._source_unsubs:
            unsub()
        self._source_unsubs.clear()
        if source_ids := list(self._sensor_to_metric):
            self._source_unsubs.append(
                async_track_state_change_event(
                    self.hass, source_ids, self._on_source_changed
                )
            )
            self._source_unsubs.append(
                async_track_state_report_event(
                    self.hass, source_ids, self._on_source_reported
                )
            )

    @callback
    def _resubscribe_actuators(self) -> None:
        """(Re)subscribe to the current set of actuator entities (dynamic-devices)."""
        if self._actuator_unsub is not None:
            self._actuator_unsub()
            self._actuator_unsub = None
        if actuator_ids := list(self._actuator_by_entity):
            self._actuator_unsub = async_track_state_change_event(
                self.hass, actuator_ids, self._on_actuator_event
            )

    @callback
    def _seed_sources(self, sensor_ids: list[str]) -> None:
        """Ingest the current state of the given source sensors (initial seed)."""
        for sensor_id in sensor_ids:
            if (state := self.hass.states.get(sensor_id)) is not None:
                self._ingest(sensor_id, state.state, state.last_updated)

    @callback
    def async_start(self) -> None:
        for space_id, space in self.spaces.items():
            self._init_space_runtime(space_id, space)
        for act_id, act in self.actuators.items():
            self._init_actuator_runtime(act_id, act)

        self._resubscribe_sources()
        self._seed_sources(list(self._sensor_to_metric))

        for space_id in self.spaces:
            self._space_available[space_id] = self.space_available(space_id)

        self._resubscribe_actuators()

        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._async_tick, timedelta(seconds=DEFAULT_CONTROL_TICK_SEC)
            )
        )

    # --- dynamic add/remove (dynamic-devices, stale-devices) -------------
    @callback
    def add_space(self, space: Space) -> None:
        """Bring a newly-added Space subentry online without reloading the entry."""
        space_id = space.subentry_id
        self.spaces[space_id] = space
        self._init_space_runtime(space_id, space)
        self._resubscribe_sources()
        self._seed_sources([s for m in space.metrics for s in m.sensors])
        self._space_available[space_id] = self.space_available(space_id)
        _LOGGER.info(
            "Aeolus: Space '%s' added live (%d metric(s))",
            space.name,
            len(space.metrics),
        )
        self.request_evaluation()

    @callback
    def remove_space(self, space_id: str) -> None:
        """Drop a removed Space subentry (its device/entities are cleared by HA)."""
        gone = self.spaces.pop(space_id, None)
        self._runtime.pop(space_id, None)
        self._space_available.pop(space_id, None)
        for sensor_id in list(self._sensor_to_metric):
            kept = [
                pair
                for pair in self._sensor_to_metric[sensor_id]
                if pair[0] != space_id
            ]
            if kept:
                self._sensor_to_metric[sensor_id] = kept
            else:
                del self._sensor_to_metric[sensor_id]
        self._resubscribe_sources()
        if gone is not None:
            _LOGGER.info("Aeolus: Space '%s' removed live", gone.name)
        self.request_evaluation()

    @callback
    def add_actuator(self, act: Actuator) -> None:
        """Bring a newly-added Actuator subentry online; wire it into the CO₂ tiers
        of the Spaces it serves (the synthesized-setpoint cross-coupling)."""
        self.actuators[act.subentry_id] = act
        self._init_actuator_runtime(act.subentry_id, act)
        self._resubscribe_actuators()
        self._resync_co2_setpoints()
        _LOGGER.info("Aeolus: Actuator '%s' added live, wired into CO2 tiers", act.name)
        self.request_evaluation()

    @callback
    def remove_actuator(self, act_id: str) -> None:
        """Drop a removed Actuator subentry and purge it from every tier setpoint."""
        act = self.actuators.pop(act_id, None)
        self._act_runtime.pop(act_id, None)
        if act is not None:
            for entity_id in act.entities or [act.entity_id]:
                self._actuator_by_entity.pop(entity_id, None)
        for space in self.spaces.values():
            for metric in space.metrics:
                for tier in metric.tiers:
                    tier.setpoints.pop(act_id, None)
        self._resync_co2_setpoints()
        self._resubscribe_actuators()
        if act is not None:
            _LOGGER.info(
                "Aeolus: Actuator '%s' removed live and purged from all tiers", act.name
            )
        self.request_evaluation()

    @callback
    def _resync_co2_setpoints(self) -> None:
        """Rebuild every Space's synthesized CO₂-tier setpoints from the actuators
        currently serving it. Mirrors __init__._build_metrics; the CO₂ ladder is
        synthesized (not user-authored), so it is safe to rewrite wholesale."""
        for space in self.spaces.values():
            setpoints = {
                aid: (act.on_speed_pct or 100)
                for aid, act in self.actuators.items()
                if any(inf.space_id == space.subentry_id for inf in act.influences)
            }
            for metric in space.metrics:
                if metric.kind is MetricKind.CO2:
                    for tier in metric.tiers:
                        tier.setpoints = dict(setpoints)

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for unsub in self._source_unsubs:
            unsub()
        self._source_unsubs.clear()
        if self._actuator_unsub is not None:
            self._actuator_unsub()
            self._actuator_unsub = None

    # --- source ingest ---------------------------------------------------
    @callback
    def _on_source_changed(self, event: Event[EventStateChangedData]) -> None:
        self._handle_source(event.data["new_state"])

    @callback
    def _on_source_reported(self, event: Event[EventStateReportedData]) -> None:
        # State-report events fire when a sensor re-emits the same value with a
        # fresh timestamp — needed so a time-aware EMA keeps aging.
        self._handle_source(event.data["new_state"])

    @callback
    def _handle_source(self, new_state: State | None) -> None:
        if new_state is None:
            return
        self._ingest(new_state.entity_id, new_state.state, new_state.last_updated)
        # Availability fires on EVERY source change (incl. → unavailable), not
        # just numeric ones, so entities reflect source dropouts (entity-unavailable).
        for space_id in {
            sid for sid, _ in self._sensor_to_metric.get(new_state.entity_id, ())
        }:
            self._refresh_availability(space_id)

    @callback
    def _ingest(self, sensor_id: str, raw: str, when: datetime) -> None:
        if raw in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return
        for space_id, midx in self._sensor_to_metric.get(sensor_id, ()):
            self._recompute_metric(space_id, midx, sensor_id, when)
        if sensor_id in self._sensor_to_metric:
            self._evaluate(dt_util.utcnow())

    @callback
    def _recompute_metric(
        self, space_id: str, midx: int, sensor_id: str, when: datetime
    ) -> None:
        srt = self._runtime[space_id]
        if midx >= len(srt.metrics):
            return
        mrt = srt.metrics[midx]
        metric = self.spaces[space_id].metrics[midx]
        values = self._read_metric_values(metric)
        if not values:
            return  # no usable member reading → leave freshness + EMA untouched, so
            # a sensor emitting only out-of-range garbage correctly ages to stale.
        # Stamp freshness only once a usable value exists (the stale-sensor safety
        # check keys off member_seen — see safety.is_stale).
        mrt.member_seen[sensor_id] = when
        mrt.last_raw = _aggregate(values, metric.aggregation)
        if mrt.ema.add(mrt.last_raw, when) is not None:
            mrt.slope.update(mrt.ema.raw, when)  # type: ignore[arg-type]
        async_dispatcher_send(self.hass, signal_space_update(self.entry_id, space_id))

    def _read_metric_values(self, metric: Metric) -> list[float]:
        """Current usable values of a metric's member sensors (range-guarded)."""
        lo, hi = (300.0, 40000.0) if metric.kind is MetricKind.CO2 else (0.0, 100000.0)
        out: list[float] = []
        for sensor_id in metric.sensors:
            state = self.hass.states.get(sensor_id)
            if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                continue
            try:
                value = float(state.state)
            except TypeError, ValueError:
                continue
            if lo <= value <= hi:
                out.append(value)
        return out

    # --- actuator command + override detection ---------------------------
    @callback
    def _on_actuator_event(self, event: Event[EventStateChangedData]) -> None:
        new_state = event.data.get("new_state")
        if new_state is None:
            return
        act_id = self._actuator_by_entity.get(new_state.entity_id)
        if act_id is None:
            return
        rt = self._act_runtime[act_id]
        # Ignore non-terminal states: UNKNOWN/UNAVAILABLE, and a cover's transient
        # OPENING/CLOSING — which occur DURING Aeolus's own open/close command and
        # would otherwise read as "off" and self-trigger a false manual override.
        if new_state.state in _UNSETTLED_STATES:
            return
        actual_on = new_state.state in (STATE_ON, STATE_OPEN)
        act = self.actuators[act_id]
        now = dt_util.utcnow()
        if rt.awaiting_confirm:
            # Aeolus's own command is still unanswered (FR-L5c). Reaching the
            # commanded state confirms it. Any other report means the command has
            # not taken effect yet, which is not a manual override: the device was
            # never where Aeolus put it. command_actuator re-sends it.
            if self._actuator_confirmed(act, rt.commanded_on):
                self._confirm_command(act, rt, now)
            return
        # If reality diverges from what Aeolus commanded, a human/automation did it
        # → yield control for a window (FR-L7). With an override grace (FR-L7b), the
        # divergence must PERSIST that long before it counts — so a cloud actuator's
        # transient flap (e.g. LG ThinQ unavailable→off→on) doesn't false-trigger.
        if actual_on != rt.commanded_on:
            if act.override_grace <= timedelta(0):
                rt.overridden_until = now + OVERRIDE_WINDOW  # immediate (default)
                _LOGGER.info(
                    "Aeolus: %s manually overridden — yielding control for %d min",
                    act.name,
                    OVERRIDE_WINDOW.total_seconds() // 60,
                )
                self.record_action(
                    "override", actuator=act, reason="manual change detected", now=now
                )
            elif rt.divergence_since is None:
                rt.divergence_since = now  # start the clock; confirmed in _evaluate
        elif rt.divergence_since is not None:
            rt.divergence_since = None  # re-converged within grace → ignore the flap
            _LOGGER.debug(
                "Aeolus: %s re-converged within grace (flap ignored)", act.name
            )

    def actuator_is_overridden(self, act_id: str, now: datetime) -> bool:
        until = self._act_runtime[act_id].overridden_until
        return until is not None and now < until

    # --- action history (FR-U2) ------------------------------------------
    @property
    def recent_actions(self) -> list[AeolusAction]:
        """The bounded decision ring, newest first."""
        return list(reversed(self._actions))

    def _actions_store(self) -> Store[list[dict[str, Any]]]:
        if self._action_store is None:
            self._action_store = Store(
                self.hass, ACTION_STORE_VERSION, f"{DOMAIN}.{self.entry_id}.actions"
            )
        return self._action_store

    @callback
    def _actions_to_store(self) -> list[dict[str, Any]]:
        """Serialize the ring for .storage (oldest first, as held)."""
        return [a.to_dict() for a in self._actions]

    async def async_load_actions(self) -> None:
        """Restore the decision ring from .storage (call once, before start)."""
        data = await self._actions_store().async_load()
        if not data:
            return
        for raw in data[-ACTION_LOG_MAXLEN:]:
            action = AeolusAction.from_dict(raw)
            if action is not None:
                self._actions.append(action)  # deque maxlen keeps it bounded

    async def async_save_actions(self) -> None:
        """Flush the ring to .storage now (cancels any pending debounced save).

        Registered on entry unload so a reload/reconfigure doesn't drop the last
        few actions; a full HA restart is already covered by Store's stop hook.
        """
        await self._actions_store().async_save(self._actions_to_store())

    def _actuator_space_names(self, act: Actuator) -> list[str]:
        """Names of the spaces this actuator is wired to influence."""
        names: list[str] = []
        for inf in act.influences:
            space = self.spaces.get(inf.space_id)
            if space is not None and space.name not in names:
                names.append(space.name)
        return names

    def _actuator_demand_reason(self, act: Actuator) -> str | None:
        """The served space + metric/tier currently demanding this actuator, if any."""
        for inf in act.influences:
            srt = self._runtime.get(inf.space_id)
            space = self.spaces.get(inf.space_id)
            if srt is None or space is None:
                continue
            for midx, metric in enumerate(space.metrics):
                if midx >= len(srt.metrics):
                    continue
                mrt = srt.metrics[midx]
                if mrt.manage and mrt.active_tier >= 0:
                    return (
                        f"{space.name}: {METRIC_LABEL[metric.kind]} "
                        f"tier {mrt.active_tier + 1}"
                    )
        return None

    def space_names(self, space_ids: Iterable[str]) -> list[str]:
        """Names of the given Spaces, in configuration order."""
        wanted = set(space_ids)
        return [s.name for sid, s in self.spaces.items() if sid in wanted]

    def actuator_vetoed_space_ids(self, act: Actuator) -> list[str]:
        """Spaces this actuator's outdoor-air pathway is vetoed for right now
        (FR-G3), in configuration order.

        Per Space, because each Space has its own threshold: one fan can be
        blocked for a strict Space and free for a lenient one. Covers every
        Space that can call on the actuator — the ones it serves, and any whose
        tier names it — since those are the pairings the controller gates.
        """
        served = {inf.space_id for inf in act.influences}
        return [
            space_id
            for space_id, space in self.spaces.items()
            if (
                space_id in served
                or act.subentry_id in self._space_actuator_ids(space_id)
            )
            and outdoor_air_vetoed(self.hass, act, space)
        ]

    @staticmethod
    def _action_message(
        action: str,
        name: str | None,
        setpoint: int | None,
        reason: str | None,
        spaces: list[str] | None = None,
    ) -> str:
        who = name or "Aeolus"
        where = f" for {', '.join(spaces)}" if spaces else ""
        onoff = "on" if setpoint else "off"
        if action == "actuator_on":
            speed = f" ({setpoint}%)" if setpoint and 0 < setpoint < 100 else ""
            return f"{who} on{speed}{f' — {reason}' if reason else ''}"
        if action == "actuator_off":
            return f"{who} off{f' — {reason}' if reason else ''}"
        if action == "override":
            return f"{who} — manual override, yielding control"
        if action == "veto_engaged":
            return f"{who} — outdoor-air veto engaged{where} (outdoor PM high)"
        if action == "veto_cleared":
            return f"{who} — outdoor-air veto cleared{where}"
        if action == "runtime_capped":
            return f"{who} — max runtime reached, forced off"
        if action == "command_retry":
            return f"{who} — did not turn {onoff}, command re-sent"
        if action == "command_stalled":
            every = COMMAND_RETRY_MAX_SEC // 60
            return (
                f"{who} — still not {onoff} after {reason}, retrying every {every} min"
            )
        if action == "command_confirmed":
            return f"{who} — turned {onoff} after {reason}"
        return f"{who} — {action}"

    def record_action(
        self,
        action: str,
        *,
        actuator: Actuator | None = None,
        setpoint: int | None = None,
        reason: str | None = None,
        now: datetime | None = None,
        spaces: list[str] | None = None,
    ) -> None:
        """Append a decision to the ring and fire the ``aeolus_action`` event (FR-U2).

        Durable (the event lands in the recorder/logbook) + convenient (the ring
        is surfaced in diagnostics). Never raises into the control loop.

        ``spaces`` names the Spaces the decision is about and is put in the
        message. Without it the record lists every Space the actuator serves.
        """
        now = now or dt_util.utcnow()
        name = actuator.name if actuator is not None else None
        message = self._action_message(action, name, setpoint, reason, spaces)
        if spaces is None:
            spaces = (
                self._actuator_space_names(actuator) if actuator is not None else []
            )
        self._actions.append(
            AeolusAction(
                ts=now,
                action=action,
                message=message,
                actuator_id=actuator.subentry_id if actuator is not None else None,
                actuator_name=name,
                setpoint=setpoint,
                spaces=spaces,
                reason=reason,
            )
        )
        self._actions_store().async_delay_save(
            self._actions_to_store, ACTION_STORE_SAVE_DELAY_SEC
        )
        self.hass.bus.async_fire(
            EVENT_AEOLUS_ACTION,
            {
                "entry_id": self.entry_id,
                "action": action,
                "message": message,
                "actuator_id": actuator.subentry_id if actuator is not None else None,
                "actuator_name": name,
                "setpoint": setpoint,
                "spaces": spaces,
                "reason": reason,
            },
        )

    def command_actuator(self, act_id: str, level: int | bool, now: datetime) -> None:
        """Drive an actuator to a setpoint (0..100; 0 = off), honoring min on/off
        on the on↔off boundary (FR-L5). `level` may be a bool for on/off callers
        (True → the fan's on-speed or full on; False → off).

        Idempotent, with two exceptions. A command the device has not acted on is
        re-sent until the device reports the commanded on/off state (FR-L5c). And
        an actuator with `rearm_interval` re-sends its current setpoint periodically
        while on (FR-L5b) — defeats a load that auto-offs internally while its
        switch keeps reporting `on` (the Primary-Bath fan).
        """
        act = self.actuators[act_id]
        rt = self._act_runtime[act_id]
        setpoint = self._resolve_setpoint(act, level)
        if setpoint == rt.commanded_setpoint:
            if rt.awaiting_confirm:
                self._retry_unconfirmed(act_id, now)
            elif (
                setpoint > 0
                and act.rearm_interval is not None
                and not self.actuator_is_overridden(act_id, now)
                and rt.last_command_sent is not None
                and now - rt.last_command_sent >= act.rearm_interval
            ):
                self._send_command(act, setpoint, now)
            return
        crossing_on = rt.commanded_setpoint == 0 and setpoint > 0
        crossing_off = rt.commanded_setpoint > 0 and setpoint == 0
        if rt.last_change is not None:
            elapsed = now - rt.last_change
            if crossing_on and elapsed < self.min_off:
                _LOGGER.debug(
                    "Aeolus: %s on held by min-off (%ds of %ds elapsed)",
                    act.name,
                    elapsed.total_seconds(),
                    self.min_off.total_seconds(),
                )
                return
            if crossing_off and elapsed < self.min_on:
                _LOGGER.debug(
                    "Aeolus: %s off held by min-on (%ds of %ds elapsed)",
                    act.name,
                    elapsed.total_seconds(),
                    self.min_on.total_seconds(),
                )
                return
        rt.commanded_setpoint = setpoint
        if crossing_on or crossing_off:  # speed changes don't reset the cycle clock
            rt.last_change = now
            rt.on_since = now if setpoint > 0 else None
            # A new on/off command starts its own wait for confirmation (FR-L5c).
            rt.awaiting_confirm = False
            rt.send_attempts = 0
            # The on/off transition is the operator-relevant event (we drive real
            # hardware); speed-only changes and rearm re-sends stay at DEBUG.
            _LOGGER.info(
                "Aeolus: commanding %s %s%s",
                act.name,
                "on" if setpoint > 0 else "off",
                f" ({setpoint}%)" if 0 < setpoint < 100 else "",
            )
            if setpoint > 0:
                self.record_action(
                    "actuator_on",
                    actuator=act,
                    setpoint=setpoint,
                    reason=self._actuator_demand_reason(act),
                    now=now,
                )
            else:
                self.record_action("actuator_off", actuator=act, setpoint=0, now=now)
        self._send_command(act, setpoint, now)

    def _resolve_setpoint(self, act: Actuator, level: int | bool) -> int:
        """bool → setpoint (True: a fan's on-speed, else full on; False: off);
        int → clamped 0..100."""
        if isinstance(level, bool):
            if not level:
                return 0
            if act.entity_id.split(".", 1)[0] == "fan" and act.on_speed_pct is not None:
                return act.on_speed_pct
            return 100
        return max(0, min(100, int(level)))

    def _send_command(
        self, act: Actuator, setpoint: int, now: datetime, *, retry: bool = False
    ) -> None:
        """Drive every entity of the actuator to `setpoint` and stamp the send time
        (FR-P7 variable drive, FR-P8 multi-entity group)."""
        rt = self._act_runtime[act.subentry_id]
        rt.last_command_sent = now
        # Start waiting for the device to report the commanded state (FR-L5c),
        # unless it is there already. This has to be settled BEFORE the calls go
        # out: a local device can report back before this method returns.
        if self._actuator_confirmed(act, setpoint > 0):
            rt.awaiting_confirm = False
            rt.send_attempts = 0
        elif not rt.awaiting_confirm:
            rt.awaiting_confirm = True
            rt.send_attempts = 1
        elif retry:
            rt.send_attempts += 1
        # else: a speed change while still waiting — the same wait carries on.
        for entity_id in act.entities or [act.entity_id]:
            domain = entity_id.split(".", 1)[0]
            data: dict[str, int | str] = {"entity_id": entity_id}
            if domain == "cover":
                service = SERVICE_OPEN_COVER if setpoint > 0 else SERVICE_CLOSE_COVER
                service_domain = "cover"
            elif setpoint <= 0:
                service, service_domain = SERVICE_TURN_OFF, domain
            else:  # fan / switch / input_boolean — on
                service, service_domain = SERVICE_TURN_ON, domain
                # Variable fan speed: send a percentage only for a partial speed;
                # a full-on (100) or a switch is a plain turn_on.
                if domain == "fan" and 0 < setpoint < 100:
                    data["percentage"] = setpoint
            self.hass.async_create_task(
                self._async_call_service(service_domain, service, data)
            )

    async def _async_call_service(
        self, domain: str, service: str, data: dict[str, int | str]
    ) -> None:
        """Fire one actuator service call, logging any failure. Recovery does not
        depend on the exception: a failed call and one the device silently ignores
        both leave the command unconfirmed, and command_actuator re-sends it
        (FR-L5c)."""
        try:
            await self.hass.services.async_call(domain, service, data, blocking=True)
        except Exception as err:  # never let a failed command crash the control loop
            _LOGGER.warning(
                "Aeolus: command %s.%s for %s failed: %s",
                domain,
                service,
                data.get("entity_id"),
                err,
            )

    # --- command confirmation (FR-L5c) -----------------------------------
    def _entity_on(self, entity_id: str) -> bool | None:
        """The entity's settled on/off state, or None while it has none: missing,
        unknown/unavailable, or a cover still travelling."""
        state = self.hass.states.get(entity_id)
        if state is None or state.state in _UNSETTLED_STATES:
            return None
        return state.state in (STATE_ON, STATE_OPEN)

    def _actuator_confirmed(self, act: Actuator, want_on: bool) -> bool:
        """True once every entity of the actuator reports the wanted on/off state.
        Only on/off is checked; a fan's speed is not (fans round to their steps)."""
        return all(
            self._entity_on(entity_id) is want_on
            for entity_id in act.entities or [act.entity_id]
        )

    @staticmethod
    def _retry_delay(act: Actuator, attempts: int) -> timedelta:
        """How long to wait for confirmation after `attempts` sends: doubling from
        the base to the cap, and never shorter than the actuator's own override
        confirmation window — a device known to report late gets that long."""
        doublings = min(max(attempts - 1, 0), 16)  # bounded: no overflow, ever
        seconds = min(COMMAND_RETRY_BASE_SEC * 2**doublings, COMMAND_RETRY_MAX_SEC)
        return max(timedelta(seconds=seconds), act.override_grace)

    def _confirm_command(
        self, act: Actuator, rt: ActuatorRuntime, now: datetime
    ) -> None:
        """The device reached the commanded state: stop waiting, and say so if it
        took more than one send."""
        attempts = rt.send_attempts
        rt.awaiting_confirm = False
        rt.send_attempts = 0
        if attempts > 1:
            _LOGGER.info(
                "Aeolus: %s turned %s after %d attempts",
                act.name,
                "on" if rt.commanded_on else "off",
                attempts,
            )
            self.record_action(
                "command_confirmed",
                actuator=act,
                setpoint=rt.commanded_setpoint,
                reason=f"{attempts} attempts",
                now=now,
            )

    def _retry_unconfirmed(self, act_id: str, now: datetime) -> None:
        """Re-send a command the device has not acted on (FR-L5c).

        Covers a call that raised, one the device ignored, and one sent while it
        was unreachable, in both directions: a failed ON would leave the space
        unventilated and a failed OFF would leave the device running.
        """
        act = self.actuators[act_id]
        rt = self._act_runtime[act_id]
        want_on = rt.commanded_on
        if self._actuator_confirmed(act, want_on):
            self._confirm_command(act, rt, now)
            return
        if rt.last_command_sent is None or self.actuator_is_overridden(act_id, now):
            return
        if now - rt.last_command_sent < self._retry_delay(act, rt.send_attempts):
            return
        # Only an entity settled in the wrong state can be re-commanded usefully.
        # Home Assistant drops calls to an unavailable entity, and a cover still
        # travelling has not given its answer; both are picked up once they settle.
        if not any(
            self._entity_on(entity_id) is (not want_on)
            for entity_id in act.entities or [act.entity_id]
        ):
            return
        word = "on" if want_on else "off"
        # Log and record BEFORE re-sending, so a device that answers at once has
        # its confirmation recorded after the retry, not before it.
        if rt.send_attempts == 1:
            _LOGGER.warning(
                "Aeolus: %s did not turn %s — re-sending the command", act.name, word
            )
            self.record_action(
                "command_retry", actuator=act, setpoint=rt.commanded_setpoint, now=now
            )
        elif rt.send_attempts == COMMAND_STALLED_ATTEMPTS:
            _LOGGER.warning(
                "Aeolus: %s is still not %s after %d attempts — "
                "retrying every %d min until it responds",
                act.name,
                word,
                rt.send_attempts,
                COMMAND_RETRY_MAX_SEC // 60,
            )
            self.record_action(
                "command_stalled",
                actuator=act,
                setpoint=rt.commanded_setpoint,
                reason=f"{rt.send_attempts} attempts",
                now=now,
            )
        else:
            _LOGGER.debug(
                "Aeolus: re-sending %s to %s (attempt %d)",
                word,
                act.name,
                rt.send_attempts + 1,
            )
        self._send_command(act, rt.commanded_setpoint, now, retry=True)

    # --- control tick ----------------------------------------------------
    @callback
    def _async_tick(self, now: datetime) -> None:
        self._evaluate(now)
        # Refresh status/reason/mitigation entities each tick even absent a source
        # change, so explainability (FR-U2) and mitigation state track the controller.
        for space_id in self.spaces:
            async_dispatcher_send(
                self.hass, signal_space_update(self.entry_id, space_id)
            )

    @callback
    def request_evaluation(self) -> None:
        """Run the control loop now (e.g. after a target/mode/enable change)."""
        self._evaluate(dt_util.utcnow())

    def _evaluate(self, now: datetime) -> None:
        self._promote_pending_overrides(now)
        controller.evaluate(self, now)

    @callback
    def _promote_pending_overrides(self, now: datetime) -> None:
        """Confirm a divergence that has outlasted its grace window (FR-L7b)."""
        for act_id, rt in self._act_runtime.items():
            if rt.divergence_since is None:
                continue
            grace = self.actuators[act_id].override_grace
            if grace > timedelta(0) and now - rt.divergence_since >= grace:
                rt.overridden_until = now + OVERRIDE_WINDOW
                rt.divergence_since = None
                _LOGGER.info(
                    "Aeolus: %s override confirmed (divergence outlasted %s) — "
                    "yielding control for %d min",
                    self.actuators[act_id].name,
                    grace,
                    OVERRIDE_WINDOW.total_seconds() // 60,
                )
                self.record_action(
                    "override",
                    actuator=self.actuators[act_id],
                    reason="manual change confirmed",
                    now=now,
                )

    # --- availability (entity-unavailable / log-when-unavailable) --------
    def space_available(self, space_id: str) -> bool:
        """True if at least one of the space's primary-metric sensors is usable."""
        srt = self._runtime.get(space_id)
        space = self.spaces.get(space_id)
        if srt is None or space is None or not space.metrics:
            return False
        return bool(self._read_metric_values(space.metrics[srt.primary]))

    @callback
    def _refresh_availability(self, space_id: str) -> None:
        """Recompute availability; log + notify entities only on transitions."""
        available = self.space_available(space_id)
        if available == self._space_available.get(space_id):
            return
        self._space_available[space_id] = available
        name = self.spaces[space_id].name
        if available:
            _LOGGER.info("Aeolus: CO2 source(s) for %s are available again", name)
        else:
            _LOGGER.warning(
                "Aeolus: all CO2 sources for %s are unavailable — "
                "entity unavailable, mitigation suspended",
                name,
            )
        async_dispatcher_send(self.hass, signal_space_update(self.entry_id, space_id))

    # --- read API (entities + controller) --------------------------------
    def space_runtime(self, space_id: str) -> SpaceRuntime | None:
        return self._runtime.get(space_id)

    def actuator_runtime(self, act_id: str) -> ActuatorRuntime | None:
        return self._act_runtime.get(act_id)

    def space_effective_ach(self, space_id: str) -> float | None:
        srt = self._runtime.get(space_id)
        m = srt.primary_metric if srt is not None else None
        if m is None or m.value is None or m.slope_per_min is None:
            return None
        return effective_ach(m.slope_per_min * 60.0, m.value, m.floor)

    def space_time_to_target_min(self, space_id: str) -> float | None:
        srt = self._runtime.get(space_id)
        space = self.spaces.get(space_id)
        m = srt.primary_metric if srt is not None else None
        if m is None or space is None or m.value is None or m.slope_per_min is None:
            return None
        return time_to_target_min(
            m.value, space.target_ppm, m.slope_per_min * 60.0, m.floor
        )

    # --- per-metric read API (FR-E5–E9 parity) ---------------------------
    def metric_runtime(self, space_id: str, midx: int) -> MetricRuntime | None:
        srt = self._runtime.get(space_id)
        if srt is None or not (0 <= midx < len(srt.metrics)):
            return None
        return srt.metrics[midx]

    def metric_value(self, space_id: str, midx: int) -> float | None:
        mrt = self.metric_runtime(space_id, midx)
        return None if mrt is None else mrt.value

    def metric_slope_per_min(self, space_id: str, midx: int) -> float | None:
        mrt = self.metric_runtime(space_id, midx)
        return None if mrt is None else mrt.slope_per_min

    def metric_available(self, space_id: str, midx: int) -> bool:
        """A metric is available if any of its member sensors is currently usable."""
        space = self.spaces.get(space_id)
        if space is None or not (0 <= midx < len(space.metrics)):
            return False
        return bool(self._read_metric_values(space.metrics[midx]))

    def metric_manage(self, space_id: str, midx: int) -> bool:
        mrt = self.metric_runtime(space_id, midx)
        return True if mrt is None else mrt.manage

    def set_metric_manage(self, space_id: str, midx: int, manage: bool) -> None:
        """FR-E9 gate: include/exclude a metric's actuator demand, then re-evaluate."""
        mrt = self.metric_runtime(space_id, midx)
        if mrt is not None and mrt.manage != manage:
            mrt.manage = manage
            self.request_evaluation()

    def metric_threshold(self, space_id: str, midx: int) -> float | None:
        """The metric's tier-1 engage threshold (FR-E7), or None if no ladder."""
        space = self.spaces.get(space_id)
        if space is None or not (0 <= midx < len(space.metrics)):
            return None
        tiers = space.metrics[midx].tiers
        return tiers[0].engage_at if tiers else None

    def set_metric_threshold(self, space_id: str, midx: int, value: float) -> None:
        """Adjust the tier-1 engage threshold live (FR-E7), keeping its release
        below it for hysteresis; then re-evaluate."""
        space = self.spaces.get(space_id)
        if space is None or not (0 <= midx < len(space.metrics)):
            return
        tiers = space.metrics[midx].tiers
        if not tiers:
            return
        tiers[0].engage_at = value
        if tiers[0].release_at >= value:
            tiers[0].release_at = value * DEFAULT_RELEASE_FRACTION
        self.request_evaluation()

    def metric_tiers_view(self, space_id: str, midx: int) -> list[dict[str, object]]:
        """Read-only render of a metric's full ladder — engage/release + per-actuator
        setpoints keyed by actuator NAME — so it's viewable without re-authoring."""
        space = self.spaces.get(space_id)
        if space is None or not (0 <= midx < len(space.metrics)):
            return []
        view: list[dict[str, object]] = []
        for tier in space.metrics[midx].tiers:
            view.append(
                {
                    "engage_at": tier.engage_at,
                    "release_at": tier.release_at,
                    "setpoints": {
                        (
                            self.actuators[aid].name if aid in self.actuators else aid
                        ): level
                        for aid, level in tier.setpoints.items()
                    },
                }
            )
        return view

    def _space_actuator_ids(self, space_id: str) -> set[str]:
        """Every actuator referenced by any tier of any of the space's metrics."""
        ids: set[str] = set()
        space = self.spaces.get(space_id)
        if space is not None:
            for metric in space.metrics:
                for tier in metric.tiers:
                    ids.update(tier.setpoints)
        return ids

    def space_active_actuator_names(self, space_id: str) -> list[str]:
        """Names of this space's actuators Aeolus currently has commanded on (FR-E2)."""
        names = [
            self.actuators[aid].name
            for aid in self._space_actuator_ids(space_id)
            if (art := self._act_runtime.get(aid)) is not None and art.commanded_on
        ]
        return sorted(names)

    def space_mitigating(self, space_id: str) -> bool:
        srt = self._runtime.get(space_id)
        return bool(srt is not None and srt.mitigating)

    def space_driving_metrics(self, space_id: str) -> list[MetricKind]:
        """Kinds whose ladder is currently engaged AND managed (FR-E6 attribution)."""
        srt = self._runtime.get(space_id)
        space = self.spaces.get(space_id)
        if srt is None or space is None or space.mode is not SpaceMode.MANAGE:
            return []
        return [m.kind for m in srt.metrics if m.manage and m.active_tier >= 0]

    def _all_stale(self, srt: SpaceRuntime, now: datetime) -> bool:
        return bool(srt.metrics) and all(
            is_stale(m.member_seen, now) for m in srt.metrics
        )

    def space_attention(self, space_id: str, now: datetime | None = None) -> bool:
        """True if ANY driven metric is stale, maxed-and-still-high, or elevated &
        not improving — not CO₂ alone (FR-E6 correctness)."""
        now = now or dt_util.utcnow()
        srt = self._runtime.get(space_id)
        space = self.spaces.get(space_id)
        if srt is None or space is None:
            return False
        for midx, metric in enumerate(space.metrics):
            mrt = srt.metrics[midx]
            if is_stale(mrt.member_seen, now):
                return True
            value = mrt.value
            if value is None or not metric.tiers:
                continue
            if value > metric.tiers[-1].engage_at:  # at/over the top tier
                return True
            # "Elevated & not improving" keys on the ENGAGED tier (active_tier,
            # which carries the engage/release hysteresis) — NOT a bare
            # value > release_at. Two reasons: (1) it matches what space_reason
            # calls "elevated" (engage threshold), so status and reason can never
            # contradict ("attention" while the reason says "OK — within range");
            # (2) a metric merely resting in its hysteresis band (active_tier=-1)
            # no longer flaps attention on every slope sign-flip. "Not improving"
            # uses the engine's existing convergence deadband (slope not clearly
            # falling), so sensor noise around zero doesn't toggle it either.
            slope = mrt.slope_per_min
            if (
                mrt.manage
                and mrt.active_tier >= 0
                and (slope is None or slope >= -CONVERGENCE_SLOPE_PPM_PER_MIN)
            ):
                return True
        return False

    def space_status(self, space_id: str, now: datetime | None = None) -> str:
        """One-word status across all metrics (FR-E2)."""
        now = now or dt_util.utcnow()
        srt = self._runtime.get(space_id)
        space = self.spaces.get(space_id)
        if srt is None or space is None or not self.space_available(space_id):
            return "unavailable"
        if self._all_stale(srt, now):
            return "stale"
        if self.paused:
            return "paused"
        if space.mode is SpaceMode.OFF:
            return "off"
        if space.mode is SpaceMode.MONITOR:
            return "monitor"
        if self.space_mitigating(space_id):
            return "mitigating"
        if self.space_attention(space_id, now):
            return "attention"
        return "ok"

    def space_reason(self, space_id: str, now: datetime | None = None) -> str:
        """Plain-language *why* the current action (FR-U2 explainability)."""
        now = now or dt_util.utcnow()
        srt = self._runtime.get(space_id)
        space = self.spaces.get(space_id)
        if srt is None or space is None:
            return "Not configured"
        if not self.space_available(space_id):
            return "Sensor unavailable — mitigation suspended"
        if self._all_stale(srt, now):
            return "Sensor stale — mitigation suspended"
        if self.paused:
            return "Aeolus management off (master switch)"
        if space.mode is SpaceMode.OFF:
            return "Mode off — not managing"
        if space.mode is SpaceMode.MONITOR:
            return "Monitor only — observing, not acting"
        # MANAGE: name the metrics whose ladder is engaged and managed.
        driving = [
            (metric, mrt)
            for midx, metric in enumerate(space.metrics)
            if (mrt := srt.metrics[midx]).manage and mrt.active_tier >= 0
        ]
        if driving:
            parts = [
                f"{METRIC_LABEL[m.kind]} tier {mrt.active_tier + 1}"
                for m, mrt in driving
            ]
            acts = self.space_active_actuator_names(space_id)
            if acts:
                return f"Mitigating {', '.join(parts)} → {', '.join(acts)}"
            cause = self._blocking_cause(space_id, now)
            tail = f" — {cause}" if cause else " — no eligible actuator"
            return f"{', '.join(parts)} demanded{tail}"
        # Not driving: surface an elevated-but-not-acting metric (gated or blocked).
        for midx, metric in enumerate(space.metrics):
            mrt = srt.metrics[midx]
            value = mrt.value
            if value is None or not metric.tiers or value <= metric.tiers[0].engage_at:
                continue
            label = METRIC_LABEL[metric.kind]
            if not mrt.manage:
                return f"{label} elevated — monitoring only (Manage {label} off)"
            cause = self._blocking_cause(space_id, now)
            return f"{label} elevated — {cause}" if cause else f"{label} elevated"
        # A stale member sensor needs attention even when its last value was in
        # range — surface it so status ("attention") and reason never disagree.
        for midx, metric in enumerate(space.metrics):
            if is_stale(srt.metrics[midx].member_seen, now):
                return (
                    f"{METRIC_LABEL[metric.kind]} sensor stale — "
                    "readings may be outdated"
                )
        return "OK — all metrics within range"

    def _blocking_cause(self, space_id: str, now: datetime) -> str | None:
        """Why eligible actuators for an elevated metric aren't running (FR-U2)."""
        space = self.spaces.get(space_id)
        if space is None:
            return None
        act_ids = self._space_actuator_ids(space_id)
        for aid in act_ids:
            if self.actuator_is_overridden(aid, now):
                until = self._act_runtime[aid].overridden_until
                mins = int((until - now).total_seconds() // 60) + 1 if until else 0
                return f"manual override — yielding {mins} min"
        for aid in act_ids:
            act = self.actuators.get(aid)
            if act is not None and outdoor_air_vetoed(self.hass, act, space):
                return "outdoor-air quality veto"
        for aid in act_ids:
            act = self.actuators.get(aid)
            art = self._act_runtime.get(aid)
            if (
                act is not None
                and art is not None
                and max_runtime_exceeded(art, act, now)
            ):
                return "runtime cap reached"
        return None
