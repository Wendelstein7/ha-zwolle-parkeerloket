"""The licence plate field for the Zwolle Parkeerloket integration.

This entity is both an input and a mirror. Typing into it sets the plate the book
button will use. Whenever a **new booking** becomes the one the entities follow, the
field snaps to its plate, so it reflects what is actually booked after an action. A
draft you typed is otherwise left alone, which means it survives polls, restarts and
other cars leaving.
"""

from __future__ import annotations

from homeassistant.components.text import RestoreText, TextMode
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, MAX_PLATE_INPUT_LENGTH
from .coordinator import ZwolleParkeerloketConfigEntry, ZwolleParkeerloketCoordinator
from .entity import ZwolleParkeerloketEntity
from .models import Reservation, normalise_plate


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ZwolleParkeerloketConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the licence plate field for a parking account."""
    async_add_entities([ZwolleParkeerloketPlateText(entry.runtime_data)])


class ZwolleParkeerloketPlateText(ZwolleParkeerloketEntity, RestoreText):
    """The licence plate to book, mirrored from the portal when it changes."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:car"
    _attr_mode = TextMode.TEXT
    _attr_native_max = MAX_PLATE_INPUT_LENGTH
    _attr_native_min = 0

    def __init__(self, coordinator: ZwolleParkeerloketCoordinator) -> None:
        """Create the licence plate field."""
        super().__init__(coordinator, "plate_draft")
        self._value: str | None = None
        # The bookings already seen, so a new one can be told from a known one that
        # merely became the one to follow because another car left.
        self._known: frozenset[tuple[int, str | None]] = frozenset()

    @property
    def native_value(self) -> str | None:
        """Return the plate to book, or nothing when the field is empty."""
        return self._value

    async def async_set_value(self, value: str) -> None:
        """Store the plate the user typed, normalised.

        The API takes plates without separators and in capitals, so the value is
        normalised rather than stored as typed. Rejecting nonsense here beats
        booking the wrong car later.

        Raises:
            ServiceValidationError: the value is not a plausible licence plate.
        """
        if not value.strip():
            self._set_value(None)
            return
        try:
            plate = normalise_plate(value)
        except ValueError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_plate",
                translation_placeholders={"plate": value},
            ) from err
        self._set_value(plate)

    async def async_added_to_hass(self) -> None:
        """Restore the last draft and take stock of what the portal reports."""
        await super().async_added_to_hass()

        restored = await self.async_get_last_text_data()
        if restored is not None and restored.native_value:
            self._value = restored.native_value

        if not self._value:
            # Nothing typed yet, so show what is booked instead of an empty field.
            self._value = self._remote_plate
        self.coordinator.async_set_plate_draft(self._value)

        # Treat the current state as the baseline: only a later booking mirrors.
        self._known = self._listed

    @callback
    def _handle_coordinator_update(self) -> None:
        """Mirror the plate of a new booking, keeping any draft otherwise."""
        followed = self.coordinator.primary_reservation
        is_new = followed is not None and self._identify(followed) not in self._known
        # Taken stock of first, because setting the value updates the listeners, and
        # this entity is one of them.
        self._known = self._listed
        remote = self._remote_plate
        if is_new and remote is not None:
            self._set_value(remote)
        super()._handle_coordinator_update()

    @staticmethod
    def _identify(reservation: Reservation) -> tuple[int, str | None]:
        """Return what makes a booking the same one as before."""
        plate = reservation.license_plate
        return (reservation.reservation_id, plate.value if plate else None)

    @property
    def _listed(self) -> frozenset[tuple[int, str | None]]:
        """Return the identity of every booking the portal lists."""
        return frozenset(
            self._identify(reservation)
            for reservation in self.coordinator.data.media.reservations
        )

    @property
    def _remote_plate(self) -> str | None:
        """Return the plate of the booking the entities follow.

        That is the car whose session ends soonest, which is the booking the plate
        sensor reports. With several cars parked the field deliberately keeps the
        user's own draft rather than chasing whichever car is closest to leaving.
        """
        reservation = self.coordinator.primary_reservation
        if reservation is None or reservation.license_plate is None:
            return None
        return reservation.license_plate.value

    @callback
    def _set_value(self, plate: str | None) -> None:
        """Store a plate and let the buttons know which plate to book."""
        self._value = plate
        self.coordinator.async_set_plate_draft(plate)
        self.async_write_ha_state()
