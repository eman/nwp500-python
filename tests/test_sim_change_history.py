"""A heater's calibration from its values' changes: Home Assistant's
entity history (``sim_home_assistant.read_heater_history``), the frame
(``sim_adapters.change_history``) and the fits
(``sim_calibrate.calibrate_changes``)."""

import asyncio
import math
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pandas as pd
import pytest

from nwp500 import sim, status_history
from nwp500 import sim_adapters as sa
from nwp500 import sim_calibrate as sc
from nwp500 import sim_home_assistant as ha
from nwp500.enums import CurrentOperationMode, ErrorCode, HeatSource
from nwp500.models import DeviceStatus
from nwp500.sim.history import AMBIENT_DEFAULT_F
from nwp500.temperature import DeciCelsius

T0 = datetime(2026, 1, 5, tzinfo=UTC)
UA = 6.0
AIR_F = 60.0
MASS = sim.default_params().tank.thermal_mass_btu_f
H = timedelta(hours=1)


def _deci_c(f: float) -> int:
    return round((f - 32) / 1.8 * 10)


def quiet(
    status: dict[str, Any], hours: float = 24
) -> list[status_history.TimedStatus]:
    """A quiet tank cooling at ``UA`` toward ``AIR_F`` from 130 °F, a
    status every 30 s."""
    raw = status | {"compUse": 1, "dhwUse": 0, "heatUpperUse": 0}
    raw |= {"antiLegionellaOperationBusy": 0, "currentHeatUse": 0}
    out, tank, gap = [], 130.0, 4.0
    step = timedelta(seconds=30)
    t = T0
    while t < T0 + timedelta(hours=hours):
        s = raw | {
            "tankUpperTemperature": _deci_c(tank + gap / 2),
            "tankLowerTemperature": _deci_c(tank - gap / 2),
        }
        out.append((t, DeviceStatus.model_validate(s)))
        tank -= UA / MASS * (tank - AIR_F) * step.total_seconds() / 3600
        t += step
    return out


def changes_of(
    readings: list[status_history.TimedStatus],
) -> sa.ChangeRows:
    """What an entity history of ``readings`` holds: each value only
    where it changed."""

    def series(
        value: Callable[[DeviceStatus], Any],
    ) -> list[tuple[datetime, Any]]:
        out: list[tuple[datetime, Any]] = []
        for t, s in readings:
            v = value(s)
            if not out or out[-1][1] != v:
                out.append((t, v))
        return out

    def f(
        raw: Callable[[DeviceStatus], int],
    ) -> Callable[[DeviceStatus], float]:
        return lambda s: sa._from_device(DeciCelsius(raw(s)))

    return sa.ChangeRows(
        upper_f=series(f(lambda s: s.tank_upper_temperature_raw)),
        lower_f=series(f(lambda s: s.tank_lower_temperature_raw)),
        compressor_on=series(lambda s: bool(s.comp_use)),
        upper_element_on=series(lambda s: bool(s.heat_upper_use)),
        lower_element_on=series(lambda s: bool(s.heat_lower_use)),
        heat_source=series(lambda s: s.current_heat_use),
        dhw_in_use=series(lambda s: bool(s.dhw_use)),
        target_f=series(
            lambda s: sa._from_device(
                sa.HalfCelsius(s.hp_lower_off_temp_setting_raw)  # type: ignore[attr-defined]
            )
        ),
        operation_mode=series(lambda s: s.operation_mode),
        anti_legionella=series(
            lambda s: bool(s.anti_legionella_operation_busy)
        ),
        error_code=series(lambda s: s.error_code),
        power_w=series(lambda s: float(s.current_inst_power)),
        energy_to_setpoint_wh=series(lambda s: float(s.energy_to_setpoint)),
        heater_air_f=series(f(lambda s: s.ambient_temperature_raw)),
        setpoint_f=series(
            lambda s: sa._from_device(
                sa.HalfCelsius(s.dhw_temperature_setting_raw)  # type: ignore[attr-defined]
            )
        ),
        fan_rpm=series(lambda s: float(s.target_fan_rpm)),
    )


class TestTheFrame:
    def test_the_same_frame_as_the_statuses(
        self, device_status_dict: dict[str, Any]
    ) -> None:
        readings = quiet(device_status_dict, hours=2)
        # Running, heating and in use part of the time, in hybrid mode
        # and in error for a while.
        busy = device_status_dict | {"compUse": 2, "dhwUse": 2}
        busy |= {"operationMode": 64, "errorCode": 0}
        for i in range(60, 90):
            t, s = readings[i]
            raw = busy | {
                "tankUpperTemperature": s.tank_upper_temperature_raw,
                "tankLowerTemperature": s.tank_lower_temperature_raw,
            }
            # The lower element on for a while inside it.
            if 70 <= i < 80:
                raw |= {"heatLowerUse": 2}
            readings[i] = (t, DeviceStatus.model_validate(raw))
        from_statuses = sa.history(readings)
        from_changes = sa.change_history(
            changes_of(readings), (t for t, _ in readings)
        )
        lower = from_statuses["lower_element_on"].to_numpy()
        assert lower[70:80].all() and not lower[:70].any()
        assert not lower[80:].any()
        assert from_statuses["element_on"].to_numpy()[70:80].all()
        assert list(from_changes.columns) == list(from_statuses.columns)
        assert from_changes.index.equals(from_statuses.index)
        for column in from_statuses.columns:
            a = from_statuses[column].to_numpy()
            b = from_changes[column].to_numpy()
            assert ((a == b) | (a != a) & (b != b)).all(), column

    def test_the_cabinet_only_with_the_compressor_known_idle(
        self, device_status_dict: dict[str, Any]
    ) -> None:
        readings = quiet(device_status_dict, hours=1)
        t, s = readings[0]
        raw = device_status_dict | {
            "compUse": 0,
            "tankUpperTemperature": s.tank_upper_temperature_raw,
            "tankLowerTemperature": s.tank_lower_temperature_raw,
        }
        readings[0] = (t, DeviceStatus.model_validate(raw))
        frame = sa.history(readings)
        assert math.isnan(frame["heater_cabinet_f"].iloc[0])
        assert not math.isnan(frame["heater_cabinet_f"].iloc[1])

    def test_a_value_holds_until_its_next_change(self) -> None:
        rows = sa.ChangeRows(
            upper_f=[(T0, 130.0), (T0 + 2 * H, 128.0)],
            lower_f=[(T0 + H, 120.0)],
            compressor_on=[(T0, False), (T0 + 2 * H, True)],
            heater_air_f=[(T0, 61.0)],
        )
        frame = sa.change_history(rows, [T0, T0 + 3 * H])
        # A row at each instant heard and each change between them.
        assert list(frame.index) == [T0 + i * H for i in range(4)]
        assert frame["upper_f"].tolist() == [130.0, 130.0, 128.0, 128.0]
        assert math.isnan(frame["lower_f"].iloc[0])
        assert frame["lower_f"].iloc[1] == 120.0
        # The heater's own air only while the compressor runs.
        air = frame["heater_air_f"].tolist()
        assert math.isnan(air[1]) and air[2] == 61.0
        assert not bool(frame["dhw_in_use"].any())
        assert "power_w" not in frame.columns

    def test_what_is_excluded(self) -> None:
        rows = sa.ChangeRows(
            upper_f=[(T0, 130.0)],
            lower_f=[(T0, 120.0)],
            operation_mode=[
                (T0, CurrentOperationMode.STANDBY),
                (T0 + H, CurrentOperationMode.HYBRID_BOOST_MODE),
                (T0 + 2 * H, CurrentOperationMode.STANDBY),
            ],
            anti_legionella=[(T0, False), (T0 + 3 * H, True)],
            error_code=[(T0, ErrorCode.NO_ERROR), (T0 + 4 * H, ErrorCode(1))]
            if 1 in ErrorCode._value2member_map_
            else [(T0, ErrorCode.NO_ERROR)],
            heat_source=[(T0, HeatSource.HEATELEMENT)],
        )
        frame = sa.change_history(rows, [T0 + i * H for i in range(5)])
        excluded = frame["excluded"].tolist()
        assert excluded[:4] == [False, True, False, True]
        assert bool(frame["element_on"].all())

    def test_an_outage_is_unobserved(self) -> None:
        rows = sa.ChangeRows(
            upper_f=[(T0, 130.0)],
            lower_f=[(T0, 120.0)],
            outages=[(T0 + H + timedelta(minutes=5), T0 + 2 * H)],
        )
        frame = sa.change_history(rows, [T0 + i * H for i in range(4)])
        assert frame["dhw_in_use"].tolist() == [False, True, False, False]
        assert frame["excluded"].tolist() == [False, True, False, False]

    def test_nothing_heard_is_no_rows(self) -> None:
        rows = sa.ChangeRows(upper_f=[(T0, 130.0)], lower_f=[(T0, 120.0)])
        assert sa.change_history(rows, []).empty


