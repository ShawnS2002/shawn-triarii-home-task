"""Alert lifecycle: apply a condition event, transitions (ack/resolve), auto-resolve sweep.

    OPEN ──ack──► ACKNOWLEDGED ──resolve / auto──► RESOLVED
      └────────────── resolve / auto ─────────────────┘

- Dedup: while an alert for the same signal (rule + sensor + freq tolerance, D14) is OPEN or
  ACKNOWLEDGED, events update it instead of creating a new one. ACK does not stop updates.
- Idempotent: each observation is stored once per alert (PK alert_id+observation_id); only
  newly inserted observations change the aggregates, so a redelivered event changes nothing.
- Event time (D12): first_seen/last_seen/peak are min/max over observation timestamps, so the
  order events arrive in doesn't matter.
"""

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime

import structlog
from rf_common.events import ConditionEvent
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from rf_alerts import metrics
from rf_alerts.models import Alert, AlertObservation, AlertState

log = structlog.get_logger(__name__)


def new_alert_id() -> str:
    return f"alrt-{secrets.token_hex(6)}"  # e.g. alrt-7f3c9a01b2de


@dataclass
class ApplyResult:
    outcome: str  # "applied" | "duplicate" | "stale"
    alert_id: str | None = None
    opened: bool = False
    new_observations: int = 0


async def _find_signal_alert(
    session: AsyncSession, event: ConditionEvent, tolerance: float, states: tuple[str, ...]
) -> Alert | None:
    distance = func.abs(Alert.frequency_mhz - event.frequency_mhz)
    q = (
        select(Alert)
        .where(
            Alert.rule_id == event.rule.rule_id,
            Alert.sensor_id == event.sensor_id,
            Alert.state.in_(states),
            distance <= tolerance,
        )
        .order_by(distance, Alert.last_seen.desc())
        .limit(1)
    )
    if states == AlertState.ACTIVE:
        # Row lock: the auto-resolve sweeper can't resolve this alert while we update it.
        q = q.with_for_update()
    return (await session.execute(q)).scalars().first()


async def apply_event(
    session: AsyncSession, event: ConditionEvent, tolerance: float
) -> ApplyResult:
    """Apply one broker event in the caller's transaction (caller commits, then acks)."""
    newest_ts = max(o.timestamp for o in event.observations)

    alert = await _find_signal_alert(session, event, tolerance, AlertState.ACTIVE)
    opened = False
    if alert is None:
        # Guard against stale events (e.g. a redelivery that arrives after the alert resolved):
        # evidence no newer than the last resolved alert for this signal must not open a new one.
        last_resolved = await _find_signal_alert(session, event, tolerance, (AlertState.RESOLVED,))
        if last_resolved is not None and newest_ts <= last_resolved.last_seen:
            return ApplyResult("stale", last_resolved.alert_id)

        first = event.observations[0]
        alert = Alert(
            alert_id=new_alert_id(),
            rule_id=event.rule.rule_id,
            rule_name=event.rule.name,
            state=AlertState.OPEN,
            severity=event.rule.severity.value,
            sensor_id=event.sensor_id,
            frequency_mhz=event.frequency_mhz,
            sensor_ids=[event.sensor_id],
            first_seen=first.timestamp,
            last_seen=first.timestamp,
            occurrences=0,
            peak_power_dbm=first.power_dbm,
            resolve_after_s=event.rule.resolve_after_s,
        )
        session.add(alert)
        await session.flush()  # the alert row must exist before observations reference it
        opened = True

    # Insert observation copies; ON CONFLICT DO NOTHING + RETURNING gives only the NEW ones.
    rows = [
        {
            "alert_id": alert.alert_id,
            "observation_id": o.observation_id,
            "sensor_id": o.sensor_id,
            "ts": o.timestamp,
            "frequency_mhz": o.frequency_mhz,
            "bandwidth_khz": o.bandwidth_khz,
            "power_dbm": o.power_dbm,
            "lat": o.lat,
            "lon": o.lon,
        }
        for o in event.observations
    ]
    inserted = set(
        (
            await session.execute(
                insert(AlertObservation)
                .values(rows)
                .on_conflict_do_nothing()
                .returning(AlertObservation.observation_id)
            )
        ).scalars()
    )
    if not inserted:
        return ApplyResult("duplicate", alert.alert_id)

    new = [o for o in event.observations if o.observation_id in inserted]
    alert.occurrences += len(new)
    alert.first_seen = min(alert.first_seen, *(o.timestamp for o in new))
    alert.last_seen = max(alert.last_seen, *(o.timestamp for o in new))
    alert.peak_power_dbm = max(alert.peak_power_dbm, *(o.power_dbm for o in new))
    alert.sensor_ids = sorted(set(alert.sensor_ids) | {o.sensor_id for o in new})

    if opened:
        metrics.ALERTS_OPENED.labels(rule_id=alert.rule_id, severity=alert.severity).inc()
        log.info(
            "alert_opened",
            alert_id=alert.alert_id,
            rule_id=alert.rule_id,
            sensor_id=alert.sensor_id,
            frequency_mhz=alert.frequency_mhz,
        )
    return ApplyResult("applied", alert.alert_id, opened, len(new))


