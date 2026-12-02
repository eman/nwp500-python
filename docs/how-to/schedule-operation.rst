=======================
Scheduling & Automation
=======================

The NWP500 supports four independent scheduling systems that work
together to manage water heating. This guide covers all of them:
reservations, time of use (TOU), vacation mode, and anti-legionella.

.. contents:: On This Page
   :local:
   :depth: 2

Overview
========

.. list-table:: Scheduling System Comparison
   :header-rows: 1
   :widths: 20 20 20 20 20

   * - System
     - Trigger Type
     - Scope
     - Priority
     - Override Behavior
   * - Reservations
     - Time-based (daily/weekly)
     - Mode/Temperature changes
     - Medium
     - Vacation suspends reservations; reservations override TOU
       (target temperature only, see `Reservations and mode writes
       during a TOU window`_)
   * - TOU
     - Time + Price periods
     - Heating behavior optimization
     - Low-Medium
     - Vacation suspends TOU; Reservations override
   * - Vacation
     - Duration-based
     - Complete suspension with maintenance ops
     - Highest (blocks heating)
     - Overrides all; only anti-legionella and
       freeze protection run
   * - Anti-Legionella
     - Periodic cycle
     - Temperature boost
     - Highest (mandatory maintenance)
     - Runs even during vacation;
       interrupts other modes

All scheduling data is stored on the device and executes locally,
so schedules continue to work even if the internet connection is lost.

Reservations
============

Reservations (also called "scheduled programs") automatically change
your water heater's operating mode and temperature at specific times.

Quick Example
-------------

.. code-block:: python

   import asyncio
   from nwp500 import (
       NavienAuthClient,
       NavienAPIClient,
       NavienMqttClient,
   )
   from nwp500.encoding import build_reservation_entry

   async def main():
       async with NavienAuthClient(
           "email@example.com", "password"
       ) as auth:
           api = NavienAPIClient(auth)
           device = await api.get_first_device()

           entry = build_reservation_entry(
               enabled=True,
               days=["Monday", "Tuesday", "Wednesday",
                     "Thursday", "Friday"],
               hour=6,
               minute=30,
               mode_id=4,         # High Demand
               temperature=60.0   # In user's preferred unit
           )

           mqtt = NavienMqttClient(auth)
           await mqtt.connect()
           await mqtt.update_reservations(
               device, [entry], enabled=True
           )
           await mqtt.disconnect()

   asyncio.run(main())

CLI Usage
---------

View current schedule:

.. code-block:: bash

   # Table format (default)
   nwp-cli reservations get

   # JSON format
   nwp-cli reservations get --json

Add a reservation:

.. code-block:: bash

   nwp-cli reservations add \
     --days "MO,TU,WE,TH,FR" \
     --hour 6 --minute 30 \
     --mode 4 --temp 60

Delete a reservation by index (1-based):

.. code-block:: bash

   nwp-cli reservations delete 2

Update a reservation (only the fields you pass change):

.. code-block:: bash

   # Change temperature only
   nwp-cli reservations update 1 --temp 55

   # Change days and time
   nwp-cli reservations update 1 --days "SA,SU" --hour 8 --minute 0

   # Disable without deleting
   nwp-cli reservations update 1 --disable

Set an entire schedule from JSON:

.. code-block:: bash

   nwp-cli reservations set \
     '[{"hour": 6, "min": 0, "mode": 3, "temp": 60,
        "days": ["MO","TU","WE","TH","FR"]}]'

.. note::

   The ``--days`` option accepts 2-letter abbreviations
   (``MO``, ``TU``, ``WE``, ``TH``, ``FR``, ``SA``, ``SU``),
   full day names (``Monday``, ``Tuesday``, …), or a mix of both.

   Temperatures always use the device's configured unit system.
   The CLI auto-detects whether the device is set to Celsius or
   Fahrenheit.

Pydantic Models
---------------

