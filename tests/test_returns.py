"""Returns: parsing return / refund emails, the store helpers, Mail.images. All data is made up.

Run: .venv/bin/python -m pytest -q
"""
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage

from parcels_core import mailbox as MB
from parcels_core import model as M
from parcels_core import parser as P
from parcels_core import returns as R

UTC = timezone.utc
SENDER = "Amazon.co.uk <return@amazon.co.uk>"
ORDER = "205-1234567-1234567"
QR = ("https://trans-qrcode-images-eu.s3.eu-west-1.amazonaws.com/1234567890.png"
      "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Date=20261125T220932Z&X-Amz-Expires=604800&X-Amz-Signature=abc")
PHOTO = "https://m.media-amazon.com/images/I/41TESTphoto._AC_.jpg"
CODE = "https://www.amazon.co.uk/spr/returns/prep?contractId=c1&rmaId=r1&orderId=" + ORDER + "&ingress=prep_email&ref_=x_return_code"
ITEM_URL = "https://www.amazon.co.uk/gp/product/B0TEST0001?ref_=x_Asin_Title"
SUBJECT = "Your return of Blue Widget with a very long name..."
BODY = f"""Your return request is confirmed.
Drop off your return by Feb 1.
Location: Amazon Counter - Post Office Testville, 1 Example Street, Testville, TE1 1ST.
Click here for Return Code ( {CODE} )
Order #{ORDER}
Refund subtotal £12.99
Total estimated refund* £12.99
Drop off by:
Mon, 1 Feb
Drop-off Location
Post Office - No box or label needed
Blue Widget with a very long name ( {ITEM_URL} )
Quantity: 1 Reason for return: Changed my mind
"""


def t(month=11, day=26, year=2026):
    return datetime(year, month, day, 12, 0, tzinfo=UTC)


def request(**kw):
    args = dict(subject=SUBJECT, sender=SENDER, text=BODY, images=["https://m.media-amazon.com/images/G/01/logo.png", QR, PHOTO],
                sent_at=t())
    args.update(kw)
    links = kw.get("links") or P.find_links(None, args["text"])
    return R.parse_return(args["subject"], args["sender"], args["text"], links, args["images"], args["sent_at"], P.rules())


def refund(subject="Your refund for Blue Widget.", text=None, **kw):
    text = text or f"We've issued your refund.\nOrder #{ORDER}\nTotal refund* £6.50\nBlue Widget ( {ITEM_URL} )\n"
    return R.parse_return(subject, SENDER, text, P.find_links(None, text), [], t(12, 2), P.rules())


def test_parse_request_all_fields():
    r = request()
    assert r == {"kind": "request", "order": ORDER, "asin": "B0TEST0001", "item": "Blue Widget with a very long name",
                 "deadline": "2027-02-01", "location": "Amazon Counter - Post Office Testville, 1 Example Street, Testville, TE1 1ST",
                 "refund": "£12.99", "qr_url": QR, "product_image_url": PHOTO, "return_code_url": CODE}


def test_deadline_year_and_formats():
    assert request(sent_at=t(12, 20))["deadline"] == "2027-02-01"          # December mail, "by Feb 1": next year
    assert request(sent_at=t(1, 10, 2027))["deadline"] == "2027-02-01"
    only_second = BODY.replace("Drop off your return by Feb 1.\n", "")
    assert request(text=only_second)["deadline"] == "2027-02-01"            # "Drop off by:\nMon, 1 Feb"
    assert request(text=BODY.replace("Feb 1.", "Dec 20."))["deadline"] == "2026-12-20"
    assert request(text=only_second.replace("Mon, 1 Feb", "Sunday, 13th December"))["deadline"] == "2026-12-13"
    assert request(text=BODY.replace("Drop off your return by Feb 1.", "").replace("Drop off by:\nMon, 1 Feb", ""))["deadline"] is None


def test_item_falls_back_to_the_link_text():
    r = request(subject="Your return of ...")
    assert r["item"] == "Blue Widget with a very long name"


def test_parse_refund():
    assert refund() == {"kind": "refund", "order": ORDER, "asin": "B0TEST0001", "item": "Blue Widget", "refund": "£6.50"}
    assert refund(subject="Your refund confirmation")["item"] == "Blue Widget"


def test_other_mail_is_not_a_return():
    assert request(sender="Amazon.co.uk <shipment-tracking@amazon.co.uk>") is None
    assert request(subject="Dispatched: 'Blue Widget...'") is None
    assert request(text="Nothing useful here") is None            # a request needs an order number
    assert refund(text="We've issued your refund.")["order"] is None      # parsed, matches nothing later


