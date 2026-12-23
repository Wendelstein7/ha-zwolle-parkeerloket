"""Polling coordinator for the Zwolle Parkeerloket integration."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    RESULT_END_IN_PAST,
    RESULT_PLATE_NOT_FOUND,
    RESULT_START_IN_PAST,
    ApiError,
    CannotConnect,
    DVSPortalClient,
    InvalidAuth,
    OutcomeUnknown,
)
from .const import (
    BOOKING_STEP_MINUTES,
    CONF_MELDNUMMER,
    CONF_PERMIT_MEDIA_TYPE_ID,
    CONF_SCAN_INTERVAL,
    DEFAULT_PERMIT_MEDIA_TYPE_ID,
    DEFAULT_SCAN_INTERVAL_MINUTES,
    DOMAIN,
)
from .models import Account, PermitMedia, Reservation, normalise_plate

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ZwolleParkeerloketData:
    """The account state the entities read from the coordinator."""

    account: Account
    media: PermitMedia


class ZwolleParkeerloketCoordinator(DataUpdateCoordinator[ZwolleParkeerloketData]):
    """Poll the portal's single read endpoint for this account."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: DVSPortalClient,
    ) -> None:
        """Set up the coordinator with the entry's credentials and interval."""
        self.client = client
        self.meldnummer: str = entry.data[CONF_MELDNUMMER]
        self.permit_media_type_id: int = entry.data.get(
            CONF_PERMIT_MEDIA_TYPE_ID, DEFAULT_PERMIT_MEDIA_TYPE_ID
        )
        # The licence plate the user last typed, used when booking from a button.
        self.plate_draft: str | None = None
        # One request at a time: a poll that was answered before a change must not
        # replace the state that change led to.
        self._lock = asyncio.Lock()
        self._cancel_next_change: CALLBACK_TYPE | None = None
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(
                minutes=entry.options.get(
                    CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_MINUTES
                )
            ),
        )

    async def _async_setup(self) -> None:
        """Log in once, before the first data fetch."""
        try:
            await self.client.async_login()
        except InvalidAuth as err:
            raise ConfigEntryAuthFailed(
                f"the portal rejected the credentials: {err}"
            ) from err
        except (CannotConnect, ApiError) as err:
            raise UpdateFailed(f"could not log in to the portal: {err}") from err

    async def _async_update_data(self) -> ZwolleParkeerloketData:
        """Fetch the account state and select this entry's permit medium."""
        try:
            async with self._lock:
                account = await self.client.async_get_account()
        except InvalidAuth as err:
            raise ConfigEntryAuthFailed(
                f"the portal rejected the credentials: {err}"
            ) from err
        except (CannotConnect, ApiError) as err:
            raise UpdateFailed(f"could not read the account: {err}") from err
        return self._select_media(account)

    def _select_media(self, account: Account) -> ZwolleParkeerloketData:
        """Return the account with this entry's permit medium picked out."""
        media = account.find_media(self.meldnummer, self.permit_media_type_id)
        if media is None:
            raise UpdateFailed(
                f"Meldnummer {self.meldnummer} is not among the account's permits"
            )
        return ZwolleParkeerloketData(account=account, media=media)

    # --- the passing of time ------------------------------------------------

    @callback
    def async_update_listeners(self) -> None:
        """Update the entities, and again as soon as a session starts or ends.

        What the entities show depends on the clock as well as on the portal, so
        waiting for the next poll would leave a session active after its end.
        """
        super().async_update_listeners()
        self._schedule_next_change()

    @callback
    def _schedule_next_change(self) -> None:
        """Plan an update for the next moment a reservation changes meaning."""
        self._async_cancel_next_change()
        # The type hides that there is no data until the first poll succeeds.
        if self.data is None or self._shutdown_requested:
            return
        moment = self.data.media.next_change(
            dt_util.utcnow(), timedelta(minutes=BOOKING_STEP_MINUTES)
        )
        if moment is not None:
            self._cancel_next_change = async_track_point_in_utc_time(
                self.hass, self._handle_next_change, moment
            )

    @callback
    def _handle_next_change(self, _now: datetime) -> None:
        """Let the entities look at the clock again."""
        self._cancel_next_change = None
        self.async_update_listeners()

    @callback
    def _async_cancel_next_change(self) -> None:
        """Forget the planned update, if there is one."""
        if self._cancel_next_change is not None:
            self._cancel_next_change()
            self._cancel_next_change = None

    async def async_shutdown(self) -> None:
        """Stop polling, and stop following the clock."""
        await super().async_shutdown()
        self._async_cancel_next_change()

    # --- actions ------------------------------------------------------------

    @property
    def primary_reservation(self) -> Reservation | None:
        """Return the reservation the glanceable entities describe.

        Several cars can be parked at once, so an entity that shows one booking
        shows the one whose session ends soonest — the most likely to need
        attention — and reports the rest as attributes.
        """
        return self.data.media.primary_reservation(dt_util.utcnow())

    @callback
    def async_set_plate_draft(self, plate: str | None) -> None:
        """Remember the plate the user typed, so a button can book it.

        The draft lives on the coordinator rather than in its data, so listeners
        are told explicitly: the book button's availability depends on it, and the
        user expects the button to become usable as soon as a plate is typed,
        rather than at the next poll.
        """
        if plate == self.plate_draft:
            return
        self.plate_draft = plate
        self.async_update_listeners()

    @asynccontextmanager
    async def _fresh_account(self) -> AsyncIterator[None]:
        """Hold the lock for an action, on an account that was only just read.

        Every action reads first, for two reasons. An earlier action may have ended
        without an answer, so acting on what was known before it could repeat it. And
        reading renews an expired session, so that a change never has to be sent a
        second time to get through.

        Raises:
            HomeAssistantError: the account could not be read, so nothing was changed.
        """
        async with self._lock:
            account = await self._async_request(self.client.async_get_account())
            self.async_set_updated_data(self._select_media(account))
            yield

    async def async_start_booking(
        self, license_plate: str, minutes: int | None = None
    ) -> Reservation | None:
        """Book a session for a licence plate, starting now.

        The portal refuses a booking for a plate that already has an overlapping
        reservation (``Result`` 24), so the same rule is applied here first, which
        gives the user a clearer message.

        The portal always books its own default duration. When ``minutes`` asks for
        another one, the new session is extended or shortened right after booking,
        so that second step can fail while the booking itself stands.

        Returns:
            The new reservation, or ``None`` when the portal did not list it.

        Raises:
            ServiceValidationError: the plate is unusable or already parked, or the
                duration reaches beyond the bookable window. Nothing was booked.
            HomeAssistantError: the portal could not be reached, or the car was
                booked but not for the requested duration.
        """
        plate = self._normalise_plate(license_plate)
        async with self._fresh_account():
            media = self.data.media
            now = dt_util.utcnow()
            if media.active_reservation_for_plate(plate, now) is not None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="plate_already_parked",
                    translation_placeholders={"plate": plate},
                )
            horizon = media.max_bookable_end
            if (
                minutes is not None
                and horizon is not None
                and now + timedelta(minutes=minutes) > horizon
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="beyond_bookable_window",
                    translation_placeholders={
                        "minutes": str(minutes),
                        "until": dt_util.as_local(horizon).strftime("%Y-%m-%d %H:%M"),
                    },
                )

            known_ids = {item.reservation_id for item in media.reservations}
            permit = await self._async_request(
                self.client.async_create_reservation(media.code or "", plate)
            )
            self._apply_permit(permit)
            # Found by being new rather than by being active: the portal's clock may
            # run slightly ahead of ours.
            booked = self.data.media.new_reservation_for_plate(plate, known_ids)

            if booked is None:
                self._async_reread_account()
            if minutes is None:
                return booked
            if booked is None:
                raise self._duration_error("booked_duration_unknown", plate, minutes)
            difference = minutes - booked.duration_minutes
            if difference == 0:
                return booked
            try:
                return await self._async_change(booked, difference)
            except HomeAssistantError as err:
                # A message of its own for every cause, because the text of another
                # error cannot be inserted in the user's language.
                message = (err.translation_placeholders or {}).get("message")
                if err.translation_key == "outcome_unknown":
                    key = "booked_duration_unknown"
                elif message is not None:
                    key = "booked_duration_rejected"
                else:
                    key = "booked_duration_failed"
                raise self._duration_error(key, plate, minutes, message) from err

    @staticmethod
    def _duration_error(
        key: str, plate: str, minutes: int, message: str | None = None
    ) -> HomeAssistantError:
        """Return the error for a car that is booked, but not for the time asked."""
        placeholders = {"plate": plate, "minutes": str(minutes)}
        if message is not None:
            placeholders["message"] = message
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders=placeholders,
        )

    async def async_stop_booking(self, license_plate: str) -> Reservation:
        """Cancel the session parking a plate, refunding any unused minutes.

        Returns:
            The reservation that was cancelled.

        Raises:
            ServiceValidationError: that plate has no reservation to cancel.
            HomeAssistantError: the portal could not be reached.
        """
        async with self._fresh_account():
            return await self._async_stop(self._require_reservation(license_plate))

    async def async_stop_reservation(self, reservation: Reservation) -> Reservation:
        """Cancel one reservation, refunding any unused minutes.

        The calendar knows exactly which reservation an event stands for, so it
        comes in here directly; the plate-based action above resolves to the same
        call, which keeps both paths from drifting apart.
        """
        async with self._fresh_account():
            return await self._async_stop(self._require_current(reservation))

    async def _async_stop(self, reservation: Reservation) -> Reservation:
        """Cancel a reservation, with the lock held."""
        permit = await self._async_request(
            self.client.async_end_reservation(
                self.data.media.code or "", reservation.reservation_id
            )
        )
        self._apply_permit(permit)
        return reservation

    async def async_change_booking_time(
        self, license_plate: str, minutes: int
    ) -> Reservation | None:
        """Extend (positive) or shorten (negative) the session parking a plate.

        Returns:
            The reservation as it is now, or ``None`` when the portal did not list it.

        Raises:
            ServiceValidationError: that plate has no session, or the change is
                not possible.
            HomeAssistantError: the portal could not be reached.
        """
        async with self._fresh_account():
            return await self._async_change(
                self._require_reservation(license_plate), minutes
            )

    async def async_change_reservation_time(
        self, reservation: Reservation, minutes: int
    ) -> Reservation | None:
        """Extend (positive) or shorten (negative) one reservation.

        ``minutes`` was worked out from the end time ``reservation`` had. If that has
        changed while waiting for another request, saving the same event twice for
        example, the difference no longer leads to the end the user asked for.

        Raises:
            ServiceValidationError: the change is not possible.
            HomeAssistantError: the portal could not be reached.
        """
        async with self._fresh_account():
            current = self._require_current(reservation)
            if current.valid_until != reservation.valid_until:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="booking_changed"
                )
            return await self._async_change(current, minutes)

    async def _async_change(
        self, reservation: Reservation, minutes: int
    ) -> Reservation | None:
        """Change how long a reservation lasts, with the lock held."""
        media = self.data.media

        if not media.can_change_by(reservation, minutes, dt_util.utcnow()):
            key = "cannot_shorten" if minutes < 0 else "cannot_extend"
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key=key,
                translation_placeholders={
                    "minutes": str(abs(minutes)),
                    "until": dt_util.as_local(reservation.valid_until).strftime(
                        "%H:%M"
                    ),
                },
            )

        permit = await self._async_request(
            self.client.async_update_reservation(
                media.code or "", reservation.reservation_id, minutes
            )
        )
        self._apply_permit(permit)
        return self.data.media.reservation_by_id(reservation.reservation_id)

    def _require_current(self, reservation: Reservation) -> Reservation:
        """Return a reservation as the portal lists it now, or refuse if it is gone."""
        current = self.data.media.reservation_by_id(reservation.reservation_id)
        if current is None:
            raise self._unknown_booking()
        return current

    @staticmethod
    def _unknown_booking() -> ServiceValidationError:
        """Return the error for a booking the portal does not list."""
        return ServiceValidationError(
            translation_domain=DOMAIN, translation_key="unknown_booking"
        )

    def _require_reservation(self, license_plate: str) -> Reservation:
        """Return the reservation a plate refers to, or explain that there is none."""
        plate = self._normalise_plate(license_plate)
        reservation = self.data.media.reservation_for_plate(plate, dt_util.utcnow())
        if reservation is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="no_booking_for_plate",
                translation_placeholders={"plate": plate},
            )
        return reservation

    @staticmethod
    def _normalise_plate(license_plate: str) -> str:
        """Return the plate in the form the portal expects.

        Raises:
            ServiceValidationError: the value is not a plausible licence plate.
        """
        try:
            return normalise_plate(license_plate)
        except ValueError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_plate",
                translation_placeholders={"plate": license_plate},
            ) from err

    async def _async_request[T](self, request: Awaitable[T]) -> T:
        """Await a request for an action, translating its failures for the user."""
        try:
            return await request
        except ApiError as err:
            raise self._map_api_error(err) from err
        except OutcomeUnknown as err:
            # Show what really happened as soon as the portal can tell.
            self._async_reread_account()
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="outcome_unknown",
            ) from err
        except CannotConnect as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="cannot_connect_write",
            ) from err
        except InvalidAuth as err:
            # Only a poll starts this by itself; an action has to ask for it.
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="invalid_auth_write",
            ) from err

    @callback
    def _async_reread_account(self) -> None:
        """Read the account again once the lock is free, without waiting for it."""
        self.config_entry.async_create_task(self.hass, self.async_refresh())

    @staticmethod
    def _map_api_error(err: ApiError) -> HomeAssistantError:
        """Translate a rejected change into an error the user can act on.

        The portal answers with a code and a Dutch sentence. Where the code tells
        us something more useful than the sentence, we say it ourselves; otherwise
        the portal's own wording is passed through, since it is the portal's UX.
        """
        if err.result in (RESULT_START_IN_PAST, RESULT_END_IN_PAST):
            key = "reservation_rejected_time"
        elif err.result == RESULT_PLATE_NOT_FOUND:
            key = "plate_not_found"
        else:
            return ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="portal_rejected",
                translation_placeholders={"message": str(err)},
            )
        return ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders={"message": str(err)},
        )

    @callback
    def _apply_permit(self, payload: Mapping[str, Any]) -> None:
        """Update the entities from the permit a write response returned.

        The write responses carry the updated permit, so there is no need for an
        extra poll to see the result of an action.
        """
        account = self.data.account.merged_with_permit(payload)
        media = account.find_media(self.meldnummer, self.permit_media_type_id)
        if media is None:
            _LOGGER.warning(
                "the portal no longer reports Meldnummer %s; refreshing instead",
                self.meldnummer,
            )
            self._async_reread_account()
            return
        self.async_set_updated_data(
            ZwolleParkeerloketData(account=account, media=media)
        )


type ZwolleParkeerloketConfigEntry = ConfigEntry[ZwolleParkeerloketCoordinator]