The library provides ``ReservationEntry`` and ``ReservationSchedule``
models for type-safe reservation handling.

**ReservationEntry**: A single reservation slot:

.. code-block:: python

   from nwp500 import ReservationEntry

   entry = ReservationEntry(
       enable=2, week=62, hour=6, min=30, mode=4, param=120
   )
   entry.enabled       # True
   entry.days          # ['Tue', 'Wed', 'Thu', 'Fri', 'Sat']
   entry.time          # '06:30'
   entry.temperature   # 60.0 (in preferred unit)
   entry.unit          # '°C' or '°F'
   entry.mode_name     # 'High Demand'

**ReservationSchedule**: The full schedule (auto-decodes hex):

.. code-block:: python

   from nwp500 import ReservationSchedule

   # From a device MQTT response (hex-encoded)
   schedule = ReservationSchedule(
       reservationUse=2,
       reservation="023e061e0478"
   )
   schedule.enabled       # True
   schedule.reservation   # [ReservationEntry(...)]

   # From a list of entries
   schedule = ReservationSchedule(
       reservationUse=2,
       reservation=[
           ReservationEntry(
               enable=2, week=62, hour=6, min=30,
               mode=4, param=120
           )
       ]
   )

   # Serialize back to raw fields (for protocol use)
   for entry in schedule.reservation:
       raw = entry.model_dump(
           include={"enable", "week", "hour", "min",
                    "mode", "param"}
       )

Entry Format
------------

Each reservation entry has these fields:

