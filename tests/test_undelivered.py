"""Refunds for parcels the carrier could not deliver ("Refund issued for ..."). All data is made up."""
from datetime import datetime, timedelta, timezone

from parcels_core import model as M
from parcels_core import parser as P
from parcels_core import returns as R

ORDER = "205-1111111-2222222"
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
INTRO = ("Hello Sam, We\u2019re sorry to inform you that your package is being returned to us by the carrier and couldn\u2019t be "
         "delivered. We\u2019ve issued your refund.\n")


def item(asin, name):
    return (f" ( https://www.amazon.co.uk/gp/product/{asin}?ref_=x_Asin_Img )\n"
            f"{name} ( https://www.amazon.co.uk/gp/product/{asin}?ref_=x_Asin_Title )\nQuantity: 1 Order # {ORDER}\n")


def read(subject, text):
    return R.parse_return(subject, "return@amazon.co.uk", text, P.find_links(None, text), [], NOW, P.rules())


def parcel(store, lines=(), **kw):
    p = M.new_parcel(NOW)
    p.update({"merchant": "Amazon", "order": ORDER, "status": "in_transit", "lines_checked": True,
              "lines": [{"name": n, "variant": None, "qty": 1} for n in lines], **kw})
    store["parcels"][p["id"]] = p
    return p


def test_parse_one_and_several_items():
    one = read("Refund issued for Blue Widget for Arts...",
               INTRO + f"Order #{ORDER}\nTotal refund* \u00a317.93\n" + item("B0TEST0001", "Blue Widget for Arts, Crafts,..."))
    assert one == {"kind": "undelivered", "order": ORDER, "refund": "\u00a317.93", "items": ["Blue Widget for Arts, Crafts"]}
    two = read("Refund issued for Red Gadget... and 1 other item", INTRO + "Total refund* \u00a318.69\n"
               + item("B0TEST0002", "Green Gizmo 20Pcs to...") + item("B0TEST0003", "Red Gadget, Compact..."))
    assert two["items"] == ["Green Gizmo 20Pcs to", "Red Gadget, Compact"] and two["order"] == ORDER


def test_refund_issued_without_the_carrier_text_is_a_plain_refund():
    r = read("Refund issued for Blue Widget... and 1 other item", f"We've issued your refund.\nOrder #{ORDER}\nTotal refund \u00a35.00\n")
    assert r["kind"] == "refund" and r["item"] == "Blue Widget" and r["refund"] == "\u00a35.00"
    assert read("Your refund for Blue Widget.", f"Order #{ORDER}\n")["kind"] == "refund"


def test_parcel_with_only_that_item_is_closed():
    store = M.new_store()
    p = parcel(store, ["Blue Widget for Arts, Crafts, Fridge | 20 pcs"], flagged=True, flag_reason="Late")
    assert M.apply_undelivered(store, ORDER, ["Blue Widget for Arts, Crafts"], NOW) is p
    assert not M.active(p) and M.status_text(p) == "Undeliverable, refunded" and not p["flagged"]
    assert M.delivered_since(store, NOW - timedelta(days=30)) == []
    # on its way back: carrier news does not bring it back, a delivery after all does
    later = NOW + timedelta(days=1)
    assert not M.revive_cancelled(p, "in_transit", later) and not M.active(p)
    assert M.revive_cancelled(p, "delivered", later) and M.active(p) and not p["undeliverable"]


def test_rest_of_the_order_was_received():
    store = M.new_store()
    p = parcel(store, ["Red Gadget, Compact Module", "Yellow Thing", "Green Gizmo 20Pcs to DIP"], status="delivered",
               delivered_at=NOW.isoformat(), received_at=NOW.isoformat())
    assert M.apply_undelivered(store, ORDER, ["Green Gizmo 20Pcs to", "Red Gadget, Compact"], NOW) is p
    assert p["received_at"] and not p["cancelled_at"]
    [rec] = M.delivered_since(store, NOW - timedelta(days=1))
    assert [x["name"] for x in rec["lines"]] == ["Yellow Thing"]
    # the same when it was archived first
    store = M.new_store()
    store["archive"] = {"a1": {"id": "a1", "order": ORDER, "at": NOW.isoformat(), "lines": [{"name": "Red Gadget, Compact Module"},
                                                                                          {"name": "Yellow Thing"}]}}
    assert M.apply_undelivered(store, ORDER, ["Red Gadget, Compact"], NOW) is None
    assert [x["name"] for x in store["archive"]["a1"]["lines"]] == ["Yellow Thing"]


def test_right_package_of_a_split_order_and_no_guessing():
    store = M.new_store()
    a, b = parcel(store, ["Yellow Thing"]), parcel(store, item="Red Gadget")
    other = parcel(store, ["Red Gadget"], order="205-9999999-9999999")
    assert M.apply_undelivered(store, ORDER, ["Red Gadget, Compact"], NOW) is b
    assert M.active(a) and M.active(other) and not M.active(b)
    c = parcel(store, order="205-3333333-3333333")                            # nothing known of its items, the only one: closed
    assert M.apply_undelivered(store, c["order"], ["Red Gadget"], NOW) is c and not M.active(c)
    assert M.apply_undelivered(store, ORDER, ["Purple Box"], NOW) in (None, a) and M.active(a)
    assert M.apply_undelivered(store, None, ["Yellow Thing"], NOW) is None
