"""Tests for the display camera and the touch emulation actions."""

from __future__ import annotations

import asyncio
from io import BytesIO
from pathlib import Path
import re
import time
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from homeassistant.components.camera import async_get_image
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from PIL import Image, ImageDraw
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
import voluptuous as vol

from custom_components.solvis_heating import display
from custom_components.solvis_heating.api import SolvisRemoteClient
from custom_components.solvis_heating.const import DOMAIN
from custom_components.solvis_heating.controller import LAST_ERROR_FILE, reference_name
from custom_components.solvis_heating.exceptions import SolvisConnectionError, SolvisImageError

from .test_api import NONCE, REALM, _md5

CLIENT = "custom_components.solvis_heating.api.SolvisRemoteClient"

# Two invented screens: a start screen with a bar at the top and a menu.
WIDTH, HEIGHT = 240, 128


def _screen(kind: str) -> Image.Image:
    image = Image.new("RGB", (WIDTH, HEIGHT), "white")
    draw = ImageDraw.Draw(image)
    if kind == "home":
        draw.rectangle((0, 0, WIDTH - 1, 15), fill="blue")
        draw.text((10, 40), "HOME", fill="black")
    else:
        draw.rectangle((0, 0, WIDTH - 1, 15), fill="green")
        draw.text((10, 40), "MENU", fill="black")
    return image


def _bmp(kind: str) -> bytes:
    buffer = BytesIO()
    _screen(kind).save(buffer, format="BMP")
    return buffer.getvalue()


# Display helpers


def test_bmp_to_png() -> None:
    """The BMP of the SolvisRemote is converted to PNG."""
    png = display.bmp_to_png(_bmp("home"))
    assert png.startswith(b"\x89PNG")
    with Image.open(BytesIO(png)) as image:
        assert image.size == (WIDTH, HEIGHT)


def test_invalid_image() -> None:
    """Garbage raises SolvisImageError."""
    with pytest.raises(SolvisImageError):
        display.decode(b"<html>busy</html>")


def test_difference() -> None:
    """A region matches its own screen and deviates on another one."""
    home = _screen("home")
    reference = display.crop(home, 0, 0, 60, 30)
    assert display.difference(home, reference, 0, 0) == 0.0
    assert display.difference(_screen("menu"), reference, 0, 0) > 0.4
    # Small deviations stay below the channel threshold.
    tinted = Image.eval(home, lambda value: max(0, value - 10))
    assert display.difference(tinted, reference, 0, 0) == 0.0


def test_region_outside_display() -> None:
    """A region beyond the display edge is rejected."""
    with pytest.raises(SolvisImageError):
        display.crop(_screen("home"), 200, 100, 60, 30)
    with pytest.raises(SolvisImageError):
        display.difference(_screen("home"), Image.new("RGB", (60, 30)), 200, 0)


@pytest.mark.parametrize("value", ["../secret", "/config/x.png", "a b", "x.jpg", ""])
def test_reference_name_rejects_paths(value: str) -> None:
    """Reference names cannot leave the reference folder."""
    with pytest.raises(ValueError):
        reference_name(value)


def test_reference_name() -> None:
    """The extension is added when missing."""
    assert reference_name("home_screen") == "home_screen.png"
    assert reference_name("menu-1.png") == "menu-1.png"


# HTTP client