class TestTheFits:
    def test_the_changes_calibrate_as_the_statuses(
        self, device_status_dict: dict[str, Any]
    ) -> None:
        readings = quiet(device_status_dict)
        heard = [t for t, _ in readings]
        done = sc.calibrate_changes(
            changes_of(readings), heard, ambient=AIR_F, notes=("read: a note",)
        )
        assert done.notes[0] == "read: a note"
        same = sc.calibrate(readings, ambient=AIR_F)
        assert done.tank == same.tank and done.tank.n_windows == 1
        assert done.calibration.params == same.calibration.params
        assert done.n_statuses == same.n_statuses

    def test_a_silence_is_a_gap(
        self, device_status_dict: dict[str, Any]
    ) -> None:
        readings = quiet(device_status_dict)
        # Nothing heard from 8 h to 11 h.
        heard = [t for t, _ in readings if not T0 + 8 * H < t < T0 + 11 * H]
        rows = changes_of(readings)
        done = sc.calibrate_changes(rows, heard, ambient=AIR_F)
        assert done.n_gaps == 1
        # The quiet after it; the one before ends on the silence, where
        # the score's windows end only on what was heard.
        assert done.tank.n_windows == 1

    def test_nothing_heard_is_refused(self) -> None:
        rows = sa.ChangeRows(upper_f=[(T0, 130.0)], lower_f=[(T0, 120.0)])
        with pytest.raises(sc.CalibrationInputError, match="observed"):
            sc.calibrate_changes(rows, [])


# ── Home Assistant ──────────────────────────────────────────────────


def _row(
    entity: str, at: datetime, state: str, unit: str | None = None
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "entity_id": entity,
        "state": state,
        "last_changed": at.isoformat(),
        "last_updated": at.isoformat(),
    }
    if unit:
        row["attributes"] = {"unit_of_measurement": unit}
    return row


class WindowedClient:
    """A Home Assistant that answers each ``read_history`` as its REST
    API does: the state in force at the window's start, stamped at the
    start, then the rows inside it."""

    def __init__(
        self,
        rows: Iterable[dict[str, Any]],
        units: dict[str, str | None],
        *,
        states: bool = True,
    ) -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            self.rows.setdefault(r["entity_id"], []).append(r)
        self.units = units
        self.states = states
        self.windows: list[tuple[datetime, datetime]] = []

    async def state(self, entity: str) -> ha.State:
        return ha.State(entity, 0.0, self.units.get(entity), T0)

    async def read_history(
        self, entities: Iterable[str], start: datetime, end: datetime
    ) -> ha.History:
        self.windows.append((start, end))
        names = list(entities)
        doc = []
        for n in names:
            rows = self.rows.get(n, [])
            before = [
                r for r in rows if ha._instant(r["last_updated"]) <= start
            ]
            inside = [
                r for r in rows if start < ha._instant(r["last_updated"]) <= end
            ]
            series = []
            if before:
                series.append(
                    before[-1]
                    | {
                        "last_changed": start.isoformat(),
                        "last_updated": start.isoformat(),
                    }
                )
            series += inside
            if series:
                doc.append(series)
        states = ha.parse_states(doc)
        units = ha.parse_units(doc)
        outages = ha.parse_outages(doc, end)
        return ha.History(
            ha.history_for(doc, names),
            {n: outages.get(n, []) for n in names},
            {n: units.get(n, []) for n in names},
            {n: states.get(n, []) for n in names} if self.states else None,
        )


ENTITIES = ha.HeaterEntities(
    heard="sensor.last_response",
    upper="sensor.upper",
    lower="sensor.lower",
    compressor="binary_sensor.compressor",
    operation_mode="sensor.mode",
    power="sensor.power",
)


UNITS: dict[str, str | None] = {
    "sensor.upper": "°F",
    "sensor.lower": "°F",
    "sensor.power": "W",
}


def _heater_rows(days: int = 3) -> list[dict[str, Any]]:
    rows = []
    t = T0
    end = T0 + timedelta(days=days)
    while t < end:
        rows.append(_row("sensor.last_response", t, t.isoformat()))
        t += timedelta(minutes=10)
    rows += [
        _row("sensor.upper", T0, "130.0", "°F"),
        # Recorded in °C for a while: 54.0 °C is 129.2 °F.
        _row("sensor.upper", T0 + 30 * H, "54.0", "°C"),
        _row("sensor.upper", T0 + 50 * H, "128.0", "°F"),
        _row("sensor.lower", T0, "120.0", "°F"),
        _row("binary_sensor.compressor", T0, "off"),
        _row("binary_sensor.compressor", T0 + 20 * H, "on"),
        _row("binary_sensor.compressor", T0 + 21 * H, "off"),
        _row("sensor.mode", T0, "STANDBY"),
        _row("sensor.mode", T0 + 40 * H, "HYBRID_BOOST_MODE"),
        _row("sensor.mode", T0 + 41 * H, "NOT_A_MODE"),
        _row("sensor.power", T0, "0.45", "kW"),
        # Down across the second window's start.
        _row("sensor.power", T0 + 23 * H, "unavailable"),
        _row("sensor.power", T0 + 25 * H, "450", "W"),
    ]
    return rows


def _read(client: WindowedClient, days: int = 3) -> ha.HeaterHistory:
    return asyncio.run(
        ha.read_heater_history(
            cast(ha.HomeAssistantClient, client),
            ENTITIES,
            T0,
            T0 + timedelta(days=days),
        )
    )


