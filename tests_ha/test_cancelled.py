"""Cancelling an order inside Home Assistant: service, button, list, events, purge (no network)."""
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from homeassistant.util import dt as dt_util

from custom_components.parcels import model, parser
from custom_components.parcels.const import DOMAIN

from test_shop_check import _setup

ARCHIVE = "custom_components.parcels.manager.ParcelsManager._t17_archive"


async def _two(hass):
    _, m, p = await _setup(hass, {})
    q = model.new_parcel(dt_util.now())
    q.update(merchant="Other Shop", order="B2", status="shipped")
    m.data["parcels"][q["id"]] = q
    m._changed()
    events = []
    hass.bus.async_listen("parcels_update", lambda e: events.append(e.data["kind"]))
    await hass.async_block_till_done()
    return m, p, q, events


async def test_service_removes_from_rows_and_summary_and_undo(hass):
    m, p, q, events = await _two(hass)
    assert len(m.rows()) == 2 and m.summary()["more"] == 0
    with patch(ARCHIVE, AsyncMock()) as arch:
        await hass.services.async_call(DOMAIN, "cancelled", {"parcel_id": p["id"]}, blocking=True)
    await hass.async_block_till_done()
    assert arch.await_count == 1 and p["cancelled_at"]
    assert [r["parcel_id"] for r in m.rows()] == [q["id"]]
    assert m.received_recent() == [] and events == ["cancelled"]
    assert hass.states.get("sensor.parcels_slot_1").attributes["cancelled"] is False
    # undo by id: back in the list
    await hass.services.async_call(DOMAIN, "cancelled", {"parcel_id": p["id"], "cancelled": False}, blocking=True)
    await hass.async_block_till_done()
    assert p["cancelled_at"] is None and len(m.rows()) == 2 and events[-1] == "uncancelled"


async def test_button_cancels_the_parcel_in_the_slot(hass):
    m, p, q, events = await _two(hass)
    first = m.rows()[0]["parcel_id"]
    assert hass.states.get("button.parcels_slot_1_cancel").state != "unavailable"
    with patch(ARCHIVE, AsyncMock()):
        await hass.services.async_call("button", "press", {"entity_id": "button.parcels_slot_1_cancel"}, blocking=True)
    await hass.async_block_till_done()
    assert m.data["parcels"][first]["cancelled_at"] and len(m.rows()) == 1
    assert hass.states.get("button.parcels_slot_2_cancel").state == "unavailable"


async def test_later_mail_is_quiet_and_a_later_shipment_reopens(hass):
    m, p, q, events = await _two(hass)
    with patch(ARCHIVE, AsyncMock()):
        await m.async_cancelled(p)
    events.clear()
    now = dt_util.now()
    refund = parser.Extraction(is_shipping=True, merchant="Acme", order="A1", problem="Refund issued", sent_at=now)
    r, ev = model.apply_extraction(m.data, refund, {"key": "r1", "uid": 1, "date": model._iso(now), "subject": "Refund"}, now, "regex")
    m._fire(ev)
    await hass.async_block_till_done()
    assert r is p and events == [] and len(m.data["parcels"]) == 2 and len(m.rows()) == 1
    ship = parser.Extraction(is_shipping=True, merchant="Acme", order="A1", status="shipped", sent_at=now + timedelta(hours=1))
    r, ev = model.apply_extraction(m.data, ship, {"key": "r2", "uid": 2, "date": model._iso(now), "subject": "Shipped"},
                                   now + timedelta(hours=1), "regex")
    m._fire(ev)
    await hass.async_block_till_done()
    assert r is p and p["cancelled_at"] is None and p["flag_reason"] == "Cancelled, then shipped" and len(m.rows()) == 2
    assert events == ["follow_up"]


async def test_purge_and_delivered_service_leave_it_out(hass):
    m, p, q, events = await _two(hass)
    p.update(delivered_at=model._iso(dt_util.now()))
    with patch(ARCHIVE, AsyncMock()):
        await m.async_cancelled(p)
    since = dt_util.now() - timedelta(days=30)
    assert m.delivered(since) == []
    model.purge(m.data, dt_util.now() + timedelta(days=8))
    assert p["id"] not in m.data["parcels"] and not m.data.get("archive") and m.delivered(since) == []


async def test_received_still_works_and_archives(hass):
    m, p, q, events = await _two(hass)
    with patch(ARCHIVE, AsyncMock()) as arch:
        await m.async_received(p)
    assert arch.await_count == 1 and p["received_at"] and p["cancelled_at"] is None
    assert [r["received"] for r in m.received_recent()] == [True]
    assert events == ["received"]
