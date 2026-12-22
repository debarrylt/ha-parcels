"""Parcel records and reconciliation (no Home Assistant imports: unit-tested on its own).

The store is a plain dict (JSON-serialisable) so Home Assistant's Store can persist it:
  {"parcels": {id: Parcel-dict}, "emails": {message_key: {...}}, "last_uid": int}

Rules (docs/plans/package_tracking.md):
- An update matches a parcel by tracking number, then by merchant + order number; otherwise it creates a parcel and,
  if a recent parcel from the same merchant had nothing to match on, records it as a possible duplicate (never merged
  silently).
- Status only moves forward by event time (email Date / carrier scan time); problems override when newer; delivered
  sticks until the user confirms reception.
- Each email is applied once per stage ("regex", "llm"), keyed by Message-ID.
"""
from __future__ import annotations

import re
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .parser import MISDELIVERED, STATUS_RANK, Extraction, carrier_page, normalise_tracking, order_page, rules, tracking_url

KEEP_RECEIVED = timedelta(days=7)
KEEP_ARCHIVE = timedelta(days=120)    # compact record of delivered parcels, for clients catching up (parcels.delivered)
LATE_AFTER = timedelta(days=1)
NO_MOVEMENT = timedelta(days=3)
NO_MOVEMENT_REASON = "No carrier update for 3 days"
DUPLICATE_WINDOW = timedelta(days=14)
LONG_ORDER = 10        # an order number this long identifies the order whatever the merchant name
STATUS_TEXT = {"ordered": "Ordered", "shipped": "Shipping soon", "in_transit": "In transit",
               "out_for_delivery": "Out for delivery", "pickup": "Ready to collect", "delivered": "Delivered, confirm?"}
# 17TRACK package status -> (status, problem)
T17_STATUS = {"not found": (None, None), "in transit": ("in_transit", None), "pick up": ("pickup", None),
              "ready to be picked up": ("pickup", None), "delivered": ("delivered", None),
              "undelivered": (None, "Delivery failed"), "alert": (None, "Carrier alert"),
              "expired": (None, "Tracking expired"), "returned": (None, "Returned to sender")}


def _iso(d: datetime | date | None) -> str | None:
    return d.isoformat() if d else None


