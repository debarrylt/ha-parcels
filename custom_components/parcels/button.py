"""button.parcels_slot_N_received / _follow_up / _cancel: act on whichever parcel is in row N (dashboards)."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import RETURN_SLOTS, SLOTS
from .entity import ParcelsEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    m = entry.runtime_data
    add([b for n in range(1, SLOTS + 1) for b in (Received(m, n), FollowUp(m, n), Cancel(m, n))]
        + [b for n in range(1, RETURN_SLOTS + 1) for b in (ReturnReturned(m, n), ReturnRefunded(m, n))])


class _SlotButton(ParcelsEntity, ButtonEntity):
    def __init__(self, manager, n: int, kind: str, label: str) -> None:
        super().__init__(manager, f"slot_{n}_{kind}")
        self.n = n
        self._attr_name = f"Slot {n} {label}"

    @property
    def available(self) -> bool:
        return len(self.manager.rows()) >= self.n


class Received(_SlotButton):
    _attr_icon = "mdi:check-circle-outline"

    def __init__(self, manager, n: int) -> None:
        super().__init__(manager, n, "received", "received")

    async def async_press(self) -> None:
        await self.manager.async_received(self.manager.resolve(slot=self.n))


class FollowUp(_SlotButton):
    _attr_icon = "mdi:flag-outline"

    def __init__(self, manager, n: int) -> None:
        super().__init__(manager, n, "follow_up", "follow up")

    async def async_press(self) -> None:
        self.manager.follow_up(self.manager.resolve(slot=self.n))


class Cancel(_SlotButton):
    """button.parcels_slot_N_cancel: the order of the parcel in slot N was cancelled."""
    _attr_icon = "mdi:cancel"

    def __init__(self, manager, n: int) -> None:
        super().__init__(manager, n, "cancel", "cancel")

    async def async_press(self) -> None:
        await self.manager.async_cancelled(self.manager.resolve(slot=self.n))


class _ReturnButton(ParcelsEntity, ButtonEntity):
    """Acts on the return in slot N while its status is one of `_statuses`."""
    _statuses: tuple[str, ...] = ()

    def __init__(self, manager, n: int, kind: str, label: str) -> None:
        super().__init__(manager, f"return_slot_{n}_{kind}")
        self.n = n
        self._attr_name = f"Return slot {n} {label}"

    @property
    def available(self) -> bool:
        rows = self.manager.return_rows()
        return len(rows) >= self.n and rows[self.n - 1]["status"] in self._statuses


class ReturnReturned(_ReturnButton):
    """button.parcels_return_slot_N_returned: the return in slot N has been dropped off."""
    _attr_icon = "mdi:package-up"
    _statuses = ("open",)

    def __init__(self, manager, n: int) -> None:
        super().__init__(manager, n, "returned", "dropped off")

    @property
    def suggested_object_id(self) -> str:
        return f"Return slot {self.n} returned"          # keeps the entity id button.parcels_return_slot_N_returned

    async def async_press(self) -> None:
        self.manager.async_returned(self.manager.resolve_return(slot=self.n))


class ReturnRefunded(_ReturnButton):
    """button.parcels_return_slot_N_refunded: the return in slot N has been refunded."""
    _attr_icon = "mdi:cash-check"
    _statuses = ("open", "returned")

    def __init__(self, manager, n: int) -> None:
        super().__init__(manager, n, "refunded", "refunded")

    async def async_press(self) -> None:
        self.manager.async_refunded(self.manager.resolve_return(slot=self.n))
