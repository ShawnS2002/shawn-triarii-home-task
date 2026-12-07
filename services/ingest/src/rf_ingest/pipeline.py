"""The ingest pipeline for one request: store -> evaluate -> enqueue events. One transaction.

Everything below happens inside a single database transaction (D8, D30):
  1. insert all observations
  2. upsert sensors' last-seen
  3. evaluate each matching observation against its signal's condition (evaluation.py)
  4. write the resulting events to the outbox
  -> commit. Either all of it is stored, or none of it.
"""

from collections import defaultdict
from datetime import UTC, datetime
from uuid import uuid4

import structlog
from rf_common.events import (
    ConditionEvent,
    EventType,
    ObservationRef,
    RuleSnapshot,
)
from sqlalchemy import case, func, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from rf_ingest import evaluation as ev
from rf_ingest import metrics
from rf_ingest.config import Settings
from rf_ingest.models import Observation, OutboxEvent, Rule, RuleCondition, Sensor
from rf_ingest.rules import enabled_rules
from rf_ingest.schemas import ObservationIn

log = structlog.get_logger(__name__)


async def ingest(
    session: AsyncSession, items: list[ObservationIn], settings: Settings
) -> list[int]:
    # Process in event-time order: within a batch this removes most out-of-order effects.
    items = sorted(items, key=lambda o: o.timestamp)

    rows = [
        {
            "sensor_id": o.sensor_id,
            "ts": o.timestamp,
            "frequency_mhz": o.frequency_mhz,
            "bandwidth_khz": o.bandwidth_khz,
            "power_dbm": o.power_dbm,
            "lat": o.location.lat,
            "lon": o.location.lon,
        }
        for o in items
    ]
    ids = list(
        (await session.execute(insert(Observation).returning(Observation.id), rows)).scalars()
    )
    await _upsert_sensors(session, items)

    rules = await enabled_rules(session)
    if rules:
        events = await _evaluate(session, list(zip(ids, items, strict=True)), rules, settings)
        for e in events:
            session.add(
                OutboxEvent(
                    event_id=e.event_id,
                    routing_key=e.event_type.value,
                    payload=e.model_dump(mode="json"),
                )
            )

    await session.commit()
    for o in items:
        metrics.OBSERVATIONS_INGESTED.labels(sensor_id=o.sensor_id).inc()
    return ids


async def _upsert_sensors(session: AsyncSession, items: list[ObservationIn]) -> None:
    """Insert new sensors; for known ones keep the max event time and its location."""
    latest: dict[str, ObservationIn] = {}
    earliest: dict[str, datetime] = {}
    for o in items:  # items are sorted by timestamp
        earliest.setdefault(o.sensor_id, o.timestamp)
        latest[o.sensor_id] = o
    values = [
        {
            "sensor_id": sid,
            "first_seen": earliest[sid],
            "last_seen": o.timestamp,
            "last_lat": o.location.lat,
            "last_lon": o.location.lon,
        }
        for sid, o in latest.items()
    ]
    stmt = pg_insert(Sensor).values(values)
    newer = stmt.excluded.last_seen > Sensor.last_seen  # a late batch must not move last_seen back
    stmt = stmt.on_conflict_do_update(
        index_elements=[Sensor.sensor_id],
        set_={
            "first_seen": func.least(Sensor.first_seen, stmt.excluded.first_seen),
            "last_seen": func.greatest(Sensor.last_seen, stmt.excluded.last_seen),
            "last_lat": case((newer, stmt.excluded.last_lat), else_=Sensor.last_lat),
            "last_lon": case((newer, stmt.excluded.last_lon), else_=Sensor.last_lon),
        },
    )
    await session.execute(stmt)


def _snapshot(rule: Rule) -> RuleSnapshot:
    return RuleSnapshot(
        rule_id=rule.rule_id,
        name=rule.name,
        type=rule.type,
        severity=rule.severity,  # type: ignore[arg-type]
        resolve_after_s=rule.resolve_after_s,
    )


def _ref(obs_id: int, o: ObservationIn) -> ObservationRef:
    return ObservationRef(
        observation_id=obs_id,
        sensor_id=o.sensor_id,
        timestamp=o.timestamp,
        frequency_mhz=o.frequency_mhz,
        bandwidth_khz=o.bandwidth_khz,
        power_dbm=o.power_dbm,
        lat=o.location.lat,
        lon=o.location.lon,
    )


