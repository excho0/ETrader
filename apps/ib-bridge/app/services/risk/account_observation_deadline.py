"""Bound the local receipt age, without asserting broker-value freshness."""
from datetime import UTC, datetime
import math

from app.core.errors import PreSendAccountObservationRejected


def require_recent_account_observation(observed_at: datetime | None, max_age_seconds: float) -> None:
    if type(max_age_seconds) not in (int, float) or not 0 < max_age_seconds <= 300:
        raise PreSendAccountObservationRejected('Account observation age limit is invalid')
    if not isinstance(observed_at, datetime) or observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise PreSendAccountObservationRejected('A dated account observation is required before broker submission')
    age = (datetime.now(UTC) - observed_at.astimezone(UTC)).total_seconds()
    if not math.isfinite(age) or age < 0 or age > max_age_seconds:
        raise PreSendAccountObservationRejected('Account observation is stale or in the future before broker submission')