class TestTheReader:
    def test_states_keep_what_is_not_a_number(self) -> None:
        doc = [
            [
                _row("binary_sensor.c", T0, "on"),
                _row("binary_sensor.c", T0 + H, "unavailable"),
            ]
        ]
        assert ha.parse_states(doc) == {
            "binary_sensor.c": [(T0, "on"), (T0 + H, "unavailable")]
        }
        assert ha.parse_history(doc) == {"binary_sensor.c": []}

    def test_a_day_at_a_time(self) -> None:
        client = WindowedClient(_heater_rows(), UNITS)
        got = _read(client)
        assert client.windows == [
            (T0 + timedelta(days=d), T0 + timedelta(days=d + 1))
            for d in range(3)
        ]
        # Each response once; no window's opening row counts as one.
        assert len(got.observed) == len(set(got.observed))
        assert got.observed[0] == T0 + timedelta(minutes=10)
        assert T0 + timedelta(days=1) in got.observed
        r = got.rows
        # Each value once, however many windows repeat it.
        assert r.lower_f == [(T0, 120.0)]
        assert [v for _, v in r.upper_f] == pytest.approx([130.0, 129.2, 128.0])
        assert r.compressor_on == [
            (T0, False),
            (T0 + 20 * H, True),
            (T0 + 21 * H, False),
        ]
        assert r.operation_mode == [
            (T0, CurrentOperationMode.STANDBY),
            (T0 + 40 * H, CurrentOperationMode.HYBRID_BOOST_MODE),
        ]
        assert r.power_w == [(T0, 450.0)]
        # One outage, across the windows' edge.
        assert list(r.outages) == [(T0 + 23 * H, T0 + 25 * H)]
        assert any("operation_mode: 1 states" in n for n in got.notes)
        assert any("unavailable 1 times (2.0 h)" in n for n in got.notes)
        assert any("anti-legionella cycle is not" in n for n in got.notes)

    def test_the_fans_speed(self) -> None:
        entities = replace(ENTITIES, fan_rpm="sensor.fan")
        rows = [
            *_heater_rows(),
            _row("sensor.fan", T0, "0", "RPM"),
            _row("sensor.fan", T0 + 20 * H, "550", "RPM"),
            _row(
                "sensor.fan", T0 + 20 * H + timedelta(minutes=9), "900", "RPM"
            ),
            _row("sensor.fan", T0 + 21 * H, "0", "RPM"),
        ]
        client = WindowedClient(rows, UNITS | {"sensor.fan": "RPM"})
        got = asyncio.run(
            ha.read_heater_history(
                cast(ha.HomeAssistantClient, client),
                entities,
                T0,
                T0 + timedelta(days=3),
            )
        )
        assert [v for _, v in got.rows.fan_rpm] == [0.0, 550.0, 900.0, 0.0]
        frame = sa.change_history(got.rows, got.observed)
        at = frame.index.get_indexer(
            [pd.Timestamp(T0 + 20 * H + timedelta(minutes=30))], method="ffill"
        )[0]
        assert frame["fan_rpm"].iloc[at] == 900.0
        # Without the entity the frame has no such column.
        plain = _read(WindowedClient(_heater_rows(), UNITS))
        assert not plain.rows.fan_rpm
        assert "fan_rpm" not in sa.change_history(plain.rows, plain.observed)

    def test_it_calibrates(self) -> None:
        client = WindowedClient(_heater_rows(), UNITS)
        got = _read(client)
        done = sc.calibrate_changes(
            got.rows, got.observed, ambient=AIR_F, notes=got.notes
        )
        assert done.n_statuses >= len(got.observed)
        assert got.notes[0] in done.notes

    def test_a_client_without_states_is_refused(self) -> None:
        client = WindowedClient(_heater_rows(), UNITS, states=False)
        with pytest.raises(ha.HomeAssistantError, match="no states"):
            _read(client)

    def test_the_probes_are_needed(self) -> None:
        rows = [r for r in _heater_rows() if r["entity_id"] != "sensor.lower"]
        client = WindowedClient(rows, UNITS)
        with pytest.raises(ha.HomeAssistantError, match="probes"):
            _read(client)

    def test_an_optional_entity_in_no_unit_is_left_out(self) -> None:
        client = WindowedClient(_heater_rows(), UNITS | {"sensor.power": "V"})
        got = _read(client)
        assert not got.rows.power_w
        assert any("power_w: not read" in n for n in got.notes)

    def test_power_and_energy_units(self) -> None:
        assert ha.to_w(0.5, "kW") == 500.0
        assert ha.to_wh(1.5, "kWh") == 1500.0
        with pytest.raises(ValueError, match="power"):
            ha.to_w(1.0, "V")