async def _evaluate(
    session: AsyncSession,
    observations: list[tuple[int, ObservationIn]],
    rules: list[Rule],
    settings: Settings,
) -> list[ConditionEvent]:
    timing = ev.Timing(settings.max_gap_s, settings.allowed_lateness_s)
    tol = settings.freq_tolerance_mhz

    # Load the existing conditions for the (rule, sensor) pairs this request touches.
    sensors = {o.sensor_id for _, o in observations}
    rule_ids = [r.rule_id for r in rules]
    existing = (
        await session.execute(
            select(RuleCondition).where(
                RuleCondition.rule_id.in_(rule_ids), RuleCondition.sensor_id.in_(sensors)
            )
        )
    ).scalars()
    conditions: dict[tuple[str, str], list[RuleCondition]] = defaultdict(list)
    for c in existing:
        conditions[(c.rule_id, c.sensor_id)].append(c)

    known: dict[int, ObservationIn] = dict(observations)
    confirmed_events: list[ConditionEvent] = []
    # Matches on confirmed conditions are grouped: one condition.match event per condition per
    # request, instead of one per observation (fewer, larger messages).
    match_groups: dict[RuleCondition, list[ObservationRef]] = defaultdict(list)
    rules_by_condition: dict[RuleCondition, Rule] = {}

    for obs_id, o in observations:
        for rule in rules:
            if not ev.matches(rule, o.frequency_mhz, o.power_dbm):
                continue
            candidates = conditions[(rule.rule_id, o.sensor_id)]
            row = ev.pick_condition(candidates, o.frequency_mhz, tol)
            state = None if row is None else _to_state(row)
            new_state, action = ev.advance(
                state,
                obs_id=obs_id,
                ts=o.timestamp,
                frequency_mhz=o.frequency_mhz,
                min_duration_s=rule.min_duration_s,
                timing=timing,
            )
            if action is ev.Action.LATE:
                metrics.LATE_OBSERVATIONS.labels(rule_id=rule.rule_id).inc()
                log.info("late_observation", rule_id=rule.rule_id, observation_id=obs_id)
                continue

            if row is None:
                row = RuleCondition(id=uuid4(), rule_id=rule.rule_id, sensor_id=o.sensor_id)
                session.add(row)
                candidates.append(row)
            _apply_state(row, new_state)
            rules_by_condition[row] = rule

            if action is ev.Action.CONFIRMED:
                refs = await _refs(session, list(new_state.pending_observation_ids), known)
                row.pending_observation_ids = []  # handed over to the alert service
                metrics.CONDITIONS_CONFIRMED.labels(rule_id=rule.rule_id).inc()
                log.info("condition_confirmed", rule_id=rule.rule_id, sensor_id=o.sensor_id)
                confirmed_events.append(_event(EventType.CONDITION_CONFIRMED, rule, row, refs))
            elif action is ev.Action.MATCH:
                match_groups[row].append(_ref(obs_id, o))

    match_events = [
        _event(EventType.CONDITION_MATCH, rules_by_condition[row], row, refs)
        for row, refs in match_groups.items()
    ]
    return confirmed_events + match_events


def _to_state(row: RuleCondition) -> ev.ConditionState:
    return ev.ConditionState(
        frequency_mhz=row.frequency_mhz,
        first_ts=row.first_ts,
        last_ts=row.last_ts,
        confirmed=row.confirmed,
        pending_observation_ids=tuple(row.pending_observation_ids or ()),
    )


def _apply_state(row: RuleCondition, s: ev.ConditionState) -> None:
    row.frequency_mhz = s.frequency_mhz
    row.first_ts = s.first_ts
    row.last_ts = s.last_ts
    row.confirmed = s.confirmed
    row.pending_observation_ids = list(s.pending_observation_ids)


async def _refs(
    session: AsyncSession, ids: list[int], known: dict[int, ObservationIn]
) -> list[ObservationRef]:
    """Observation copies for an event: from this request if present, else from the database."""
    refs = [_ref(i, known[i]) for i in ids if i in known]
    missing = [i for i in ids if i not in known]
    if missing:
        stored = (
            await session.execute(select(Observation).where(Observation.id.in_(missing)))
        ).scalars()
        refs += [
            ObservationRef(
                observation_id=r.id,
                sensor_id=r.sensor_id,
                timestamp=r.ts,
                frequency_mhz=r.frequency_mhz,
                bandwidth_khz=r.bandwidth_khz,
                power_dbm=r.power_dbm,
                lat=r.lat,
                lon=r.lon,
            )
            for r in stored
        ]
    return sorted(refs, key=lambda r: r.timestamp)


def _event(
    kind: EventType, rule: Rule, row: RuleCondition, refs: list[ObservationRef]
) -> ConditionEvent:
    return ConditionEvent(
        event_type=kind,
        produced_at=datetime.now(UTC),
        rule=_snapshot(rule),
        sensor_id=row.sensor_id,
        frequency_mhz=row.frequency_mhz,
        observations=refs,
    )
