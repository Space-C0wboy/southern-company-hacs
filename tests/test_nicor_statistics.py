"""Nicor Gas statistics carry the metadata Home Assistant 2026.12 requires."""

from datetime import UTC, datetime
from unittest.mock import patch

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)
from southern_company_api.nicor_account import (
    NicorBillingPeriod,
    NicorDailyUsage,
    NicorUsageHistory,
)

from custom_components.southern_company import statistics


async def test_nicor_import_has_the_required_metadata(hass):
    days = [
        NicorDailyUsage(datetime(2026, 11, d), 1.02, 2.5, None, "", False, "", None, "")
        for d in (1, 2)
    ]
    period = NicorBillingPeriod(datetime(2026, 11, 2), 100.0, "", 2.0, 2.04, 2)
    sent = {}

    def add(hass, metadata, rows):
        # Copy first: versions before 2026.12 fill missing keys into the same dict.
        sent[metadata["statistic_id"]] = dict(metadata)
        async_add_external_statistics(hass, metadata, rows)

    with patch.object(statistics, "async_add_external_statistics", add):
        await statistics.async_import_nicor_statistics(
            hass, NicorUsageHistory([period], days, None, None)
        )
    assert {i: (m["mean_type"], m["unit_class"]) for i, m in sent.items()} == {
        statistics.STAT_DAILY_GAS: (StatisticMeanType.NONE, "volume"),
        statistics.STAT_DAILY_COST: (StatisticMeanType.NONE, None),
        statistics.STAT_BILLING_GAS: (StatisticMeanType.NONE, "volume"),
        statistics.STAT_BILLING_COST: (StatisticMeanType.NONE, None),
    }

    await async_wait_recording_done(hass)
    for statistic_id, total in {
        statistics.STAT_DAILY_GAS: 2.0,
        statistics.STAT_DAILY_COST: 5.0,
        statistics.STAT_BILLING_GAS: 2.0,
        statistics.STAT_BILLING_COST: 5.0,
    }.items():
        rows = await get_instance(hass).async_add_executor_job(
            get_last_statistics, hass, 1, statistic_id, False, {"sum"}
        )
        assert rows[statistic_id][0]["sum"] == total


async def test_nicor_sums_continue_when_old_days_leave_the_portal(hass):
    await hass.config.async_set_time_zone("America/Chicago")
    # A row as earlier versions stored it, at UTC midnight.
    async_add_external_statistics(
        hass,
        statistics.sum_metadata(statistics.STAT_DAILY_COST, "cost", "$", None),
        [{"start": datetime(2026, 11, 1, tzinfo=UTC), "state": 2.5, "sum": 2.5}],
    )
    await async_wait_recording_done(hass)

    for listed in ((1, 2), (2, 3), (3, 4)):
        days = [
            NicorDailyUsage(
                datetime(2026, 11, d), 1.02, 2.5, None, "", False, "", None, ""
            )
            for d in listed
        ]
        await statistics.async_import_nicor_statistics(
            hass, NicorUsageHistory([], days, None, None)
        )
        await async_wait_recording_done(hass)

    stored = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2026, 10, 1, tzinfo=UTC),
        None,
        {statistics.STAT_DAILY_COST},
        "hour",
        None,
        {"sum"},
    )
    assert [(r["start"], r["sum"]) for r in stored[statistics.STAT_DAILY_COST]] == [
        (dt_util.start_of_local_day(datetime(2026, 11, d)).timestamp(), 2.5 * d)
        for d in (1, 2, 3, 4)
    ]


async def test_nicor_billing_cost_is_kept_when_daily_rows_leave_the_portal(hass):
    days = [
        NicorDailyUsage(datetime(2026, 11, d), 1.02, 1.0, None, "", False, "", None, "")
        for d in range(1, 31)
    ]
    periods = [
        NicorBillingPeriod(datetime(2026, 11, end), 100.0, "", 1.0, 1.02, 10)
        for end in (10, 20, 30)
    ]

    for listed in (days, days[15:], []):
        await statistics.async_import_nicor_statistics(
            hass, NicorUsageHistory(periods, listed, None, None)
        )
        await async_wait_recording_done(hass)
        stored = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            datetime(2026, 10, 1, tzinfo=UTC),
            None,
            {statistics.STAT_BILLING_COST},
            "hour",
            None,
            {"sum"},
        )
        assert [r["sum"] for r in stored[statistics.STAT_BILLING_COST]] == [10, 20, 30]