class TestTheFirstReview:
    def test_a_window_must_move_forward(self) -> None:
        client = WindowedClient(_heater_rows(), UNITS)
        for window in (timedelta(0), -H):
            with pytest.raises(ValueError, match="positive"):
                asyncio.run(
                    ha.read_heater_history(
                        cast(ha.HomeAssistantClient, client),
                        ENTITIES,
                        T0,
                        T0 + H,
                        window=window,
                    )
                )
        assert client.windows == []

    def test_the_heat_source_says_when_the_compressor_runs(self) -> None:
        rows = sa.ChangeRows(
            upper_f=[(T0, 130.0)],
            lower_f=[(T0, 120.0)],
            heat_source=[
                (T0, HeatSource.NONE),
                (T0 + H, HeatSource.HEATPUMP),
                (T0 + 2 * H, HeatSource.HEATPUMP_HEATELEMENT),
                (T0 + 3 * H, HeatSource.HEATELEMENT),
            ],
            heater_air_f=[(T0, 61.0)],
        )
        frame = sa.change_history(rows, [T0 + i * H for i in range(4)])
        assert frame["compressor_on"].tolist() == [False, True, True, False]
        assert frame["element_on"].tolist() == [False, False, True, True]
        assert frame["heater_air_f"].iloc[1] == 61.0

    def test_an_outage_reaches_the_meters_draws(self) -> None:
        rows = sa.ChangeRows(
            upper_f=[(T0, 130.0)],
            lower_f=[(T0, 120.0)],
            outages=[(T0 + H + timedelta(minutes=5), T0 + 2 * H)],
        )
        frame = sa.change_history(rows, [T0 + i * H for i in range(4)])
        sa.add_inputs(frame, drawing=[], circulating=[])
        assert frame["drawing"].tolist() == [False, True, False, False]
        assert not bool(frame["circulating"].any())

    def test_an_unavailable_heartbeat_is_no_response(self) -> None:
        # Down from 22 h to 26 h: across the second window's start.
        down = T0 + 22 * H + timedelta(minutes=1)
        rows = [
            *_heater_rows(),
            _row("sensor.last_response", down, "unavailable"),
        ]
        rows = [
            r
            for r in rows
            if not (
                r["entity_id"] == "sensor.last_response"
                and T0 + 22 * H + timedelta(minutes=1)
                < ha._instant(r["last_updated"])
                < T0 + 26 * H
            )
        ]
        rows.append(_row("sensor.last_response", T0 + 26 * H, "back"))
        got = _read(WindowedClient(rows, UNITS))
        assert not any(
            T0 + 22 * H + timedelta(minutes=1) <= t < T0 + 26 * H
            for t in got.observed
        )
        assert (
            T0 + 22 * H + timedelta(minutes=1),
            T0 + 26 * H,
        ) in got.rows.outages

    def test_an_enums_own_unknown_is_a_value(self) -> None:
        rows = [
            *_heater_rows(),
            _row("sensor.source", T0, "HEATPUMP"),
            _row("sensor.source", T0 + 2 * H, "UNKNOWN"),
            _row("sensor.source", T0 + 4 * H, "unknown"),
            _row("sensor.source", T0 + 5 * H, "HEATPUMP"),
        ]
        entities = ha.HeaterEntities(
            heard=ENTITIES.heard,
            upper=ENTITIES.upper,
            lower=ENTITIES.lower,
            heat_source="sensor.source",
        )
        got = asyncio.run(
            ha.read_heater_history(
                cast(ha.HomeAssistantClient, WindowedClient(rows, UNITS)),
                entities,
                T0,
                T0 + timedelta(days=1),
            )
        )
        assert got.rows.heat_source == [
            (T0, HeatSource.HEATPUMP),
            (T0 + 2 * H, HeatSource.NONE),
            (T0 + 5 * H, HeatSource.HEATPUMP),
        ]
        assert list(got.rows.outages) == [(T0 + 4 * H, T0 + 5 * H)]

    def test_the_heat_sources_state_keys_are_values(self) -> None:
        rows = [
            *_heater_rows(),
            _row("sensor.source", T0, "HEATPUMP"),
            _row("sensor.source", T0 + H, "none"),
            _row("sensor.source", T0 + 2 * H, "heat_pump"),
            _row("sensor.source", T0 + 3 * H, "electric"),
            _row("sensor.source", T0 + 4 * H, "heat_pump_and_electric"),
            _row("sensor.source", T0 + 5 * H, "unavailable"),
            _row("sensor.source", T0 + 6 * H, "none"),
        ]
        entities = ha.HeaterEntities(
            heard=ENTITIES.heard,
            upper=ENTITIES.upper,
            lower=ENTITIES.lower,
            heat_source="sensor.source",
        )
        got = asyncio.run(
            ha.read_heater_history(
                cast(ha.HomeAssistantClient, WindowedClient(rows, UNITS)),
                entities,
                T0,
                T0 + timedelta(days=1),
            )
        )
        assert got.rows.heat_source == [
            (T0, HeatSource.HEATPUMP),
            (T0 + H, HeatSource.NONE),
            (T0 + 2 * H, HeatSource.HEATPUMP),
            (T0 + 3 * H, HeatSource.HEATELEMENT),
            (T0 + 4 * H, HeatSource.HEATPUMP_HEATELEMENT),
            (T0 + 6 * H, HeatSource.NONE),
        ]
        assert list(got.rows.outages) == [(T0 + 5 * H, T0 + 6 * H)]

    def test_a_row_recorded_in_no_unit_is_left_out(self) -> None:
        # Today in °F; this row was recorded with no unit at all.
        rows = [*_heater_rows(), _row("sensor.lower", T0 + 5 * H, "20.0")]
        got = _read(WindowedClient(rows, UNITS))
        assert got.rows.lower_f == [(T0, 120.0)]
        assert any("lower_f: 1 states" in n for n in got.notes)


class TestRunsWithoutAir:
    @staticmethod
    def _runs(air: bool) -> tuple[sa.ChangeRows, list[datetime]]:
        """Five days, a 1 h compressor run each, the lower probe rising
        from 100 °F to its 140 °F target."""
        lower: list[tuple[datetime, Any]] = []
        compressor: list[tuple[datetime, Any]] = []
        for d in range(5):
            on = T0 + timedelta(days=d, hours=6)
            compressor += [(on, True), (on + H, False)]
            lower += [
                (on + timedelta(minutes=5 * i), 100.0 + 40.0 * i / 12)
                for i in range(13)
            ]
        rows = sa.ChangeRows(
            upper_f=[(T0, 140.0)],
            lower_f=lower,
            compressor_on=compressor,
            target_f=[(T0, 140.0)],
            heater_air_f=[(T0, 65.0)] if air else (),
        )
        step = timedelta(seconds=30)
        heard = [T0 + i * step for i in range(int(timedelta(days=5) / step))]
        return rows, heard

    def test_the_report_names_the_missing_air(self) -> None:
        rows, heard = self._runs(air=False)
        done = sc.calibrate_changes(rows, heard)
        assert (done.n_runs, done.n_runs_without_air) == (5, 5)
        why = {t.name: t.why for t in sc.report(done)}[
            "Heat at 65 °F air, 120 °F water (BTU/h)"
        ]
        assert why.startswith(
            "5 of 5 compressor runs have no air temperature (no air given, "
            "and no heater ambient reading while the compressor runs)"
        )
        assert sc.air_unread_note(done) in done.notes

    def test_with_the_heaters_air_every_run_is_read(self) -> None:
        rows, heard = self._runs(air=True)
        done = sc.calibrate_changes(rows, heard)
        assert (done.n_runs, done.n_runs_without_air) == (5, 0)
        why = {t.name: t.why for t in sc.report(done)}[
            "Heat at 65 °F air, 120 °F water (BTU/h)"
        ]
        assert "no air temperature" not in why
        assert sc.air_unread_note(done) == ""


END = T0 + timedelta(days=3)
TANK_HEATER = ha.HeaterEntities(
    heard="sensor.last_status",
    upper="sensor.upper",
    lower="sensor.lower",
    compressor="binary_sensor.compressor",
)
FLOW = "sensor.draw_flow"
TANK_UNITS: dict[str, str | None] = {
    "sensor.upper": "°F",
    "sensor.lower": "°F",
    FLOW: "gal/min",
    "sensor.pump": "rpm",
}


def _tank_rows() -> list[dict[str, Any]]:
    """Three days of a full tank: heard every minute, a recovery 4 h
    before ``END``, a draw of 2 gal/min for 15 minutes 2 h before it."""
    rows = []
    t = T0
    while t <= END:
        rows.append(_row("sensor.last_status", t, t.isoformat()))
        t += timedelta(minutes=1)
    draw = END - 2 * H
    rows += [
        _row("sensor.upper", T0, "140.0", "°F"),
        _row("sensor.lower", T0, "139.6", "°F"),
        _row("binary_sensor.compressor", T0, "off"),
        _row("binary_sensor.compressor", END - 4 * H, "on"),
        _row("binary_sensor.compressor", END - 3.5 * H, "off"),
        _row(FLOW, T0, "0.0", "gal/min"),
        _row(FLOW, draw, "2.0", "gal/min"),
        _row(FLOW, draw + timedelta(minutes=15), "0.0", "gal/min"),
        _row("sensor.pump", T0, "0.0", "rpm"),
    ]
    return rows


def _keeper(client: WindowedClient, **entities: Any) -> ha.HomeAssistantTank:
    return ha.HomeAssistantTank(
        cast(ha.HomeAssistantClient, client),
        TANK_HEATER,
        FLOW,
        ha.Entities(**entities),
    )


