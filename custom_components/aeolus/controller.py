"""Mitigation control + arbitration (FR-L*, FR-T) — v3 graduated staircase.

Each Space metric runs a tier ladder with engage/release hysteresis (FR-T2/T3).
The active tier's per-actuator setpoints are arbitrated by `max` across all
metrics (FR-T / decision #5), gated by capability (a recirculating filter can't
reduce CO₂, FR-P5) and the outdoor-AQ veto (FR-G3). Min on/off, the override
yield (FR-L7/b), and re-arm are applied by the engine's `command_actuator`.

The CO₂ control shipped in v1 is the 2-tier special case (high → target).

Deferred / not yet wired into the staircase: induced/pressure edges (FR-X3) —
the `_induced_applicable` helper is retained (and unit-tested) for re-integration.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING

from .const import (
    CONVERGENCE_SLOPE_PPM_PER_MIN,
    MECHANISM_REDUCES,
    SpaceMode,
)
from .safety import is_stale, max_runtime_exceeded, outdoor_air_vetoed

_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .engine import AeolusEngine
    from .models import Actuator, Influence, Metric, Space
    from .runtime import MetricRuntime


def evaluate(engine: AeolusEngine, now: datetime) -> None:
    """Decide every actuator's setpoint from the metric tier ladders and command it."""
    if engine.paused:
        return  # master switch off → stop managing (leaves devices as-is)

    desired: dict[str, int] = {act_id: 0 for act_id in engine.actuators}
    # Setpoints kept only because a metric has had no reading since start.
    held: dict[str, int] = {}
    for space_id, space in engine.spaces.items():
        srt = engine.space_runtime(space_id)
        if srt is None:
            continue
        if space.mode is not SpaceMode.MANAGE:
            srt.mitigating = False  # FR-L6: monitor/off → never actuate
            continue
        active = False
        for midx, metric in enumerate(space.metrics):
            if midx >= len(srt.metrics):
                continue
            mrt = srt.metrics[midx]
            if is_stale(mrt.member_seen, now):
                if not mrt.member_seen and engine.awaiting_first_readings(now):
                    # No reading since Aeolus started: the sensor has not loaded
                    # yet, which is not the same as one gone quiet. Start nothing,
                    # but keep running what this metric had running (FR-L5d).
                    active = _hold_running(engine, space, metric, mrt, held) or active
                    continue
                mrt.active_tier = -1  # FR-G5: never actuate blind; clear the latch
                continue
            value = mrt.value
            if value is None:
                continue
            # Update the tier latch for ALL fresh metrics so the value/status surface
            # is correct (FR-E5/E6) — but only a *managed* metric contributes demand.
            tier_idx = _active_tier(metric, mrt, value)
            if tier_idx is None or not mrt.manage:  # FR-E9 per-metric gate
                continue
            active = True
            for act_id, setpoint in metric.tiers[tier_idx].setpoints.items():
                act = engine.actuators.get(act_id)
                if act is None or not _actuator_eligible(engine, act, space, metric):
                    continue
                desired[act_id] = max(desired[act_id], int(setpoint))
        srt.mitigating = active

    for act_id, act in engine.actuators.items():
        art = engine.actuator_runtime(act_id)
        # Log outdoor-AQ veto engage/clear once per transition — the key
        # "why didn't it ventilate" signal, otherwise silent. The veto is decided
        # per Space (each has its own threshold), so each transition names the
        # Spaces it is about, not every Space the actuator serves.
        if art is not None:
            vetoed = frozenset(engine.actuator_vetoed_space_ids(act))
            if vetoed != art.aq_vetoed_spaces:
                engaged = engine.space_names(vetoed - art.aq_vetoed_spaces)
                cleared = engine.space_names(art.aq_vetoed_spaces - vetoed)
                art.aq_vetoed_spaces = vetoed
                if engaged:
                    _LOGGER.warning(
                        "Aeolus: %s outdoor-AQ veto engaged for %s — outdoor PM "
                        "over threshold; ventilation via this pathway suspended",
                        act.name,
                        ", ".join(engaged),
                    )
                    engine.record_action(
                        "veto_engaged", actuator=act, now=now, spaces=engaged
                    )
                if cleared:
                    _LOGGER.info(
                        "Aeolus: %s outdoor-AQ veto cleared for %s",
                        act.name,
                        ", ".join(cleared),
                    )
                    engine.record_action(
                        "veto_cleared", actuator=act, now=now, spaces=cleared
                    )
        if engine.actuator_is_overridden(act_id, now):
            continue  # yield to the human/automation (FR-L7)
        setpoint = max(desired[act_id], held.get(act_id, 0))
        # Kept by the startup hold alone: no reading asks for it, so it is left
        # exactly as it is. No command, no re-send, no re-arm — only the runtime
        # cap below may still stop it (FR-G5: never actuate blind).
        hold_only = desired[act_id] == 0 and act_id in held
        if (
            setpoint > 0
            and art is not None
            and art.commanded_on
            and max_runtime_exceeded(art, act, now)
        ):
            # FR-G1 per-actuator runtime cap. Log the transition (still-demanded but
            # force-off) once — command_actuator is idempotent so subsequent ticks
            # won't re-log a no-op.
            _LOGGER.warning(
                "Aeolus: %s hit max runtime (%.0f min) — forcing off "
                "despite active demand",
                act.name,
                act.max_runtime_min,
            )
            engine.record_action("runtime_capped", actuator=act, now=now)
            setpoint = 0
            hold_only = False
        if hold_only:
            continue
        engine.command_actuator(act_id, setpoint, now)


