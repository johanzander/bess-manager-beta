"""The warning that the battery is not doing what it was commanded (#854).

The scenario is a real one: on 2026-10-29 the inverter's clock was an hour
behind, so the export programmed for 17:15-18:44 ran from 18:15 and went on into
quarters planned for powering the home.
"""

from unittest.mock import patch

import pytest

from core.bess import time_utils
from core.bess.battery_system_manager import BatterySystemManager
from core.bess.models import EnergyData, PeriodData
from core.bess.price_manager import MockSource
from core.bess.tests.conftest import MockHomeAssistantController
from core.bess.tests.helpers import at_period, store_plan_period

QUARTER_17_15 = 69


def _make_bsm(platform: str = "growatt_server_min") -> BatterySystemManager:
    return BatterySystemManager(
        controller=MockHomeAssistantController(),
        price_source=MockSource([1.0] * 96),
        addon_options={"inverter": {"platform": platform}},
    )


def _flows(
    *,
    load: float = 0.0,
    charged: float = 0.0,
    discharged: float = 0.0,
    imported: float = 0.0,
    exported: float = 0.0,
    soe: float = 20.0,
) -> EnergyData:
    return EnergyData(
        solar_production=0.0,
        home_consumption=load,
        battery_charged=charged,
        battery_discharged=discharged,
        grid_imported=imported,
        grid_exported=exported,
        battery_soe_start=soe,
        battery_soe_end=soe + charged - discharged,
    )


HOUSE_ONLY = _flows(load=0.4, discharged=0.4)
FULL_EXPORT = _flows(load=0.6, discharged=3.75, exported=3.15)
NO_CHARGE = _flows(load=0.4, imported=0.4)
GRID_CHARGE = _flows(load=0.4, charged=2.0, imported=2.4)

Quarter = tuple[str, float, EnergyData]


def _run(
    bsm: BatterySystemManager, quarters: list[Quarter], first: int = QUARTER_17_15
) -> None:
    """Command each quarter, then record what the meters said about it."""
    for period, (intent, action_kwh, measured) in enumerate(quarters, start=first):
        with at_period(period):
            store_plan_period(bsm, period, intent, action_kwh)
            bsm._apply_period_schedule(period)
        with at_period(period + 1, minute=0):
            bsm.historical_store.record_period(
                period,
                PeriodData(
                    period=period,
                    energy=measured,
                    timestamp=time_utils.now(),
                    data_source="actual",
                ),
            )
            bsm._check_schedule_followed(period)


def _warnings(bsm: BatterySystemManager) -> list[str]:
    return [
        f.error_message
        for f in bsm._runtime_failure_tracker.get_active_failures()
        if f.category == "SCHEDULE_MISMATCH"
    ]


def test_clock_an_hour_behind_is_reported_after_two_missed_export_quarters() -> None:
    bsm = _make_bsm()

    _run(bsm, [("BATTERY_EXPORT", -3.75, HOUSE_ONLY)])
    assert _warnings(bsm) == []

    _run(bsm, [("BATTERY_EXPORT", -3.75, HOUSE_ONLY)], first=QUARTER_17_15 + 1)
    [warning] = _warnings(bsm)
    assert "17:15 and 17:45" in warning
    assert "planned export did not happen" in warning
    assert "clock" in warning


@pytest.mark.parametrize(
    ("intent", "action_kwh", "measured", "expected"),
    [
        ("LOAD_SUPPORT", -0.6, FULL_EXPORT, "without a planned export"),
        ("IDLE", 0.0, FULL_EXPORT, "without a planned export"),
        ("GRID_CHARGING", 2.0, NO_CHARGE, "grid charge did not happen"),
        ("IDLE", 0.0, GRID_CHARGE, "without a planned grid charge"),
    ],
)
def test_other_ways_of_not_following_the_schedule(
    intent: str, action_kwh: float, measured: EnergyData, expected: str
) -> None:
    bsm = _make_bsm()
    _run(bsm, [(intent, action_kwh, measured)] * 2)
    [warning] = _warnings(bsm)
    assert expected in warning


