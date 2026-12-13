"""Regression tests for decimal FordPass trip metrics."""

from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "ford_triplog"
PACKAGE = "ford_triplog_trip_metrics_test"
CLOCK = [datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc)]


def _load_trip_model():
    homeassistant = types.ModuleType("homeassistant")
    util = types.ModuleType("homeassistant.util")
    dt_module = types.ModuleType("homeassistant.util.dt")
    dt_module.now = lambda: CLOCK[0]
    dt_module.parse_datetime = lambda value: datetime.fromisoformat(value)
    util.dt = dt_module
    homeassistant.util = util

    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(COMPONENT)]
    optional_utils = types.ModuleType(f"{PACKAGE}.utils")

    def optional_float(value):
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    optional_utils.optional_float = optional_float
    const_spec = importlib.util.spec_from_file_location(
        f"{PACKAGE}.const",
        COMPONENT / "const.py",
    )
    const_module = importlib.util.module_from_spec(const_spec)
    trip_spec = importlib.util.spec_from_file_location(
        f"{PACKAGE}.trip",
        COMPONENT / "trip.py",
    )
    trip_module = importlib.util.module_from_spec(trip_spec)

    with mock.patch.dict(
        sys.modules,
        {
            "homeassistant": homeassistant,
            "homeassistant.util": util,
            "homeassistant.util.dt": dt_module,
            PACKAGE: package,
            f"{PACKAGE}.utils": optional_utils,
            f"{PACKAGE}.const": const_module,
        },
    ):
        const_spec.loader.exec_module(const_module)
        sys.modules[f"{PACKAGE}.const"] = const_module
        sys.modules[f"{PACKAGE}.trip"] = trip_module
        trip_spec.loader.exec_module(trip_module)

    return trip_module.Trip


Trip = _load_trip_model()


class FordPassTripMetricTests(unittest.TestCase):
    def setUp(self):
        CLOCK[0] = datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc)

    def test_decimal_distance_drives_efficiency_fuel_and_average_speed(self):
        trip = Trip(battery_capacity_kwh=8.0)
        trip.start(odometer=1000, soc=80)
        end = datetime(2026, 12, 13, 10, 30, tzinfo=timezone.utc)

        trip.finish(
            odometer=1010,
            soc=65,
            end_time=end,
            distance_km=7.6,
            distance_source="fordpass",
            fuel_consumption_l_100km=6.2,
            outside_temperature_c=7.5,
        )
        data = trip.to_dict()

        self.assertEqual(data["distance_km"], 7.6)
        self.assertEqual(data["distance_source"], "fordpass")
        self.assertEqual(data["duration_seconds"], 1800)
        self.assertAlmostEqual(data["average_speed_kmh"], 15.2)
        self.assertAlmostEqual(data["energy_used_kwh"], 1.2)
        self.assertAlmostEqual(data["consumption_kwh_100km"], 1.2 / 7.6 * 100)
        self.assertAlmostEqual(data["fuel_used_litres"], 6.2 * 7.6 / 100)
        self.assertEqual(data["outside_temperature_c"], 7.5)

    def test_configured_fordpass_distance_does_not_fall_back_to_odometer(self):
        trip = Trip(battery_capacity_kwh=8.0)
        trip.start(odometer=1000, soc=80)
        trip.finish(
            odometer=1010,
            soc=70,
            end_time=datetime(2026, 12, 13, 10, 10, tzinfo=timezone.utc),
            distance_km=None,
            distance_source="fordpass",
        )

        self.assertIsNone(trip.distance_km)
        self.assertEqual(trip.distance_source, "fordpass_unavailable")

    def test_odometer_delta_remains_legacy_fallback_without_fordpass_entity(self):
        trip = Trip(battery_capacity_kwh=8.0)
        trip.start(odometer=1000, soc=80)
        trip.finish(
            odometer=1010,
            soc=70,
            end_time=datetime(2026, 12, 13, 10, 10, tzinfo=timezone.utc),
        )

        self.assertEqual(trip.distance_km, 10.0)
        self.assertEqual(trip.distance_source, "odometer_fallback")


if __name__ == "__main__":
    unittest.main()
