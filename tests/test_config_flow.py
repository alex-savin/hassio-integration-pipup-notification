"""Adding a TV, reconfiguring it, and reauthenticating when its token changes."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er

from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.pipup.const import DOMAIN

from .conftest import BASE, HOST, PORT, TV_ID, make_status, setup_tv

NOTIFY = "notify.pipup_living_room"
NEW_HOST = "10.0.0.60"
NEW_PORT = 8000
NEW_BASE = f"http://{NEW_HOST}:{NEW_PORT}"


def serve(
    mock: AiohttpClientMocker,
    base: str = BASE,
    *,
    status: dict[str, Any] | None = None,
    status_code: int = 200,
    push_code: int = 200,
    notify_code: int = 200,
) -> None:
    """Answer as a TV at ``base``; ``push_code`` is the answer to the token check (GET /push)."""
    if status_code == 200:
        mock.get(f"{base}/status", json=status or make_status())
    else:
        mock.get(f"{base}/status", status=status_code, text="forbidden: ip not allowed")
    if push_code == 200:
        mock.get(f"{base}/push", json={"enabled": False})
    else:
        mock.get(f"{base}/push", status=push_code, text="unauthorized: missing or invalid token")
    mock.post(f"{base}/push", json={"enabled": True})
    if notify_code == 200:
        mock.post(f"{base}/notify", json={"status": "ok", "id": "x"})
    else:
        mock.post(f"{base}/notify", status=notify_code, text="unauthorized: missing or invalid token")


def token_checks(mock: AiohttpClientMocker, base: str = BASE) -> list[str | None]:
    """The Authorization header of every token check sent to ``base``."""
    return [
        (headers or {}).get("Authorization")
        for method, url, _, headers in mock.mock_calls
        if method == "GET" and str(url) == f"{base}/push"
    ]


def reauth_flows(hass: HomeAssistant, entry: MockConfigEntry) -> list[dict[str, Any]]:
    """The reauthentication flows open for ``entry``."""
    return list(entry.async_get_active_flows(hass, {SOURCE_REAUTH}))


def tv_device(hass: HomeAssistant, entry: MockConfigEntry) -> dr.DeviceEntry:
    """The entry's TV in the device registry."""
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return device


async def _user_flow(hass: HomeAssistant) -> str:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    return result["flow_id"]


@pytest.fixture
def no_setup():
    """Creating an entry does not set it up (the flow is what is under test)."""
    with patch("custom_components.pipup.async_setup_entry", return_value=True):
        yield


async def test_adding_a_tv_that_asks_for_a_token_checks_it(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, no_setup: None
) -> None:
    serve(aioclient_mock, status=make_status(authEnabled=True), push_code=401)
    flow_id = await _user_flow(hass)

    # No token, but the TV has one: refused here rather than failing at the first notification.
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_HOST: HOST, CONF_PORT: PORT}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    assert token_checks(aioclient_mock) == [None]

    aioclient_mock.clear_requests()
    serve(aioclient_mock, status=make_status(authEnabled=True))
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_HOST: HOST, CONF_PORT: PORT, CONF_TOKEN: " secret "}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TOKEN] == "secret"
    assert token_checks(aioclient_mock) == ["Bearer secret"]


async def test_adding_a_tv_without_a_token_skips_the_check(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, no_setup: None
) -> None:
    serve(aioclient_mock)
    result = await hass.config_entries.flow.async_configure(
        await _user_flow(hass), {CONF_HOST: HOST, CONF_PORT: PORT}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TOKEN] is None
    assert token_checks(aioclient_mock) == []


async def test_refused_address_and_lockout_have_their_own_errors(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, no_setup: None
) -> None:
    serve(aioclient_mock, status_code=403)
    flow_id = await _user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_HOST: HOST, CONF_PORT: PORT}
    )
    assert result["errors"] == {"base": "forbidden"}

    aioclient_mock.clear_requests()
    serve(aioclient_mock, status=make_status(authEnabled=True), push_code=429)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_HOST: HOST, CONF_PORT: PORT, CONF_TOKEN: "guess"}
    )
    assert result["errors"] == {"base": "rate_limited"}


