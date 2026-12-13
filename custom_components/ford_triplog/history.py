"""
Ford Triplog

History and statistics.

Version: 2.3.0
Build: 23047 - Net trip energy / recuperation statistics fix
Changes:
- Use signed SOC-derived trip energy so recuperation reduces net consumption.
- Recalculate legacy trips from SOC and configured battery capacity.
- Exclude zero-distance trips from energy/consumption statistics.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from time import monotonic
from typing import Any

from .charging_duration import charging_duration_seconds

_LOGGER = logging.getLogger(__name__)

# All sensor entities are updated almost simultaneously. Keep the compact
# sensor snapshot briefly so only one entity performs the three SQLite reads.
_SENSOR_CACHE_TTL_SECONDS = 1.0


class FordTriplogHistory:
    """Manage trip history and statistics."""

    def __init__(self, storage, battery_capacity_kwh: float | None = None):
        self.storage = storage
        try:
            capacity = float(battery_capacity_kwh)
        except (TypeError, ValueError):
            capacity = 77.0
        self.battery_capacity_kwh = capacity if capacity > 0 else 77.0
        self._sensor_data_lock = asyncio.Lock()
        self._sensor_data_cache: tuple[
            dict[str, Any],
            dict[str, Any] | None,
            dict[str, Any] | None,
        ] | None = None
        self._sensor_data_cache_time = 0.0

    async def get_last_trip(self):
        return await self.storage.load_last_trip()

    async def get_last_charge(self):
        return await self.storage.load_last_charge()

    async def get_sensor_data(self):
        """Return the shared compact data snapshot used by all sensors.

        Unlike ``get_statistics()``, this does not scan the trip and charging
        archives. It reads only the SQLite statistics, last_trip and
        last_charge records. Concurrent sensor updates share the same snapshot.
        """
        now = monotonic()
        if (
            self._sensor_data_cache is not None
            and now - self._sensor_data_cache_time < _SENSOR_CACHE_TTL_SECONDS
        ):
            return self._sensor_data_cache

        async with self._sensor_data_lock:
            now = monotonic()
            if (
                self._sensor_data_cache is not None
                and now - self._sensor_data_cache_time
                < _SENSOR_CACHE_TTL_SECONDS
            ):
                return self._sensor_data_cache

            statistics, last_trip, last_charge = await asyncio.gather(
                self.storage.load_statistics(),
                self.storage.load_last_trip(),
                self.storage.load_last_charge(),
            )

            snapshot = (
                statistics or {},
                last_trip,
                last_charge,
            )
            self._sensor_data_cache = snapshot
            self._sensor_data_cache_time = monotonic()
            return snapshot

    def invalidate_sensor_data(self) -> None:
        """Invalidate the compact sensor snapshot."""
        self._sensor_data_cache = None
        self._sensor_data_cache_time = 0.0

    async def get_all_trips(self):
        """Load all archived trips from the selected storage backend."""
        return await self.storage.load_archived_trips()

    async def get_all_charges(self):
        """Load all archived charges from the selected storage backend."""
        return await self.storage.load_archived_charges()


    def _trip_net_energy_kwh(
        self,
        trip: dict[str, Any],
        distance_km: float,
    ) -> float:
        """Return signed net battery energy for one trip.

        Positive values mean net battery discharge. Negative values mean the
        trip ended with more SOC than it started with (net recuperation).
        Legacy 2.2/early-2.3 rows may contain ``energy_used_kwh = 0`` for
        recuperation trips, so SOC remains the authoritative fallback.
        Zero-distance records are excluded from energy statistics.
        """

        if distance_km <= 0:
            return 0.0

        try:
            stored_energy = float(trip.get("energy_used_kwh") or 0.0)
        except (TypeError, ValueError):
            stored_energy = 0.0

        # Preserve already calculated historical consumption. Older releases
        # may have used a different configured battery capacity, so blindly
        # recalculating every trip with today's setting would rewrite history.
        # Signed values from Build 23047 are preserved here as well.
        if abs(stored_energy) > 1e-9:
            return stored_energy

        start_soc = trip.get("start_soc")
        end_soc = trip.get("end_soc")

        try:
            start_soc_value = float(start_soc)
            end_soc_value = float(end_soc)
        except (TypeError, ValueError):
            return stored_energy

        # The legacy clipping bug affected only net-recuperation trips:
        # ``energy_used_kwh`` was overwritten with 0 although end SOC was
        # higher. Reconstruct exactly those rows.
        if end_soc_value <= start_soc_value:
            return stored_energy

        capacity_value = trip.get("battery_capacity_kwh")
        try:
            capacity = float(capacity_value)
        except (TypeError, ValueError):
            capacity = self.battery_capacity_kwh

        if capacity <= 0:
            capacity = self.battery_capacity_kwh

        return (start_soc_value - end_soc_value) * capacity / 100.0


    def _trip_recovery_values(
        self,
        trip: dict[str, Any],
        distance_km: float,
    ) -> tuple[float, float]:
        """Return SOC gain and SOC-derived net recuperation energy.

        These values represent only net battery SOC gain across the complete
        trip. They are not a measurement of all regenerative energy produced
        while driving.
        """

        if distance_km <= 0:
            return 0.0, 0.0

        try:
            stored_soc = float(trip.get("soc_recovered") or 0.0)
        except (TypeError, ValueError):
            stored_soc = 0.0

        try:
            stored_energy = float(
                trip.get("regenerated_energy_kwh") or 0.0
            )
        except (TypeError, ValueError):
            stored_energy = 0.0

        if stored_soc > 0 and stored_energy > 0:
            return stored_soc, stored_energy

        try:
            start_soc = float(trip.get("start_soc"))
            end_soc = float(trip.get("end_soc"))
        except (TypeError, ValueError):
            return max(stored_soc, 0.0), max(stored_energy, 0.0)

        soc_recovered = max(end_soc - start_soc, 0.0)
        if soc_recovered <= 0:
            return 0.0, 0.0

        try:
            capacity = float(
                trip.get("battery_capacity_kwh")
                or self.battery_capacity_kwh
            )
        except (TypeError, ValueError):
            capacity = self.battery_capacity_kwh

        if capacity <= 0:
            capacity = self.battery_capacity_kwh

        return (
            round(soc_recovered, 1),
            round(soc_recovered * capacity / 100.0, 2),
        )

    async def get_statistics(self):
        """Recalculate statistics from all archived records."""
        trips = await self.get_all_trips()
        charges = await self.get_all_charges()

        total_distance = 0.0
        total_duration = 0
        total_energy = 0.0
        total_trip_soc_used = 0.0
        charge_count = 0
        total_charge_duration = 0.0
        total_soc_added = 0.0
        total_start_soc = 0.0
        total_end_soc = 0.0
        trip_count = 0
        energy_trip_count = 0
        top_trip: dict[str, Any] | None = None
        top_trip_distance = -1.0
        total_soc_recovered = 0.0
        total_regenerated_energy = 0.0
        regen_trip_count = 0
        top_regen_trip: dict[str, Any] | None = None
        top_regen_energy = -1.0

        for charge in charges:
            if not charge.get("include_in_statistics", True):
                continue

            charge_count += 1

            start_soc = charge.get("start_soc")
            end_soc = charge.get("end_soc")

            if start_soc is not None:
                total_start_soc += start_soc

            if end_soc is not None:
                total_end_soc += end_soc

            if start_soc is not None and end_soc is not None:
                total_soc_added += end_soc - start_soc

            duration = charging_duration_seconds(charge)
            if duration is not None:
                total_charge_duration += duration

        for trip in trips:
            if not trip.get("include_in_statistics", True):
                continue

            trip_count += 1

            distance = float(trip.get("distance_km") or 0)
            duration_seconds = int(trip.get("duration_seconds") or 0)
            energy_used = self._trip_net_energy_kwh(trip, distance)

            total_distance += distance
            total_duration += duration_seconds
            if distance > 0:
                total_energy += energy_used
                energy_trip_count += 1

            if distance > top_trip_distance:
                top_trip_distance = distance

                consumption = (
                    round((energy_used / distance) * 100, 1)
                    if distance > 0
                    else None
                )

                top_trip = {
                    "trip_id": trip.get("trip_id"),
                    "distance_km": round(distance, 1),
                    "duration_seconds": duration_seconds,
                    "start_time": trip.get("start_time"),
                    "end_time": trip.get("end_time"),
                    "start_address": trip.get("start_address"),
                    "end_address": trip.get("end_address"),
                    "energy_used_kwh": round(energy_used, 2),
                    "consumption_kwh_100km": consumption,
                }

            start_soc = trip.get("start_soc")
            end_soc = trip.get("end_soc")

            if (
                distance > 0
                and start_soc is not None
                and end_soc is not None
            ):
                total_trip_soc_used += start_soc - end_soc

            soc_recovered, regenerated_energy = (
                self._trip_recovery_values(trip, distance)
            )
            if soc_recovered > 0 and regenerated_energy > 0:
                total_soc_recovered += soc_recovered
                total_regenerated_energy += regenerated_energy
                regen_trip_count += 1

                if regenerated_energy > top_regen_energy:
                    top_regen_energy = regenerated_energy
                    top_regen_trip = {
                        "trip_id": trip.get("trip_id"),
                        "start_time": trip.get("start_time"),
                        "end_time": trip.get("end_time"),
                        "start_address": trip.get("start_address"),
                        "end_address": trip.get("end_address"),
                        "distance_km": round(distance, 1),
                        "start_soc": start_soc,
                        "end_soc": end_soc,
                        "soc_recovered": round(soc_recovered, 1),
                        "regenerated_energy_kwh": round(
                            regenerated_energy, 2
                        ),
                    }

        average_charge_duration = (
            total_charge_duration / charge_count
            if charge_count
            else 0
        )
        average_soc_added = (
            total_soc_added / charge_count
            if charge_count
            else 0
        )
        average_start_soc = (
            total_start_soc / charge_count
            if charge_count
            else 0
        )
        average_end_soc = (
            total_end_soc / charge_count
            if charge_count
            else 0
        )
        average_trip_distance = (
            total_distance / trip_count
            if trip_count
            else 0
        )
        average_trip_duration = (
            total_duration / trip_count
            if trip_count
            else 0
        )
        average_trip_energy = (
            total_energy / energy_trip_count
            if energy_trip_count
            else 0
        )
        average_trip_soc_used = (
            total_trip_soc_used / energy_trip_count
            if energy_trip_count
            else 0
        )
        average_trip_consumption = (
            (total_energy / total_distance) * 100
            if total_distance > 0
            else 0
        )
        average_regenerated_energy = (
            total_regenerated_energy / regen_trip_count
            if regen_trip_count
            else 0
        )

        return {
            "trip_count": trip_count,
            "total_distance_km": round(total_distance, 1),
            "total_duration_seconds": total_duration,
            "total_energy_used_kwh": round(total_energy, 2),
            "average_trip_distance_km": round(average_trip_distance, 1),
            "average_trip_duration_seconds": round(average_trip_duration, 1),
            "average_trip_energy_used_kwh": round(average_trip_energy, 2),
            "average_trip_consumption": round(average_trip_consumption, 1),
            "average_trip_soc_used": round(average_trip_soc_used, 1),
            "total_soc_recovered": round(total_soc_recovered, 1),
            "total_regenerated_energy_kwh": round(
                total_regenerated_energy, 2
            ),
            "regen_trip_count": regen_trip_count,
            "average_regenerated_energy_kwh": round(
                average_regenerated_energy, 2
            ),
            "top_regen_trip": top_regen_trip,
            "charge_count": charge_count,
            "total_charge_duration": round(total_charge_duration, 1),
            "average_charge_duration": round(average_charge_duration, 1),
            "average_soc_added": round(average_soc_added, 1),
            "average_start_soc": round(average_start_soc, 1),
            "average_end_soc": round(average_end_soc, 1),
            "top_trip": top_trip,
        }

    async def rebuild_trip_values(
        self,
        *,
        battery_capacity_kwh: float,
        electricity_price_per_kwh: float | None = None,
        fuel_price_per_litre: float | None = None,
        currency: str = "RON",
    ) -> tuple[int, int]:
        """Explicitly rebuild archived trip energy, consumption and costs."""
        capacity = float(battery_capacity_kwh)
        if capacity <= 0:
            raise ValueError("Battery capacity must be greater than zero")
        try:
            electricity_price = (
                float(electricity_price_per_kwh)
                if electricity_price_per_kwh is not None
                else None
            )
        except (TypeError, ValueError):
            electricity_price = None
        try:
            fuel_price = (
                float(fuel_price_per_litre)
                if fuel_price_per_litre is not None
                else None
            )
        except (TypeError, ValueError):
            fuel_price = None

        trips = await self.get_all_trips()
        updated = 0
        latest_trip = None
        latest_key = ""

        for original in trips:
            if not isinstance(original, dict):
                continue
            trip = dict(original)
            try:
                start_soc = float(trip.get("start_soc"))
                end_soc = float(trip.get("end_soc"))
            except (TypeError, ValueError):
                capacity_recalculated = False
                try:
                    energy = float(trip.get("energy_used_kwh"))
                except (TypeError, ValueError):
                    energy = None
                soc_used = trip.get("soc_used")
                soc_recovered = trip.get("soc_recovered")
                regenerated = trip.get("regenerated_energy_kwh")
            else:
                capacity_recalculated = True
                energy = (start_soc - end_soc) * capacity / 100.0
                soc_used = start_soc - end_soc
                soc_recovered = max(end_soc - start_soc, 0.0)
                regenerated = soc_recovered * capacity / 100.0

            try:
                distance = float(trip.get("distance_km"))
            except (TypeError, ValueError):
                distance = None

            trip["battery_capacity_kwh"] = (
                capacity
                if capacity_recalculated
                else trip.get("battery_capacity_kwh", capacity)
            )
            trip["energy_used_kwh"] = energy
            trip["soc_used"] = soc_used
            trip["soc_recovered"] = soc_recovered
            trip["regenerated_energy_kwh"] = regenerated
            if energy is not None and distance is not None and distance > 0:
                trip["consumption_kwh_100km"] = energy / distance * 100.0

            try:
                fuel_rate = float(trip.get("fuel_consumption_l_100km"))
            except (TypeError, ValueError):
                fuel_rate = None
            fuel_used = (
                fuel_rate * distance / 100.0
                if fuel_rate is not None and distance is not None and distance >= 0
                else trip.get("fuel_used_litres")
            )
            trip["fuel_used_litres"] = fuel_used
            trip["electricity_price_per_kwh"] = (
                electricity_price
                if electricity_price is not None
                else trip.get("electricity_price_per_kwh")
            )
            trip["fuel_price_per_litre"] = (
                fuel_price
                if fuel_price is not None
                else trip.get("fuel_price_per_litre")
            )
            electric_cost = (
                energy * electricity_price
                if energy is not None and electricity_price is not None
                else trip.get("electric_cost")
            )
            fuel_cost = (
                fuel_used * fuel_price
                if fuel_used is not None and fuel_price is not None
                else trip.get("fuel_cost")
            )
            trip["electric_cost"] = electric_cost
            trip["fuel_cost"] = fuel_cost
            cost_parts = [
                value for value in (trip["electric_cost"], trip["fuel_cost"])
                if value is not None
            ]
            trip["cost_total"] = sum(cost_parts) if cost_parts else None
            if (
                electricity_price is not None
                or fuel_price is not None
                or not trip.get("currency")
            ):
                trip["currency"] = currency

            if await self.storage.save_trip(trip):
                updated += 1
                sort_key = str(trip.get("end_time") or trip.get("start_time") or "")
                if sort_key >= latest_key:
                    latest_key = sort_key
                    latest_trip = trip

        if latest_trip is not None:
            await self.storage.save_last_trip(latest_trip)

        # Charging records keep wall energy separate from trip battery energy.
        # Only apply the configured fallback price to records without a manual,
        # receipt, dynamic-meter or tariff-derived cost.
        updated_charges = 0
        latest_charge = None
        latest_charge_key = ""
        if electricity_price is not None:
            charges = await self.get_all_charges()
            for original in charges:
                if not isinstance(original, dict):
                    continue
                charge = dict(original)
                cost_source = str(charge.get("cost_source") or "none").lower()
                if cost_source not in {"none", "configured_price"}:
                    continue
                try:
                    billed_energy = float(charge.get("energy_billed_kwh"))
                except (TypeError, ValueError):
                    continue
                if billed_energy <= 0:
                    continue

                energy_cost = billed_energy * electricity_price
                charge["energy_cost"] = energy_cost
                charge["energy_price_per_kwh"] = electricity_price
                charge["currency"] = currency
                charge["cost_source"] = "configured_price"
                fee_total = sum(
                    float(charge.get(field) or 0.0)
                    for field in (
                        "session_fee", "time_fee", "blocking_fee",
                        "parking_fee", "other_cost",
                    )
                )
                total_cost = energy_cost + fee_total
                charge["cost_total"] = total_cost
                charge["effective_price_per_kwh"] = total_cost / billed_energy
                charge["price_per_kwh"] = charge["effective_price_per_kwh"]
                if await self.storage.save_charge(charge):
                    updated_charges += 1
                    sort_key = str(charge.get("end_time") or charge.get("start_time") or "")
                    if sort_key >= latest_charge_key:
                        latest_charge_key = sort_key
                        latest_charge = charge

        if latest_charge is not None:
            await self.storage.save_last_charge(latest_charge)

        self.battery_capacity_kwh = capacity
        await self.refresh_statistics()
        _LOGGER.info(
            "Historical rebuild completed: trips=%d charges=%d",
            updated,
            updated_charges,
        )
        return updated, updated_charges

    async def refresh_statistics(self):
        """Recalculate and persist statistics, then clear sensor cache."""
        statistics = await self.get_statistics()
        await self.storage.save_statistics(statistics)
        self.invalidate_sensor_data()

        _LOGGER.debug("Statistics refreshed: %s", statistics)
        return statistics