``enable`` (integer)
   Uses the standard device boolean convention:

   * ``1``: disabled (stored but won't execute)
   * ``2``: enabled (reservation will execute)

``week`` (integer)
   Bitfield for days of the week (Monday-first):

   .. list-table::
      :header-rows: 1
      :widths: 15 15 15 15 15 15 15

      * - Mon
        - Tue
        - Wed
        - Thu
        - Fri
        - Sat
        - Sun
      * - bit 6 (64)
        - bit 5 (32)
        - bit 4 (16)
        - bit 3 (8)
        - bit 2 (4)
        - bit 1 (2)
        - bit 7 (128)

   Common values:

   * Weekdays (Mon-Fri): ``124`` (0b01111100)
   * Weekends (Sat+Sun): ``130`` (0b10000010)
   * Every day: ``254`` (0b11111110)
   * Tue-Sat: ``62`` (0b00111110)

``hour`` (integer)
   Hour in 24-hour format (0-23).

``min`` (integer)
   Minute (0-59).

``mode`` (integer)
   Reservation mode (``ReservationMode``):

   * ``1``: Heat Pump Only
   * ``2``: Electric Heater Only
   * ``3``: Energy Saver (Eco)
   * ``4``: High Demand
   * ``5``: Power Off

   There is no vacation reservation mode; use ``set_dhw_mode()`` or the
   ``vacation`` CLI command for vacation.

``param`` (integer)
   Target temperature in **half-degrees Celsius**:

   * Formula: ``celsius = param / 2.0``
   * Examples: 70 → 35 °C (95 °F), 120 → 60 °C (140 °F)
   * Valid range: 35 °C to 65.5 °C (95 °F to 150 °F)

   When using ``build_reservation_entry()``, pass the temperature in
   the user's preferred unit and the conversion is automatic.

Helper Functions
----------------

**build_reservation_entry()**: Create a properly formatted entry:

.. code-block:: python

   from nwp500.encoding import build_reservation_entry

   entry = build_reservation_entry(
       enabled=True,
       days=["Monday", "Tuesday", "Wednesday",
             "Thursday", "Friday"],
       hour=6,
       minute=30,
       mode_id=4,
       temperature=60.0   # In user's preferred unit
   )
   # {'enable': 2, 'week': 124, 'hour': 6, 'min': 30,
   #  'mode': 4, 'param': 120}

The ``days`` parameter accepts:

* Full names: ``"Monday"``, ``"Tuesday"``, …
* 2-letter abbreviations: ``"MO"``, ``"TU"``, ``"WE"``, ``"TH"``,
  ``"FR"``, ``"SA"``, ``"SU"``
* Integer indices: ``0`` (Monday) through ``6`` (Sunday)
* Any mix of the above

**encode_week_bitfield()** / **decode_week_bitfield()**:

.. code-block:: python

   from nwp500.encoding import (
       encode_week_bitfield,
       decode_week_bitfield,
   )

   encode_week_bitfield(["MO", "TU", "WE", "TH", "FR"])
   # 124

   encode_week_bitfield([5, 6])   # Saturday + Sunday
   # 130

   decode_week_bitfield(62)
   # ['Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday']

Managing Reservations
---------------------

The device protocol requires sending the full list of reservations
for every update. Individual add/delete/update
operations work by fetching the current schedule, modifying it, and
sending the full list back.

Low-Level Method (``NavienMqttClient``)
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Use ``update_reservations()`` when you need full control or are managing
multiple entries at once:

.. code-block:: python

   from nwp500.mqtt import NavienMqttClient
   from nwp500.encoding import build_reservation_entry

   reservations = [
       build_reservation_entry(
           enabled=True,
           days=["MO", "TU", "WE", "TH", "FR"],
           hour=6, minute=30,
           mode_id=4, temperature=60.0
       ),
       build_reservation_entry(
           enabled=True,
           days=["SA", "SU"],
           hour=8, minute=0,
           mode_id=3, temperature=55.0
       ),
   ]
   await mqtt.update_reservations(
       device, reservations, enabled=True
   )

``update_reservations()`` and ``update_reservations_confirmed()`` check
every raw entry before anything is sent, and raise
:class:`~nwp500.exceptions.ParameterValidationError` or
:class:`~nwp500.exceptions.RangeValidationError` on a bad one. Each
``param`` must lie within the setpoint range the heater reports in its
feature data (``dhw_temperature_min_raw`` to ``dhw_temperature_max_raw``,
both in half-degrees Celsius like ``param``).

**Disable reservations** (entries are preserved on the device):

.. code-block:: python

   await mqtt.update_reservations(
       device, [], enabled=False
   )

**Request current schedule:**

.. code-block:: python

   await mqtt.request_reservations(device)

**Read the current schedule using models:**

.. code-block:: python

   from nwp500 import ReservationSchedule

   # Subscribe to responses
   def on_reservations(schedule: ReservationSchedule) -> None:
       print(f"Enabled: {schedule.enabled}")
       for entry in schedule.reservation:
           print(f"  {entry.time} - {', '.join(entry.days)}"
                 f" - {entry.temperature}{entry.unit}"
                 f" - {entry.mode_name}")

   await mqtt.subscribe_reservation_response(device, on_reservations)
   await mqtt.request_reservations(device)

CLI Helpers
^^^^^^^^^^^

The CLI provides convenience commands:

**List current reservations:**

.. code-block:: bash

   nwp-cli reservations get      # Formatted table
   nwp-cli reservations get --json  # JSON output

**Add a single reservation:**

.. code-block:: bash

   nwp-cli reservations add --days MO,TU,WE,TH,FR \
     --hour 6 --minute 30 --mode 4 --temperature 60

**Update an existing reservation:**

.. code-block:: bash

   nwp-cli reservations update --mode 3 --temperature 58 1

**Delete a reservation:**

.. code-block:: bash

   nwp-cli reservations delete 1

Library Helpers
^^^^^^^^^^^^^^^^

The library provides convenience functions that abstract the
read-modify-write pattern for individual reservation entries.

**fetch_reservations()**: Retrieve the current schedule:

.. code-block:: python

   from nwp500 import fetch_reservations

   schedule = await fetch_reservations(mqtt, device)
   if schedule is not None:
       print(f"Schedule enabled: {schedule.enabled}")
       for entry in schedule.reservation:
           print(f"  {entry.time} {', '.join(entry.days)}"
                 f", {entry.temperature}{entry.unit}"
                 f", {entry.mode_name}")

**add_reservation()**: Append a new entry to the schedule:

.. code-block:: python

   from nwp500 import add_reservation

   await add_reservation(
       mqtt, device,
       enabled=True,
       days=["MO", "TU", "WE", "TH", "FR"],
       hour=6,
       minute=30,
       mode=4,           # High Demand
       temperature=60.0, # In user's preferred unit
   )

**delete_reservation()**: Remove an entry by 1-based index:

.. code-block:: python

   from nwp500 import delete_reservation

   await delete_reservation(mqtt, device, index=2)

**update_reservation()**: Modify specific fields of an existing entry.
Only the keyword arguments you supply are changed; all others are kept:

.. code-block:: python

   from nwp500 import update_reservation

   # Change temperature only
   await update_reservation(mqtt, device, 1, temperature=55.0)

   # Change days and time
   await update_reservation(mqtt, device, 1, days=["SA", "SU"], hour=8, minute=0)

   # Disable without deleting
   await update_reservation(mqtt, device, 1, enabled=False)

These helpers raise :class:`ValueError` for out-of-range arguments,
:class:`~nwp500.exceptions.RangeValidationError` or
:class:`~nwp500.exceptions.ValidationError` for device-protocol
violations. :func:`fetch_reservations` returns ``None`` on timeout and
logs the failure, while the mutating helpers (:func:`add_reservation`,
:func:`update_reservation`, :func:`delete_reservation`) raise
:class:`TimeoutError` if the device does not respond.


Mode Selection Strategy
-----------------------

Choose the right mode for each time period:

* **Heat Pump (1)**: Lowest cost, slowest recovery. Best for
  off-peak or overnight.
* **Energy Saver (3)**: Balanced hybrid mode. Good for all-day use.
* **High Demand (4)**: Fast recovery, higher cost. Use for scheduled
  peak demand (e.g., morning showers).
* **Electric (2)**: Emergency only. Very high cost, fastest recovery.
  72-hour operation limit.

Common Patterns
---------------

**Weekday vs. weekend:**

.. code-block:: python

   reservations = [
       build_reservation_entry(
           enabled=True,
           days=[0, 1, 2, 3, 4],   # Mon-Fri
           hour=5, minute=30,
           mode_id=4, temperature=60.0
       ),
       build_reservation_entry(
           enabled=True,
           days=[5, 6],             # Sat, Sun
           hour=8, minute=0,
           mode_id=3, temperature=55.0
       ),
   ]

**Energy optimization (4-period weekday):**

.. code-block:: python

   reservations = [
       # 6 AM: High Demand for morning showers
       build_reservation_entry(
           enabled=True, days=["MO","TU","WE","TH","FR"],
           hour=6, minute=0, mode_id=4, temperature=60.0
       ),
       # 9 AM: Switch to Energy Saver
       build_reservation_entry(
           enabled=True, days=["MO","TU","WE","TH","FR"],
           hour=9, minute=0, mode_id=3, temperature=50.0
       ),
       # 5 PM: Heat Pump before peak pricing
       build_reservation_entry(
           enabled=True, days=["MO","TU","WE","TH","FR"],
           hour=17, minute=0, mode_id=1, temperature=55.0
       ),
       # 10 PM: Back to Energy Saver overnight
       build_reservation_entry(
           enabled=True, days=["MO","TU","WE","TH","FR"],
           hour=22, minute=0, mode_id=3, temperature=50.0
       ),
   ]

**Weekend power-off:**

.. code-block:: python

   reservations = [
       # Friday 8 PM: Power off for the weekend
       build_reservation_entry(
           enabled=True, days=["FR"],
           hour=20, minute=0, mode_id=5, temperature=50.0
       ),
       # Sunday 2 PM: Return to Energy Saver
       build_reservation_entry(
           enabled=True, days=["SU"],
           hour=14, minute=0, mode_id=3, temperature=55.0
       ),
   ]

Important Notes
---------------

* The device held at least 32 reservation entries in a device test
  (2026-09-24); larger lists were not tried.
* A list write can be lost with no error: the device keeps its previous
  list (2 of about 30 writes on the unit tested). Read the list back after
  writing; ``update_reservations_confirmed()`` returns ``None`` when the
  device does not echo the new list. A list that did land read back
  within 3-6 s in each of 9 writes.
* A list write starts no heating by itself: none of 8 writes started a
  recovery within 3 minutes, with the tank 2.2 degF below the setpoint.
* Reservations execute at the exact minute specified; the device
  checks every minute.
* In a device test (2026-09-24) six entries fired at their minute, each
  change seen within 5 s, and after a 6-minute power cut the next two
  fired within 3 s of their minute.
* An entry that falls during a power cut is skipped, not run late. The
  list itself survives the cut.
* A setpoint write, by an entry or directly, does not always land by
  the next status poll. Most appeared within one poll (about 10 s); one
  had not landed 16 s later, and a retry given 60 s did. Read the
  setpoint back before acting on it.
* Reservations execute while the device is powered off: in two runs of
  a device test (2026-09-24) an entry fired with the heater powered off
  and turned it on, in the entry's mode.
* A Power Off entry powers the heater off at its minute. The heater
  keeps its own setpoint, not the entry's, and the next entry turns it
  on again.
* Reservations persist through power cycles and internet outages.
* Reservations are suspended when vacation mode is active, and an entry
  skipped in vacation is not run late when it ends.
* Reservations execute normally during TOU periods. However, an entry's
  **mode** does not take effect while a TOU window is in force; only its
  target temperature does. See `Reservations and mode writes during a
  TOU window`_.


Weekly Reservations
===================

A "weekly" schedule is the reservation program above: it writes with ``update_reservations()`` on ``ctrl/rsv/rd`` and
reads with ``request_reservations()``. There is no separate weekly
command.

Recirculation Scheduling
========================

Recirculation schedules are represented by
:class:`~nwp500.models.RecirculationSchedule` and
:class:`~nwp500.models.RecirculationScheduleEntry`. These entries have
the same fields as a reservation entry: a day bitfield, a
time, and ``mode`` as the entry's on/off toggle (``2`` pump on, ``1``
pump off). The write goes to ``ctrl/recirc-rsv/rd`` and asks for the
schedule back on ``recirc-rsv/rd``; the read is
``request_recirculation_schedule()``. Both are gated on the
``recirc_reservation_use`` capability, which a unit can report without
having a recirculation pump fitted. Writes are limited to 20 entries with
in-range fields.

