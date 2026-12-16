===================
Simulate the Heater
===================

Predict what the heater will do over the next hours, and evaluate a
setpoint, mode, reservation or TOU change before you send it. The
simulator, ``nwp500.sim``, is described in :doc:`/explanation/simulator`;
every input it takes is listed in :doc:`/reference/simulator-inputs`.

.. contents::
   :local:
   :depth: 1


Install the extra
=================

.. code-block:: bash

   pip install nwp500-python[sim]


From the command line
=====================

``nwp-cli simulate`` needs the ``cli`` and ``sim`` extras
(``pip install 'nwp500-python[cli,sim]'``).

**From the heater as it is now.** With no scenario, the heater and its
schedules are read from the device, the air is the heater's own
reading, and the walk runs 24 hours from now:

.. code-block:: bash

   nwp-cli simulate run
   nwp-cli simulate run --hours 8 --ambient 60 --inlet 55

The table lists each heating interval (what started it, its source,
its target, why it stopped and its energy), the energy by source, how
much hot water the tank can deliver at the start, the draw windows and
which of them ran cold, the reasons the answer may be less than it
seems, and every default it used. ``--format json`` prints the whole
result document (``codec.result_to_document``), and ``--format csv``
the tank along the path, one row per point.

**From a scenario file.** ``snapshot`` writes the heater and its
schedules now as a scenario document, with the default parameters for
its tank size. Edit it and replay it as often as you like; with
``--scenario`` and no ``--live``, nothing is read from the device and
no account is needed:

.. code-block:: bash

   nwp-cli simulate snapshot -o now.json
   nwp-cli simulate run --scenario now.json

A snapshot is one instant: it records nothing over time.
``examples/simulator/scenario.json`` is a scenario to start from.

**The heater now, with some of it changed.** With ``--live`` as well,
the device is read and the scenario document is laid over it: an
object merges field by field, and anything else (a list, a number)
replaces what the device gave. This document lowers the setpoint and
keeps the rest of the heater as it is:

.. code-block:: json

   {"schema_version": 1, "scenario": {"settings": {"setpoint_f": 125.0}}}

.. code-block:: bash

   nwp-cli simulate run --live --scenario lower.json

**Each part is chosen on its own:** a flag first, then the scenario
document, then the device.

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - Flag
     - Sets
   * - ``--start ISO``
     - The start, an ISO 8601 instant with its offset. Default: the
       scenario's, then now.
   * - ``--hours N``
     - The horizon. Default: the scenario's, then 24.
   * - ``--tz ZONE``
     - The IANA zone of the schedules' local times, which the heater
       does not report. Default: the scenario's, then this machine's.
   * - ``--ambient T``, ``--inlet T``
     - The air at the heater and the mains water, in your unit
       (``--unit-system``, or the heater's own when it is read).
   * - ``--environment FILE``
     - An ``Environment`` document, in place of ``--ambient``: air
       readings over time, humidity, the inlet.
   * - ``--draws FILE``
     - A ``Loads`` document: the draws, the windows to judge, and any
       circulation.
   * - ``--plan FILE``
     - A ``Commands`` document: setpoint and mode writes, a reservation
       schedule, the TOU switch.
   * - ``--params FILE``
     - A ``HeaterParams`` document (``params.params_to_document``), such
       as your own fitted ones. Default: the scenario's ``params``,
       then the defaults for the heater's tank size, then the 65 gal
       defaults (said on stderr).

The files are the simulator's own documents, in its units (°F, US
gallons), with the fields :doc:`/reference/simulator-inputs` lists. A
plan that lowers the setpoint at 22:00 and turns TOU on:

.. code-block:: json

   {
     "writes": [{"at": "2026-10-18T22:00:00-07:00", "setpoint_f": 120.0}],
     "tou_enabled": true
   }

A read from the device knows nothing of the time before it: when the
compressor last stopped, when the tank last heated. The result names
those defaults. Logging goes to stderr, so ``--format json`` and
``csv`` can be piped.

**The air, its humidity and the inlet from Home Assistant.** The heater
doesn't report the air it stands in while idle (it reads its own
cabinet, about 6 degF warm), the humidity or the mains water. If you
record them in Home Assistant, name the entities in a sources file and
pass it with ``--sources`` (or set ``NWP500_SOURCES``):

.. code-block:: toml

   [home_assistant]
   url = "http://homeassistant.local:8123"
   token_env = "HA_TOKEN"   # the variable holding a long-lived token
   draw_flow_volume = "tank"   # optional: what draw_flow counts

   [home_assistant.entities]
   air = "sensor.beside_the_heater_temperature"
   humidity = "sensor.beside_the_heater_humidity"
   inlet = "sensor.cold_supply_temperature"
   demand = "binary_sensor.hot_water_demand"  # on while hot water is drawn
   circulation_speed = "sensor.circulation_pump_speed"
   circulation_flow = "sensor.circulation_pump_flow"  # the pump's own flow
   weather = "weather.forecast_home"
   draw_flow = "sensor.hot_water_draw_flow"  # the household's draws

   [home_assistant.heater]   # optional: the heater's own entities
   heard = "sensor.water_heater_last_status"
   upper = "sensor.water_heater_upper_tank_temperature"
   lower = "sensor.water_heater_lower_tank_temperature"
   compressor = "binary_sensor.water_heater_compressor"
   ambient = "sensor.water_heater_ambient_temperature"

   [location_air]   # optional: air = damping x outdoor(t - lag) + offset
   damping = 0.638
   lag_hours = 2.0
   offset_f = 24.5

.. code-block:: bash

   export HA_TOKEN=...   # Profile > Security > Long-lived access tokens
   nwp-cli simulate run --sources sources.toml

Every entity is optional, and the token never goes in the file. The
``url`` is the one Home Assistant answers on (``https://`` if it uses
TLS); redirects aren't followed. With the heater read live, the sources
give:

- **the air:** the hourly forecast projected through the
  ``[location_air]`` model, shifted to pass through a reading beside the
  heater that is at most an hour old; without a fresh one, the
  projection is unshifted. Without a ``[location_air]`` model, one is
  fitted on the last 3 days of the ``air`` entity's readings against
  the ``weather`` entity's outdoor temperature. Without an ``air``
  entity, or one that gives no fit, the ``[home_assistant.heater]``
  table's ``ambient`` reading while its ``compressor`` runs is fitted
  instead, and the projection is shifted to pass through its newest
  such reading. It is used when the
  readings span a day and follow the outdoor air at r 0.5 or more; a
  note gives the fit. Otherwise, and without a ``weather`` entity, the
  reading beside the heater is held over the span;
- **the humidity:** a reading at most an hour old;
- **the inlet:** the plateau of the long draws (11 minutes or more,
  circulation off) in the last 72 hours, from the inlet probe and the
  ``demand`` entity: a binary sensor that is on while the household
  draws hot water, with the circulation's water not among its draws. A
  circulation pump with no speed reading leaves no estimate, and a draw
  before its first reading is skipped;
- **the tank's layers:** with the ``[home_assistant.heater]`` table and
  a ``draw_flow`` entity (the household's hot water draw flow, the
  circulation's water not in it; ``draw_flow_volume`` says whether its
  gallons are ``"delivered"`` through the mixing valve, the default, or
  the ``"tank"``'s own water), the layers the last 24 hours leave
  (``sim_home_assistant.HomeAssistantTank``): the heat pump's runs,
  the elements', the draws and the circulation's walked through the
  tank, corrected to the probes as they were read, the probes now laid
  over them. The run starts from them, so the water below the lower
  probe is where the history left it: cold after a draw, hot after a
  recovery, and "deliverable now" reads them (``layers``). Without
  them, or for a scenario that doesn't start now, it starts from the
  profile the two probes stand for, "deliverable now" says
  ``probes``, ``reasons`` says ``tank_profile_estimated``, and a
  warning says why. A scenario whose state names ``layers_f`` keeps
  its own: a list, or null to start from the two probes.

Under "deliverable now", the table gives the bath and the showers the
tank is ready for (``sim.time_to_ready``): the bath ready with its
margin, or how short it is and when the heat pump has it ready; and the
whole showers, as a shower the tank can't finish isn't counted. Both are
volumes past the mixing valve as the house meter reads them, taken
delivered at the parameters' reading at the scenario's start
(``DrawParams.reads_at``: ``meter_reads``, 1 unless set, or the last of
``meter_reads_since`` by then), and the table gives them delivered.
``--bath`` and ``--shower`` give them in the preferred unit; without
them, the parameters' (``ReadinessParams.bath_gal``, 28.7 gal, and
``shower_gal``, 12 gal).

A reading's age is from when Home Assistant last heard the sensor
report (``last_reported``). Over the REST API, Home Assistant serves
that from a copy of the state it keeps until the state changes, and a
report of the same value doesn't renew the copy. So a sensor that has
held one value for over an hour can read as over an hour old, and its part
keeps its default, even while it still reports.

Units come from each entity's ``unit_of_measurement``: the pump's speed
in rpm or Hz. A part that can't be read, or is stale, keeps its
default, and a warning on stderr says why. ``--ambient``, ``--inlet``
and ``--environment`` override what the sources give.

From Python, ``sim_home_assistant.HomeAssistantEnvironment`` reads the
same parts. Given ``heater=``, a ``HeaterEntities`` with ``ambient`` and
``compressor``, it fits the model without an ``air`` entity: on the
heater's own air reading every 10 minutes while the compressor runs,
where the reading was taken 5 minutes or more into the run (earlier it
still reads warm, and idle it reads the cabinet), and not while the sensor was unavailable.
With a model, given or fitted, and no fresh reading beside the heater,
each ``read`` anchors the projection to the heater's newest such
reading from the last hour. ``fitted_air`` holds the fit once ``read``
has run.

A caller that builds a new environment every few minutes needn't refit
each time. Fit on your own cadence, and pass the fit on:

.. code-block:: python

   fitted, notes = await ha.fit_location_air(
       client, entities, now=now, heater=heater_entities
   )   # hourly, say; None (and notes why) without enough history

   environment = ha.HomeAssistantEnvironment(
       client, entities, start=now, until=now + horizon, now=now,
       heater=heater_entities, fitted_air=fitted,
   )

Given ``fitted_air``, the environment projects through it, notes its r
and lag on every ``read``, and doesn't fit again.

The fit, the samples of the heater's air and the inlet's plateau are
CPU work: the fit alone takes about 100 ms on 3 days of 30-second
readings. To keep it off an event loop, pass ``run=``, a callable that
runs a function and awaits its result, to ``fit_location_air`` and
``HomeAssistantEnvironment``. In Home Assistant that is
``hass.async_add_executor_job``. Without it, the work runs inline.


Fetch what the heater reports
=============================

A scenario starts from four things the library already reads:

- the ``DeviceStatus``: the tank thermistors, what is heating, the
  setpoint, the mode, the TOU switch and the air at the heater;
- the ``DeviceFeature``: the tank size, which picks the default
  parameters, and the controller serial the TOU read needs;