def _store_with_request(now=None):
    store = M.new_store()
    ev = R.apply_return(store, request(), "<req1>", now or t())
    return store, ev


def test_request_creates_and_dedupes():
    store, ev = _store_with_request()
    [r] = store["returns"].values()
    assert [e[0] for e in ev] == ["return_new"] and ev[0][1] is r
    assert r["status"] == "open" and r["merchant"] == "Amazon" and r["emails"] == ["<req1>"] and len(r["id"]) == 8
    assert R.apply_return(store, request(), "<req1>", t()) == []                 # same email again
    assert R.apply_return(store, request(text=BODY.replace("Feb 1", "Mar 3")), "<req2>", t()) == []   # same order + item: update
    assert len(store["returns"]) == 1 and r["emails"] == ["<req1>", "<req2>"] and r["deadline"] == "2027-03-03"
    other = request(text=BODY.replace("B0TEST0001", "B0TEST0002"))
    assert R.apply_return(store, other, "<req3>", t())[0][0] == "return_new"
    assert len(store["returns"]) == 2


def test_refund_matches_by_order_and_asin_then_order_only():
    store, _ = _store_with_request()
    R.apply_return(store, request(text=BODY.replace("B0TEST0001", "B0TEST0002"), subject="Your return of Red Gadget"), "<req2>", t())
    blue = next(r for r in store["returns"].values() if r["asin"] == "B0TEST0001")
    red = next(r for r in store["returns"].values() if r["asin"] == "B0TEST0002")
    # two returns share the order: no asin in the refund -> ambiguous, nothing changes
    assert R.apply_return(store, refund(text=f"Order #{ORDER}\nTotal refund* £1.00\n"), "<ref0>", t(12, 2)) == []
    ev = R.apply_return(store, refund(), "<ref1>", t(12, 2))
    assert [e[0] for e in ev] == ["return_refunded"] and blue["status"] == "refunded" and red["status"] == "open"
    assert blue["refunded_at"] == t(12, 2).isoformat() and blue["refund"] == "£6.50"
    # one return left for the order: a refund without an item matches it
    ev = R.apply_return(store, refund(text=f"Order #{ORDER}\nTotal refund* £9.00\n"), "<ref2>", t(12, 3))
    assert ev and red["status"] == "refunded" and red["refund"] == "£9.00"


def test_unmatched_refund_is_ignored():
    store, _ = _store_with_request()
    other_order = f"Order #206-7654321-7654321\nTotal refund* £6.50\n"
    assert R.apply_return(store, refund(text=other_order), "<ref>", t(12, 2)) == []
    assert R.apply_return(M.new_store(), refund(), "<ref>", t(12, 2)) == []
    assert next(iter(store["returns"].values()))["status"] == "open"


def test_mark_returned():
    store, _ = _store_with_request()
    rid = next(iter(store["returns"]))
    ev = R.mark_returned(store, rid, t(11, 27))
    assert [e[0] for e in ev] == ["return_returned"]
    r = store["returns"][rid]
    assert r["status"] == "returned" and r["returned_at"] == t(11, 27).isoformat()
    assert R.mark_returned(store, rid, t(11, 28)) == []             # already
    assert R.open_returns(store, date(2026, 11, 27)) == []
    ev = R.apply_return(store, refund(), "<ref>", t(12, 1))          # a refund still closes a returned one
    assert r["status"] == "refunded" and ev


def test_urgent_threshold():
    r = {"status": "open", "deadline": "2026-12-14"}
    assert R.days_left(r, date(2026, 12, 1)) == 13 and R.urgent(r, date(2026, 12, 1))
    assert R.days_left(r, date(2026, 11, 30)) == 14 and not R.urgent(r, date(2026, 11, 30))
    assert R.urgent(r, date(2026, 12, 20))                           # overdue
    assert not R.urgent({**r, "status": "returned"}, date(2026, 12, 1))
    assert not R.urgent({"status": "open", "deadline": None}, date(2026, 12, 1))


def test_open_returns_sorted_by_deadline():
    store = M.new_store()
    for i, d in enumerate(("2027-02-10", "2027-01-05", None)):
        R.apply_return(store, {"kind": "request", "order": f"205-000000{i}-0000000", "asin": None, "item": f"Item {i}",
                               "deadline": d}, f"<{i}>", t())
    assert [r["item"] for r in R.open_returns(store, date(2026, 11, 26))] == ["Item 1", "Item 0", "Item 2"]