.. code-block:: python

   from nwp500 import RecirculationSchedule, RecirculationScheduleEntry

   schedule = RecirculationSchedule(
       reservationUse=2,
       reservation=[
           # Mon-Fri: pump on at 06:00, off at 08:30
           RecirculationScheduleEntry(enable=2, week=124, hour=6, min=0, mode=2),
           RecirculationScheduleEntry(enable=2, week=124, hour=8, min=30, mode=1),
           # Sat-Sun: pump on at 07:00, off at 09:00
           RecirculationScheduleEntry(enable=2, week=130, hour=7, min=0, mode=2),
           RecirculationScheduleEntry(enable=2, week=130, hour=9, min=0, mode=1),
       ],
   )

   def on_recirculation(schedule: RecirculationSchedule) -> None:
       print("enabled" if schedule.enabled else "disabled")
       for entry in schedule.reservation:
           print(entry.days, entry.time, "on" if entry.pump_on else "off")

   await mqtt.subscribe_recirculation_schedule_response(device, on_recirculation)
   await mqtt.configure_recirculation_schedule(device, schedule)
   await mqtt.request_recirculation_schedule(device)              # read back

The ``mode``/``param`` semantics and the write echo have not been
confirmed on a unit with recirculation fitted.

Use :meth:`nwp500.mqtt.client.NavienMqttClient.set_recirculation_mode` to switch
between always-on, button, schedule, and temperature modes.