class TestTheLayersKeptCurrent:
    P = sim.default_params()

    def test_its_layers_are_layers_from_changes(self) -> None:
        client = WindowedClient(_tank_rows(), TANK_UNITS)
        keeper = _keeper(client)
        asyncio.run(keeper.read(END))
        got = keeper.layers(END, self.P)
        history = asyncio.run(
            ha.read_heater_history(
                cast(ha.HomeAssistantClient, client),
                TANK_HEATER,
                END - ha.TANK_WINDOW,
                END,
            )
        )
        flow = asyncio.run(
            client.read_history([FLOW], END - ha.TANK_WINDOW, END)
        )
        readings, _ = flow.converted(FLOW, "gal/min", ha.to_gpm, END)
        want = sa.layers_from_changes(
            history.rows, history.observed, self.P, at=END, flow=readings
        )
        assert want is not None and got.layers_f == pytest.approx(want)
        laid = keeper.layers(END, self.P, (130.0, 120.0)).layers_f
        assert laid is not None and laid != got.layers_f

    def test_no_history_read_gives_no_layers(self) -> None:
        keeper = _keeper(WindowedClient(_tank_rows(), TANK_UNITS))
        got = keeper.layers(END, self.P)
        assert got.layers_f is None
        assert "layers: no history read" in got.notes

    def test_a_tank_flow_replays_as_layers_from_changes(self) -> None:
        """``flow_volume="tank"`` goes through to the replay: each
        gallon tank water, more heat out than a delivered one through
        the valve."""
        p = sim.site_example_params()
        client = WindowedClient(_tank_rows(), TANK_UNITS)
        keeper = ha.HomeAssistantTank(
            cast(ha.HomeAssistantClient, client),
            TANK_HEATER,
            FLOW,
            flow_volume="tank",
        )
        asyncio.run(keeper.read(END))
        got = keeper.layers(END, p).layers_f
        history = asyncio.run(
            ha.read_heater_history(
                cast(ha.HomeAssistantClient, client),
                TANK_HEATER,
                END - ha.TANK_WINDOW,
                END,
            )
        )
        flow = asyncio.run(
            client.read_history([FLOW], END - ha.TANK_WINDOW, END)
        )
        readings, _ = flow.converted(FLOW, "gal/min", ha.to_gpm, END)

        def want(volume: Any) -> Any:
            return sa.layers_from_changes(
                history.rows,
                history.observed,
                p,
                at=END,
                flow=readings,
                flow_volume=volume,
            )

        tank, delivered = want("tank"), want("delivered")
        assert got is not None and tank is not None and delivered is not None
        assert got == pytest.approx(tank)
        assert tank != pytest.approx(delivered)

    def test_without_an_air_entity_the_heaters_own(self) -> None:
        from dataclasses import replace

        heater = replace(TANK_HEATER, ambient="sensor.heater_air")
        rows = [
            *_tank_rows(),
            # 50 °F running, the cabinet's 80 idle.
            _row("sensor.heater_air", T0, "80.0", "°F"),
            _row("sensor.heater_air", END - 4 * H, "50.0", "°F"),
            _row("sensor.heater_air", END - 3.5 * H, "80.0", "°F"),
        ]
        units = TANK_UNITS | {"sensor.heater_air": "°F"}
        own = ha.HomeAssistantTank(
            cast(ha.HomeAssistantClient, WindowedClient(rows, units)),
            heater,
            FLOW,
            ha.Entities(),
        )
        asyncio.run(own.read(END))
        got = own.layers(END, self.P)
        plain = _keeper(WindowedClient(_tank_rows(), TANK_UNITS))
        asyncio.run(plain.read(END))
        default = plain.layers(END, self.P)
        assert got.layers_f is not None and default.layers_f is not None
        assert got.layers_f != pytest.approx(default.layers_f)
        assert (
            "layers: the air is the heater's own reading while its compressor "
            "runs"
        ) in got.notes
        assert not any("heater's own" in n for n in default.notes)

    def test_without_a_settled_reading_it_says_the_default(self) -> None:
        from dataclasses import replace

        heater = replace(TANK_HEATER, ambient="sensor.heater_air")
        # Its first reading after the only run: none while it ran.
        rows = [
            *_tank_rows(),
            _row("sensor.heater_air", END - 3 * H, "80.0", "°F"),
        ]
        units = TANK_UNITS | {"sensor.heater_air": "°F"}
        keeper = ha.HomeAssistantTank(
            cast(ha.HomeAssistantClient, WindowedClient(rows, units)),
            heater,
            FLOW,
            ha.Entities(),
        )
        asyncio.run(keeper.read(END))
        got = keeper.layers(END, self.P)
        assert got.layers_f is not None
        assert not any("is the heater's own" in n for n in got.notes)
        assert (
            "layers: the heater's air not read while its compressor ran 5 "
            "minutes: the air is the default, 65 °F"
        ) in got.notes

    def test_a_run_heard_only_across_a_silence_gives_no_air(self) -> None:
        """Heard at the run's first minute and its last two, silent in
        between: never five minutes heard, so the air is the default,
        as the steps take it."""
        from dataclasses import replace

        heater = replace(TANK_HEATER, ambient="sensor.heater_air")
        run = END - 4 * H
        silent = (run + timedelta(minutes=1), run + timedelta(minutes=28))
        rows = [
            r
            for r in _tank_rows()
            if not (
                r["entity_id"] == "sensor.last_status"
                and silent[0]
                < datetime.fromisoformat(r["last_updated"])
                < silent[1]
            )
        ]
        rows.append(_row("sensor.heater_air", run, "50.0", "°F"))
        units = TANK_UNITS | {"sensor.heater_air": "°F"}
        keeper = ha.HomeAssistantTank(
            cast(ha.HomeAssistantClient, WindowedClient(rows, units)),
            heater,
            FLOW,
            ha.Entities(),
        )
        asyncio.run(keeper.read(END))
        got = keeper.layers(END, self.P)
        assert not any("is the heater's own" in n for n in got.notes)
        assert any("the air is the default" in n for n in got.notes)

    def test_later_reads_ask_only_for_what_is_new(self) -> None:
        once = WindowedClient(_tank_rows(), TANK_UNITS)
        whole = _keeper(once)
        asyncio.run(whole.read(END))
        client = WindowedClient(_tank_rows(), TANK_UNITS)
        keeper = _keeper(client)
        for at in (END - 3 * H, END - 1 * H, END):
            asyncio.run(keeper.read(at))
        # Each read from the last: none reaches back past it.
        assert client.windows[-1][0] == END - 1 * H
        a = whole.layers(END, self.P).layers_f
        b = keeper.layers(END, self.P).layers_f
        assert a is not None and b is not None
        # The whole read hears the heater from a minute into its window
        # (the window's opening row is no response), so its replay
        # starts a minute later.
        assert b == pytest.approx(a, abs=0.01)

    def test_the_pump_gives_the_runs(self) -> None:
        client = WindowedClient(_tank_rows(), TANK_UNITS)
        keeper = _keeper(client, circulation_speed="sensor.pump")
        asyncio.run(keeper.read(END))
        got = keeper.layers(END, self.P)
        assert got.layers_f is not None
        assert not any("circulation" in n for n in got.notes)

    def test_no_flow_history_is_no_layers(self) -> None:
        rows = [r for r in _tank_rows() if r["entity_id"] != FLOW]
        keeper = _keeper(WindowedClient(rows, TANK_UNITS))
        asyncio.run(keeper.read(END))
        got = keeper.layers(END, self.P)
        assert got.layers_f is None
        assert f"layers: no history of {FLOW} read" in got.notes

    def test_before_a_read_there_are_no_layers(self) -> None:
        keeper = _keeper(WindowedClient(_tank_rows(), TANK_UNITS))
        got = keeper.layers(END, self.P)
        assert got.layers_f is None and got.notes == (
            "layers: no history read",
        )

    def test_a_failed_read_is_noted_and_read_again(self) -> None:
        class Failing(WindowedClient):
            fail = True

            async def read_history(
                self, entities: Iterable[str], start: datetime, end: datetime
            ) -> ha.History:
                if self.fail and FLOW in entities:
                    raise ha.HomeAssistantError("down")
                return await super().read_history(entities, start, end)

        client = Failing(_tank_rows(), TANK_UNITS)
        keeper = _keeper(client)
        asyncio.run(keeper.read(END - H))
        assert keeper.layers(END - H, self.P).layers_f is None
        client.fail = False
        asyncio.run(keeper.read(END))
        # The flow is read again from the window's start, not from the
        # failed read.
        assert client.windows[-1][0] == END - ha.TANK_WINDOW
        assert keeper.layers(END, self.P).layers_f is not None