@pytest.mark.usefixtures("socket_enabled")
async def test_client_display_touch_and_button() -> None:
    """Display, touch (×2 plus release) and keys are sent with digest auth."""
    requests: list[tuple[str, dict[str, str]]] = []
    times: list[float] = []

    async def handler(request: web.Request) -> web.Response:
        header = request.headers.get("Authorization", "")
        if not header.startswith("Digest "):
            return web.Response(
                status=401,
                headers={
                    "WWW-Authenticate": f'Digest realm="{REALM}", nonce="{NONCE}", qop="auth"'
                },
            )
        fields = dict(re.findall(r'(\w+)="?([^",]+)"?', header[7:]))
        ha1 = _md5(f"solvis:{REALM}:solvis")
        ha2 = _md5(f"GET:{fields['uri']}")
        expected = _md5(
            f"{ha1}:{fields['nonce']}:{fields['nc']}:{fields['cnonce']}:{fields['qop']}:{ha2}"
        )
        assert fields["response"] == expected
        requests.append((request.path, dict(request.query)))
        times.append(time.monotonic())
        if request.path == "/display.bmp":
            return web.Response(body=_bmp("home"), content_type="image/bmp")
        return web.Response(text="ok")

    app = web.Application()
    for path in ("/display.bmp", "/Touch.CGI", "/Taster.CGI"):
        app.router.add_get(path, handler)
    server = TestServer(app)
    await server.start_server()
    session = ClientSession()
    client = SolvisRemoteClient(session, f"{server.host}:{server.port}", "solvis", "solvis")
    try:
        bmp = await client.async_get_display()
        async with client.lock:
            await client.async_touch_unlocked(120, 85, hold=0.2)
            await client.async_button_unlocked("back")
            await client.async_button_unlocked("info")
    finally:
        await session.close()
        await server.close()

    assert bmp == _bmp("home")
    assert requests[0] == ("/display.bmp", {})
    assert requests[1] == ("/Touch.CGI", {"x": "240", "y": "170"})
    assert requests[2] == ("/Touch.CGI", {"x": "520", "y": "520"})
    # The finger stays on the display for the hold time before the release.
    assert times[2] - times[1] >= 0.2
    assert requests[3][0] == "/Taster.CGI"
    assert requests[3][1]["taste"] == "links"
    assert requests[3][1]["i"].isdigit()
    assert requests[4][1]["taste"] == "rechts"


# Integration: camera and actions


class FakeRemote:
    """Simulated SolvisRemote: a touch at the menu position opens the menu, back returns."""

    def __init__(self) -> None:
        self.screen = "home"
        self.actions: list[tuple] = []

    async def display(self, *_: object) -> bytes:
        return _bmp(self.screen)

    async def touch(self, x: int, y: int, hold: float = 0.4) -> None:
        self.actions.append(("touch", x, y))
        if (x, y) == (120, 85):
            self.screen = "menu"

    async def button(self, button: str) -> None:
        self.actions.append(("button", button))
        if button == "back":
            self.screen = "home"


@pytest.fixture
def remote() -> FakeRemote:
    """Patch the client's display methods with the simulation."""
    fake = FakeRemote()
    with (
        patch(f"{CLIENT}.async_get_display_unlocked", new=fake.display),
        patch(f"{CLIENT}.async_touch_unlocked", new=fake.touch),
        patch(f"{CLIENT}.async_button_unlocked", new=fake.button),
    ):
        yield fake


@pytest.fixture
async def loaded_entry(
    hass: HomeAssistant, mock_get_data: AsyncMock, config_entry: MockConfigEntry, tmp_path: Path
) -> MockConfigEntry:
    """Set up the integration with references in a temporary folder."""
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    config_entry.runtime_data.display.reference_dir = tmp_path
    return config_entry