CLI: ``nwp-cli recirc-schedule get`` and
``nwp-cli recirc-schedule set '<json array of entries>'``.

Intelligent Scheduling
======================

Intelligent scheduling enables the device's adaptive heating mode.

.. code-block:: python

   await mqtt.enable_intelligent_scheduling(device)

   # Later, return to manual scheduling behavior
   await mqtt.disable_intelligent_scheduling(device)

This mode is separate from standard reservations. Use it when you want the
heater to adapt automatically instead of following only fixed time windows.

Time of Use (TOU)
==================

TOU scheduling allows price-aware heating optimization based on your
utility's electricity rate structure. For the full TOU guide including
OpenEI integration, see :doc:`optimize-tou`.

TOU Period Structure
--------------------

Each TOU period defines a time window with price information:

.. code-block:: python

   {
       "season": 448,        # Bitfield for months
                              # (bit 0=Jan … bit 11=Dec)
                              # 448 = Jun+Jul+Aug
       "week": 124,          # Bitfield for weekdays
                              # (same as reservations)
                              # 124 = Mon-Fri
       "startHour": 9,
       "startMinute": 0,
       "endHour": 17,
       "endMinute": 0,
       "priceMin": 10,       # Minimum price (encoded)
       "priceMax": 25,       # Maximum price (encoded)
       "decimalPoint": 2     # Decimal places
                              # (2 = price/100 for dollars)
   }

