"""Returns: goods you send back (Amazon "Your return of ..." / "Your refund for ..." emails). No Home Assistant imports.

`parse_return` reads one email with the `returns:` rules; `apply_return` creates / closes returns in the store
(`store["returns"]`, id -> dict). The country-specific patterns live in rules.yaml.
"""
from __future__ import annotations

import html
import re
import secrets
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

from .parser import _original_date, _original_sender
from .rules import Rules

KEEP_DONE = timedelta(days=7)        # refunded returns are kept this long
KEEP_PENDING = timedelta(days=60)     # a refund with no return yet, or a dropped-off return with no refund yet, waits this long
URGENT_DAYS = 14                      # open and less than this many days to the deadline = urgent
OPEN, RETURNED, REFUNDED = "open", "returned", "refunded"
STEPS = {OPEN: (1, "Initiated"), RETURNED: (2, "Dropped off"), REFUNDED: (3, "Refunded")}


def _iso(d: datetime | date | None) -> str | None:
    return d.isoformat() if d else None


def _first(patterns, text: str, group: int = 1) -> str | None:
    for rx in patterns:
        m = rx.search(text)
        if m:
            return ((m.group(group) if m.re.groups >= group else "") or "").strip() or None
    return None


def _clean_item(name: str | None) -> str | None:
    """Drop the cut-off marks Amazon adds to long names: "Name...", "Name,...", "Name …", a final full stop."""
    return re.sub(r"(?:[\s,;:]*(?:\.{2,}|…|\.))+$", "", name).strip() or None if name else None


def _item_from_subject(patterns, subject: str) -> str | None:
    return _clean_item(_first(patterns, subject.strip()))


def _month_day(rules: Rules, patterns, text: str, sent_at: datetime) -> str | None:
    """A date naming no year: take the year that puts it between a week before the email and 200 days after."""
    months = [m[:3].lower() for m in rules.months]
    sent = sent_at.date()
    for rx in patterns:
        m = rx.search(text)
        if not m or m.group("month")[:3].lower() not in months:
            continue
        month, day = months.index(m.group("month")[:3].lower()) + 1, int(m.group("day"))
        for year in (sent.year - 1, sent.year, sent.year + 1):
            try:
                d = date(year, month, day)
            except ValueError:          # 29 February: try the next year
                continue
            if sent - timedelta(days=7) <= d <= sent + timedelta(days=200):
                return d.isoformat()
    return None


def _deadline(rules: Rules, text: str, sent_at: datetime) -> str | None:
    return _month_day(rules, rules.returns.deadline, text, sent_at)


def _unwrap(url: str) -> str:
    """The real link behind a click-tracking redirect (Amazon wraps every link as /gp/r.html?...&U=<link>)."""
    if "/gp/r.html" in url or "/gp/f.html" in url:
        target = parse_qs(urlparse(url).query).get("U")
        if target and target[0].startswith("http"):
            return target[0]
    return url


def _unwrapped_lines(text: str) -> str:
    """Join lines a forward wrapped at ~76 (a 60-78 character line not ending in a full stop), for one-line fields."""
    out: list[str] = []
    for line in re.split(r"\r?\n", text):
        prev = out[-1].rstrip() if out else ""
        if prev and 60 <= len(prev) <= 78 and not prev.endswith(".") and line.strip():
            out[-1] = prev + " " + line.strip()
        else:
            out.append(line)
    return "\n".join(out)


