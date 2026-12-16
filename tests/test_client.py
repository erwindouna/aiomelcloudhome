"""Additional tests to increase coverage for the MELCloudHome client and auth."""

import json
import logging
import socket
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aresponses import ResponsesMockServer

from aiomelcloudhome import MELCloudHome, MelCloudHomeAuthenticationError, MelCloudHomeConnectionError, MelCloudHomeTimeoutError
from aiomelcloudhome.aiomelcloudhome import _RETRY_ATTEMPTS
from aiomelcloudhome.auth import AbstractAuth, MelCloudHomeAuth, _generate_pkce_pair
from aiomelcloudhome.models.ata import ATAUnit
from aiomelcloudhome.models.atw import ATWUnit, ATWZoneMode
from tests import load_fixture


async def test_client_creates_own_session() -> None:
    """Test that the client creates and closes its own session when none is provided."""
    with patch("aiomelcloudhome.aiomelcloudhome.MelCloudHomeAuth") as mock_auth_class:
        mock_auth = MagicMock()
        mock_auth.authenticate = AsyncMock()
        mock_auth.access_token = "tok"
        mock_auth.ensure_valid_token = AsyncMock()
        mock_auth.close = AsyncMock()
        mock_auth_class.return_value = mock_auth

        client = MELCloudHome(username="u@example.com", password="p")
        async with client as c:
            assert c._session is not None
            assert c._close_session is True


async def test_client_uses_provided_session() -> None:
    """Test that the client reuses a provided session and does not close it."""
    with patch("aiomelcloudhome.aiomelcloudhome.MelCloudHomeAuth") as mock_auth_class:
        mock_auth = MagicMock()
        mock_auth.authenticate = AsyncMock()
        mock_auth.access_token = "tok"
        mock_auth.close = AsyncMock()
        mock_auth_class.return_value = mock_auth

        async with aiohttp.ClientSession() as session:
            client = MELCloudHome(username="u@example.com", password="p", session=session)
            async with client as c:
                assert c._close_session is False
                assert c._session is session


class _InjectedAuth(AbstractAuth):
    """Simple injected auth provider for constructor and request tests."""

    def __init__(self, token: str) -> None:
        """Initialize injected auth with a fixed token."""
        self._token = token

    async def async_get_access_token(self) -> str:
        """Return the fixed access token."""
        return self._token

    async def close(self) -> None:
        """Close resources owned by this auth implementation."""


async def test_client_uses_injected_auth(aresponses: ResponsesMockServer) -> None:
    """Test that a custom auth provider can be injected into the client."""
    aresponses.add(
        "mobile.bff.melcloudhome.com",
        "/context",
        "GET",
        aresponses.Response(status=200, text=json.dumps({"buildings": [], "guestBuildings": []}), headers={"Content-Type": "application/json"}),
    )

    async with aiohttp.ClientSession() as session:
        client = MELCloudHome(auth=_InjectedAuth("injected_token"), session=session)
        ctx = await client.get_context()
        assert ctx.buildings == []


async def test_client_requires_auth_strategy() -> None:
    """Test that constructor enforces at least one auth strategy."""
    async with aiohttp.ClientSession() as session:
        with pytest.raises(ValueError, match="Provide auth"):
            MELCloudHome(session=session)


@pytest.mark.parametrize(
    ("request_side_effect", "expected_exception"),
    [
        (aiohttp.ClientConnectionError("connection refused"), MelCloudHomeConnectionError),
        (aiohttp.ServerTimeoutError(), MelCloudHomeTimeoutError),
        (socket.gaierror("DNS lookup failed"), MelCloudHomeConnectionError),
    ],
)
async def test_request_error_wrapping(
    melcloudhome_client: MELCloudHome,
    request_side_effect: Exception,
    expected_exception: type[Exception],
) -> None:
    """Test that low-level request failures are retried and then mapped to client-level exceptions."""
    with patch("asyncio.sleep", AsyncMock()), patch.object(melcloudhome_client._session, "request", side_effect=request_side_effect) as mock_request:
        with pytest.raises(expected_exception):
            await melcloudhome_client.get_context()
        assert mock_request.call_count == _RETRY_ATTEMPTS


