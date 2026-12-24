"""Daily rows are stamped at local midnight, and misaligned rows are moved there (issue #146)."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)
from southern_company_api.exceptions import CantReachSouthernCompany, UsageDataFailure

from custom_components.southern_company.coordinator import (
    SouthernCompanyCoordinator,
    rows_at_local_midnight,
)

USAGE_ID = "southern_company:energy_usage_123"
COST_ID = "southern_company:energy_cost_123"


async def _value(value):
    return value


def _naive(time):
    """A time as the naive local one the coordinator asks with."""
    return time.astimezone().replace(tzinfo=None)


class FakeAccount:
    number = "123"
    name = "House"
    service_point_number = "1"

    def __init__(self, days):
        self.days = days

    async def get_hourly_data(self, start, end, jwt):
        raise UsageDataFailure("daily-only account")

    async def get_daily_data(self, start, end, jwt):
        return self.days


class FakeApi:
    def __init__(self, account):
        self.account = account

    @property
    def jwt(self):
        return _value("jwt")

    @property
    def accounts(self):
        return _value([self.account])


class HourlyAccount(FakeAccount):
    """Returns only the hours asked for, as the portal does."""

    async def get_hourly_data(self, start, end, jwt):
        return [h for h in self.days if start <= _naive(h.time) < end]

    async def get_daily_data(self, start, end, jwt):
        raise AssertionError("an hourly account must stay hourly")


class WindowedAccount(FakeAccount):
    """Returns only the days asked for, as the portal does."""

    async def get_daily_data(self, start, end, jwt):
        return [d for d in self.days if start <= d.date <= end]


def _days(n=10, ago=0):
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    today -= timedelta(days=ago)
    # Naive labels, as southern_company_api returns them.
    return [
        SimpleNamespace(date=today - timedelta(days=n - i), usage=10.0 + i, cost=1.0)
        for i in range(n)
    ]


async def _run(hass, coordinator):
    await coordinator._insert_statistics()
    await async_wait_recording_done(hass)


async def _rows(hass, statistic_id):
    start = dt_util.utcnow() - timedelta(days=1000)
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        None,
        {statistic_id},
        "hour",
        None,
        {"sum", "state"},
    )
    return stats.get(statistic_id, [])


def _local_hours(rows):
    return {dt_util.as_local(dt_util.utc_from_timestamp(r["start"])).hour for r in rows}


async def test_first_import_is_at_local_midnight(hass):
    await hass.config.async_set_time_zone("America/Chicago")
    days = _days()
    await _run(hass, SouthernCompanyCoordinator(hass, FakeApi(FakeAccount(days))))

    rows = await _rows(hass, USAGE_ID)
    assert len(rows) == len(days)
    assert _local_hours(rows) == {0}


async def test_utc_midnight_history_is_moved_without_double_counting(hass):
    days = _days()
    coordinator = SouthernCompanyCoordinator(hass, FakeApi(FakeAccount(days)))

    # Rows written while the zone is UTC sit at 00:00 UTC, like earlier versions wrote them.
    await hass.config.async_set_time_zone("UTC")
    await _run(hass, coordinator)
    await hass.config.async_set_time_zone("America/Chicago")
    # 00:00 UTC is 19:00 under CDT and 18:00 under CST; derive it per day so DST can't break this.
    utc_midnights = {
        dt_util.as_local(
            datetime(d.date.year, d.date.month, d.date.day, tzinfo=UTC)
        ).hour
        for d in days
    }
    assert _local_hours(await _rows(hass, USAGE_ID)) == utc_midnights

    await _run(hass, coordinator)

    rows = await _rows(hass, USAGE_ID)
    assert len(rows) == len(days)
    assert _local_hours(rows) == {0}
    assert rows[-1]["sum"] == sum(d.usage for d in days)
    assert len(await _rows(hass, COST_ID)) == len(days)

    # A later update leaves an aligned series alone.
    await _run(hass, coordinator)
    assert await _rows(hass, USAGE_ID) == rows


async def test_time_zone_change_keeps_rows_the_portal_no_longer_returns(hass):
    old, recent = _days(ago=800), _days()
    account = FakeAccount(old + recent)
    coordinator = SouthernCompanyCoordinator(hass, FakeApi(account))
    await hass.config.async_set_time_zone("America/New_York")
    await _run(hass, coordinator)
    before = {i: await _rows(hass, i) for i in (USAGE_ID, COST_ID)}

    await hass.config.async_set_time_zone("America/Chicago")
    account.days = recent
    for _ in range(2):  # the move, then an ordinary update
        await _run(hass, coordinator)
        for statistic_id, rows in before.items():
            after = await _rows(hass, statistic_id)
            assert _local_hours(after) == {0}
            assert [(r["state"], r["sum"]) for r in after] == [
                (r["state"], r["sum"]) for r in rows
            ]


async def test_hourly_history_survives_a_long_gap_and_a_missing_cost_series(hass):
    await hass.config.async_set_time_zone("America/Chicago")
    first = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    first -= timedelta(days=60)

    def hours(start):
        return [
            SimpleNamespace(time=start + timedelta(hours=h), usage=1.0, cost=1.0)
            for h in range(30)
        ]

    account = HourlyAccount(hours(first))
    coordinator = SouthernCompanyCoordinator(hass, FakeApi(account))
    await _run(hass, coordinator)
    stored = await _rows(hass, USAGE_ID)
    assert len(stored) == 30

    get_instance(hass).async_clear_statistics([COST_ID])
    account.days = hours(first + timedelta(days=58))
    await _run(hass, coordinator)

    rows = await _rows(hass, USAGE_ID)
    assert rows[:30] == stored
    assert len(rows) == 60


async def test_moving_daily_rows_keeps_an_older_hourly_stretch(hass):
    await hass.config.async_set_time_zone("America/Chicago")
    midnight = datetime(2026, 6, 10, tzinfo=UTC).timestamp()
    starts = [midnight - 3600 * h for h in (50, 49, 48)] + [midnight, midnight + 86400]
    rows = [{"start": s, "state": 1.0, "sum": float(i)} for i, s in enumerate(starts)]

    moved = rows_at_local_midnight(rows)

    # 00:00 UTC is 19:00 the evening before in Chicago; both daily rows move to 05:00 UTC.
    five_hours = 5 * 3600
    assert [r["start"].timestamp() for r in moved] == [
        *starts[:3],
        starts[3] + five_hours,
        starts[4] + five_hours,
    ]
    assert [r["sum"] for r in moved] == [r["sum"] for r in rows]


@pytest.mark.parametrize("ago", [60, 800])
async def test_sums_continue_after_a_long_gap(hass, ago):
    await hass.config.async_set_time_zone("America/Chicago")
    account = FakeAccount(_days(ago=ago))
    await _run(hass, SouthernCompanyCoordinator(hass, FakeApi(account)))
    stored = {i: await _rows(hass, i) for i in (USAGE_ID, COST_ID)}

    account = WindowedAccount(_days(n=ago + 10))
    coordinator = SouthernCompanyCoordinator(hass, FakeApi(account))
    for _ in range(2):  # the catch-up, then an ordinary update
        await _run(hass, coordinator)
        for statistic_id, before in stored.items():
            rows = await _rows(hass, statistic_id)
            assert rows[:10] == before
            # Every day the portal still has (under 700 back) is filled in.
            assert len(rows) - 10 == min(ago, 699)
            total = before[-1]["sum"]
            for row in rows[10:]:
                total += row["state"]
                assert row["sum"] == pytest.approx(total)


@pytest.mark.parametrize("missing, kept", [(COST_ID, USAGE_ID), (USAGE_ID, COST_ID)])
async def test_a_missing_series_does_not_restart_the_other(hass, missing, kept):
    await hass.config.async_set_time_zone("America/Chicago")
    old, recent = _days(ago=800), _days()
    account = WindowedAccount(old + recent)
    coordinator = SouthernCompanyCoordinator(hass, FakeApi(FakeAccount(old + recent)))
    await _run(hass, coordinator)
    before = await _rows(hass, kept)
    get_instance(hass).async_clear_statistics([missing])

    await _run(hass, SouthernCompanyCoordinator(hass, FakeApi(account)))

    assert await _rows(hass, kept) == before
    assert len(await _rows(hass, missing)) == len(recent)


@pytest.mark.parametrize("error", [TimeoutError(), CantReachSouthernCompany("html")])
async def test_a_failed_first_hourly_import_is_retried_as_hourly(hass, caplog, error):
    first = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    hours = [
        SimpleNamespace(time=first - timedelta(hours=h), usage=1.0, cost=1.0)
        for h in range(30, 0, -1)
    ]

    class FlakyAccount(HourlyAccount):
        async def get_hourly_data(self, start, end, jwt):
            if self.days is None:
                raise error
            return await super().get_hourly_data(start, end, jwt)

        async def get_daily_data(self, start, end, jwt):
            return _days()

    flaky, other = FlakyAccount(None), FakeAccount(_days())
    other.number = "456"
    coordinator = SouthernCompanyCoordinator(hass, FakeApi(flaky))
    with patch.object(FakeApi, "accounts", property(lambda _: _value([flaky, other]))):
        await _run(hass, coordinator)
        # Nothing is stored for it, and the account after it is still imported.
        assert await _rows(hass, USAGE_ID) == []
        assert len(await _rows(hass, "southern_company:energy_usage_456")) == 10
        assert repr(error) in caplog.text

        flaky.days = hours
        await _run(hass, coordinator)

    assert len(await _rows(hass, USAGE_ID)) == 30
