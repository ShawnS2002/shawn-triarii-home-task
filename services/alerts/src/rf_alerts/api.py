"""HTTP endpoints of the alert service."""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from rf_common.events import Severity
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from rf_alerts import lifecycle
from rf_alerts.models import Alert, AlertObservation
from rf_alerts.schemas import AlertDetail, AlertOut, ContributingObservation, State

router = APIRouter(prefix="/api/v1", tags=["alerts"])

MAX_DETAIL_OBSERVATIONS = 500


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.db.sessions() as session:
        yield session


Session = Annotated[AsyncSession, Depends(get_session)]


def _out(a: Alert) -> AlertOut:
    return AlertOut.model_validate(a, from_attributes=True)


@router.get("/alerts", response_model=list[AlertOut])
async def list_alerts(
    session: Session,
    state: State | None = None,
    severity: Severity | None = None,
    sensor_id: str | None = None,
    freq_min_mhz: Annotated[float | None, Query(ge=1, le=6000)] = None,
    freq_max_mhz: Annotated[float | None, Query(ge=1, le=6000)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[AlertOut]:
    """List alerts, filtered by state, severity, sensor and frequency range. Newest first."""
    if freq_min_mhz is not None and freq_max_mhz is not None and freq_min_mhz > freq_max_mhz:
        raise HTTPException(422, "freq_min_mhz must be <= freq_max_mhz")
    q = select(Alert)
    if state is not None:
        q = q.where(Alert.state == state)
    if severity is not None:
        q = q.where(Alert.severity == severity.value)
    if sensor_id is not None:
        q = q.where(Alert.sensor_ids.any(sensor_id))
    if freq_min_mhz is not None:
        q = q.where(Alert.frequency_mhz >= freq_min_mhz)
    if freq_max_mhz is not None:
        q = q.where(Alert.frequency_mhz <= freq_max_mhz)
    q = q.order_by(Alert.last_seen.desc()).limit(limit).offset(offset)
    return [_out(a) for a in (await session.execute(q)).scalars()]


async def _get_or_404(session: AsyncSession, alert_id: str, *, lock: bool = False) -> Alert:
    q = select(Alert).where(Alert.alert_id == alert_id)
    if lock:
        q = q.with_for_update()  # don't race the consumer/sweeper during a transition
    alert = (await session.execute(q)).scalars().first()
    if alert is None:
        raise HTTPException(404, f"alert '{alert_id}' not found")
    return alert


@router.get("/alerts/{alert_id}", response_model=AlertDetail)
async def get_alert(session: Session, alert_id: str) -> AlertDetail:
    """Alert details, including its contributing observations (newest first, capped)."""
    alert = await _get_or_404(session, alert_id)
    total = await session.scalar(
        select(func.count())
        .select_from(AlertObservation)
        .where(AlertObservation.alert_id == alert_id)
    )
    rows = (
        await session.execute(
            select(AlertObservation)
            .where(AlertObservation.alert_id == alert_id)
            .order_by(AlertObservation.ts.desc())
            .limit(MAX_DETAIL_OBSERVATIONS)
        )
    ).scalars()
    observations = [
        ContributingObservation(
            observation_id=r.observation_id,
            sensor_id=r.sensor_id,
            timestamp=r.ts,
            frequency_mhz=r.frequency_mhz,
            bandwidth_khz=r.bandwidth_khz,
            power_dbm=r.power_dbm,
            lat=r.lat,
            lon=r.lon,
        )
        for r in rows
    ]
    return AlertDetail(
        **_out(alert).model_dump(), observations=observations, observations_total=total or 0
    )


@router.post("/alerts/{alert_id}/ack", response_model=AlertOut)
async def ack_alert(session: Session, alert_id: str) -> AlertOut:
    """OPEN -> ACKNOWLEDGED. Idempotent if already acknowledged; 409 if resolved.
    An acknowledged alert keeps receiving updates."""
    alert = await _get_or_404(session, alert_id, lock=True)
    try:
        await lifecycle.acknowledge(session, alert)
    except lifecycle.TransitionError as e:
        raise HTTPException(409, str(e)) from e
    await session.commit()
    return _out(alert)


@router.post("/alerts/{alert_id}/resolve", response_model=AlertOut)
async def resolve_alert(session: Session, alert_id: str) -> AlertOut:
    """OPEN/ACKNOWLEDGED -> RESOLVED (manual). Idempotent if already resolved.
    A new match after resolution opens a new alert."""
    alert = await _get_or_404(session, alert_id, lock=True)
    await lifecycle.resolve(session, alert)
    await session.commit()
    return _out(alert)
