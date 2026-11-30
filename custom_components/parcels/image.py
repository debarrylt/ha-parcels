"""image.parcels_return_slot_N_qr: the QR code picture of the return in slot N (stored privately under .storage)."""
from __future__ import annotations

from homeassistant.components.image import ImageEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import RETURN_SLOTS
from .entity import ParcelsEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    m = entry.runtime_data
    add([ReturnQr(hass, m, n) for n in range(1, RETURN_SLOTS + 1)])


class ReturnQr(ParcelsEntity, ImageEntity):
    _attr_icon = "mdi:qrcode"

    def __init__(self, hass: HomeAssistant, manager, n: int) -> None:
        ParcelsEntity.__init__(self, manager, f"return_slot_{n}_qr")
        ImageEntity.__init__(self, hass)
        self.n = n
        self._attr_name = f"Return slot {n} QR"
        self._shown: str | None = None           # file name of the picture shown last

    @property
    def content_type(self) -> str:
        r = self._return()
        return "image/jpeg" if r and (r.get("qr_file") or "").endswith(".jpg") else "image/png"

    def _return(self) -> dict | None:
        rows = self.manager.return_rows()
        if len(rows) < self.n:
            return None
        return self.manager.data["returns"][rows[self.n - 1]["id"]]

    def _key(self) -> str | None:
        r = self._return()
        return r["qr_file"] if r and r.get("qr_file") else None

    @property
    def available(self) -> bool:
        r = self._return()
        return bool(r and r.get("qr_file"))

    async def async_image(self) -> bytes | None:
        r = self._return()
        return await self.manager.async_qr_bytes(r) if r else None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._shown = self._key()
        self._attr_image_last_updated = dt_util.utcnow()

    @callback
    def async_write_ha_state(self) -> None:
        key = self._key()
        if key != self._shown:          # another return in the slot, or another picture: it changed
            self._shown = key
            self._attr_image_last_updated = dt_util.utcnow()
        super().async_write_ha_state()