Season Bitfield
---------------

Months are encoded as a 12-bit field:

.. list-table::
   :header-rows: 1
   :widths: 8 8 8 8 8 8 8 8 8 8 8 8

   * - Jan
     - Feb
     - Mar
     - Apr
     - May
     - Jun
     - Jul
     - Aug
     - Sep
     - Oct
     - Nov
     - Dec
   * - 1
     - 2
     - 4
     - 8
     - 16
     - 32
     - 64
     - 128
     - 256
     - 512
     - 1024
     - 2048

* Summer (Jun-Aug): ``32 + 64 + 128 = 224``
* Winter (Dec-Feb): ``1 + 2 + 2048 = 2051``
* Year-round: ``4095``

How TOU Works
-------------

1. Device receives time periods with price ranges.
2. **Low-price periods**: Device uses heat pump only.
3. **High-price periods**: Device reduces heating or switches to
   lower-efficiency mode.
4. **Peak periods**: Device may pre-charge the tank before peak to
   minimize peak-time heating.

The device holds at least 20 TOU periods (the most one unit has been
seen to hold). Typical setups:

* **Simple**: 3-4 periods (off-peak, shoulder, on-peak)
* **Moderate**: 6-8 periods (split by season and weekday/weekend)
* **Complex**: 12 or more periods (full seasonal tariff)

.. _reservations and mode writes during a tou window:

Reservations and mode writes during a TOU window
------------------------------------------------

A TOU window does **not** suspend reservations. It does hold back mode
changes, whether they come from a reservation entry or from
``set_operation_mode()``.

This was measured on one NWP500 on the evening of 2026-09-19 (local
time), inside an active peak
window. TOU was enabled, ``tou_status`` was on, and the device's own
in-window marker was present: ``hp_upper_on_temp_setting`` raised to
the setpoint and ``hp_lower_off_diff_temp_setting`` non-zero.

* **A reservation entry's temperature applies on schedule.** An entry for
  19:01 local with ``mode_id=1`` and a 146.3 degF target was written
  with ``update_reservations(..., enabled=True)``. The setpoint moved
  from 141.8 degF to 146.3 degF at the scheduled minute. A second entry
  the same evening did the same.