class TestARestart:
    P = sim.default_params()

    def test_the_replay_walks_across_it(self) -> None:
        """Home Assistant restarting an hour ago: the heater unavailable
        for three minutes, the flow for four. The replay holds."""
        back = END - H + timedelta(minutes=3)
        restart = [
            _row("sensor.last_status", END - H, "unavailable"),
            _row("sensor.upper", END - H, "unavailable"),
            _row("sensor.upper", back, "140.0", "°F"),
            _row(FLOW, END - H, "unavailable"),
            _row(FLOW, back + timedelta(minutes=1), "0.0", "gal/min"),
        ]
        whole = _keeper(WindowedClient(_tank_rows(), TANK_UNITS))
        asyncio.run(whole.read(END))
        keeper = _keeper(WindowedClient(_tank_rows() + restart, TANK_UNITS))
        asyncio.run(keeper.read(END))
        want = whole.layers(END, self.P)
        got = keeper.layers(END, self.P)
        assert want.layers_f is not None and got.layers_f is not None, got.notes
        assert got.layers_f == pytest.approx(want.layers_f)


class TestAPumpOutageInARun:
    P = replace(
        sim.default_params(),
        circulation=sim.CirculationParams(displaced_gal=1.0, flow_gpm=2.0),
    )

    def heat(self, pump: list[dict[str, Any]]) -> tuple[float, ...]:
        rows = [r for r in _tank_rows() if r["entity_id"] != "sensor.pump"]
        keeper = _keeper(
            WindowedClient(rows + pump, TANK_UNITS),
            circulation_speed="sensor.pump",
        )
        asyncio.run(keeper.read(END))
        got = keeper.layers(END, self.P)
        assert got.layers_f is not None, got.notes
        return got.layers_f

    def test_a_run_going_in_holds_only_as_a_sampled_speed(self) -> None:
        start, down = END - 2 * H, END - 2 * H + timedelta(minutes=2)
        outage = [
            _row("sensor.pump", T0, "0", "rpm"),
            _row("sensor.pump", start, "2000", "rpm"),
            _row("sensor.pump", down, "unavailable"),
            _row("sensor.pump", END - H, "0", "rpm"),
        ]
        stopped = [
            _row("sensor.pump", T0, "0", "rpm"),
            _row("sensor.pump", start, "2000", "rpm"),
            _row("sensor.pump", down + ha.PUMP_STALE, "0", "rpm"),
        ]
        assert self.heat(outage) == pytest.approx(self.heat(stopped))


class TestTheKeeperFirstReview:
    P = sim.default_params()

    def test_the_flow_is_never_taken_off_as_circulation(self) -> None:
        from dataclasses import replace

        rows = [
            *_tank_rows(),
            _row(
                "sensor.pump", END - 2 * H - timedelta(minutes=1), "2000", "rpm"
            ),
            _row(
                "sensor.pump", END - 2 * H + timedelta(minutes=20), "0", "rpm"
            ),
        ]

        def heat(share: float) -> tuple[float, ...]:
            p = replace(
                self.P,
                circulation=sim.CirculationParams(
                    displaced_gal=1.0, flow_gpm=2.0, meter_share=share
                ),
            )
            keeper = _keeper(
                WindowedClient(rows, TANK_UNITS),
                circulation_speed="sensor.pump",
            )
            asyncio.run(keeper.read(END))
            got = keeper.layers(END, p)
            assert got.layers_f is not None
            return got.layers_f

        assert heat(0.81) == pytest.approx(heat(0.0))

    def test_an_optional_unit_unread_leaves_the_rest(self) -> None:
        class NoAir(WindowedClient):
            async def state(self, entity: str) -> ha.State:
                if entity == "sensor.air":
                    raise ha.HomeAssistantError("404")
                return await super().state(entity)

        rows = [*_tank_rows(), _row("sensor.air", T0, "60.0", "°F")]
        client = NoAir(rows, TANK_UNITS | {"sensor.air": "°F"})
        keeper = _keeper(client, air="sensor.air")
        asyncio.run(keeper.read(END))
        got = keeper.layers(END, self.P)
        assert got.layers_f is not None
        assert any("sensor.air's unit not read" in n for n in got.notes)

    def test_after_a_failed_read_the_unread_flow_is_unknown(self) -> None:
        class Failing(WindowedClient):
            fail = False

            async def read_history(
                self, entities: Iterable[str], start: datetime, end: datetime
            ) -> ha.History:
                if self.fail and FLOW in entities:
                    raise ha.HomeAssistantError("down")
                return await super().read_history(entities, start, end)

        client = Failing(_tank_rows(), TANK_UNITS)
        keeper = _keeper(client)
        # Read before the draw, then fail across it.
        asyncio.run(keeper.read(END - 3 * H))
        client.fail = True
        asyncio.run(keeper.read(END))
        got = keeper.layers(END, self.P)
        assert any("nothing read since" in n for n in got.notes)
        # The unread span is an outage of the flow: no layers rather
        # than a replay that holds the flow at zero through the draw.
        assert got.layers_f is None


class TestTheReplaysAir:
    """An air unknown, unavailable or in no unit this reads, is the
    default air, not the last reading held."""

    P = sim.default_params()
    OUT = END - 12 * H

    def _heat(
        self, air_rows: list[dict[str, Any]], unit: str
    ) -> tuple[float, ...]:
        client = WindowedClient(
            [*_tank_rows(), *air_rows], TANK_UNITS | {"sensor.air": unit}
        )
        keeper = _keeper(client, air="sensor.air")
        asyncio.run(keeper.read(END))
        got = keeper.layers(END, self.P)
        assert got.layers_f is not None, got.notes
        return got.layers_f

    def _default_from_out(self) -> tuple[float, ...]:
        return self._heat(
            [
                _row("sensor.air", T0, "40.0", "°F"),
                _row("sensor.air", self.OUT, str(AMBIENT_DEFAULT_F), "°F"),
            ],
            "°F",
        )

    def test_an_outage_is_the_default_air(self) -> None:
        held = self._heat([_row("sensor.air", T0, "40.0", "°F")], "°F")
        out = self._heat(
            [
                _row("sensor.air", T0, "40.0", "°F"),
                _row("sensor.air", self.OUT, "unavailable"),
            ],
            "°F",
        )
        assert out == pytest.approx(self._default_from_out())
        assert out != pytest.approx(held)

    def test_a_reading_in_no_unit_is_the_default_air(self) -> None:
        out = self._heat(
            [
                _row("sensor.air", T0, "40.0", "°F"),
                _row("sensor.air", self.OUT, "300.0", "lux"),
            ],
            "°F",
        )
        assert out == pytest.approx(self._default_from_out())


