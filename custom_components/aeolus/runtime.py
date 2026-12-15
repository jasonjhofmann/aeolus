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


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _stored_time(value: object) -> datetime | None:
    """Parse a stored timestamp. None stays None; anything that is not an
    offset-aware ISO time raises ValueError, so the whole record is refused."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("timestamp is not text")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timestamp has no UTC offset")
    return parsed


def _stored_ids(value: object) -> frozenset[str]:
    if value is None:
        return frozenset()
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError("not a list of entity ids")
    return frozenset(value)


def _stored_int(value: object, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("not a whole number")
    if not low <= value <= high:
        raise ValueError("out of range")
    return value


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
    # actuator_on | actuator_off | override | override_ended | veto_engaged |
    # veto_cleared | runtime_capped | command_retry | command_stalled |
    # command_confirmed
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
    # Command confirmation (FR-L5c), kept per entity: the entities that have not
    # yet answered the on/off state last commanded. A differing report from one
    # of them means the command has not taken effect there — it is re-sent, and
    # it is not a manual override. An entity that has answered is back under
    # normal override detection, so one unreachable member of a group cannot
    # hide a manual change to the others. `send_attempts` counts the sends still
    # unanswered.
    unconfirmed: frozenset[str] = frozenset()
    # The unconfirmed entities that were unreachable when the command last went
    # out. Home Assistant drops a call to an unavailable entity, so nothing was
    # delivered: the command is sent again as soon as the entity can be reached,
    # whatever state it comes back in.
    undelivered: frozenset[str] = frozenset()
    # Entities the ON of the current run has reached: reachable when an ON went
    # out, or seen on since. The OFF that ends the run is owed to these, even
    # if a later re-send to one of them is itself still unanswered.
    reached: frozenset[str] = frozenset()
    send_attempts: int = 0
    # Spaces (by id) the outdoor-AQ veto applied to at the last evaluation, for
    # transition logging. Per Space: each has its own threshold (FR-G3).
    aq_vetoed_spaces: frozenset[str] = frozenset()

    @property
    def commanded_on(self) -> bool:
        return self.commanded_setpoint > 0

    @property
    def awaiting_confirm(self) -> bool:
        """True while any entity has yet to answer the last command."""
        return bool(self.unconfirmed)

    def to_store(self) -> dict[str, object]:
        """The command state worth keeping across a reload or restart (FR-L5d).

        Left out on purpose: the last-seen veto set, which is recomputed on the
        first evaluation.
        """
        return {
            "commanded_setpoint": self.commanded_setpoint,
            "on_since": _iso(self.on_since),
            "last_change": _iso(self.last_change),
            "last_command_sent": _iso(self.last_command_sent),
            "overridden_until": _iso(self.overridden_until),
            "divergence_since": _iso(self.divergence_since),
            "unconfirmed": sorted(self.unconfirmed),
            "undelivered": sorted(self.undelivered),
            "reached": sorted(self.reached),
            "send_attempts": self.send_attempts,
        }

    @classmethod
    def from_store(cls, data: object) -> ActuatorRuntime | None:
        """Rebuild from :meth:`to_store`. None if any field is unusable: an
        actuator that starts from defaults is always safe, a half-read one is not.
        """
        if not isinstance(data, dict):
            return None
        try:
            sent = _stored_time(data.get("last_command_sent"))
            unconfirmed = _stored_ids(data.get("unconfirmed"))
            if sent is None:
                unconfirmed = frozenset()  # a wait needs the send it waits on
            return cls(
                commanded_setpoint=_stored_int(data.get("commanded_setpoint"), 0, 100),
                on_since=_stored_time(data.get("on_since")),
                last_change=_stored_time(data.get("last_change")),
                last_command_sent=sent,
                overridden_until=_stored_time(data.get("overridden_until")),
                divergence_since=_stored_time(data.get("divergence_since")),
                unconfirmed=unconfirmed,
                undelivered=_stored_ids(data.get("undelivered")) & unconfirmed,
                reached=_stored_ids(data.get("reached")),
                send_attempts=_stored_int(data.get("send_attempts", 0), 0, 10**9)
                if unconfirmed
                else 0,
            )
        except ValueError:
            return None
