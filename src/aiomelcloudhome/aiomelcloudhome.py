"""Asynchronous Python client for Melcloud Home."""

import logging
import socket
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from importlib import metadata
from typing import Any, Self

from aiohttp import ClientError, ClientResponseError, ClientSession, ClientTimeout
from aiohttp.hdrs import METH_GET, METH_POST, METH_PUT
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential
from yarl import URL

from aiomelcloudhome.models.telemetry import MeasurementEntry, TelemetryValue

from .auth import AbstractAuth, MelCloudHomeAuth, StaticTokenAuth
from .exceptions import (
    MelCloudHomeAuthenticationError,
    MelCloudHomeConnectionError,
    MelCloudHomeNotFoundError,
    MelCloudHomeTimeoutError,
)
from .models.ata import ATAFanSpeed, ATAOperationMode, ATAUnitControl, ATAVaneHorizontal, ATAVaneVertical
from .models.atw import ATWUnitControl, ATWZoneMode
from .models.context import UserContext
from .models.realtime import UnitStateDelta
from .websocket import MELCloudHomeWebSocket

try:
    VERSION = metadata.version(__package__)
except metadata.PackageNotFoundError:  # pragma: no cover
    VERSION = "DEV-0.0.0"  # pylint: disable=invalid-name


API_BASE = "https://mobile.bff.melcloudhome.com"

_LOGGER = logging.getLogger(__name__)

_RETRY_ATTEMPTS = 3
_RETRY_WAIT_MIN = 0.5
_RETRY_WAIT_MAX = 2.0
_REDACTED_KEYS = frozenset({"email", "firstname", "lastname"})


def _redact(data: Any) -> Any:
    """Return ``data`` with personal fields (email, names) replaced, for logging."""
    if isinstance(data, dict):
        return {key: "**REDACTED**" if key.casefold() in _REDACTED_KEYS else _redact(value) for key, value in data.items()}
    if isinstance(data, list):
        return [_redact(item) for item in data]
    return data


def _get_key(data: dict[str, Any], key: str) -> Any:
    """Return a value by key, ignoring key casing (the API mixes camelCase and PascalCase)."""
    key = key.casefold()
    return next((value for name, value in data.items() if name.casefold() == key), None)