async def test_request_retries_transient_errors_then_succeeds(aresponses: ResponsesMockServer, melcloudhome_client: MELCloudHome) -> None:
    """Test that a transient connection error is retried and a subsequent success is returned."""
    aresponses.add(
        "mobile.bff.melcloudhome.com",
        "/context",
        "GET",
        aresponses.Response(status=200, text=json.dumps({"buildings": [], "guestBuildings": []}), headers={"Content-Type": "application/json"}),
    )

    real_request = aiohttp.ClientSession.request
    call_count = 0

    def flaky_request(session: aiohttp.ClientSession, *args: Any, **kwargs: Any) -> Any:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise aiohttp.ClientConnectionError("connection refused")
        return real_request(session, *args, **kwargs)

    with patch("asyncio.sleep", AsyncMock()), patch.object(aiohttp.ClientSession, "request", flaky_request):
        ctx = await melcloudhome_client.get_context()

    assert ctx.buildings == []
    assert call_count == 2


@pytest.mark.parametrize(
    ("method", "expected_calls", "expected_logs"),
    [
        ("GET", _RETRY_ATTEMPTS, 0),
        ("PUT", 1, 1),
        ("POST", 1, 1),
    ],
)
async def test_only_get_requests_are_retried(
    caplog: pytest.LogCaptureFixture,
    melcloudhome_client: MELCloudHome,
    method: str,
    expected_calls: int,
    expected_logs: int,
) -> None:
    """Only GET requests are retried; control commands are sent once."""
    caplog.set_level(logging.DEBUG)
    with (
        patch("asyncio.sleep", AsyncMock()),
        patch.object(melcloudhome_client._session, "request", side_effect=aiohttp.ServerTimeoutError()) as mock_request,
        pytest.raises(MelCloudHomeTimeoutError),
    ):
        await melcloudhome_client._request("/monitor/ataunit/u1", method=method)

    assert mock_request.call_count == expected_calls
    assert (
        caplog.text.count(f"Not retrying {method} https://mobile.bff.melcloudhome.com/monitor/ataunit/u1, only GET requests are retried")
        == expected_logs
    )


async def test_get_outdoor_temperature_no_matching_dataset(aresponses: ResponsesMockServer, melcloudhome_client: MELCloudHome) -> None:
    """Test that get_outdoor_temperature returns None when no outdoor dataset is present."""
    import json

    data = [{"datasets": [{"label": "ROOM_TEMPERATURE", "data": [{"x": "2026-01-14", "y": 21}]}]}]
    aresponses.add(
        "mobile.bff.melcloudhome.com",
        "/report/v1/trendsummary",
        "GET",
        aresponses.Response(status=200, text=json.dumps(data), headers={"Content-Type": "application/json"}),
    )

    temp = await melcloudhome_client.get_outdoor_temperature("unit-1")
    assert temp is None


async def test_get_outdoor_temperature_empty_data(aresponses: ResponsesMockServer, melcloudhome_client: MELCloudHome) -> None:
    """Test that get_outdoor_temperature returns None when outdoor dataset has no data points."""
    import json

    data = [{"datasets": [{"label": "OUTDOOR_TEMPERATURE", "data": []}]}]
    aresponses.add(
        "mobile.bff.melcloudhome.com",
        "/report/v1/trendsummary",
        "GET",
        aresponses.Response(status=200, text=json.dumps(data), headers={"Content-Type": "application/json"}),
    )

    temp = await melcloudhome_client.get_outdoor_temperature("unit-1")
    assert temp is None


async def test_get_energy_telemetry_empty_measure_data(aresponses: ResponsesMockServer, melcloudhome_client: MELCloudHome) -> None:
    """Test that get_energy_telemetry returns [] when measureData is empty."""
    import json

    aresponses.add(
        "mobile.bff.melcloudhome.com",
        "/telemetry/telemetry/energy/unit-1",
        "GET",
        aresponses.Response(status=200, text=json.dumps({"measureData": []}), headers={"Content-Type": "application/json"}),
    )

    values = await melcloudhome_client.get_energy_telemetry("unit-1", from_dt=datetime(2026, 1, 14), to_dt=datetime(2026, 1, 14, 23))
    assert values == []


