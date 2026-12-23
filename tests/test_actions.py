"""Tests for the booking actions: service actions, buttons and the plate field."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import Mock

import aiohttp
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.zwolle_parkeerloket.const import API_BASE_URL, DOMAIN
from custom_components.zwolle_parkeerloket.services import (
    SERVICE_CHANGE_BOOKING_TIME,
    SERVICE_START_BOOKING,
    SERVICE_STOP_BOOKING,
)

from .helpers import (
    GETBASE_URL,
    LOGIN_URL,
    MELDNUMMER,
    as_write_response,
    build_account_payload,
    entity_id_for,
    load_fixture,
    reservation_payload,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

CREATE_URL = f"{API_BASE_URL}/api/reservation/create"
UPDATE_URL = f"{API_BASE_URL}/api/reservation/update"
END_URL = f"{API_BASE_URL}/api/reservation/end"

# A Monday morning with nothing booked, a moment inside an hour-long booking, and
# the free window the fixture's reservation sits in.
IDLE = "2026-10-05T10:00:00+00:00"
DURING = "2026-10-05T08:15:00+00:00"
BOOKING = ("2026-10-05T08:00:00Z", "2026-10-05T08:30:00Z")
LONG_BOOKING = ("2026-10-05T08:00:00Z", "2026-10-05T09:00:00Z")


def _register_reads(aioclient_mock: Any, payload: dict[str, Any]) -> None:
    """Answer logging in and reading the account."""
    aioclient_mock.post(LOGIN_URL, json=payload)
    aioclient_mock.post(GETBASE_URL, json=payload)


def _register_writes(aioclient_mock: Any, payload: dict[str, Any]) -> None:
    """Answer every write with the permit the payload describes.

    The mock returns the first registration for a URL, so a test that needs a
    different answer for one endpoint registers that one instead of this helper.
    """
    response = as_write_response(payload)
    for url in (CREATE_URL, UPDATE_URL, END_URL):
        aioclient_mock.post(url, json=response)


def _requests(aioclient_mock: Any, url: str) -> list[dict[str, Any]]:
    """Return the bodies of every request made to one URL."""
    return [
        data
        for _method, request_url, data, _headers in aioclient_mock.mock_calls
        if str(request_url) == url
    ]


def _calls(aioclient_mock: Any, url: str) -> int:
    """Return how many times one URL was requested."""
    return len(_requests(aioclient_mock, url))


async def _setup(
    hass: HomeAssistant, entry: MockConfigEntry, freezer: Any, moment: str
) -> None:
    """Add the entry and set it up at a frozen moment."""
    freezer.move_to(moment)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _entity(hass: HomeAssistant, platform: str, key: str) -> str:
    """Return the entity id of one of our entities."""
    entity_id = entity_id_for(hass, platform, key)
    assert entity_id is not None, f"no entity registered for {platform}.{key}"
    return entity_id


def _state(hass: HomeAssistant, platform: str, key: str) -> str | None:
    """Return the state of one of our entities."""
    state = hass.states.get(_entity(hass, platform, key))
    assert state is not None
    return state.state


def _is_unavailable(hass: HomeAssistant, platform: str, key: str) -> bool:
    """Return whether an entity is currently unavailable."""
    return _state(hass, platform, key) == "unavailable"


async def _call(
    hass: HomeAssistant,
    service: str,
    data: dict[str, Any] | None = None,
    *,
    return_response: bool = False,
) -> Any:
    """Call one of our actions, targeting the test account's device."""
    return await hass.services.async_call(
        DOMAIN,
        service,
        {**(data or {}), "device_id": _device_id(hass)},
        blocking=True,
        return_response=return_response,
    )


def _device_id(hass: HomeAssistant) -> str:
    """Return the device id every entity of the test account belongs to."""
    entry = er.async_get(hass).async_get(_entity(hass, "sensor", "balance"))
    assert entry is not None and entry.device_id is not None
    return entry.device_id