def _camera_id(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    return er.async_get(hass).async_get_entity_id("camera", DOMAIN, f"{entry.entry_id}_display")


def _save_reference(path: Path, kind: str) -> None:
    display.save_png(display.crop(_screen(kind), 0, 0, 60, 30), path)


async def test_camera_image(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, remote: FakeRemote
) -> None:
    """The camera delivers the display as PNG."""
    entity_id = _camera_id(hass, loaded_entry)
    assert entity_id == "camera.solvis_remote_display"
    image = await async_get_image(hass, entity_id)
    assert image.content_type == "image/png"
    assert image.content.startswith(b"\x89PNG")


async def test_touch_and_button(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, remote: FakeRemote
) -> None:
    """Touch and key actions reach the client and are logged."""
    events: list[Event] = []
    hass.bus.async_listen("logbook_entry", events.append)

    await hass.services.async_call(DOMAIN, "touch", {"x": 120, "y": 85, "delay": 0}, blocking=True)
    await hass.services.async_call(DOMAIN, "button", {"button": "back", "delay": 0}, blocking=True)
    await hass.async_block_till_done()

    assert remote.actions == [("touch", 120, 85), ("button", "back")]
    assert [event.data["message"] for event in events] == ["tapped at (120, 85)", "pressed back"]
    assert events[0].data["entity_id"] == "camera.solvis_remote_display"


async def test_touch_connection_error(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    """A failed request is reported as error of the action."""
    with (
        patch(f"{CLIENT}.async_touch_unlocked", side_effect=SolvisConnectionError("timeout")),
        pytest.raises(HomeAssistantError, match="timeout"),
    ):
        await hass.services.async_call(DOMAIN, "touch", {"x": 1, "y": 2, "delay": 0}, blocking=True)


async def test_capture_reference(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, remote: FakeRemote, tmp_path: Path
) -> None:
    """A display region is saved as reference."""
    response = await hass.services.async_call(
        DOMAIN,
        "capture_reference",
        {"x": 0, "y": 0, "width": 60, "height": 30, "filename": "home"},
        blocking=True,
        return_response=True,
    )
    assert response["reference"] == "home.png"
    saved = display.load(tmp_path / "home.png")
    assert saved.size == (60, 30)
    assert display.difference(_screen("home"), saved, 0, 0) == 0.0


async def test_capture_reference_rejects_path(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, remote: FakeRemote
) -> None:
    """File names with folders are refused by the schema."""
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            "capture_reference",
            {"x": 0, "y": 0, "width": 6, "height": 3, "filename": "../../configuration"},
            blocking=True,
        )


async def test_run_sequence_success(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, remote: FakeRemote, tmp_path: Path
) -> None:
    """Every step is checked against its reference before it runs."""
    _save_reference(tmp_path / "home.png", "home")
    _save_reference(tmp_path / "menu.png", "menu")
    response = await hass.services.async_call(
        DOMAIN,
        "run_sequence",
        {
            "steps": [
                {"reference": "home", "at": [0, 0], "touch": [120, 85], "delay": 0},
                {"reference": "menu", "at": [0, 0], "button": "back", "delay": 0},
                {"reference": "home", "at": [0, 0]},
            ]
        },
        blocking=True,
        return_response=True,
    )
    assert response == {"success": True, "steps": 3}
    assert remote.actions == [("touch", 120, 85), ("button", "back")]


async def test_run_sequence_mismatch_returns_home(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, remote: FakeRemote, tmp_path: Path
) -> None:
    """On a mismatch the sequence stops, keeps the screen and presses back until home."""
    _save_reference(tmp_path / "home.png", "home")
    remote.screen = "menu"
    with patch("custom_components.solvis_heating.controller.DEFAULT_DELAY", 0):
        response = await hass.services.async_call(
            DOMAIN,
            "run_sequence",
            {
                "steps": [{"reference": "home", "at": [0, 0], "touch": [120, 85]}],
                "home_reference": "home",
                "home_at": [0, 0],
            },
            blocking=True,
            return_response=True,
        )
    assert response["success"] is False
    assert response["failed_step"] == 1
    assert response["reason"] == "display_mismatch"
    assert response["difference"] > 0.01
    assert response["returned_home"] is True
    # No touch happened, exactly one back press brought the start screen.
    assert remote.actions == [("button", "back")]
    assert (tmp_path / LAST_ERROR_FILE).exists()


async def test_run_sequence_without_home_presses_back_five_times(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, remote: FakeRemote, tmp_path: Path
) -> None:
    """Without a start screen reference back is pressed a fixed number of times."""
    _save_reference(tmp_path / "menu.png", "menu")
    with patch("custom_components.solvis_heating.controller.DEFAULT_DELAY", 0):
        response = await hass.services.async_call(
            DOMAIN,
            "run_sequence",
            {"steps": [{"reference": "menu", "at": [0, 0], "touch": [1, 1]}]},
            blocking=True,
            return_response=True,
        )
    assert response["returned_home"] is False
    assert remote.actions == [("button", "back")] * 5


async def test_run_sequence_failure_without_response_raises(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, remote: FakeRemote, tmp_path: Path
) -> None:
    """Called without response_variable, a failed sequence raises an error."""
    _save_reference(tmp_path / "menu.png", "menu")
    with (
        patch("custom_components.solvis_heating.controller.DEFAULT_DELAY", 0),
        pytest.raises(HomeAssistantError, match="step 1"),
    ):
        await hass.services.async_call(
            DOMAIN,
            "run_sequence",
            {"steps": [{"reference": "menu", "at": [0, 0], "touch": [1, 1]}]},
            blocking=True,
        )


async def test_run_sequence_missing_reference_touches_nothing(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, remote: FakeRemote
) -> None:
    """A missing reference file aborts before the first touch."""
    with pytest.raises(HomeAssistantError, match="not found"):
        await hass.services.async_call(
            DOMAIN,
            "run_sequence",
            {"steps": [{"touch": [1, 1]}, {"reference": "nope", "at": [0, 0], "touch": [2, 2]}]},
            blocking=True,
            return_response=True,
        )
    assert remote.actions == []


@pytest.mark.parametrize(
    "steps",
    [
        [{"touch": [1, 1], "button": "back"}],
        [{"reference": "home", "touch": [1, 1]}],
        [{"delay": 1}],
        [],
    ],
)
async def test_run_sequence_invalid_steps(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, steps: list
) -> None:
    """Contradictory or incomplete steps are refused."""
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN, "run_sequence", {"steps": steps}, blocking=True, return_response=True
        )


