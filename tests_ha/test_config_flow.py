"""Exercise the config flow through Home Assistant's real flow manager."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_RECONFIGURE
from homeassistant.const import CONF_ADDRESS, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.selector import TextSelectorType

from custom_components.navien_smarthome.api import (
    NavienSmartAuthError,
    NavienSmartError,
    NavienSmartSession,
)
from custom_components.navien_smarthome.config_flow import NavienSmartConfigFlow
from custom_components.navien_smarthome.const import CONF_HOME_SEQ, DOMAIN


def session() -> NavienSmartSession:
    """Return a login result with one home."""
    return NavienSmartSession(
        access_token="token",
        refresh_token=None,
        user_id="user",
        account_seq=1,
        user_seq=42,
        homes=[{"homeSeq": 7, "nickname": "우리집", "devices": []}],
        aws=None,
    )


async def test_user_flow_creates_entry(hass: HomeAssistant) -> None:
    """A valid account creates an entry without making a real HTTP request."""
    with patch(
        "custom_components.navien_smarthome.config_flow."
        "NavienSmartConfigFlow._async_validate",
        new=AsyncMock(return_value=session()),
    ) as validate:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        assert result.get("type") is FlowResultType.MENU
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "cloud"}
        )
        assert result.get("type") is FlowResultType.FORM
        assert result.get("step_id") == "cloud"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "user@example.invalid", CONF_PASSWORD: "secret"},
        )

    assert result.get("type") is FlowResultType.CREATE_ENTRY
    assert result.get("title") == "나비엔 스마트 (우리집)"
    assert result.get("data") == {
        CONF_USERNAME: "user@example.invalid",
        CONF_PASSWORD: "secret",
        CONF_HOME_SEQ: 7,
    }
    validate.assert_awaited_once_with("user@example.invalid", "secret")


async def test_user_flow_reports_invalid_auth(hass: HomeAssistant) -> None:
    """An authentication error stays in the form and does not create an entry."""
    with patch(
        "custom_components.navien_smarthome.config_flow."
        "NavienSmartConfigFlow._async_validate",
        new=AsyncMock(side_effect=NavienSmartAuthError("bad credentials")),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": "user"},
            data={CONF_USERNAME: "user@example.invalid", CONF_PASSWORD: "wrong"},
        )

    assert result.get("type") is FlowResultType.FORM
    assert result.get("step_id") == "cloud"
    assert result.get("errors") == {"base": "invalid_auth"}


@pytest.mark.parametrize("error", [None, NavienSmartAuthError, NavienSmartError])
async def test_validation_detaches_session(hass, error):
    flow = NavienSmartConfigFlow()
    flow.hass = hass
    with (
        patch("custom_components.navien_smarthome.config_flow.async_create_clientsession") as create,
        patch("custom_components.navien_smarthome.api.NavienSmartApi.async_login",
              side_effect=error, return_value=session()),
    ):
        if error:
            with pytest.raises(error):
                await flow._async_validate("user", "secret")
        else:
            assert await flow._async_validate("user", "secret") == session()
    create.assert_called_once_with(hass, auto_cleanup=False)
    create.return_value.detach.assert_called_once_with()


@pytest.mark.parametrize("source", ["user", SOURCE_REAUTH, SOURCE_RECONFIGURE])
async def test_login_selectors(hass, config_entry, source):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": source, "entry_id": config_entry.entry_id},
        data=config_entry.data if source == SOURCE_REAUTH else None,
    )
    if source == "user":
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "cloud"}
        )
    fields = result["data_schema"].schema
    password = fields[CONF_PASSWORD].serialize()["selector"]["text"]
    assert password["type"] == TextSelectorType.PASSWORD
    assert password["autocomplete"] == "current-password"
    if source != SOURCE_REAUTH:
        username = fields[CONF_USERNAME].serialize()["selector"]["text"]
        assert username["type"] == TextSelectorType.TEXT
        assert username["autocomplete"] == "username"
    if source == SOURCE_RECONFIGURE:
        assert next(k for k in fields if str(k) == CONF_USERNAME).description == {
            "suggested_value": config_entry.data[CONF_USERNAME]
        }


@pytest.mark.parametrize("source", [SOURCE_REAUTH, SOURCE_RECONFIGURE])
@pytest.mark.parametrize("loaded", [False, True])
async def test_account_update_reloads_once(hass, config_entry, loaded_entry, source, loaded):
    if not loaded:
        assert await hass.config_entries.async_unload(config_entry.entry_id)
    submitted = {CONF_PASSWORD: "new-secret"}
    if source == SOURCE_RECONFIGURE:
        submitted[CONF_USERNAME] = "new@example.invalid"
    expected = {**config_entry.data, **submitted}
    with (
        patch.object(NavienSmartConfigFlow, "_async_validate", return_value=session()) as validate,
        patch.object(hass.config_entries, "async_reload", new=AsyncMock()) as reload_entry,
        patch("homeassistant.config_entries.report_usage") as report,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": source, "entry_id": config_entry.entry_id},
            data=config_entry.data if source == SOURCE_REAUTH else None,
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], submitted)
        await hass.async_block_till_done()
    assert result.get("reason") == f"{source}_successful"
    assert config_entry.data == expected
    assert config_entry.title == "나비엔 스마트 (계약 테스트)"
    validate.assert_awaited_once_with(expected[CONF_USERNAME], "new-secret")
    reload_entry.assert_awaited_once_with(config_entry.entry_id)
    report.assert_not_called()


@pytest.mark.parametrize("source", [SOURCE_REAUTH, SOURCE_RECONFIGURE])
async def test_wrong_account_aborts(hass, config_entry, source):
    original = dict(config_entry.data)
    account = session()
    account.user_seq = 99
    submitted = {CONF_PASSWORD: "changed"}
    if source == SOURCE_RECONFIGURE:
        submitted[CONF_USERNAME] = "another"
    with patch.object(NavienSmartConfigFlow, "_async_validate", return_value=account):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": source, "entry_id": config_entry.entry_id},
            data=config_entry.data if source == SOURCE_REAUTH else None,
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], submitted)
    assert result.get("reason") == "unique_id_mismatch"
    assert config_entry.data == original
    assert config_entry.unique_id == "42"


@pytest.mark.parametrize("custom_title", [None, "내 집"])
async def test_reconfigure_home(hass, config_entry, custom_title):
    if custom_title:
        hass.config_entries.async_update_entry(config_entry, title=custom_title)
    account = session()
    account.homes.insert(0, {"homeSeq": 9, "nickname": "새집"})
    submitted = {CONF_USERNAME: "updated", CONF_PASSWORD: "changed"}
    with (
        patch.object(NavienSmartConfigFlow, "_async_validate", return_value=account),
        patch.object(hass.config_entries, "async_reload", new=AsyncMock()),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": config_entry.entry_id},
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], submitted)
        assert result.get("step_id") == "reconfigure_home"
        key = next(iter(result["data_schema"].schema))
        assert key.description == {"suggested_value": "7"}
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOME_SEQ: "9"}
        )
        await hass.async_block_till_done()
    assert result.get("reason") == "reconfigure_successful"
    assert config_entry.data == {**submitted, CONF_HOME_SEQ: 9}
    assert config_entry.title == (custom_title or "나비엔 스마트 (새집)")


async def test_reconfigure_rejects_unknown_home(hass, config_entry):
    # Exercise stale submissions directly since the manager validates vol.In first.
    flow = NavienSmartConfigFlow()
    flow.hass = hass
    flow.context = {"source": SOURCE_RECONFIGURE, "entry_id": config_entry.entry_id}
    flow._homes = session().homes
    result = await flow.async_step_reconfigure_home({CONF_HOME_SEQ: "99"})
    assert result.get("errors") == {"base": "invalid_home"}
    assert config_entry.data[CONF_HOME_SEQ] == 7


async def test_reconfigure_bluetooth_unsupported(hass, config_entry):
    hass.config_entries.async_update_entry(config_entry, data={CONF_ADDRESS: "fake"})
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": config_entry.entry_id},
    )
    assert result.get("reason") == "bluetooth_reconfigure_unsupported"
