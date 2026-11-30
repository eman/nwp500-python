"""CLI rows for a heater that leaves out the ``recirc*`` keys."""

from typing import Any

import pytest

# The CLI package pulls in the optional `cli` extra (click/rich). Skip
# rather than hard-fail when running against a bare install.
pytest.importorskip("rich", reason="requires the 'cli' extra")
pytest.importorskip("click", reason="requires the 'cli' extra")

from nwp500.cli.presentation import (
    build_device_info_rows,
    build_device_status_rows,
)
from nwp500.models import DeviceFeature, DeviceStatus

FEATURE: dict[str, int | str] = {
    "temperatureType": 2,
    "countryCode": 3,
    "modelTypeCode": 513,
    "controlTypeCode": 100,
    "volumeCode": 1,
    "controllerSwVersion": 1,
    "panelSwVersion": 1,
    "wifiSwVersion": 1,
    "controllerSwCode": 1,
    "panelSwCode": 1,
    "wifiSwCode": 1,
    "controllerSerialNumber": "ABC123",
    "dhwTemperatureSettingUse": 2,
    "tempFormulaType": 1,
    "dhwTemperatureMin": 81,
    "dhwTemperatureMax": 131,
    "freezeProtectionTempMin": 12,
    "freezeProtectionTempMax": 20,
}

RECIRC_INFO_LABELS = {
    "Recirculation Version",
    "Recirculation Model",
    "Recirculation Temp Range",
}


def _info_labels(feature: DeviceFeature) -> set[str]:
    return {label for _, label, _ in build_device_info_rows(feature)}


def test_status_rows_leave_out_recirculation(
    device_status_dict: dict[str, Any],
) -> None:
    status = DeviceStatus.model_validate(
        {
            k: v
            for k, v in device_status_dict.items()
            if not k.startswith("recirc")
        }
    )

    rows = build_device_status_rows(status)

    assert not [row for row in rows if row[0] == "RECIRCULATION"]


def test_info_rows_leave_out_recirculation() -> None:
    feature = DeviceFeature.model_validate(FEATURE)

    assert not RECIRC_INFO_LABELS & _info_labels(feature)


@pytest.mark.parametrize(
    "limit", [{"recircTemperatureMin": 81}, {"recircTemperatureMax": 120}]
)
def test_range_needs_both_limits(limit: dict[str, int]) -> None:
    feature = DeviceFeature.model_validate(FEATURE | limit)

    assert "Recirculation Temp Range" not in _info_labels(feature)


def test_range_shown_with_both_limits() -> None:
    feature = DeviceFeature.model_validate(
        FEATURE | {"recircTemperatureMin": 81, "recircTemperatureMax": 120}
    )

    assert "Recirculation Temp Range" in _info_labels(feature)