async def test_an_app_too_old_to_check_the_token_is_still_added(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, no_setup: None
) -> None:
    status = make_status(version="0.3.3", authEnabled=True)
    del status["push"]
    serve(aioclient_mock, status=status, push_code=404)
    result = await hass.config_entries.flow.async_configure(
        await _user_flow(hass), {CONF_HOST: HOST, CONF_PORT: PORT, CONF_TOKEN: "secret"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_reconfigure_changes_address_port_and_token_and_keeps_the_device(
    ha_with_url: HomeAssistant, config_entry: MockConfigEntry, tv: AiohttpClientMocker
) -> None:
    hass = ha_with_url
    await setup_tv(hass, config_entry)
    entity_id = er.async_get(hass).async_get_entity_id("notify", DOMAIN, config_entry.entry_id)
    device = tv_device(hass, config_entry)
    assert entity_id == NOTIFY and device

    serve(tv, NEW_BASE, status=make_status(authEnabled=True, port=NEW_PORT))
    result = await config_entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: NEW_HOST, CONF_PORT: NEW_PORT, CONF_TOKEN: "new-secret"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert config_entry.data[CONF_HOST] == NEW_HOST
    assert config_entry.data[CONF_PORT] == NEW_PORT
    assert config_entry.data[CONF_TOKEN] == "new-secret"
    assert config_entry.unique_id == TV_ID
    assert config_entry.state is ConfigEntryState.LOADED
    assert token_checks(tv, NEW_BASE)[0] == "Bearer new-secret"

    # The same device and entity, now talking to the new address.
    assert er.async_get(hass).async_get_entity_id("notify", DOMAIN, config_entry.entry_id) == NOTIFY
    moved = tv_device(hass, config_entry)
    assert moved.id == device.id
    assert moved.configuration_url == NEW_BASE
    await hass.services.async_call(
        "notify", "send_message", {"entity_id": NOTIFY, "message": "hi"}, blocking=True
    )
    assert any(m == "POST" and str(u) == f"{NEW_BASE}/notify" for m, u, *_ in tv.mock_calls)


async def test_reconfigure_refuses_a_different_tv(
    ha_with_url: HomeAssistant, config_entry: MockConfigEntry, tv: AiohttpClientMocker
) -> None:
    hass = ha_with_url
    await setup_tv(hass, config_entry)
    serve(tv, NEW_BASE, status=make_status(id="another-tv"))
    result = await config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: NEW_HOST, CONF_PORT: NEW_PORT}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_device"
    assert config_entry.data[CONF_HOST] == HOST


async def test_reconfigure_with_an_empty_token_removes_it(
    ha_with_url: HomeAssistant, tv: AiohttpClientMocker
) -> None:
    hass = ha_with_url
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="PiPup Living Room",
        unique_id=TV_ID,
        data={CONF_HOST: HOST, CONF_PORT: PORT, CONF_TOKEN: "old"},
    )
    await setup_tv(hass, entry)
    result = await entry.start_reconfigure_flow(hass)
    # The current token is filled in, so clearing the field is how it is removed.
    token_key = next(k for k in result["data_schema"].schema if k == CONF_TOKEN)
    assert token_key.description == {"suggested_value": "old"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST, CONF_PORT: PORT, CONF_TOKEN: ""}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_TOKEN] is None


async def test_a_token_set_on_the_tv_starts_reauthentication(
    ha_with_url: HomeAssistant, config_entry: MockConfigEntry, tv: AiohttpClientMocker
) -> None:
    hass = ha_with_url
    tv.clear_requests()
    serve(tv, status=make_status(authEnabled=True), push_code=401)
    await setup_tv(hass, config_entry)

    flows = reauth_flows(hass, config_entry)
    assert len(flows) == 1
    # Nothing else that needs the token is tried, so wrong tries cannot lock Home Assistant out.
    assert not [c for c in tv.mock_calls if c[0] == "POST" and str(c[1]).startswith(f"{BASE}/push")]
    assert token_checks(tv) == [None]

    flow_id = flows[0]["flow_id"]
    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_TOKEN: "wrong"})
    assert result["errors"] == {"base": "invalid_auth"}

    tv.clear_requests()
    serve(tv, status=make_status(authEnabled=True))
    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_TOKEN: "secret"})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert config_entry.data[CONF_TOKEN] == "secret"
    assert config_entry.state is ConfigEntryState.LOADED
    assert not reauth_flows(hass, config_entry)


async def test_a_refused_notification_starts_reauthentication(
    ha_with_url: HomeAssistant, config_entry: MockConfigEntry, tv: AiohttpClientMocker
) -> None:
    hass = ha_with_url
    await setup_tv(hass, config_entry)
    assert not reauth_flows(hass, config_entry)

    tv.clear_requests()
    serve(tv, notify_code=401)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "notify", "send_message", {"entity_id": NOTIFY, "message": "hi"}, blocking=True
        )
    await hass.async_block_till_done()
    assert len(reauth_flows(hass, config_entry)) == 1


async def test_a_public_hostname_without_a_token_is_explained(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, no_setup: None
) -> None:
    aioclient_mock.get(
        "http://tv.example.com:7979/status",
        status=403,
        text="forbidden: unexpected Host header; use the TV's IP address or set a token",
    )
    result = await hass.config_entries.flow.async_configure(
        await _user_flow(hass), {CONF_HOST: "tv.example.com", CONF_PORT: PORT}
    )
    assert result["errors"] == {"base": "host_refused"}