def _bookings(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Return the reservations the bookings sensor reports."""
    state = hass.states.get(_entity(hass, "sensor", "bookings"))
    assert state is not None
    return state.attributes["reservations"]


async def _set_plate(hass: HomeAssistant, value: str) -> None:
    """Type a value into the licence plate field."""
    await hass.services.async_call(
        "text",
        "set_value",
        {"entity_id": _entity(hass, "text", "plate_draft"), "value": value},
        blocking=True,
    )


async def _press(hass: HomeAssistant, key: str) -> None:
    """Press one of the buttons."""
    await hass.services.async_call(
        "button", "press", {"entity_id": _entity(hass, "button", key)}, blocking=True
    )


# --- starting a booking ------------------------------------------------------


async def test_start_booking_sends_the_plate_without_dates(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """Booking now omits the dates so the portal picks the start itself."""
    _register_reads(aioclient_mock, build_account_payload())
    _register_writes(aioclient_mock, build_account_payload())
    await _setup(hass, account_entry, freezer, IDLE)

    await _call(hass, SERVICE_START_BOOKING, {"license_plate": "aa-11-bb"})

    body = _requests(aioclient_mock, CREATE_URL)[0]
    assert body["LicensePlate"]["Value"] == "AA11BB", "the plate must be normalised"
    assert body["permitMediaCode"] == MELDNUMMER
    assert "DateFrom" not in body
    assert "DateUntil" not in body


async def test_start_booking_applies_the_response_without_reading_again(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """The account is read before booking; the response carries the state after it."""
    booked = build_account_payload(
        balance=7080, reservation=("2026-10-05T10:00:00Z", "2026-10-05T11:00:00Z")
    )
    _register_reads(aioclient_mock, build_account_payload())
    _register_writes(aioclient_mock, booked)
    await _setup(hass, account_entry, freezer, IDLE)
    reads_before = _calls(aioclient_mock, GETBASE_URL)

    await _call(hass, SERVICE_START_BOOKING, {"license_plate": "AA11BB"})
    await hass.async_block_till_done()

    assert _calls(aioclient_mock, GETBASE_URL) == reads_before + 1
    assert _state(hass, "binary_sensor", "parking_active") == "on"
    assert _state(hass, "sensor", "plate") == "AA11BB"
    assert _state(hass, "sensor", "balance") == "118.0"


async def test_start_booking_requires_a_plate(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """The plate names the booking, so the action demands one.

    The portal keeps several reservations at once, so an action that did not name
    a car could act on the wrong one. Home Assistant rejects the call before our
    code runs, so nothing reaches the portal. The exception type is left open
    because it comes from Home Assistant's own field validation.
    """
    _register_reads(aioclient_mock, build_account_payload())
    _register_writes(aioclient_mock, build_account_payload())
    await _setup(hass, account_entry, freezer, IDLE)

    with pytest.raises(Exception, match="license_plate"):
        await _call(hass, SERVICE_START_BOOKING)

    assert not _requests(aioclient_mock, CREATE_URL)


async def test_start_booking_with_an_impossible_plate_is_refused(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """A plate that cannot be real is rejected before it reaches the portal.

    The value is long enough to satisfy the schema, so it is our own validation
    that turns it down rather than Home Assistant's field length check.
    """
    _register_reads(aioclient_mock, build_account_payload())
    _register_writes(aioclient_mock, build_account_payload())
    await _setup(hass, account_entry, freezer, IDLE)

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, SERVICE_START_BOOKING, {"license_plate": "!!!!"})

    assert err.value.translation_key == "invalid_plate"
    assert err.value.translation_placeholders["plate"] == "!!!!"
    assert not _requests(aioclient_mock, CREATE_URL)


async def test_start_booking_refuses_a_plate_that_is_already_parked(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """The portal refuses two overlapping bookings for one plate, and so do we.

    Checking first means the user gets a clear message instead of a round trip
    that was always going to be rejected.
    """
    _register_reads(aioclient_mock, build_account_payload(reservation=BOOKING))
    _register_writes(aioclient_mock, build_account_payload(reservation=BOOKING))
    await _setup(hass, account_entry, freezer, DURING)

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, SERVICE_START_BOOKING, {"license_plate": "AA11BB"})

    assert err.value.translation_key == "plate_already_parked"
    assert err.value.translation_placeholders["plate"] == "AA11BB"
    assert not _requests(aioclient_mock, CREATE_URL)


async def test_start_booking_allows_a_second_car(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """A different plate may be parked while another car is parked."""
    _register_reads(aioclient_mock, build_account_payload(reservation=BOOKING))
    _register_writes(aioclient_mock, build_account_payload(reservation=BOOKING))
    await _setup(hass, account_entry, freezer, DURING)

    await _call(hass, SERVICE_START_BOOKING, {"license_plate": "CC22DD"})

    assert _requests(aioclient_mock, CREATE_URL)[0]["LicensePlate"]["Value"] == "CC22DD"


async def test_start_booking_rejection_from_the_portal_is_reported(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """A business error from the portal becomes a message the user can act on."""
    _register_reads(aioclient_mock, build_account_payload())
    aioclient_mock.post(CREATE_URL, json=load_fixture("business_error.json"))
    await _setup(hass, account_entry, freezer, IDLE)

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, SERVICE_START_BOOKING, {"license_plate": "AA11BB"})

    assert err.value.translation_key == "reservation_rejected_time"
    assert "starttijd" in err.value.translation_placeholders["message"]


async def test_a_same_plate_race_is_reported_in_the_portal_s_words(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """The portal can refuse a plate that is not parked here yet.

    Our own check only knows what the last poll returned, so if another client
    books the same plate in between, the portal is the one that says no. Its
    wording is passed through rather than guessed at.
    """
    _register_reads(aioclient_mock, build_account_payload())
    aioclient_mock.post(
        CREATE_URL,
        json={
            "ErrorMessage": (
                "Het opgegeven kenteken is reeds in gebruik in een overlappende reservering"
            ),
            "Result": 24,
        },
    )
    await _setup(hass, account_entry, freezer, IDLE)

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, SERVICE_START_BOOKING, {"license_plate": "AA11BB"})

    assert err.value.translation_key == "portal_rejected"
    assert "overlappende" in err.value.translation_placeholders["message"]


async def test_actions_need_one_of_our_accounts(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """Targeting something that is not a parking account is refused."""
    _register_reads(aioclient_mock, build_account_payload())
    _register_writes(aioclient_mock, build_account_payload())
    await _setup(hass, account_entry, freezer, IDLE)

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_STOP_BOOKING,
            {"entity_id": "sensor.something_else_entirely", "license_plate": "AA11BB"},
            blocking=True,
        )

    assert err.value.translation_key == "no_target"
    assert not _requests(aioclient_mock, END_URL)


# --- stopping a booking ------------------------------------------------------


async def test_stop_booking_cancels_the_named_plate(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """Cancelling sends the reservation id of the plate, and applies the response."""
    _register_reads(aioclient_mock, build_account_payload(reservation=BOOKING))
    _register_writes(aioclient_mock, build_account_payload(balance=7200))
    await _setup(hass, account_entry, freezer, DURING)
    assert _state(hass, "binary_sensor", "parking_active") == "on"

    await _call(hass, SERVICE_STOP_BOOKING, {"license_plate": "aa-11-bb"})
    await hass.async_block_till_done()

    body = _requests(aioclient_mock, END_URL)[0]
    assert body["ReservationID"] == 555001
    assert body["permitMediaCode"] == MELDNUMMER
    assert _state(hass, "binary_sensor", "parking_active") == "off"
    assert _state(hass, "sensor", "balance") == "120.0"


async def test_stop_booking_without_a_reservation_is_refused(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """There is nothing to cancel when that plate is not parked."""
    _register_reads(aioclient_mock, build_account_payload())
    _register_writes(aioclient_mock, build_account_payload())
    await _setup(hass, account_entry, freezer, IDLE)

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, SERVICE_STOP_BOOKING, {"license_plate": "AA11BB"})

    assert err.value.translation_key == "no_booking_for_plate"
    assert err.value.translation_placeholders["plate"] == "AA11BB"
    assert not _requests(aioclient_mock, END_URL)


async def test_stop_booking_only_cancels_the_plate_it_was_given(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """With two cars parked, the plate decides which one is cancelled."""
    other = reservation_payload(
        reservation_id=555002,
        plate="CC22DD",
        valid_from=BOOKING[0],
        valid_until=BOOKING[1],
    )
    payload = build_account_payload(reservation=BOOKING, also_reserved=[other])
    _register_reads(aioclient_mock, payload)
    _register_writes(aioclient_mock, payload)
    await _setup(hass, account_entry, freezer, DURING)

    await _call(hass, SERVICE_STOP_BOOKING, {"license_plate": "CC22DD"})

    assert _requests(aioclient_mock, END_URL)[0]["ReservationID"] == 555002


# --- changing the duration ---------------------------------------------------


async def test_change_booking_time_extends(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """A positive number of minutes is sent as a delta, and the result is applied."""
    _register_reads(aioclient_mock, build_account_payload(reservation=BOOKING))
    _register_writes(aioclient_mock, build_account_payload(reservation=LONG_BOOKING))
    await _setup(hass, account_entry, freezer, DURING)

    await _call(
        hass, SERVICE_CHANGE_BOOKING_TIME, {"license_plate": "AA11BB", "minutes": 30}
    )
    await hass.async_block_till_done()

    body = _requests(aioclient_mock, UPDATE_URL)[0]
    assert body["Minutes"] == 30
    assert body["ReservationID"] == 555001
    assert _bookings(hass)[0]["end"] == "2026-10-05T09:00:00+00:00"


async def test_change_booking_time_shortens(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """A negative number of minutes is sent as it is."""
    _register_reads(aioclient_mock, build_account_payload(reservation=LONG_BOOKING))
    _register_writes(aioclient_mock, build_account_payload(reservation=LONG_BOOKING))
    await _setup(hass, account_entry, freezer, "2026-10-05T08:00:00+00:00")

    await _call(
        hass, SERVICE_CHANGE_BOOKING_TIME, {"license_plate": "AA11BB", "minutes": -20}
    )

    assert _requests(aioclient_mock, UPDATE_URL)[0]["Minutes"] == -20


async def test_shortening_may_not_end_the_session(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """Shortening past the current moment is refused locally, not by the portal."""
    _register_reads(aioclient_mock, build_account_payload(reservation=BOOKING))
    _register_writes(aioclient_mock, build_account_payload(reservation=BOOKING))
    await _setup(hass, account_entry, freezer, DURING)

    with pytest.raises(ServiceValidationError) as err:
        await _call(
            hass,
            SERVICE_CHANGE_BOOKING_TIME,
            {"license_plate": "AA11BB", "minutes": -30},
        )

    assert err.value.translation_key == "cannot_shorten"
    assert err.value.translation_placeholders["minutes"] == "30"
    assert not _requests(aioclient_mock, UPDATE_URL)


async def test_extending_beyond_the_bookable_window_is_refused(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """The portal's published window is respected before asking it."""
    payload = build_account_payload(reservation=BOOKING, horizon="2026-10-05T08:40:00Z")
    _register_reads(aioclient_mock, payload)
    _register_writes(aioclient_mock, payload)
    await _setup(hass, account_entry, freezer, DURING)

    with pytest.raises(ServiceValidationError) as err:
        await _call(
            hass,
            SERVICE_CHANGE_BOOKING_TIME,
            {"license_plate": "AA11BB", "minutes": 30},
        )

    assert err.value.translation_key == "cannot_extend"
    assert err.value.translation_placeholders["minutes"] == "30"
    assert not _requests(aioclient_mock, UPDATE_URL)


async def test_extending_a_restricted_reservation_is_refused(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """The portal lists the reservations it will not prolong."""
    payload = build_account_payload(reservation=BOOKING, restricted_prolong=True)
    _register_reads(aioclient_mock, payload)
    _register_writes(aioclient_mock, payload)
    await _setup(hass, account_entry, freezer, DURING)

    with pytest.raises(ServiceValidationError) as err:
        await _call(
            hass,
            SERVICE_CHANGE_BOOKING_TIME,
            {"license_plate": "AA11BB", "minutes": 30},
        )

    assert err.value.translation_key == "cannot_extend"
    assert not _requests(aioclient_mock, UPDATE_URL)


async def test_changing_without_a_reservation_is_refused(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """There is nothing to change when nothing is booked."""
    _register_reads(aioclient_mock, build_account_payload())
    _register_writes(aioclient_mock, build_account_payload())
    await _setup(hass, account_entry, freezer, IDLE)

    with pytest.raises(ServiceValidationError) as err:
        await _call(
            hass,
            SERVICE_CHANGE_BOOKING_TIME,
            {"license_plate": "AA11BB", "minutes": 30},
        )

    assert err.value.translation_key == "no_booking_for_plate"
    assert err.value.translation_placeholders["plate"] == "AA11BB"
    assert not _requests(aioclient_mock, UPDATE_URL)


async def test_an_unknown_portal_rejection_is_passed_through(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """A rejection we cannot interpret keeps the portal's own message."""
    _register_reads(aioclient_mock, build_account_payload(reservation=BOOKING))
    aioclient_mock.post(
        UPDATE_URL, json={"ErrorMessage": "Onbekende fout", "Result": 99}
    )
    await _setup(hass, account_entry, freezer, DURING)

    with pytest.raises(ServiceValidationError) as err:
        await _call(
            hass,
            SERVICE_CHANGE_BOOKING_TIME,
            {"license_plate": "AA11BB", "minutes": 30},
        )

    assert err.value.translation_key == "portal_rejected"
    assert "Onbekende fout" in err.value.translation_placeholders["message"]


async def test_a_known_portal_rejection_gets_its_own_message(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """A code we understand is translated into something more useful."""
    _register_reads(aioclient_mock, build_account_payload(reservation=BOOKING))
    aioclient_mock.post(
        UPDATE_URL, json={"ErrorMessage": "Het kenteken is niet gevonden", "Result": 33}
    )
    await _setup(hass, account_entry, freezer, DURING)

    with pytest.raises(ServiceValidationError) as err:
        await _call(
            hass,
            SERVICE_CHANGE_BOOKING_TIME,
            {"license_plate": "AA11BB", "minutes": 30},
        )

    assert err.value.translation_key == "plate_not_found"


async def test_a_connection_failure_is_not_reported_as_a_rejection(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """A network problem is a failure, not something the user did wrong."""
    _register_reads(aioclient_mock, build_account_payload(reservation=BOOKING))
    aioclient_mock.post(
        UPDATE_URL, exc=aiohttp.ClientConnectorError(Mock(), OSError("refused"))
    )
    await _setup(hass, account_entry, freezer, DURING)

    with pytest.raises(HomeAssistantError) as err:
        await _call(
            hass,
            SERVICE_CHANGE_BOOKING_TIME,
            {"license_plate": "AA11BB", "minutes": 30},
        )

    assert err.value.translation_key == "cannot_connect_write"


# --- button availability -----------------------------------------------------


async def test_buttons_without_a_booking(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """Nothing to stop or adjust, and booking needs a plate first."""
    _register_reads(aioclient_mock, build_account_payload())
    _register_writes(aioclient_mock, build_account_payload())
    await _setup(hass, account_entry, freezer, IDLE)

    assert _is_unavailable(hass, "button", "book_now"), "no plate to book yet"
    for key in ("stop_booking", "extend_time", "shorten_time"):
        assert _is_unavailable(hass, "button", key)

    await _set_plate(hass, "AA11BB")

    assert not _is_unavailable(hass, "button", "book_now")


async def test_buttons_during_a_booking(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """With one car parked, stop and extend are offered; booking that car is not."""
    _register_reads(aioclient_mock, build_account_payload(reservation=BOOKING))
    _register_writes(aioclient_mock, build_account_payload(reservation=BOOKING))
    await _setup(hass, account_entry, freezer, DURING)
    await _set_plate(hass, "AA11BB")

    # That plate is parked already, and the portal refuses an overlapping booking.
    assert _is_unavailable(hass, "button", "book_now")
    assert not _is_unavailable(hass, "button", "stop_booking")
    assert not _is_unavailable(hass, "button", "extend_time")
    # Shortening by the step would end the session before now.
    assert _is_unavailable(hass, "button", "shorten_time")

    # A different car can still be booked while this one is parked.
    await _set_plate(hass, "CC22DD")

    assert not _is_unavailable(hass, "button", "book_now")


async def test_buttons_step_aside_when_several_cars_are_parked(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """A button cannot name a car, so with two parked it does not act at all.

    Cancelling whichever car happened to come first could cancel the wrong one.
    The calendar and the action services both name a booking, so they take over.
    """
    other = reservation_payload(
        reservation_id=555002,
        plate="CC22DD",
        valid_from=BOOKING[0],
        valid_until=BOOKING[1],
    )
    payload = build_account_payload(reservation=BOOKING, also_reserved=[other])
    _register_reads(aioclient_mock, payload)
    _register_writes(aioclient_mock, payload)
    await _setup(hass, account_entry, freezer, DURING)

    for key in ("stop_booking", "extend_time", "shorten_time"):
        assert _is_unavailable(hass, "button", key), key

    # Booking a third car is still a perfectly clear thing to ask for.
    await _set_plate(hass, "DD44EE")

    assert not _is_unavailable(hass, "button", "book_now")


async def test_shorten_button_is_available_on_a_long_enough_booking(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """An hour-long booking can lose half an hour."""
    _register_reads(aioclient_mock, build_account_payload(reservation=LONG_BOOKING))
    _register_writes(aioclient_mock, build_account_payload(reservation=LONG_BOOKING))
    await _setup(hass, account_entry, freezer, DURING)

    assert not _is_unavailable(hass, "button", "shorten_time")


async def test_extend_button_is_unavailable_when_prolonging_is_restricted(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """The button reflects the portal's own restriction."""
    payload = build_account_payload(reservation=BOOKING, restricted_prolong=True)
    _register_reads(aioclient_mock, payload)
    _register_writes(aioclient_mock, payload)
    await _setup(hass, account_entry, freezer, DURING)

    assert _is_unavailable(hass, "button", "extend_time")


async def test_pressing_the_buttons(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """Each button maps to exactly one portal call."""
    _register_reads(aioclient_mock, build_account_payload(reservation=LONG_BOOKING))
    _register_writes(aioclient_mock, build_account_payload(reservation=LONG_BOOKING))
    await _setup(hass, account_entry, freezer, DURING)

    await _press(hass, "extend_time")
    await _press(hass, "shorten_time")

    assert [body["Minutes"] for body in _requests(aioclient_mock, UPDATE_URL)] == [
        30,
        -30,
    ]

    await _press(hass, "stop_booking")

    assert _requests(aioclient_mock, END_URL)


async def test_pressing_book_uses_the_plate_field(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """The book button books whatever the plate field holds."""
    _register_reads(aioclient_mock, build_account_payload())
    _register_writes(aioclient_mock, build_account_payload())
    await _setup(hass, account_entry, freezer, IDLE)
    await _set_plate(hass, "dd33ee")

    await _press(hass, "book_now")

    assert _requests(aioclient_mock, CREATE_URL)[0]["LicensePlate"]["Value"] == "DD33EE"


# --- the licence plate field -------------------------------------------------


async def test_plate_field_normalises_what_is_typed(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """The field stores the plate in the form the API expects."""
    _register_reads(aioclient_mock, build_account_payload())
    await _setup(hass, account_entry, freezer, IDLE)

    await _set_plate(hass, "aa-11-bb")

    assert _state(hass, "text", "plate_draft") == "AA11BB"


async def test_plate_field_refuses_nonsense(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """A value that cannot be a plate is rejected as it is entered."""
    _register_reads(aioclient_mock, build_account_payload())
    await _setup(hass, account_entry, freezer, IDLE)

    with pytest.raises(ServiceValidationError) as err:
        await _set_plate(hass, "!!")

    assert err.value.translation_key == "invalid_plate"


async def test_plate_field_can_be_cleared(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """Clearing the field leaves nothing to book."""
    _register_reads(aioclient_mock, build_account_payload())
    await _setup(hass, account_entry, freezer, IDLE)
    await _set_plate(hass, "AA11BB")

    await _set_plate(hass, "")

    assert _state(hass, "text", "plate_draft") == "unknown"


async def test_plate_field_shows_what_is_booked(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """With nothing typed, the field shows the plate the portal reports."""
    _register_reads(
        aioclient_mock, build_account_payload(reservation=BOOKING, plate="EE44FF")
    )
    await _setup(hass, account_entry, freezer, DURING)

    assert _state(hass, "text", "plate_draft") == "EE44FF"


async def test_plate_field_keeps_a_draft_while_polling(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """A draft survives polls that repeat the same remote plate."""
    _register_reads(aioclient_mock, build_account_payload(reservation=BOOKING))
    await _setup(hass, account_entry, freezer, DURING)
    await _set_plate(hass, "FF55GG")

    freezer.tick(300)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert _state(hass, "text", "plate_draft") == "FF55GG"


async def test_plate_field_mirrors_a_change_from_the_portal(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """When the portal's plate changes, the field follows it."""
    _register_reads(aioclient_mock, build_account_payload(reservation=BOOKING))
    await _setup(hass, account_entry, freezer, DURING)
    assert _state(hass, "text", "plate_draft") == "AA11BB"

    # The booking is replaced elsewhere, and the next poll reports the new plate.
    aioclient_mock.clear_requests()
    _register_reads(
        aioclient_mock, build_account_payload(reservation=BOOKING, plate="HH66II")
    )
    freezer.tick(300)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert _state(hass, "text", "plate_draft") == "HH66II"


async def test_plate_field_keeps_the_plate_after_the_booking_ends(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """The plate you just used stays available for the next booking."""
    _register_reads(aioclient_mock, build_account_payload(reservation=BOOKING))
    await _setup(hass, account_entry, freezer, DURING)

    aioclient_mock.clear_requests()
    _register_reads(aioclient_mock, build_account_payload())
    freezer.tick(300)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert _state(hass, "text", "plate_draft") == "AA11BB"


async def test_plate_field_restores_a_draft_across_a_reload(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """A typed plate survives a restart of the integration."""
    _register_reads(aioclient_mock, build_account_payload())
    await _setup(hass, account_entry, freezer, IDLE)
    await _set_plate(hass, "JJ77KK")

    assert await hass.config_entries.async_reload(account_entry.entry_id)
    await hass.async_block_till_done()

    assert _state(hass, "text", "plate_draft") == "JJ77KK"


async def test_plate_field_keeps_a_draft_when_another_car_leaves(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """The next car to follow was known already, so it is no reason to mirror it."""
    other = reservation_payload(
        reservation_id=555002,
        plate="CC22DD",
        valid_from=BOOKING[0],
        valid_until="2026-10-05T12:00:00Z",
    )
    _register_reads(
        aioclient_mock,
        build_account_payload(reservation=BOOKING, also_reserved=[other]),
    )
    await _setup(hass, account_entry, freezer, DURING)
    await _set_plate(hass, "EE33FF")

    freezer.move_to("2026-10-05T08:40:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert _state(hass, "sensor", "plate") == "CC22DD"
    assert _state(hass, "text", "plate_draft") == "EE33FF"


# --- a duration for a new booking -------------------------------------------


def _booked(until: str) -> dict[str, Any]:
    """Return the account after booking ``AA11BB`` at ``IDLE``, ending at ``until``."""
    return build_account_payload(reservation=("2026-10-05T10:00:00Z", until))


@pytest.mark.parametrize(
    ("minutes", "difference", "end"),
    [
        (120, 60, "2026-10-05T12:00:00Z"),
        (20, -40, "2026-10-05T10:20:00Z"),
    ],
)
async def test_start_booking_for_a_duration(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
    minutes: int,
    difference: int,
    end: str,
) -> None:
    """The portal books its default of an hour, which is then corrected."""
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    _register_reads(aioclient_mock, build_account_payload())
    aioclient_mock.post(
        CREATE_URL, json=as_write_response(_booked("2026-10-05T11:00:00Z"))
    )
    aioclient_mock.post(UPDATE_URL, json=as_write_response(_booked(end)))
    await _setup(hass, account_entry, freezer, IDLE)

    response = await _call(
        hass,
        SERVICE_START_BOOKING,
        {"license_plate": "AA11BB", "minutes": minutes},
        return_response=True,
    )

    assert _calls(aioclient_mock, CREATE_URL) == 1
    (update,) = _requests(aioclient_mock, UPDATE_URL)
    assert update["Minutes"] == difference
    (booking,) = response["bookings"]
    assert booking == {
        "config_entry_id": account_entry.entry_id,
        "reservation_id": 555001,
        "license_plate": "AA11BB",
        "start": "2026-10-05T12:00:00+02:00",
        "end": "2026-10-05T14:00:00+02:00"
        if minutes == 120
        else "2026-10-05T12:20:00+02:00",
        "balance": 7140,
    }


async def test_the_default_duration_needs_no_second_request(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """Asking for what the portal books anyway changes nothing afterwards."""
    _register_reads(aioclient_mock, build_account_payload())
    aioclient_mock.post(
        CREATE_URL, json=as_write_response(_booked("2026-10-05T11:00:00Z"))
    )
    await _setup(hass, account_entry, freezer, IDLE)

    await _call(hass, SERVICE_START_BOOKING, {"license_plate": "AA11BB", "minutes": 60})

    assert _calls(aioclient_mock, UPDATE_URL) == 0


@pytest.mark.parametrize(
    ("failure", "key"),
    [
        (
            {"json": {"ErrorMessage": "Onvoldoende saldo", "Result": 99}},
            "booked_duration_rejected",
        ),
        ({"exc": TimeoutError}, "booked_duration_unknown"),
        (
            {"exc": aiohttp.ClientConnectorError(Mock(), OSError("refused"))},
            "booked_duration_failed",
        ),
    ],
)
async def test_a_booking_without_its_duration_is_reported_as_booked(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
    failure: dict[str, Any],
    key: str,
) -> None:
    """When only the second step fails, the user must know the car is booked."""
    _register_reads(aioclient_mock, build_account_payload())
    aioclient_mock.post(
        CREATE_URL, json=as_write_response(_booked("2026-10-05T11:00:00Z"))
    )
    aioclient_mock.post(UPDATE_URL, **failure)
    await _setup(hass, account_entry, freezer, IDLE)

    with pytest.raises(HomeAssistantError) as err:
        await _call(
            hass, SERVICE_START_BOOKING, {"license_plate": "AA11BB", "minutes": 120}
        )

    assert err.value.translation_key == key
    assert _calls(aioclient_mock, CREATE_URL) == 1


async def test_a_duration_beyond_the_window_books_nothing(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """What can be known up front is refused before anything is booked."""
    _register_reads(
        aioclient_mock, build_account_payload(horizon="2026-10-05T11:30:00Z")
    )
    await _setup(hass, account_entry, freezer, IDLE)

    with pytest.raises(ServiceValidationError) as err:
        await _call(
            hass, SERVICE_START_BOOKING, {"license_plate": "AA11BB", "minutes": 120}
        )

    assert err.value.translation_key == "beyond_bookable_window"
    assert _calls(aioclient_mock, CREATE_URL) == 0


async def test_stop_and_change_return_the_booking(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """The other actions answer with the booking and the balance too."""
    _register_reads(aioclient_mock, build_account_payload(reservation=LONG_BOOKING))
    aioclient_mock.post(
        UPDATE_URL,
        json=as_write_response(
            build_account_payload(
                reservation=(LONG_BOOKING[0], "2026-10-05T09:30:00Z"), balance=7110
            )
        ),
    )
    aioclient_mock.post(
        END_URL, json=as_write_response(build_account_payload(balance=7190))
    )
    await hass.config.async_set_time_zone("UTC")
    await _setup(hass, account_entry, freezer, DURING)

    changed = await _call(
        hass,
        SERVICE_CHANGE_BOOKING_TIME,
        {"license_plate": "AA11BB", "minutes": 30},
        return_response=True,
    )
    stopped = await _call(
        hass, SERVICE_STOP_BOOKING, {"license_plate": "AA11BB"}, return_response=True
    )

    assert changed["bookings"][0]["end"] == "2026-10-05T09:30:00+00:00"
    assert changed["bookings"][0]["balance"] == 7110
    assert stopped["bookings"][0]["license_plate"] == "AA11BB"
    assert stopped["bookings"][0]["balance"] == 7190


# --- when things go wrong halfway -------------------------------------------


async def test_an_unconfirmed_change_is_not_reported_as_refused(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """After a timeout nobody knows, so the account is read again to find out."""
    _register_reads(aioclient_mock, build_account_payload(reservation=LONG_BOOKING))
    aioclient_mock.post(UPDATE_URL, exc=TimeoutError)
    await _setup(hass, account_entry, freezer, DURING)
    reads = _calls(aioclient_mock, GETBASE_URL)

    with pytest.raises(HomeAssistantError) as err:
        await _call(
            hass,
            SERVICE_CHANGE_BOOKING_TIME,
            {"license_plate": "AA11BB", "minutes": 30},
        )
    await hass.async_block_till_done()

    assert err.value.translation_key == "outcome_unknown"
    assert _calls(aioclient_mock, UPDATE_URL) == 1
    # Once before the change, and once more to see what became of it.
    assert _calls(aioclient_mock, GETBASE_URL) == reads + 2


async def test_a_rejected_login_during_an_action_starts_reauthentication(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """The user is asked for the Pincode right away, not at the next poll."""
    _register_reads(aioclient_mock, build_account_payload(reservation=LONG_BOOKING))
    await _setup(hass, account_entry, freezer, DURING)
    aioclient_mock.clear_requests()
    aioclient_mock.post(GETBASE_URL, status=401)
    aioclient_mock.post(LOGIN_URL, json=load_fixture("login_rejected.json"))

    with pytest.raises(HomeAssistantError) as err:
        await _call(
            hass,
            SERVICE_CHANGE_BOOKING_TIME,
            {"license_plate": "AA11BB", "minutes": 30},
        )
    await hass.async_block_till_done()

    assert err.value.translation_key == "invalid_auth_write"
    (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == "reauth"


async def test_an_action_on_an_unloaded_account_is_explained(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """An account that is not loaded has nothing to act on."""
    _register_reads(aioclient_mock, build_account_payload(reservation=BOOKING))
    await _setup(hass, account_entry, freezer, DURING)
    assert await hass.config_entries.async_unload(account_entry.entry_id)
    assert account_entry.state is ConfigEntryState.NOT_LOADED

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, SERVICE_STOP_BOOKING, {"license_plate": "AA11BB"})

    assert err.value.translation_key == "account_not_loaded"


async def test_a_poll_that_was_under_way_does_not_undo_an_action(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """A poll answered before the change must not bring the booking back."""
    _register_reads(aioclient_mock, build_account_payload(reservation=LONG_BOOKING))
    _register_writes(aioclient_mock, build_account_payload())
    await _setup(hass, account_entry, freezer, DURING)
    coordinator = account_entry.runtime_data
    read = coordinator.client.async_get_account
    answered = asyncio.Event()
    delivered = asyncio.Event()

    async def slow_read() -> Any:
        account = await read()
        answered.set()
        await delivered.wait()
        return account

    coordinator.client.async_get_account = slow_read
    poll = hass.async_create_task(coordinator.async_refresh())
    await answered.wait()
    stop = hass.async_create_task(coordinator.async_stop_booking("AA11BB"))
    for _ in range(20):
        await asyncio.sleep(0)
    delivered.set()
    await poll
    await stop

    assert coordinator.data.media.reservations == ()


async def test_errors_name_times_in_the_configured_time_zone(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """The system may run in UTC while Home Assistant does not."""
    await hass.config.async_set_time_zone("Asia/Tokyo")
    _register_reads(
        aioclient_mock,
        build_account_payload(reservation=LONG_BOOKING, restricted_prolong=True),
    )
    await _setup(hass, account_entry, freezer, DURING)

    with pytest.raises(ServiceValidationError) as err:
        await _call(
            hass,
            SERVICE_CHANGE_BOOKING_TIME,
            {"license_plate": "AA11BB", "minutes": 30},
        )

    assert err.value.translation_placeholders is not None
    assert err.value.translation_placeholders["until"] == "18:00"


@pytest.mark.parametrize("applied", [True, False])
async def test_a_queued_change_first_looks_what_the_unconfirmed_one_did(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
    applied: bool,
) -> None:
    """Saving the same change twice while the first times out never charges twice."""
    before = build_account_payload(reservation=LONG_BOOKING)
    after = build_account_payload(reservation=(LONG_BOOKING[0], "2026-10-05T09:30:00Z"))
    _register_reads(aioclient_mock, before)
    await _setup(hass, account_entry, freezer, DURING)
    coordinator = account_entry.runtime_data
    reservation = coordinator.primary_reservation

    async def time_out_slowly(_method: str, _url: Any, _data: Any) -> None:
        """Give up only after the second change has started waiting."""
        for _ in range(20):
            await asyncio.sleep(0)
        aioclient_mock.clear_requests()
        aioclient_mock.post(UPDATE_URL, exc=TimeoutError)
        aioclient_mock.post(GETBASE_URL, json=after if applied else before)
        sent.append(UPDATE_URL)
        raise TimeoutError

    sent: list[str] = []
    aioclient_mock.clear_requests()
    aioclient_mock.post(GETBASE_URL, json=before)
    aioclient_mock.post(UPDATE_URL, side_effect=time_out_slowly)
    results = await asyncio.gather(
        coordinator.async_change_reservation_time(reservation, 30),
        coordinator.async_change_reservation_time(reservation, 30),
        return_exceptions=True,
    )
    await hass.async_block_till_done()

    sent += _requests(aioclient_mock, UPDATE_URL)
    # Only when the first change turns out not to have happened is there a second.
    assert len(sent) == (1 if applied else 2)
    assert [result.translation_key for result in results] == [
        "outcome_unknown",
        "booking_changed" if applied else "outcome_unknown",
    ]


async def test_nothing_is_changed_while_the_last_outcome_is_unknown(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """While the account cannot be read, a next action would be a guess."""
    _register_reads(aioclient_mock, build_account_payload(reservation=LONG_BOOKING))
    await _setup(hass, account_entry, freezer, DURING)
    aioclient_mock.post(UPDATE_URL, exc=TimeoutError)
    data = {"license_plate": "AA11BB", "minutes": 30}

    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, SERVICE_CHANGE_BOOKING_TIME, data)
    assert err.value.translation_key == "outcome_unknown"
    await hass.async_block_till_done()

    aioclient_mock.clear_requests()
    aioclient_mock.post(UPDATE_URL, exc=TimeoutError)
    aioclient_mock.post(GETBASE_URL, exc=TimeoutError)
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, SERVICE_CHANGE_BOOKING_TIME, data)

    assert err.value.translation_key == "cannot_connect_write"
    assert _calls(aioclient_mock, UPDATE_URL) == 0


async def test_a_new_booking_missing_from_the_answer_is_looked_up(
    hass: HomeAssistant,
    aioclient_mock: Any,
    account_entry: MockConfigEntry,
    freezer: Any,
) -> None:
    """The car is booked, so the error must not suggest trying again."""
    _register_reads(aioclient_mock, build_account_payload())
    _register_writes(aioclient_mock, build_account_payload())
    await _setup(hass, account_entry, freezer, IDLE)
    reads = _calls(aioclient_mock, GETBASE_URL)

    with pytest.raises(HomeAssistantError) as err:
        await _call(
            hass, SERVICE_START_BOOKING, {"license_plate": "AA11BB", "minutes": 120}
        )
    await hass.async_block_till_done()

    assert err.value.translation_key == "booked_duration_unknown"
    # Once before booking, and once more to find the booking.
    assert _calls(aioclient_mock, GETBASE_URL) == reads + 2
