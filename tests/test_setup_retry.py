"""A dropped connection during setup is retried, not left as a setup error."""

from unittest.mock import patch

import aiohttp
from homeassistant.config_entries import ConfigEntryState
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry


@pytest.mark.parametrize("error", [aiohttp.ClientConnectionError(), TimeoutError()])
@pytest.mark.parametrize(
    ("account_type", "sign_in"),
    [
        ("southern_company", "parser.SouthernCompanyAPI.authenticate"),
        ("nicor_gas", "nicor_parser.NicorGasAPI.connect"),
    ],
)
async def test_dropped_connection_at_login_retries_setup(
    hass, account_type, sign_in, error
):
    entry = MockConfigEntry(
        domain="southern_company",
        data={
            "username": "user@example.com",
            "password": "secret",
            "account_type": account_type,
        },
    )
    entry.add_to_hass(hass)

    with patch(f"southern_company_api.{sign_in}", side_effect=error):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    await hass.config_entries.async_unload(entry.entry_id)
