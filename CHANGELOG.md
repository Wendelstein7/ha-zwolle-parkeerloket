# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `start_booking` takes an optional `minutes`, to book for a duration of your choosing. The
  portal books its default first and is then asked to change it; if only that second step
  fails, the error says that the car is booked.
- A "Session end" sensor, with the end time of the car the licence plate sensor names.
- The actions can return the booking (account, id, plate, start and end) and the remaining
  balance.
- The Pincode can be changed from the integration's menu, with **Reconfigure**.

### Changed

- Licence plates in entity attributes are no longer written to the history database. The
  licence plate sensor and the plate field still are, since the plate is their state; the
  readme explains how to exclude them.

### Fixed

- A change the portal may already have applied is never sent again, and every action reads the
  account before it changes anything. A gateway error or a timeout could extend a session, and
  charge for it, twice.
- An action the portal did not confirm in time is reported as such, instead of as "not
  applied", and the account is read again right away.
- A licence plate you typed is no longer replaced when another car leaves.
- A poll that was under way no longer briefly undoes an action.
- A new polling interval takes effect immediately.
- Entities change the moment a session starts or ends, instead of at the next poll.
- Actions on an account that is not loaded give a clear error.
- Times in error messages use Home Assistant's time zone.
- A fault of the portal at login no longer asks for a new Pincode, and a maintenance page
  during setup no longer logs a traceback.
- Credentials rejected during an action start reauthentication right away.
- An upcoming booking can no longer be shortened to before its start.
- Spaces around the Meldnummer are ignored.

## [1.0.2] - 2026-10-26

- Redact the account holder's name and the permit zone from diagnostics. The name can be the
  permit holder's own, and the zone gives away where they live.

## [1.0.1] - 2026-10-04

- Declare `"country": "NL"` in `hacs.json`, marking the integration as Dutch only. HACS needs
  this before it can list a country-specific integration in its default store.

## [1.0.0] - 2026-10-04

First release: monitor and control parking reservations on the Gemeente Zwolle
"Parkeerloket" portal.

- Sensors for the balance, whether a car is parked, how many cars are parked (with every
  booking and its window as attributes), the licence plate the account follows, and the permit
  zone (disabled by default).
- A calendar entity: every reservation as an event, so one car's booking can be cancelled or
  given more or less time from the Calendar panel.
- Buttons to book a session starting now, stop it, and extend or shorten it by 30 minutes, each
  unavailable whenever the portal would refuse the action.
- Actions `start_booking`, `stop_booking` and `change_booking_time`, each naming the car it
  acts on by `license_plate`.
- A licence plate text entity that feeds the book button and mirrors the plate the portal
  reports, while keeping a draft you typed.
- Guardrails for actions that spend balance: no second overlapping booking for one plate,
  extending blocked where the portal blocks it, shortening never ends a session, and the
  portal's bookable window is respected before asking.
- Config flow with Meldnummer/Pincode, reauthentication, and a configurable polling interval.
- English and Dutch translations.
- Home Assistant 2026.3.0 or newer.
