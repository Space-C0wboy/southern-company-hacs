"""An HTTP error during a long hourly import is retried, not stored as a gap or as daily data."""

from datetime import datetime, timedelta
from types import SimpleNamespace

from homeassistant.util import dt as dt_util
import pytest
from southern_company_api.account import Account
from southern_company_api.company import Company

from custom_components.southern_company.coordinator import (
    MAX_HTTP_ERROR_RETRIES,
    SouthernCompanyCoordinator,
)

from .test_daily_timestamps import (
    COST_ID,
    USAGE_ID,
    FakeApi,
    HourlyAccount,
    _rows,
    _run,
)


class FakeResponse:
    def __init__(self, status, labels):
        self.status = status
        self.labels = labels

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def json(self):
        points = [{"name": label, "y": 1.0} for label in self.labels]
        return {
            "data": {
                "data": {
                    "xAxis": {"labels": self.labels},
                    "series": {"cost": {"data": points}, "usage": {"data": points}},
                }
            }
        }


class FakePortal:
    """Two hourly rows a day, or one daily row; `failing` picks the hourly windows answered with a 500."""

    def __init__(self, failing):
        self.failing = failing

    def get(self, url, headers, params):
        start = datetime.strptime(params["startDate"], "%m/%d/%Y")
        end = datetime.strptime(params["endDate"], "%m/%d/%Y")
        hourly = "Hourly" in url
        status = 500 if hourly and self.failing(start, end) else 200
        # Two hours a day, so that the stored series reads as hourly.
        hours = (10, 11) if hourly else (0,)
        labels = [
            (start + timedelta(days=d, hours=h)).strftime("%Y-%m-%dT%H:%M:%S")
            for d in range((end - start).days)
            for h in hours
        ]
        return FakeResponse(status, labels)


@pytest.fixture
def portal():
    return FakePortal(lambda start, end: False)


@pytest.fixture
def coordinator(hass, portal):
    # The library's own Account, so a change in how it reports HTTP errors fails here.
    account = Account("House", True, "123", Company.APC, portal)
    account.service_point_number = "1"
    account.usage_ids = {"serviceAgreementId": "a", "servicePointId": "1"}

    async def keep_ids(jwt):
        account.usage_ids_jwt = jwt

    account.get_service_point_number = keep_ids
    return SouthernCompanyCoordinator(hass, FakeApi(account))


def _one_window(start, end):
    return start <= datetime.now() - timedelta(days=300) < end


@pytest.mark.parametrize("failing", [lambda start, end: True, _one_window])
async def test_first_import_waits_for_http_errors_to_clear(
    hass, portal, coordinator, failing
):
    portal.failing = failing
    await _run(hass, coordinator)
    assert await _rows(hass, USAGE_ID) == []

    portal.failing = lambda start, end: False
    await _run(hass, coordinator)
    rows = await _rows(hass, USAGE_ID)
    assert len(rows) == 1400
    assert rows[-1]["sum"] == 1400


@pytest.mark.parametrize(
    "failing, stored",
    [(lambda start, end: True, 700), (_one_window, 1400 - 2 * 34)],
)
async def test_http_errors_that_never_clear_do_not_block_the_import(
    hass, caplog, portal, coordinator, failing, stored
):
    portal.failing = failing
    for _ in range(MAX_HTTP_ERROR_RETRIES):
        await _run(hass, coordinator)
    assert await _rows(hass, USAGE_ID) == []

    await _run(hass, coordinator)
    assert len(await _rows(hass, USAGE_ID)) == stored
    assert "Failed to get hourly data: 500" in caplog.text


async def test_filling_a_long_gap_waits_for_http_errors_to_clear(
    hass, portal, coordinator
):
    old = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    old -= timedelta(days=400)
    hours = [
        SimpleNamespace(time=old + timedelta(hours=h), usage=1.0, cost=1.0)
        for h in range(3)
    ]
    await _run(hass, SouthernCompanyCoordinator(hass, FakeApi(HourlyAccount(hours))))

    portal.failing = _one_window
    await _run(hass, coordinator)
    assert len(await _rows(hass, USAGE_ID)) == 3

    portal.failing = lambda start, end: False
    await _run(hass, coordinator)
    for statistic_id in (USAGE_ID, COST_ID):
        assert len(await _rows(hass, statistic_id)) > 3 + 2 * 398
