"""Returns: goods you send back (Amazon "Your return of ..." / "Your refund for ..." emails). No Home Assistant imports.

`parse_return` reads one email with the `returns:` rules; `apply_return` creates / closes returns in the store
(`store["returns"]`, id -> dict). The country-specific patterns live in rules.yaml.
"""
from __future__ import annotations

import re
import secrets
from datetime import date, datetime, timedelta
from typing import Any

from .rules import Rules

KEEP_DONE = timedelta(days=7)        # returned / refunded returns stay this long
URGENT_DAYS = 14                      # open and less than this many days to the deadline = urgent
OPEN, RETURNED, REFUNDED = "open", "returned", "refunded"


def _iso(d: datetime | date | None) -> str | None:
    return d.isoformat() if d else None


def _first(patterns, text: str, group: int = 1) -> str | None:
    for rx in patterns:
        m = rx.search(text)
        if m:
            return (m.group(group) or "").strip() or None
    return None


def _item_from_subject(patterns, subject: str) -> str | None:
    name = _first(patterns, subject.strip())
    return re.sub(r"(?:\s*(?:\.{2,}|…|\.))+$", "", name).strip() or None if name else None


def _deadline(rules: Rules, text: str, sent_at: datetime) -> str | None:
    months = [m[:3].lower() for m in rules.months]
    for rx in rules.returns.deadline:
        m = rx.search(text)
        if not m or m.group("month")[:3].lower() not in months:
            continue
        month, day = months.index(m.group("month")[:3].lower()) + 1, int(m.group("day"))
        try:
            d = date(sent_at.year, month, day)
            if d < sent_at.date() - timedelta(days=30):
                d = date(sent_at.year + 1, month, day)
        except ValueError:
            continue
        return d.isoformat()
    return None


def parse_return(subject: str, sender: str, text: str, links: list[tuple[str, str]], images: list[str],
                 sent_at: datetime, rules: Rules) -> dict[str, Any] | None:
    """A request {"kind": "request", order, asin, item, deadline, location, refund, qr_url, product_image_url,
    return_code_url}, a refund {"kind": "refund", order, asin, item, refund} or None (not a return email)."""
    rr = rules.returns
    if not any(s in (sender or "").lower() for s in rr.senders):
        return None
    subject = subject or ""
    is_request = any(rx.search(subject.strip()) for rx in rr.request_subject)
    is_refund = not is_request and any(rx.search(subject.strip()) for rx in rr.refund_subject)
    if not (is_request or is_refund):
        return None
    order = _first(rr.order, text) or _first(rr.order, subject)
    asin, link_text = None, None
    for url, label in links:
        m = next((m for rx in rr.item_link if (m := rx.search(url))), None)
        if m:
            asin, link_text = m.group(1), label or None
            break
    item = _item_from_subject(rr.request_subject if is_request else rr.refund_subject, subject) or link_text
    refund = _first(rr.refund_amount, text)
    if refund:
        refund = re.sub(r"\s+", "", refund) if refund[0] in "£$€" else refund
    if is_refund:
        return {"kind": "refund", "order": order, "asin": asin, "item": item, "refund": refund}
    if not order:
        return None
    return {"kind": "request", "order": order, "asin": asin, "item": item,
            "deadline": _deadline(rules, text, sent_at), "location": _first(rr.location, text), "refund": refund,
            "qr_url": next((u for u in images if any(rx.search(u) for rx in rr.qr_image)), None),
            "product_image_url": next((u for u in images if any(rx.search(u) for rx in rr.product_image)), None),
            "return_code_url": next((u for u, _ in links if any(rx.search(u) for rx in rr.return_code_link)), None)}


