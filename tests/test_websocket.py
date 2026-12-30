"""Tests for the Websocket helper class."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, Mock

import aiohttp
from aiohttp import ClientConnectionResetError
import pytest

from heatzypy.exception import WebsocketError
from heatzypy.websocket import Websocket


@pytest.fixture
def websocket():
    """Return a Websocket instance without opening any real connection."""
    return Websocket(session=Mock(), auth=Mock(), host="wss://example.test")


def test_is_fresh_without_devices(websocket) -> None:
    """No device known means data can't be considered fresh."""
    assert websocket.is_fresh(60) is False


def test_is_fresh_true_after_update(websocket) -> None:
    """A device updated moments ago is fresh."""
    websocket.devices = {"did1": {"did": "did1"}}
    websocket._last_update = {"did1": time.monotonic()}
    assert websocket.is_fresh(60) is True


def test_is_fresh_false_when_stale(websocket) -> None:
    """A device whose last push is older than max_age is not fresh."""
    websocket.devices = {"did1": {"did": "did1"}}
    websocket._last_update = {"did1": time.monotonic() - 120}
    assert websocket.is_fresh(60) is False


def test_is_fresh_false_when_missing_update(websocket) -> None:
    """A device that never pushed attrs is not fresh."""
    websocket.devices = {"did1": {"did": "did1"}}
    assert websocket.is_fresh(60) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("error_code", [1003, 1009, 1011])
async def test_handle_invalid_msg_raises_on_fatal_codes(websocket, error_code) -> None:
    """A fatal error code disconnects and surfaces a WebsocketError."""
    websocket.async_disconnect = AsyncMock()
    with pytest.raises(WebsocketError):
        await websocket._handle_invalid_msg({"error_code": error_code, "msg": "boom"})
    websocket.async_disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_invalid_msg_ignores_unknown_codes(websocket) -> None:
    """An unknown error code is only logged, not treated as fatal."""
    websocket.async_disconnect = AsyncMock()
    await websocket._handle_invalid_msg({"error_code": 4242, "msg": "whatever"})
    websocket.async_disconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_heartbeat_disconnects_on_send_failure(websocket) -> None:
    """A failed ping (e.g. half-closed socket) closes the websocket instead of dying silently."""
    websocket.ws = Mock(closed=False)
    websocket.async_ping = AsyncMock(
        side_effect=ClientConnectionResetError("Cannot write to closing transport")
    )
    websocket.async_disconnect = AsyncMock()

    await websocket._async_heartbeat()

    websocket.async_disconnect.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("online", [False, True])
async def test_handle_status_change_sets_is_online(websocket, online) -> None:
    """s2c_online_status updates is_online and notifies callbacks."""
    websocket.devices = {
        "did1": {"did": "did1", "is_online": not online, "attrs": {"mode": "eco"}}
    }
    websocket._all_devices = True
    callback = Mock()
    websocket.register_callback(callback)

    await websocket._handle_status_change({"did": "did1", "online": online})

    assert websocket.devices["did1"]["is_online"] is online
    assert "online" not in websocket.devices["did1"]
    callback.assert_called_once_with(websocket.devices)


@pytest.mark.asyncio
async def test_handle_status_change_ignores_unknown_device(websocket) -> None:
    """A status for an unknown device is ignored."""
    websocket.devices = {}
    callback = Mock()
    websocket.register_callback(callback)

    await websocket._handle_status_change({"did": "nope", "online": False})

    callback.assert_not_called()


@pytest.mark.asyncio
async def test_login_token_not_logged(websocket, caplog) -> None:
    """The access token sent in login_req must never reach the logs."""
    websocket.ws = Mock(closed=False, send_json=AsyncMock())
    websocket._auth.async_get_token = AsyncMock(
        return_value={"uid": "user-1", "token": "secret-token-123456"}
    )
    websocket._async_heartbeat = AsyncMock()

    caplog.set_level("DEBUG", logger="heatzypy.websocket")
    await websocket.async_login()

    sent = websocket.ws.send_json.await_args.args[0]
    assert sent["data"]["token"] == "secret-token-123456"
    assert "secret-token-123456" not in caplog.text


@pytest.mark.asyncio
async def test_get_devices_sends_names(websocket) -> None:
    """c2s_read carries the required names field, empty for Heatzy products."""
    websocket.ws = Mock(closed=False, send_json=AsyncMock())
    websocket.devices = {"did1": {"did": "did1"}}

    await websocket.async_get_devices()

    websocket.ws.send_json.assert_awaited_once_with(
        {"cmd": "c2s_read", "data": {"did": "did1", "names": []}}
    )


@pytest.mark.asyncio
async def test_notification_with_req_sn_is_acknowledged(websocket) -> None:
    """A notification with a req_sn is acknowledged with c2s_ack."""
    websocket.ws = Mock(closed=False, send_json=AsyncMock())
    websocket.devices = {"did1": {"did": "did1"}}

    await websocket._handle_notification(
        {"did": "did1", "attrs": {"mode": "eco"}}, req_sn=7
    )

    websocket.ws.send_json.assert_awaited_once_with(
        {"cmd": "c2s_ack", "res_sn": 7, "did": "did1"}
    )
    assert websocket.devices["did1"]["attrs"] == {"mode": "eco"}


