"""Historical statistics injection for Nicor Gas."""

from __future__ import annotations

from datetime import date, timedelta
from functools import partial
import logging
from typing import Any

from southern_company_api.nicor_account import (
    NicorBillingPeriod,
    NicorDailyUsage,
    NicorUsageHistory,
)

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.const import CURRENCY_DOLLAR, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STAT_DAILY_GAS = f"{DOMAIN}:nicor_gas_daily_gas"
STAT_DAILY_COST = f"{DOMAIN}:nicor_gas_daily_cost"
STAT_BILLING_GAS = f"{DOMAIN}:nicor_gas_billing_period_gas"
STAT_BILLING_COST = f"{DOMAIN}:nicor_gas_billing_period_cost"


def sum_metadata(
    statistic_id: str, name: str, unit: str, unit_class: str | None
) -> StatisticMetaData:
    """Metadata of a running total, with the keys this Home Assistant version knows."""
    metadata: dict[str, Any] = {
        "has_sum": True,
        "name": name,
        "source": DOMAIN,
        "statistic_id": statistic_id,
        "unit_of_measurement": unit,
    }
    # Home Assistant 2026.12 requires mean_type and unit_class; 2024.11 has neither.
    fields = StatisticMetaData.__annotations__
    if "mean_type" in fields:
        from homeassistant.components.recorder.models import StatisticMeanType

        metadata["mean_type"] = StatisticMeanType.NONE
    else:
        metadata["has_mean"] = False
    if "unit_class" in fields:
        metadata["unit_class"] = unit_class
    return StatisticMetaData(**metadata)


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = str(value).replace("$", "").replace(",", "").strip()
    try:
        return float(cleaned)
    except (ValueError, TypeError):
        return default


def _billing_period_start(period: NicorBillingPeriod) -> date:
    return (period.date - timedelta(days=period.days_used - 1)).date()


def _cost_for_billing_period(
    period: NicorBillingPeriod,
    daily_usage: list[NicorDailyUsage],
) -> float:
    """Sum daily costs whose date falls within the billing period's date range."""
    period_end = period.date.date()
    period_start = _billing_period_start(period)
    return sum(
        _safe_float(day.cost)
        for day in daily_usage
        if period_start <= day.date.date() <= period_end
    )


async def async_import_nicor_statistics(
    hass: HomeAssistant,
    data: NicorUsageHistory,
) -> None:
    """Backfill up to 13 months of Nicor Gas statistics into the HA recorder."""
    try:
        get_instance(hass)
    except Exception:
        _LOGGER.warning("Recorder unavailable; skipping Nicor Gas statistics import")
        return

    daily = sorted(data.daily_usage, key=lambda d: d.date)
    billing = sorted(data.billing_periods, key=lambda p: p.date)

    await _import_daily_statistics(hass, daily)
    await _import_billing_period_statistics(hass, billing, data.daily_usage)

    _LOGGER.info(
        "Imported Nicor Gas statistics: %d daily records, %d billing periods",
        len(daily),
        len(billing),
    )


async def _async_add_running_total(
    hass: HomeAssistant,
    metadata: StatisticMetaData,
    days: dict[date, float],
    partial_days: set[date] | None = None,
) -> None:
    """Merge the fetched days into the stored series and add it up again.

    The portal only lists recent days, so a sum over the fetched days alone would
    restart at zero while older rows keep their totals. A stored value wins over
    a fetched one for `partial_days`, which were worked out from incomplete data.
    """
    statistic_id = metadata["statistic_id"]
    instance = get_instance(hass)
    stored = await instance.async_add_executor_job(
        partial(
            statistics_during_period,
            hass,
            dt_util.utc_from_timestamp(0),
            None,
            {statistic_id},
            "hour",
            None,
            {"state"},
        )
    )
    states: dict[date, float] = {}
    misaligned = False
    for row in stored.get(statistic_id, []):
        # Earlier versions stamped UTC midnight: the nearest local midnight is the day.
        nearest = dt_util.utc_from_timestamp(row["start"] + 12 * 3600)
        day = dt_util.as_local(nearest).date()
        states[day] = row["state"] or 0.0
        if row["start"] != dt_util.start_of_local_day(day).timestamp():
            misaligned = True
    partial_days = partial_days or set()
    states.update(
        (day, value)
        for day, value in days.items()
        if day not in partial_days or day not in states
    )

    total = 0.0
    rows: list[StatisticData] = []
    for day, state in sorted(states.items()):
        total += state
        start = dt_util.start_of_local_day(day)
        rows.append(StatisticData(start=start, state=state, sum=total))

    if misaligned:
        # Every stored day is in `rows`, so the old rows can go.
        instance.async_clear_statistics([statistic_id])
    async_add_external_statistics(hass, metadata, rows)


async def _import_daily_statistics(
    hass: HomeAssistant,
    daily: list[NicorDailyUsage],
) -> None:
    if not daily:
        return

    await _async_add_running_total(
        hass,
        sum_metadata(
            STAT_DAILY_GAS,
            "Nicor Gas daily gas",
            UnitOfVolume.CENTUM_CUBIC_FEET,
            "volume",
        ),
        {day.date.date(): day.therms / 1.02 for day in daily},
    )
    await _async_add_running_total(
        hass,
        sum_metadata(STAT_DAILY_COST, "Nicor Gas daily cost", CURRENCY_DOLLAR, None),
        {day.date.date(): _safe_float(day.cost) for day in daily},
    )


async def _import_billing_period_statistics(
    hass: HomeAssistant,
    billing: list[NicorBillingPeriod],
    daily_usage: list[NicorDailyUsage],
) -> None:
    if not billing:
        return

    await _async_add_running_total(
        hass,
        sum_metadata(
            STAT_BILLING_GAS,
            "Nicor Gas billing period gas",
            UnitOfVolume.CENTUM_CUBIC_FEET,
            "volume",
        ),
        {period.date.date(): _safe_float(period.ccfs) for period in billing},
    )
    # A period that began before the oldest listed day can only be partly added up.
    oldest = min((day.date.date() for day in daily_usage), default=date.max)
    await _async_add_running_total(
        hass,
        sum_metadata(
            STAT_BILLING_COST, "Nicor Gas billing period cost", CURRENCY_DOLLAR, None
        ),
        {
            period.date.date(): _cost_for_billing_period(period, daily_usage)
            for period in billing
        },
        {p.date.date() for p in billing if _billing_period_start(p) < oldest},
    )