class TestThePumpThirdReview:
    P = sim.default_params()

    def test_a_reading_in_no_unit_outside_the_span_is_no_matter(self) -> None:
        rows = [
            _row("sensor.pump", T0, "500", "lux"),
            _row("sensor.pump", T0 + H, "0", "rpm"),
        ]
        client = WindowedClient(rows, TANK_UNITS)
        got = asyncio.run(client.read_history(["sensor.pump"], T0, END))
        runs, unknown, why = ha.known_runs(
            got, "sensor.pump", "rpm", T0 + 2 * H, END
        )
        assert runs == [] and unknown == [] and why is None
        runs, _, why = ha.known_runs(got, "sensor.pump", "rpm", T0, END)
        assert runs is None and why == "1 readings in no speed unit"

    def test_the_pumps_outages_count_when_its_runs_are_unknown(self) -> None:
        from dataclasses import replace

        p = replace(
            self.P,
            circulation=sim.CirculationParams(displaced_gal=1.0, flow_gpm=2.0),
        )
        rows = [r for r in _tank_rows() if r["entity_id"] != "sensor.pump"] + [
            # Unavailable from the start: the runs are unknown.
            _row("sensor.pump", T0, "unavailable"),
            _row("sensor.pump", END - H, "0", "rpm"),
        ]

        def heat(pump: bool) -> tuple[float, ...]:
            keeper = _keeper(
                WindowedClient(rows, TANK_UNITS),
                **({"circulation_speed": "sensor.pump"} if pump else {}),
            )
            asyncio.run(keeper.read(END))
            got = keeper.layers(END, p)
            assert got.layers_f is not None, got.notes
            return got.layers_f

        # Across its outage the pump's speed holds: no run.
        assert heat(True) == pytest.approx(heat(False))


class TestTheKeeperFourthReview:
    P = sim.default_params()

    def test_a_read_without_the_flow_is_read_again(self) -> None:
        class Dropping(WindowedClient):
            drop = False

            async def read_history(
                self, entities: Iterable[str], start: datetime, end: datetime
            ) -> ha.History:
                got = await super().read_history(entities, start, end)
                if self.drop:
                    got.readings[FLOW] = []
                return got

        client = Dropping(_tank_rows(), TANK_UNITS)
        keeper = _keeper(client)
        asyncio.run(keeper.read(END - 3 * H))
        client.drop = True
        asyncio.run(keeper.read(END))
        got = keeper.layers(END, self.P)
        assert f"layers: no history of {FLOW} read" in got.notes
        # Not replayed as if the flow held at zero through the draw.
        assert got.layers_f is None
        client.drop = False
        asyncio.run(keeper.read(END))
        # Read again from the last read that held the flow.
        assert client.windows[-1][0] == END - 3 * H
        assert keeper.layers(END, self.P).layers_f is not None


class TestTheKeeperFifthReview:
    P = sim.default_params()

    def test_an_omitted_pump_is_unknown_not_held(self) -> None:
        from dataclasses import replace

        p = replace(
            self.P,
            circulation=sim.CirculationParams(displaced_gal=1.0, flow_gpm=2.0),
        )

        class Dropping(WindowedClient):
            drop = False

            async def read_history(
                self, entities: Iterable[str], start: datetime, end: datetime
            ) -> ha.History:
                names = [
                    n
                    for n in entities
                    if not (self.drop and n == "sensor.pump")
                ]
                return await super().read_history(names, start, end)

        def heat(drop: bool) -> tuple[float, ...]:
            client = Dropping(_tank_rows(), TANK_UNITS)
            keeper = _keeper(client, circulation_speed="sensor.pump")
            asyncio.run(keeper.read(END - 3 * H))
            client.drop = drop
            asyncio.run(keeper.read(END))
            got = keeper.layers(END, p)
            assert got.layers_f is not None, got.notes
            return got.layers_f

        # Unread, the pump's speed holds, idle.
        assert heat(True) == pytest.approx(heat(False))

    def test_an_omitted_demand_is_an_unknown_state(self) -> None:
        got = ha.History(
            {FLOW: [(T0, 0.0)]}, {FLOW: []}, None, {FLOW: [(T0, "0.0")]}
        )
        marked = ha._unread_marked(got, [FLOW, "binary_sensor.demand"], T0, END)
        assert marked.outages["binary_sensor.demand"] == [(T0, END)]
        assert marked.states is not None
        assert marked.states["binary_sensor.demand"] == [(T0, "unknown")]
        assert marked.states[FLOW] == [(T0, "0.0")]


class TestTheKeeperSixthReview:
    P = sim.default_params()

    def test_an_omitted_compressor_is_no_heating_credited(self) -> None:
        class Dropping(WindowedClient):
            drop = False

            async def read_history(
                self, entities: Iterable[str], start: datetime, end: datetime
            ) -> ha.History:
                names = [
                    n
                    for n in entities
                    if not (self.drop and n == "binary_sensor.compressor")
                ]
                return await super().read_history(names, start, end)

        client = Dropping(_tank_rows(), TANK_UNITS)
        keeper = _keeper(client)
        # Read while the compressor runs, then omit it across its stop.
        asyncio.run(keeper.read(END - 3.75 * H))
        client.drop = True
        asyncio.run(keeper.read(END))
        got = keeper.layers(END, self.P)
        assert any(
            n.startswith("compressor_on: nothing read") for n in got.notes
        )
        # Unobserved to the end: no layers, not a tank heated
        # throughout.
        assert got.layers_f is None

    def test_a_compressor_omitted_from_one_window_is_unobserved(self) -> None:
        class Dropping(WindowedClient):
            async def read_history(
                self, entities: Iterable[str], start: datetime, end: datetime
            ) -> ha.History:
                # The last day's window has nothing of the compressor.
                names = [
                    n
                    for n in entities
                    if not (
                        start >= END - 24 * H
                        and n == "binary_sensor.compressor"
                    )
                ]
                return await super().read_history(names, start, end)

        rows = [
            r
            for r in _tank_rows()
            if r["entity_id"] != "binary_sensor.compressor"
        ] + [
            _row("binary_sensor.compressor", T0, "off"),
            # On through the second day's end, into the omitted window.
            _row("binary_sensor.compressor", END - 25 * H, "on"),
        ]
        history = asyncio.run(
            ha.read_heater_history(
                cast(ha.HomeAssistantClient, Dropping(rows, TANK_UNITS)),
                TANK_HEATER,
                T0,
                END,
            )
        )
        assert (END - 24 * H, END) in history.rows.outages
        assert "compressor_on: nothing read in 1 windows, left unobserved" in (
            history.notes
        )


