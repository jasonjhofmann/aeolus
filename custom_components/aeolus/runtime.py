"""Live derived/command state for Aeolus — the runtime image of the domain model.

A dependency-light leaf module (imports only const + ema) so the guardrail
(safety.py) and the engine can both depend on these types WITHOUT a circular
import. Parsed config lives in models.py; this is the mutable per-tick state the
engine maintains and the controller/safety read.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .const import MetricKind
from .ema import SlopeTracker, TimeAwareEMA


def _opt_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


@dataclass(slots=True)
class MetricRuntime:
    """Live derived state for ONE metric of a Space (FR-P/FR-T)."""

    kind: MetricKind
    ema: TimeAwareEMA
    slope: SlopeTracker
    floor: float
    last_raw: float | None = None
    active_tier: int = -1  # staircase hysteresis (FR-T3); -1 = no tier engaged
    # Per-metric management gate (FR-E9): True → contributes actuator demand;
    # False → monitor-only (value/status still surfaced, no demand). Toggled by
    # the advanced "Manage <metric>" switch; the space Mode is the master (FR-L6).
    manage: bool = True
    member_seen: dict[str, datetime] = field(default_factory=dict)

    @property
    def value(self) -> float | None:
        return self.ema.value

    @property
    def slope_per_min(self) -> float | None:
        per_sec = self.slope.per_second
        return None if per_sec is None else round(per_sec * 60.0, 2)


@dataclass(slots=True)
class SpaceRuntime:
    """Per-space runtime: one MetricRuntime per metric + the mitigation latch.

    The space-level read API (ema_ppm/slope/member_seen) proxies the *primary*
    metric (the CO₂ one if present, else the first) so the existing Space CO₂
    sensor + slope/ACH entities keep working unchanged.
    """

    metrics: list[MetricRuntime]
    primary: int = 0
    mitigating: bool = False  # any metric tier engaged (FR-L1)

    @property
    def primary_metric(self) -> MetricRuntime | None:
        return self.metrics[self.primary] if self.metrics else None

    @property
    def ema_ppm(self) -> float | None:
        m = self.primary_metric
        return None if m is None else m.value

    @property
    def slope_ppm_per_min(self) -> float | None:
        m = self.primary_metric
        return None if m is None else m.slope_per_min

    @property
    def last_raw_ppm(self) -> float | None:
        m = self.primary_metric
        return None if m is None else m.last_raw

    @property
    def member_seen(self) -> dict[str, datetime]:
        m = self.primary_metric
        return m.member_seen if m is not None else {}


@dataclass(slots=True)
class AeolusAction:
    """One recorded engine decision (FR-U2): what action, when, and why.

    Appended to the engine's bounded action ring and mirrored into the
    ``aeolus_action`` HA event. ``message`` is the pre-humanized one-liner the
    logbook + viewer render; the structured fields let consumers filter/group.
    """

    ts: datetime
    # actuator_on | actuator_off | override | veto_engaged | veto_cleared |
    # runtime_capped | command_retry | command_stalled | command_confirmed
    action: str
    message: str
    actuator_id: str | None = None
    actuator_name: str | None = None
    setpoint: int | None = None
    spaces: list[str] = field(default_factory=list)
    reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        """JSON-roundtrippable form (for diagnostics + the .storage ring)."""
        return {
            "ts": self.ts.isoformat(),
            "action": self.action,
            "message": self.message,
            "actuator_id": self.actuator_id,
            "actuator_name": self.actuator_name,
            "setpoint": self.setpoint,
            "spaces": list(self.spaces),
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> AeolusAction | None:
        """Rebuild from :meth:`to_dict`; ``None`` if the timestamp is unparseable."""
        try:
            ts = datetime.fromisoformat(str(data["ts"]))
        except KeyError, TypeError, ValueError:
            return None
        spaces = data.get("spaces")
        setpoint = data.get("setpoint")
        return cls(
            ts=ts,
            action=str(data.get("action", "")),
            message=str(data.get("message", "")),
            actuator_id=_opt_str(data.get("actuator_id")),
            actuator_name=_opt_str(data.get("actuator_name")),
            setpoint=int(setpoint) if isinstance(setpoint, int) else None,
            spaces=[str(s) for s in spaces] if isinstance(spaces, list) else [],
            reason=_opt_str(data.get("reason")),
        )


@dataclass(slots=True)
class ActuatorRuntime:
    """Aeolus's command state for one actuator. `commanded_setpoint` is 0..100
    (0 = off; a fan %, or just on/off for switches/covers) — v3 variable drive."""

    commanded_setpoint: int = 0
    on_since: datetime | None = None
    last_change: datetime | None = None
    last_command_sent: datetime | None = (
        None  # last time a service fired (rearm cadence)
    )
    overridden_until: datetime | None = None
    divergence_since: datetime | None = (
        None  # state≠command since (override confirmation, FR-L7b)
    )
    # Command confirmation (FR-L5c): set when a command goes out and cleared once
    # every entity reports the commanded on/off state. While set, a differing
    # state means the command has not taken effect — it is re-sent, and it is not
    # a manual override. `send_attempts` counts the sends still unanswered.
    awaiting_confirm: bool = False
    send_attempts: int = 0
    # Spaces (by id) the outdoor-AQ veto applied to at the last evaluation, for
    # transition logging. Per Space: each has its own threshold (FR-G3).
    aq_vetoed_spaces: frozenset[str] = frozenset()

    @property
    def commanded_on(self) -> bool:
        return self.commanded_setpoint > 0
