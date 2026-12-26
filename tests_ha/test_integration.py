"""Exercise fraenk Mobile in Home Assistant without contacting the provider."""

from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er

from custom_components.fraenk_mobile.api import (
    FraenkApi, FraenkAuthenticationError, FraenkConnectionError,
    FraenkMfaError, FraenkMfaRequired,
)
from custom_components.fraenk_mobile.const import CONF_CUSTOMER_ID, CONF_REFRESH_TOKEN, DOMAIN
from custom_components.fraenk_mobile.diagnostics import async_get_config_entry_diagnostics

USERNAME = "test@example.invalid"
PASSWORD = "example-test-password"
INPUT = {CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD}
TOKENS = {"access_token": "test-access-token", "refresh_token": "test-refresh-token", "customerId": "test-customer"}
CONTRACTS = [{"id": "test-contract"}]
CONSUMPTION = {"passes": [{"initialVolume": "25 GB", "usedVolume": "10 GB", "percentageConsumption": 40, "expiryTimestamp": 1893456000000}]}


async def test_mfa_setup_sensors_diagnostics_and_unload(hass):
    """Run an SMS MFA flow, parse consumption, and verify sensors."""
    with (
        patch.object(FraenkApi, "_post_form", side_effect=[
            FraenkMfaRequired("test-mfa-token"), FraenkMfaError("wrong mTAN"), TOKENS,
        ]) as auth,
        patch.object(FraenkApi, "_get", side_effect=[CONTRACTS, CONSUMPTION]),
    ):
        form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        assert form["type"] is FlowResultType.FORM
        result = await hass.config_entries.flow.async_configure(form["flow_id"], INPUT)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "mfa"
        result = await hass.config_entries.flow.async_configure(form["flow_id"], {"mtan": "111111"})
        assert result["errors"] == {"base": "invalid_mtan"}
        result = await hass.config_entries.flow.async_configure(form["flow_id"], {"mtan": "222222"})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        entry = result["result"]
        assert entry.state is ConfigEntryState.LOADED
        assert entry.data[CONF_REFRESH_TOKEN] == TOKENS["refresh_token"]
        assert entry.data[CONF_CUSTOMER_ID] == TOKENS["customerId"]
        assert CONF_PASSWORD not in entry.data
        assert auth.await_count == 3

        registry = er.async_get(hass)
        for key, expected in {
            "total_data": 25, "used_data": 10, "remaining_data": 15,
            "consumption_percentage": 40,
        }.items():
            unique_id = f"{entry.unique_id}_test-contract_0_{key}"
            entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
            assert entity_id is not None
            assert float(hass.states.get(entity_id).state) == pytest.approx(expected)

        fetch_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.unique_id}_test-contract_0_last_fetch"
        )
        assert fetch_id is not None
        coordinator = entry.runtime_data
        first_fetch = hass.states.get(fetch_id).state
        assert first_fetch not in ("unknown", "unavailable")

        # A failed refresh keeps the last successful retrieval time.
        with patch.object(FraenkApi, "async_get_consumption", side_effect=FraenkConnectionError):
            await coordinator.async_refresh()
            await hass.async_block_till_done()
        assert coordinator.last_update_success is False
        assert hass.states.get(fetch_id).state == first_fetch

        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
        for private in (USERNAME, PASSWORD, TOKENS["refresh_token"], TOKENS["customerId"], "test-contract"):
            assert private not in repr(diagnostics)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.NOT_LOADED


@pytest.mark.parametrize(
    ("error", "expected"),
    [(FraenkAuthenticationError, "invalid_auth"), (FraenkConnectionError, "cannot_connect")],
)
async def test_login_errors(hass, error, expected):
    """Map authentication and connection failures to the config flow."""
    with patch.object(FraenkApi, "async_login", side_effect=error):
        form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(form["flow_id"], INPUT)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": expected}
    assert not hass.config_entries.async_entries(DOMAIN)


async def test_refresh_token_rotation(hass):
    """Persist a rotated refresh token on the next coordinator update."""
    async def get_consumption(api):
        api.refresh_token = "rotated-test-refresh-token"
        return []

    with (
        patch.object(FraenkApi, "_post_form", return_value=TOKENS),
        patch.object(FraenkApi, "async_get_consumption", autospec=True, side_effect=get_consumption),
    ):
        form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(form["flow_id"], INPUT)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        entry = result["result"]
        assert entry.state is ConfigEntryState.LOADED
        assert entry.data[CONF_REFRESH_TOKEN] == "rotated-test-refresh-token"
        assert await hass.config_entries.async_unload(entry.entry_id)
