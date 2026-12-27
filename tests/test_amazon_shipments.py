"""One Amazon order shipped as several packages: each package (shipmentId in the email's links) is its own parcel.

All data is made up. Run: .venv/bin/python -m pytest -q
"""
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "custom_components" / "parcels"
if "parcels_core" not in sys.modules:      # normally set up by conftest.py
    pkg = types.ModuleType("parcels_core")
    pkg.__path__ = [str(PKG)]
    sys.modules["parcels_core"] = pkg
from parcels_core import email_ai as L  # noqa: E402
from parcels_core import model as M  # noqa: E402
from parcels_core import parser as P  # noqa: E402

UTC = timezone.utc
ORDER = "026-0000000-0000000"
SENDER = "Amazon.co.uk <shipment-tracking@amazon.co.uk>"
SHIP = {"A": "TaAaAaAa2", "B": "TbBbBbBb2", "C": "TcCcCcCc2", "D": "TdDdDdDd2"}
ITEMS = {"A": "Blue Widget", "B": "Red Gadget", "C": "Green Gizmo", "D": "Grey Doohickey"}


def t(day, hour=12):
    return datetime(2026, 11, day, hour, 0, tzinfo=UTC)


def links(sid, encoded=False, extra=()):
    base = "https://www.amazon.co.uk/gp/your-account/ship-track?orderId=" + ORDER
    out = [(base + "&shipmentId=" + sid, "Track package"),
           ("https://www.amazon.co.uk/gp/r.html?U=x%26shipmentId%3D" + sid + "%26z%3D1", "Your orders")]
    out += [(base + "&shipmentId=" + e, "x") for e in extra]
    return out[1:] if encoded else out


def mail(kind, who, day, hour=12, body=None, **kw):
    item = ITEMS[who]
    subject = {"dispatched": f"Dispatched: '{item}...'", "delivered": f"Delivered: '{item}...'",
               "update": f"Delivery update: '{item}...'", "ordered": f"Ordered: '{item}...' and 3 more items"}[kind]
    return subject, SENDER, body if body is not None else f"Order #{ORDER}\n{item}\n", t(day, hour), \
        ([] if kind == "ordered" else links(SHIP[who], **kw))


def apply(store, m, key, stage="regex"):
    subject, sender, text, at, lk = m
    ex = P.extract(subject, sender, text, at, lk)
    return M.apply_extraction(store, ex, {"key": key, "uid": 1, "date": at.isoformat(), "subject": subject}, at, stage)


def test_four_packages_of_one_order_are_four_parcels():
    store = M.new_store()
    conf, _ = apply(store, mail("ordered", "A", 20), "o")
    ps = [apply(store, mail("dispatched", w, 21), "d" + w)[0] for w in "ABCD"]
    assert len({p["id"] for p in ps}) == 4 and len(store["parcels"]) == 4
    assert ps[0] is conf                            # the confirmation parcel is claimed by the first shipment
    assert [p["shipments"] for p in ps] == [[SHIP[w]] for w in "ABCD"]
    # a later email of the same shipment goes to its parcel, not the order's first one
    again, _ = apply(store, mail("update", "C", 22), "uC")
    assert again is ps[2]


def test_delivered_items_do_not_make_delayed_items_delivered():
    store = M.new_store()
    apply(store, mail("ordered", "A", 20), "o")
    for w in "ABCD":
        apply(store, mail("dispatched", w, 21), "d" + w)
    pa, _ = apply(store, mail("delivered", "A", 25), "xA")
    pb, _ = apply(store, mail("delivered", "B", 25, 13), "xB")
    body = "Your package is delayed\nNow arriving tomorrow\nPreviously expected 27 November\nWe're sorry for the delay.\n"
    pc, _ = apply(store, mail("update", "C", 28, body=body), "uC")
    pd, _ = apply(store, mail("update", "D", 28, 13, body=body), "uD")
    assert pa["status"] == pb["status"] == "delivered" and pa is not pb
    for p in (pc, pd):
        assert p["status"] != "delivered" and p["problem"] == "Delayed" and p["eta_date"] == "2026-11-29"
    assert pc["emails"][-1]["note"] == "Delayed · new date Sun 29 Nov"


def test_all_digit_shipment_id_is_ignored():
    body = f"Order #{ORDER}\nThank you.\n"
    lk = links(SHIP["A"]) + [("https://www.amazon.co.uk/x?shipmentId=120000000000302", "a")] * 3
    ex = P.extract("Delivered: 'Blue Widget...'", SENDER, body, t(25), lk)
    assert ex.shipment == SHIP["A"]
    assert set(ex.shipment_ids) == {SHIP["A"], "120000000000302"}


def test_encoded_shipment_id_and_most_frequent_wins():
    lk = links(SHIP["A"], encoded=True) + links(SHIP["B"], extra=[SHIP["B"]])[:1] * 2
    ex = P.extract("Dispatched: 'Blue Widget...'", SENDER, f"Order #{ORDER}", t(21), lk)
    assert ex.shipment == SHIP["B"]
    assert P.extract("Dispatched: 'Blue Widget...'", SENDER, f"Order #{ORDER}", t(21), links(SHIP["A"], True)).shipment == SHIP["A"]


def test_non_amazon_email_has_no_shipment():
    ex = P.extract("Your order has shipped", "orders@shop.example", "Order number: 123-4567890",
                   t(2), [("https://shop.example/t?shipmentId=TxQ4Abcd2", "t")])
    assert ex.shipment is None and ex.shipment_ids == []