def parse_return(subject: str, sender: str, text: str, links: list[tuple[str, str]], images: list[str],
                 sent_at: datetime, rules: Rules) -> dict[str, Any] | None:
    """A request {"kind": "request", order, asin, item, deadline, location, refund, qr_url, product_image_url,
    return_code_url}, a drop-off {"kind": "dropoff", order, asin, item, refund, refund_by (+ product_image_url,
    return_code_url)}, a refund {"kind": "refund", order, asin, item, refund}, a refund for a parcel the carrier sent back
    {"kind": "undelivered", order, items, refund} or None (not a return email)."""
    rr = rules.returns
    subject = rules.forward_prefix.sub("", subject or "", count=1)
    if not any(s in (sender or "").lower() for s in rr.senders):
        # A manual forward (e.g. an older return mail sent on to the delivery inbox by hand): read the quoted header.
        original, fwd_subject = _original_sender(sender, text or "")
        if original == sender or not any(s in original.lower() for s in rr.senders):
            return None
        subject = fwd_subject or subject
        sent_at = _original_date(text or "", sent_at) or sent_at
    is_dropoff = any(rx.search(subject.strip()) for rx in rr.dropoff_subject)
    is_request = not is_dropoff and any(rx.search(subject.strip()) for rx in rr.request_subject)
    is_refund = not (is_dropoff or is_request) and any(rx.search(subject.strip()) for rx in rr.refund_subject)
    if not (is_dropoff or is_request or is_refund):
        return None
    order = _first(rr.order, text) or _first(rr.order, subject)
    links = [(_unwrap(u), label) for u, label in links]
    asin, link_text = None, None
    # the first product link gives the ASIN; the name is the first product link WITH text (the photo is a link too)
    for url, label in links:
        m = next((m for rx in rr.item_link if (m := rx.search(url))), None)
        if m:
            asin = asin or m.group(1)
            if label and label.strip():
                link_text = _clean_item(label.strip())
                break
    item = _item_from_subject(rr.dropoff_subject if is_dropoff else rr.request_subject if is_request else rr.refund_subject,
                              subject) or link_text
    refund = _first(rr.refund_amount, text)
    if refund:
        refund = re.sub(r"\s+", "", refund) if refund[0] in "£$€" else refund
    if is_dropoff:
        if not order:
            return None
        return {"kind": "dropoff", "order": order, "asin": asin, "item": item, "refund": refund,
                "refund_by": _month_day(rules, rr.refund_by, text, sent_at),
                "product_image_url": next((u for u in images if any(rx.search(u) for rx in rr.product_image)), None),
                "return_code_url": next((u for rx in rr.return_code_link for u, _ in links if rx.search(u)), None)}
    if is_refund and any(rx.search(text or "") for rx in rr.undelivered_text):
        names = [_clean_item(label.strip()) for url, label in links
                 if label and label.strip() and any(rx.search(url) for rx in rr.item_link)]
        return {"kind": "undelivered", "order": order, "refund": refund,
                "items": list(dict.fromkeys(n for n in names if n)) or ([item] if item else [])}
    if is_refund:
        return {"kind": "refund", "order": order, "asin": asin, "item": item, "refund": refund}
    if not order:
        return None
    return {"kind": "request", "order": order, "asin": asin, "item": item,
            "deadline": _deadline(rules, text, sent_at), "location": _first(rr.location, _unwrapped_lines(text)), "refund": refund,
            "qr_url": next((u for u in images if any(rx.search(u) for rx in rr.qr_image)), None),
            "product_image_url": next((u for u in images if any(rx.search(u) for rx in rr.product_image)), None),
            # Patterns in order of preference (the "Return Code" link itself, then any page of the return).
            "return_code_url": next((u for rx in rr.return_code_link for u, _ in links if rx.search(u)), None)}


# ---------------------------------------------------------------- store
def product_pages(rules: Rules, asin: str | None) -> list[str]:
    """The item's web pages to look for a photo in (only for a well-formed product id)."""
    if not asin or not re.fullmatch(r"[A-Z0-9]{10}", asin):
        return []
    return [t.replace("{asin}", asin) for t in rules.returns.product_page]


def image_from_product_page(rules: Rules, page: str) -> str | None:
    """The item's photo URL in its web page: the first product_page_image match that is also a product_image."""
    rr = rules.returns
    for rx in rr.product_page_image:
        for m in rx.finditer(page):
            url = html.unescape(m.group(1)).strip()
            if any(p.search(url) for p in rr.product_image):
                return url
    return None


