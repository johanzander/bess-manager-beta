"""Did the battery do what the inverter was commanded to do? (#854)

BESS never sees the inverter's clock, and cannot read it: Growatt's cloud
exposes no value that follows it. What it can see is that a planned export or
grid charge did not happen, or that one happened unplanned. A wrong clock shows
up as exactly that, and so does an inverter that is offline, or controlled by
something else.
"""

from .models import EnergyData
from .period_target import PeriodTarget
from .settings import BatterySettings
from .time_utils import PERIOD_HOURS

# A flow smaller than this share of the battery's full power for a period is not
# evidence. Solar and load swinging within a quarter look like small battery
# exports or grid charges in the period totals.
_SIGNIFICANT_SHARE = 0.25
_SIGNIFICANT_MIN_KWH = 0.25
# A commanded flow "did not happen" below this share of what was commanded.
_HAPPENED_SHARE = 0.2


def _significant_kwh(max_power_kw: float) -> float:
    return max(_SIGNIFICANT_MIN_KWH, _SIGNIFICANT_SHARE * max_power_kw * PERIOD_HOURS)


def schedule_deviation(
    target: PeriodTarget,
    energy: EnergyData,
    battery: BatterySettings,
    discharge_rate_is_load_following: bool,
    charging_throttled: bool,
) -> str | None:
    """What the battery did against its command in one period, or None.

    None also covers periods that prove nothing: a small command, a battery
    without the energy or room for it, an active discharge inhibit, or charging
    that fuse protection held back (``charging_throttled``).
    """
    commanded_kwh = target.battery_action_kw * PERIOD_HOURS
    significant_discharge = _significant_kwh(battery.max_discharge_power_kw)
    significant_charge = _significant_kwh(battery.max_charge_power_kw)

    if target.intent == "BATTERY_EXPORT":
        # The house is served first, so only the rest was due to the grid.
        due_kwh = -commanded_kwh - energy.battery_to_home
        if (
            not target.inhibit_active
            and due_kwh >= significant_discharge
            and energy.battery_soe_start - battery.min_soe_kwh >= -commanded_kwh
            and energy.battery_to_grid < _HAPPENED_SHARE * due_kwh
        ):
            return "a planned export did not happen"
    elif energy.battery_to_grid >= significant_discharge and (
        # A fixed discharge rate exports whatever the house does not take.
        target.intent != "LOAD_SUPPORT"
        or discharge_rate_is_load_following
    ):
        return "the battery exported to the grid without a planned export"

    if target.intent == "GRID_CHARGING":
        if (
            not charging_throttled
            and commanded_kwh >= significant_charge
            and battery.max_soe_kwh - energy.battery_soe_start >= commanded_kwh
            and energy.battery_charged < _HAPPENED_SHARE * commanded_kwh
        ):
            return "a planned grid charge did not happen"
    elif energy.grid_to_battery >= significant_charge:
        return "the battery charged from the grid without a planned grid charge"

    return None
