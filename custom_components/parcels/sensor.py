"""sensor.parcels_in_flight (count + summary) and sensor.parcels_slot_1..N (one row each, "none" when empty)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import RETURN_SLOTS, SLOTS
from .entity import ParcelsEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    m = entry.runtime_data
    add([InFlight(m)] + [Slot(m, n) for n in range(1, SLOTS + 1)]
        + [Returns(m)] + [ReturnSlot(m, n) for n in range(1, RETURN_SLOTS + 1)])


class InFlight(ParcelsEntity, SensorEntity):
    _attr_name = "In flight"
    _attr_icon = "mdi:truck-delivery-outline"
    _attr_native_unit_of_measurement = "parcels"

    def __init__(self, manager) -> None:
        super().__init__(manager, "in_flight")

    @property
    def native_value(self) -> int:
        return len(self.manager.rows())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.manager.summary()


class Slot(ParcelsEntity, SensorEntity):
    _attr_icon = "mdi:package-variant"
    _unrecorded_attributes = frozenset({"url", "order_url", "carrier_url", "shop_url", "t17_url", "emails"})

    def __init__(self, manager, n: int) -> None:
        super().__init__(manager, f"slot_{n}")
        self.n = n
        self._attr_name = f"Slot {n}"

    def _row(self) -> dict | None:
        rows = self.manager.rows()
        return rows[self.n - 1] if len(rows) >= self.n else None

    @property
    def native_value(self) -> str:
        row = self._row()
        return row["title"][:250] if row else "none"

    @property
    def icon(self) -> str:
        row = self._row()
        if not row:
            return "mdi:package-variant"
        if row["flagged"]:
            return "mdi:flag"
        if row["delivered"]:
            return "mdi:package-variant-closed-check"
        return "mdi:satellite-variant" if row["live"] else "mdi:email-outline"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._row() or {}


class Returns(ParcelsEntity, SensorEntity):
    """sensor.parcels_returns: the returns in the list (open, dropped off, refunded in the last 2 days)."""
    _attr_name = "Returns"
    _attr_icon = "mdi:package-up"
    _attr_native_unit_of_measurement = "returns"
    _unrecorded_attributes = frozenset({"returns"})

    def __init__(self, manager) -> None:
        super().__init__(manager, "returns")

    @property
    def native_value(self) -> int:
        return len(self.manager.return_rows())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        rows = self.manager.return_rows()
        return {"returns": [{k: r[k] for k in ("id", "item", "deadline", "days_left", "urgent", "status_text", "step")}
                            for r in rows],
                "urgent_count": sum(1 for r in rows if r["urgent"]),
                "to_drop_off": sum(1 for r in rows if r["status"] == "open"),
                "awaiting_refund": sum(1 for r in rows if r["status"] == "returned")}


class ReturnSlot(ParcelsEntity, SensorEntity):
    """sensor.parcels_return_slot_N: the N-th return of the list (open first), "none" when empty."""
    _attr_icon = "mdi:package-up"
    _unrecorded_attributes = frozenset({"product_image_url", "return_code_url"})

    def __init__(self, manager, n: int) -> None:
        super().__init__(manager, f"return_slot_{n}")
        self.n = n
        self._attr_name = f"Return slot {n}"

    def _row(self) -> dict | None:
        rows = self.manager.return_rows()
        return rows[self.n - 1] if len(rows) >= self.n else None

    @property
    def native_value(self) -> str:
        row = self._row()
        return (row["item"] or "Return")[:250] if row else "none"

    @property
    def icon(self) -> str:
        row = self._row()
        return {2: "mdi:package-variant-closed-check", 3: "mdi:cash-check"}.get(row["step"] if row else 1, "mdi:package-up")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._row() or {}
