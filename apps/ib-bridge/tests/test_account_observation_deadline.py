from datetime import UTC, datetime, timedelta

import pytest

from app.core.errors import PreSendAccountObservationRejected
from app.services.risk.account_observation_deadline import require_recent_account_observation


@pytest.mark.parametrize("limit", [float("nan"), float("inf"), -1, 0, 301, True, None])
def test_invalid_age_limit_never_passes(limit):
    with pytest.raises(PreSendAccountObservationRejected, match="limit"):
        require_recent_account_observation(datetime.now(UTC), limit)


def test_stale_and_future_observations_are_rejected():
    for offset in (-31, 1):
        with pytest.raises(PreSendAccountObservationRejected):
            require_recent_account_observation(datetime.now(UTC) + timedelta(seconds=offset), 30)
    require_recent_account_observation(datetime.now(UTC) - timedelta(seconds=1), 30)