@pytest.mark.parametrize(
    ("intent", "action_kwh", "measured"),
    [
        ("BATTERY_EXPORT", -3.75, FULL_EXPORT),
        ("GRID_CHARGING", 2.0, GRID_CHARGE),
        ("LOAD_SUPPORT", -0.4, HOUSE_ONLY),
        # The house took nearly all of a small export.
        ("BATTERY_EXPORT", -1.0, _flows(load=0.9, discharged=1.0, exported=0.1)),
        # Nothing left to export, no room to charge.
        ("BATTERY_EXPORT", -3.75, _flows(load=0.4, discharged=0.4, soe=3.5)),
        ("GRID_CHARGING", 2.0, _flows(load=0.4, imported=0.4, soe=29.5)),
        # Swings within a quarter, small next to the battery's power.
        ("SOLAR_STORAGE", 0.0, _flows(load=0.2, discharged=0.6, exported=0.4)),
    ],
)
def test_no_warning_when_the_quarters_prove_nothing(
    intent: str, action_kwh: float, measured: EnergyData
) -> None:
    bsm = _make_bsm()
    _run(bsm, [(intent, action_kwh, measured)] * 3)
    assert _warnings(bsm) == []


def test_two_misses_that_are_not_in_a_row_do_not_warn() -> None:
    bsm = _make_bsm()
    miss: Quarter = ("BATTERY_EXPORT", -3.75, HOUSE_ONLY)
    _run(bsm, [miss, ("BATTERY_EXPORT", -3.75, FULL_EXPORT), miss])
    assert _warnings(bsm) == []


def test_discharge_inhibit_explains_a_missing_export() -> None:
    bsm = _make_bsm()
    with patch.object(
        bsm.controller, "get_discharge_inhibit_active", return_value=True
    ):
        _run(bsm, [("BATTERY_EXPORT", -3.75, HOUSE_ONLY)] * 3)
    assert _warnings(bsm) == []


def test_fixed_rate_platform_may_export_while_powering_the_home() -> None:
    """SolaX discharges at a fixed rate, so a load below forecast exports."""
    bsm = _make_bsm("solax_modbus_native")
    _run(bsm, [("LOAD_SUPPORT", -3.75, FULL_EXPORT)] * 3)
    assert _warnings(bsm) == []


@pytest.mark.parametrize(("rate_in_force", "warns"), [(5, False), (100, True)])
def test_fuse_protection_explains_a_missing_charge(
    rate_in_force: int, warns: bool
) -> None:
    bsm = _make_bsm()
    bsm.home_settings.power_monitoring_enabled = True
    bsm._sync_power_monitor()
    assert bsm._power_monitor is not None
    with patch.object(
        bsm.controller, "get_charging_power_rate", return_value=rate_in_force
    ):
        _run(bsm, [("GRID_CHARGING", 2.0, NO_CHARGE)] * 2)
    assert bool(_warnings(bsm)) is warns


def test_demo_mode_commands_nothing_so_nothing_is_missed() -> None:
    bsm = _make_bsm()
    bsm.controller.set_test_mode(True)
    _run(bsm, [("BATTERY_EXPORT", -3.75, HOUSE_ONLY)] * 3)
    assert _warnings(bsm) == []


@pytest.mark.slow
def test_quarterly_cycle_runs_the_check() -> None:
    """Through the scheduled entry point, with a force mode as a command that
    does not depend on what the optimizer picks."""
    bsm = _make_bsm()
    bsm.set_force_mode("BATTERY_EXPORT")
    with patch.object(
        bsm.sensor_collector, "collect_energy_data", return_value=HOUSE_ONLY
    ):
        for period in range(QUARTER_17_15, QUARTER_17_15 + 3):
            with at_period(period, minute=0):
                bsm.refresh_prices()
                assert bsm.update_battery_schedule()
    [warning] = _warnings(bsm)
    assert "planned export did not happen" in warning


def test_first_quarter_of_the_day_after_an_earlier_miss() -> None:
    """There is no quarter before it today, and the check must cope with that:
    raising here would abort the schedule update."""
    bsm = _make_bsm()
    miss: Quarter = ("BATTERY_EXPORT", -3.75, HOUSE_ONLY)
    _run(bsm, [miss])
    _run(bsm, [miss], first=0)
    assert _warnings(bsm) == []
