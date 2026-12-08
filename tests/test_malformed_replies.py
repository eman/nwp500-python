"""A malformed reply from the cloud raises the library's own errors.

Each API method documents ``APIError``, and each auth call
``AuthenticationError`` or one of its subclasses. A reply that is not
JSON, not a JSON object, or whose ``data`` is the wrong shape raises
those, not the ``AttributeError``, ``TypeError`` or ``ValidationError``
its parsing would. An MQTT message that is not a JSON object is dropped.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nwp500 import auth as auth_module
from nwp500.api_client import NavienAPIClient, get_app_version
from nwp500.auth import AuthTokens, NavienAuthClient
from nwp500.exceptions import APIError, AuthenticationError, TokenRefreshError
from nwp500.mqtt.subscriptions import MqttSubscriptionManager

NOT_JSON = json.JSONDecodeError("Expecting value", "<html>", 0)
NOT_AN_OBJECT: list[Any] = [[], None, "x", 1]


def _session(reply: Any) -> MagicMock:
    response = MagicMock(status=200, ok=True)
    if isinstance(reply, Exception):
        response.json = AsyncMock(side_effect=reply)
    else:
        response.json = AsyncMock(return_value=reply)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock(closed=False)
    session.request = MagicMock(return_value=context)
    session.post = MagicMock(return_value=context)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


def _api(reply: Any) -> NavienAPIClient:
    auth = MagicMock()
    auth.session = _session(reply)
    auth.is_authenticated = True
    auth.ensure_valid_token = AsyncMock()
    auth.get_auth_headers = MagicMock(return_value={})
    auth.user_email = "user@example.com"
    return NavienAPIClient(auth_client=auth)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [NOT_JSON, *NOT_AN_OBJECT])
async def test_api_reply_not_a_json_object(reply: Any) -> None:
    with pytest.raises(APIError, match="Invalid response format"):
        await _api(reply).list_devices()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "data"),
    [
        ("list_devices", "x"),
        ("list_devices", [1]),
        # Empty but not a list: not read as no devices.
        ("list_devices", {}),
        ("list_devices", ""),
        ("list_simple_devices", 5),
        ("list_simple_devices", False),
        ("get_user_profile", "x"),
        ("get_user_profile", ""),
        ("get_push_settings", "x"),
        ("get_display_preferences", {"a": 1}),
    ],
)
async def test_api_data_of_the_wrong_shape(method: str, data: Any) -> None:
    api = _api({"code": 200, "data": data})
    args = {
        "list_devices": (),
        "list_simple_devices": (),
        "get_user_profile": (),
        "get_push_settings": ("aabbccddeeff",),
        "get_display_preferences": ("aabbccddeeff", "x"),
    }[method]
    with pytest.raises(APIError, match="Invalid response format from /"):
        await getattr(api, method)(*args)


@pytest.mark.asyncio
@pytest.mark.parametrize("firmwares", [3, {}, ""])
async def test_api_data_of_the_wrong_shape_with_arguments(
    firmwares: Any,
) -> None:
    api = _api({"code": 200, "data": {"firmwares": firmwares}})
    with pytest.raises(APIError, match="/device/firmware/info"):
        await api.get_firmware_info("aabbccddeeff")


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [{"code": 200}, {"code": 200, "data": None}])
async def test_api_no_data_is_an_empty_result(reply: dict[str, Any]) -> None:
    api = _api(reply)
    assert await api.list_devices() == []
    assert await api.list_simple_devices() == []
    assert await api.get_firmware_info("aabbccddeeff") == []
    assert await api.get_display_preferences("aabbccddeeff", "x") == []


@pytest.mark.asyncio
async def test_app_version_with_a_bad_field() -> None:
    reply = {"code": 200, "data": {"appVersion": ["not", "a", "string"]}}
    with pytest.raises(APIError, match="/app/version"):
        await get_app_version(session=_session(reply))


def _auth(reply: Any) -> NavienAuthClient:
    auth = NavienAuthClient("user@example.com", "password")
    auth._session = _session(reply)
    tokens = AuthTokens(
        access_token="a",
        refresh_token="r",
        access_key_id="k",
        secret_key="s",
        session_token="t",
    )
    auth._auth_response = MagicMock(tokens=tokens)
    return auth


def _sign_in(auth: NavienAuthClient) -> Awaitable[Any]:
    return auth.sign_in("user@example.com", "password")


def _refresh_token(auth: NavienAuthClient) -> Awaitable[Any]:
    return auth.refresh_token("r")


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [NOT_JSON, *NOT_AN_OBJECT])
@pytest.mark.parametrize(
    "call",
    [
        _sign_in,
        _refresh_token,
        NavienAuthClient.refresh_session,
        NavienAuthClient.secured_sign_in,
    ],
    ids=["sign_in", "refresh_token", "refresh_session", "secured_sign_in"],
)
async def test_auth_reply_not_a_json_object(
    reply: Any, call: Callable[[NavienAuthClient], Awaitable[Any]]
) -> None:
    with pytest.raises(AuthenticationError, match="Invalid response format"):
        await call(_auth(reply))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply", [NOT_JSON, *NOT_AN_OBJECT, {"code": 200, "data": "x"}]
)
async def test_refresh_access_token_malformed_reply(reply: Any) -> None:
    with (
        patch.object(
            auth_module.aiohttp, "ClientSession", return_value=_session(reply)
        ),
        pytest.raises(TokenRefreshError, match="Invalid response format"),
    ):
        await auth_module.refresh_access_token("r")


@pytest.mark.parametrize("payload", [b"1", b"[]", b'"s"', b"null", b"true"])
@pytest.mark.parametrize("resumed", [None, 1_794_728_122.8])
def test_mqtt_message_not_a_json_object_is_dropped(
    payload: bytes, resumed: float | None
) -> None:
    def schedule(coro: Any) -> None:
        coro.close()

    manager = MqttSubscriptionManager(
        connection=MagicMock(),
        client_id="navien-client-1",
        event_emitter=MagicMock(),
        schedule_coroutine=schedule,
        resumed_session_at=lambda: resumed,
    )
    got: list[Any] = []
    manager._message_handlers["cmd/52/navilink-04786332fca0/#"] = [
        lambda topic, message: got.append(message)
    ]
    for tail in ("st", "res/ctrl-fail"):
        topic = f"cmd/52/navilink-04786332fca0/{tail}"
        asyncio.run(manager._dispatch_message(topic, payload))
    assert got == []