async def test_get_actual_telemetry_empty_measure_data(aresponses: ResponsesMockServer, melcloudhome_client: MELCloudHome) -> None:
    """Test that get_actual_telemetry returns [] when measureData is empty."""
    import json

    aresponses.add(
        "mobile.bff.melcloudhome.com",
        "/telemetry/telemetry/actual/unit-1",
        "GET",
        aresponses.Response(status=200, text=json.dumps({"measureData": []}), headers={"Content-Type": "application/json"}),
    )

    values = await melcloudhome_client.get_actual_telemetry(
        "unit-1", measure="flow_temperature", from_dt=datetime(2026, 1, 14), to_dt=datetime(2026, 1, 14, 23)
    )
    assert values == []


async def test_get_actual_telemetry_not_modified(aresponses: ResponsesMockServer, melcloudhome_client: MELCloudHome) -> None:
    """Test that get_actual_telemetry returns [] on 304 Not Modified."""
    aresponses.add(
        "mobile.bff.melcloudhome.com",
        "/telemetry/telemetry/actual/unit-1",
        "GET",
        aresponses.Response(status=304, text=""),
    )

    values = await melcloudhome_client.get_actual_telemetry(
        "unit-1", measure="flow_temperature", from_dt=datetime(2026, 1, 14), to_dt=datetime(2026, 1, 14, 23)
    )
    assert values == []


def test_ata_unit_invalid_float_value() -> None:
    """Test that invalid float values in settings are treated as None."""
    raw = {
        "id": "unit-x",
        "givenDisplayName": "Test",
        "settings": [{"name": "SetTemperature", "value": "not_a_number"}],
    }
    unit = ATAUnit.model_validate(raw)
    assert unit.set_temperature is None


def test_ata_unit_unknown_operation_mode() -> None:
    """Test that an unknown operation mode in settings does not crash."""
    raw = {
        "id": "unit-x",
        "givenDisplayName": "Test",
        "settings": [{"name": "OperationMode", "value": "Auto"}],
    }
    unit = ATAUnit.model_validate(raw)
    assert unit.operation_mode is None


def test_atw_unit_unknown_zone_mode_returns_none() -> None:
    """Test that an unknown zone mode is gracefully handled as None."""
    raw = {
        "id": "unit-atw",
        "givenDisplayName": "Test ATW",
        "settings": [{"name": "OperationModeZone1", "value": "UnknownMode"}],
    }
    unit = ATWUnit.model_validate(raw)
    assert unit.operation_mode_zone1 is None


def test_atw_unit_has_zone2_false_variants() -> None:
    """Test that HasZone2=0 and HasZone2=False both result in has_zone2=False."""
    for false_val in ("0", "False", "false"):
        raw = {
            "id": "unit-atw",
            "givenDisplayName": "Test",
            "settings": [{"name": "HasZone2", "value": false_val}],
        }
        unit = ATWUnit.model_validate(raw)
        assert unit.has_zone2 is False, f"Expected False for HasZone2={false_val!r}"


def test_atw_unit_has_zone2_true() -> None:
    """Test that HasZone2=True results in has_zone2=True."""
    raw = {
        "id": "unit-atw",
        "givenDisplayName": "Test",
        "settings": [{"name": "HasZone2", "value": "True"}],
    }
    unit = ATWUnit.model_validate(raw)
    assert unit.has_zone2 is True


def test_atw_unit_zone2_fields_parsed() -> None:
    """Test that Zone 2 temperature fields are parsed when present."""
    raw = {
        "id": "unit-atw",
        "givenDisplayName": "Heat Pump",
        "settings": [
            {"name": "HasZone2", "value": "True"},
            {"name": "OperationModeZone2", "value": "HeatFlowTemperature"},
            {"name": "SetTemperatureZone2", "value": "19"},
            {"name": "RoomTemperatureZone2", "value": "18"},
        ],
    }
    unit = ATWUnit.model_validate(raw)
    assert unit.has_zone2 is True
    assert unit.operation_mode_zone2 == ATWZoneMode.HEAT_FLOW_TEMPERATURE
    assert unit.set_temperature_zone2 == 19.0
    assert unit.room_temperature_zone2 == 18.0


