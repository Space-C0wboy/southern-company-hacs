"""Nicor Gas statistics carry the metadata Home Assistant 2026.12 requires."""

from datetime import datetime
from unittest.mock import patch

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
)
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