def test_purge_after_seven_days():
    store, _ = _store_with_request()
    rid = next(iter(store["returns"]))
    R.mark_returned(store, rid, t(11, 27))
    assert R.purge(store, t(12, 3)) == []
    assert [r["id"] for r in R.purge(store, t(12, 4, 2026) + timedelta(hours=1))] == [rid] and not store["returns"]
    store, _ = _store_with_request()
    R.apply_return(store, refund(), "<ref>", t(12, 1))
    assert R.purge(store, t(12, 7)) == [] and len(R.purge(store, t(12, 9))) == 1
    store, _ = _store_with_request()
    assert R.purge(store, t(12, 30)) == []                           # open returns stay


def test_mail_images_from_a_multipart_email():
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"], msg["Message-ID"] = SENDER, "me@example.com", SUBJECT, "<m1@example.com>"
    msg["Date"] = "Thu, 26 Nov 2026 12:00:00 +0000"
    msg.set_content(BODY)
    msg.add_alternative("<html><body><img src='https://m.media-amazon.com/images/G/01/logo.png'>"
                        f'<IMG alt="qr" SRC="{QR.replace("&", "&amp;")}"><img data-src="https://example.com/x.png">'
                        f'<img width=1 src="{PHOTO}"><img src="{PHOTO}"></body></html>', subtype="html")
    mail = MB.parse(7, msg.as_bytes())
    assert mail.images == ["https://m.media-amazon.com/images/G/01/logo.png", QR, PHOTO]
    assert MB.parse(8, b"Subject: x\n\nplain only").images == []
    assert MB.Mail(1, "k", "s", "f", None, "t").images == []


# ---------------------------------------------------------------- review fixes
LOCATION = "Amazon Counter - Post Office Testville, 1 Example Street, Testville, TE1 1ST"


def test_location_stops_at_the_first_full_stop_or_line_end():
    run_on = f"Location: {LOCATION}. Your refund will be issued after drop-off. Order #{ORDER}\n"
    assert request(text=run_on)["location"] == LOCATION
    assert request(text=BODY.replace("\n", "\r\n"))["location"] == LOCATION
    assert request(text=f"Location: {LOCATION}\r\nOrder #{ORDER}")["location"] == LOCATION
    assert request(text=f"Order #{ORDER}\nLocation: {LOCATION}")["location"] == LOCATION


def test_deadline_year_window():
    only = BODY.replace("Drop off by:\nMon, 1 Feb\n", "")        # just the "Drop off your return by" line
    assert request(sent_at=t(12, 28))["deadline"] == "2027-02-01"          # December mail, February deadline
    assert request(text=only.replace("Feb 1", "Jan 5"), sent_at=t(12, 28))["deadline"] == "2027-01-05"
    assert request(text=only.replace("Feb 1", "Dec 31"), sent_at=t(12, 28))["deadline"] == "2026-12-31"      # same year
    assert request(text=only.replace("Feb 1", "Nov 25"), sent_at=t(11, 26))["deadline"] == "2026-11-25"      # a day of slack
    assert request(text=only.replace("Feb 1", "Oct 1"), sent_at=t(11, 26))["deadline"] is None               # long past
    assert request(text=only.replace("Feb 1", "Aug 1"), sent_at=t(11, 26))["deadline"] is None               # too far ahead
    leap = only.replace("Feb 1", "Feb 29")
    assert request(text=leap, sent_at=t(12, 28))["deadline"] is None                                         # 2027 has none
    assert request(text=leap, sent_at=t(12, 28, 2027))["deadline"] == "2028-02-29"


def test_qr_image_must_be_https_amazonaws():
    fake = ["https://trans-qrcode-images-eu.s3.eu-west-1.amazonaws.com.evil.example/1.png",
            "http://trans-qrcode-images-eu.s3.eu-west-1.amazonaws.com/1.png",
            "https://trans-qrcode-images.evil.example/amazonaws.com/1.png"]
    assert request(images=fake)["qr_url"] is None
    assert request(images=fake + [QR])["qr_url"] == QR


