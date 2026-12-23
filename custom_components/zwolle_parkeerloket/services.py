"""Service actions for the Zwolle Parkeerloket integration.

The actions act on the account rather than on a single entity, so they are
registered on the integration domain and their target is resolved to a config
entry, following Home Assistant's guidance for actions that create a resource
belonging to the account.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import service
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import ZwolleParkeerloketCoordinator
from .models import Reservation

SERVICE_START_BOOKING = "start_booking"
SERVICE_STOP_BOOKING = "stop_booking"
SERVICE_CHANGE_BOOKING_TIME = "change_booking_time"

ATTR_LICENSE_PLATE = "license_plate"
ATTR_MINUTES = "minutes"

# The plate is required rather than guessed at: the portal keeps several
# reservations at once, so acting on "the" booking without naming one could
# cancel the wrong car. Every action names its booking by licence plate.
START_BOOKING_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Required(ATTR_LICENSE_PLATE): vol.All(str, vol.Length(min=4, max=16)),
        vol.Optional(ATTR_MINUTES): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=24 * 60)
        ),
    }
)
STOP_BOOKING_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Required(ATTR_LICENSE_PLATE): vol.All(str, vol.Length(min=4, max=16)),
    }
)
CHANGE_BOOKING_TIME_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Required(ATTR_LICENSE_PLATE): vol.All(str, vol.Length(min=4, max=16)),
        vol.Required(ATTR_MINUTES): vol.All(
            vol.Coerce(int), vol.Range(min=-24 * 60, max=24 * 60)
        ),
    }
)


async def _async_coordinators(call: ServiceCall) -> list[ZwolleParkeerloketCoordinator]:
    """Return the coordinator of every account the call targets.

    Raises:
        ServiceValidationError: the call did not target a parking account, or one
            that is not loaded, while the portal is down for example.
    """
    entry_ids = await service.async_extract_config_entry_ids(call)
    entries = [
        entry
        for entry_id in entry_ids
        if (entry := call.hass.config_entries.async_get_entry(entry_id)) is not None
        and entry.domain == DOMAIN
    ]
    if not entries:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="no_target"
        )
    for entry in entries:
        if entry.state is not ConfigEntryState.LOADED:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="account_not_loaded",
                translation_placeholders={"account": entry.title},
            )
    return [entry.runtime_data for entry in entries]


def _describe(
    coordinator: ZwolleParkeerloketCoordinator, reservation: Reservation | None
) -> dict[str, Any]:
    """Describe a booking and the balance that is left, for an action's response.

    ``reservation`` is ``None`` when the portal accepted the request but did not list
    the booking in its answer; the fields are then present but empty.
    """
    plate = reservation.license_plate if reservation is not None else None
    return {
        "config_entry_id": coordinator.config_entry.entry_id,
        "reservation_id": reservation.reservation_id if reservation else None,
        "license_plate": plate.value if plate else None,
        "start": _local_iso(reservation.valid_from) if reservation else None,
        "end": _local_iso(reservation.valid_until) if reservation else None,
        "balance": coordinator.data.media.balance,
    }


def _local_iso(moment: datetime) -> str:
    """Render a moment in Home Assistant's own time zone."""
    return dt_util.as_local(moment).isoformat()


async def _async_start_booking(call: ServiceCall) -> ServiceResponse:
    """Book a parking session starting now."""
    return {
        "bookings": [
            _describe(
                coordinator,
                await coordinator.async_start_booking(
                    call.data[ATTR_LICENSE_PLATE], call.data.get(ATTR_MINUTES)
                ),
            )
            for coordinator in await _async_coordinators(call)
        ]
    }


async def _async_stop_booking(call: ServiceCall) -> ServiceResponse:
    """Cancel the parking session of a licence plate.

    The response describes the session as it was booked, with the balance after the
    refund.
    """
    return {
        "bookings": [
            _describe(
                coordinator,
                await coordinator.async_stop_booking(call.data[ATTR_LICENSE_PLATE]),
            )
            for coordinator in await _async_coordinators(call)
        ]
    }


async def _async_change_booking_time(call: ServiceCall) -> ServiceResponse:
    """Extend or shorten the parking session of a licence plate."""
    return {
        "bookings": [
            _describe(
                coordinator,
                await coordinator.async_change_booking_time(
                    call.data[ATTR_LICENSE_PLATE], call.data[ATTR_MINUTES]
                ),
            )
            for coordinator in await _async_coordinators(call)
        ]
    }


def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions, once per Home Assistant run."""
    hass.services.async_register(
        DOMAIN,
        SERVICE_START_BOOKING,
        _async_start_booking,
        schema=START_BOOKING_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_STOP_BOOKING,
        _async_stop_booking,
        schema=STOP_BOOKING_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CHANGE_BOOKING_TIME,
        _async_change_booking_time,
        schema=CHANGE_BOOKING_TIME_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
