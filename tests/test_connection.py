"""Tests analytics."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

from aiohttp import ClientError, ClientResponseError
import pytest

from heatzypy import AuthenticationFailed, HeatzyClient, TimeoutExceededError
from heatzypy.exception import CommandFailed, HttpRequestFailed, UnexpectedResponse
from tests import mock_response


@pytest.mark.asyncio
async def test_init() -> None:
    """Init api."""
    api = HeatzyClient("x", "y")
    assert api.websocket.is_connected is False
    assert api.auth._username == "x"


@pytest.mark.asyncio
async def test_request(api, mock_token, mock_devices) -> None:
    """Test connection."""
    req_token = mock_response(mock_token, wrap=False)
    req_devices = mock_response(mock_devices)

    with patch(
        "aiohttp.ClientSession.request", side_effect=[req_token(), req_devices()]
    ):
        await api.async_bindings()

    assert len(req_token.mock_calls) == 3
    assert len(req_devices.mock_calls) == 3


@pytest.mark.asyncio
async def test_error_request(api) -> None:
    """Test connection."""
    with patch("aiohttp.ClientSession.request", side_effect=[asyncio.TimeoutError]):
        try:
            await api.async_bindings()
        except TimeoutExceededError as error:
            assert error is not None

    with patch("aiohttp.ClientSession.request", side_effect=[ClientError]):
        try:
            await api.async_bindings()
        except HttpRequestFailed as error:
            assert error is not None

    with patch(
        "aiohttp.ClientSession.request",
        side_effect=[
            ClientResponseError(request_info=AsyncMock(), history=(AsyncMock()))
        ],
    ):
        try:
            await api.async_bindings()
        except AuthenticationFailed as error:
            assert error is not None


@pytest.mark.asyncio
@patch("heatzypy.auth.Auth.async_get_token")
async def test_bindings(token, api, mock_devices) -> None:
    """Test connection."""
    req_devices = mock_response(mock_devices)
    with (
        patch("aiohttp.ClientSession.request", return_value=req_devices()),
    ):
        bindings = await api.async_bindings()

    assert bindings["data"] is not None


@pytest.mark.asyncio
@patch("heatzypy.auth.Auth.async_get_token")
@pytest.mark.parametrize("mock_attribut", ["inea"], indirect=True)
async def test_get_devices(token, api, mock_device, mock_attribut) -> None:
    """Test connection."""
    with (
        patch(
            "heatzypy.HeatzyClient.async_bindings",
            return_value={"devices": [mock_device]},
        ),
        patch(
            "heatzypy.HeatzyClient.async_get_device_data", return_value=mock_attribut
        ),
    ):
        devices = await api.async_get_devices()

    assert devices.get("ZtTGUB8Li86z7TG9A7XTQY") is not None


@pytest.mark.asyncio
@patch("heatzypy.auth.Auth.async_get_token")
@pytest.mark.parametrize("mock_attribut", ["inea"], indirect=True)
async def test_get_device(token, api, mock_device, mock_attribut) -> None:
    """Test connection."""
    req_device = mock_response(mock_device)
    with (
        patch("aiohttp.ClientSession.request", return_value=req_device()),
        patch(
            "heatzypy.HeatzyClient.async_get_device_data", return_value=mock_attribut
        ),
    ):
        device = await api.async_get_device("ZtTGUB8Li86z7TG9A7XTQY")

    assert device["attrs"] is not None
    assert device["did"] == "ZtTGUB8Li86z7TG9A7XTQY"


@pytest.mark.asyncio
@patch("heatzypy.auth.Auth.async_get_token")
async def test_control(token, api) -> None:
    """test send control."""
    mock = mock_response()
    with (
        patch("aiohttp.ClientSession.request", return_value=mock()),
    ):
        await api.async_control_device("ZtTGUB8Li86z7TG9A7XTQY", {"mode": "cft"})

    assert len(mock.mock_calls) == 3


@pytest.mark.asyncio
async def test_login_response_not_logged(api, mock_devices, caplog) -> None:
    """The access token returned by login must never reach the logs."""
    req_token = mock_response(
        {"expire_at": 0, "token": "secret-token-123456"}, wrap=False
    )
    req_devices = mock_response(mock_devices)

    caplog.set_level("DEBUG", logger="heatzypy.auth")
    with patch(
        "aiohttp.ClientSession.request", side_effect=[req_token(), req_devices()]
    ):
        await api.async_bindings()

    assert "secret-token-123456" not in caplog.text
    assert "password" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"expire_at": 0},
        {"expire_at": 0, "token": ""},
        {"expire_at": "", "token": "123456"},
        {"expire_at": True, "token": "123456"},
        {"token": "123456"},
    ],
)
async def test_login_response_without_token_or_expiry(api, body) -> None:
    """A login response without a token or a numeric expiry is rejected."""
    with (
        patch(
            "aiohttp.ClientSession.request",
            return_value=mock_response(body, wrap=False)(),
        ),
        pytest.raises(UnexpectedResponse),
    ):
        await api.auth.async_get_token(force=True)


@pytest.mark.asyncio
async def test_login_response_sets_token(api, mock_token) -> None:
    """A valid login response sets the token and its expiry."""
    with patch(
        "aiohttp.ClientSession.request",
        return_value=mock_response(mock_token, wrap=False)(),
    ):
        await api.auth.async_get_token(force=True)

    assert api.auth._access_token == "123456"
    assert api.auth._expire_at == 0


@pytest.mark.asyncio
@patch("heatzypy.auth.Auth.async_get_token")
async def test_cancellation_is_not_converted(token, api) -> None:
    """A cancelled request raises CancelledError, not a Heatzy exception."""
    with (
        patch("aiohttp.ClientSession.request", side_effect=asyncio.CancelledError),
        pytest.raises(asyncio.CancelledError),
    ):
        await api.async_bindings()


@pytest.mark.asyncio
@patch("heatzypy.auth.asyncio.sleep", new_callable=AsyncMock)
@patch("heatzypy.auth.Auth.async_get_token")
async def test_retries_are_counted_per_call(token, sleep, api) -> None:
    """Each command gets its own retries: an earlier failure does not use them up."""
    error = ClientResponseError(request_info=AsyncMock(), history=(), status=500)
    with patch("aiohttp.ClientSession.request", side_effect=error) as request:
        for _ in range(2):
            with pytest.raises(CommandFailed):
                await api.async_control_device("did1", {"attrs": {"mode": "cft"}})

    # 1 attempt + 3 retries, for each of the 2 commands.
    assert request.call_count == 8


@pytest.mark.asyncio
async def test_use_tls_false_is_deprecated() -> None:
    """use_tls=False warns: it sends the credentials in clear text."""
    with pytest.warns(DeprecationWarning, match="clear text"):
        client = HeatzyClient("x", "y", use_tls=False)
    await client.async_close()


@pytest.mark.asyncio
@patch("heatzypy.auth.Auth.async_get_token")
async def test_control_payload_is_logged(token, api, caplog) -> None:
    """The control payload is logged by the client, for debugging."""
    caplog.set_level("DEBUG", logger="heatzypy")
    with patch("aiohttp.ClientSession.request", return_value=mock_response()()):
        await api.async_control_device("did1", {"attrs": {"mode": "cft"}})

    assert "Control did1: {'attrs': {'mode': 'cft'}}" in caplog.text