@pytest.mark.asyncio
async def test_notification_without_req_sn_is_not_acknowledged(websocket) -> None:
    """A notification without req_sn (a reply to a read or write) needs no ack."""
    websocket.ws = Mock(closed=False, send_json=AsyncMock())
    websocket.devices = {"did1": {"did": "did1"}}

    await websocket._handle_notification({"did": "did1", "attrs": {"mode": "eco"}})

    websocket.ws.send_json.assert_not_awaited()


@pytest.mark.asyncio
async def test_listen_passes_req_sn_to_notification(websocket) -> None:
    """The req_sn sits beside data in s2c_noti: it reaches the handler."""
    message = Mock(type=aiohttp.WSMsgType.TEXT)
    message.json.return_value = {
        "cmd": "s2c_noti",
        "req_sn": 3,
        "data": {"did": "did1", "attrs": {"mode": "eco"}},
    }
    websocket.ws = Mock()
    websocket.ws.closed = False

    async def receive():
        websocket.ws.closed = True
        return message

    websocket.ws.receive = receive
    websocket._handle_notification = AsyncMock()

    await websocket.async_listen()

    websocket._handle_notification.assert_awaited_once_with(
        {"did": "did1", "attrs": {"mode": "eco"}}, 3
    )


@pytest.mark.asyncio
async def test_binding_change_adds_new_device(websocket) -> None:
    """A newly bound device is read from the devices list of the bindings."""
    websocket._auth.async_request = AsyncMock(
        return_value={"devices": [{"did": "other"}, {"did": "did2", "dev_alias": "x"}]}
    )

    await websocket._handle_binding_change({"did": "did2", "bind": True})

    assert websocket.devices == {"did2": {"did": "did2", "dev_alias": "x"}}


@pytest.mark.asyncio
async def test_binding_change_removes_unbound_device(websocket) -> None:
    """An unbound device is forgotten."""
    websocket.devices = {"did1": {"did": "did1"}}

    await websocket._handle_binding_change({"did": "did1", "bind": False})

    assert websocket.devices == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        {},
        {"success": None},
        {"success": "did1"},
        {"success": [None, {}, {"did": None}, "did1"]},
    ],
)
async def test_subscription_ignores_invalid_response(websocket, data) -> None:
    """An unexpected subscribe_res does not raise and subscribes nothing."""
    await websocket._handle_subscription(data)

    assert websocket.subscribed_devices == []


@pytest.mark.asyncio
async def test_subscription_records_devices(websocket) -> None:
    """subscribe_res records each subscribed device once."""
    await websocket._handle_subscription(
        {"success": [{"did": "did1"}, {"did": "did1"}, {"did": "did2"}]}
    )

    assert websocket.subscribed_devices == ["did1", "did2"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload", [["not", "a", "dict"], {"cmd": "subscribe_res", "data": [1]}]
)
async def test_listen_ignores_malformed_message(websocket, payload) -> None:
    """A JSON message of an unexpected shape does not stop the listener."""
    message = Mock(type=aiohttp.WSMsgType.TEXT)
    message.json.return_value = payload
    websocket.ws = Mock()
    websocket.ws.closed = False

    async def receive():
        websocket.ws.closed = True
        return message

    websocket.ws.receive = receive
    websocket._handle_subscription = AsyncMock()

    await websocket.async_listen()

    websocket._handle_subscription.assert_not_awaited()


@pytest.mark.asyncio
async def test_login_replaces_and_disconnect_cancels_heartbeat(websocket) -> None:
    """The heartbeat task is kept, replaced on a new login, cancelled on disconnect."""
    websocket.ws = Mock(closed=False, send_json=AsyncMock(), close=AsyncMock())
    websocket._auth.async_get_token = AsyncMock(
        return_value={"uid": "user-1", "token": "token"}
    )

    async def heartbeat() -> None:
        await asyncio.sleep(3600)

    websocket._async_heartbeat = heartbeat

    await websocket.async_login()
    first = websocket._heartbeat_task
    await websocket.async_login()
    second = websocket._heartbeat_task
    await asyncio.sleep(0)

    assert first is not None and first.cancelled()
    assert second is not None and not second.done()

    await websocket.async_disconnect()
    await asyncio.sleep(0)

    assert second.cancelled()
    assert websocket._heartbeat_task is None
    websocket.ws.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_heartbeat_failure_closes_without_cancelling_itself(websocket) -> None:
    """A failed ping closes the websocket from the heartbeat task itself."""
    websocket.ws = Mock(closed=False, close=AsyncMock())
    websocket.async_ping = AsyncMock(
        side_effect=ClientConnectionResetError("Cannot write to closing transport")
    )
    task = asyncio.create_task(websocket._async_heartbeat())
    websocket._heartbeat_task = task

    await task

    assert not task.cancelled()
    websocket.ws.close.assert_awaited_once()