def _make_mock_response(status: int, json_data: dict[str, object] | None = None) -> tuple[MagicMock, MagicMock]:
    """Create a properly set up aiohttp mock response context manager."""
    mock_resp = MagicMock()
    mock_resp.status = status
    if status >= 400:
        mock_resp.raise_for_status.side_effect = aiohttp.ClientResponseError(None, (), status=status)  # type: ignore[arg-type]
    else:
        mock_resp.raise_for_status.return_value = None
    if json_data is not None:
        mock_resp.json = AsyncMock(return_value=json_data)
    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_cm.__aexit__ = AsyncMock(return_value=False)
    return mock_resp, mock_cm


async def test_auth_exchange_code_raises_on_error() -> None:
    """Test that _exchange_code raises MelCloudHomeAuthenticationError on HTTP error."""
    async with aiohttp.ClientSession() as session:
        auth = MelCloudHomeAuth(username="u", password="p", session=session)
        _, mock_cm = _make_mock_response(400)
        with patch.object(session, "post", return_value=mock_cm), pytest.raises(MelCloudHomeAuthenticationError):
            await auth._exchange_code("code", "verifier")


async def test_auth_refresh_raises_on_non_400_error() -> None:
    """Test that refresh() raises MelCloudHomeAuthenticationError on a non-400 client error."""
    async with aiohttp.ClientSession() as session:
        auth = MelCloudHomeAuth(username="u", password="p", session=session)
        auth._refresh_token = "some_refresh_token"
        _, mock_cm = _make_mock_response(401)
        with patch.object(session, "post", return_value=mock_cm), pytest.raises(MelCloudHomeAuthenticationError):
            await auth.refresh()


async def test_auth_refresh_falls_back_on_400() -> None:
    """Test that refresh() falls back to authenticate() when server returns 400."""
    async with aiohttp.ClientSession() as session:
        auth = MelCloudHomeAuth(username="u", password="p", session=session)
        auth._refresh_token = "expired_refresh"
        _, mock_cm = _make_mock_response(400)

        with patch.object(session, "post", return_value=mock_cm), patch.object(MelCloudHomeAuth, "authenticate", new_callable=AsyncMock) as mock_auth:
            await auth.refresh()
            mock_auth.assert_called_once()


async def test_auth_exchange_code_stores_tokens() -> None:
    """Test that _exchange_code stores the returned tokens."""
    async with aiohttp.ClientSession() as session:
        auth = MelCloudHomeAuth(username="u", password="p", session=session)
        _, mock_cm = _make_mock_response(200, {"access_token": "acc", "refresh_token": "ref", "expires_in": 3600})
        with patch.object(session, "post", return_value=mock_cm):
            await auth._exchange_code("code", "verifier")
        assert auth.access_token == "acc"


def test_generate_pkce_pair_returns_valid_pair() -> None:
    """Test that _generate_pkce_pair returns a verifier and a SHA256 challenge."""
    import base64
    import hashlib

    verifier, challenge = _generate_pkce_pair()

    assert len(verifier) > 0
    assert len(challenge) > 0
    expected_challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == expected_challenge


def test_generate_pkce_pair_returns_different_pairs() -> None:
    """Test that each call to _generate_pkce_pair returns a unique pair."""
    v1, c1 = _generate_pkce_pair()
    v2, c2 = _generate_pkce_pair()
    assert v1 != v2
    assert c1 != c2