- the ``ReservationSchedule``: the weekly reservations;
- the ``TOUInfo``: the TOU price periods.

``nwp500.sim_live`` fetches them and builds a scenario in one call:

.. code-block:: python

   from datetime import UTC, datetime, timedelta

   from nwp500 import sim, sim_live


   async def simulate_now(mqtt, api, device):
       """The next 24 hours, from the heater as it is now (a connected
       ``NavienMqttClient``, a ``NavienAPIClient`` and the device)."""
       composed = await sim_live.compose(
           start=datetime.now(UTC),
           horizon=timedelta(hours=24),
           tz="America/Los_Angeles",  # the zone the heater's clock is set to
           heater=sim_live.LiveHeaterSource(mqtt, device),
           schedules=sim_live.LiveScheduleSource(mqtt, api, device),
       )
       # Without the feature info the tank size is unknown: the 65 gal
       # defaults stand in.
       params = composed.params or sim.default_params()
       return sim.simulate(composed.scenario, params)

``environment=`` and ``loads=`` take any source with an ``async
read()``; ``sim_live.Given(value)`` is one for a value in hand. Without
``environment`` the air is the heater's own reading. A source that
gets no reply raises ``sim_live.LiveReadError``; so does the schedule
source when TOU is on and its periods cannot be read. A missing
feature info leaves ``composed.params`` None (the tank size is
unknown), so the example falls back to ``sim.default_params()``. Change a part with ``composed.scenario.model_copy(update=...)``.

With the status, the feature info, the reservations and the TOU
periods already read some other way, build the same parts from them:
``sim_live.heater_reading(status, feature)`` is what
``LiveHeaterSource`` reads, and ``sim_live.live_schedules(status,
reservations, tou)`` what ``LiveScheduleSource`` reads. Pass either to
``compose`` as ``sim_live.Given(...)``. ``tou`` is the ``TOUInfo`` the
TOU read gives, or the ``TOUPeriod`` list itself; the TOU switch is the
status's. ``live_schedules`` raises ``LiveReadError`` when the status
has TOU on and ``tou`` is None.

To lay a scenario document over the heater as it is now, as
``nwp-cli simulate --scenario ... --live`` does, use ``overlay``:

.. code-block:: python

   built = sim_live.overlay(composed, doc, now=datetime.now(UTC))
   result = sim.simulate(built.scenario, built.params)

Objects merge key by key, and any other value, a list included,
replaces the one under it, so ``{"schema_version": 1, "scenario":
{"settings": {"setpoint_f": 125}}}`` changes the setpoint and keeps
the rest of the heater's settings. A reservation list, in either form,
replaces the one under it whole. A layer's ``commands.tou`` (a plan's
``{"enabled": ...}``) is read as ``tou_enabled`` before it is laid on,
so it replaces a ``tou_enabled`` under it; one layer giving both is
refused. ``composed`` or ``doc`` may be None.
Where neither gives one, the start is ``now``, the horizon 24 hours,
and the zone ``tz=``. The parameters are ``params=``, then the
document's, then the heater's, then the 65 gal defaults (with a note in
``built.notes``). ``replace=`` takes parts that stand in whole for the
scenario's, and ``over=`` parts laid on after them. A document that
doesn't make a scenario raises ``ValueError``.

With the heater's tank layers in hand (``HeaterState.layers_f``, as
its history leaves them, such as the ``layers_f`` of
``HomeAssistantTank.layers``), lay them on with ``with_layers``. It
lays them only on the heater's tank now: a scenario that starts when
the heater's does, with its parameters and its state apart from the
layers. ``heater`` is the heater's own ``Built``, the
one the document was laid over:

.. code-block:: python

   heater = sim_live.overlay(composed, now=now)
   built = sim_live.with_layers(
       sim_live.overlay(composed, doc, now=now), heater, layers_f
   )

For the heater's own scenario, pass it as both:
``sim_live.with_layers(heater, heater, layers_f)``. A document, or
``replace=`` or ``over=``, whose state names ``layers_f`` keeps its own
(``built.layers_given``): a list, or null to walk from the two probes.
``built.notes`` gets ``sim_live.OWN_LAYERS_NOTE`` when the walk reads
the tank from a document's own layers rather than the probes beside
them, and ``sim_live.LAYERS_NOT_USED_NOTE`` when the heater's layers
are left off a scenario that isn't the heater's.

To have the models themselves, read them directly. Each MQTT read is a
request answered on a subscription:

.. code-block:: python

   import asyncio
   import os

   from nwp500 import NavienAPIClient, NavienAuthClient, NavienMqttClient


   async def answer(subscribe, request, device, timeout=15.0):
       """Subscribe, send the request, and return the first reply."""
       reply = asyncio.get_running_loop().create_future()

       def on_reply(value):
           if not reply.done():
               reply.set_result(value)

       await subscribe(device, on_reply)
       await request(device)
       return await asyncio.wait_for(reply, timeout)


   async def fetch():
       async with NavienAuthClient(
           os.environ["NAVIEN_EMAIL"], os.environ["NAVIEN_PASSWORD"]
       ) as auth:
           api = NavienAPIClient(auth)
           device = await api.get_first_device()

           mqtt = NavienMqttClient(auth)
           await mqtt.connect()
           try:
               status = await answer(
                   mqtt.subscribe_device_status,
                   mqtt.request_device_status,
                   device,
               )
               feature = await answer(
                   mqtt.subscribe_device_feature,
                   mqtt.request_device_info,
                   device,
               )
               reservations = await answer(
                   mqtt.subscribe_reservation_response,
                   mqtt.request_reservations,
                   device,
               )
           finally:
               await mqtt.disconnect()

           tou = await api.get_tou_info(
               mac_address=device.device_info.mac_address,
               additional_value=device.device_info.additional_value,
               controller_id=feature.controller_serial_number,
           )
       return status, feature, reservations, tou


   status, feature, reservations, tou = asyncio.run(fetch())

A heater with no TOU plan has no periods to read; pass ``tou=None``
below and leave TOU off.


Build a scenario
================

``nwp500.sim_adapters`` turns those models into a scenario's parts.
The one it cannot fill is the time zone the heater's schedules are in,
which the heater does not report.

.. code-block:: python

   from datetime import UTC, datetime, timedelta

   from nwp500 import sim, sim_adapters as sa

   scenario = sim.Scenario(
       start=datetime.now(UTC),
       horizon=timedelta(hours=24),
       tz="America/Los_Angeles",  # the zone the heater's clock is set to
       state=sa.heater_state(status),
       settings=sa.settings(status),
       schedules=sa.schedules(
           reservations=reservations,
           tou=tou,
           tou_enabled=status.tou_status,
       ),
       environment=sa.environment(status),  # the air at the heater now
   )
   params = sa.params(feature)  # the defaults for this tank size

``start`` must be timezone-aware. ``sa.environment(status)`` holds the
device's reading of the air at its intake for the whole span; a
forecast does better (`Improve accuracy`_).

**TOU.** ``tou`` is the heater's own TOU schedule as the client reads
it: the ``TOUInfo`` from ``get_tou_info``, a ``TOUReservationSchedule``,
or a list of ``TOUPeriod``. Give it whole, the off-peak entries too.
The simulator works out when the heater holds its heat pump from the
entries' prices, so you don't turn them into windows yourself. If you
build the schedules by hand, ``sa.tou_periods(tou)`` gives the periods
alone, for ``sim.Schedules(tou_periods=..., tou_enabled=...)``: the
periods are walked only with the switch on, and it is off unless you
give it (``status.tou_status``).

Within each group of entries that share their months and days, the
windows are the runs of back-to-back entries at the group's highest
price, each price read at its own ``decimal_point``. A run that ends at
23:59 goes on into one that starts at 00:00 where the group's months
and days take in the next day too: a weekday group's 22:00 window ends
at midnight on Friday, since Saturday is not in it. A group at one
price has no window. To see the windows a schedule gives:

.. code-block:: python

   from zoneinfo import ZoneInfo

   from nwp500.sim import schedules

   windows = schedules.tou_windows(
       scenario.schedules.tou_periods,
       ZoneInfo(scenario.tz),
       scenario.start,
       scenario.until,
   )


Work in your units
==================

The simulator itself takes degF and US gallons: its fields end in
``_f`` and ``gallons``. Go through ``sim_adapters`` and you never touch
them; it converts at the boundary, in the library's preferred units
(:doc:`manage-units`):

- What you supply is in the preferred unit: degC and litres after
  ``set_unit_system("metric")``, degF and gallons otherwise.
  ``sa.environment(ambient=..., inlet=...)``, ``sa.loads``, ``sa.write``
  and ``sa.reservation_entry`` take it.
- ``sa.path(result)`` gives the tank along a result in the preferred
  unit, and ``sa.temperature(value)`` and ``sa.volume(value)`` convert
  any other value a result holds. ``sa.temperature_unit()`` and
  ``sa.volume_unit()`` give the symbols.

The examples below work in either unit system; the numbers shown are
in degF.


Run it and read the answer
==========================

.. code-block:: python

   from zoneinfo import ZoneInfo

   result = sim.simulate(scenario, params)

   local = ZoneInfo(scenario.tz)  # instants come back in UTC
   for h in result.heating:
       print(
           f"{h.start.at.astimezone(local):%a %H:%M} {h.source:<10} "
           f"started by {h.start.cause}/{h.start.trigger}, ended "
           f"{h.end.astimezone(local):%H:%M} ({h.stop}), "
           f"{h.input_wh or 0:.0f} Wh"
       )

   print(f"Total: {result.input_wh:.0f} Wh")
   for slot, wh in result.energy_by_slot():
       print(slot, wh)

   unit = sa.temperature_unit()
   for r in sa.path(result)[::30]:
       print(f"{r.at.astimezone(local):%H:%M} "
             f"upper {r.upper:.1f}{unit}, lower {r.lower:.1f}{unit}")

What a result holds:

``result.heating``
   One ``HeatingInterval`` per recovery. ``start.cause`` is ``heater``
   (one of its own triggers, named in ``start.trigger``), ``write`` (a
   setpoint or mode write, its ``id`` in ``start.serves``) or
   ``running`` (it was already heating at the start). ``source`` is
   ``compressor`` or ``element``. ``stop`` is ``target``, ``cap`` (the
   TOU cap ended it, and ``capped`` is true), ``write``, ``mode``,
   ``power`` (a Power Off entry or write powered the heater off),
   ``heat_pump`` (an element heating in the heat pump's place, which the
   heat pump took back), ``envelope`` (the heat pump left its operating
   range) or ``horizon``. ``input_wh`` is its electricity.
``result.heatings``
   The intervals as heatings: an interval starting within a minute
   (``sim.result.CHAINED``) of the end of the one reaching furthest
   before it joins it, such as Electric's lower element after its upper,
   or an element run inside a longer compressor run. Each ``Heating``
   has its ``intervals``, its ``start``, the ``end`` and ``stop`` of the
   interval reaching furthest (``last``), its ``input_wh``, and
   ``at_temperature``: whether it ends with the tank at temperature (at
   its target, at the TOU cap's, or ended by a setpoint write the tank
   had already reached).