def _dt(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


def norm_name(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def new_store() -> dict[str, Any]:
    return {"parcels": {}, "emails": {}, "last_uid": 0}


def new_parcel(now: datetime) -> dict[str, Any]:
    return {"id": secrets.token_hex(4), "merchant": None, "item": None, "title": None, "carrier": None, "tracking": [],
            "order": None, "status": None, "status_at": None, "status_source": None, "eta_date": None,
            "eta_window": None, "eta_at": None, "problem": None, "problem_at": None, "flagged": False,
            "flag_reason": None, "flag_cleared_at": None, "created": _iso(now), "updated": _iso(now), "emails": [],
            "details_pending": False, "t17": {}, "delivered_at": None, "received_at": None,
            "cancelled_at": None,
            "possible_duplicate_of": None, "manual": False, "order_url": None, "carrier_url": None,
            "shop_order_url": None, "shop_url": None, "lines": [],
            "lines_checked": True, "shipments": [], "shipments_checked": True}


def merge_lines(have: list[dict], new: list[dict]) -> list[dict]:
    """Union of order lines. The same line seen in several emails (confirmation, shipped, delivered) is ONE line: it
    keeps its highest quantity, quantities are never added up."""
    out: dict[tuple, dict] = {}
    for x in [*(have or []), *(new or [])]:
        n, v = norm_name(x["name"]), norm_name(x.get("variant"))
        # one email may add trailing text to the variant ("... / 1 kg Filament Bulk Sale -£4.25"): same line
        k = next((k for k in out if k[0] == n and k[1] and v and (v.startswith(k[1]) or k[1].startswith(v))), (n, v))
        if k not in out or x.get("qty", 1) > out[k].get("qty", 1):
            out.pop(k, None)
            out[(n, v)] = dict(x)
    return list(out.values())


def title(p: dict[str, Any]) -> str:
    if p.get("title"):
        return p["title"]
    merchant = p.get("merchant") or (rules().carriers[p["carrier"]][0] + " parcel" if p.get("carrier") in rules().carriers else "Parcel")
    return f"{merchant}: {p['item']}" if p.get("item") else merchant


def closed(p: dict[str, Any]) -> bool:
    """The user is done with the parcel: received, or the order was cancelled. Nothing is tracked or announced for it."""
    return bool(p.get("received_at") or p.get("cancelled_at"))


def active(p: dict[str, Any]) -> bool:
    return not closed(p) and not p.get("merged_into")


def same_tracking(a: str, b: str) -> bool:
    """Equal, or a long number with its first character dropped: carrier staff retype numbers (InPost's back office
    wrote JD0000000000000042 for JJD0000000000000042, 2026-11-09)."""
    if a == b:
        return True
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 12 and len(long_) == len(short) + 1 and long_[1:] == short


def find_parcel(store: dict[str, Any], tracking: list[str], merchant: str | None, order: str | None,
                shipment: str | None = None) -> dict | None:
    parcels = [p for p in store["parcels"].values() if not p.get("merged_into")]
    for t in tracking:
        for p in parcels:
            if t in p["tracking"]:
                return p
    for t in tracking:
        for p in parcels:
            if any(same_tracking(t, x) for x in p["tracking"]):
                return p
    if shipment:        # Amazon: one package of an order (no tracking number, only a shipmentId)
        for p in parcels:
            if shipment in (p.get("shipments") or []):
                return p
    if order and (merchant or len(order) >= LONG_ORDER):
        for p in parcels:
            # a long order number is unique on its own: the merchant name may differ between emails (Bambu's own
            # "Bambulab" vs the shipper "Etarget Limited" Royal Mail names)
            if p.get("order") == order and (len(order) >= LONG_ORDER or norm_name(p.get("merchant")) == norm_name(merchant)):
                # another shipment of the same order: only reuse a parcel that has no (other) tracking number yet
                # ...and, when the email names its package, only one that has no package yet (the order confirmation)
                if (not tracking or not p["tracking"]) and not (shipment and p.get("shipments")):
                    return p
    return None


def _other_shipments(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Both parcels are packages of Amazon, and not the same one: never one parcel."""
    sa, sb = set(a.get("shipments") or []), set(b.get("shipments") or [])
    return bool(sa and sb and not sa & sb)


def merge_order_twins(store: dict[str, Any], now: datetime) -> list[tuple[str, str]]:
    """Join a parcel made only of emails (no tracking number) into the tracked parcel of the same order: a long order
    number on its own, a shorter one from the same shop (same_shop). Repairs twins made before find_parcel matched long
    order numbers without the merchant, and those made when the shop's "shipped" email carried a number the carrier's
    parcel already had (Diptyque, Dec 2026: the email joined DPD's parcel by its number, the order stayed apart).
    Returns (source, target) ids."""
    act = [p for p in store["parcels"].values() if active(p) and p.get("order")]
    out = []
    for src in [p for p in act if not p["tracking"]]:
        dst = next((p for p in act if p is not src and p["order"] == src["order"] and p["tracking"]
                    and (len(src["order"]) >= LONG_ORDER or same_shop(p.get("merchant"), src.get("merchant")))
                    and not p.get("merged_into") and not _other_shipments(src, p)), None)
        if dst and not src.get("merged_into"):
            merge(store, src["id"], dst["id"], now, "order")
            out.append((src["id"], dst["id"]))
    return out


def _possible_duplicate(store: dict[str, Any], merchant: str | None, now: datetime, exclude: str) -> str | None:
    if not merchant:
        return None
    for p in store["parcels"].values():
        if p["id"] != exclude and active(p) and norm_name(p.get("merchant")) == norm_name(merchant) \
                and _dt(p["created"]) > now - DUPLICATE_WINDOW and (not p["tracking"] or not p.get("order")):
            return p["id"]
    return None


def set_status(p: dict[str, Any], status: str | None, at: datetime, source: str) -> str | None:
    """Forward-only status. Returns the new status when it changed."""
    if not status or status not in STATUS_RANK:
        return None
    cur = p.get("status")
    if cur == "delivered":
        return None
    if status == "delivered" and p.get("reopened_at") and at <= _dt(p["reopened_at"]):
        return None                                # the delivery that a later email contradicted (see reopen)
    if status == cur == "out_for_delivery" and source == "email" and p.get("status_at") \
            and at.date() > _dt(p["status_at"]).date():
        p.update(status_at=_iso(at), status_source=source)     # out again on a new day (after "Delayed"): today's
        return status                                          # (17TRACK may stamp a re-poll "now": not trusted)
    if cur is None or STATUS_RANK[status] > STATUS_RANK[cur]:
        p.update(status=status, status_at=_iso(at), status_source=source)
        if status == "delivered":
            p["delivered_at"] = _iso(at)
            p["problem"] = None
        return status
    return None


REVIVE_ON = ("shipped", "in_transit", "out_for_delivery", "pickup", "delivered")   # news that proves a cancelled order went ahead


def revive_cancelled(p: dict[str, Any], status: str | None, at: datetime) -> bool:
    """News from AFTER the cancellation (email sent / carrier event time) says the order shipped after all: the parcel
    is tracked again and flagged. News from before the cancellation, or a mere refund email, changes nothing. True when
    the parcel was revived."""
    if not p.get("cancelled_at") or p.get("received_at") or status not in REVIVE_ON:
        return False
    if at <= _dt(p["cancelled_at"]):
        return False
    if p.get("undeliverable") and status != "delivered":     # it is on its way back to the shop, not to you
        return False
    p.update(cancelled_at=None, undeliverable=False, flagged=True, flag_reason=("Cancelled, then " + status.replace("_", " "))[:60])
    return True


def _same_item(a: str | None, b: str | None) -> bool:
    """Item names of two emails: one is often the cut-off start of the other ("Blue Widget, 20 pcs..." / the full name)."""
    a, b = norm_name(a), norm_name(b)
    return min(len(a), len(b)) >= 4 and (a.startswith(b) or b.startswith(a))


def _arrived_lines(lines: list[dict] | None, undelivered: list[str] | None) -> list[dict]:
    return [x for x in lines or [] if not any(_same_item(x["name"], u) for u in undelivered or [])]


def apply_undelivered(store: dict[str, Any], order: str | None, items: list[str], now: datetime) -> dict | None:
    """The shop refunded `items` of `order`: the carrier could not deliver them and sent them back. A parcel holding
    nothing else is closed (like a cancelled order, `undeliverable`); one that also brought other items keeps going and
    remembers what never came (`undelivered`), so `parcels.delivered` leaves those lines out. Returns the parcel, if any."""
    if not order:
        return None
    for rid, rec in list(store.get("archive", {}).items()):        # received over a week ago
        if rec.get("order") == order and rec.get("lines"):
            rec["lines"] = _arrived_lines(rec["lines"], items)
            if not rec["lines"]:
                del store["archive"][rid]
    mine = [p for p in store["parcels"].values()
            if p.get("order") == order and not p.get("merged_into") and not p.get("cancelled_at")]
    hits = [p for p in mine if any(_same_item(n, i) for i in items
                                   for n in (p.get("item"), *(x["name"] for x in p.get("lines") or [])))]
    if not hits:            # names that fit nothing: the only parcel of the order still under way
        coming = [p for p in mine if p.get("status") != "delivered" and not p.get("received_at")]
        hits = coming if len(coming) == 1 and len(mine) == 1 else []
    for p in hits:
        p.update(undelivered=list(dict.fromkeys([*(p.get("undelivered") or []), *items])), updated=_iso(now))
        if not p.get("received_at") and not _arrived_lines(p.get("lines"), p["undelivered"]):
            p.update(cancelled_at=_iso(now), undeliverable=True, flagged=False, flag_reason=None)
    return next((p for p in hits if p.get("undeliverable")), hits[0] if hits else None)


REOPEN_ON = ("out_for_delivery", "pickup")     # carrier news only: a late "shipped" mail must not undo a delivery


def reopen(p: dict[str, Any], status: str | None, at: datetime) -> bool:
    """An email sent AFTER the delivery says the parcel is out for delivery / ready to collect again (DHL, Nov 2026:
    "delivered" on the 6th, "with your driver" on the 9th, "delivered" on the 10th). The later news wins and the parcel
    is flagged so the user checks what happened; the next "delivered" counts with its own date. A parcel the user
    already marked received is only flagged. True when the parcel was flagged."""
    if p.get("status") != "delivered" or status not in REOPEN_ON:
        return False
    delivered = _dt(p.get("delivered_at") or p.get("status_at"))
    if not delivered or at <= delivered:
        return False
    if p.get("flagged") and p.get("reopened_at") and _dt(p["reopened_at"]) >= at:
        return False
    reason = "Delivered " + delivered.strftime("%a %d %b") + ", then " + STATUS_TEXT[status].lower() + " again"
    if not p.get("received_at"):
        p.update(status=status, status_at=_iso(at), status_source="email", delivered_at=None, reopened_at=_iso(at))
    p.update(flagged=True, flag_reason=reason[:60])
    return True


def rebuild_status(p: dict[str, Any], extractions: list[Extraction]) -> bool:
    """Undo a "delivered" that a misread email set, by replaying its emails. False if one of them does say delivered."""
    if any(ex.status == "delivered" for ex in extractions):
        return False
    p.update(status=None, status_at=None, status_source=None, delivered_at=None, eta_date=None, eta_window=None, eta_at=None)
    for ex in extractions:
        if ex.sent_at:
            set_status(p, ex.status, ex.sent_at, "email")
            set_eta(p, ex.eta_date, ex.eta_window, ex.sent_at)
    return True


def restore_carrier_delivery(p: dict[str, Any]) -> bool:
    """Put back a delivery 17TRACK reports but the parcel lost. Silent: it's a correction, not news."""
    t17 = p.get("t17") or {}
    if p.get("status") == "delivered" or (t17.get("status") or "").lower() != "delivered" or not t17.get("at"):
        return False
    return set_status(p, "delivered", _dt(t17["at"]), "17track") == "delivered"


def set_problem(p: dict[str, Any], problem: str | None, at: datetime) -> bool:
    # after "delivered" only a misdelivery counts (lost / left at the wrong place: that is when it is reported)
    if not problem or (p.get("status") == "delivered" and problem != MISDELIVERED):
        return False
    if p.get("problem_at") and _dt(p["problem_at"]) >= at:
        return False
    p.update(problem=problem, problem_at=_iso(at))
    return True


def set_eta(p: dict[str, Any], eta: date | None, window: str | None, at: datetime) -> None:
    if not eta:
        return
    if p.get("eta_at") and _dt(p["eta_at"]) > at:
        return
    p.update(eta_date=eta.isoformat(), eta_window=window, eta_at=_iso(at))


NOTE_STATUS = {"ordered": "Ordered", "shipped": "Shipping soon", "in_transit": "In transit",
               "out_for_delivery": "Out for delivery", "pickup": "Ready to collect", "delivered": "Delivered"}


def email_note(ex: Extraction) -> str | None:
    """What one email said, for the parcel's email list: "Delayed · new date Fri 20 Nov", "In transit · due Thu 19 Nov
    09:40–11:40". None when the email gave neither a status, a problem nor a date."""
    parts = [ex.problem or NOTE_STATUS.get(ex.status or "")]     # a problem says more than "In transit"
    parts = [x for x in parts if x]
    if ex.eta_date:
        when = ex.eta_date.strftime("%a %-d %b") + (f" {ex.eta_window}" if ex.eta_window else "")
        parts.append(("new date " if ex.problem == "Delayed" else "due ") + when)
    return " · ".join(parts) or None


def apply_extraction(store: dict[str, Any], ex: Extraction, email: dict[str, Any], now: datetime,
                     stage: str) -> tuple[dict | None, list[tuple[str, dict]]]:
    """Merge one email's extraction into the store. Returns (parcel, events). `email` = {key, uid, date, subject}."""
    events: list[tuple[str, dict]] = []
    if not ex.is_shipping:
        return None, events
    tracking = [normalise_tracking(t) for t in ex.tracking]
    if ex.shipment_ids:
        ids = {i.upper() for i in ex.shipment_ids}
        tracking = [t for t in tracking if t not in ids]       # never a number of Amazon's: it is a package ID
    p = find_parcel(store, tracking, ex.merchant, ex.order, ex.shipment)
    created = p is None
    if created:
        p = new_parcel(now)
        store["parcels"][p["id"]] = p
        p["possible_duplicate_of"] = None if tracking or ex.order else _possible_duplicate(store, ex.merchant, now, p["id"])
    at = ex.sent_at or now
    for t in tracking:
        if not any(same_tracking(t, x) for x in p["tracking"]):     # a mistyped copy is not a second number
            p["tracking"].append(t)
    if ex.shipment and ex.shipment not in (p.get("shipments") or []):
        p.setdefault("shipments", []).append(ex.shipment)
    for key in ("order_url", "carrier_url", "shop_order_url", "shop_url"):     # the first email to carry one wins
        if getattr(ex, key) and not p.get(key):
            p[key] = getattr(ex, key)
    for key in ("merchant", "item", "order", "carrier"):
        val = getattr(ex, key)
        # the AI may correct the rules' merchant/item, but not with a carrier's view of it (Royal Mail names the shipper,
        # "Etarget Limited", where Bambu's own emails said "Bambulab")
        # ...and an email that lists no products does not replace a known item: the AI then guesses from the rest of the
        # page (Montblanc's "shipped" email, Dec 2026: its menu bar "Writing | Leather | Gifts")
        if val and (not p.get(key) or (stage == "llm" and key in ("merchant", "item")
                                       and (ex.carrier in (None, "amazon") or not p.get("emails"))
                                       and (key != "item" or ex.lines))):
            p[key] = val
    if stage == "llm":
        p["lines"] = merge_lines(p.get("lines"), ex.lines)
    old = p.get("status")
    revived = revive_cancelled(p, ex.status, at)
    if revived:
        events.append(("follow_up", p))
    if p.get("cancelled_at") and not p.get("received_at"):    # a cancelled order: later mail (refund...) only attaches
        reopened, changed = False, None
    else:
        reopened = reopen(p, ex.status, at)
        changed = p["status"] if reopened and p["status"] != old else set_status(p, ex.status, at, "email")
        if reopened:
            events.append(("follow_up", p))
        if set_problem(p, ex.problem, at):
            events.append(("problem", p))
        set_eta(p, ex.eta_date, ex.eta_window, at)
    note = email_note(ex)
    known = next((e for e in p["emails"] if e["key"] == email["key"]), None)
    if known is None:
        p["emails"].append({**{k: email.get(k) for k in ("key", "uid", "date", "subject")}, "note": note})
    elif note:      # the AI stage, after the rules: its reading wins
        known["note"] = note
    p["updated"] = _iso(now)
    if created:
        events.insert(0, ("new", p))
    if changed in ("out_for_delivery", "delivered", "pickup") and (changed != old or changed == "out_for_delivery"):
        events.append((changed, p))
    return p, events


def fits_carrier(carrier: str | None, number: str) -> bool:
    """The number has the format of this carrier's tracking numbers (Evri H01..., Royal Mail ..GB). A carrier whose
    format is not known (DHL, DPD...) takes any number."""
    if not carrier:
        return False
    if carrier not in rules().tracking:
        return True
    return any(re.fullmatch(x.replace(r"\b", ""), number) for x in rules().tracking[carrier])


def main_number(p: dict[str, Any]) -> str | None:
    """The tracking number to show and link: the one 17TRACK updated last (export carrier -> last-mile carrier, the
    last-mile number takes over), else the one in the parcel carrier's format, else the first."""
    nums = p.get("tracking") or []
    chosen = (p.get("t17") or {}).get("number")
    if chosen in nums:
        return chosen
    return next((n for n in nums if fits_carrier(p.get("carrier"), n)), nums[0] if nums else None)


def t17_registered(p: dict[str, Any]) -> set[str]:
    """Numbers of this parcel already in the 17TRACK account (before Nov 2026 only the first number was added)."""
    t17 = p.get("t17") or {}
    if "numbers" in t17:
        return set(t17["numbers"])
    return {p["tracking"][0]} if t17.get("registered") and p.get("tracking") else set()


def pick_t17(p: dict[str, Any], packages: dict[str, Any]) -> tuple[str, Any] | None:
    """(number, package) of the parcel's most recently updated 17TRACK package. `packages`: number -> package with
    .status and .timestamp (datetime or None). A package 17TRACK has not found loses to one it tracks; on a tie the
    number in the parcel carrier's format wins (the last-mile one)."""
    found = [(n, packages[n]) for n in p.get("tracking") or [] if n in packages]
    if not found:
        return None

    def key(item):
        n, pk = item
        ts = pk.timestamp if isinstance(pk.timestamp, datetime) else None
        return (str(pk.status).lower() != "not found", ts.timestamp() if ts else 0, fits_carrier(p.get("carrier"), n))
    return max(found, key=key)


def apply_t17(p: dict[str, Any], status: str, info: str | None, at: datetime | None, location: str | None,
              now: datetime) -> list[tuple[str, dict]]:
    """Apply a 17TRACK package status (only for parcels it already knows by tracking number)."""
    events: list[tuple[str, dict]] = []
    at = at or now
    last = _dt(p["t17"].get("at"))
    if last and at <= last and p["t17"].get("status") == status:
        return events
    if p.get("cancelled_at"):          # only news from after the cancellation counts, and only that it shipped
        if revive_cancelled(p, T17_STATUS.get((status or "").lower(), (None, None))[0], at):
            p["t17"].update(status=status, info=info, location=location or None, at=_iso(at), seen=_iso(now))
            set_status(p, T17_STATUS[(status or "").lower()][0], at, "17track")
            p["updated"] = _iso(now)
            events.append(("follow_up", p))
        return events
    p["t17"].update(status=status, info=info, location=location or None, at=_iso(at), seen=_iso(now))
    new_status, problem = T17_STATUS.get((status or "").lower(), (None, None))
    old = p.get("status")
    changed = set_status(p, new_status, at, "17track")
    if set_problem(p, problem, at):
        events.append(("problem", p))
    if changed in ("out_for_delivery", "delivered", "pickup") and changed != old:
        events.append((changed, p))
    p["updated"] = _iso(now)
    return events


def last_movement(p: dict[str, Any]) -> datetime:
    """Newest carrier news: the 17TRACK event time or the newest email."""
    times = [_dt(p["t17"].get("at"))] + [_dt(e.get("date")) for e in p.get("emails") or []]
    return max((t for t in times if t), default=datetime.min.replace(tzinfo=timezone.utc))


def check_follow_up(p: dict[str, Any], today: date, now: datetime) -> bool:
    """Auto-flag late, problem, or (live) no-movement parcels. Returns True when the flag was raised now."""
    # the no-movement flag goes away by itself once the carrier moves again (17TRACK event or carrier email)
    if p.get("flagged") and p.get("flag_reason") == NO_MOVEMENT_REASON and now - last_movement(p) <= NO_MOVEMENT:
        p.update(flagged=False, flag_reason=None)
    # a delivered parcel only for a misdelivery ("delivered to the wrong place", "can't find my parcel")
    if not active(p) or p.get("flagged") or (p.get("status") == "delivered" and p.get("problem") != MISDELIVERED):
        return False
    cleared = _dt(p.get("flag_cleared_at"))
    reason = None
    if p.get("problem") and (not cleared or _dt(p["problem_at"]) > cleared):
        reason = p["problem"]
    elif p.get("eta_date") and date.fromisoformat(p["eta_date"]) + LATE_AFTER < today \
            and (not cleared or cleared.date() < date.fromisoformat(p["eta_date"]) + LATE_AFTER):
        reason = "Late: expected " + date.fromisoformat(p["eta_date"]).strftime("%a %d %b")
    elif p["t17"].get("at") and p.get("status") == "in_transit" and now - _dt(p["t17"]["at"]) > NO_MOVEMENT \
            and (not cleared or cleared < _dt(p["t17"]["at"]) + NO_MOVEMENT):
        reason = NO_MOVEMENT_REASON
    if reason:
        p.update(flagged=True, flag_reason=reason)
        return True
    return False


def purge(store: dict[str, Any], now: datetime) -> list[dict]:
    """Drop parcels received more than KEEP_RECEIVED ago. Returns the removed parcels."""
    gone = [p for p in store["parcels"].values()
            if (p.get("received_at") and now - _dt(p["received_at"]) > KEEP_RECEIVED)
            or (p.get("cancelled_at") and now - _dt(p["cancelled_at"]) > KEEP_RECEIVED)
            or (p.get("merged_into") and now - _dt(p["updated"]) > KEEP_RECEIVED)]
    arch = store.setdefault("archive", {})
    for p in gone:
        del store["parcels"][p["id"]]
        if not p.get("merged_into") and not p.get("cancelled_at") and (p.get("delivered_at") or p.get("received_at")):
            arch[p["id"]] = delivery_record(p)
    for k in [k for k, r in arch.items() if now - _dt(r["at"]) > KEEP_ARCHIVE]:
        del arch[k]
    return gone


def delivery_record(p: dict[str, Any]) -> dict[str, Any]:
    """What a client (e.g. a stock-keeping client) needs about a delivered parcel. Stable contract:
    id (stable, and `aliases` lists parcels merged into it), order (merchant order number or None), at (delivered,
    else received), lines [{name, variant, qty}], details_pending (the AI has not read every email yet: lines may grow)."""
    return {"id": p["id"], "aliases": list(p.get("aliases", [])), "merchant": p.get("merchant"), "item": p.get("item"),
            "title": title(p), "order": p.get("order"), "at": p.get("delivered_at") or p.get("received_at"),
            "delivered_at": p.get("delivered_at"), "received_at": p.get("received_at"), "lines": _arrived_lines(p.get("lines"), p.get("undelivered")),
            "details_pending": bool(p.get("details_pending")) or not p.get("lines_checked", False)}


def delivered_since(store: dict[str, Any], since: datetime) -> list[dict[str, Any]]:
    """Delivered or received parcels (live + archive) since `since`, oldest first. Merged parcels are left out (their
    lines are in the parcel they were merged into)."""
    out = {k: r for k, r in store.get("archive", {}).items()}
    for p in store["parcels"].values():
        if not p.get("merged_into") and not p.get("cancelled_at") and (p.get("delivered_at") or p.get("received_at")):
            out[p["id"]] = delivery_record(p)
    return sorted((r for r in out.values() if _dt(r["at"]) >= since), key=lambda r: r["at"])


MERGE_HOW = {"last_mile": "same parcel on Ship24", "order": "same order number", "manual": "merged by hand",
             "timing": "shipped at the same time (check)", "shop": "same shop, carrier email",
             "page": "tracking number on the shop's tracking page"}


def merge_record(src: dict[str, Any], at: datetime, how: str) -> dict[str, Any]:
    """What the remaining parcel keeps about a parcel merged into it (shown on its card and detail page)."""
    return {"id": src["id"], "title": title(src), "tracking": list(src.get("tracking") or []),
            "carrier": rules().carriers[src["carrier"]][0] if src.get("carrier") in rules().carriers else None,
            "at": _iso(at), "how": how}


def backfill_merges(store: dict[str, Any]) -> int:
    """Merge records for parcels merged before they were kept: rebuilt from the merged parcel, still in the store."""
    n = 0
    for p in store["parcels"].values():
        for k in ("detail_at", "detail_ok_at"):         # left by the 17TRACK detail lookups (removed 2026-11-11)
            (p.get("t17") or {}).pop(k, None)
        have = {m["id"] for m in p.get("merges") or []}
        for sid in p.get("aliases") or []:
            src = store["parcels"].get(sid)
            if sid in have or not src or src.get("merged_into") != p["id"]:
                continue
            how = ("order" if not src["tracking"] and src.get("order") and src.get("order") == p.get("order")
                   else "last_mile" if src["tracking"] and src.get("carrier") and not src.get("merchant") else "manual")
            p.setdefault("merges", []).append(merge_record(src, _dt(src.get("updated")) or _dt(p["updated"]), how))
            n += 1
    return n


def merge(store: dict[str, Any], source_id: str, target_id: str, now: datetime, how: str = "manual") -> dict:
    src, dst = store["parcels"][source_id], store["parcels"][target_id]
    dst.setdefault("merges", []).append(merge_record(src, now, how))
    dst["merges"] += [m for m in src.get("merges") or [] if m["id"] not in {x["id"] for x in dst["merges"]}]
    for t in src["tracking"]:
        if not any(same_tracking(t, x) for x in dst["tracking"]):
            dst["tracking"].append(t)
    for key in ("merchant", "item", "order", "carrier", "eta_date", "eta_window", "order_url", "carrier_url",
                "shop_order_url", "shop_url"):
        if not dst.get(key) and src.get(key):
            dst[key] = src[key]
    if src.get("status"):
        set_status(dst, src["status"], _dt(src["status_at"]) or now, src.get("status_source") or "email")
    dst["shipments"] = [*(dst.get("shipments") or []), *[x for x in src.get("shipments") or [] if x not in (dst.get("shipments") or [])]]
    dst["emails"] += [e for e in src["emails"] if e not in dst["emails"]]
    dst["lines"] = merge_lines(dst.get("lines"), src.get("lines"))
    if src.get("undelivered"):
        dst["undelivered"] = list(dict.fromkeys([*(dst.get("undelivered") or []), *src["undelivered"]]))
    dst["aliases"] = sorted({*dst.get("aliases", []), src["id"], *src.get("aliases", [])})
    dst["possible_duplicate_of"] = None
    src.update(merged_into=target_id, updated=_iso(now))
    dst["updated"] = _iso(now)
    return dst


def is_export_number(number: str) -> bool:
    """Not a number of a UK carrier we know (Royal Mail, Evri, InPost, Amazon...): an export carrier's (4PX...)."""
    pats = [p for k, ps in rules().tracking.items() if k is not None for p in ps]
    return not any(re.fullmatch(p.replace(r"\b", ""), number) for p in pats)


ORPHAN_DAYS = timedelta(days=21)      # a shop-less carrier parcel is looked into for this long
EXPORT_BEFORE = timedelta(days=30)    # the export parcel shipped at most this long before the carrier's first email


def first_seen(p: dict[str, Any]) -> datetime:
    """When the parcel's first email was sent (a forward made days later keeps the original date), else created."""
    dates = [d for d in (_dt(e.get("date")) for e in p.get("emails") or []) if d]
    return min(dates) if dates else _dt(p["created"])


def orphans(store: dict[str, Any], now: datetime) -> list[dict]:
    """Carrier parcels whose emails name no shop and no order (Evri: "the sender has your parcel"), not delivered, seen
    in the last ORPHAN_DAYS: probably the last leg of a parcel the shop shipped with an export carrier."""
    return [p for p in store["parcels"].values() if active(p) and p["tracking"] and p.get("carrier") in rules().carriers
            and p["carrier"] != "amazon" and not p.get("merchant") and not p.get("order")
            and p.get("status") not in ("delivered", "pickup") and now - first_seen(p) <= ORPHAN_DAYS]


def export_candidates(store: dict[str, Any], now: datetime) -> list[dict]:
    """Export parcels (number of no UK carrier, no carrier of ours, not delivered) that may be an orphan's first leg:
    shipped before the orphan's first email and at most EXPORT_BEFORE earlier. Only these are looked up on Ship24
    (free plan: 10 parcels a month), and only while such an orphan exists."""
    out: list[dict] = []
    for o in orphans(store, now):
        seen = first_seen(o)
        for p in store["parcels"].values():
            if (p is not o and p not in out and active(p) and p["tracking"] and not p.get("carrier")
                    and p.get("status") not in ("delivered", "pickup") and is_export_number(p["tracking"][0])
                    and seen - EXPORT_BEFORE <= first_seen(p) <= seen + timedelta(days=1)):
                out.append(p)
    return out


def last_mile_links(store: dict[str, Any], rows: list[dict]) -> list[tuple[str, str]]:
    """(source id, target id) pairs: one parcel's tracking number appears in another parcel's Ship24 record.

    When an export carrier hands a parcel to a local one (Nov 2026: 4PX -> Evri), Ship24 links both numbers on the
    shipment. `rows` = [{"number": looked-up number, "detail": raw answer}]; the answer is searched whole for the other
    parcels' numbers (10+ characters, exact), so its field names don't matter. The parcel with the shop's details
    (merchant / order) is kept and the other merged into it."""
    act = [p for p in store["parcels"].values() if active(p) and p["tracking"]]
    out: list[tuple[str, str]] = []
    for row in rows:
        own = normalise_tracking(str(row.get("number") or ""))
        a = next((p for p in act if own and own in p["tracking"]), None)
        if not a:
            continue
        hay = " ".join(str(v) for k, v in row.items() if k != "number").upper()
        for b in act:
            if b is a or any(b["id"] in pair for pair in out):
                continue
            if any(len(t) >= 10 and re.search(r"(?<![A-Z0-9])" + re.escape(t) + r"(?![A-Z0-9])", hay) for t in b["tracking"]):
                keep_a = bool(a.get("merchant") or a.get("order")) or not (b.get("merchant") or b.get("order"))
                out.append((b["id"], a["id"]) if keep_a else (a["id"], b["id"]))
    return out


PAIR_WINDOW = timedelta(hours=36)    # a shop's "shipped" email and a shop-less carrier's first email this close: one parcel
NAME_WINDOW = timedelta(days=7)      # ...and a carrier email naming the same shop
ORDER_WINDOW = timedelta(days=14)    # an order not yet shipped and the first email of a carrier naming that shop
SHIPPED = ("shipped", "in_transit", "out_for_delivery")


def _untracked_shipped(p: dict[str, Any]) -> bool:
    """A shop's parcel that its emails say has shipped, without a tracking number (Montblanc via Global-e, Dec 2026:
    "your order has been shipped" with only Global-e's own order number; DHL Express emailed the waybill alone)."""
    return (active(p) and not p["tracking"] and bool(p.get("merchant")) and p.get("carrier") in (None, "")
            and norm_name(p.get("merchant")) != "amazon" and p.get("status") in SHIPPED and bool(p.get("status_at")))


def _untracked_ordered(p: dict[str, Any]) -> bool:
    """A shop's order that no email has called shipped yet, without a tracking number: the carrier may write first
    (Diptyque, Dec 2026: DPD's "we're expecting your DIPTYQUE PARIS parcel" came before any shipping email)."""
    return (active(p) and not p["tracking"] and bool(p.get("merchant")) and p.get("carrier") in (None, "")
            and norm_name(p.get("merchant")) != "amazon" and p.get("status") == "ordered" and bool(p.get("status_at")))


def same_shop(a: str | None, b: str | None) -> bool:
    """The same shop under two spellings: equal once normalised, or one name is the other's first word(s)
    ("Diptyque" / "DIPTYQUE PARIS"). A short first word alone ("The", "Mr") is not enough."""
    na, nb = norm_name(a), norm_name(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    wa, wb = re.findall(r"[a-z0-9]+", (a or "").lower()), re.findall(r"[a-z0-9]+", (b or "").lower())
    short, long_ = sorted((wa, wb), key=len)
    return len(short) < len(long_) and long_[:len(short)] == short and len("".join(short)) >= 5


def _carrier_leg(p: dict[str, Any], now: datetime) -> bool:
    """A carrier's parcel that no shop email has claimed: a number, no order number, not delivered, recent."""
    return (active(p) and bool(p["tracking"]) and p.get("carrier") in rules().carriers and p["carrier"] != "amazon"
            and not p.get("order") and p.get("status") not in ("delivered", "pickup") and now - first_seen(p) <= ORPHAN_DAYS)


def timing_pairs(store: dict[str, Any], now: datetime) -> list[tuple[str, str, str]]:
    """(carrier parcel id, shop parcel id, how): a carrier's parcel without an order number (model._carrier_leg) and a
    shop's shipped parcel without a tracking number (Montblanc via Global-e and DHL Express, Dec 2026):
    - "shop": the carrier's emails name the same shop (DHL's later email: "MONTBLANC", see same_shop) and its first
      email is within NAME_WINDOW of the shop's "shipped" email, or within ORDER_WINDOW after an order no email has
      called shipped yet (DPD wrote before Diptyque did);
    - "timing": the carrier's emails name no shop, and its first email is within PAIR_WINDOW of the "shipped" email.
    Only a pair where each is the other's ONLY candidate: two of either side and nothing is joined. The shop's parcel
    is kept (it has the shop, order and items) and gets the carrier's number."""
    shops = [p for p in store["parcels"].values() if _untracked_shipped(p)]
    ordered = [p for p in store["parcels"].values() if _untracked_ordered(p)]
    cands: dict[str, list[tuple[str, str]]] = {}
    for c in (p for p in store["parcels"].values() if _carrier_leg(p, now)):
        name, seen = c.get("merchant"), first_seen(c)
        cands[c["id"]] = [(s["id"], "shop" if norm_name(name) else "timing") for s in shops
                          if (same_shop(name, s["merchant"]) and abs(seen - _dt(s["status_at"])) <= NAME_WINDOW)
                          or (not norm_name(name) and abs(seen - _dt(s["status_at"])) <= PAIR_WINDOW)]
        # an order not yet called shipped: only a carrier email naming that shop, after the order, within ORDER_WINDOW
        cands[c["id"]] += [(s["id"], "shop") for s in ordered if same_shop(name, s["merchant"])
                           and timedelta(hours=-1) <= seen - _dt(s["status_at"]) <= ORDER_WINDOW]
    out = []
    for cid, found in cands.items():
        if len(found) == 1 and sum(found[0][0] in [x for x, _ in other] for other in cands.values()) == 1:
            out.append((cid, *found[0]))
    return out


NO_TRACKING_REASON = "No tracking number: look it up in the shop"
# a shop email may call a parcel "in transit" ("has been sent") before any carrier has a number for us
SHOP_STATUSES = (None, "ordered", *SHIPPED)


def needs_tracking(p: dict[str, Any]) -> bool:
    """The user may add a number: none yet, not delivered or received. (Amazon's own deliveries have none to add.)"""
    return (active(p) and not p["tracking"] and p.get("status") not in ("delivered",) and p.get("carrier") != "amazon"
            and norm_name(p.get("merchant")) != "amazon")


def shop_check_due(p: dict[str, Any], now: datetime, start: float, every: float, stop: float) -> str | None:
    """"check" (open the shop's order page now), "give_up" (too old, flag it) or None. Each parcel ends once: found,
    unreadable or given up."""
    state = p.get("shop_check") or {}
    if state.get("done") or not p.get("shop_order_url") or not needs_tracking(p) or p.get("status") not in SHOP_STATUSES:
        return None
    age = now - first_seen(p)
    last = _dt(state.get("at"))
    if last is None and p.get("status") in SHIPPED:     # shipped without a number: look right away
        return "check"
    if age < timedelta(days=start):
        return None
    if last is None:                      # at least one check, even when the order is already old
        return "check"
    if age >= timedelta(days=stop):
        return "give_up"
    return "check" if now - last >= timedelta(days=every) else None


def shop_check_result(p: dict[str, Any], outcome: str, reason: str, now: datetime, done: bool, flag: bool = True) -> bool:
    """Record a check. True when the parcel was flagged (the end of the checks without a number; never when `flag` is
    False: another shop's tracking page that can't be read is no reason to ask the user)."""
    state = p.get("shop_check") or {}
    p["shop_check"] = {"at": _iso(now), "tries": state.get("tries", 0) + 1, "outcome": outcome, "reason": reason[:60],
                       "done": done}
    p["updated"] = _iso(now)
    if not done or not flag or outcome == "found" or p.get("flagged"):
        return False
    p.update(flagged=True, flag_reason=NO_TRACKING_REASON)
    return True


def add_tracking(store: dict[str, Any], p: dict[str, Any], number: str, now: datetime, source: str) -> None:
    """Attach a (tidied) number to a parcel that has none; ValueError when it belongs to another parcel."""
    if not needs_tracking(p):
        raise ValueError("This parcel already has a tracking number, or is delivered")
    if any(same_tracking(number, t) for o in store["parcels"].values() if o is not p and not o.get("merged_into")
           for t in o["tracking"]):
        raise ValueError("That tracking number belongs to another parcel")
    p["tracking"].append(number)
    if p.get("flagged") and p.get("flag_reason") == NO_TRACKING_REASON:
        p.update(flagged=False, flag_reason=None, flag_cleared_at=_iso(now))
    p["shop_check"] = {**(p.get("shop_check") or {}), "done": True}
    p["updated"] = _iso(now)
    set_status(p, "shipped", now, source)


def status_rank(p: dict[str, Any], today: date | None = None) -> int:
    """Follow up, delivered (to confirm), out for delivery, ready to collect, in transit, shipping soon, ordered."""
    if p.get("flagged"):
        return 0
    if p.get("status") == "delivered" or p.get("received_at"):
        return 1
    if today and out_today(p, today):
        return 2
    return {"pickup": 3, "in_transit": 4, "shipped": 5}.get(p.get("status") or "", 6)


def sort_key(p: dict[str, Any], today: date | None = None) -> tuple:
    """By status (status_rank), then by ETA (unknown last), then newest."""
    return (status_rank(p, today), p.get("eta_date") or "9999", -(_dt(p["created"]).timestamp()))


def eta_text(p: dict[str, Any], today: date) -> str:
    if p.get("status") == "delivered":
        d = _dt(p.get("delivered_at"))
        return "Delivered " + (_day(d.date(), today) if d else "")
    if not p.get("eta_date"):
        return "No date yet"
    text = _day(date.fromisoformat(p["eta_date"]), today)
    return f"{text} {p['eta_window']}" if p.get("eta_window") else text


def _day(d: date, today: date) -> str:
    delta = (d - today).days
    if delta == 0:
        return "Today"
    if delta == 1:
        return "Tomorrow"
    if delta == -1:
        return "Yesterday"
    if 1 < delta < 7:
        return d.strftime("%a")
    return d.strftime("%a %d %b")


SENDS_OUT_FOR_DELIVERY = {"amazon"}   # carriers whose "out for delivery" email always comes on the day


def _out_said_on(p: dict[str, Any], today: date) -> bool:
    """An "out for delivery" is for the day it was sent: still undelivered days later (Amazon "Delayed, new date"),
    it isn't out today (Dec 2026: it switched the lobby auto-open on each morning). The hour of grace keeps a
    just-after-midnight BST time on its own day; no time known counts."""
    at = _dt(p.get("status_at"))
    return at is None or (at + timedelta(hours=1)).date() >= today


def out_today(p: dict[str, Any], today: date) -> bool:
    """Out for delivery: the carrier said so, or the parcel is with the carrier and due today. Royal Mail sends the
    date and time slot the day before and often no "out for delivery" email on the day. A label that is only created
    ("shipped") counts only when the email gave a time slot, which comes from the carrier. Carriers that always email
    on the day (Amazon) are never inferred: their "Dispatched ... arriving today" is not out for delivery (Nov 2026)."""
    if closed(p) or p.get("problem"):
        return p.get("status") == "out_for_delivery" and not closed(p) and _out_said_on(p, today)
    if p.get("status") == "out_for_delivery":
        return _out_said_on(p, today)
    if p.get("carrier") in SENDS_OUT_FOR_DELIVERY:
        return False
    return (p.get("eta_date") == today.isoformat()
            and (p.get("status") == "in_transit" or (p.get("status") == "shipped" and bool(p.get("eta_window")))))


def status_text(p: dict[str, Any], today: date | None = None) -> str:
    if p.get("cancelled_at") and not p.get("received_at"):
        return "Undeliverable, refunded" if p.get("undeliverable") else "Cancelled"
    if p.get("received_at"):
        return "Received"
    if p.get("problem") and p.get("status") != "delivered":
        return p["problem"]
    if today and out_today(p, today):
        return STATUS_TEXT["out_for_delivery"]
    return STATUS_TEXT.get(p.get("status") or "", "Waiting for news")


def view(p: dict[str, Any], today: date) -> dict[str, Any]:
    """Flat dict for sensors, dashboards."""
    carrier = rules().carriers[p["carrier"]][0] if p.get("carrier") in rules().carriers else None
    live = bool(p["t17"].get("status")) and p["t17"]["status"].lower() != "not found"
    number = main_number(p)
    # the carrier's code and page only for a number in its format: a merged parcel's export number (4PX) is not Evri's
    own = p.get("carrier") if p.get("carrier") == "amazon" or (number and fits_carrier(p.get("carrier"), number)) else None
    amazon = p.get("carrier") == "amazon" or (number or "").startswith("TBA")
    return {"parcel_id": p["id"], "title": title(p), "eta": eta_text(p, today), "status": status_text(p, today),
            "carrier": carrier, "tracking": number, "live": live,
            "last_event": (p["t17"].get("info") or "")[:120] if live else None,
            "updated": p.get("t17", {}).get("at") if live else (p["emails"][-1]["date"] if p["emails"] else p["updated"]),
            "url": tracking_url(own, number) if number else None,
            "order": p.get("order"), "merchant": p.get("merchant"), "location": p["t17"].get("location") if live else None,
            "order_url": p.get("order_url") or p.get("shop_order_url") or order_page(p.get("merchant") or ("Amazon" if amazon else None), p.get("order")),
            # a built address first: the email's link is usually a mail-tracking redirect, which hides the destination
            "carrier_url": carrier_page(own, number) or (p.get("carrier_url") if own == p.get("carrier") else None),
            "t17_url": tracking_url(own, number) if number and not amazon else None,
            "emails": [{"date": e.get("date"), "subject": (e.get("subject") or "")[:90], "note": e.get("note")}
                       for e in p["emails"][-6:]],
            "shop_url": p.get("shop_url"), "needs_tracking": needs_tracking(p),
            "flagged": bool(p.get("flagged")), "flag_reason": p.get("flag_reason"),
            "tracking_numbers": list(p["tracking"]),
            # parcels merged into this one: "Evri parcel (H09XYZ0000000042) · 11 Nov · same parcel on Ship24"
            "merged": [" · ".join(x for x in (m["title"] + (f" ({m['tracking'][0]})" if m.get("tracking") else ""),
                                              _dt(m["at"]).strftime("%d %b"), MERGE_HOW.get(m.get("how"), m.get("how")))
                                  if x) for m in p.get("merges") or []],
            # for the card's status line, for two days after a merge
            "merged_recent": next((f"Merged with {m['title']}" + (f" ({m['tracking'][0]})" if m.get("tracking") else "")
                                   for m in reversed(p.get("merges") or []) if (today - _dt(m["at"]).date()).days < 2), None),
            "delivered": p.get("status") == "delivered", "received": bool(p.get("received_at")), "cancelled": bool(p.get("cancelled_at")),
            "details_pending": bool(p.get("details_pending")), "possible_duplicate_of": p.get("possible_duplicate_of"),
            "ship_to": p.get("ship_to"), "elsewhere": bool(p.get("elsewhere")),
            "line": " · ".join(x for x in (eta_text(p, today), carrier, status_text(p, today),
                                           f"to {p.get('ship_to')}" if p.get("elsewhere") else None) if x)}


# ---- one-time repair: an Amazon order shipped as several packages that the old matching made one parcel -----------
def needs_shipment_check(p: dict[str, Any]) -> bool:
    """An active Amazon parcel not yet looked at for several packages. A parcel the user marked received or merged by
    hand is left alone: they have already decided what it is."""
    amazon = p.get("carrier") == "amazon" or norm_name(p.get("merchant")).startswith("amazon")
    return (amazon and active(p) and not p.get("shipments_checked") and not p.get("manual") and bool(p.get("emails"))
            and not any(m.get("how") == "manual" for m in p.get("merges") or []))


def split_by_shipment(store: dict[str, Any], p: dict[str, Any], items: list[tuple[Extraction, dict[str, Any], str]],
                      now: datetime) -> list[dict[str, Any]]:
    """Give each package (shipmentId) of the parcel `p` its own parcel. `items` = (extraction, email meta, stage) for
    EVERY email of `p`. With one package (or none) the parcel only records it. Otherwise `p` is emptied and the emails
    are replayed oldest first through apply_extraction: the order confirmation and the first package land in `p` (so `p`
    keeps its id for the package dispatched first), each later package gets a parcel of its own. Events are dropped:
    nothing here is news. Returns the parcels, `p` first."""
    ids = list(dict.fromkeys(ex.shipment for ex, _, _ in items if ex.shipment))
    p["shipments_checked"] = True
    if len(ids) < 2:
        p["shipments"] = ids or list(p.get("shipments") or [])
        known = {i.upper() for ex, _, _ in items for i in ex.shipment_ids}
        p["tracking"] = [t for t in p["tracking"] if t.upper() not in known]
        return [p]
    p.update(tracking=[], shipments=[], emails=[], lines=[], status=None, status_at=None, status_source=None,
             delivered_at=None, reopened_at=None, eta_date=None, eta_window=None, eta_at=None, problem=None,
             problem_at=None, order_url=None, carrier_url=None, shop_order_url=None, shop_url=None)
    out = [p]
    for ex, meta, stage in sorted(items, key=lambda i: i[0].sent_at or _dt(i[1].get("date")) or now):
        q, _ = apply_extraction(store, ex, meta, now, stage)
        if q is None:
            continue
        q["shipments_checked"] = True
        if q not in out:
            out.append(q)
        rec = store.get("emails", {}).get(meta["key"])
        if rec is not None:
            rec["parcel"] = q["id"]
    return out