def test_resent_request_after_returned_is_not_a_new_return():
    store, _ = _store_with_request()
    rid = next(iter(store["returns"]))
    R.mark_returned(store, rid, t(11, 27))
    assert R.apply_return(store, request(text=BODY.replace("Feb 1", "Mar 3")), "<resent>", t(11, 28)) == []
    [r] = store["returns"].values()
    assert r["status"] == "returned" and r["deadline"] == "2027-03-03" and r["emails"] == ["<req1>", "<resent>"]
    R.apply_return(store, refund(), "<ref>", t(12, 1))
    assert R.apply_return(store, request(text=BODY.replace("Feb 1", "Mar 9")), "<again>", t(12, 2)) == []
    assert len(store["returns"]) == 1 and r["status"] == "refunded" and r["deadline"] == "2027-03-03"


def test_refund_read_before_its_request_closes_it_on_arrival():
    store = M.new_store()
    assert R.apply_return(store, refund(), "<ref>", t(11, 20)) == []
    assert "returns" not in R.returns_of(store) and len(store["returns_refunds_pending"]) == 1
    ev = R.apply_return(store, request(), "<req>", t(11, 26))
    [r] = store["returns"].values()
    assert [e[0] for e in ev] == ["return_refunded"]                      # no return_new for an already refunded return
    assert r["status"] == "refunded" and r["refund"] == "£6.50" and not store["returns_refunds_pending"]


def test_pending_refund_expires_after_60_days():
    store = M.new_store()
    R.apply_return(store, refund(), "<ref>", t(11, 1))
    ev = R.apply_return(store, request(sent_at=t(2, 1, 2027)), "<req>", t(2, 1, 2027))
    assert [e[0] for e in ev] == ["return_new"] and next(iter(store["returns"].values()))["status"] == "open"
    other = M.new_store()
    R.apply_return(other, refund(text=f"Order #206-7654321-7654321\nTotal refund* £1.00\n"), "<x>", t(11, 1))
    assert R.apply_return(other, request(), "<req>", t(11, 26))[0][0] == "return_new"      # another order


def test_manually_forwarded_request_is_read_from_the_quoted_header():
    """An older return mail forwarded by hand to the delivery inbox: sender = you, the original is quoted."""
    fwd = ("---------- Forwarded message ---------\n"
           "From: Amazon.co.uk <return@amazon.co.uk>\n"
           "Date: Sun, 15 Nov 2026 at 14:32\n"
           "Subject: Your return of Blue Widget...\n"
           "To: <someone@example.com>\n\n" + BODY)
    got = request(subject="Fwd: Your return of Blue Widget...", sender="Someone <someone@example.com>",
                  text=fwd, sent_at=t(12, 1))
    assert got and got["kind"] == "request" and got["order"] == ORDER and got["qr_url"] == QR
    assert got["item"] == "Blue Widget"


def test_forward_of_a_non_return_mail_is_ignored():
    fwd = ("---------- Forwarded message ---------\nFrom: Shop <orders@example.com>\n"
           "Subject: Your return of Blue Widget...\n\n" + BODY)
    assert request(subject="Fwd: Your return of Blue Widget...", sender="someone@example.com", text=fwd) is None
    assert request(sender="someone@example.com") is None


def test_redirect_wrapped_links_and_a_wrapped_location_line():
    """A forward of the HTML part: every link is an Amazon click redirect, and the plain text is wrapped at ~76."""
    from urllib.parse import quote
    wrap = lambda u: "https://www.amazon.co.uk/gp/r.html?C=X&K=Y&R=Z&T=C&U=" + quote(u, safe="") + "&H=abc"  # noqa: E731
    text = BODY.replace("Location: Amazon Counter - Post Office Testville, 1 Example Street,",
                        "Location: Amazon Counter - Post Office Testville, 1 Example Street of the\nLong Name,")
    links = [(wrap(CODE), "Click here for Return Code"), (wrap(ITEM_URL), "Blue Widget")]
    got = request(text=text, links=links)
    assert got["return_code_url"] == CODE and got["asin"] == "B0TEST0001"
    assert got["location"] == "Amazon Counter - Post Office Testville, 1 Example Street of the Long Name, Testville, TE1 1ST"
    # an older template without the Return Code link: any page of the return (it shows the code)
    page = "https://www.amazon.co.uk/spr/returns/prep?ingress=prep_email&contractId=c1&rmaId=r1&ref_=x_status"
    assert request(links=[(wrap(page), "View return")])["return_code_url"] == page


# "Your return summary" template (seen Nov 2026): no item in the subject, and the item block starts with an image link
# (no text) to the same product before the name link, whose text Amazon cuts with ",...".
SUMMARY_LINKS = [(CODE, "Click here for Return Code"), (ITEM_URL, ""), (ITEM_URL, "Blue Widget with a very long name,...")]


