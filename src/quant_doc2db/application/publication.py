"""Versioned disclosure boundary interpretation. This is not a published-fact PIT query."""

from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from quant_doc2db.contracts.intake import PublicationInput, PublicationTime


def interpret_publication(value: PublicationInput) -> PublicationTime:
    def unresolved(reason: str, *, conflict: bool = False) -> PublicationTime:
        return PublicationTime(
            schema_version="publication_time.v1",
            policy_version="publication_policy.v1",
            precision="conflicting" if conflict else "unknown",
            timezone=None,
            publication_date=None,
            public_available_at=None,
            reason_codes=(reason,),
        )

    def resolved(
        moment: datetime, precision: Literal["date", "datetime"], zone: str, day: date
    ) -> PublicationTime:
        return PublicationTime(
            schema_version="publication_time.v1",
            policy_version="publication_policy.v1",
            precision=precision,
            timezone=zone,
            publication_date=day,
            public_available_at=moment,
            reason_codes=(),
        )

    if value.precision == "conflicting":
        return unresolved("PUBLIC_TIME_CONFLICTING", conflict=True)
    if value.precision == "unknown":
        return unresolved("PUBLIC_TIME_UNKNOWN")
    if not value.raw or not value.timezone or not value.basis:
        return unresolved("PUBLIC_TIME_EVIDENCE_MISSING")
    try:
        zone = ZoneInfo(value.timezone)
        if value.precision == "date":
            if value.timezone != "Asia/Shanghai":
                return unresolved("DATE_POLICY_ZONE_UNSUPPORTED")
            day = date.fromisoformat(value.raw)
            if value.raw != day.isoformat():
                return unresolved("PUBLIC_DATE_FORMAT_UNSUPPORTED")
            boundary = datetime.combine(day + timedelta(days=1), time(), tzinfo=zone)
            return resolved(boundary, "date", value.timezone, day)
        if "T" not in value.raw and " " not in value.raw:
            return unresolved("PUBLIC_DATETIME_FORMAT_UNSUPPORTED")
        moment = datetime.fromisoformat(value.raw)
        if moment.tzinfo is not None:
            local = moment.astimezone(zone)
            if (
                local.replace(tzinfo=None) != moment.replace(tzinfo=None)
                or local.utcoffset() != moment.utcoffset()
            ):
                return unresolved("PUBLIC_TIME_ZONE_CONFLICT", conflict=True)
        else:
            options = [moment.replace(tzinfo=zone, fold=fold) for fold in (0, 1)]
            valid = [
                item
                for item in options
                if item.astimezone(UTC).astimezone(zone).replace(tzinfo=None) == moment
            ]
            if not valid:
                return unresolved("PUBLIC_TIME_NONEXISTENT", conflict=True)
            if len({item.utcoffset() for item in valid}) > 1:
                return unresolved("PUBLIC_TIME_AMBIGUOUS", conflict=True)
            moment = valid[0]
        return resolved(moment, "datetime", value.timezone, moment.date())
    except (ValueError, OverflowError, ZoneInfoNotFoundError):
        return unresolved("PUBLIC_TIME_FORMAT_OR_ZONE_INVALID")


def public_time_reached(value: PublicationTime, cutoff: datetime) -> bool:
    if cutoff.tzinfo is None or cutoff.utcoffset() is None:
        raise ValueError("cutoff must be timezone-aware")
    return value.public_available_at is not None and value.public_available_at <= cutoff