# --- Manual transitions -------------------------------------------------------------------


class TransitionError(Exception):
    """The requested transition is not allowed from the alert's current state."""


async def acknowledge(session: AsyncSession, alert: Alert) -> Alert:
    if alert.state == AlertState.RESOLVED:
        raise TransitionError("cannot acknowledge a RESOLVED alert")
    if alert.state == AlertState.OPEN:  # already ACKNOWLEDGED: idempotent no-op
        alert.state = AlertState.ACKNOWLEDGED
        alert.acknowledged_at = datetime.now(UTC)
        log.info("alert_acknowledged", alert_id=alert.alert_id)
    return alert


async def resolve(session: AsyncSession, alert: Alert) -> Alert:
    if alert.state != AlertState.RESOLVED:  # already RESOLVED: idempotent no-op
        alert.state = AlertState.RESOLVED
        alert.resolved_at = datetime.now(UTC)
        alert.resolution = "manual"
        metrics.ALERTS_RESOLVED.labels(reason="manual").inc()
        log.info("alert_resolved", alert_id=alert.alert_id, reason="manual")
    return alert


# --- Auto-resolve -------------------------------------------------------------------------


async def auto_resolve(session: AsyncSession, allowed_lateness_s: float) -> list[str]:
    """Resolve active alerts silent for longer than resolve_after_s (+ allowed lateness).

    Silence produces no events, so the *wall clock* is the timer here (D12):
        now() - last_seen(event time) > resolve_after_s + allowed_lateness_s
    One UPDATE statement: atomic, and it waits for rows locked by the consumer, then
    re-checks the condition against the updated last_seen (Postgres READ COMMITTED).
    """
    result = await session.execute(
        update(Alert)
        .where(
            Alert.state.in_(AlertState.ACTIVE),
            Alert.last_seen
            < func.now()
            - func.make_interval(0, 0, 0, 0, 0, 0, Alert.resolve_after_s + allowed_lateness_s),
        )
        .values(state=AlertState.RESOLVED, resolved_at=func.now(), resolution="auto")
        .returning(Alert.alert_id)
    )
    resolved = list(result.scalars())
    await session.commit()
    for alert_id in resolved:
        metrics.ALERTS_RESOLVED.labels(reason="auto").inc()
        log.info("alert_resolved", alert_id=alert_id, reason="auto")
    return resolved


async def refresh_active_gauge(session: AsyncSession) -> None:
    counts = dict(
        (
            await session.execute(
                select(Alert.state, func.count())
                .where(Alert.state.in_(AlertState.ACTIVE))
                .group_by(Alert.state)
            )
        ).all()
    )
    for state in AlertState.ACTIVE:
        metrics.ALERTS_ACTIVE.labels(state=state).set(counts.get(state, 0))
