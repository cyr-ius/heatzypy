"""Class for websocket."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import logging
import socket
import time
from typing import TYPE_CHECKING, Any, cast

import aiohttp
from aiohttp import ClientSession, ClientWebSocketResponse
from yarl import URL as yurl

from .const import APPLICATION_ID, WS_PING_INTERVAL, WS_PORT, WSS_PORT
from .exception import AuthenticationFailed, ConnectionFailed, WebsocketError

if TYPE_CHECKING:
    from .auth import Auth

logger = logging.getLogger(__name__)


class Websocket:
    """Heatzy websocket."""

    # Error codes reported by the Gizwits backend that mean the current
    # session/socket is no longer usable and a full reconnect is required.
    _FATAL_ERROR_CODES = (1003, 1009, 1011)

    def __init__(
        self, session: ClientSession, auth: Auth, host: str, use_tls: bool = True
    ) -> None:
        """Initialize."""
        self.session = session
        self._auth = auth
        self.ws: ClientWebSocketResponse = cast(ClientWebSocketResponse, None)

        self.devices: dict[str, Any] = {}
        self.is_logged: bool = False

        self._host = host
        self._scheme = "wss" if use_tls else "ws"
        self._port = WSS_PORT if use_tls else WS_PORT

        self._all_devices: bool = False
        self._auto_subscribe: bool = False
        self.subscribed_devices: list[str] = []
        self.last_invalid_msg: dict[str, Any] | None = None
        self._last_update: dict[str, float] = {}

        self._callbacks: list[Callable[..., None]] = []
        self._heartbeat_task: asyncio.Task[None] | None = None

    @property
    def is_connected(self) -> bool:
        """Return if we are connect to the WebSocket."""
        return self.ws is not None and not self.ws.closed

    @property
    def is_updated(self) -> bool:
        """Return if all devices updated."""
        attrs_fills = [
            device["did"] for device in self.devices.values() if device.get("attrs")
        ]
        return list(self.devices.keys()) == attrs_fills and len(self.devices) > 0

    def is_fresh(self, max_age: float) -> bool:
        """Return if all devices attrs were pushed less than max_age seconds ago."""
        if not self.devices:
            return False
        now = time.monotonic()
        return all(
            did in self._last_update and now - self._last_update[did] < max_age
            for did in self.devices
        )

    async def async_fetch_binding_devices(self) -> None:
        """Return bindings devices."""
        bindings = await self._auth.async_request("bindings")
        for info in bindings.get("devices", {}):
            self.devices.update({info["did"]: info})

    async def async_get_devices(self) -> dict[str, Any]:
        """Return all devices data while listen connection."""
        for did in self.devices:
            # names is required; Heatzy products are fixed-length and always
            # return every data point, so it stays empty.
            payload = {"cmd": "c2s_read", "data": {"did": did, "names": []}}
            await self._send_cmd(payload)
        return self.devices

    async def async_control_device(
        self, device_id: str, payload: dict[str, dict[str, Any]]
    ) -> None:
        """Send command to device.

        Args:
        ----
            - payload: raw or attrs dictionary containing the actions dictionary
             {"raw": [1,1,3]} or {"attrs": {"mode": "cft"} }
        """
        cmd = "c2s_raw" if payload.get("raw") else "c2s_write"
        control = {"cmd": cmd, "data": {"did": device_id, **payload}}
        await self._send_cmd(control)

    async def _async_heartbeat(self) -> None:
        """Heartbeat websocket."""
        try:
            while not self.ws.closed:
                await self.async_ping()
                await asyncio.sleep(WS_PING_INTERVAL)
        except (WebsocketError, ConnectionResetError, aiohttp.ClientError) as error:
            logger.warning("Heartbeat failed, closing websocket: %s", error)
            await self.async_disconnect()

    async def async_ping(self) -> None:
        """Send ping."""
        await self._send_cmd({"cmd": "ping"})

    async def async_connect(
        self, auto_subscribe: bool = True, all_devices: bool = False
    ) -> None:
        """Connect to the WebSocket.

        Args:
            auto_subscribe: The server automatically subscribes to all the bound devices
                if False, you need to select the devices to be subscribed
                to through the following async_subscribe
            all_devices: Return all subscribed devices if one device change else return only device
        """

        self._auto_subscribe = auto_subscribe
        self._all_devices = all_devices

        if self.is_connected:
            return

        if not self.session:
            raise WebsocketError("Session not found")

        if not self.devices:
            await self.async_fetch_binding_devices()

        try:
            url = yurl.build(
                scheme=self._scheme, host=self._host, port=self._port, path="/ws/app/v1"
            )
            self.ws = await self.session.ws_connect(url=url)
            logger.debug("WEBSOCKET Connected to a %s Websocket", url)
        except (
            aiohttp.WSServerHandshakeError,
            aiohttp.ClientConnectionError,
            socket.gaierror,
        ) as exception:
            raise ConnectionFailed(
                f"Error occurred while communicating with device on WebSocket at {url}"
            ) from exception

        try:
            await self.async_login(auto_subscribe)
        except WebsocketError as error:
            raise AuthenticationFailed(error) from error

        if auto_subscribe:
            try:
                await self.async_get_devices()
            except WebsocketError as error:
                raise AuthenticationFailed(error) from error

    async def async_login(self, auto_subscribe: bool = True) -> None:
        """Login to websocket."""

        token_data = await self._auth.async_get_token(force=True)

        payload = {
            "cmd": "login_req",
            "data": {
                "appid": APPLICATION_ID,
                "uid": token_data.get("uid"),
                "token": token_data.get("token"),
                "p0_type": "attrs_v4",
                "heartbeat_interval": WS_PING_INTERVAL,
                "auto_subscribe": auto_subscribe,
            },
        }
        await self._send_cmd(payload)
        # Keep a reference: asyncio only keeps weak references to tasks, and
        # the task must be cancelled on disconnect or on a new login.
        self._cancel_heartbeat()
        self._heartbeat_task = asyncio.create_task(self._async_heartbeat())

    def _cancel_heartbeat(self) -> None:
        """Cancel the heartbeat task, unless it is the one running this code."""
        task = self._heartbeat_task
        self._heartbeat_task = None
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def async_listen(self) -> None:
        """Listen for events on the WebSocket."""

        while not self.ws.closed:
            message = await self.ws.receive()

            if message.type == aiohttp.WSMsgType.ERROR:
                raise ConnectionFailed(self.ws.exception())

            if message.type == aiohttp.WSMsgType.BINARY:
                pass

            if message.type == aiohttp.WSMsgType.TEXT:
                try:
                    message_data = message.json()
                    logger.debug("WEBSOCKET <<< %s", message_data)
                    if not isinstance(message_data, dict):
                        logger.warning("Received invalid message: %s", message)
                        continue
                    data = message_data.get("data")
                    cmd = message_data.get("cmd")
                    if isinstance(data, dict) and data and cmd:
                        self.last_invalid_msg = None
                        match cmd:
                            case "login_res":
                                await self._handle_login(data)
                            case "subscribe_res":
                                await self._handle_subscription(data)
                            case "s2c_invalid_msg":
                                await self._handle_invalid_msg(data)
                            case "s2c_noti":
                                await self._handle_notification(
                                    data, message_data.get("req_sn")
                                )
                            case "s2c_binding_changed":
                                await self._handle_binding_change(data)
                            case "s2c_online_status":
                                await self._handle_status_change(data)
                    elif cmd == "pong":
                        await self._hand_pong(message_data)
                    else:
                        logger.warning("Received invalid message: %s", message)
                except json.JSONDecodeError:
                    logger.error("Invalid JSON format for the received message.")

            if message.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.CLOSING,
            ):
                raise WebsocketError("Connection to the WebSocket has been closed")

    async def async_disconnect(self) -> None:
        """Disconnect from the WebSocket of a device."""
        self._cancel_heartbeat()
        if not self.ws or not self.is_connected:
            return

        await self.ws.close()

    async def async_subscribe(self, device_ids: list[str]) -> None:
        """Subscribed to the bound device.

        This API only applies to scenarios where the connect or login parameter auto_subscribe is set to false

        Args:
        ----
            - device_ids : Array of did
        """
        dids = [{"did": did} for did in device_ids]
        payload = {"cmd": "subscribe_req", "data": dids}
        await self._send_cmd(payload)

    async def _hand_pong(self, data: dict[str, Any]) -> None:
        """Handle ping receive."""

    async def _handle_login(self, data: dict[str, Any]) -> None:
        """Handle login response."""
        if data.get("success") is False:
            self.is_logged = False
            raise AuthenticationFailed(data)
        logger.debug("WEBSOCKET Successfully authenticated")
        self.is_logged = True

    async def _handle_subscription(self, data: dict[str, Any]) -> None:
        """Handle the response of subscription."""
        devices = data.get("success")
        if not isinstance(devices, list):
            logger.warning("Received invalid subscription response: %s", data)
            return
        for device in devices:
            if (
                isinstance(device, dict)
                and (did := device.get("did"))
                and did not in self.subscribed_devices
            ):
                self.subscribed_devices.append(did)

    async def _handle_notification(
        self, data: dict[str, Any], req_sn: int | None = None
    ) -> None:
        """Handle a notification receive by client.

        A notification that carries a req_sn must be acknowledged with c2s_ack.
        """
        did = data.get("did")
        if did and req_sn is not None:
            await self._send_cmd({"cmd": "c2s_ack", "res_sn": req_sn, "did": did})
        if did:
            device = self.devices.get(did)
            if device and (attrs := data.get("attrs")):
                device["attrs"] = attrs
                self._last_update[did] = time.monotonic()
                if len(self._callbacks) > 0:
                    if self._all_devices:
                        if self.is_updated:
                            self._run_callbacks(self.devices)
                    else:
                        self._run_callbacks(device)

    async def _handle_invalid_msg(self, data: dict[str, Any]) -> None:
        """Handle a notification receive by client."""
        logger.warning("Received invalid message: %s", data)
        self.last_invalid_msg = data
        if data.get("error_code") in self._FATAL_ERROR_CODES:
            await self.async_disconnect()
            raise WebsocketError(data.get("msg", "Error unknown"))

    async def _handle_binding_change(self, data: dict[str, Any]) -> None:
        """Handle a new binding status."""
        if (did := data.get("did")) and (data.get("bind") is False):
            self.devices.pop(did, None)
        elif did:
            # The bindings response lists the devices: {"devices": [...]}.
            bindings = await self._auth.async_request("bindings")
            for info in (bindings or {}).get("devices", []):
                if info.get("did") == did:
                    self.devices[did] = info
                    break

    async def _handle_status_change(self, data: dict[str, Any]) -> None:
        """Handle a new status."""
        did = data.get("did")
        if (
            did is None
            or (device := self.devices.get(did)) is None
            or "online" not in data
        ):
            return

        # Same key as the `bindings` response, so consumers read one field.
        device["is_online"] = bool(data["online"])
        if len(self._callbacks) > 0:
            if self._all_devices:
                if self.is_updated:
                    self._run_callbacks(self.devices)
            else:
                self._run_callbacks(device)

    async def _send_cmd(self, payload: dict[str, Any]) -> None:
        """Send command to websocket."""
        if not self.ws or not self.is_connected:
            raise WebsocketError("Not connected to a Heatzy WebSocket")

        # Never log the login command: it carries the access token.
        logger.debug(
            "WEBSOCKET >>> %s",
            "<redacted login_req>" if payload.get("cmd") == "login_req" else payload,
        )
        await self.ws.send_json(payload)

    def register_callback(self, callback: Callable[..., None]) -> None:
        """Register a data update callback.

        :param func callback: Takes one function, which should be registered.
        """
        if callback not in self._callbacks:
            self._callbacks.append(callback)

    def unregister_callback(self, callback: Callable[..., None]) -> None:
        """Unregister a data update callback.

        :param func callback: Takes one function, which should be unregistered.
        """
        if callback in self._callbacks:
            self._callbacks.remove(callback)

    def _run_callbacks(self, data: dict[str, Any]) -> None:
        """Schedule a data callbacks."""
        for fn in self._callbacks:
            fn(data)