class TestTheKeeperEighthReview:
    P = sim.default_params()

    def test_after_a_failed_heater_read_no_heating_is_credited(self) -> None:
        class Failing(WindowedClient):
            fail = False

            async def read_history(
                self, entities: Iterable[str], start: datetime, end: datetime
            ) -> ha.History:
                names = list(entities)
                if self.fail and "sensor.upper" in names:
                    raise ha.HomeAssistantError("down")
                return await super().read_history(names, start, end)

        client = Failing(_tank_rows(), TANK_UNITS)
        keeper = _keeper(client)
        # The compressor is on; a minute later the heater can't be read,
        # though the flow can.
        on = END - 3.75 * H
        asyncio.run(keeper.read(on))
        client.fail = True
        later = on + timedelta(minutes=1)
        asyncio.run(keeper.read(later))
        got = keeper.layers(later, self.P)
        assert got.layers_f is None
        assert any("none past the heater's last read" in n for n in got.notes)
        client.fail = False
        asyncio.run(keeper.read(END))
        assert keeper.layers(END, self.P).layers_f is not None


class TestCirculationTermsDefaulted:
    P = sim.default_params()

    def test_runs_without_terms_take_the_sites_and_say_so(self) -> None:
        from dataclasses import replace

        from nwp500.sim.defaults import SITE_CIRCULATION

        assert self.P.circulation is None
        rows = [
            *[r for r in _tank_rows() if r["entity_id"] != "sensor.pump"],
            _row("sensor.pump", T0, "0", "rpm"),
            _row(
                "sensor.pump", END - 2 * H - timedelta(minutes=1), "2000", "rpm"
            ),
            _row("sensor.pump", END - H, "0", "rpm"),
        ]

        def layers(p: Any) -> ha.LayersAnswer:
            keeper = _keeper(
                WindowedClient(rows, TANK_UNITS),
                circulation_speed="sensor.pump",
            )
            asyncio.run(keeper.read(END))
            return keeper.layers(END, p)

        bare = layers(self.P)
        site = layers(
            replace(
                self.P, circulation=replace(SITE_CIRCULATION, meter_share=0.0)
            )
        )
        assert bare.layers_f is not None and site.layers_f is not None
        assert bare.layers_f == pytest.approx(site.layers_f)
        assert any("one installation's terms" in n for n in bare.notes)
        quiet = _keeper(WindowedClient(_tank_rows(), TANK_UNITS))
        asyncio.run(quiet.read(END))
        none = quiet.layers(END, self.P).layers_f
        # The runs move water through the tank: other layers.
        assert none is not None and bare.layers_f != pytest.approx(none)


class TestAShortPumpHistory:
    P = sim.default_params()

    def test_known_runs_from_the_first_reading(self) -> None:
        rows = [
            _row("sensor.pump", END - 30 * H, "0", "rpm"),
            _row("sensor.pump", END - 2 * H, "2000", "rpm"),
            _row("sensor.pump", END - H, "0", "rpm"),
        ]
        client = WindowedClient(rows, TANK_UNITS)
        got = asyncio.run(client.read_history(["sensor.pump"], T0, END))
        runs, unknown, why = ha.known_runs(got, "sensor.pump", "rpm", T0, END)
        assert why is None
        assert runs == [(END - 2 * H, END - H)]
        assert unknown == [(T0, END - 30 * H)]

    def test_the_replay_takes_the_runs_it_knows(self) -> None:
        from dataclasses import replace

        from nwp500.sim.defaults import SITE_CIRCULATION

        p = replace(
            self.P, circulation=replace(SITE_CIRCULATION, meter_share=0.0)
        )
        pump = [
            _row("sensor.pump", END - 20 * H, "0", "rpm"),
            _row(
                "sensor.pump", END - 2 * H - timedelta(minutes=1), "2000", "rpm"
            ),
            _row("sensor.pump", END - H, "0", "rpm"),
        ]
        rows = [r for r in _tank_rows() if r["entity_id"] != "sensor.pump"]

        def heat(with_pump: bool) -> ha.LayersAnswer:
            keeper = _keeper(
                WindowedClient(
                    [*rows, *(pump if with_pump else [])], TANK_UNITS
                ),
                **({"circulation_speed": "sensor.pump"} if with_pump else {}),
            )
            asyncio.run(keeper.read(END))
            return keeper.layers(END, p)

        short, none = heat(True), heat(False)
        assert short.layers_f is not None and none.layers_f is not None
        assert short.layers_f != pytest.approx(none.layers_f)
        assert any("known only from" in n for n in short.notes)


class TestTheFlowsHistory:
    P = sim.default_params()

    def test_a_flow_recorded_only_lately_replays_after_it(self) -> None:
        # The flow sensor has 3 h of history: the replay starts there.
        rows = [r for r in _tank_rows() if r["entity_id"] != FLOW] + [
            _row(FLOW, END - 3 * H, "0.0", "gal/min"),
            _row(FLOW, END - 2 * H, "2.0", "gal/min"),
            _row(FLOW, END - 2 * H + timedelta(minutes=15), "0.0", "gal/min"),
        ]
        keeper = _keeper(WindowedClient(rows, TANK_UNITS))
        asyncio.run(keeper.read(END))
        got = keeper.layers(END, self.P)
        history = asyncio.run(
            ha.read_heater_history(
                cast(ha.HomeAssistantClient, WindowedClient(rows, TANK_UNITS)),
                TANK_HEATER,
                END - ha.TANK_WINDOW,
                END,
            )
        )
        flow = [
            (END - 3 * H, 0.0),
            (END - 2 * H, 2.0),
            (END - 2 * H + timedelta(minutes=15), 0.0),
        ]
        want = sa.layers_from_changes(
            history.rows, history.observed, self.P, at=END, flow=flow
        )
        assert got.layers_f is not None and want is not None
        assert got.layers_f == pytest.approx(want)

    def test_a_flow_unknown_now_says_so(self) -> None:
        rows = [
            *_tank_rows(),
            _row(FLOW, END - timedelta(minutes=10), "unavailable"),
        ]
        keeper = _keeper(WindowedClient(rows, TANK_UNITS))
        asyncio.run(keeper.read(END))
        got = keeper.layers(END, self.P)
        assert got.layers_f is None
        assert f"layers: {FLOW} is unknown now" in got.notes


class TestAPartialAirRecord:
    def test_the_heaters_air_reads_the_runs_the_record_misses(self) -> None:
        rows, heard = TestRunsWithoutAir._runs(air=True)
        alone = sc.calibrate_changes(rows, heard)
        # An air record that covers only the last day and a half.
        record = ha.RecordInputs(
            air=[
                (T0 + timedelta(days=3, hours=12), 60.0),
                (T0 + timedelta(days=5), 60.0),
            ],
            humidity=None,
            drawing=None,
            circulating=None,
        )
        partial = sc.calibrate_changes(rows, heard, record=record)
        assert alone.n_runs_without_air == 0
        assert partial.n_runs == alone.n_runs
        assert partial.n_runs_without_air == 0


class TestAnUnrecordedFlag:
    def test_a_flag_with_no_history_is_left_out(self) -> None:
        heater = ha.HeaterEntities(
            heard=TANK_HEATER.heard,
            upper=TANK_HEATER.upper,
            lower=TANK_HEATER.lower,
            compressor=TANK_HEATER.compressor,
            lower_element="binary_sensor.lower_element",
        )
        history = asyncio.run(
            ha.read_heater_history(
                cast(
                    ha.HomeAssistantClient,
                    WindowedClient(_tank_rows(), TANK_UNITS),
                ),
                heater,
                END - ha.TANK_WINDOW,
                END,
            )
        )
        assert history.rows.outages == ()
        assert "lower_element_on: no history over the record" in history.notes