* **A reservation entry's mode does not.** The same entry with
  ``mode_id=3`` (Energy Saver) moved the setpoint at its scheduled minute.
  ``dhw_operation_setting`` stayed ``HEAT_PUMP`` for the 4.6 minutes
  observed.
* **A direct mode write is held, not discarded.** ``set_operation_mode()``
  to Energy Saver produced no error and no change for two minutes. It
  took effect by the next status poll after TOU was switched off (polls
  were about 10 seconds apart), with nothing else commanded, and the
  upper element came on.

So the priority is Vacation > Reservations > TOU for the target
temperature. A mode change issued in a window may apply later, when the
window is lifted. That includes one that looked like it failed, and it
can start a heating element. **While TOU is enabled, reading
``dhw_operation_setting`` back cannot show whether a mode write took.
Confirm it by what the device does, such as an element running or the
heat source it reports, and do not treat an unconfirmed one as
failed.** See also :doc:`../explanation/heating-elements`.

**Measured since, on the same unit** (local dates and times):

* **An entry scheduled after a window ends fires on its minute.** On
  2026-09-21 at 21:43, 43 minutes after the window closed, an entry
  lowering the setpoint from 141.8 to 137.3 degF took effect at its
  scheduled minute. The device called for heat in the same poll. This is
  one run. See :doc:`../explanation/what-starts-a-recovery`.
* **A held mode survives to the window's natural end.** Energy Saver
  commanded at 17:48 on 2026-09-20, inside the peak, took effect at
  21:00:01, one second after the peak ended, with nothing commanded in
  between. ``dhw_operation_setting`` and the Energy Saver element setting
  changed together at that moment. A mode that looked failed in a window
  can therefore take effect hours later. Here the tank was 18.7 degF above
  its setpoint when it did, so nothing heated; with the tank short, it
  could start an element.
* **A held entry mode lands at the window's end, and a recovery can
  follow.** On 2026-09-24 an entry at 16:30, inside the peak, set Energy
  Saver at the current setpoint. The heater stayed in Heat Pump through
  20:57. At 21:00:05 it switched to Energy Saver and started a recovery:
  the upper element ran for about 3 minutes, then the compressor. The
  window's end alone may have started it; this one run cannot tell them
  apart.
* **Writing** ``HEAT_PUMP`` **over a held mode withdraws it.** On
  2026-09-21, inside the peak, Energy Saver was held for 2 minutes,
  ``HEAT_PUMP`` was written over it, and TOU was then switched off for
  about 90 seconds. Energy Saver never took effect, neither while TOU was
  off nor in the hour after. The control, on 2026-09-19, was a held Energy
  Saver with nothing written over it; it took effect by the next status
  poll after the same release. So a controller that changes its mind
  inside a window
  should write the mode it now wants, rather than leave the held one to
  land.
* **A window opening drops a running element mode.** On 2026-09-19,
  switching TOU on while Energy Saver was running took the device out
  of it within about 11 seconds. The unit's history shows the same at
  every opening with an element mode in force: 18 of 18 from January to
  October 2026, 15 at the window's scheduled start (14:00 or 15:00) and
  3 at TOU being switched back on inside a window, each back to
  ``HEAT_PUMP`` within 2 seconds. Writing the mode again inside the
  window may not bring it back: an element mode written there can be
  held until the window ends, like the writes above. Switching TOU off let
  a held mode take effect (2026-09-19, above).
