"""Async client for the Gemeente Zwolle Parkeerloket (DVSPortal) JSON API.

Authentication is cookie based: ``api/login`` returns a session cookie plus a CSRF
token cookie that has to be echoed back in the ``X-XSRF-TOKEN`` header. A single
``api/login/getbase`` call returns the balance, the reservations and the saved
plates.

This module deliberately has **no Home Assistant dependency**. The
:class:`aiohttp.ClientSession` is injected by the caller and failures are reported
through the exceptions below; translating them into Home Assistant concepts
(``ConfigEntryAuthFailed``, ``UpdateFailed``, ``invalid_auth``, ...) is the job of
the coordinator and the config flow.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Final

import aiohttp
from yarl import URL

from .const import API_BASE_URL, API_TIMEOUT_SECONDS, DEFAULT_PERMIT_MEDIA_TYPE_ID
from .models import Account

_LOGGER = logging.getLogger(__name__)

SESSION_COOKIE: Final = "__Host-DVS-Cookie"
XSRF_COOKIE: Final = "__Host-Xsrf-DVSPortal"
XSRF_HEADER: Final = "X-XSRF-TOKEN"

# The Meldnummer tab of the portal's login form.
LOGIN_METHOD_MELDNUMMER: Final = 2

# Business errors the portal reports in its response body. Its own web app shows
# the accompanying ErrorMessage to the user; we use the code to pick a message of
# our own where we can say something more useful.
RESULT_START_IN_PAST: Final = 13
RESULT_END_IN_PAST: Final = 16
RESULT_PLATE_NOT_FOUND: Final = 33


class DVSPortalError(Exception):
    """Base class for every error raised by this client."""


class CannotConnect(DVSPortalError):
    """Raised when the portal cannot be reached, or answers unusably."""


class OutcomeUnknown(CannotConnect):
    """Raised when a change was sent, but the portal never confirmed it.

    The change may or may not have been applied, so it must not be sent again
    without looking first: a second "add 30 minutes" would charge twice.
    """


class InvalidAuth(DVSPortalError):
    """Raised when the portal rejects the credentials."""


class ApiError(DVSPortalError):
    """Raised when the portal reports a business or validation error."""

    def __init__(self, message: str, *, result: int | None = None) -> None:
        """Store the portal's message and, when given, its numeric result code."""
        super().__init__(message)
        self.result = result


class _StaleSession(CannotConnect):
    """Raised internally when the portal session is missing or expired."""

    def __init__(self, path: str, status: int) -> None:
        """Store the status, since a 401 is certain and a 500 is not."""
        super().__init__(f"the portal session for {path} is not valid")
        self.status = status


def _session_is_stale(status: int, content_type: str) -> bool:
    """Return whether a response means the portal session is missing or expired.

    The portal answers a stale session on ``login/getbase`` with **HTTP 500 and an
    HTML body** rather than a 401, so exactly that has to be treated as "log in
    again". This was verified against the live portal. Other server errors, such
    as a gateway timeout, say nothing about the session.
    """
    if status == 401:
        return True
    return status == 500 and "json" not in content_type.lower()


def _is_credential_rejection(data: dict[str, Any]) -> bool:
    """Return whether a login response without permits blames the credentials.

    A rejected login carries a non-zero ``LoginStatus``. A response that carries
    ``LoginStatus`` 0 next to an error code, or nothing recognisable at all, is a
    fault of the portal: asking for a new Pincode would not help. When in doubt
    the credentials are blamed, so a wrong Pincode is never retried forever.
    """
    if data.get("LoginStatus") == 0 and data.get("Result"):
        return False
    return "LoginStatus" in data or bool(data.get("ErrorMessage"))


def _raise_for_error_message(data: dict[str, Any]) -> None:
    """Raise :class:`ApiError` when the portal reported a business error with HTTP 200."""
    message = data.get("ErrorMessage")
    if not message:
        return
    result = data.get("Result")
    raise ApiError(str(message), result=result if isinstance(result, int) else None)