async def test_auth_refresh_success_stores_tokens() -> None:
    """Test that a successful token refresh stores the new tokens."""
    async with aiohttp.ClientSession() as session:
        auth = MelCloudHomeAuth(username="u", password="p", session=session)
        auth._refresh_token = "valid_refresh_token"

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.raise_for_status.return_value = None
        mock_resp.json = AsyncMock(return_value={"access_token": "new_access", "refresh_token": "new_refresh", "expires_in": 3600})
        mock_cm = MagicMock()
        mock_cm.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_cm.__aexit__ = AsyncMock(return_value=False)

        with patch.object(session, "post", return_value=mock_cm):
            await auth.refresh()

        assert auth.access_token == "new_access"


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(
            [
                {
                    "datasets": [
                        {"label": "OUTDOOR_TEMPERATURE", "data": [{"x": "2026-12-01T06:30:00", "y": 4.3}, {"x": "2026-12-01T08:48:13", "y": 4.7}]}
                    ]
                }
            ],
            id="camel_case",
        ),
        pytest.param(
            [
                {
                    "ReportPeriod": 1,
                    "Datasets": [
                        {
                            "Id": "outside_temperature",
                            "Label": "REPORT.TREND_SUMMARY_REPORT.DATASET.LABELS.OUTDOOR_TEMPERATURE",
                            "Data": [{"X": "2026-12-01T06:30:00", "Y": 4.3}, {"X": "2026-12-01T08:48:13.6048673", "Y": 4.7}],
                        }
                    ],
                }
            ],
            id="pascal_case",
        ),
        pytest.param(
            [
                {
                    "Datasets": [
                        {"label": "OUTDOOR_TEMPERATURE", "Data": [{"x": "2026-12-01T06:30:00", "Y": 4.3}, {"X": "2026-12-01T08:48:13", "y": 4.7}]}
                    ]
                }
            ],
            id="mixed_case",
        ),
    ],
)
async def test_get_outdoor_temperature_key_casing(
    aresponses: ResponsesMockServer, melcloudhome_client: MELCloudHome, data: list[dict[str, Any]]
) -> None:
    """Test that the trend summary is parsed regardless of the key casing."""
    aresponses.add(
        "mobile.bff.melcloudhome.com",
        "/report/v1/trendsummary",
        "GET",
        aresponses.Response(status=200, text=json.dumps(data), headers={"Content-Type": "application/json"}),
    )
    assert await melcloudhome_client.get_outdoor_temperature("unit-1") == 4.7


@pytest.mark.parametrize(
    "data",
    [
        pytest.param([{"datasets": None}], id="null_datasets"),
        pytest.param([{"Datasets": [{"Label": "OUTDOOR_TEMPERATURE", "Data": None}]}], id="null_data"),
        pytest.param([{"Datasets": [{"Label": "OUTDOOR_TEMPERATURE", "Data": [{"X": "2026-12-01T08:48:13"}]}]}], id="missing_y"),
    ],
)
async def test_get_outdoor_temperature_no_value(
    aresponses: ResponsesMockServer, melcloudhome_client: MELCloudHome, data: list[dict[str, Any]]
) -> None:
    """Test that get_outdoor_temperature returns None when the dataset holds no usable value."""
    aresponses.add(
        "mobile.bff.melcloudhome.com",
        "/report/v1/trendsummary",
        "GET",
        aresponses.Response(status=200, text=json.dumps(data), headers={"Content-Type": "application/json"}),
    )
    assert await melcloudhome_client.get_outdoor_temperature("unit-1") is None


async def test_get_outdoor_temperature_malformed_data(aresponses: ResponsesMockServer, melcloudhome_client: MELCloudHome) -> None:
    """Test that get_outdoor_temperature returns None when the response is malformed."""
    aresponses.add(
        "mobile.bff.melcloudhome.com",
        "/report/v1/trendsummary",
        "GET",
        aresponses.Response(
            status=200,
            text=json.dumps([{"datasets": [{"label": "OUTDOOR_TEMPERATURE", "data": [{"x": "2026-01-14", "y": "not_a_number"}]}]}]),
            headers={"Content-Type": "application/json"},
        ),
    )
    temp = await melcloudhome_client.get_outdoor_temperature("unit-1")
    assert temp is None


def test_ata_unit_invalid_rssi_string() -> None:
    """Test that an invalid rssi value (non-numeric string) is handled as None."""
    raw = {
        "id": "unit-x",
        "givenDisplayName": "Test",
        "settings": [],
        "rssi": "not-an-int",
    }
    unit = ATAUnit.model_validate(raw)
    assert unit.rssi is None


def test_ata_unit_rssi_none_string() -> None:
    """Test that a None rssi (converted to 'None' string) is handled as None."""
    raw: dict[str, object] = {
        "id": "unit-x",
        "givenDisplayName": "Test",
        "settings": [],
        "rssi": None,
    }
    unit = ATAUnit.model_validate(raw)
    assert unit.rssi is None