``result.fully_heated_at``
   When the tank is first at temperature within the walk: the end of
   the first heating that ends at temperature, or None. The result
   document carries it as ``fully_heated_at``.
``result.compressor_starts``, ``result.element_starts`` and ``result.start_wear_usd``
   When the walk started the compressor, and when it started an element
   and which (``ElementStart``: ``at``, ``zone``). A run under way at
   the walk's start, or resumed from a walk's end, is not a start; a
   compressor run given as starting there, ``running_starts``, is.
   ``start_wear_usd`` is their wear: the compressor's starts times
   ``CompressorParams.start_wear_usd`` plus the elements' times
   ``ElementParams.start_wear_usd``, a source not priced adding
   nothing, None when neither is set. The figures are your estimates;
   ``sim.start_wear_usd`` derives one from the heater's replacement
   cost, its life in years and its starts a day
   (:doc:`/reference/simulator-inputs`). A caller weighing programs
   adds it to each one's electricity, so a program with an extra start
   must save more than its wear. The result document carries all three.
``result.points``
   The tank along the walk, in degF: ``upper_f``, ``lower_f``, the
   setpoint, the mode, and whether it is heating. ``sa.path(result)``
   gives the temperatures in the preferred unit.
``result.writes`` and ``result.mode_writes``
   Every setpoint write and reservation firing, and every mode write, as
   it landed: fired, skipped, held by a TOU window, or withdrawn.
``result.modes``
   The mode in force over each part of the span.
``result.input_wh``, ``energy_by_slot()``, ``energy_by_source()``
   Electricity in total, per clock-aligned slot (an hour by default),
   and per slot split into compressor and element.

Then check what the answer rests on:

.. code-block:: python

   print(result.defaults_used)  # e.g. ('humidity=50.0', 'inlet_f=58.0', ...)
   print(result.reasons)        # e.g. ('tou_cap_projected',)

``defaults_used`` names every input the simulator had to assume.
``reasons`` names what it could not model, such as a reservation that
powers the heater off (``reservation_mode_not_modelled``). Each entry in either
list is a limit on the answer, and most can be removed by supplying the
input (:doc:`/reference/simulator-inputs`).


Evaluate a change before sending it
===================================

A scenario is a frozen value, so a "what if" is a copy with its
``commands`` set. Compare it with the scenario as it stands:

.. code-block:: python

   at = scenario.start + timedelta(hours=2)

   # A setpoint and a mode write, at an instant.
   eco = scenario.model_copy(update={"commands": sim.Commands(
       writes=(sa.write(at, setpoint=130.0, mode=3),),  # Energy Saver
   )})

   # TOU switched off at the start.
   no_tou = scenario.model_copy(update={"commands": sim.Commands(
       tou_enabled=False,
   )})

   # A different reservation schedule, written at the start: weekdays
   # at 05:30, High Demand at 140.
   weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
   early = scenario.model_copy(update={"commands": sim.Commands(
       reservations=(
           sa.reservation_entry(
               days=weekdays, hour=5, minute=30,
               mode=4, temperature=140.0,  # High Demand
           ),
       ),
   )})

   base = sim.simulate(scenario, params).input_wh
   for name, s in [("eco", eco), ("no TOU", no_tou), ("early", early)]:
       print(name, sim.simulate(s, params).input_wh - base, "Wh")

Modes are ``DhwOperationSetting`` values: 1 Heat Pump, 2 Electric,
3 Energy Saver, 4 High Demand, 5 Vacation, 6 Power Off. A write must
fall inside the scenario's span. ``sa.reservation_entry`` builds an
entry as ``build_reservation_entry`` builds one for the device
(:doc:`schedule-operation`), with the same range check.

A heater already in Vacation or Power Off starts no heating. A write
into Vacation is not modelled: it is left out, and ``reasons`` says so
(``write_mode_not_modelled``), as does an entry with a mode id other
than 1-5 (``reservation_mode_not_modelled``). A Power Off write or entry
powers the heater off at its instant: what runs stops (``stop``
``power``), the heater keeps its own setpoint, and the tank coasts until
an entry or a direct mode write turns it on
(:doc:`/reference/simulator-inputs`, "Power Off entries"). ``input_wh``
is None when an interval's energy could not be priced.

Reservation entries can be given as the device holds them. Pass the
list read with ``request_reservations`` (``schedule.reservation``), or
entries in the device's six fields, and the simulator reads them:

.. code-block:: python

   device_entries = [
       {"enable": 2, "week": 124, "hour": 5, "min": 30,
        "mode": 4, "param": 120},   # weekdays 05:30, High Demand, 60 degC
   ]
   as_read = scenario.model_copy(update={"commands": sim.Commands(
       reservations=device_entries,
   )})
   # And back to the form update_reservations writes:
   [e.to_device() for e in as_read.commands.reservations]

A plan's other commands are taken in the keys the heater profile lists
(``sim.profile.COMMAND_KEYS``), each set at the start:

.. code-block:: python

   away = scenario.model_copy(update={"commands": sim.Commands.model_validate({
       "vacation": {"days": 3},
       "tou": {"enabled": True},
       "anti_legionella": {"enabled": False},
   })})
   result = sim.simulate(away, params)

``power`` off and a vacation that lasts the whole span are walked: the
heater starts no heating, as it does when it starts in Power Off or
Vacation. A command the walk cannot follow (a vacation whose return
falls inside the span, power on from Power Off, anti-legionella or
demand response turned on) is left out and named in ``reasons``, such
as ``vacation_not_modelled``. :doc:`/reference/simulator-inputs` gives
each command's rule.


Walk the hours many plans share once
====================================

Plans weighed against each other often start from the same tank and
differ only from some instant on. Walk the hours before it once, and
start each plan from that walk's end:

.. code-block:: python

   differs_at = ...  # where the plans first differ, on a ten-minute mark
   head = sim.simulate(
       scenario.model_copy(update={"horizon": differs_at - scenario.start}),
       params,
       commands_until=scenario.until,
   )
   for commands in plans:
       rest = scenario.model_copy(update={
           "start": differs_at,
           "horizon": scenario.until - differs_at,
           "state": head.end_state,
           "history": head.end_history,
           "settings": head.end_settings,
           "commands": commands,
       })
       r = sim.simulate(rest, params, commands_until=scenario.until)

A walk from another's end (``end_state``, ``end_history``,
``end_settings``) goes on as the one walk would have past that instant.
``end_settings`` carries a setpoint or a mode written in the shared
hours; without it the first settings are written again at
``differs_at``.

``end_state.compressor_running_since`` is when the compressor running
at the walk's end started, however many walks ago, for a rule that
counts a run's age (a minimum run before a setpoint is lowered). It is
None with no compressor running, and for a run that was going before
the first walk unless that walk's state gave its start.

Cut on a ten-minute mark of the clock (12:00, 12:10): the walk's steps
end there, and ``r``'s points are then the whole walk's from
``differs_at``: exactly with one air temperature
(``Environment.ambient_f`` a number), and to about 1e-11 °F with a
series of them. Cut anywhere else and the steps fall differently, so
the points differ in their last digits.

``r`` holds the electricity and the heating of its own span, and
``head`` those of the shared hours. Each walk reads every window in its
loads, one that opened before its start from its start. Read a
window's result from the walk it opens in, and for a window open across
``differs_at`` read ``depleted`` from both walks. Pass ``simulate`` the
same keyword inputs for both; ``commands_until`` is the whole span's
end, so a vacation is judged as the one walk would judge it.

Walk one scenario as many short steps
=====================================

A planner that tries many programs walks one scenario as thousands of
short steps, many of them from the same state. ``sim.Walker`` makes
what depends on the scenario and the parameters once, and each step
goes on from another in memory:

.. code-block:: python

   walker = sim.Walker(scenario, params)
   first = walker.step(None, scenario.start + timedelta(hours=1))

   # Two programs from the same state.
   until = first.until + timedelta(minutes=30)
   as_is = walker.step(first, until)
   raised = walker.step(
       first,
       until,
       commands=sim.Commands(
           writes=(sim.Write(at=first.until, setpoint_f=140.0),)
       ),
   )

``step(None, until)`` walks from the scenario's start, and
``step(a_step, until)`` from where that step ended. A step is not used
up: any number of steps go on from it. ``step.result`` is the
``SimulationResult`` of its span, and ``step.end_state``,
``end_history`` and ``end_settings`` are the heater at its end.

The walker takes of the scenario's loads what falls in each step, so
the scenario holds the whole span's draws and windows and you don't cut
them. ``commands`` are the step's own, in place of the scenario's; of
either, the writes inside the step are made. ``Walker`` takes
``simulate``'s keyword inputs (``recovery``, ``active_step``,
``inlet_measured``).

Cut on ten-minute marks of the clock (12:00, 12:10), the steps end to
end are the scenario walked whole by ``simulate``: the same points and
electricity, with one air temperature or a series of them. Two things
are read over the whole chain:

- ``walker.heating(step)`` gives the heating intervals from the
  scenario's start to the step's end, a recovery that runs across
  steps as one interval. Its electricity is the steps' summed, so it
  matches the whole walk's to rounding.
- ``walker.windows(step)`` reads the scenario's draw windows as the
  whole walk reads them, each from its own onset.
  ``step.result.windows`` reads a window over that step alone: cut a
  step at a window's start and its onset figures (the tank, the
  deliverable gallons, the margin) are the whole walk's.

A resumed step costs the walk itself plus about half a millisecond,
where a resumed ``simulate`` call costs 3 to 9 ms more than the walk.

Weigh several writes from one start
===================================

``sim.simulate_many`` answers several scenarios in one call, each
exactly as ``simulate`` would. Give it the alternatives from one start:

.. code-block:: python

   def written(**settings):
       return scenario.model_copy(
           update={
               "settings": scenario.settings.model_copy(update=settings)
           }
       )

   as_is, lower, higher, off = sim.simulate_many(
       [
           scenario,
           written(setpoint_f=125.0),
           written(setpoint_f=140.0),
           written(mode=6),
       ],
       params,
   )

The tank is stepped once where alternatives step it alike: all the way
where a write changes nothing in the span, and up to the instant they
part where it does. The scenarios can differ in their settings, their
commands, their schedules or anything else. Those with the same start,
horizon, environment and circulation share their steps; keep them in one
call, and scenarios from another start in another.

How much it saves depends on how alike the alternatives are. Twenty
over half an hour, setpoints, modes, reservations and power off, took
about a third less CPU than ``simulate`` on each.

Walk a recovery in longer steps
===============================

A walk steps every ten minutes while the tank coasts and every minute
while something heats or flows, so heating is most of its time.
``active_step`` sets the second:

.. code-block:: python

   from datetime import timedelta

   quick = sim.simulate(scenario, params, active_step=timedelta(minutes=2))

It takes a step that divides ten minutes: 2 or 5 minutes, or 30 seconds
for a finer walk. A longer step reads the heat pump's map less often,
so the walk's electricity and the ends of its recoveries move a little.
Against a walk at 15 seconds, on a three-day scenario and two from a
cold tank:

.. list-table::
   :header-rows: 1

   * - ``active_step``
     - Time
     - Electricity
     - A recovery's end
   * - 1 minute (the default)
     - 1
     - within 0.25 %
     - within 1 minute
   * - 2 minutes
     - 0.6
     - within 0.35 %
     - within 1.5 minutes
   * - 5 minutes
     - 0.35
     - within 0.9 %
     - within 5 minutes

Draws, writes and the starts and stops of heating still fall on their
own instants at any step. Use a longer step to weigh many plans against
each other, then walk the chosen ones again at the default.

Weigh what a change leaves behind
=================================

A walk's electricity says nothing of the tank it ends with. A change
that heats late, or stops short, can come out cheapest over its own
day and owe the difference the next. ``sim.carry_on`` walks each
walk's end on through one tail, the span after it with the heater in
its standing settings, so every change is weighed with what it left:

.. code-block:: python

   from datetime import timedelta

   walks = [sim.simulate(s, params) for s in (scenario, eco)]
   tail = scenario.model_copy(update={
       "start": scenario.until,
       "horizon": timedelta(hours=24),
       "commands": sim.Commands(),
       "loads": sim.Loads(draws=tomorrow),  # the draws expected after
   })
   for name, c in zip(["as it stands", "eco"], sim.carry_on(walks, tail, params)):
       if c.input_wh is None:
           print(name, "unpriced")  # an interval's energy is unknown
           continue
       cost = sum(price(at) * wh / 1000
                  for at, wh in c.energy_by_slot(timedelta(minutes=15)))
       print(name, cost, c.settled, c.residual_wh)

Each tail starts from its walk's end (``end_state``, ``end_history``),
with the tail's settings written at its start over whatever the walk
left in force: a boost left at 140 °F is returned to the standing
setpoint, as the heater would be. A Heat Pump write a walk left held in
a TOU window is withdrawn at a Heat Pump tail's start, as a direct write
withdraws one. An element mode held, carried into a tail standing in
that mode, stays held to the window's close, as one written inside a
window would be: the heater was measured holding a direct write of one
there and landing it at the close (:doc:`schedule-operation`), so
writing it again changes nothing, and the tail is walked on past the
landing before it counts alike. The same unit's history also has two
switches into an element mode that took inside a window: a heater that
takes one so heats sooner than its tail is walked. A tail standing in
another mode writes it over the hold. ``Carried.energy_by_slot`` holds
the walk's electricity and its tail's, for any tariff; ``input_wh`` is
their sum.

The comparison is whole only when the tails end alike:
``Carried.settled`` says each layer at the tail's end is within
``sim.SETTLED_F`` (0.5 °F) of the first walk's tail's, with the same
tails going on alike (``heating_alike``: each tail walked on as itself,
its settings, writes and schedules going on, with no water drawn and no
circulation starting past its end, beyond every hold, pending start,
lockout, element heat and held mode still due at either's end and every
TOU window open on the way, spends the same electricity and ends with
the same layers; a run, or a start pending or held off, in one tail and
not another is heat still to pay for; walked on no farther than 8 days,
``sim.carry.GO_ON_MAX``, so a tail owing an instant or a window's close
past that is not counted alike), and ``residual_wh`` is the heat left
over that the tail did not value. Lengthen the tail until every walk is
settled; one that runs through the recovery the heater makes anyway
usually is. Circulation runs starting past the tail's end are not run,
by the tail or its walk on: the runs are merged as ``simulate`` merges
them (no farther apart than ``CirculationParams.run_gap_min``), those
starting before the end are kept, a run under way there goes on to its
given end, and a gap merged across the end flows up to it. What looks
past the end (a recovery model's climb, a TOU cap judged on a recovery
under way) sees none of the runs dropped, so a recovery running at the
tail's end has its stop judged without them, and with a ``recovery``
model the tail's own heating is paced without them. Give the tail no run
starting at or after its end and it is ``simulate``'s. Walks made with
``simulate``'s keyword inputs (a ``recovery`` model, ``start_hold``) are
carried on with the same, passed to ``carry_on``; TOU windows given in
force (``tou_windows_in_force``) are the tail's, over its span.

**Without a tail.** For a quicker comparison over one span, price the
heat each walk leaves in the tank instead of walking it on.
``sim.stored_kwh`` gives the heat above the line in a walk's end state,
the same way for every walk:

.. code-block:: python

   for name, r in zip(["as it stands", "eco"], walks):
       left = sim.stored_kwh(params, r.end_state)  # kWh above 105 degF
       print(name, r.input_wh, left)

Each layer warmer than the line counts its gallons times the water's
heat between the line and it; a layer at or under the line counts none.
The line is the readiness line (``ReadinessParams.line_f``) unless you
pass ``line_f``, a tank temperature. It prices the heat alone: a tank
left hot also loses more before it's used, which only a tail sees.

A walk that leaves the tank under the line reads 0 however far under.
``net=True`` counts each layer under the line as short of it, so the
figure goes below zero and two cold tanks can be told apart:

.. code-block:: python

   left = sim.stored_kwh(params, r.end_state, net=True)

To turn a difference in stored heat into electricity, divide it by what
a kWh of electricity leaves in the tank over the recovery that would
replace it:

.. code-block:: python

   at_trigger = sim.HeaterState(upper_f=125.0, lower_f=104.5)
   cop = sim.recovery_cop(
       at_trigger, settings, environment, params, at=scenario.until
   )
   if cop is not None:
       cost_kwh = (left_a - left_b) / cop

``recovery_cop`` walks the state it is given, with no draws, and reads
the first heating: the tank's heat at its end less its heat at its
start, over the electricity it took, the compressor's start hold
included. Give it a state at the heater's trigger for the recovery the
heater starts of itself. Where the air is outside the heat pump's range
the elements heat, and the figure is just under 1. It is None when no
heating begins.


Weigh candidates over many households
=====================================

A walk on a forecast's expected draws meets a household that draws a
fraction of a shower in each slot. It gets the day's heat about right
and never runs out: a tank runs cold on the evening two showers come
close together, which an expectation does not have. Sample households
from the forecast instead, and walk every candidate on the same ones.
Given an issue's ``slots``, when it was issued (``issued_at``) and
``now``, the standing ``scenario``, a ``boost`` to weigh against it,
``params`` and a ``price(at)`` per kWh:

.. code-block:: python

   from datetime import timedelta

   from nwp500.sim import draw_ensemble, draw_forecast

   if draw_forecast.check_issue(slots, scenario.start, scenario.until,
                                issued_at=issued_at, now=now) is None:
       households = draw_ensemble.members(
           slots, scenario.start, scenario.until, count=50, seed=0)
       standing, boosted = draw_ensemble.weigh(
           [scenario, boost], households, params)

       def cost(walk):
           slots_wh = walk.energy_by_slot(timedelta(hours=1))
           if any(wh is None for _, wh in slots_wh):
               return None
           return sum(wh / 1000 * price(at) for at, wh in slots_wh)

       print(standing.cold_share, boosted.cold_share)
       saved = [
           None if (x := cost(a.walk)) is None or (y := cost(b.walk)) is None
           else x - y
           for a, b in zip(standing.walks, boosted.walks)
       ]
       priced = [v for v in saved if v is not None]
       if priced:
           print(sum(priced) / len(priced), len(saved) - len(priced))

Each member draws, in each slot and class, a Poisson count of draws at
the slot's rate, each at a uniform instant in the slot (a slot the
span cuts, over the part inside it, at its rate for that part). A long draw
lasts the slot's minimum and a lognormal part matched to its published
mean and 90th percentile (above a lower floor, where none above the
minimum reaches that 90th percentile); its volume goes with its duration at the
slot's mean flow, so the expected volume is the published one. A draw
longer than a day is cut to a day at that flow, so a slot whose
durations reach past a day draws less than it publishes. A short
draw is its slot's means. A seed gives the same members whatever their
number. ``weigh`` gives each walk the member's draws and the
forecast's draw windows overlapping its span, a draw across an edge cut to
it at its own flow, keeping its own circulation and all else; a
scenario reaching outside the members' span is refused, since past it
the draws are unknown. Its other keyword inputs are ``simulate``'s.

``cold_share`` is the share of members in which a long draw's
delivery fell below the line (``ReadinessParams.line_f``);
``MemberWalk.long_min_f`` is each member's lowest, and
``MemberWalk.cut_short`` counts the long draws running past the walk's
start or end, judged only over it. Over 50 members a
share near 10 % has a standard error of about 4 points. Compare two
candidates member by member (``saved`` above): both met the same
households, so their difference is far less noisy than it would be
between two ensembles drawn apart.

How well the spread matches a household's (measured 2026-11-02 on one
installation's 49 metered days, 2026-09-12 to 11-01, each against the
newest issue before it, 500 members; 10-01 and 10-08 left out, the draw
detector dark over 30 minutes of each). The squared miss of the members'
mean over their variance, below, is 1 for a right spread:

- **The evening, 16:00 to 21:00**: 11 of the 49 days drew a volume below
  the members' 10th percentile or above their 90th, 22 % (90 % CI 13 to
  34 %) against the 20 % a right spread gives. The recorded evenings
  averaged 13.0 gallons against the members' 10.2, the gap nearly all in
  the first half: 15.5 against 10.5 over the 25 days to 10-07, 10.4
  against 9.9 over the 24 from 10-09, though at about 1.6 standard
  errors over the 49 and over the first half neither gap is clear of the
  days' noise. The spread moved with it, the squared miss 1.91 times the
  members' variance over the first half and 0.51 over the second.
- **The whole day**: 4 of the 49, 8 % (3 to 18 %): the members spread
  wider than the days did, the squared miss 0.80 and 0.29 of their
  variance over the two halves. The means agree over the 49 (28.9
  gallons recorded against 29.6) and within the first half's noise (34.5
  against 31.3), not over the second (23.1 against 27.9, 2.8 standard
  errors).