# ---------------------------------------------------------------- store
def returns_of(store: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The returns (read only: a store without the key stays without it, which triggers the first-run backfill)."""
    return store.get("returns") or {}


def new_return(now: datetime) -> dict[str, Any]:
    return {"id": secrets.token_hex(4), "merchant": "Amazon", "item": None, "order": None, "asin": None,
            "deadline": None, "location": None, "refund": None, "qr_url": None, "product_image_url": None,
            "return_code_url": None, "qr_file": None, "status": OPEN, "created": _iso(now), "updated": _iso(now),
            "returned_at": None, "refunded_at": None, "emails": []}


def _same(r: dict, parsed: dict) -> bool:
    if r.get("order") != parsed.get("order"):
        return False
    if r.get("asin") and parsed.get("asin"):
        return r["asin"] == parsed["asin"]
    return r.get("item") == parsed.get("item")


def apply_return(store: dict[str, Any], parsed: dict[str, Any], email_key: str, now: datetime) -> list[tuple[str, dict]]:
    """Apply one parsed email. Returns events [(return_new | return_refunded, return)]. The return an email created
    or updated is `store["returns"][...]` with `email_key` in its emails (see `find_by_email`)."""
    rets = store.setdefault("returns", {})
    if any(email_key in r["emails"] for r in rets.values()):
        return []                                       # this email was applied already
    if parsed["kind"] == "request":
        r = next((r for r in rets.values() if r["status"] == OPEN and _same(r, parsed)), None)
        created = r is None
        if created:
            r = new_return(now)
            rets[r["id"]] = r
        for k in ("item", "order", "asin", "deadline", "location", "refund", "qr_url", "product_image_url", "return_code_url"):
            if parsed.get(k):
                r[k] = parsed[k]
        r["emails"].append(email_key)
        r["updated"] = _iso(now)
        return [("return_new", r)] if created else []
    live = [r for r in rets.values() if r["status"] != REFUNDED and r.get("order") == parsed.get("order")]
    match = next((r for r in live if parsed.get("asin") and r.get("asin") == parsed["asin"]), None)
    if match is None and len(live) == 1 and not (parsed.get("asin") and live[0].get("asin") and parsed["asin"] != live[0]["asin"]):
        match = live[0]
    if match is None or not parsed.get("order"):
        return []
    match.update(status=REFUNDED, refunded_at=_iso(now), updated=_iso(now), refund=parsed.get("refund") or match.get("refund"))
    match["emails"].append(email_key)
    return [("return_refunded", match)]


def find_by_email(store: dict[str, Any], email_key: str) -> dict | None:
    return next((r for r in returns_of(store).values() if email_key in r["emails"]), None)


def mark_returned(store: dict[str, Any], rid: str, now: datetime) -> list[tuple[str, dict]]:
    r = returns_of(store).get(rid)
    if r is None:
        raise KeyError(rid)
    if r["status"] != OPEN:
        return []
    r.update(status=RETURNED, returned_at=_iso(now), updated=_iso(now))
    return [("return_returned", r)]


def days_left(ret: dict, today: date) -> int | None:
    return (date.fromisoformat(ret["deadline"]) - today).days if ret.get("deadline") else None


def urgent(ret: dict, today: date) -> bool:
    left = days_left(ret, today)
    return ret.get("status") == OPEN and left is not None and left < URGENT_DAYS


def open_returns(store: dict[str, Any], today: date) -> list[dict]:
    """Open returns, soonest deadline first (no deadline last)."""
    return sorted((r for r in returns_of(store).values() if r["status"] == OPEN),
                  key=lambda r: (r.get("deadline") or "9999-12-31", r["created"]))


def view(ret: dict, today: date) -> dict[str, Any]:
    left = days_left(ret, today)
    return {"id": ret["id"], "item": ret["item"], "merchant": ret["merchant"], "order": ret["order"],
            "deadline": ret["deadline"], "days_left": left, "urgent": urgent(ret, today), "location": ret["location"],
            "refund": ret["refund"], "product_image_url": ret["product_image_url"],
            "return_code_url": ret["return_code_url"], "has_qr": bool(ret.get("qr_file")), "status": ret["status"]}


def purge(store: dict[str, Any], now: datetime) -> list[dict]:
    """Drop returned / refunded returns older than KEEP_DONE. Returns the removed ones (their QR files go too)."""
    rets = returns_of(store)
    gone = [r for r in rets.values() if r["status"] != OPEN
            and now - datetime.fromisoformat(r.get("refunded_at") if r["status"] == REFUNDED and r.get("refunded_at")
                                             else r.get("returned_at") or r["updated"]) > KEEP_DONE]
    for r in gone:
        del rets[r["id"]]
    return gone