async def test_action_without_loaded_entry(
    hass: HomeAssistant, loaded_entry: MockConfigEntry
) -> None:
    """An unknown entry ID is refused."""
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "button", {"config_entry_id": "other", "button": "back"}, blocking=True
        )


async def test_polling_waits_for_sequence(
    hass: HomeAssistant,
    loaded_entry: MockConfigEntry,
    remote: FakeRemote,
) -> None:
    """While a sequence runs, the regular poll waits for the lock."""
    client = loaded_entry.runtime_data.client
    order: list[str] = []
    release = asyncio.Event()

    async def slow_touch(_client: object, x: int, y: int, hold: float = 0.4) -> None:
        order.append("touch start")
        await release.wait()
        order.append("touch end")

    async def guarded_poll() -> None:
        async with client.lock:
            order.append("poll")

    with patch(f"{CLIENT}.async_touch_unlocked", new=slow_touch):
        sequence = hass.async_create_task(
            hass.services.async_call(
                DOMAIN,
                "run_sequence",
                {"steps": [{"touch": [1, 1], "delay": 0}]},
                blocking=True,
                return_response=True,
            )
        )
        for _ in range(100):
            if order:
                break
            await asyncio.sleep(0)
        poll = hass.async_create_task(guarded_poll())
        for _ in range(10):
            await asyncio.sleep(0)
        assert order == ["touch start"]
        release.set()
        await sequence
        await poll
    assert order == ["touch start", "touch end", "poll"]


async def test_polling_uses_the_lock(solvis_data) -> None:
    """Reading the values goes through the same lock as the display actions."""
    client = SolvisRemoteClient(AsyncMock(), "192.0.2.1", "solvis", "solvis")
    locked: list[bool] = []

    async def request(*_: object) -> bytes:
        locked.append(client.lock.locked())
        return f"<xml><data>{solvis_data.raw}</data></xml>".encode()

    with patch.object(client, "_async_request", new=request):
        await client.async_get_data()
    assert locked == [True]


async def test_run_sequence_only_if_skips(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, remote: FakeRemote, tmp_path: Path
) -> None:
    """A conditional step only acts when its reference is shown."""
    _save_reference(tmp_path / "home.png", "home")
    _save_reference(tmp_path / "menu.png", "menu")
    response = await hass.services.async_call(
        DOMAIN,
        "run_sequence",
        {
            "steps": [
                # Menu is not shown: skipped, no abort.
                {"only_if": "menu", "only_if_at": [0, 0], "button": "back", "delay": 0},
                # Home is shown: runs.
                {"only_if": "home", "only_if_at": [0, 0], "touch": [120, 85], "delay": 0},
                {"reference": "menu", "at": [0, 0]},
            ]
        },
        blocking=True,
        return_response=True,
    )
    assert response == {"success": True, "steps": 3}
    assert remote.actions == [("touch", 120, 85)]


async def test_only_if_needs_action(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    """only_if without an action is refused."""
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            "run_sequence",
            {"steps": [{"only_if": "home", "only_if_at": [0, 0]}]},
            blocking=True,
            return_response=True,
        )