def test_invented_tracking_equal_to_the_shipment_id_is_dropped_but_tba_kept():
    ex = P.extract("Dispatched: 'Blue Widget...'", SENDER, f"Order #{ORDER}\nTBA123456789012", t(21), links(SHIP["A"]))
    text = f"Order #{ORDER} {SHIP['A']} TBA123456789012 shipment"
    out = L.merge_answer(ex, {"is_shipping": True, "tracking_numbers": [SHIP["A"].upper(), "TBA123456789012"]}, text)
    assert out.tracking == ["TBA123456789012"]
    store = M.new_store()
    ex.tracking = [SHIP["A"].upper()]               # even if some stage lets it through, the parcel never keeps it
    p, _ = M.apply_extraction(store, ex, {"key": "k", "uid": 1, "date": t(21).isoformat(), "subject": "s"}, t(21), "llm")
    assert p["tracking"] == []


def test_merge_keeps_shipments_apart_and_unions_them():
    store = M.new_store()
    a = {**M.new_parcel(t(20)), "merchant": "Amazon", "order": ORDER, "shipments": [SHIP["A"]], "tracking": ["TBA000000000001"]}
    b = {**M.new_parcel(t(20)), "merchant": "Amazon", "order": ORDER, "shipments": [SHIP["B"]]}
    c = {**M.new_parcel(t(20)), "merchant": "Amazon", "order": ORDER, "shipments": [SHIP["A"]]}
    for x in (a, b, c):
        store["parcels"][x["id"]] = x
    assert M.merge_order_twins(store, t(22)) == [(c["id"], a["id"])]     # same shipment: a twin; B stays apart
    assert not b.get("merged_into")
    M.merge(store, b["id"], a["id"], t(22))
    assert a["shipments"] == [SHIP["A"], SHIP["B"]]


def test_order_without_shipment_ids_behaves_as_before():
    store = M.new_store()
    a, _ = apply(store, ("Ordered: 'Thing'", SENDER, f"Order #{ORDER}\n", t(20), []), "o")
    b, _ = apply(store, ("Dispatched: 'Thing'", SENDER, f"Order #{ORDER}\n", t(21), []), "d")
    assert a is b and len(store["parcels"]) == 1 and a.get("shipments", []) == []


# ---- the one-time repair ------------------------------------------------------------------------------------------
def merged_store(received=False):
    """What the old code made: one parcel holding every email of the order."""
    store = M.new_store()
    ms = [("o", mail("ordered", "A", 20)), *[("d" + w, mail("dispatched", w, 21, h)) for h, w in enumerate("ABCD", 8)],
          ("xA", mail("delivered", "A", 25)), ("xB", mail("delivered", "B", 25, 13))]
    for key, m in ms:
        ex = P.extract(*m[:4], [])                  # without the links: as the old code saw the emails
        ex.tracking = []
        M.apply_extraction(store, ex, {"key": key, "uid": len(store["emails"]) + 1, "date": m[3].isoformat(), "subject": m[0]},
                           m[3], "regex")
    assert len(store["parcels"]) == 1
    old = next(iter(store["parcels"].values()))
    old.update(shipments=[], emails=[], status="delivered", delivered_at=t(25).isoformat(), tracking=[SHIP["C"].upper()])
    old.pop("shipments_checked", None)
    old["emails"] = [{"key": k, "uid": i + 1, "date": m[3].isoformat(), "subject": m[0], "note": None}
                     for i, (k, m) in enumerate(ms)]
    store["emails"] = {k: {"uid": i + 1, "stage": "regex", "parcel": old["id"], "pending": False} for i, (k, m) in enumerate(ms)}
    if received:
        old["received_at"] = t(26).isoformat()
    store["parcels"] = {old["id"]: old}
    return store, old, ms


def replay_items(ms):
    return [(P.extract(*m[:4], m[4]), {"key": k, "uid": i + 1, "date": m[3].isoformat(), "subject": m[0]}, "regex")
            for i, (k, m) in enumerate(ms)]


def test_repair_splits_a_merged_parcel_and_is_idempotent():
    store, old, ms = merged_store()
    out = M.split_by_shipment(store, old, replay_items(ms), t(27))
    assert len(out) == 4 and len(store["parcels"]) == 4 and out[0] is old
    by = {p["shipments"][0]: p for p in out}
    assert by[SHIP["A"]] is old and old["status"] == "delivered" and by[SHIP["B"]]["status"] == "delivered"
    assert by[SHIP["C"]]["status"] != "delivered" and by[SHIP["D"]]["status"] != "delivered"
    assert all(p["tracking"] == [] and p["shipments_checked"] for p in out)
    assert {e["key"] for e in old["emails"]} == {"o", "dA", "xA"}
    assert store["emails"]["dC"]["parcel"] == by[SHIP["C"]]["id"]
    # idempotent: a parcel of one shipment is only recorded, never split again
    assert M.split_by_shipment(store, by[SHIP["C"]], [i for i in replay_items(ms) if i[0].shipment == SHIP["C"]], t(28)) == [by[SHIP["C"]]]
    assert len(store["parcels"]) == 4


def test_repair_candidates_skip_received_and_manual_merges():
    store, old, ms = merged_store(received=True)
    assert not M.needs_shipment_check(old)
    store, old, ms = merged_store()
    assert M.needs_shipment_check(old)
    old["merges"] = [{"id": "zz", "how": "manual"}]
    assert not M.needs_shipment_check(old)
    old["merges"] = []
    old["shipments_checked"] = True
    assert not M.needs_shipment_check(old)
    assert not M.needs_shipment_check({**M.new_parcel(t(1)), "merchant": "Shop"})
