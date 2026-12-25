"""Coordinator to handle southern Company connections."""

from __future__ import annotations

import asyncio
import datetime
from datetime import timedelta
from functools import partial
import logging
from typing import TYPE_CHECKING

import southern_company_api
from southern_company_api.exceptions import (
    InvalidLogin,
    NoJwtTokenFound,
    NoScTokenFound,
    SouthernCompanyException,
    UsageDataFailure,
)

if TYPE_CHECKING:
    from southern_company_api.account import Account, HourlyEnergyUsage
    from southern_company_api.nicor_parser import NicorGasAPI

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.const import CURRENCY_DOLLAR, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .statistics import sum_metadata

_LOGGER = logging.getLogger(__name__)

# Updates in a row that may stop at an HTTP error before the import goes on without that data.
MAX_HTTP_ERROR_RETRIES = 12


def series_is_hourly(rows: list[dict]) -> bool:
    """True when stored rows are spaced under a day apart.

    statistics_during_period(..., "hour") returns rows for a daily series too (one
    per day), so "any rows" can't tell the two apart; the spacing between rows can.
    """
    starts = sorted(
        r["start"].timestamp()
        if isinstance(r["start"], datetime.datetime)
        else float(r["start"])
        for r in rows
    )
    if len(starts) < 2:
        return False
    return min(b - a for a, b in zip(starts, starts[1:])) < 23 * 3600


def daily_start(date: datetime.datetime) -> datetime.datetime:
    """Local midnight of a usage day; SoCo's daily labels carry no timezone."""
    if date.tzinfo is None:
        date = date.replace(tzinfo=dt_util.get_default_time_zone())
    return date.replace(hour=0, minute=0, second=0, microsecond=0)


def starts_at_local_midnight(start: datetime.datetime | float) -> bool:
    """False for daily rows stamped at UTC midnight by earlier versions (issue #146)."""
    ts = start.timestamp() if isinstance(start, datetime.datetime) else float(start)
    local = dt_util.as_local(dt_util.utc_from_timestamp(ts))
    return local.hour == 0 and local.minute == 0


def rows_at_local_midnight(rows: list[dict]) -> list[StatisticData]:
    """Move stored daily rows to local midnight of their day, keeping their values."""
    by_day: dict[datetime.date, list[dict]] = {}
    for row in rows:
        # Midnight in another zone is under 12 hours from the local one: take the nearest.
        nearest = dt_util.as_local(dt_util.utc_from_timestamp(row["start"] + 12 * 3600))
        by_day.setdefault(nearest.date(), []).append(row)

    moved = []
    for day, day_rows in by_day.items():
        if len(day_rows) > 1 and day_rows[-1] is not rows[-1]:
            # Several rows in a day are an older hourly stretch: keep that detail.
            starts = [dt_util.utc_from_timestamp(row["start"]) for row in day_rows]
        else:
            day_rows = day_rows[-1:]
            starts = [dt_util.start_of_local_day(day)]
        moved.extend(
            StatisticData(start=start, state=row["state"], sum=row["sum"])
            for start, row in zip(starts, day_rows)
        )
    return moved