* ``dhw_operation_setting`` **reports the configured mode, not activity.**
  It has read ``ENERGY_SAVER`` on a mode taking effect both with the tank
  0.36 degF below its setpoint (from the unit's April history) and 18.7
  degF above it (the landing above).

**Limits.** These results come from one device, a few evenings and peak
windows only; the shoulder period was not tested. Each result comes from
one or two runs. It is not settled whether the device holds a mode or
accepts it and masks the read-back. Either way, writing the wanted mode
over it leaves nothing pending. Nor is a held mode a rule the device
always follows: the same unit's history has two switches into an element
mode that took inside the peak window with TOU enabled, and three
element starts there.

Example: Summer 3-Period Schedule
---------------------------------

.. code-block:: python

   # Off-peak: 9 PM to 9 AM weekdays
   off_peak = {
       "season": 224, "week": 31,
       "startHour": 21, "startMinute": 0,
       "endHour": 9, "endMinute": 0,
       "priceMin": 8, "priceMax": 10, "decimalPoint": 2
   }

   # Shoulder: 9 AM to 2 PM weekdays
   shoulder = {
       "season": 224, "week": 31,
       "startHour": 9, "startMinute": 0,
       "endHour": 14, "endMinute": 0,
       "priceMin": 12, "priceMax": 18, "decimalPoint": 2
   }

   # Peak: 2 PM to 9 PM weekdays
   peak = {
       "season": 224, "week": 31,
       "startHour": 14, "startMinute": 0,
       "endHour": 21, "endMinute": 0,
       "priceMin": 20, "priceMax": 35, "decimalPoint": 2
   }


Vacation Mode
=============

Vacation mode suspends heating for 1-99 days. Freeze protection and
anti-seize keep running.

Behavior
--------

When vacation mode is active:

1. **Heating suspended**: no heat pump or electric heating cycles.
2. **Freeze protection**: still active. If temperature drops below
   43 °F (6 °C), electric heating activates briefly.
3. **Anti-seize**: still runs. The manual lists freeze protection and
   anti-seize as examples of the minimal operations that continue; it
   does not say whether an anti-legionella cycle runs during vacation.
4. **Automatic resumption**: heating resumes 9 hours before the
   vacation end date.
5. **Other schedules suspended**: reservations and TOU are paused.

Duration: 1-99 days. The device reports ``vacation_day_setting`` 0 when
no vacation is set.

When to Use
-----------

**Recommended for:**

* Extended absences (week-long trips or longer)
* Seasonal properties
* Emergency shutdown
* Long maintenance periods

**Not recommended for:**

* Weekend trips: use reservations instead
* Work-day absences: use Energy Saver + TOU
* Daily night-time suspension: use reservations with Heat Pump mode


Anti-Legionella
===============

Anti-legionella periodically heats the tank to 140 °F (60 °C) to prevent
Legionella bacteria. It is off by default. When enabled, it runs every 7
days by default, adjustable from 1 to 30 days (User's Information Manual,
section 3.14.2, and the installer settings menu). A mixing valve must be
installed, because the tank water reaches scalding temperature.

CLI Usage
---------

.. code-block:: bash

   # Enable with the default 7-day cycle
   nwp-cli anti-legionella enable --period 7

   # Disable
   nwp-cli anti-legionella disable

   # Check current status
   nwp-cli anti-legionella status

Period Configuration
--------------------

The period is 1-30 days, and the library rejects anything
else. The factory default is 7 days. Navien's manuals give no guidance on
choosing a different period; follow local code or the advice of whoever
is responsible for the water system.

Risk Factors
------------

Anti-legionella is especially important when:

* Hard water areas (mineral deposits harbor bacteria)
* Systems left unused for days (stagnant water)
* Warm climates (25-45 °C ideal for legionella growth)
* Recirculation systems (warm water sitting in pipes)


See Also
========

* :doc:`optimize-tou`: Full TOU guide with OpenEI integration
* :doc:`../reference/python_api/mqtt_client`: MQTT client API reference
* :doc:`maintenance`: Maintenance and OTA operations
* :doc:`../reference/protocol/data_conversions`: Temperature and power field
  conversions
* :doc:`auto-recovery`: Handling temporary connectivity issues
