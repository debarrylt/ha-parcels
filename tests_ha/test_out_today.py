"""Summary counts that drive the lobby auto-open (no network)."""
from datetime import timedelta

from homeassistant.util import dt as dt_util

from custom_components.parcels import model

from test_shop_check import _setup


async def test_stale_out_for_delivery_is_not_arriving_today(hass):
    _, m, _ = await _setup(hass, {})
    now = dt_util.now()
    q = model.new_parcel(now - timedelta(days=3))
    q.update(merchant="Some Shop", order="C3", carrier="amazon", status="out_for_delivery",
             status_at=(now - timedelta(days=3)).isoformat(), eta_date=(now - timedelta(days=2)).date().isoformat(),
             problem="Delayed")
    m.data["parcels"][q["id"]] = q
    s = m.summary()
    assert s["out_for_delivery"] == 0 and s["arriving_today"] == 0
    q["status_at"] = now.isoformat()
    s = m.summary()
    assert s["out_for_delivery"] == 1 and s["arriving_today"] == 1