- **Why the day is narrower**: the days' counts of draws of 4 gal or
  more missed the members' mean by a mean square 0.49 of the members'
  variance, the household steadier from day to day than independent
  counts, and a day's evening and the rest of it missed in opposite
  directions (a correlation of -0.30, where independent slots give
  none). Members counting their long draws by the day, less spread than
  independent counts, were tried and dropped
  (:doc:`/explanation/simulator-tried`, "Long draws counted by the
  day"): the spread the two halves asked for differed too far for one
  fitted on either to carry to the other.
- **Running cold**: on the 29 held-out days of the day backtest
  (2026-09-18 to 10-25), each walked as the heater was told over it on
  50 members from the issue before it, on the installation's parameters
  (a draw at 2 gal/min or faster taking the tank's water whole,
  ``DrawParams.undiluted_gpm``), ``cold_share`` was 0.08 and 0.02 on the
  two days the tank ran out (the evenings of 09-29 and 10-02, local) and
  a mean 0.04 on the other 27, up to 0.18 (10-14): no better, as a
  forecast of a day running cold, than the base rate of 2 in 29 (a Brier
  score of 0.065 against 0.064). Both days ran out on one draw faster
  than 2 gal/min: 30.8 gal at 2.35 and 53.8 at 2.69. A member's draw
  runs at its slot's mean flow, which no slot puts at 2 gal/min: none of
  the members' 2969 draws of 4 gal or more over the 29 days reached it
  (1.73 the fastest). Spreading the members' flows as the installation's
  long draws before 2026-09-18 spread (each the slot's flow times a
  record draw's over the median), and, apart, the members' draws of 20
  gal or more as the record's 19 such, moved no day's share
  (:doc:`/explanation/simulator-tried`, "A member's flows spread as the
  record's"): 4 of the installation's 335 long draws, and 1 of those 19,
  ran that fast. Read ``cold_share`` as how often members drawing at
  their slots' mean flows run cold, not as a forecast of this tank
  running cold.

The members carry the issue's means as it publishes them: the evening's
gap is the forecast's.

Take linear terms for an optimizer
==================================

A caller choosing a heater program by linear or mixed-integer
programming over slots (when the heat pump runs, holds off or is
powered off) needs the tank's response to heat as terms that agree
with ``simulate``. ``sim.linearize`` takes them around a walk:

.. code-block:: python

   from datetime import timedelta

   walk = sim.simulate(scenario, params)
   terms = sim.linearize(
       scenario,
       params,
       result=walk,
       slot=timedelta(minutes=30),
       sources=("compressor",),
       breakpoints_kwh=(-2.0, 0.0, 2.0, 4.0, 8.0),
   )
   for slot in terms.slots:
       print(slot.start, slot.heat_kwh["compressor"],
             slot.input_kwh["compressor"], slot.loss_kwh)
   for read in terms.reads:  # each draw window's start
       print(read.at, read.deliverable_gal, read.top_f)
       gal = read.response_gal["compressor"]  # [slot][breakpoint]
       slope = read.d_deliverable_gal["compressor"]  # per slot, gal/kWh

For each slot:

- ``heat_kwh`` and ``input_kwh``: what each source puts in and takes
  running the whole slot, the compressor's map read at the slot's air
  and the condenser's water as the walk reads them, an element its
  rating;
- ``loss_kwh``: the walk's standby loss over the slot, and
  ``dloss_dheat`` its change per kWh more in the tank at the slot's
  start, by source (heat at the top is lost faster than the
  condenser's at the bottom);
- ``heat_kwh_total``: the tank's heat at the slot's start.

For each read (``reads``, else each draw window's start): the
deliverable gallons and the water leaving the top as walked, their
slope for heat added by each source in each slot before the read, and,
with ``breakpoints_kwh``, the two walked with that heat added (less
than 0, withheld) in that slot. Build piecewise-linear terms from the
breakpoints: the slope is the walk of 0.01 kWh, and where the heat
stays under the line in the tank's cold bottom, or the window has run
out, it is 0 though a few kWh would deliver. Heat added in a slot is
walked with the heater's runs held as walked, so walk the program the
solver chooses with ``simulate`` and take the terms again around it.

With ``CompressorParams.start_wear_usd`` set, ``terms.start_wear_usd``
is the wear of a compressor start, for the program to charge on each
start it decides (a binary start variable per slot, for one); with
``ElementParams.start_wear_usd`` set, ``terms.element_start_wear_usd``
is an element start's.

The sources are ``compressor``, ``upper_element`` and
``lower_element``. Each slope, and each breakpoint, is a walk from each
slot to the last read for each source: on a 48 h walk with 10-minute
slots, the compressor's slopes cost about six walks; a longer ``slot``,
or fewer sources and breakpoints, costs less.


Ask when the tank will be hot
=============================

``recovery`` answers for one instant: the recovery running now, or the
next one the heater will start, with no draws.

.. code-block:: python

   r = sim.recovery(
       sa.heater_state(status),
       sa.settings(status),
       sa.environment(status),
       params,
       at=datetime.now(UTC),
       schedules=scenario.schedules,  # TOU holds and caps a recovery
       tz=scenario.tz,
   )
   if r.interval is None:
       print("No recovery in the next 24 h:", r.reasons)
   else:
       print(f"Hot at {r.ready_at.astimezone(local):%H:%M}, "
             f"in {r.minutes:.0f} min ({r.interval.stop})")

``ready_at`` is when that interval ends. A recovery the TOU cap stops
ends about 3.6 degF (2 degC) short of the setpoint, and its ``stop``
says ``cap`` (:doc:`/explanation/tou-recovery-cap`).


Watch the tank cool
===================

``standby`` runs the tank with no heating at all: standby loss and any
draws. Use it for "how cold will it be by morning?":

.. code-block:: python

   trace = sim.standby(
       sa.heater_state(status),
       sa.environment(status),
       sim.Loads(),
       params,
       start=datetime.now(UTC),
       until=datetime.now(UTC) + timedelta(hours=10),
   )
   last = sa.path(trace)[-1]
   print(f"{last.at.astimezone(local):%H:%M}: "
         f"upper {last.upper:.1f}{unit}, lower {last.lower:.1f}{unit}")

Pass the settings, and the TOU schedule if there is one, and it also
says when the heater would start itself on that coast, and why:

.. code-block:: python

   trace = sim.standby(
       sa.heater_state(status),
       sa.environment(status),
       sim.Loads(),
       params,
       start=scenario.start,
       until=scenario.start + timedelta(hours=10),
       settings=sa.settings(status),
       schedules=scenario.schedules,
       tz=scenario.tz,
   )
   print(trace.starts_at, trace.trigger, trace.start_held, trace.lower_margin_f)

``trigger`` is ``lower`` (the lower zone reached ``hp_lower_on``),
``upper_at_tou_open`` or ``lower_at_tou_close``; ``start_held`` says a
TOU window or a hot upper zone held the lower trigger back.
``lower_margin_f`` is how far above ``hp_lower_on`` the coast leaves the
lower zone; in Electric, or with the heat pump outside its range, above
where the elements answer it, at most
``element.upper_reengages_below_setpoint_f`` under the setpoint.

A whole walk's coasts carry the same question: how near each came to a
start it did not make. ``simulate`` answers it on its result
(``SimulationResult.margins``), read on the lower trigger, the TOU
windows, the draws it took, the circulation and the
parameters the walk had:

.. code-block:: python

   result = simulate(scenario, params, tou_windows_in_force=windows)
   for m in result.margins:
       print(m.start, m.end, m.trigger, m.at, m.margin_f, m.started)
       if m.after_large_draw:
           print("  read after", m.drawn_gal, "gal in the hour")

``start_margins(points, hp_lower_on_f, tou_windows, loads, params)``
reads them off any walk's points, as ``simulate`` does.

Each ``StartMargin`` is one coast and one trigger: ``lower`` (the lower
zone over its trigger, which inside a window starts the heater at the
close) and, inside the windows, ``upper_at_tou_open`` (the upper zone
over the setpoint less the window's ``UPPER_DEFICIT_F``). A coast its
own trigger ended stands at or under 0; one that ended without a start
says how near it came. On the site's held-out days the few starts the
walk missed outright fell on coasts among the smallest margins
(:doc:`/explanation/simulator`, "Accuracy"); the record is too short to
say how small is too small.

``drawn_gal`` is the gallons the loads drew in the hour up to the
margin's point, both ends included (the meter's, by the pieces the walk
takes each draw in; None without the loads), and ``after_large_draw``
says they came to 8 gal or more (``margins.LARGE_DRAW_GAL``). A lower
margin read there is the least sure. On the site's held-out single draws
of that size (measured 2026-11-04 at ``meter_reads`` 0.85) the walk's
lower probe fell at once, a median 12.8 °F under the record's a minute
after; an hour after it was right on median, but 3.4 to 16.5 °F off,
either way, on the 9 it missed by 3 °F or more
(:doc:`/explanation/simulator`, "Accuracy"). The flag sums the hour's
draws; the figures are of one draw each.


Ask how much hot water is left
==============================

``readiness`` answers in delivered gallons: what the tap can get before
the water falls below the line (105 degF by default).

.. code-block:: python

   d = sim.readiness(sa.heater_state(status), sa.settings(status), params)
   print(f"{sa.volume(d.gal):.0f} {sa.volume_unit()} ({d.basis})")

Without more to go on, the answer is the profile the two probes stand
for (``basis`` ``probes``). The probes can't see the water below the
lower one, so the profile has it as cool as it usually is for what they
read, and warmer while the compressor runs. For a run whose start you
know (``HeaterState.compressor_running_since``), pass ``at``, the time of
the reading, and it is as warm as that long a run makes it. Give it the tank's
layers as its history left them (**The tank's layers**, under `Improve
accuracy`_) and
it reads those (``basis`` ``layers``):

.. code-block:: python

   state = sa.heater_state(status).model_copy(update={"layers_f": layers})
   d = sim.readiness(state, sa.settings(status), params, inlet_f=inlet)

The tank's water leaves the top in turn, each gallon tempered by the
mixing valve, until what the valve delivers falls below the line; the
gallons include the water above the upper probe, which still leaves hot
after the probe crosses the line. ``inlet_f`` is the mains the draw
meets, else the parameters' mains on the day ``on``
(``DrawParams.mains_on``), else ``DrawParams.inlet_temp_f``: through a
valve, a colder
inlet takes more tank water a gallon. Mains at the line, or a valve
that delivers the line from mains no colder than its setting, never run
the tap under it: the gallons are unlimited (``math.inf``). The water
standing in your pipe is not in them. ``delivery.within_resolution`` says whether a probe error
of ``ReadinessParams.probe_resolution_f`` would take the answer across a
volume.


Ask when a bath will be ready
=============================

``time_to_ready`` answers for a scenario's start: whether the tank can
run a bath now, and if not how long until it can, in the heat pump and
in each element mode, with the electricity to get there; and how many
showers it is ready for.

.. code-block:: python

   r = sim.time_to_ready(
       scenario,
       params,
       bath_gal=sa.to_sim_volume(40.0),  # your bath, in your unit
   )
   print(r.bath.ready, r.bath.margin_gal, r.bath.ready_in_minutes)
   for m in r.bath.by_mode:
       print(f"{m.mode:<12} {m.ready_in_minutes} min, {m.energy_kwh} kWh"
             f"{'' if m.reachable_now else ' (not reachable now)'}")
   print(r.bath.ready_for_whole, "baths,", r.showers.ready_for_whole,
         "showers;", r.reasons)

The gallons now are ``readiness``'s, from the scenario's state (its
``layers_f`` when given) at its inlet. ``r.bath.ready_for_whole`` is the
whole baths they make: none unless ``r.bath.ready``, else each whole
bath's worth, at least the one, as ``r.showers.ready_for_whole`` counts
whole showers. When the bath isn't ready, each
mode's time is the scenario walked with that mode written at its start,
as the heater takes a mode write (an element mode runs its entry rule),
for up to 24 hours (``READY_HORIZON``), to the first instant its layers
deliver the bath; its energy is the walk's electricity to then. The
heat pump's row is the heater's own walk: from now if the compressor
runs, else from its own trigger on the coast to it, under the scenario's
draws and the TOU windows the heater keeps (an unknown marker with an
unknown schedule counts as in force); ``r.recovery`` is the next
recovery with the TOU cap judged where it ends. A mode the scenario
writes at its start is replaced by each row's own; its later writes
still take. An element mode's row carries the reasons its walk adds to
the answer's. An element mode is not reachable inside a TOU
window, nor anything while heating is disabled. The bath defaults to
``ReadinessParams.bath_gal`` (28.7 gal, one household's), the shower to
12 gal; ``defaults_used`` says when they were used. The bath is judged
to a tenth of a gallon delivered, so one that rounds to 0.0 gal raises
``ValueError``, as a shower of 0 gal or less does.

The recovery is the core's physics alone. It runs short on long
recoveries (:doc:`/explanation/simulator`), so a long time to ready is
an underestimate.


Try an element mode
===================

``element_mode`` walks a stint in Energy Saver (3), High Demand (4) or
Electric (2): the scenario with the mode written at its start, to the
end of the recovery that write sets off, or to the switch-back. It
gives how fast the upper probe comes up, the elements' and the heat
pump's energy, slot by slot, and the tank when the stint ends.

.. code-block:: python

   e = sim.element_mode(
       scenario,
       params,
       mode=4,                      # High Demand
       switch_back_after_minutes=30,
   )
   print(e.reachable, e.unreachable_reason)
   print(e.upper_setpoint_minutes, e.element_kwh, e.heat_pump_kwh)

``reachable`` is False inside a TOU window, where a mode write may not
take, and while heating is disabled. The heater's own marker
(``Settings.hp_upper_on_f``) decides, and an unknown marker counts as
in force. ``setpoint_f=`` writes another setpoint with the mode
without moving that test. To see the whole day with the mode in force,
simulate a mode write instead (`Evaluate a change before sending it`_).


Have it ready by a time
=======================

When must a heat-pump recovery start for the tank to be hot at 7 am,
and is there time? ``forecast`` coasts the tank to the start, runs the
recovery from there, and moves the start until the two agree:

.. code-block:: python

   f = sim.forecast(
       sa.heater_state(status),
       sa.settings(status),
       environment,
       params,
       at=now,
       target_time=tomorrow_7am,
   )
   print(f.status, f.start_at, f.ready_at, f.duration_minutes)

``status`` is ``ok``; ``infeasible`` when it cannot be ready in time
(it starts now, ``ready_at`` is when it would finish, and
``shortfall_minutes`` is how late); ``no_heating_required`` when the
tank is already there; or ``not_scheduled`` in Vacation or Power Off.
The target is the heater's own stop threshold
(``hp_lower_off_temp_setting``); pass ``target_lower_f=`` for a
partial charge. ``f.trajectory`` carries the electricity, the heat
stored and the COP along the way, the start's hold included.

While the compressor runs, ``sim.active_cycle`` says what is left of
the recovery under way.


Check a shower or a bath
========================

Give the draws and the window they fall in; the result says whether
the tank could supply it:

.. code-block:: python

   start = scenario.start + timedelta(hours=12)
   bath = scenario.model_copy(update={"loads": sa.loads(
       [(start + timedelta(minutes=i), 2.5) for i in range(16)],  # 40 gal
       windows=[(start, start + timedelta(minutes=20), 40.0)],
   )})
   r = sim.simulate(bath, params)
   w = r.windows[0]
   print(w.deliverable_gal, w.margin_gal, w.depleted, w.delivery_min_f)

``deliverable_gal`` and ``margin_gal`` are the tank's layers at the
window's onset against the gallons expected; ``depleted`` says the
delivered water fell below the line. Both read the same layers, so they
agree on whether the tank runs out. The delivery is the top layer's
water through the mixing valve (``delivery.delivery_f``);
``result.delivery`` and ``sa.path(result)`` give it along the whole
walk.

**Later in the window.** A window can stay open for hours, and a
recovery may finish inside it before its draws come. To judge the tank
at the time the draws are expected, with the heat made by then
counted, read the deliverable gallons along the path:

.. code-block:: python

   along = dict(sim.deliverable_along(r, params))
   print(along[w.start], along[draw_time])  # any instant of the path

Each point is ``delivery.deliverable`` on that point's layers, as the
window's own ``deliverable_gal`` is at its onset. An instant with a draw
has two points, before and after it, and ``dict`` keeps the one after.
The mains is the parameters' on each point's day; if the scenario
gives its own inlet (``Environment.inlet_f``), pass it as ``inlet_f``
so the gallons agree with the window's.

A long path has many points. To read a few instants of it, name them
with ``at`` and only those points are computed:

.. code-block:: python

   along = dict(sim.deliverable_along(r, params, at=[w.start, draw_time]))


Improve accuracy
================

Each of these replaces a default with a fact:

**The air ahead of time.** The device reports the air at its intake
now, and only while the compressor runs is that the air the heater
stands in: idle, it reads its own cabinet, and
``environment(status)`` takes 6.2 degF off it (within about 2 degF on
average at one installation, from 5 to 9 degF warm raw). Project
the air from an outdoor forecast instead, anchored to the last reading
taken while the compressor ran:

.. code-block:: python

   reading = sa.location_air_reading(status)  # None while idle
   air = sa.location_air(
       outdoor_forecast,               # [(instant, temperature), ...]
       start=scenario.start,
       until=scenario.until,
       anchor=None if reading is None else (scenario.start, reading),
   )
   environment = sa.environment(
       ambient=air,
       humidity=45.0,  # %RH; the heater does not report it
       inlet=58.0,     # the mains temperature, if you know it
   )

The model, ``air = damping x outdoor(t - lag) + offset``, defaults to
one installation's (0.638, 2 h, +24.5 degF). Fit your own
from the heater's running-compressor readings and the outdoor air's
history over the same time, from a public weather service, say:

.. code-block:: python

   from nwp500.sim import location_air

   fitted = location_air.fit(running_readings, outdoor_history)
   print(fitted.model, fitted.r)
   air = sa.location_air(outdoor_forecast, start=..., until=...,
                         anchor=..., model=fitted.model)

Any readings or forecast of your own work too: they are interpolated
between, and held past the last one.

**Hot water drawn.** The heater does not report draw volume, so give
the draws you expect (a forecast) or the ones a flow meter recorded,
counted on the delivered (mixed) line:

.. code-block:: python

   loads = sa.loads([
       (start + timedelta(hours=1), 12.0),
       (start + timedelta(hours=13), 20.0),
   ])

From a weekly draw forecast (a forecaster learned from your meter, as
``sim.draw_forecast.ForecastSlot`` per 10-minute slot), lay out the
draws it expects instead:

.. code-block:: python

   from nwp500.sim import draw_forecast

   if draw_forecast.check_issue(slots, scenario.start, scenario.until,
                                issued_at=issued_at, now=now) is None:
       profile = draw_forecast.draw_profile(slots, scenario.start,
                                            scenario.until)
       loads, withheld = draw_forecast.forecast_loads(
           profile, scenario.start, worst_case=True)
       result = sim.simulate(scenario.model_copy(update={"loads": loads}),
                             params, withheld_windows=withheld)

``draw_forecast.shower_gal(profile)`` over the next 24 hours is the
long draw the household expects, the rate-weighted mean of the long
draws' volume; pass it on as ``time_to_ready(shower_gal=...,
shower_from_forecast=True)``.

An issue answers only a window its slots cover whole, and only for
36 hours after it was issued (``no_covering_issue``). To replay an
issue on another week, move it with ``draw_forecast.shifted`` and pass
``shift=``.

Each expected draw is a slot's rate times its per-draw mean, a
fraction of a shower in most slots. It keeps that per-draw volume, so
it is judged against the draws the parameters were fitted on, not
against its own fraction. Each of the heater's draw windows opens up to
an hour before the slot of its first likely long draw and closes up to
an hour after the end of its last one's. At one installation an hour each side covered 95% of long
draws, against 90% at half an hour. With ``worst_case``, each
window's long draws come first, back to back from its opening, and no
recovery is credited until they are done. ``result.windows`` then says
whether the tank held through each.

Put them in a scenario with
``scenario.model_copy(update={"environment": environment, "loads": loads})``.

**History.** Without it the simulator assumes no restart lockout is in
force. Track ``comp_use`` in the status stream and record when it last
turned off:

.. code-block:: python

   history = sim.History(compressor_stopped_at=last_compressor_stop)

**A compressor already running.** If ``comp_use`` is on at the start,
set ``HeaterState(compressor_running=True)`` and give the run's start.
``sim.running_start`` works out how much of the start hold the run still
has, from the time the compressor was off before it:

.. code-block:: python

   start = sim.running_start(scenario, params, run_started_at)
   result = sim.simulate(scenario, params, **start.kwargs())

A run that started at the scenario's start keeps its whole hold and its
start's stir. An older run keeps what is left of its hold, and none once
it's past it. A tank made of its two probes is also warmed under the
lower one by how long the run has heated. Pass ``None`` when you don't
know when the run started: the walk takes the run as already heating,
and the tank as after 40 minutes of it.

**Circulation.** If your installation circulates hot water on a
schedule, give the runs and what each takes
(:doc:`/reference/simulator-inputs`):

.. code-block:: python

   from dataclasses import replace

   runs = sa.circulation(
       [(["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"],
         "06:00", "07:00")],
       tz=scenario.tz, start=scenario.start, until=scenario.until,
   )
   circulating = scenario.model_copy(update={"loads": sim.Loads(
       circulation=runs)})
   mine = replace(params, circulation=sim.CirculationParams(
       displaced_gal=5.0, flow_gpm=1.5))

**The tank's layers.** Two probes don't say where the water below the
lower one is: a tank coasting after a draw and one coasting after a
recovery read alike and behave apart. With a hot-water flow meter and
a record of the heater's statuses, give the simulation the layers the
record leaves (``HeaterState.layers_f``), as ``sim.history.replay``
walks the last 24 hours of it:

.. code-block:: python

   layers = sa.layers_from_history(
       recorded,              # [(instant, DeviceStatus), ...]
       params,
       at=now,
       flow=meter_flow,       # [(instant, flow per minute), ...]
       circulation=runs,      # [(start, end), ...], if you circulate
       air=air_readings,      # where the heater stands, if you have it
   )
   state = sa.heater_state(status).model_copy(update={"layers_f": layers})

The deliverable gallons, the delivery and the draw windows then read
them (``basis`` ``layers``). A meter that is silent for an hour in the
span raises a ValueError: it would replay as no draw. The replay lays
the record's last probe readings over the layers; ``probes=(upper,
lower)`` lays others, such as the state's. A None leaves ``layers_f``
None, and the simulator starts from the two probes. A flow below
``DrawParams.draw_gpm`` (0.3 gal/min) is no draw.

With the heater's values recorded as changes instead (Home Assistant's
entity history, which ``read_heater_history`` reads), replay those,
with the instants the heater was heard from:

.. code-block:: python

   from nwp500 import sim_home_assistant as ha

   history = await ha.read_heater_history(client, entities, start, now)
   layers = sa.layers_from_changes(
       history.rows,
       history.observed,
       params,
       at=now,
       flow=draws_gpm,        # gal/min, whatever the preferred units
       flow_outages=flow_down,  # when the flow entity was unavailable
       circulation=runs,      # [(start, end), ...], if you circulate
       circulation_flow=pump_flow,  # the loop's gal/min while it runs
   )

``flow`` is the household's draws. If your meter also carries the
circulation's water, separate the household's draws from it yourself
and pass those, with ``CirculationParams.meter_share`` 0, so the replay
takes nothing off them again. Clean up the loop's flow before passing it
too (drop readings below the pump's floor, or one taken mid-ramp): while
a run is on, each step takes the last reading in force (a run before
any reading takes ``CirculationParams.flow_gpm``).

Like the history's rows, its ``flow``, ``circulation_flow`` and ``air``
are changes: each value holds until the next, so a steady draw is one
row and an hour at 0 gal/min none. They are gal/min and °F, whatever
the preferred units. Across a span the heater wasn't heard from (an
outage, or a silence much longer than its usual reporting), or the flow
was unknown (``flow_outages``, from the history's ``outages``), such as
a Home Assistant restart's few minutes, the replay holds each value from
before it and walks on. The flow holds only ``FLOW_HOLD`` (a minute),
as a reading does, and is 0 after: a draw going in most likely ended
within minutes, and holding it would charge a draw nobody made. On one
installation's meter, February to October 2026, a draw was running at 4
of its silences (each 3 to 5 minutes); 2 had ended by the next report
and 2 ran on. ``HomeAssistantTank`` holds the pump's speed across its
outages for ``PUMP_STALE`` (five minutes) the same way. The layers are
None while the heater isn't heard now or the flow is unknown now. A
record that keeps no instant for each of the heater's responses passes
``heard=``, the spans the heater was heard over, and an empty
``observed``: the replay walks across a gap between two spans the same
way, and the heater is heard now only inside a span. The replay starts
no earlier than the flow's first reading, as the draws before it are
unknown; with no flow reading at all, it raises ``ValueError``.

To keep the layers current as you walk every few minutes, keep the
history rather than the layers. Read only what is new since your last
read, extend what you hold with it, trim it to the replay's span, and
replay again from memory:

.. code-block:: python

   from nwp500.sim.history import REPLAY

   newer = await ha.read_heater_history(client, entities, last_read, now)
   history = history.extended(newer).since(now - REPLAY)
   flows = flows.extended(
       await client.read_history([FLOW], last_read, now)
   ).since(now - REPLAY)
   last_read = now

``HeaterHistory`` and ``History`` both take ``extended`` and ``since``.
A read opens with the value in force at its start; as each value holds
until the next change, that row changes nothing. Where both reads have
a row at one instant, the later read's is kept. ``since`` keeps each
value in force at the cut. ``REPLAY`` (24 hours) is the span a replay
walks.

``sim_home_assistant.HomeAssistantTank`` does all of that from Home
Assistant's entities:

.. code-block:: python

   keeper = ha.HomeAssistantTank(
       client,
       heater_entities,                 # ha.HeaterEntities
       "sensor.hot_water_draw_flow",   # the household's draws
       ha.Entities(circulation_speed="sensor.circulation_pump_speed"),
   )

   await keeper.read(now)       # all 24 h the first time, then what's new
   probes = (state.upper_f, state.lower_f)
   answer = await hass.async_add_executor_job(
       keeper.layers, now, params, probes
   )
   state = state.model_copy(update={"layers_f": answer.layers_f})

``read`` reads the history since the last read and holds it; a read
that fails is noted, and the next one reads from where it would have
started. Until then, ``layers`` takes the flow as unknown since the
last read that worked, rather than holding its last value, and after a
failed read of the heater it gives no layers. An optional entity whose
unit can't be read is left out of the replay. With no air entity, or
one that gives no reading, the replay takes the heater's own air
reading (``HeaterEntities.ambient``) once its compressor has run 5
minutes, and holds it until the next run, and a note says so. Idle,
that sensor reads the cabinet, about 6 °F warm, so an idle reading is
never taken. Before the first run, and while an air entity that gives
readings is unavailable or reads in a unit the replay doesn't read, the
replay takes the default air (65 °F). ``layers`` replays what it holds,
with no request, so it can run in an executor. ``answer.notes`` say
what the layers rest on, or why there are none.

The flow is the household's hot water draws, without the circulation's
water, in gal/min or any unit ``to_gpm`` reads. Say which water its
gallons count with ``flow_volume``:

- ``"delivered"`` (the default): the water at the taps, through the
  mixing valve (``DrawParams.delivery_intercept_f`` and
  ``delivery_slope``). The replay draws them through the valve, taking
  only their hot share from the tank.
- ``"tank"``: the tank's own water, as a meter or a draw detector on
  the heater's hot outlet counts it. Every gallon leaves the tank, and
  the inlet replaces it.

Read as delivered, a tank-water flow draws about a quarter of each
draw's water too little from the tank (a 141 degF tank behind a valve
delivering 122 degF), and the layers hold hot water that isn't there.
As none of the flow is circulation, ``layers`` takes
``CirculationParams.meter_share`` as 0. A flow entity that reports a
draw late reaches the replay late: it replays what the history holds at
``read``. Each of the other entities is optional:
``circulation_speed`` gives the circulation's runs, and ``air`` the air
beside the heater.

**The inlet.** Without one, a scenario's draws, and the replay's, meet
the parameters' mains each on its own day: the
climate's (``DrawParams.climate_f``), else ``DrawParams.inlet_temp_f``. Give the climate once, as the year's mean
outdoor air and its warmest monthly mean less its coldest, in °F: from
your weather station's last year (``cold_supply.climate_of``) or a
nearby station's climate normals:

.. code-block:: python

   from dataclasses import replace
   from nwp500.sim.cold_supply import climate_of

   climate = climate_of(outdoor_readings)  # a year of (instant, °F)
   params = replace(params, draw=replace(params.draw, climate_f=climate))

With an inlet probe on the cold supply, take the mains from its plateau
over the long draws, and give it as the scenario's inlet:

.. code-block:: python

   cold = sa.cold_supply(inlet_probe, at=now, draws=draws,
                         circulation=runs)
   if cold.t_cold_f is not None:
       scenario = scenario.model_copy(update={"environment": (
           scenario.environment.model_copy(update={"inlet_f": cold.t_cold_f})
       )})
   readiness = sim.time_to_ready(scenario, params,
                                 inlet_measured=cold.t_cold_f is not None)

``draws`` are the (start, end) spans the household drew hot water,
without the circulation's water. ``sa.cold_supply`` takes the probe in
the preferred unit. ``sa.cold_supply_f`` takes it in °F and reads no
unit preference, for a caller whose preference may change while it
runs.

The mains is the median plateau of the long draws (11 minutes or more,
with circulation off) over the last 72 hours, read from minute 9 of each
draw, once the probe has passed the stagnant pipe. There is none
without such a draw. Without ``inlet_measured``, ``time_to_ready``
says ``inlet_temp_modelled``.

**Your installation's readiness terms.** The line you call hot, the
probes' resolution, your bath and your shower: ``ReadinessParams``
(:doc:`/reference/simulator-inputs`).

**Your heater's own parameters.** The defaults are one NWP500-65's.
Fit your own from what your heater reported: record each status and
when it arrived (a few weeks, through quiet nights and full
recoveries), give the air where it stands over the same time, and
calibrate. :doc:`calibrate-simulator` does it from the command line
and says which air to give; from Python:

.. code-block:: python

   from nwp500 import sim_calibrate

   done = sim_calibrate.calibrate(
       recorded,                 # [(instant, DeviceStatus), ...]
       air=air_over_the_record,  # a sensor's, beside the heater
       humidity=humidity,        # %RH; 50 without
       params=sa.params(feature),
   )
   print(done.tank.fit.rmse_after if done.tank.fit else done.tank.why)
   fitted = done.calibration
   print(fitted.heat_pump.heat, fitted.heat_pump.n_heat)
   params = fitted.params

The fits run only where the record holds the evidence for them, and
each says what it used:

- **The tank** (``done.tank``, ``sim_calibrate.TankCalibration``):
  its losses, the column's conductance, the probes' heights and
  spreads, the inlet's mixing and where the condenser heats
  (``sim.tank_fit``), from quiet windows of 3 hours or more with no
  heating and no hot water in use (45 minutes after either), a meter's
  draws (``draws=``) and recoveries. It needs 10 windows and draws, 5
  recoveries for the condenser, and the air.
- **The heat pump** (``fitted.heat_pump``,
  ``sim.heat_pump_fit.HeatPumpFit``): from the compressor runs with no
  water moving, the heat's map on mixed climbs of 20 minutes or more
  (10 needed), priced against the loss just fitted; the power's map on
  the heater's own power readings in 10-minute blocks (30 needed); the
  hold by time off on clean starts (3 a band); and the run-on past the
  target (5 runs). The recoveries take the air given too; without it,
  the heater's own reading, taken while its compressor runs. A map
  that claims more than a heat pump can (``violations``) is not
  applied.

A part without the evidence keeps the value it had, and is named in
``params.unfitted``: ``compressor`` (too few recoveries, or a fit
pinned on a bound), ``power`` or ``tank`` (too few quiet windows and
draws, or no air). Every answer such a term reaches says so in its
``reasons``: ``physics_uncalibrated`` for a recovery's duration,
``energy_uncalibrated`` for its energy and COP, ``tank_uncalibrated``
for the tank's.
The base's record of the installation's draw terms is kept
(``default_params`` names them): they are fitted apart, from a meter's
draws, and once you apply your own fit drop them from ``unfitted``
(``replace(params, unfitted=...)``). A meter's draws
and the circulation's runs, where you record them, make the quiet test
exact (``record=``): the heater's own "hot water in use" flag also
fires on circulation.

Save the parameters (``nwp500.sim.params.params_to_document``) and load
them with ``params_from_document``.

**With a hot-water meter**, give its draws to the tank's fit
(``draws=``): the probes' heights and the inlet's mixing come from them.
The clean draws (circulation and both elements off, and a settled
start) and where each one's upper probe crossed the line are what the
deliverable gallons are checked against:

.. code-block:: python

   frame = sa.draw_frame(recorded, start=since, end=until, flow=meter_flow,
                         circulation=runs)
   draws = calibration.clean_draws(frame)
   crossed = [calibration.crossing(d, 105.0) for d in draws]

The bath's volume is yours to set: measure a bath by filling one to
your usual level at the hot side's meter.

With circulation's own telemetry (its running samples, flow and return
line temperature), measure its pipe and fit its return too. The pipe
comes from one run you hold on after the loop has rested a few hours
(a constant-pressure or constant-speed mode, so the pump does not stop
itself), with nothing else heating or drawing; the return's rest and
cooling come from the everyday runs:

.. code-block:: python

   pipe = calibration.measure_pipe(start, end, flow=pump_flow,
                                   return_f=return_line, upper_f=upper)
   runs = calibration.measure_runs(running, flow=pump_flow,
                                   return_f=return_line, upper_f=upper,
                                   air_f=air, compressor=compressor_runs)
   offset, tau = calibration.fit_return(runs, pipe.volume_gal,
                                        pipe.ua_btu_hr_f)
   circulation = replace(
       params.circulation,
       displaced_gal=pipe.volume_gal,
       pipe_ua_btu_hr_f=pipe.ua_btu_hr_f,
       return_rest_offset_f=offset,
       return_cool_tau_h=tau,
       flow_gpm=calibration.recent_flow_gpm(runs, until),
   )

The pipe's volume is the gallons moved when the return is half way
from its rest to its steady value, and its loss is what the steady
value says at the run's flow. Each everyday run's heat is measured as
its flow times the drop from the upper zone to the return line, and
its rest as the hours since the run before it ended. Runs with the
compressor on are left out of the fit but still end a rest. The two
terms are the ones that price those runs best with the pipe given: how
far above the air the return rests, and how fast the pipe cools back
to that after a run. ``recent_flow_gpm`` is the median run flow over
the last 14 days, since the flow is a setting that moves in steps.
``measure_pipe``, ``fit_return`` and ``recent_flow_gpm`` are None when
the run or the runs cannot say.


Fit the elements
================

The element terms (``ElementParams``) come from the heater's raw
change rows (``sim_adapters.record``):

.. code-block:: python

   from nwp500.sim import calibration as cal

   record = sim_adapters.record(readings)
   stints = cal.element_stints(record, draws=meter_draws,
                               circulation=circulation_runs, tz=tz)
   lag = cal.fit_element_lag(stints)          # upper_dead_time_min
   off = cal.element_off_points(record, tz=tz)  # where each element stops
   power = cal.element_power(record, off)       # W per metered stint
   watts = cal.fit_element_w(cal.element_grid(record, draws=meter_draws))

``meter_draws`` and ``circulation_runs`` are ``(start, end)`` spans
from your meter and your circulation. A stint is left out when a draw
or a circulation run falls within 5 minutes before it, up to its
first rise. Without a meter no stint counts as draw-free, and the lag
fit is left with the stints that ended cleanly. The upper probe's lag
and rise are fitted as one line, run minutes = lag + rise / rate; the
layers take the element's heat after that lag. ``fit_element_w`` is the
element's power, from the minutes it ran without the compressor. ``day_ci`` is the 90 % interval
the measurements report, bootstrapped over local days.
``cal.energy_saver_off_deficit(off)`` reduces the off-edges to Energy
Saver's stop short of the setpoint, and
``cal.upper_start_edge(cal.element_runs(grid))`` the runs to how far
below the setpoint the upper element starts.

Plan with the heater profile
============================

A scheduler plans with the heater's profile:

.. code-block:: python

   from nwp500.sim.profile import heater_profile

   profile = heater_profile(params.tank, params.readiness.line_f,
                            feature=feature)
   doc = profile.document()  # facts() and revision

It lists every mode with its code, the energy each one uses and whether
the simulation models it, the setpoint range and step, the device
commands with each key's type and range, the depletion threshold and
the tank's volume. ``feature`` (a ``DeviceFeature``) gives the device's
own setpoint range, kept within the 104.9 to 149.9 degF the simulation
runs; without it the range is 104.9 to 149.9 degF.
Vacation and Power Off are listed with ``modelled`` false: a write into
Vacation is dropped from the walk (``write_mode_not_modelled``), and one
of Power Off powers the heater off at its instant.
``profile.revision`` changes only when one of those facts changes, so
re-read the profile when the revision moves. A client without the
``sim`` extra builds the same profile, less the tank and the depletion
threshold, from ``nwp500.heater`` (:doc:`/reference/python_api/heater`).
Express a plan as reservation entries (``Commands.reservations``, in
the simulator's form or the device's), writes (``Commands.writes``) and
the profile's commands (``Commands.vacation``, ``power``,
``anti_legionella``, ``tou``, ``demand_response``).

**A plan of segments.** A plan held as segments, each from its
``start`` with a ``mode`` (a profile mode's name, ``power_off`` for
Power Off, none to keep the one before) and a ``setpoint_f``, is laid
out as reservation entries with ``nwp500.sim_plan.plan_entries``, and
the walk's answer read back segment by segment with
``segment_results``:

.. code-block:: python

   from nwp500 import sim_plan

   plan = sim_plan.plan_entries(segments, start, until, "America/Los_Angeles",
                           profile)
   scenario = scenario.model_copy(update={
       "commands": scenario.commands.model_copy(
           update={"reservations": plan.entries}),
   })
   for segment, done in zip(segments, sim_plan.segment_results(
           sim.simulate(scenario, params), plan)):
       print(segment["start"], done.status, done.fired_at,
             done.mode_dropped_at)

Each segment is one entry at its start's minute in the zone given,
truncated, with its mode and its setpoint, held to the device's half
degree Celsius. A Power Off entry keeps the heater's own setpoint. The
first segment without a mode takes ``mode=`` (the heater's mode at the
start; Heat Pump when not given). Of the segments that start before the
walk, the last fires at the walk's first whole minute and the earlier
ones are ``superseded``. A segment whose setpoint is outside the
profile's range is rejected ``out_of_bounds``, and one whose mode no
entry can write (Vacation, or a name the profile doesn't list)
``mode_not_allowed``. An entry holds a weekday, hour and minute on the
local clock, so a segment whose entry would fire in the walk at another
instant is rejected ``not_representable``: one in the second pass of a
minute the clock repeats as daylight saving ends (the entry fires at the
first), or one at a minute the spring change skipped a week before (the
entry fires there, shifted through the gap). ``plan.rejections`` names each by its place in
``segments``. Like segments are not merged and the entries are not
counted against the device's list, so trim the plan first if it has to
fit. Entries repeat every seven days on the local clock, so a walk can
span a week at most, elapsed and on that clock.

A segment's ``status`` is ``fired`` (``fired_at`` its minute),
``skipped`` (its minute came in Vacation), ``pending`` (it falls at or
after the walk's end), ``superseded`` or ``rejected``.
``mode_dropped_at`` is when the heater dropped the mode the segment
carries while it is the last to fire, as a TOU window's opening drops
an element mode, whether the segment wrote the mode or kept it.

To keep a ``next_recovery`` answer and reuse it later, age it with
``sim.recovery_as_of(rec, computed_at, now)``. Otherwise its start
comes late and the part of the coast that has already happened is
charged a second time.

Replay a recorded day
=====================

Record each status and when it arrived, and the simulator can be held
to what the heater did. ``sa.replay`` builds the scenario as of a past
instant from the record:

.. code-block:: python

   r = sa.replay(
       recorded,                 # [(instant, DeviceStatus), ...]
       at=yesterday_6pm,
       until=yesterday_11pm,
       tz="America/Los_Angeles",
       schedules=sa.schedules(tou=tou_info, reservations=reservations),
       air=air_readings,         # [(instant, value), ...] where it stands
   )
   result = sim.simulate(r.scenario, params)

The tank, what was heating and the settings are the last status at or
before ``at``. When the compressor last stopped and when the tank last
heated come from the record's edges. Every setpoint or mode change over
the span is a write, except the heater's own drop to Heat Pump as a TOU
window opens. The TOU switch's changes are kept too. A change into Power
Off (or Standby) powers the heater off at its instant, and a change out
of it turns the heater on. A change into Vacation cannot be simulated:
it is left out and named in ``r.reasons``. The record holds no schedule,
so give the heater's own, read with this library. With ``air``, the air
is the recorded readings as 10-minute means from 6 hours before ``at``,
and ``humidity=`` goes with it. Without it, the heater's own reading at
``at`` holds, while the compressor is idle that reads the cabinet, and
6.2 degF is taken off it. ``environment=`` replaces either.


Compare with the recorded day
-----------------------------

``sa.observe`` reads the same record for what happened over a
range, in the simulation's terms:

.. code-block:: python

   seen = sa.observe(recorded, start=yesterday_6pm, end=yesterday_11pm,
                     now=now)
   for s in seen.starts:
       print(s.at, s.cause, s.trigger, s.counted)

``seen.starts`` are the compressor's starts. Each start's ``cause`` is a
recorded write (``write_at`` says which) or the heater's own trigger:
the lower zone at its start threshold, the upper zone short as a TOU
window opens, the lower zone as one closes, or the heater dropping an
element mode. ``counted`` merges starts less than 30 minutes apart.
``seen.sources`` are when the compressor and each element ran; an
element counts only where the heater's power shows it running, by a
reading in the run or one at most a minute before it starts
(``Record.element_power_slack``; a meter reporting less often passes
its own). Power is recorded on change, so a handoff between the
elements at one wattage leaves no new reading. A drop to Heat Pump
within 5 seconds of a TOU window opening is the heater's own, not a
write (``Record.drop_within``, for a slower poll), and the upper start
threshold reads 104.9 degF at rest (``Record.resting_upper_on_f``).
``seen.slots`` are the energy per 10 minutes from the heater's own
power; ``seen.modes`` are the mode in force and whether the heat source
the heater reported showed it in effect, named by a heater profile
(``profile=``, the simulation's own by default, which names Vacation
and Power Off too; a mode it does not list has no name) from when its revision took effect (``revision_since=``).
``seen.gaps`` are where a
signal's record was missing, and a start a missing record could explain
gets no ``cause``. Set them beside the replay's ``result.heating``
(each interval's start, with its cause and trigger) and
``result.energy_by_slot()``.


Save and replay a scenario
==========================

A scenario, with or without its parameters, is a JSON document. Save
the ones you want to look at again, or attach one to a bug report:

.. code-block:: python

   import json
   from nwp500.sim import codec

   with open("scenario.json", "w") as f:
       json.dump(codec.scenario_to_document(scenario, params), f)

   with open("scenario.json") as f:
       scenario, params = codec.scenario_from_document(f.read())

``codec.result_to_document(result)`` writes a result the same
way. The other answers (``time_to_ready``, ``next_recovery``,
``recovery``, ``forecast``, ``active_cycle``, ``element_mode``,
``readiness``, ``standby`` and ``heater_profile``) are documents through
``codec.to_document``:

.. code-block:: python

   doc = codec.to_document(sim.time_to_ready(scenario, params))
   doc["kind"]             # "readiness"
   doc["deliverable_gal"]  # the answer's fields, at the top level

Each document has ``schema_version`` and ``kind``, the answer's type
in snake case (``codec.DOCUMENT_KINDS``). A heater profile's fields are
``profile.document()``: its facts and its ``revision``. Instants are ISO 8601 strings,
nested answers are objects, and a number that isn't finite is null, so
the document is strict JSON.


See also
========

* :doc:`/explanation/simulator`: the model, and how accurate it is
* :doc:`/reference/simulator-inputs`: every input, its unit, and where
  it comes from
* :doc:`/reference/python_api/sim`: the API
