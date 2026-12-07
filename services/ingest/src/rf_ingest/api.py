"""HTTP endpoints of the ingest service."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from rf_ingest import metrics, pipeline
from rf_ingest.config import Settings
from rf_ingest.models import Observation, Rule, Sensor
from rf_ingest.rules import to_out, to_row
from rf_ingest.schemas import (
    IngestResult,
    Location,
    ObservationBatch,
    ObservationIn,
    ObservationOut,
    RuleCreate,
    RuleFields,
    RuleOut,
    RuleUpdate,
    SensorOut,
)

router = APIRouter(prefix="/api/v1")


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.db.sessions() as session:
        yield session


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


Session = Annotated[AsyncSession, Depends(get_session)]
Config = Annotated[Settings, Depends(get_settings)]


# --- Observations -------------------------------------------------------------------------


@router.post(
    "/observations",
    status_code=status.HTTP_201_CREATED,
    response_model=IngestResult,
    tags=["observations"],
    responses={422: {"description": "Invalid observation(s); nothing was stored (all-or-nothing)"}},
)
async def post_observations(
    request: Request,
    session: Session,
    settings: Config,
    payload: Annotated[ObservationIn | ObservationBatch, Body()],
) -> IngestResult:
    """Ingest one observation or a batch (array). All-or-nothing: any invalid item rejects
    the whole request and nothing is stored (D8)."""
    items = payload if isinstance(payload, list) else [payload]

    # Clock-sanity check needs configuration, so it lives here rather than in the schema.
    limit = datetime.now(UTC) + timedelta(seconds=settings.max_future_skew_s)
    future = [
        {
            "loc": ["body", *([i] if isinstance(payload, list) else []), "timestamp"],
            "msg": f"timestamp is more than {settings.max_future_skew_s:g}s in the future",
            "type": "value_error.future_timestamp",
        }
        for i, o in enumerate(items)
        if o.timestamp > limit
    ]
    if future:
        raise RequestValidationError(future)

    ids = await pipeline.ingest(session, items, settings)
    request.app.state.relay.notify()  # publish the new outbox events now
    return IngestResult(accepted=len(ids), observation_ids=ids)


@router.get("/observations", response_model=list[ObservationOut], tags=["observations"])
async def query_observations(
    session: Session,
    sensor_id: str | None = None,
    freq_min_mhz: Annotated[float | None, Query(ge=1, le=6000)] = None,
    freq_max_mhz: Annotated[float | None, Query(ge=1, le=6000)] = None,
    start: datetime | None = Query(None, description="ISO-8601, inclusive (event time)"),
    end: datetime | None = Query(None, description="ISO-8601, exclusive (event time)"),
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[ObservationOut]:
    """Query by sensor, frequency range and time range. Newest first."""
    if freq_min_mhz is not None and freq_max_mhz is not None and freq_min_mhz > freq_max_mhz:
        raise HTTPException(422, "freq_min_mhz must be <= freq_max_mhz")
    if start is not None and end is not None and start >= end:
        raise HTTPException(422, "start must be before end")

    q = select(Observation)
    if sensor_id is not None:
        q = q.where(Observation.sensor_id == sensor_id)
    if freq_min_mhz is not None:
        q = q.where(Observation.frequency_mhz >= freq_min_mhz)
    if freq_max_mhz is not None:
        q = q.where(Observation.frequency_mhz <= freq_max_mhz)
    if start is not None:
        q = q.where(Observation.ts >= start)
    if end is not None:
        q = q.where(Observation.ts < end)
    q = q.order_by(Observation.ts.desc(), Observation.id.desc()).limit(limit).offset(offset)

    rows = (await session.execute(q)).scalars()
    return [
        ObservationOut(
            id=r.id,
            sensor_id=r.sensor_id,
            timestamp=r.ts,
            frequency_mhz=r.frequency_mhz,
            bandwidth_khz=r.bandwidth_khz,
            power_dbm=r.power_dbm,
            location=Location(lat=r.lat, lon=r.lon),
            received_at=r.received_at,
        )
        for r in rows
    ]


# --- Sensors ------------------------------------------------------------------------------


@router.get("/sensors", response_model=list[SensorOut], tags=["sensors"])
async def list_sensors(session: Session) -> list[SensorOut]:
    """Known sensors and their last-seen (event) time."""
    rows = (await session.execute(select(Sensor).order_by(Sensor.sensor_id))).scalars()
    return [
        SensorOut(
            sensor_id=r.sensor_id,
            first_seen=r.first_seen,
            last_seen=r.last_seen,
            last_location=Location(lat=r.last_lat, lon=r.last_lon),
        )
        for r in rows
    ]


# --- Rules --------------------------------------------------------------------------------


@router.get("/rules", response_model=list[RuleOut], tags=["rules"])
async def list_rules(session: Session) -> list[RuleOut]:
    rows = (await session.execute(select(Rule).order_by(Rule.rule_id))).scalars()
    return [to_out(r) for r in rows]


@router.post("/rules", response_model=RuleOut, status_code=201, tags=["rules"])
async def create_rule(session: Session, rule: RuleCreate) -> RuleOut:
    if await session.get(Rule, rule.rule_id) is not None:
        raise HTTPException(409, f"rule '{rule.rule_id}' already exists")
    row = Rule(**to_row(rule))
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return to_out(row)


@router.put("/rules/{rule_id}", response_model=RuleOut, tags=["rules"])
async def update_rule(session: Session, rule_id: str, changes: RuleUpdate) -> RuleOut:
    """Update a rule. Partial: send only the fields to change, e.g. {"enabled": false}."""
    row = await session.get(Rule, rule_id)
    if row is None:
        raise HTTPException(404, f"rule '{rule_id}' not found")
    current = to_out(row).model_dump(include=set(RuleFields.model_fields))
    merged = {**current, **changes.model_dump(exclude_unset=True)}
    # Re-validate the merged rule as a whole (cross-field checks such as band ordering).
    validated = RuleFields.model_validate(merged)
    for key, value in to_row(validated).items():
        setattr(row, key, value)
    await session.commit()
    await session.refresh(row)
    return to_out(row)


@router.delete("/rules/{rule_id}", status_code=204, tags=["rules"])
async def delete_rule(session: Session, rule_id: str) -> Response:
    """Delete a rule. Its pending conditions go with it (ON DELETE CASCADE); alerts already
    opened in the alert service are unaffected and auto-resolve as usual."""
    result = await session.execute(delete(Rule).where(Rule.rule_id == rule_id))
    if result.rowcount == 0:
        raise HTTPException(404, f"rule '{rule_id}' not found")
    await session.commit()
    return Response(status_code=204)


def clean_validation_errors(exc: RequestValidationError) -> list[dict]:
    """Make errors for the 'one observation OR an array' body readable.

    With a union body, Pydantic reports errors against *both* alternatives
    (e.g. loc ["body", "ObservationIn", "power_dbm"] and ["body", "list[...]", 3, "power_dbm"]).
    Keep only the alternative matching what the client actually sent, and drop the type name,
    so the client sees e.g. ["body", 3, "power_dbm"].
    """
    sent_list = isinstance(exc.body, list)
    cleaned = []
    for err in exc.errors():
        loc = list(err.get("loc", ()))
        if len(loc) >= 2 and loc[0] == "body" and isinstance(loc[1], str):
            branch = loc[1]
            if branch.startswith("list[") or branch == "ObservationIn":
                if branch.startswith("list[") != sent_list:
                    continue
                loc = ["body", *loc[2:]]
        cleaned.append({"loc": loc, "msg": err.get("msg"), "type": err.get("type")})
    metrics.REQUESTS_REJECTED.inc()
    return cleaned
