"""Preset writes must start from the controller's current list, not HA's cache."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from test_rest_pacing import no_network as no_network

from custom_components.tcx_direct import api


def presets(pool, waterfall):
    return [
        {"name": "Pool Filtration", "speed": pool, "app": "BD1_F", "ar": 1},
        {"name": "Spa Filtration", "speed": 2525, "app": "BD2_F", "ar": 2},
        {"name": "Waterfall", "speed": waterfall, "app": "WF", "ar": 3},
    ]


class Controller:
    """Answer the real receive loop from controller state that HA has not seen."""

    def __init__(self, speed_list, *, answers=True):
        self.speed_list = speed_list
        self.answers = answers
        self.closed = False
        self.frames = []
        self.queue = asyncio.Queue()

    def _push(self, service, reported):
        data = {"service": service, "payload": {"state": {"reported": reported}}}
        self.queue.put_nowait(
            SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(data), extra=None)
        )

    async def send_json(self, frame):
        self.frames.append(frame)
        if frame["service"] == "Authorization":
            if self.answers:
                self._push("Authorization", {"ecm0": {"spdList": self.speed_list}})
            return
        self.speed_list = frame["payload"]["state"]["desired"]["ecm0"]["spdList"]
        self._push("StateStreamer", {"ecm0": {"spdList": self.speed_list}})

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.queue.get()

    async def close(self, **_kwargs):
        self.closed = True

    @property
    def writes(self):
        return [
            frame["payload"]["state"]["desired"]
            for frame in self.frames
            if frame["service"] == "StateController"
        ]


def run_preset(monkeypatch, controller_list, *, rpm=2600, answers=True, shadow=None):
    """Hold a cached Waterfall value of 2850 while the controller has its own list."""

    async def run():
        monkeypatch.setattr(api, "SPEED_PRESET_SNAPSHOT_TIMEOUT", 0.05)
        monkeypatch.setattr(api, "BOOTSTRAP_SUBSCRIBE_ATTEMPTS", 1)
        client = api.TCXClient(object(), "user@example.com", "password", "device")
        client.user_id = "12345"
        client.reported = {
            "systemMode": 1,
            "filt0": {"et": "F_CTRL", "app": "FILT", "minSpd": 600, "maxSpd": 3450},
            "ecm0": {"minSpd": 600, "maxSpd": 3450, "spdList": presets(1200, 2850)},
        }
        client.async_get_shadow = shadow or AsyncMock(side_effect=AssertionError("No REST read"))
        controller = Controller(controller_list, answers=answers)
        client._open_websocket = AsyncMock(return_value=controller)
        supervisor = asyncio.create_task(client._socket_supervisor())
        error = None
        try:
            async with asyncio.timeout(2):
                while not client.websocket_connected:
                    await asyncio.sleep(0)
                try:
                    await client.async_set_pool_filtration_preset(rpm)
                except api.TCXError as err:
                    error = err
        finally:
            supervisor.cancel()
            await asyncio.gather(supervisor, return_exceptions=True)
        return client, controller, error

    return asyncio.run(run())


def test_app_waterfall_edit_missed_by_ha_is_preserved(monkeypatch) -> None:
    client, controller, error = run_preset(monkeypatch, presets(1200, 2600))
    assert error is None
    assert controller.writes == [{"ecm0": {"spdList": presets(2600, 2600)}}]
    assert client.control_success_counts["pool filtration preset"] == 1


def test_no_write_when_controller_already_has_requested_speed(monkeypatch) -> None:
    _client, controller, error = run_preset(monkeypatch, presets(2600, 2600))
    assert error is None
    assert controller.writes == []


def test_rest_supplies_current_list_when_websocket_is_silent(monkeypatch) -> None:
    shadow = AsyncMock(
        return_value={"state": {"reported": {"ecm0": {"spdList": presets(1200, 2600)}}}}
    )
    _client, controller, error = run_preset(
        monkeypatch, presets(1200, 2600), answers=False, shadow=shadow
    )
    assert error is None
    shadow.assert_awaited_once()
    assert controller.writes == [{"ecm0": {"spdList": presets(2600, 2600)}}]


@pytest.mark.parametrize(
    "shadow",
    [
        AsyncMock(side_effect=api.TCXShadowDeferred(60)),
        AsyncMock(return_value={"state": {"reported": {"ecm0": {"st": 1}}}}),
    ],
)
def test_nothing_is_written_without_a_current_list(monkeypatch, shadow) -> None:
    client, controller, error = run_preset(
        monkeypatch, presets(1200, 2600), answers=False, shadow=shadow
    )
    assert isinstance(error, api.TCXConnectionError)
    assert "no preset was changed" in str(error)
    assert controller.writes == []
    assert client.control_command_count == 0
