"""A cancelled order: out of the list, no longer tracked, later mail filed quietly, purged without a delivery record."""
from datetime import date, datetime, timedelta, timezone

from parcels_core import model as M
from parcels_core import parser as P

UTC = timezone.utc
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
CANCEL = NOW - timedelta(days=1)


def _store():
    return M.new_store()


def _mail(key):
    return {"key": key, "uid": 1, "date": NOW.isoformat(), "subject": "Order EX1001"}


def _order(store, status="ordered"):
    ex = P.Extraction(is_shipping=True, merchant="Example Pens", order="EX1001", status=status, item="Ink",
                      sent_at=NOW - timedelta(days=3))
    p, events = M.apply_extraction(store, ex, _mail("a"), NOW - timedelta(days=3), "regex")
    assert [k for k, _ in events] == ["new"]
    return p


def _cancel(p, at=CANCEL):
    p.update(cancelled_at=M._iso(at), flagged=False)


def test_cancelled_is_closed_not_active_and_old_parcels_lack_the_field():
    p = _order(_store())
    assert M.active(p) and not M.closed(p) and p["cancelled_at"] is None
    del p["cancelled_at"]
    assert M.active(p)
    _cancel(p)
    assert M.closed(p) and not M.active(p)
    v = M.view(p, NOW.date())
    assert v["cancelled"] is True and v["received"] is False and v["status"] == "Cancelled"


def test_no_flags_no_tracking_prompt_no_shop_check_when_cancelled():
    p = _order(_store())
    p.update(eta_date="2026-11-01", shop_order_url="https://shop.example.com/orders/1", problem="Delayed",
             problem_at=M._iso(NOW))
    assert M.needs_tracking(p) and M.shop_check_due(p, NOW, 0, 1, 30) == "check"
    assert M.check_follow_up(dict(p), NOW.date(), NOW)
    _cancel(p)
    assert not M.needs_tracking(p) and M.shop_check_due(p, NOW, 0, 1, 30) is None
    assert not M.check_follow_up(p, NOW.date(), NOW) and not p["flagged"]


def test_refund_email_attaches_quietly():
    store = _store()
    p = _order(store)
    _cancel(p)
    ex = P.Extraction(is_shipping=True, merchant="Example Pens", order="EX1001", status=None, problem="Refund issued",
                      sent_at=NOW)
    q, events = M.apply_extraction(store, ex, _mail("b"), NOW, "regex")
    assert q is p and len(store["parcels"]) == 1 and events == []
    assert p["cancelled_at"] and not p["flagged"] and len(p["emails"]) == 2 and p["problem"] is None


def test_shipped_email_after_the_cancel_reopens_and_flags():
    store = _store()
    p = _order(store)
    _cancel(p)
    ex = P.Extraction(is_shipping=True, merchant="Example Pens", order="EX1001", status="shipped", sent_at=NOW)
    q, events = M.apply_extraction(store, ex, _mail("c"), NOW, "regex")
    assert q is p and p["cancelled_at"] is None and M.active(p) and p["status"] == "shipped"
    assert p["flagged"] and p["flag_reason"] == "Cancelled, then shipped" and len(p["flag_reason"]) <= 60
    assert ("follow_up", p) in events and not any(k == "new" for k, _ in events)


def test_email_sent_before_the_cancel_processed_later_does_not_reopen():
    store = _store()
    p = _order(store)
    _cancel(p)
    ex = P.Extraction(is_shipping=True, merchant="Example Pens", order="EX1001", status="shipped",
                      sent_at=CANCEL - timedelta(hours=2))
    q, events = M.apply_extraction(store, ex, _mail("d"), NOW, "regex")
    assert q is p and p["cancelled_at"] and not p["flagged"] and events == [] and p["status"] == "ordered"


def test_carrier_news_only_after_the_cancel_reopens():
    p = _order(_store(), "shipped")
    p["tracking"] = ["ZX0000000042"]
    _cancel(p)
    assert M.apply_t17(p, "In Transit", "x", CANCEL - timedelta(hours=1), None, NOW) == []
    assert p["cancelled_at"] and p["t17"] == {}
    ev = M.apply_t17(p, "In Transit", "x", NOW, None, NOW)
    assert p["cancelled_at"] is None and p["status"] == "in_transit" and p["flag_reason"] == "Cancelled, then in transit"
    assert ev == [("follow_up", p)]


def test_purge_after_seven_days_never_into_the_delivery_archive():
    store = _store()
    p = _order(store)
    p["delivered_at"] = M._iso(NOW - timedelta(days=2))     # even a cancelled parcel that had a delivery date
    _cancel(p, NOW - timedelta(days=6))
    assert M.purge(store, NOW) == [] and p["id"] in store["parcels"]
    assert M.delivered_since(store, NOW - timedelta(days=30)) == []
    gone = M.purge(store, NOW + timedelta(days=2))
    assert gone == [p] and not store["parcels"] and not store.get("archive")
    assert M.delivered_since(store, NOW - timedelta(days=30)) == []


def test_received_parcels_unchanged():
    store = _store()
    p = _order(store)
    p.update(received_at=M._iso(NOW - timedelta(days=1)), status="delivered", delivered_at=M._iso(NOW - timedelta(days=1)))
    assert M.closed(p) and not M.active(p) and "cancelled" in M.view(p, NOW.date())
    assert [r["id"] for r in M.delivered_since(store, NOW - timedelta(days=5))] == [p["id"]]
    M.purge(store, NOW + timedelta(days=7))
    assert p["id"] in store["archive"]
    assert M.view(p, NOW.date())["status"] == "Received"
