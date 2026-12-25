"""A login the utility refuses during a refresh asks for new credentials."""

from datetime import timedelta

from homeassistant.config_entries import SOURCE_REAUTH, current_entry
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from southern_company_api.exceptions import (
    CantReachSouthernCompany,
    EmailValidationRequired,
    InvalidLogin,
    NoJwtTokenFound,
    NoScTokenFound,
)

from custom_components.southern_company.coordinator import (
    NicorGasCoordinator,
    SouthernCompanyCoordinator,
)


class FailingApi:
    """Fails every sign-in, by either API's route, and counts the attempts."""

    def __init__(self, error):
        self.error = error
        self.attempts = 0

    async def connect(self):
        self.attempts += 1
        raise self.error

    @property
    def jwt(self):
        return self.connect()


@pytest.mark.parametrize(
    ("error", "asks", "attempts"),
    [
        (InvalidLogin("refused"), True, 1),
        (EmailValidationRequired("validate"), True, 1),
        (CantReachSouthernCompany("down"), False, 2),
    ],
)
@pytest.mark.parametrize(
    ("coordinator_class", "account_type"),
    [
        (SouthernCompanyCoordinator, "southern_company"),
        (NicorGasCoordinator, "nicor_gas"),
    ],
)
async def test_only_a_refused_login_asks_for_credentials_and_stops_polling(
    hass, coordinator_class, account_type, error, asks, attempts
):
    entry = MockConfigEntry(
        domain="southern_company",
        data={
            "username": "user@example.com",
            "password": "old",
            "account_type": account_type,
        },
    )
    entry.add_to_hass(hass)
    current_entry.set(entry)
    api = FailingApi(error)
    coordinator = coordinator_class(hass, api)
    unsubscribe = coordinator.async_add_listener(lambda: None)

    await coordinator.async_refresh()
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=61))
    await hass.async_block_till_done(wait_background_tasks=True)
    unsubscribe()

    flows = hass.config_entries.flow.async_progress_by_handler("southern_company")
    assert [f["context"]["source"] for f in flows] == ([SOURCE_REAUTH] if asks else [])
    assert api.attempts == attempts


@pytest.mark.parametrize("error_class", [NoJwtTokenFound, NoScTokenFound])
async def test_session_tokens_stay_out_of_the_log(hass, caplog, error_class):
    caplog.set_level("DEBUG")
    coordinator = SouthernCompanyCoordinator(
        hass, FailingApi(error_class("SouthernJwtCookie=sekrit"))
    )

    await coordinator.async_refresh()

    assert error_class.__name__ in caplog.text
    assert "sekrit" not in caplog.text