def test_atw_unit_invalid_float_temperature() -> None:
    """Test that an invalid float temperature value is handled as None."""
    raw = {
        "id": "unit-atw",
        "givenDisplayName": "Test",
        "settings": [
            {"name": "SetTemperatureZone1", "value": "not_a_float"},
        ],
    }
    unit = ATWUnit.model_validate(raw)
    assert unit.set_temperature_zone1 is None


def test_atw_unit_invalid_rssi_string() -> None:
    """Test that an invalid ATW rssi value is handled as None."""
    raw = {
        "id": "unit-atw",
        "givenDisplayName": "Test",
        "settings": [],
        "rssi": "not-an-int",
    }
    unit = ATWUnit.model_validate(raw)
    assert unit.rssi is None


def test_atw_unit_rssi_none_string() -> None:
    """Test that a None ATW rssi (converted to 'None' string) is handled as None."""
    raw: dict[str, object] = {
        "id": "unit-atw",
        "givenDisplayName": "Test",
        "settings": [],
        "rssi": None,
    }
    unit = ATWUnit.model_validate(raw)
    assert unit.rssi is None


async def test_request_invalid_json_is_connection_error(aresponses: ResponsesMockServer, melcloudhome_client: MELCloudHome) -> None:
    """A body that is not JSON (e.g. a maintenance page) is retried and then raised as a connection error."""
    for _ in range(_RETRY_ATTEMPTS):
        aresponses.add(
            "mobile.bff.melcloudhome.com",
            "/context",
            "GET",
            aresponses.Response(status=200, text="<html>maintenance</html>", headers={"Content-Type": "text/html"}),
        )

    with patch("asyncio.sleep", AsyncMock()), pytest.raises(MelCloudHomeConnectionError, match="Unexpected response"):
        await melcloudhome_client.get_context()
    aresponses.assert_plan_strictly_followed()


async def test_request_body_timeout_is_retried(aresponses: ResponsesMockServer, melcloudhome_client: MELCloudHome) -> None:
    """A timeout while reading the body is retried and then raised as a timeout error."""
    for _ in range(_RETRY_ATTEMPTS):
        aresponses.add(
            "mobile.bff.melcloudhome.com",
            "/context",
            "GET",
            aresponses.Response(status=200, text="{}", headers={"Content-Type": "application/json"}),
        )

    with (
        patch("asyncio.sleep", AsyncMock()),
        patch.object(aiohttp.ClientResponse, "read", side_effect=TimeoutError),
        pytest.raises(MelCloudHomeTimeoutError),
    ):
        await melcloudhome_client.get_context()
    aresponses.assert_plan_strictly_followed()


async def test_get_context_unexpected_shape(aresponses: ResponsesMockServer, melcloudhome_client: MELCloudHome) -> None:
    """A context that does not match the model is raised as a connection error."""
    aresponses.add(
        "mobile.bff.melcloudhome.com",
        "/context",
        "GET",
        aresponses.Response(
            status=200, text=json.dumps({"buildings": [{"id": "b1", "airToAirUnits": []}]}), headers={"Content-Type": "application/json"}
        ),
    )

    with pytest.raises(MelCloudHomeConnectionError, match="Unexpected context response"):
        await melcloudhome_client.get_context()


async def test_get_energy_telemetry_unexpected_shape(aresponses: ResponsesMockServer, melcloudhome_client: MELCloudHome) -> None:
    """Energy telemetry that does not match the model is raised as a connection error."""
    body = {"measureData": [{"type": "x", "values": [{"time": "t", "value": None}]}]}
    aresponses.add(
        "mobile.bff.melcloudhome.com",
        "/telemetry/telemetry/energy/u1",
        "GET",
        aresponses.Response(status=200, text=json.dumps(body), headers={"Content-Type": "application/json"}),
    )

    with pytest.raises(MelCloudHomeConnectionError, match="Unexpected energy telemetry response"):
        await melcloudhome_client.get_energy_telemetry("u1", datetime(2026, 1, 1), datetime(2026, 1, 2))