def returns_of(store: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The returns (read only: a store without the key stays without it, which triggers the first-run backfill)."""
    return store.get("returns") or {}


def new_return(now: datetime) -> dict[str, Any]:
    return {"id": secrets.token_hex(4), "merchant": "Amazon", "item": None, "order": None, "asin": None,
            "deadline": None, "location": None, "refund": None, "qr_url": None, "product_image_url": None,
            "return_code_url": None, "qr_file": None, "status": OPEN, "created": _iso(now), "updated": _iso(now),
            "returned_at": None, "refunded_at": None, "refund_by": None, "emails": []}


def _same(r: dict, parsed: dict) -> bool:
    if r.get("order") != parsed.get("order"):
        return False
    if r.get("asin") and parsed.get("asin"):
        return r["asin"] == parsed["asin"]
    return r.get("item") == parsed.get("item")


def _take_pending(pending: dict, r: dict) -> dict | None:
    """Remove and return a refund that arrived before the return (same order, compatible item)."""
    early = next((k for k, v in pending.items() if v["order"] == r["order"]
                  and (v["asin"] == r.get("asin") or not (v["asin"] and r.get("asin")))), None)
    return pending.pop(early) if early else None


def _match(rets: dict, parsed: dict, refunded: bool) -> dict | None:
    """The return of the parsed email's order: the same item (asin) first, else the only one with that order."""
    live = [r for r in rets.values() if (r["status"] == REFUNDED) == refunded and r.get("order") == parsed.get("order")]
    match = next((r for r in live if parsed.get("asin") and r.get("asin") == parsed["asin"]), None)
    if match is None and len(live) == 1 and not (parsed.get("asin") and live[0].get("asin") and parsed["asin"] != live[0]["asin"]):
        match = live[0]
    return match


def apply_return(store: dict[str, Any], parsed: dict[str, Any], email_key: str, now: datetime,
                 announce: bool = True) -> list[tuple[str, dict]]:
    """Apply one parsed email. Returns events [(return_new | return_returned | return_refunded, return)]. The return an
    email created or updated is `store["returns"][...]` with `email_key` in its emails (see `find_by_email`).
    A refund that matches no return still gives return_refunded (Amazon does not always send a request email), with a
    return that is not stored; `announce=False` (old mail) keeps that one quiet."""
    rets = store.setdefault("returns", {})
    if any(email_key in r["emails"] for r in rets.values()):
        return []                                       # this email was applied already
    pending = store.setdefault("returns_refunds_pending", {})
    for k in [k for k, v in pending.items() if now - datetime.fromisoformat(v["at"]) > KEEP_PENDING]:
        del pending[k]
    if parsed["kind"] == "request":
        r = next((r for r in rets.values() if _same(r, parsed)), None)     # any status: a resent email is no new return
        created = r is None
        if created:
            r = new_return(now)
            rets[r["id"]] = r
        elif r["status"] == REFUNDED:
            r["emails"].append(email_key)
            return []
        for k in ("item", "order", "asin", "deadline", "location", "refund", "qr_url", "product_image_url", "return_code_url"):
            if parsed.get(k):
                r[k] = parsed[k]
        r["emails"].append(email_key)
        r["updated"] = _iso(now)
        if not created:
            return []
        # a refund that arrived first (or was read first): the return is refunded at once, only return_refunded fires
        # (unless it did when the refund was read)
        v = _take_pending(pending, r)
        if v:
            r.update(status=REFUNDED, refunded_at=v["at"], refund=v.get("refund") or r.get("refund"))
            return [] if v.get("told") else [("return_refunded", r)]
        return [("return_new", r)]
    if parsed["kind"] == "dropoff":
        r = _match(rets, parsed, False) or _match(rets, parsed, True)
        created = r is None
        if created:
            r = new_return(now)
            rets[r["id"]] = r
        if r["status"] == REFUNDED:                 # the refund came first: only keep the email
            r["emails"].append(email_key)
            return []
        for k in ("item", "order", "asin", "refund", "refund_by", "product_image_url", "return_code_url"):
            if parsed.get(k) and not r.get(k):
                r[k] = parsed[k]
        r["emails"].append(email_key)
        r["updated"] = _iso(now)
        if not created and r["status"] != OPEN:
            return []
        r.update(status=RETURNED, returned_at=_iso(now))
        v = _take_pending(pending, r) if created else None
        if v:
            r.update(status=REFUNDED, refunded_at=v["at"], refund=v.get("refund") or r.get("refund"))
            return [] if v.get("told") else [("return_refunded", r)]
        return [("return_returned", r)]
    match = _match(rets, parsed, False)
    if match is None:
        if parsed.get("order"):          # keep it: the request email may be read later
            pending[f"{parsed['order']}|{parsed.get('asin') or ''}"] = {
                "order": parsed["order"], "asin": parsed.get("asin"), "refund": parsed.get("refund"), "at": _iso(now),
                "told": announce}
        if not announce:
            return []
        lone = new_return(now)
        lone.update({k: parsed.get(k) for k in ("order", "asin", "item", "refund")}, status=REFUNDED, refunded_at=_iso(now))
        return [("return_refunded", lone)]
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


def mark_refunded(store: dict[str, Any], rid: str, now: datetime) -> list[tuple[str, dict]]:
    r = returns_of(store).get(rid)
    if r is None:
        raise KeyError(rid)
    if r["status"] == REFUNDED:
        return []
    r.update(status=REFUNDED, refunded_at=_iso(now), updated=_iso(now))
    return [("return_refunded", r)]


def days_left(ret: dict, today: date) -> int | None:
    return (date.fromisoformat(ret["deadline"]) - today).days if ret.get("deadline") else None


def urgent(ret: dict, today: date) -> bool:
    left = days_left(ret, today)
    return ret.get("status") == OPEN and left is not None and left < URGENT_DAYS


def open_returns(store: dict[str, Any], today: date) -> list[dict]:
    """Open returns, soonest deadline first (no deadline last)."""
    return sorted((r for r in returns_of(store).values() if r["status"] == OPEN),
                  key=lambda r: (r.get("deadline") or "9999-12-31", r["created"]))


def _at(r: dict, key: str) -> datetime:
    return datetime.fromisoformat(r.get(key) or r["updated"])


def listed_returns(store: dict[str, Any], now: datetime) -> list[dict]:
    """The list: open (soonest deadline first), then dropped off (oldest first). A refunded return leaves the list at
    once (it stays in the store until purge)."""
    rets = list(returns_of(store).values())
    opened = sorted((r for r in rets if r["status"] == OPEN), key=lambda r: (r.get("deadline") or "9999-12-31", r["created"]))
    dropped = sorted((r for r in rets if r["status"] == RETURNED), key=lambda r: _at(r, "returned_at"))
    return opened + dropped


def view(ret: dict, today: date) -> dict[str, Any]:
    left = days_left(ret, today)
    step, text = STEPS.get(ret["status"], (1, "Initiated"))
    return {"id": ret["id"], "item": ret["item"], "merchant": ret["merchant"], "order": ret["order"],
            "deadline": ret["deadline"], "days_left": left, "urgent": urgent(ret, today), "location": ret["location"],
            "refund": ret["refund"], "product_image_url": ret["product_image_url"],
            "return_code_url": ret["return_code_url"], "has_qr": bool(ret.get("qr_file")), "status": ret["status"],
            "step": step, "status_text": text, "returned_at": ret.get("returned_at"),
            "refunded_at": ret.get("refunded_at"), "refund_by": ret.get("refund_by")}


def purge(store: dict[str, Any], now: datetime) -> list[dict]:
    """Drop refunded returns older than KEEP_DONE and dropped-off ones still unrefunded after KEEP_PENDING.
    Returns the removed ones (their QR files go too)."""
    rets = returns_of(store)
    gone = [r for r in rets.values()
            if (r["status"] == REFUNDED and now - _at(r, "refunded_at") > KEEP_DONE)
            or (r["status"] == RETURNED and now - _at(r, "returned_at") > KEEP_PENDING)]
    for r in gone:
        del rets[r["id"]]
    return gone
