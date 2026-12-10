"""A "delivered" the rules misread is undone once at start-up when today's rules read that email differently."""
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from homeassistant.util import dt as dt_util

from custom_components.parcels import model
from custom_components.parcels.mailbox import Mail

from test_shop_check import _setup

FETCH_UIDS = "custom_components.parcels.mailbox.fetch_uids"
DPD = """We're expecting your EXAMPLE SHOP parcel. We'll be in touch when we have it and it's out for delivery
We won't ask you to sign for your parcel, we'll take a photo of it instead in your open doorway as proof it has been delivered.
"""
REAL = "Your parcel has been delivered to your safe place."


def _delivered(m, text, subject):
    at = dt_util.now().replace(microsecond=0) - timedelta(hours=2)
    p = model.new_parcel(at)
    p.update(carrier="dpd", tracking=["15000000000042"], status="delivered", status_at=at.isoformat(),
             status_source="email", delivered_at=at.isoformat(),
             emails=[{"key": "k1", "uid": 7, "date": at.isoformat(), "subject": subject, "note": "Delivered"}])
    m.data["parcels"][p["id"]] = p
    return p, {7: Mail(7, "k1", subject, "EXAMPLE SHOP <yourorder@dpd.co.uk>", at, text)}


async def test_dpd_expecting_email_no_longer_delivers(hass):
    entry, m, _ = await _setup(hass, {})
    p, mails = _delivered(m, DPD, "We're expecting your EXAMPLE SHOP parcel")
    with patch(FETCH_UIDS, AsyncMock(return_value=mails)):
        await m._recheck_delivered(entry)
    assert p["status"] == "shipped" and p["delivered_at"] is None and p["delivered_v5_checked"]
    assert p["emails"][0]["note"] != "Delivered"


async def test_a_real_delivery_email_stays_delivered(hass):
    entry, m, _ = await _setup(hass, {})
    p, mails = _delivered(m, REAL, "Your parcel has been delivered")
    with patch(FETCH_UIDS, AsyncMock(return_value=mails)):
        await m._recheck_delivered(entry)
    assert p["status"] == "delivered" and p["delivered_at"]
