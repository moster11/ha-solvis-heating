"""Async client for the SolvisRemote web interface."""

from __future__ import annotations

import asyncio
import random
from typing import Final, Literal
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, DigestAuthMiddleware

from .exceptions import SolvisAuthError, SolvisConnectionError
from .parser import SolvisData, extract_payload, parse_payload

_TIMEOUT = ClientTimeout(total=10)
_PATH_DATA: Final = "/sc2_val.xml"
_PATH_DISPLAY: Final = "/display.bmp?"
_PATH_TOUCH: Final = "/Touch.CGI"
_PATH_BUTTON: Final = "/Taster.CGI"

# The touch interface works on twice the resolution of display.bmp.
TOUCH_SCALE: Final = 2
# A touch outside the screen (image coordinates) releases the finger.
RELEASE_POSITION: Final = (260, 260)
# The SC-2 ignores a touch that is released at once; SolvisSmartHomeServer
# holds a button for 400 ms ("Standard") and 5 s for long presses.
DEFAULT_HOLD: Final = 0.4

type Button = Literal["back", "info"]
# Hardware keys left and right of the display.
BUTTON_KEYS: Final[dict[str, str]] = {"back": "links", "info": "rechts"}


def normalize_host(host: str) -> str:
    """Return host[:port] from user input such as 'http://1.2.3.4/'."""
    host = host.strip()
    parts = urlsplit(host if "//" in host else f"//{host}")
    return (parts.netloc or parts.path).rstrip("/")


class SolvisRemoteClient:
    """Talk to a SolvisRemote: read values, read the display, emulate touches.

    The SolvisRemote handles one request at a time badly, so every access
    goes through ``lock``. Callers that combine several requests (a touch
    followed by reading the display) hold the lock themselves and use the
    ``*_unlocked`` methods.
    """

    def __init__(self, session: ClientSession, host: str, username: str, password: str) -> None:
        """Initialize the client."""
        self._session = session
        self.host = normalize_host(host)
        self._username = username
        self._password = password
        self._auth = DigestAuthMiddleware(username, password)
        self.lock = asyncio.Lock()

    @property
    def url(self) -> str:
        """Base URL of the SolvisRemote."""
        return f"http://{self.host}"

    async def async_get_data(self) -> SolvisData:
        """Fetch and decode the current values."""
        async with self.lock:
            document = await self._async_request(_PATH_DATA)
        return parse_payload(extract_payload(document.decode(errors="replace")))

    async def async_get_display(self) -> bytes:
        """Return the current display as BMP."""
        async with self.lock:
            return await self.async_get_display_unlocked()

    async def async_get_display_unlocked(self) -> bytes:
        """Return the current display as BMP; the caller holds ``lock``."""
        return await self._async_request(_PATH_DISPLAY)

    async def async_touch_unlocked(self, x: int, y: int, hold: float = DEFAULT_HOLD) -> None:
        """Press at image coordinates for ``hold`` seconds; the caller holds ``lock``."""
        await self._async_touch_at(x, y)
        try:
            await asyncio.sleep(hold)
        finally:
            # Never leave the finger on the display, also when cancelled.
            await asyncio.shield(self._async_touch_at(*RELEASE_POSITION))

    async def async_button_unlocked(self, button: Button) -> None:
        """Press a hardware key; the caller holds ``lock``."""
        # The random parameter keeps caches from swallowing repeated presses.
        await self._async_request(
            _PATH_BUTTON,
            {"taste": BUTTON_KEYS[button], "i": str(random.randint(0, 0x7FFFFFFF))},  # noqa: S311
        )

    async def _async_touch_at(self, x: int, y: int) -> None:
        await self._async_request(
            _PATH_TOUCH, {"x": str(x * TOUCH_SCALE), "y": str(y * TOUCH_SCALE)}
        )

    async def _async_request(self, path: str, params: dict[str, str] | None = None) -> bytes:
        """Send a GET request and return the body.

        A rejected request is retried once with a fresh digest state, since
        the SolvisRemote sometimes answers 401 to a valid but stale nonce.
        """
        try:
            return await self._async_fetch(path, params)
        except SolvisAuthError:
            self._auth = DigestAuthMiddleware(self._username, self._password)
            return await self._async_fetch(path, params)

    async def _async_fetch(self, path: str, params: dict[str, str] | None) -> bytes:
        try:
            async with self._session.get(
                f"{self.url}{path}",
                params=params,
                middlewares=(self._auth,),
                timeout=_TIMEOUT,
            ) as response:
                if response.status in (401, 403):
                    raise SolvisAuthError(f"authentication failed ({response.status})")
                if response.status != 200:
                    raise SolvisConnectionError(f"unexpected HTTP status {response.status}")
                return await response.read()
        except (ClientError, TimeoutError) as err:
            raise SolvisConnectionError(str(err) or type(err).__name__) from err