class MELCloudHome:
    """Asynchronous client for the Melcloud Home API."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        *,
        auth: AbstractAuth | None = None,
        username: str | None = None,
        password: str | None = None,
        access_token: str | None = None,
        session: ClientSession | None = None,
        api_base: str = API_BASE,
        request_timeout: float = 10.0,
    ) -> None:
        """Initialize the MELCloudHome client.

        Provide one auth strategy:
        - ``auth``: custom auth provider (recommended for Home Assistant usage).
        - ``username`` + ``password``: performs the full PKCE auth flow.
        - ``access_token``: uses the token directly (no PKCE flow).
        """
        if session is not None:
            self._session = session
            self._close_session = False
        else:
            self._session = ClientSession()
            self._close_session = True

        if auth is not None:
            self._auth = auth
        elif username and password:
            self._auth = MelCloudHomeAuth(username, password, session=self._session, request_timeout=request_timeout)
        elif access_token:
            self._auth = StaticTokenAuth(access_token)
        else:
            raise ValueError("Provide auth, username/password, or access_token")

        self._api_base = api_base
        self._request_timeout = request_timeout

    async def _request(  # pylint: disable=too-many-arguments
        self,
        uri: str,
        *,
        method: str = METH_GET,
        params: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Make an authenticated API request; on a 401, renew the token and retry once."""
        token = await self._auth.async_get_access_token()
        try:
            return await self._send(uri, token, method=method, params=params, json=json, timeout=timeout)
        except MelCloudHomeAuthenticationError:
            if not self._auth.invalidate_access_token(token):
                raise
        _LOGGER.debug("Access token rejected for %s %s, renewing it and retrying once", method, uri)
        token = await self._auth.async_get_access_token()
        return await self._send(uri, token, method=method, params=params, json=json, timeout=timeout)

    async def _send(  # pylint: disable=too-many-arguments
        self,
        uri: str,
        token: str,
        *,
        method: str,
        params: dict[str, str] | None,
        json: dict[str, Any] | None,
        timeout: float | None,
    ) -> Any:
        """Send one request with ``token``, retrying transient network failures."""
        url = URL(self._api_base) / uri.lstrip("/")
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": f"aiomelcloudhome/{VERSION}",
        }

        def _should_retry(err: BaseException) -> bool:
            if not isinstance(err, (MelCloudHomeTimeoutError, MelCloudHomeConnectionError)):
                return False
            if method != METH_GET:
                _LOGGER.debug("Not retrying %s %s, only GET requests are retried: %s", method, url, err)
                return False
            return True

        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(_RETRY_ATTEMPTS),
            wait=wait_exponential(min=_RETRY_WAIT_MIN, max=_RETRY_WAIT_MAX),
            retry=retry_if_exception(_should_retry),
            reraise=True,
        ):
            with attempt:
                try:
                    response = await self._session.request(
                        method,
                        url,
                        headers=headers,
                        params=params,
                        json=json,
                        timeout=ClientTimeout(total=timeout or self._request_timeout),
                    )
                    response.raise_for_status()
                    if response.content_length == 0 or response.status in (204, 304):
                        return {}
                    data = await response.json(content_type=None)
                    if _LOGGER.isEnabledFor(logging.DEBUG):
                        _LOGGER.debug("API response for %s %s: %s", method, uri, _redact(data))
                except TimeoutError as err:
                    raise MelCloudHomeTimeoutError(f"Request timed out: {err}") from err
                except ClientResponseError as err:
                    match err.status:
                        case 401:
                            raise MelCloudHomeAuthenticationError("Authentication failed") from err
                        case 404:
                            raise MelCloudHomeNotFoundError(f"Resource not found: {uri}") from err
                        case _:
                            raise MelCloudHomeConnectionError(f"Connection error: {err}") from err
                except (ClientError, socket.gaierror) as err:
                    raise MelCloudHomeConnectionError(f"Connection error: {err}") from err
                except ValueError as err:
                    raise MelCloudHomeConnectionError(f"Unexpected response for {uri}") from err
        return data

    async def get_context(self) -> UserContext:
        """Fetch the full user context (all buildings and devices)."""
        data = await self._request("/context")
        try:
            return UserContext.model_validate(data)
        except ValueError as err:
            raise MelCloudHomeConnectionError("Unexpected context response") from err

    def stream_updates(self) -> AsyncIterator[UnitStateDelta]:
        """Yield live unit-state deltas over the WebSocket, as an alternative to polling."""
        return self.websocket().stream()

    def websocket(self) -> MELCloudHomeWebSocket:
        """Return a live-update WebSocket you can start (``stream()``) and ``close()``.

        Hold the returned object, iterate ``stream()`` in a background task, and call
        ``close()`` to stop it gracefully; it also works as an async context manager.
        """
        return MELCloudHomeWebSocket(self._auth, self._session)

    async def control_ata_unit(  # pylint: disable=too-many-arguments
        self,
        unit_id: str,
        *,
        power: bool | None = None,
        operation_mode: ATAOperationMode | None = None,
        set_temperature: float | None = None,
        set_fan_speed: ATAFanSpeed | None = None,
        vane_vertical_direction: ATAVaneVertical | None = None,
        vane_horizontal_direction: ATAVaneHorizontal | None = None,
        in_standby_mode: bool | None = None,
    ) -> None:
        """Control an Air-to-Air unit."""
        control = ATAUnitControl(
            power=power,
            operation_mode=operation_mode,
            set_temperature=set_temperature,
            set_fan_speed=set_fan_speed,
            vane_vertical_direction=vane_vertical_direction,
            vane_horizontal_direction=vane_horizontal_direction,
            in_standby_mode=in_standby_mode,
        )
        await self._request(f"/monitor/ataunit/{unit_id}", method=METH_PUT, json=control.to_api_payload())

    async def control_atw_unit(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        unit_id: str,
        *,
        power: bool | None = None,
        operation_mode_zone1: ATWZoneMode | None = None,
        operation_mode_zone2: ATWZoneMode | None = None,
        set_temperature_zone1: float | None = None,
        set_temperature_zone2: float | None = None,
        set_tank_water_temperature: float | None = None,
        forced_hot_water_mode: bool | None = None,
        in_standby_mode: bool | None = None,
        set_heat_flow_temperature_zone1: float | None = None,
        set_cool_flow_temperature_zone1: float | None = None,
        set_heat_flow_temperature_zone2: float | None = None,
        set_cool_flow_temperature_zone2: float | None = None,
    ) -> None:
        """Control an Air-to-Water unit."""
        control = ATWUnitControl(
            power=power,
            operation_mode_zone1=operation_mode_zone1,
            operation_mode_zone2=operation_mode_zone2,
            set_temperature_zone1=set_temperature_zone1,
            set_temperature_zone2=set_temperature_zone2,
            set_tank_water_temperature=set_tank_water_temperature,
            forced_hot_water_mode=forced_hot_water_mode,
            in_standby_mode=in_standby_mode,
            set_heat_flow_temperature_zone1=set_heat_flow_temperature_zone1,
            set_cool_flow_temperature_zone1=set_cool_flow_temperature_zone1,
            set_heat_flow_temperature_zone2=set_heat_flow_temperature_zone2,
            set_cool_flow_temperature_zone2=set_cool_flow_temperature_zone2,
        )
        await self._request(f"/monitor/atwunit/{unit_id}", method=METH_PUT, json=control.to_api_payload())

    async def set_frost_protection(  # pylint: disable=too-many-arguments
        self,
        *,
        enabled: bool,
        min_temp: float,
        max_temp: float,
        ata_unit_ids: list[str] | None = None,
        atw_unit_ids: list[str] | None = None,
    ) -> None:
        """Set frost protection settings for ATA and/or ATW units."""
        units: dict[str, list[str]] = {}
        if ata_unit_ids:
            units["ATA"] = ata_unit_ids
        if atw_unit_ids:
            units["ATW"] = atw_unit_ids
        await self._request(
            "/monitor/protection/frost",
            method=METH_POST,
            json={"enabled": enabled, "min": min_temp, "max": max_temp, "units": units},
        )

    async def set_overheat_protection(  # pylint: disable=too-many-arguments
        self,
        *,
        enabled: bool,
        min_temp: float,
        max_temp: float,
        ata_unit_ids: list[str] | None = None,
        atw_unit_ids: list[str] | None = None,
    ) -> None:
        """Set overheat protection settings for ATA and/or ATW units."""
        units: dict[str, list[str]] = {}
        if ata_unit_ids:
            units["ATA"] = ata_unit_ids
        if atw_unit_ids:
            units["ATW"] = atw_unit_ids
        await self._request(
            "/monitor/protection/overheat",
            method=METH_POST,
            json={"enabled": enabled, "min": min_temp, "max": max_temp, "units": units},
        )

    async def get_energy_telemetry(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        unit_id: str,
        from_dt: datetime,
        to_dt: datetime,
        interval: str = "Hour",
        measure: str = "cumulative_energy_consumed_since_last_upload",
    ) -> list[TelemetryValue]:
        """Fetch energy telemetry for a unit."""
        params = {
            "from": from_dt.strftime("%Y-%m-%d %H:%M"),
            "to": to_dt.strftime("%Y-%m-%d %H:%M"),
            "interval": interval,
            "measure": measure,
        }
        data = await self._request(f"/telemetry/telemetry/energy/{unit_id}", params=params)

        measure_data: list[dict[str, object]] = data.get("measureData", [])
        try:
            entries = [MeasurementEntry.model_validate(entry) for entry in measure_data]
        except ValueError as err:
            raise MelCloudHomeConnectionError("Unexpected energy telemetry response") from err
        if not entries:
            return []
        return entries[0].values

    async def get_outdoor_temperature(self, unit_id: str) -> float | None:
        """Fetch the latest outdoor temperature for an ATA unit.

        Endpoint: GET /report/v1/trendsummary
        Returns the most recent outdoor temperature in °C, or None if unavailable.
        """
        from_dt = datetime.now(tz=UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        to_dt = datetime.now(tz=UTC)
        params = {
            "unitId": unit_id,
            "period": "Daily",
            "from": from_dt.strftime("%Y-%m-%dT%H:%M:%S.0000000"),
            "to": to_dt.strftime("%Y-%m-%dT%H:%M:%S.0000000"),
        }
        data = await self._request("/report/v1/trendsummary", params=params)
        if not data:
            return None
        try:
            for dataset in _get_key(data[0], "datasets") or []:
                if "OUTDOOR_TEMPERATURE" in str(_get_key(dataset, "label")).upper() and (points := _get_key(dataset, "data")):
                    return float(_get_key(points[-1], "y"))
        except (IndexError, KeyError, TypeError, ValueError):
            return None
        return None

    async def get_actual_telemetry(
        self,
        unit_id: str,
        measure: str,
        from_dt: datetime,
        to_dt: datetime,
    ) -> list[dict[str, str]]:
        """Fetch actual measurements for an ATW unit (flow/return/room temperatures).

        Endpoint: GET /telemetry/telemetry/actual/{unit_id}
        Common measures: flow_temperature, return_temperature, room_temperature.
        """
        params = {
            "from": from_dt.strftime("%Y-%m-%d %H:%M"),
            "to": to_dt.strftime("%Y-%m-%d %H:%M"),
            "measure": measure,
        }
        data = await self._request(f"/telemetry/telemetry/actual/{unit_id}", params=params)
        if not data:
            return []
        measure_data: list[dict[str, object]] = data.get("measureData", [])
        if not measure_data:
            return []
        values: list[dict[str, str]] = measure_data[0].get("values", [])  # type: ignore[assignment]
        return values

    async def __aenter__(self) -> Self:
        """Async enter.

        Returns
        -------
            The Melcloud Home object.

        """
        return self

    async def __aexit__(self, *_: object) -> None:
        """Async context manager exit."""
        await self._auth.close()
        if self._close_session and self._session:
            await self._session.close()
