"""Unit tests for the pure rule-evaluation logic (no DB, no broker)."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from rf_ingest.evaluation import Action, ConditionState, Timing, advance, matches, pick_condition

T0 = datetime(2026, 10, 6, 10, 0, 0, tzinfo=UTC)
TIMING = Timing(max_gap_s=5, allowed_lateness_s=30)


@dataclass
class R:
    band_min_mhz: float = 2400.0
    band_max_mhz: float = 2483.5
    threshold_dbm: float = -50.0
    min_duration_s: int = 10


def at(s: float) -> datetime:
    return T0 + timedelta(seconds=s)


def feed(times: list[float], min_duration_s: int = 10, freq: float = 2437.0):
    """Feed matching observations at the given second offsets; return (state, actions)."""
    state, actions = None, []
    for i, t in enumerate(times):
        state, action = advance(
            state,
            obs_id=i,
            ts=at(t),
            frequency_mhz=freq,
            min_duration_s=min_duration_s,
            timing=TIMING,
        )
        actions.append(action)
    return state, actions


# --- matches() ---------------------------------------------------------------------------


def test_match_requires_band_and_power_above_threshold():
    rule = R()
    assert matches(rule, 2437.0, -42.5)
    assert not matches(rule, 2437.0, -50.0)  # equal is not "above"
    assert not matches(rule, 2500.0, -10.0)  # outside band
    assert matches(rule, 2400.0, -49.0)  # band edges are inclusive
    assert matches(rule, 2483.5, -49.0)


# --- advance(): the requirements from the brief --------------------------------------------


def test_persistent_signal_confirms_after_min_duration():
    _, actions = feed([0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11])
    assert actions[:10] == [Action.PENDING] * 10
    assert actions[10] is Action.CONFIRMED  # 10 s elapsed in event time
    assert actions[11] is Action.MATCH  # further matches update the alert


def test_short_burst_never_confirms():
    state, actions = feed([0, 1, 2, 3])
    assert Action.CONFIRMED not in actions
    assert not state.confirmed


def test_two_bursts_separated_by_a_gap_do_not_add_up():
    # 0..3 s, silence of 8 s (> max_gap 5 s), then 11..14 s: span 14 s but never 10 s continuous.
    _, actions = feed([0, 1, 2, 3, 11, 12, 13, 14])
    assert Action.CONFIRMED not in actions


def test_confirmed_condition_rearms_after_gap():
    # Confirm, go silent longer than max_gap, come back: needs min_duration again.
    _, actions = feed([*range(0, 11), 30, 31])
    assert actions[10] is Action.CONFIRMED
    assert actions[11] is Action.PENDING and actions[12] is Action.PENDING


def test_out_of_order_within_lateness_is_order_independent():
    # Same observations, shuffled: still confirms, with the same first/last event times.
    ordered, _ = feed([0, 2, 4, 6, 8, 10])
    shuffled, actions = feed([0, 4, 2, 8, 6, 10])
    assert Action.CONFIRMED in actions
    assert (shuffled.first_ts, shuffled.last_ts) == (ordered.first_ts, ordered.last_ts)


def test_late_observation_is_ignored_for_state():
    state = ConditionState(2437.0, at(100), at(140), confirmed=True)
    new, action = advance(
        state, obs_id=99, ts=at(100), frequency_mhz=2437.0, min_duration_s=10, timing=TIMING
    )
    assert action is Action.LATE  # 40 s older than newest > 30 s allowed lateness
    assert new == state


def test_zero_min_duration_confirms_immediately():
    _, actions = feed([0], min_duration_s=0)
    assert actions == [Action.CONFIRMED]


def test_confirmed_event_carries_pending_observations():
    state, _ = feed(list(range(0, 11)))
    assert state.confirmed
    assert state.pending_observation_ids == tuple(range(11))


# --- pick_condition() ----------------------------------------------------------------------


@dataclass
class C:
    frequency_mhz: float


def test_pick_condition_uses_tolerance_and_nearest():
    a, b = C(2437.00), C(2437.08)
    assert pick_condition([a, b], 2437.07, 0.1) is b
    assert pick_condition([a, b], 2437.30, 0.1) is None