class DVSPortalClient:
    """Talk to the Parkeerloket API over an injected aiohttp session."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        meldnummer: str,
        pincode: str,
        permit_media_type_id: int = DEFAULT_PERMIT_MEDIA_TYPE_ID,
        base_url: str = API_BASE_URL,
    ) -> None:
        """Store the credentials; nothing is sent until a method is awaited."""
        self._session = session
        self._meldnummer = meldnummer
        self._pincode = pincode
        self._permit_media_type_id = permit_media_type_id
        self._base_url = base_url.rstrip("/")
        self._logged_in = False

    @property
    def logged_in(self) -> bool:
        """Return whether a session has been established successfully."""
        return self._logged_in

    async def async_login(self) -> Account:
        """Log in and return the account state carried by the login response.

        Raises:
            InvalidAuth: the Meldnummer/Pincode combination was rejected.
            CannotConnect: the portal could not be reached.
            ApiError: the portal reported a fault, or an unexpected payload.
        """
        data = await self._async_post(
            "login",
            {
                "identifier": self._meldnummer,
                "loginMethod": LOGIN_METHOD_MELDNUMMER,
                "password": self._pincode,
                "otp": None,
                "resetCode": None,
                "asIdentifier": None,
                "zipCode": None,
                "permitMediaTypeID": self._permit_media_type_id,
            },
        )

        # A successful login carries the account state; a rejected one carries an
        # ErrorMessage instead, still with HTTP 200.
        if "Permits" not in data:
            if _is_credential_rejection(data):
                raise InvalidAuth(
                    str(
                        data.get("ErrorMessage")
                        or "the portal rejected the credentials"
                    )
                )
            _raise_for_error_message(data)
            raise ApiError("the portal returned an unexpected login response")

        self._logged_in = True
        return Account.from_json(data)

    async def async_get_account(self) -> Account:
        """Fetch the account state: balance, reservations and saved plates.

        Logs in again once if the portal reports that the session is no longer valid.

        Raises:
            InvalidAuth: re-authenticating failed.
            CannotConnect: the portal could not be reached, or stayed unusable.
            ApiError: the portal reported an error.
        """
        try:
            data = await self._async_post("login/getbase", None)
        except _StaleSession:
            _LOGGER.debug("Session expired while reading, logging in again")
            await self.async_login()
            data = await self._async_post("login/getbase", None)
        _raise_for_error_message(data)
        return Account.from_json(data)

    async def async_create_reservation(
        self,
        permit_media_code: str,
        license_plate: str,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Book a parking session starting now, for the portal's own default duration.

        ``DateFrom`` and ``DateUntil`` are deliberately left out. The portal then
        books from the current moment for ``ReservationDuration`` (60 minutes for
        this account). Sending an explicit start of "now" would race: the portal
        rejects a start that has become the past by the time it is processed.
        A different duration is reached by adjusting the reservation afterwards,
        which is the only thing the API offers anyway.

        Returns:
            The response body, which wraps the updated permit.

        Raises:
            ApiError: the portal rejected the booking, carrying its ``result`` code.
            InvalidAuth, CannotConnect: as described on :meth:`async_get_account`.
        """
        return await self._async_write(
            "reservation/create",
            {
                "LicensePlate": {"Value": license_plate, "Name": name},
                "permitMediaTypeID": self._permit_media_type_id,
                "permitMediaCode": permit_media_code,
            },
        )

    async def async_update_reservation(
        self, permit_media_code: str, reservation_id: int, minutes: int
    ) -> dict[str, Any]:
        """Change how long a reservation lasts, by a number of minutes.

        Positive values extend the reservation and debit the extra minutes,
        negative values shorten it and refund the difference. The portal adjusts
        by a delta only: the window and the licence plate of a reservation cannot
        be changed in place.

        Returns:
            The response body, which wraps the updated permit.

        Raises:
            ApiError: the portal rejected the change, carrying its ``result`` code.
            InvalidAuth, CannotConnect: as described on :meth:`async_get_account`.
        """
        return await self._async_write(
            "reservation/update",
            {
                "Minutes": minutes,
                "ReservationID": reservation_id,
                "permitMediaTypeID": self._permit_media_type_id,
                "permitMediaCode": permit_media_code,
            },
        )

    async def async_end_reservation(
        self, permit_media_code: str, reservation_id: int
    ) -> dict[str, Any]:
        """Cancel a reservation, refunding the minutes it had not used.

        Returns:
            The response body, which wraps the updated permit.

        Raises:
            ApiError: the portal rejected the cancellation, carrying its ``result`` code.
            InvalidAuth, CannotConnect: as described on :meth:`async_get_account`.
        """
        return await self._async_write(
            "reservation/end",
            {
                "ReservationID": reservation_id,
                "permitMediaTypeID": self._permit_media_type_id,
                "permitMediaCode": permit_media_code,
            },
        )

    async def _async_write(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        """POST a change to the portal, turning its business errors into exceptions.

        The portal answers a rejected change with HTTP 200 and an ``ErrorMessage``
        body, so a bare status check would report failures as successes.

        A change is only ever sent again when the first attempt certainly did
        nothing, which is when the session turns out to have expired.

        Raises:
            OutcomeUnknown: the change was sent, but never confirmed.
        """
        try:
            data = await self._async_post(path, payload, is_write=True)
        except _StaleSession as err:
            if err.status != 401 and await self._async_session_is_alive():
                # The session was fine, so the portal failed on the change itself
                # and may have done so after applying it.
                raise OutcomeUnknown(
                    f"the portal failed while handling {path}"
                ) from err
            _LOGGER.debug("Session expired before %s, logging in again", path)
            await self.async_login()
            try:
                data = await self._async_post(path, payload, is_write=True)
            except _StaleSession as retry_err:
                raise OutcomeUnknown(
                    f"the portal failed while handling {path}"
                ) from retry_err
        _raise_for_error_message(data)
        return data

    async def _async_session_is_alive(self) -> bool:
        """Return whether the portal still accepts the current session.

        An expired session and a crash look the same on a write, HTTP 500 with an
        HTML body, so the harmless read endpoint is asked to tell them apart. When
        it cannot be reached either, the session gets the benefit of the doubt: that
        leads to reporting an unknown outcome instead of repeating the change.
        """
        try:
            await self._async_post("login/getbase", None)
        except _StaleSession:
            return False
        except DVSPortalError:
            return True
        return True

    async def _async_post(
        self,
        path: str,
        payload: dict[str, Any] | None,
        *,
        is_write: bool = False,
    ) -> dict[str, Any]:
        """POST to the portal once and decode the JSON body.

        With ``is_write``, a failure that leaves open whether the portal applied
        the change is raised as :class:`OutcomeUnknown`.

        Raises:
            _StaleSession: the session is missing or expired. Callers log in and
                retry at most once, so this can never turn into a retry loop.
        """
        unanswered = OutcomeUnknown if is_write else CannotConnect
        url = f"{self._base_url}/api/{path}"
        try:
            async with asyncio.timeout(API_TIMEOUT_SECONDS):
                async with self._session.post(
                    url, json=payload, headers=self._headers()
                ) as response:
                    status = response.status
                    content_type = response.headers.get("Content-Type", "")
                    body = await response.text()
        except (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError) as err:
            # No connection was made, so nothing was sent either.
            raise CannotConnect(f"could not connect to call {path}: {err}") from err
        except TimeoutError as err:
            raise unanswered(f"timeout while calling {path}") from err
        except aiohttp.ClientError as err:
            raise unanswered(f"connection error while calling {path}: {err}") from err

        if _session_is_stale(status, content_type):
            raise _StaleSession(path, status)

        if status >= 500:
            raise unanswered(f"the portal returned HTTP {status} for {path}")

        if status >= 400:
            raise ApiError(f"the portal returned HTTP {status} for {path}")

        try:
            data = json.loads(body)
        except ValueError as err:
            unusable = OutcomeUnknown if is_write else ApiError
            raise unusable(
                f"the portal returned a non-JSON response for {path}"
            ) from err

        if not isinstance(data, dict):
            unusable = OutcomeUnknown if is_write else ApiError
            raise unusable(f"the portal returned an unexpected response for {path}")

        return data

    def _headers(self) -> dict[str, str]:
        """Return the request headers, including the CSRF token when we have one.

        The token is re-read from the cookie jar on every request because the
        portal rotates it on each login. No ``User-Agent`` is set here: the caller
        owns the session and Home Assistant wants its own user agent to be used.
        """
        token = self._xsrf_token()
        return {XSRF_HEADER: token} if token else {}

    def _xsrf_token(self) -> str | None:
        """Return the CSRF token cookie, or ``None`` before the first login."""
        cookies = self._session.cookie_jar.filter_cookies(URL(self._base_url))
        if XSRF_COOKIE not in cookies:
            return None
        return cookies[XSRF_COOKIE].value


__all__ = [
    "RESULT_END_IN_PAST",
    "RESULT_PLATE_NOT_FOUND",
    "RESULT_START_IN_PAST",
    "SESSION_COOKIE",
    "XSRF_COOKIE",
    "XSRF_HEADER",
    "ApiError",
    "CannotConnect",
    "DVSPortalClient",
    "DVSPortalError",
    "InvalidAuth",
    "OutcomeUnknown",
]