async def test_request_renews_token_and_retries_once_on_401(aresponses: ResponsesMockServer) -> None:
    """A 401 from the API renews the access token and retries the request once."""
    aresponses.add("mobile.bff.melcloudhome.com", "/context", "GET", aresponses.Response(status=401, text="Unauthorized"))
    aresponses.add(
        "mobile.bff.melcloudhome.com",
        "/context",
        "GET",
        aresponses.Response(status=200, text=json.dumps({"buildings": [], "guestBuildings": []}), headers={"Content-Type": "application/json"}),
    )

    async with aiohttp.ClientSession() as session:
        auth = MelCloudHomeAuth(username="u", password="p", session=session)
        auth._store_tokens({"access_token": "old", "refresh_token": "refresh", "expires_in": 3600})

        async def _refresh(self: MelCloudHomeAuth) -> None:
            self._store_tokens({"access_token": "new", "expires_in": 3600})

        with (
            patch.object(MelCloudHomeAuth, "refresh", autospec=True, side_effect=_refresh) as mock_refresh,
            patch.object(session, "request", wraps=session.request) as mock_request,
        ):
            client = MELCloudHome(auth=auth, session=session)
            ctx = await client.get_context()

    assert ctx.buildings == []
    assert [call.kwargs["headers"]["Authorization"] for call in mock_request.call_args_list] == ["Bearer old", "Bearer new"]
    mock_refresh.assert_called_once()
    aresponses.assert_plan_strictly_followed()


async def test_request_raises_after_second_401(aresponses: ResponsesMockServer) -> None:
    """A second 401 after renewing the token raises the authentication error."""
    for _ in range(2):
        aresponses.add("mobile.bff.melcloudhome.com", "/context", "GET", aresponses.Response(status=401, text="Unauthorized"))

    async with aiohttp.ClientSession() as session:
        auth = MelCloudHomeAuth(username="u", password="p", session=session)
        auth._store_tokens({"access_token": "old", "refresh_token": "refresh", "expires_in": 3600})

        async def _refresh(self: MelCloudHomeAuth) -> None:
            self._store_tokens({"access_token": "new", "expires_in": 3600})

        with patch.object(MelCloudHomeAuth, "refresh", autospec=True, side_effect=_refresh):
            client = MELCloudHome(auth=auth, session=session)
            with pytest.raises(MelCloudHomeAuthenticationError):
                await client.get_context()

    aresponses.assert_plan_strictly_followed()


async def test_request_static_token_401_not_retried(aresponses: ResponsesMockServer) -> None:
    """An auth that cannot renew its token is not retried on a 401."""
    aresponses.add("mobile.bff.melcloudhome.com", "/context", "GET", aresponses.Response(status=401, text="Unauthorized"))

    async with aiohttp.ClientSession() as session:
        client = MELCloudHome(access_token="static", session=session)
        with pytest.raises(MelCloudHomeAuthenticationError):
            await client.get_context()

    aresponses.assert_plan_strictly_followed()


async def test_debug_log_redacts_personal_fields(
    aresponses: ResponsesMockServer, melcloudhome_client: MELCloudHome, caplog: pytest.LogCaptureFixture
) -> None:
    """The debug log of a response leaves out the user's email and name."""
    aresponses.add(
        "mobile.bff.melcloudhome.com",
        "/context",
        "GET",
        aresponses.Response(status=200, text=json.dumps(load_fixture("context.json")), headers={"Content-Type": "application/json"}),
    )

    with caplog.at_level(logging.DEBUG, logger="aiomelcloudhome.aiomelcloudhome"):
        await melcloudhome_client.get_context()

    assert "API response for GET /context" in caplog.text
    assert "My Home" in caplog.text
    for value in ("user@example.com", "'First'", "'Last'"):
        assert value not in caplog.text


async def test_response_not_formatted_without_debug(
    aresponses: ResponsesMockServer, melcloudhome_client: MELCloudHome, caplog: pytest.LogCaptureFixture
) -> None:
    """Without debug logging the response is not redacted or logged."""
    aresponses.add(
        "mobile.bff.melcloudhome.com",
        "/context",
        "GET",
        aresponses.Response(status=200, text=json.dumps(load_fixture("context.json")), headers={"Content-Type": "application/json"}),
    )

    with caplog.at_level(logging.INFO, logger="aiomelcloudhome.aiomelcloudhome"), patch("aiomelcloudhome.aiomelcloudhome._redact") as mock_redact:
        await melcloudhome_client.get_context()

    mock_redact.assert_not_called()
    assert "API response" not in caplog.text
