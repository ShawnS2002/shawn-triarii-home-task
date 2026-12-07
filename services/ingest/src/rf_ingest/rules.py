"""Rule persistence helpers and the startup YAML seeding (D19)."""

import asyncio
from pathlib import Path

import structlog
import yaml
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from rf_ingest.models import Rule
from rf_ingest.schemas import Band, RuleCreate, RuleFields, RuleOut

log = structlog.get_logger(__name__)


def to_row(rule: RuleFields) -> dict:
    """API shape (nested band) -> table columns (flat)."""
    data = rule.model_dump(exclude={"band"})
    data["band_min_mhz"] = rule.band.min_mhz
    data["band_max_mhz"] = rule.band.max_mhz
    data["severity"] = rule.severity.value
    return data


def to_out(row: Rule) -> RuleOut:
    return RuleOut(
        rule_id=row.rule_id,
        name=row.name,
        type=row.type,  # type: ignore[arg-type]
        band=Band(min_mhz=row.band_min_mhz, max_mhz=row.band_max_mhz),
        threshold_dbm=row.threshold_dbm,
        min_duration_s=row.min_duration_s,
        resolve_after_s=row.resolve_after_s,
        severity=row.severity,  # type: ignore[arg-type]
        enabled=row.enabled,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class _RulesFile(BaseModel):
    rules: list[RuleCreate]


def load_rules_file(path: Path) -> list[RuleCreate]:
    """Parse and validate the rules file. Invalid content fails startup loudly (fail fast)."""
    # safe_load, never load: plain yaml.load can construct arbitrary Python objects.
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {"rules": []}
    try:
        return _RulesFile.model_validate(raw).rules
    except ValidationError as e:
        raise SystemExit(f"invalid rules file {path}:\n{e}") from e


def _read_if_present(path: Path) -> list[RuleCreate]:
    if not path.exists():
        log.warning("rules_file_missing", path=str(path))
        return []
    return load_rules_file(path)


async def seed_rules(session: AsyncSession, path: Path) -> int:
    """Insert rules from the file whose rule_id does not exist yet. Never overwrite (D19).

    The database is the source of truth after first start, so API edits survive deploys.
    """
    # File I/O is blocking: run it in a worker thread so the event loop is never stalled.
    rules = await asyncio.to_thread(_read_if_present, path)
    if not rules:
        return 0
    stmt = (
        insert(Rule)
        .values([to_row(r) for r in rules])
        .on_conflict_do_nothing(index_elements=[Rule.rule_id])
        .returning(Rule.rule_id)
    )
    inserted = (await session.execute(stmt)).scalars().all()
    await session.commit()
    log.info("rules_seeded", file=str(path), in_file=len(rules), inserted=list(inserted))
    return len(inserted)


async def enabled_rules(session: AsyncSession) -> list[Rule]:
    return list((await session.execute(select(Rule).where(Rule.enabled))).scalars().all())
