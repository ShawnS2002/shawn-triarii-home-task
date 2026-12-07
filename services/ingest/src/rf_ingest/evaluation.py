"""Pure rule-evaluation logic: no database, no broker, no clock. Fully unit-testable.

Two questions per observation:
1. Does it match the rule right now?  -> matches()           (stateless)
2. What does that match do to the signal's condition?  -> advance()   (state machine, D9/D12)

Condition state machine for one signal (rule + sensor + frequency, D14):

    (none) --match--> PENDING --persisted >= min_duration_s--> CONFIRMED
               ^         |                                        |
               |   gap > max_gap_s                         gap > max_gap_s
               +---------+----------------------------------------+
                         (reset: start a new pending period)

All times are EVENT times (observation timestamps), never arrival times (D12).
"""

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol

# Cap on observation ids remembered while pending (bounds row size for slow-confirming rules).
MAX_PENDING_IDS = 500


class RuleLike(Protocol):
    band_min_mhz: float
    band_max_mhz: float
    threshold_dbm: float
    min_duration_s: int


def matches(rule: RuleLike, frequency_mhz: float, power_dbm: float) -> bool:
    """power_threshold: inside the band (inclusive) AND power strictly above the threshold."""
    return (
        rule.band_min_mhz <= frequency_mhz <= rule.band_max_mhz and power_dbm > rule.threshold_dbm
    )


@dataclass(frozen=True)
class ConditionState:
    frequency_mhz: float
    first_ts: datetime
    last_ts: datetime
    confirmed: bool = False
    pending_observation_ids: tuple[int, ...] = field(default_factory=tuple)


class Action(StrEnum):
    PENDING = "pending"  # state updated, nothing to publish yet (e.g. a short burst so far)
    CONFIRMED = "confirmed"  # just crossed min_duration_s -> publish condition.confirmed
    MATCH = "match"  # already confirmed -> publish condition.match
    LATE = "late"  # too old to affect state; observation is stored but ignored here


@dataclass(frozen=True)
class Timing:
    max_gap_s: float
    allowed_lateness_s: float


def _new_pending(freq: float, ts: datetime, obs_id: int, min_duration_s: int):
    state = ConditionState(freq, ts, ts, False, (obs_id,))
    if min_duration_s <= 0:  # a rule with no duration requirement confirms immediately
        return replace(state, confirmed=True), Action.CONFIRMED
    return state, Action.PENDING


def advance(
    state: ConditionState | None,
    *,
    obs_id: int,
    ts: datetime,
    frequency_mhz: float,
    min_duration_s: int,
    timing: Timing,
) -> tuple[ConditionState, Action]:
    """Apply one matching observation to a signal's condition state."""
    if state is None:
        return _new_pending(frequency_mhz, ts, obs_id, min_duration_s)

    gap = timedelta(seconds=timing.max_gap_s)
    lateness = timedelta(seconds=timing.allowed_lateness_s)

    # Late: older than the newest event time we've seen for this signal minus allowed lateness,
    # or so far before the condition's start that it would bridge a gap. Stored, not evaluated.
    if ts < state.last_ts - lateness or ts < state.first_ts - gap:
        return state, Action.LATE

    # Gap: the signal was absent longer than max_gap_s -> the old run is over, start a new one.
    # (Applies to confirmed conditions too, so a new run must persist min_duration_s again.)
    if ts > state.last_ts + gap:
        return _new_pending(frequency_mhz, ts, obs_id, min_duration_s)

    # Within the run (possibly out of order): order-independent min/max aggregation (D12).
    first, last = min(state.first_ts, ts), max(state.last_ts, ts)

    if state.confirmed:
        return replace(state, first_ts=first, last_ts=last), Action.MATCH

    ids = (*state.pending_observation_ids, obs_id)[-MAX_PENDING_IDS:]
    updated = replace(state, first_ts=first, last_ts=last, pending_observation_ids=ids)
    if (last - first).total_seconds() >= min_duration_s:
        return replace(updated, confirmed=True), Action.CONFIRMED
    return updated, Action.PENDING


class _HasFreq(Protocol):
    frequency_mhz: float


def pick_condition[T: _HasFreq](
    candidates: list[T], frequency_mhz: float, tolerance: float
) -> T | None:
    """Among a sensor's conditions for a rule, the one closest in frequency within tolerance."""
    in_range = [c for c in candidates if abs(c.frequency_mhz - frequency_mhz) <= tolerance]
    return min(in_range, key=lambda c: abs(c.frequency_mhz - frequency_mhz), default=None)