def test_return_summary_subject_is_a_request():
    r = request(subject="Your return summary", links=SUMMARY_LINKS)
    assert r is not None and r["kind"] == "request"
    assert r["item"] == "Blue Widget with a very long name"
    assert r["asin"] == "B0TEST0001" and r["order"] == ORDER and r["deadline"] == "2027-02-01"
    assert r["refund"] == "£12.99" and r["return_code_url"] == CODE and r["qr_url"] == QR
    assert request(subject="Fwd: Your return summary", links=SUMMARY_LINKS)["item"] == "Blue Widget with a very long name"


def test_item_name_skips_product_links_without_text():
    """Any template: an image link to the product (no text) before the name link must not hide the name."""
    r = request(subject="Your return of ...", links=SUMMARY_LINKS)
    assert r["item"] == "Blue Widget with a very long name"


def test_link_text_trailing_ellipsis_is_trimmed():
    for label in ("Blue Widget,...", "Blue Widget...", "Blue Widget …", "Blue Widget, …"):
        r = request(subject="Your return summary", links=[(ITEM_URL, label)])
        assert r["item"] == "Blue Widget", label


def test_return_summary_without_a_product_link_still_counts():
    r = request(subject="Your return summary", links=[(CODE, "Click here for Return Code")])
    assert r["kind"] == "request" and r["item"] is None and r["order"] == ORDER


def test_other_return_subjects_are_still_ignored():
    for s in ("Your returns are waiting", "Return summary for your seller account", "Re: your return policy"):
        assert request(subject=s) is None, s


# --------------------------------------------------------------- item photo from the product page (email without one)
LANDING = "https://m.media-amazon.com/images/I/71TESTmain._AC_SL1500_.jpg"
PAGE = f"""<html><head><meta property="og:image" content="https://m.media-amazon.com/images/I/OGtest._AC_.jpg"></head>
<body><img src="https://m.media-amazon.com/images/G/01/nav/logo.png">
<img alt="Blue Widget" src="https://m.media-amazon.com/images/I/71TESTmain._AC_SX342_.jpg" data-old-hires="{LANDING}"
 class="a-dynamic-image" id="landingImage" data-a-dynamic-image="{{}}">
<script>var data = {{"colorImages": {{"initial": [{{"hiRes":"https://m.media-amazon.com/images/I/HIREStest._AC_SL1500_.jpg"}}]}}}};</script>
</body></html>"""


def test_product_pages_built_from_the_asin():
    assert R.product_pages(P.rules(), "B0TEST0001") == ["https://www.amazon.co.uk/dp/B0TEST0001"]
    for bad in (None, "", "b0test0001", "B0TEST/../x", "B0TEST0001?x=1"):
        assert R.product_pages(P.rules(), bad) == [], bad


def test_photo_from_the_product_page_prefers_the_main_image():
    assert R.image_from_product_page(P.rules(), PAGE) == LANDING
    no_hires = PAGE.replace(f' data-old-hires="{LANDING}"', "")
    assert R.image_from_product_page(P.rules(), no_hires) == "https://m.media-amazon.com/images/I/71TESTmain._AC_SX342_.jpg"
    only_script = PAGE.split("<img alt")[0] + PAGE.split("</script>")[0].split("<script>")[1]
    assert R.image_from_product_page(P.rules(), only_script) == "https://m.media-amazon.com/images/I/HIREStest._AC_SL1500_.jpg"
    only_meta = PAGE.split("<body>")[0]
    assert R.image_from_product_page(P.rules(), only_meta) == "https://m.media-amazon.com/images/I/OGtest._AC_.jpg"
    # attribute order doesn't matter; HTML entities are decoded
    swapped = f'<img data-old-hires="{LANDING}&amp;x" id="landingImage" src="x">'
    assert R.image_from_product_page(P.rules(), swapped) == LANDING + "&x"


def test_photo_from_the_product_page_must_be_a_product_image():
    """A robot-check page, other hosts or non-product pictures give no photo (the dashboard shows its icon)."""
    assert R.image_from_product_page(P.rules(), "<html><body>Enter the characters you see below</body></html>") is None
    evil = '<img id="landingImage" data-old-hires="https://evil.example/images/I/x.jpg" src="http://m.media-amazon.com/images/I/y.jpg">'
    assert R.image_from_product_page(P.rules(), evil) is None
    assert R.image_from_product_page(P.rules(), '"hiRes":"https://m.media-amazon.com/images/G/01/placeholder.jpg"') is None