class SouthernCompanyCoordinator(DataUpdateCoordinator):
    """Handle Southern company data and insert statistics."""

    def __init__(
        self,
        hass: HomeAssistant,
        southern_company_connection: southern_company_api.SouthernCompanyAPI,
    ) -> None:
        """Initialize the data handler."""
        super().__init__(
            hass,
            _LOGGER,
            name="Southern Company",
            update_interval=timedelta(minutes=60),
        )
        self._southern_company_connection = southern_company_connection
        self._http_error_retries: dict[str, int] = {}

    @property
    def api(self) -> southern_company_api.SouthernCompanyAPI:
        """Access the api."""
        return self._southern_company_connection

    async def _async_update_data(
        self,
    ) -> dict[str, southern_company_api.account.MonthlyUsage]:
        """Update data via API."""
        try:
            if await self._southern_company_connection.jwt is not None:
                account_month_data: dict[
                    str, southern_company_api.account.MonthlyUsage
                ] = {}
                for account in await self._southern_company_connection.accounts:
                    if not account.service_point_number:
                        _LOGGER.warning(
                            "Skipping account ending in %s: no service point number",
                            account.number[-4:] if account.number else "????",
                        )
                        continue
                    _LOGGER.debug("Updating sensor data for %s", account.number)
                    jwt = await self._southern_company_connection.jwt
                    try:
                        account_month_data[
                            account.number
                        ] = await account.get_month_data(jwt)
                    except UsageDataFailure as ex:
                        _LOGGER.warning(
                            "No monthly data for account ending in %s: %s",
                            account.number[-4:],
                            ex,
                        )
                # Note: insert statistics can be somewhat slow on first setup.
                await self._insert_statistics()
                return account_month_data
        except InvalidLogin as ex:
            raise ConfigEntryAuthFailed(f"Southern Company login refused: {ex}") from ex
        except (NoJwtTokenFound, NoScTokenFound) as ex:
            # The library puts session tokens in these messages: log neither text nor chain.
            raise UpdateFailed(
                f"Failed updating Southern Company data: {type(ex).__name__}"
            ) from None
        except SouthernCompanyException as ex:
            raise UpdateFailed(f"Failed updating Southern Company data: {ex}") from ex

        raise UpdateFailed("No jwt token")

    async def _realign_daily_statistics(self, statistic_ids: set[str]) -> None:
        """Rewrite stored daily series at local midnight without losing any row."""
        instance = get_instance(self.hass)
        metadata = await instance.async_add_executor_job(
            partial(get_metadata, self.hass, statistic_ids=statistic_ids)
        )
        stored = await instance.async_add_executor_job(
            statistics_during_period,
            self.hass,
            dt_util.utc_from_timestamp(0),
            None,
            statistic_ids,
            "hour",
            None,
            {"state", "sum"},
        )
        moved = {
            statistic_id: rows_at_local_midnight(rows)
            for statistic_id, rows in stored.items()
        }
        # Everything to write back is in hand, so the old rows can go.
        instance.async_clear_statistics(list(moved))
        for statistic_id, rows in moved.items():
            async_add_external_statistics(self.hass, metadata[statistic_id][1], rows)

    async def _get_hourly_history(
        self, account: Account, days: int, jwt: str
    ) -> list[HourlyEnergyUsage]:
        """Fetch hourly data window by window, raising on an HTTP error.

        Given a longer range, the library skips a window that got an HTTP error as if
        it had no data. An error that never clears must not block the account for
        good, so after MAX_HTTP_ERROR_RETRIES updates such windows are skipped here too.
        """
        end = datetime.datetime.now()
        start = end - timedelta(days=days)
        retries = self._http_error_retries.get(account.number, 0)
        data: list[HourlyEnergyUsage] = []
        while start < end:
            window_end = min(start + timedelta(days=34), end)
            try:
                data.extend(await account.get_hourly_data(start, window_end, jwt))
            except UsageDataFailure as ex:
                # The library has one exception for both cases; only the text differs.
                http_error = str(ex).startswith("Failed to get hourly data")
                if http_error and retries < MAX_HTTP_ERROR_RETRIES:
                    self._http_error_retries[account.number] = retries + 1
                    raise
                _LOGGER.log(
                    logging.WARNING if http_error else logging.DEBUG,
                    "No hourly data from %s to %s for account ending in %s: %s",
                    start.date(),
                    window_end.date(),
                    account.number[-4:],
                    ex,
                )
            start = window_end
        self._http_error_retries.pop(account.number, None)
        return data

    async def _insert_statistics(self) -> None:
        """Insert Southern Company statistics."""
        if await self._southern_company_connection.jwt is None:
            raise UpdateFailed("Jwt is None")
        for account in await self._southern_company_connection.accounts:
            if not account.service_point_number:
                continue
            _LOGGER.debug("Updating Statistics for %s", account.number)
            cost_statistic_id = f"{DOMAIN}:energy_cost_{account.number}"
            usage_statistic_id = f"{DOMAIN}:energy_usage_{account.number}"

            # Several rows, whatever their age: their spacing tells hourly from daily.
            last_stats = await get_instance(self.hass).async_add_executor_job(
                get_last_statistics, self.hass, 35, usage_statistic_id, True, set()
            )
            # Where each stored series ends, however long ago.
            last_rows = {}
            for statistic_id in (cost_statistic_id, usage_statistic_id):
                last_row = await get_instance(self.hass).async_add_executor_job(
                    get_last_statistics, self.hass, 1, statistic_id, True, {"sum"}
                )
                last_rows[statistic_id] = last_row.get(statistic_id, [])
            is_hourly = True
            jwt = await self._southern_company_connection.jwt
            if not last_stats:
                # First time setup: attempt to fetch 23 months of hourly data
                _LOGGER.info(
                    "Updating statistic for the first time. Attempting to fetch hourly data for %s",
                    account.number,
                )
                try:
                    hourly_data = await self._get_hourly_history(account, 700, jwt)
                except Exception as ex:
                    # Daily rows stored now would keep this account daily for good.
                    _LOGGER.warning(
                        "First hourly import failed for account ending in %s: %r. "
                        "Trying again at the next update",
                        account.number[-4:],
                        ex,
                    )
                    continue

                if not hourly_data:
                    _LOGGER.info(
                        "Fetching up to 23 months of daily data for account %s",
                        account.number,
                    )
                    is_hourly = False
                    try:
                        daily_data = await account.get_daily_data(
                            datetime.datetime.now() - timedelta(days=700),
                            datetime.datetime.now(),
                            jwt,
                        )
                    except UsageDataFailure as ex:
                        _LOGGER.warning(
                            "No daily data for account ending in %s: %s",
                            account.number[-4:],
                            ex,
                        )
                        continue
                else:
                    daily_data = []

                cost_baseline = last_rows[cost_statistic_id]
                usage_baseline = []
            else:
                # Ongoing update: detect established series granularity to prevent mixing hourly and daily rows
                is_hourly = series_is_hourly(last_stats[usage_statistic_id])

                if not is_hourly and not starts_at_local_midnight(
                    last_stats[usage_statistic_id][0]["start"]
                ):
                    # New rows would land beside the old ones and count a day twice.
                    _LOGGER.warning(
                        "Daily statistics for account %s are not at local midnight. "
                        "Moving them; new data follows at the next update",
                        account.number,
                    )
                    await self._realign_daily_statistics(
                        {cost_statistic_id, usage_statistic_id}
                    )
                    # The recorder writes from a queue that waits for Home Assistant to
                    # start, so the moved rows can't be read back in this update.
                    continue

                if is_hourly:
                    try:
                        hourly_data = await account.get_hourly_data(
                            datetime.datetime.now() - timedelta(days=31),
                            datetime.datetime.now(),
                            jwt,
                        )
                    except Exception as e:
                        _LOGGER.warning(
                            "Failed to fetch hourly data for established hourly account %s: %s",
                            account.number,
                            e,
                        )
                        continue

                    if not hourly_data:
                        _LOGGER.warning(
                            "No hourly data returned for established hourly account %s",
                            account.number,
                        )
                        continue

                    daily_data = []
                    from_time = hourly_data[0].time
                    period = "hour"
                    start_offset = timedelta(hours=1)
                else:
                    try:
                        daily_data = await account.get_daily_data(
                            datetime.datetime.now() - timedelta(days=31),
                            datetime.datetime.now(),
                            jwt,
                        )
                    except Exception as e:
                        _LOGGER.warning(
                            "Failed to fetch daily data for account %s: %s",
                            account.number,
                            e,
                        )
                        continue

                    if not daily_data:
                        _LOGGER.warning(
                            "No daily data returned for account %s", account.number
                        )
                        continue

                    hourly_data = []
                    from_time = daily_start(daily_data[0].date)
                    period = "day"
                    start_offset = timedelta(days=1)

                if from_time and from_time.tzinfo is None:
                    from_time = from_time.replace(tzinfo=datetime.timezone.utc)
                start = from_time - start_offset if from_time else None

                cost_stat = await get_instance(self.hass).async_add_executor_job(
                    statistics_during_period,
                    self.hass,
                    start,
                    None,
                    [cost_statistic_id],
                    period,
                    None,
                    {"sum"},
                )
                usage_stat = await get_instance(self.hass).async_add_executor_job(
                    statistics_during_period,
                    self.hass,
                    start,
                    None,
                    [usage_statistic_id],
                    period,
                    None,
                    {"sum"},
                )

                cost_baseline = cost_stat.get(cost_statistic_id)
                usage_baseline = usage_stat.get(usage_statistic_id)
                if not cost_baseline or not usage_baseline:
                    # Continue from the last stored row, so a sum never restarts at
                    # zero while older rows keep their totals.
                    cost_baseline = cost_baseline or last_rows[cost_statistic_id]
                    usage_baseline = usage_baseline or last_rows[usage_statistic_id]
                    days = 700
                    if cost_baseline and usage_baseline:
                        gap = dt_util.utcnow() - dt_util.utc_from_timestamp(
                            min(cost_baseline[0]["start"], usage_baseline[0]["start"])
                        )
                        days = min(days, gap.days + 2)
                    _LOGGER.warning(
                        "No recent statistics to continue from for account %s. "
                        "Fetching %s days to fill the gap",
                        account.number,
                        days,
                    )
                    try:
                        if is_hourly:
                            hourly_data = await self._get_hourly_history(
                                account, days, jwt
                            )
                        else:
                            daily_data = await account.get_daily_data(
                                datetime.datetime.now() - timedelta(days=days),
                                datetime.datetime.now(),
                                jwt,
                            )
                    except Exception as e:
                        _LOGGER.warning("Failed to fetch the gap: %s", e)
                        continue

            # Each series continues from its own baseline; one with no rows starts at zero.
            _cost_sum = (cost_baseline[0]["sum"] or 0.0) if cost_baseline else 0.0
            _usage_sum = (usage_baseline[0]["sum"] or 0.0) if usage_baseline else 0.0
            cost_from = cost_baseline[0]["start"] if cost_baseline else None
            usage_from = usage_baseline[0]["start"] if usage_baseline else None

            data_points = hourly_data if is_hourly else daily_data
            if not data_points:
                continue

            cost_statistics = []
            usage_statistics = []

            for data in data_points:
                # Southern Company's web portal returns -1 for usage and cost to
                # represent missing/unbilled days. We skip these placeholder values.
                if (
                    data.cost is None
                    or data.usage is None
                    or data.usage == -1
                    or data.cost == -1
                    or isinstance(data.cost, bool)
                    or isinstance(data.usage, bool)
                    or not isinstance(data.cost, (int, float))
                    or not isinstance(data.usage, (int, float))
                ):
                    continue
                from_time = data.time if is_hourly else data.date
                if from_time is None:
                    continue
                # Normalize timezone and align start time to boundary
                if is_hourly:
                    if from_time.tzinfo is None:
                        from_time = from_time.replace(tzinfo=datetime.timezone.utc)
                    from_time = from_time.replace(minute=0, second=0, microsecond=0)
                else:
                    from_time = daily_start(from_time)

                if cost_from is None or from_time.timestamp() > cost_from:
                    _cost_sum += data.cost
                    cost_statistics.append(
                        StatisticData(
                            start=from_time,
                            state=data.cost,
                            sum=_cost_sum,
                        )
                    )
                if usage_from is None or from_time.timestamp() > usage_from:
                    _usage_sum += data.usage
                    usage_statistics.append(
                        StatisticData(
                            start=from_time,
                            state=data.usage,
                            sum=_usage_sum,
                        )
                    )

            cost_metadata = sum_metadata(
                cost_statistic_id,
                f"Southern Company {account.name} cost",
                CURRENCY_DOLLAR,
                None,
            )
            usage_metadata = sum_metadata(
                usage_statistic_id,
                f"Southern Company {account.name} usage",
                UnitOfEnergy.KILO_WATT_HOUR,
                "energy",
            )
            async_add_external_statistics(self.hass, cost_metadata, cost_statistics)
            async_add_external_statistics(self.hass, usage_metadata, usage_statistics)


class NicorGasCoordinator(DataUpdateCoordinator):
    """Handle Nicor Gas data updates."""

    def __init__(
        self,
        hass: HomeAssistant,
        nicor_gas_api: NicorGasAPI,
    ) -> None:
        """Initialize the data handler."""
        super().__init__(
            hass,
            _LOGGER,
            name="Nicor Gas",
            update_interval=timedelta(minutes=60),
        )
        self._api = nicor_gas_api

    @property
    def api(self) -> NicorGasAPI:
        """Access the API."""
        return self._api

    async def _async_update_data(self) -> southern_company_api.NicorUsageHistory:
        """Update data via API."""
        try:
            await self._api.connect()
            await asyncio.sleep(10)
            return await self._api.get_usage_history()
        except InvalidLogin as ex:
            raise ConfigEntryAuthFailed(f"Nicor Gas login refused: {ex}") from ex
        except Exception as ex:
            _LOGGER.exception("Unexpected error fetching Nicor Gas usage history")
            raise UpdateFailed(f"Failed to get Nicor Gas usage history: {ex}") from ex
