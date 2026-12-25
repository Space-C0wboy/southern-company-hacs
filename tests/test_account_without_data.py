"""An account the portal has no data for does not stop the other accounts."""

from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)
from southern_company_api.account import MonthlyUsage
from southern_company_api.exceptions import CantReachSouthernCompany, UsageDataFailure

from .test_daily_timestamps import USAGE_ID, FakeAccount, FakeApi, _days, _rows, _value


class MonthAccount(FakeAccount):
    month_error = None

    async def get_month_data(self, jwt):
        if self.month_error:
            raise self.month_error
        return MonthlyUsage(12.5, 100.0, 10.0, 1.25, None, None, None, None)


class EmptyAccount(MonthAccount):
    number = "999"
    month_error = UsageDataFailure("no reads yet")

    async def get_daily_data(self, start, end, jwt):
        raise UsageDataFailure("no reads yet")


class UnmeteredAccount(MonthAccount):
    number = "555"
    service_point_number = ""


class ThreeAccountApi(FakeApi):
    async def authenticate(self):
        return True

    @property
    def accounts(self):
        # The empty account comes first, so anything it raises would stop the other.
        return _value([EmptyAccount([]), UnmeteredAccount([]), self.account])


async def _setup(hass, account):
    entry = MockConfigEntry(
        domain="southern_company",
        data={"username": "user@example.com", "password": "pw"},
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.southern_company.SouthernCompanyAPI",
        return_value=ThreeAccountApi(account),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


def _cost_state(hass, number):
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", "southern_company", f"{number}_dollars_to_date"
    )
    return hass.states.get(entity_id).state


# The second case is every account early in a month: no monthly data, daily data as usual.
@pytest.mark.parametrize(
    ("month_error", "state"), [(None, "12.5"), (UsageDataFailure("early"), "unknown")]
)
async def test_other_accounts_and_statistics_continue(hass, month_error, state):
    account = MonthAccount(_days())
    account.month_error = month_error
    entry = await _setup(hass, account)
    await async_wait_recording_done(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert _cost_state(hass, "123") == state
    assert _cost_state(hass, "999") == "unknown"
    # An account without a service point never gets data, so it gets no sensors.
    assert not any(
        e.unique_id.startswith("555_") for e in er.async_get(hass).entities.values()
    )
    assert len(await _rows(hass, USAGE_ID)) == 10


async def test_an_unreachable_portal_still_fails_with_the_real_error(hass):
    account = MonthAccount(_days())
    account.month_error = CantReachSouthernCompany("portal is down")
    entry = await _setup(hass, account)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert "portal is down" in entry.reason
