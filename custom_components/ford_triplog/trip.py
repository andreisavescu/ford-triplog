"""
Ford Triplog trip model.

The FordPass decimal trip-distance measurement is retained separately from the
odometer snapshots. Odometer delta remains a compatibility fallback only when
no external trip-distance measurement is supplied.
"""
from __future__ import annotations

from typing import Any
from homeassistant.util import dt as dt_util

from .const import GENERATOR, VERSION, TRIP_SCHEMA_VERSION
from .utils import optional_float

DEFAULT_BATTERY_CAPACITY_KWH = 77.0


class Trip:
    def __init__(self, *, battery_capacity_kwh=None, **data):
        self.schema = data.get("schema", TRIP_SCHEMA_VERSION)
        self.trip_id = data.get("trip_id")
        self.created = data.get("created")
        self.start_time = data.get("start_time")
        self.end_time = data.get("end_time")
        self.start_odometer = data.get("start_odometer")
        self.end_odometer = data.get("end_odometer")
        self.start_soc = data.get("start_soc")
        self.end_soc = data.get("end_soc")
        self.soc_used = data.get("soc_used")
        self.soc_recovered = data.get("soc_recovered")
        self.regenerated_energy_kwh = data.get("regenerated_energy_kwh")
        self.start_latitude = data.get("start_latitude")
        self.start_longitude = data.get("start_longitude")
        self.end_latitude = data.get("end_latitude")
        self.end_longitude = data.get("end_longitude")
        self.next_charge_id = data.get("next_charge_id")
        self.next_charge_start = data.get("next_charge_start")
        self.start_address = data.get("start_address")
        self.end_address = data.get("end_address")
        self.distance_km = optional_float(data.get("distance_km"))
        self.distance_source = data.get("distance_source")
        self.duration_seconds = data.get("duration_seconds")
        self.average_speed_kmh = data.get("average_speed_kmh")
        self.energy_used_kwh = data.get("energy_used_kwh")
        self.consumption_kwh_100km = data.get("consumption_kwh_100km")
        self.fuel_consumption_l_100km = optional_float(
            data.get("fuel_consumption_l_100km")
        )
        self.fuel_used_litres = optional_float(data.get("fuel_used_litres"))
        self.outside_temperature_c = optional_float(
            data.get("outside_temperature_c")
        )
        self.electricity_price_per_kwh = optional_float(
            data.get("electricity_price_per_kwh")
        )
        self.fuel_price_per_litre = optional_float(
            data.get("fuel_price_per_litre")
        )
        self.electric_cost = optional_float(data.get("electric_cost"))
        self.fuel_cost = optional_float(data.get("fuel_cost"))
        self.cost_total = optional_float(data.get("cost_total"))
        self.currency = data.get("currency")
        self.notes = data.get("notes")
        self.tags = data.get("tags", [])
        configured_capacity = (
            battery_capacity_kwh
            if battery_capacity_kwh is not None
            else data.get("battery_capacity_kwh", DEFAULT_BATTERY_CAPACITY_KWH)
        )
        normalized_capacity = optional_float(configured_capacity)
        self.battery_capacity_kwh = (
            normalized_capacity
            if normalized_capacity is not None and normalized_capacity > 0
            else DEFAULT_BATTERY_CAPACITY_KWH
        )

    def start(
        self,
        odometer=None,
        soc=None,
        latitude=None,
        longitude=None,
        address=None,
    ):
        now = dt_util.now()
        self.trip_id = now.strftime("%Y%m%dT%H%M%S")
        self.created = now.isoformat()
        self.start_time = now.isoformat()
        self.start_odometer = optional_float(odometer)
        self.start_soc = optional_float(soc)
        self.start_latitude = latitude
        self.start_longitude = longitude
        self.start_address = address

    def finish(
        self,
        odometer=None,
        soc=None,
        latitude=None,
        longitude=None,
        address=None,
        end_time=None,
        distance_km=None,
        distance_source=None,
        fuel_consumption_l_100km=None,
        outside_temperature_c=None,
    ):
        now = end_time or dt_util.now()
        self.end_time = now.isoformat()
        self.end_odometer = optional_float(odometer)
        self.end_soc = optional_float(soc)
        self.end_latitude = latitude
        self.end_longitude = longitude
        self.end_address = address
        measured_distance = optional_float(distance_km)
        if measured_distance is not None and measured_distance >= 0:
            self.distance_km = measured_distance
            self.distance_source = distance_source or "fordpass"
        elif distance_source == "fordpass":
            self.distance_km = None
            self.distance_source = "fordpass_unavailable"
        elif self.distance_km is None and self.start_odometer is not None and self.end_odometer is not None:
            self.distance_km = max(
                0.0, self.end_odometer - self.start_odometer
            )
            self.distance_source = "odometer_fallback"
        self.fuel_consumption_l_100km = optional_float(
            fuel_consumption_l_100km
        )
        self.outside_temperature_c = optional_float(outside_temperature_c)
        self._calculate_values()

    def _calculate_values(self):
        if self.start_time and self.end_time:
            start = dt_util.parse_datetime(self.start_time)
            end = dt_util.parse_datetime(self.end_time)
            if start is not None and end is not None:
                self.duration_seconds = max(
                    0, int((end - start).total_seconds())
                )
        if self.distance_km is not None and self.duration_seconds:
            hours = self.duration_seconds / 3600
            if hours > 0:
                self.average_speed_kmh = self.distance_km / hours
        if self.start_soc is not None and self.end_soc is not None:
            self.soc_used = self.start_soc - self.end_soc
            recovered_soc = max(self.end_soc - self.start_soc, 0.0)
            self.soc_recovered = recovered_soc
            self.regenerated_energy_kwh = (
                recovered_soc * self.battery_capacity_kwh / 100
            )
            self.energy_used_kwh = (
                self.soc_used * self.battery_capacity_kwh / 100
            )
            if self.distance_km is not None and self.distance_km > 0:
                self.consumption_kwh_100km = (
                    self.energy_used_kwh / self.distance_km * 100
                )
        if (
            self.fuel_consumption_l_100km is not None
            and self.distance_km is not None
            and self.distance_km >= 0
        ):
            self.fuel_used_litres = (
                self.fuel_consumption_l_100km * self.distance_km / 100
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "trip_id": self.trip_id,
            "created": self.created,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "start_odometer": self.start_odometer,
            "end_odometer": self.end_odometer,
            "start_soc": self.start_soc,
            "end_soc": self.end_soc,
            "soc_used": self.soc_used,
            "soc_recovered": self.soc_recovered,
            "regenerated_energy_kwh": self.regenerated_energy_kwh,
            "start_latitude": self.start_latitude,
            "start_longitude": self.start_longitude,
            "end_latitude": self.end_latitude,
            "end_longitude": self.end_longitude,
            "next_charge_id": self.next_charge_id,
            "next_charge_start": self.next_charge_start,
            "start_address": self.start_address,
            "end_address": self.end_address,
            "distance_km": self.distance_km,
            "distance_source": self.distance_source,
            "duration_seconds": self.duration_seconds,
            "average_speed_kmh": self.average_speed_kmh,
            "energy_used_kwh": self.energy_used_kwh,
            "consumption_kwh_100km": self.consumption_kwh_100km,
            "fuel_consumption_l_100km": self.fuel_consumption_l_100km,
            "fuel_used_litres": self.fuel_used_litres,
            "outside_temperature_c": self.outside_temperature_c,
            "electricity_price_per_kwh": self.electricity_price_per_kwh,
            "fuel_price_per_litre": self.fuel_price_per_litre,
            "electric_cost": self.electric_cost,
            "fuel_cost": self.fuel_cost,
            "cost_total": self.cost_total,
            "currency": self.currency,
            "notes": self.notes,
            "tags": self.tags,
            "battery_capacity_kwh": self.battery_capacity_kwh,
            "generator": GENERATOR,
            "version": VERSION,
        }

    @classmethod
    def from_dict(cls, data, *, battery_capacity_kwh=None):
        restored = dict(data)
        stored_capacity = restored.pop("battery_capacity_kwh", None)
        return cls(
            battery_capacity_kwh=(
                battery_capacity_kwh
                if battery_capacity_kwh is not None
                else stored_capacity
            ),
            **restored,
        )