def _hold_running(
    engine: AeolusEngine,
    space: Space,
    metric: Metric,
    mrt: MetricRuntime,
    held: dict[str, int],
) -> bool:
    """Note the actuators this metric had running before the start, at the
    setpoint they already have, so they are not switched off for want of a
    reading. Nothing is started, and the usual gates still apply: the per-metric
    switch, capability and the outdoor-air veto. An actuator started since the
    start is not held: whatever started it will also stop it. True if anything
    was held."""
    if not mrt.manage:
        return False
    any_held = False
    for tier in metric.tiers:
        for act_id in tier.setpoints:
            act = engine.actuators.get(act_id)
            art = engine.actuator_runtime(act_id)
            if act is None or art is None or not art.commanded_on:
                continue
            if not engine.running_since_before_start(art):
                continue
            if not _actuator_eligible(engine, act, space, metric):
                continue
            held[act_id] = max(held.get(act_id, 0), art.commanded_setpoint)
            any_held = True
    return any_held


def _active_tier(metric: Metric, mrt: MetricRuntime, value: float) -> int | None:
    """Highest engaged tier with per-tier hysteresis (FR-T2/T3); updates the latch.

    Escalates while the next tier's engage threshold is exceeded; de-escalates
    while the current tier's release threshold is not. Handles multi-tier jumps.
    """
    tiers = metric.tiers
    cur = mrt.active_tier
    while cur + 1 < len(tiers) and value > tiers[cur + 1].engage_at:
        cur += 1
    while cur >= 0 and value <= tiers[cur].release_at:
        cur -= 1
    mrt.active_tier = cur
    return cur if cur >= 0 else None


def _actuator_eligible(
    engine: AeolusEngine, act: Actuator, space: Space, metric: Metric
) -> bool:
    """Can this actuator reduce this metric, and is it not AQ-vetoed? (FR-P5/G3).

    A recirculating filter (air purifier) is rejected for CO₂; outdoor-air
    mechanisms are blocked when the outdoor-AQ veto trips.
    """
    if metric.kind not in MECHANISM_REDUCES.get(act.mechanism, frozenset()):
        return False
    return not outdoor_air_vetoed(engine.hass, act, space)


# --- Induced edges (FR-X3) — retained for re-integration into the staircase ----
def _space_not_converging(engine: AeolusEngine, space_id: str) -> bool:
    """A space whose smoothed slope isn't falling fast enough (FR-L3 trigger)."""
    rt = engine.space_runtime(space_id)
    if rt is None or rt.slope_ppm_per_min is None:
        return True
    return rt.slope_ppm_per_min >= -CONVERGENCE_SLOPE_PPM_PER_MIN


def _induced_applicable(engine: AeolusEngine, inf: Influence) -> bool:
    """Induced edge valid only when the target isn't converging (FR-L3) AND a named
    source space is meaningfully lower than the target (FR-X3)."""
    if not _space_not_converging(engine, inf.space_id):
        return False
    if inf.source_space_id is None:
        return False
    src = engine.space_runtime(inf.source_space_id)
    tgt = engine.space_runtime(inf.space_id)
    if src is None or tgt is None:
        return False
    src_ppm = src.ema_ppm
    tgt_ppm = tgt.ema_ppm
    if src_ppm is None or tgt_ppm is None:
        return False
    return src_ppm + inf.gap_margin_ppm < tgt_ppm
