"""Authentication class."""

from __future__ import annotations

import asyncio
from json import JSONDecodeError
import logging
import socket
from time import time
from typing import Any

from aiohttp import ClientError, ClientResponseError, ClientSession
from yarl import URL

from .const import APPLICATION_ID, RETRY, URL_PATH
from .exception import (
    AuthenticationFailed,
    CommandFailed,
    HttpRequestFailed,
    RetrieveFailed,
    TimeoutExceededError,
    UnexpectedResponse,
)

logger = logging.getLogger(__name__)


class Auth:
    """Class to make authenticated requests."""

    def __init__(
        self,
        session: ClientSession | None,
        username: str,
        password: str,
        timeout: int,
        host: str,
        use_tls: bool = True,
    ):
        """Initialize the auth."""
        self._session = session or ClientSession()
        self._username = username
        self._password = password
        self._access_token: str | None = None
        self._expire_at: float = time()
        self._timeout: int = timeout
        self._retry = RETRY
        self._host = host
        self._scheme = "https" if use_tls else "http"

    async def async_request(self, path: str, method: str = "get", **kwargs: Any) -> Any:
        """Make a request."""
        kwargs.setdefault("headers", {})
        kwargs["headers"].update({"X-Gizwits-Application-Id": APPLICATION_ID})

        if path != "login":
            await self.async_get_token()
            kwargs["headers"].update({"X-Gizwits-User-Token": self._access_token})

        # Count the retries per call: a failed command must not use up the
        # retries of the next ones.
        retries_left = self._retry
        while True:
            try:
                async with asyncio.timeout(self._timeout):
                    url = URL.build(
                        scheme=self._scheme, host=self._host, path=f"{URL_PATH}/{path}"
                    )
                    # Never log the body here: the login body carries the
                    # password. Callers log the bodies that are safe to show.
                    logger.debug("Request: %s (%s)", path, method)
                    response = await self._session.request(method, url, **kwargs)
                    response.raise_for_status()
                break
            except ClientResponseError as error:
                if method == "get":
                    raise RetrieveFailed(
                        f"{path} not retrieved ({error.status})"
                    ) from error
                if path == "login":
                    raise AuthenticationFailed(
                        f"{error.message} ({error.status})"
                    ) from error
                if (
                    method == "post"
                    and error.status in (400, 500, 502)
                    and retries_left > 0
                ):
                    retries_left -= 1
                    await asyncio.sleep(3)
                    continue
                raise CommandFailed(
                    f"Cmd failed {path} with {kwargs.get('json')} ({error.status} {error.message})"
                ) from error
            # CancelledError is not caught: a cancelled task must stop.
            except TimeoutError as error:
                raise TimeoutExceededError(
                    "Timeout occurred while connecting to Heatzy."
                ) from error
            except (ClientError, socket.gaierror) as error:
                raise HttpRequestFailed(
                    "Error occurred while communicating with Heatzy."
                ) from error

        json_response: dict[str, Any] = {}
        try:
            if response.status != 204:
                json_response = await response.json(content_type=None)
        except JSONDecodeError as error:
            raise UnexpectedResponse(f"Error while decoding Json ({error})") from error

        # Never log the login response: it carries the access token.
        logger.debug("RESPONSE: %s", "<redacted>" if path == "login" else json_response)

        return json_response

    async def async_get_token(self, force: bool = False) -> Any:
        """Get Token authentication."""
        if force or self._expire_at < time():
            payload = {"username": self._username, "password": self._password}
            token = await self.async_request("login", "post", json=payload)
            access_token = token.get("token")
            expire_at = token.get("expire_at")
            if (
                not isinstance(access_token, str)
                or not access_token
                or not isinstance(expire_at, int | float)
                or isinstance(expire_at, bool)
            ):
                raise UnexpectedResponse("Login response without token or expiry")
            self._expire_at = expire_at
            self._access_token = access_token

            return token
