"""Returns inside Home Assistant: entities, button, to-do list, the service, and a return email in a scan (no network)."""
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.parcels import mailbox, model, returns
from custom_components.parcels.const import DOMAIN

from test_flow_and_setup import FETCH_NEW, add_imap

FETCH_FROM = "custom_components.parcels.mailbox.fetch_from"
MARK_SEEN = "custom_components.parcels.mailbox.mark_seen"
PNG = b"\x89PNG\r\n\x1a\n" + b"fake-qr-picture"
ORDER = "205-1234567-1234567"
QR = ("https://trans-qrcode-images-eu.s3.eu-west-1.amazonaws.com/1234567890.png"
      "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Date=20261125T220932Z&X-Amz-Expires=604800&X-Amz-Signature=abc")
PHOTO = "https://m.media-amazon.com/images/I/41TESTphoto._AC_.jpg"
CODE = "https://www.amazon.co.uk/spr/returns/prep?orderId=" + ORDER + "&ref_=x_return_code"


async def _setup(hass):
    add_imap(hass)
    entry = MockConfigEntry(domain=DOMAIN, title="Parcels", version=1, data={}, options={})
    entry.add_to_hass(hass)
    with patch(FETCH_NEW, AsyncMock(return_value=[])), patch(FETCH_FROM, AsyncMock(return_value=[])):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, entry.runtime_data


def _add_return(m, item, deadline, **kw):
    r = returns.new_return(dt_util.now())
    r.update(item=item, order=ORDER, asin="B0TEST0001", deadline=deadline, location="Post Office Testville, TE1 1ST",
             refund="£12.99", product_image_url=PHOTO, return_code_url=CODE)
    r.update(kw)
    m.data.setdefault("returns", {})[r["id"]] = r
    return r


def _in(days):
    return (dt_util.now().date() + timedelta(days=days)).isoformat()


async def test_entities_button_service_and_todo(hass, hass_client):
    entry, m = await _setup(hass)
    events = []
    hass.bus.async_listen("parcels_update", lambda e: events.append(e.data))
    late = _add_return(m, "Green Gizmo", _in(30))
    soon = _add_return(m, "Blue Widget", _in(5), qr_file="x")
    soon["qr_file"] = f"{soon['id']}.png"
    os.makedirs(hass.config.path(".storage", "parcels_returns"), exist_ok=True)
    with open(hass.config.path(".storage", "parcels_returns", soon["qr_file"]), "wb") as f:
        f.write(PNG)
    m._changed()
    await hass.async_block_till_done()

    s = hass.states.get("sensor.parcels_returns")
    assert s.state == "2" and s.attributes["urgent_count"] == 1
    assert s.attributes["to_drop_off"] == 2 and s.attributes["awaiting_refund"] == 0
    assert s.attributes["returns"][0]["status_text"] == "Initiated" and s.attributes["returns"][0]["step"] == 1
    assert [r["item"] for r in s.attributes["returns"]] == ["Blue Widget", "Green Gizmo"]
    s1, s2, s3 = (hass.states.get(f"sensor.parcels_return_slot_{n}") for n in (1, 2, 3))
    assert s1.state == "Blue Widget" and s2.state == "Green Gizmo" and s3.state == "none"
    a = s1.attributes
    assert a["id"] == soon["id"] and a["urgent"] is True and a["days_left"] == 5 and a["has_qr"] is True
    assert a["order"] == ORDER and a["refund"] == "£12.99" and a["return_code_url"] == CODE and a["status"] == "open"
    assert s2.attributes["urgent"] is False and s2.attributes["has_qr"] is False

    # the picture
    img = hass.states.get("image.parcels_return_slot_1_qr")
    assert img.state != "unavailable"
    assert hass.states.get("image.parcels_return_slot_2_qr").state == "unavailable"      # no QR file
    assert hass.states.get("image.parcels_return_slot_3_qr").state == "unavailable"      # empty slot
    client = await hass_client()
    resp = await client.get(img.attributes["entity_picture"])
    assert resp.status == 200 and resp.content_type == "image/png" and await resp.read() == PNG

    # the to-do list
    items = hass.states.get("todo.parcels_returns")
    assert items.state == "2"
    got = await hass.services.async_call("todo", "get_items", {"entity_id": "todo.parcels_returns"}, blocking=True,
                                         return_response=True)
    first = got["todo.parcels_returns"]["items"][0]
    assert first["summary"] == "Blue Widget" and first["due"] == _in(5)
    assert first["description"] == f"Order {ORDER} · drop off at Post Office Testville, TE1 1ST · refund £12.99"

    # ticking the to-do item = dropped off: it stays in the list (step 2) but leaves the to-do list
    await hass.services.async_call("todo", "update_item", {"entity_id": "todo.parcels_returns", "item": first["uid"],
                                                            "status": "completed"}, blocking=True)
    await hass.async_block_till_done()
    assert soon["status"] == "returned" and hass.states.get("sensor.parcels_returns").state == "2"
    assert hass.states.get("todo.parcels_returns").state == "1"
    assert [e["kind"] for e in events] == ["return_returned"] and events[0]["title"] == "Blue Widget"
    assert events[0]["line"] == "Dropped off"
    # open first, then dropped off
    assert hass.states.get("sensor.parcels_return_slot_1").state == "Green Gizmo"
    s2 = hass.states.get("sensor.parcels_return_slot_2")
    assert s2.state == "Blue Widget" and s2.attributes["step"] == 2 and s2.attributes["status_text"] == "Dropped off"
    assert s2.attributes["returned_at"]
    assert hass.states.get("sensor.parcels_returns").attributes["awaiting_refund"] == 1

    # the buttons: availability follows the status of the return in the slot
    assert hass.states.get("button.parcels_return_slot_1_returned").state != "unavailable"
    assert hass.states.get("button.parcels_return_slot_1_refunded").state != "unavailable"
    assert hass.states.get("button.parcels_return_slot_2_returned").state == "unavailable"     # already dropped off
    assert hass.states.get("button.parcels_return_slot_2_refunded").state != "unavailable"
    assert hass.states.get("button.parcels_return_slot_3_returned").state == "unavailable"     # empty slot
    assert hass.states.get("button.parcels_return_slot_3_refunded").state == "unavailable"
    assert hass.states.get("button.parcels_return_slot_1_returned").attributes["friendly_name"].endswith("Return slot 1 dropped off")
    await hass.services.async_call("button", "press", {"entity_id": "button.parcels_return_slot_1_returned"}, blocking=True)
    await hass.async_block_till_done()
    assert late["status"] == "returned" and hass.states.get("sensor.parcels_returns").state == "2"
    assert hass.states.get("button.parcels_return_slot_1_returned").state == "unavailable"
    await hass.services.async_call("button", "press", {"entity_id": "button.parcels_return_slot_1_refunded"}, blocking=True)
    await hass.async_block_till_done()
    # dropped off, oldest first: Blue Widget was in slot 1, so it is the one refunded
    assert soon["status"] == "refunded" and soon["refunded_at"] and late["status"] == "returned"
    assert [e["kind"] for e in events][-1] == "return_refunded"
    # a refunded return leaves the list at once
    assert hass.states.get("sensor.parcels_return_slot_1").state == "Green Gizmo"
    assert hass.states.get("sensor.parcels_return_slot_2").state == "none"
    assert hass.states.get("button.parcels_return_slot_2_refunded").state == "unavailable"
    assert hass.states.get("sensor.parcels_returns").state == "1"

    # the services
    again = _add_return(m, "Red Gadget", _in(20))
    await hass.services.async_call(DOMAIN, "returned", {"slot": 1}, blocking=True)
    assert again["status"] == "returned"
    other = _add_return(m, "Purple Gizmo", _in(25))
    await hass.services.async_call(DOMAIN, "refunded", {"return_id": other["id"]}, blocking=True)
    assert other["status"] == "refunded"
    await hass.services.async_call(DOMAIN, "refunded", {"slot": 1}, blocking=True)      # the oldest dropped off
    assert late["status"] == "refunded" and again["status"] == "returned"
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "returned", {"return_id": "nope"}, blocking=True)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "refunded", {"return_id": "nope"}, blocking=True)


def _email(subject, text, images=(), links=(), key="<r1@example.com>", uid=1):
    return mailbox.Mail(uid, key, subject, "Amazon.co.uk <return@amazon.co.uk>", datetime.now(timezone.utc), text,
                        list(links), list(images))


REQUEST_TEXT = (f"Your return request is confirmed.\nDrop off your return by {(dt_util.now() + timedelta(days=10)):%b} "
                f"{(dt_util.now() + timedelta(days=10)).day}.\nLocation: Post Office Testville, TE1 1ST.\n"
                f"Order #{ORDER}\nTotal estimated refund* £12.99\n")


async def test_return_email_in_a_scan_creates_the_return_and_saves_the_qr(hass, aioclient_mock):
    entry, m = await _setup(hass)
    aioclient_mock.get(QR, content=PNG)
    events = []
    hass.bus.async_listen("parcels_update", lambda e: events.append(e.data))
    mail = _email("Your return of Blue Widget...", REQUEST_TEXT, [QR, PHOTO],
                  [("https://www.amazon.co.uk/gp/product/B0TEST0001?ref_=x", "Blue Widget"), (CODE, "Return code")])
    with patch(FETCH_NEW, AsyncMock(return_value=[mail])), patch(MARK_SEEN, AsyncMock()):
        await m.async_scan()
        await m.async_scan()                  # the same mail again changes nothing
    await hass.async_block_till_done()
    [r] = m.data["returns"].values()
    assert r["item"] == "Blue Widget" and r["order"] == ORDER and r["asin"] == "B0TEST0001" and r["refund"] == "£12.99"
    assert r["qr_file"] == f"{r['id']}.png" and r["product_image_url"] == PHOTO and r["return_code_url"] == CODE
    with open(hass.config.path(".storage", "parcels_returns", r["qr_file"]), "rb") as f:
        assert f.read() == PNG
    assert not m.data["parcels"] and m.data["emails"]["<r1@example.com>"]["stage"] == "return"
    assert [e["kind"] for e in events] == ["return_new"] and events[0]["line"].startswith("Drop off by ")
    assert aioclient_mock.call_count == 1
    assert hass.states.get("sensor.parcels_return_slot_1").state == "Blue Widget"
    assert hass.states.get("image.parcels_return_slot_1_qr").state != "unavailable"

    # the refund email closes it; the QR file goes with the purge a week later
    refund = _email("Your refund for Blue Widget.", f"We've issued your refund.\nOrder #{ORDER}\nTotal refund* £12.99\n",
                    key="<r2@example.com>", uid=2)
    with patch(FETCH_NEW, AsyncMock(return_value=[refund])), patch(MARK_SEEN, AsyncMock()):
        await m.async_scan()
    await hass.async_block_till_done()
    assert r["status"] == "refunded" and [e["kind"] for e in events] == ["return_new", "return_refunded"]
    assert hass.states.get("sensor.parcels_returns").state == "0"          # refunded: off the list at once
    assert hass.states.get("sensor.parcels_return_slot_1").state == "none"
    assert m.data["returns"]                                               # kept until purge
    r["refunded_at"] = (dt_util.now() - timedelta(days=8)).isoformat()
    m._housekeeping()
    await hass.async_block_till_done()
    assert not m.data["returns"] and not os.path.exists(hass.config.path(".storage", "parcels_returns", f"{r['id']}.png"))


async def test_failed_qr_download_keeps_the_return(hass, aioclient_mock, caplog):
    entry, m = await _setup(hass)
    aioclient_mock.get(QR, status=403)
    mail = _email("Your return of Blue Widget...", REQUEST_TEXT, [QR], [(CODE, "Return code")])
    with patch(FETCH_NEW, AsyncMock(return_value=[mail])), patch(MARK_SEEN, AsyncMock()):
        await m.async_scan()
    [r] = m.data["returns"].values()
    assert r["qr_file"] is None and r["return_code_url"] == CODE
    assert "X-Amz" not in caplog.text and "could not save the QR code" in caplog.text
    assert hass.states.get("sensor.parcels_return_slot_1").attributes["has_qr"] is False


async def test_first_run_reads_old_return_mail_once(hass):
    add_imap(hass)
    entry = MockConfigEntry(domain=DOMAIN, title="Parcels", version=1, data={}, options={})
    entry.add_to_hass(hass)
    old = _email("Your return of Blue Widget...", REQUEST_TEXT, [PHOTO], [(CODE, "Return code")])
    fetch_from = AsyncMock(return_value=[old])
    with patch(FETCH_NEW, AsyncMock(return_value=[])), patch(FETCH_FROM, fetch_from), patch(MARK_SEEN, AsyncMock()):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        m = entry.runtime_data
        await m.async_scan()
    assert fetch_from.await_count == 1 and fetch_from.await_args.args[1] == ["return@amazon.co.uk"]
    [r] = m.data["returns"].values()
    assert r["item"] == "Blue Widget" and r["qr_file"] is None
    assert m.data["emails"]["<r1@example.com>"]["seen"] is True


async def test_backfill_still_runs_when_a_return_email_is_in_the_first_scan(hass):
    add_imap(hass)
    entry = MockConfigEntry(domain=DOMAIN, title="Parcels", version=1, data={}, options={})
    entry.add_to_hass(hass)
    fresh = _email("Your return of Green Gizmo...", REQUEST_TEXT.replace(ORDER, "205-7654321-7654321"), [PHOTO],
                   [("https://www.amazon.co.uk/gp/product/B0TEST0002?ref_=x", "Green Gizmo")], key="<fresh@example.com>", uid=9)
    old = _email("Your return of Blue Widget...", REQUEST_TEXT, [PHOTO], [(CODE, "Return code")])
    other = _email("Your Amazon.co.uk order has been dispatched", "Order #" + ORDER, key="<other@example.com>", uid=3)
    fetch_from = AsyncMock(return_value=[old, other])
    with patch(FETCH_NEW, AsyncMock(return_value=[fresh])), patch(FETCH_FROM, fetch_from), patch(MARK_SEEN, AsyncMock()) as seen:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        m = entry.runtime_data
        await m.async_scan()
    assert fetch_from.await_count == 1
    assert sorted(r["item"] for r in m.data["returns"].values()) == ["Blue Widget", "Green Gizmo"]
    assert "<other@example.com>" not in m.data["emails"] and not m.data["parcels"]     # not a return email: left alone
    assert m.data["emails"]["<r1@example.com>"]["seen"] is True                         # backfilled: never marked read
    assert 1 not in [u for call in seen.await_args_list for u in call.args[1]]
    assert m.data["returns_backfilled"] is True


@pytest.mark.parametrize("url", [
    "https://trans-qrcode-images-eu.s3.eu-west-1.amazonaws.com.evil.example/1.png?X-Amz-Signature=abc",
    "http://trans-qrcode-images-eu.s3.eu-west-1.amazonaws.com/1.png?X-Amz-Signature=abc"])
async def test_lookalike_qr_hosts_are_not_downloaded(hass, aioclient_mock, url):
    entry, m = await _setup(hass)
    aioclient_mock.get(url, content=PNG)
    mail = _email("Your return of Blue Widget...", REQUEST_TEXT, [url], [(CODE, "Return code")])
    with patch(FETCH_NEW, AsyncMock(return_value=[mail])), patch(MARK_SEEN, AsyncMock()):
        await m.async_scan()
    [r] = m.data["returns"].values()
    assert aioclient_mock.call_count == 0 and r["qr_file"] is None and r["qr_url"] is None


async def test_qr_redirect_is_not_followed_and_errors_log_no_url(hass, aioclient_mock, caplog):
    entry, m = await _setup(hass)
    aioclient_mock.get(QR, status=302, headers={"Location": "http://127.0.0.1/secret.png"})
    mail = _email("Your return of Blue Widget...", REQUEST_TEXT, [QR], [(CODE, "Return code")])
    with patch(FETCH_NEW, AsyncMock(return_value=[mail])), patch(MARK_SEEN, AsyncMock()):
        await m.async_scan()
    assert aioclient_mock.call_count == 1 and next(iter(m.data["returns"].values()))["qr_file"] is None
    assert "HTTP 302" in caplog.text and "127.0.0.1" not in caplog.text and "X-Amz" not in caplog.text

    caplog.clear()
    aioclient_mock.clear_requests()
    aioclient_mock.get(QR, exc=OSError(f"cannot connect to {QR}"))
    r = next(iter(m.data["returns"].values()))
    await m._download_qr(r, QR)
    assert "OSError" in caplog.text and "X-Amz" not in caplog.text and "Signature" not in caplog.text


async def test_resent_request_downloads_nothing_new(hass, aioclient_mock):
    entry, m = await _setup(hass)
    aioclient_mock.get(QR, content=PNG)
    first = _email("Your return of Blue Widget...", REQUEST_TEXT, [QR], [(CODE, "Return code")])
    with patch(FETCH_NEW, AsyncMock(return_value=[first])), patch(MARK_SEEN, AsyncMock()):
        await m.async_scan()
    [r] = m.data["returns"].values()
    m.async_returned(r)
    resent = _email("Your return of Blue Widget...", REQUEST_TEXT, [QR], [(CODE, "Return code")], key="<again@example.com>", uid=2)
    with patch(FETCH_NEW, AsyncMock(return_value=[resent])), patch(MARK_SEEN, AsyncMock()):
        await m.async_scan()
    assert len(m.data["returns"]) == 1 and r["status"] == "returned" and aioclient_mock.call_count == 1


async def test_qr_path_refuses_a_bad_id(hass):
    entry, m = await _setup(hass)
    assert m._qr_path("0123abcd").endswith("parcels_returns/0123abcd.png")
    for bad in ("../../x", "0123ABCD", "0123abc", "0123abcd/../a", ""):
        with pytest.raises(ValueError):
            m._qr_path(bad)
    r = _add_return(m, "Blue Widget", _in(5))
    r.update(id="../../x", qr_file="x")
    assert await m.async_qr_bytes(r) is None


JPEG = b"\xff\xd8\xff\xe0" + b"fake-jpeg-picture"


async def _set_qr_setup(hass, tmp_path):
    entry, m = await _setup(hass)
    hass.config.allowlist_external_dirs.add(str(tmp_path))
    r = _add_return(m, "Blue Widget", _in(5))
    m._changed()
    await hass.async_block_till_done()
    return m, r


async def test_set_return_qr_png_and_jpeg(hass, hass_client, tmp_path):
    m, r = await _set_qr_setup(hass, tmp_path)
    assert hass.states.get("image.parcels_return_slot_1_qr").state == "unavailable"
    assert hass.states.get("sensor.parcels_return_slot_1").attributes["has_qr"] is False
    png = tmp_path / "qr.png"
    png.write_bytes(PNG)
    await hass.services.async_call(DOMAIN, "set_return_qr", {"slot": 1, "path": str(png)}, blocking=True)
    await hass.async_block_till_done()
    assert r["qr_file"] == f"{r['id']}.png"
    assert hass.states.get("sensor.parcels_return_slot_1").attributes["has_qr"] is True
    img = hass.states.get("image.parcels_return_slot_1_qr")
    assert img.state != "unavailable"
    client = await hass_client()
    resp = await client.get(img.attributes["entity_picture"])
    assert resp.status == 200 and resp.content_type == "image/png" and await resp.read() == PNG

    jpg = tmp_path / "qr.jpeg"
    jpg.write_bytes(JPEG)
    await hass.services.async_call(DOMAIN, "set_return_qr", {"return_id": r["id"], "path": str(jpg)}, blocking=True)
    await hass.async_block_till_done()
    assert r["qr_file"] == f"{r['id']}.jpg"
    assert not os.path.exists(hass.config.path(".storage", "parcels_returns", f"{r['id']}.png"))     # the old picture is gone
    img = hass.states.get("image.parcels_return_slot_1_qr")
    resp = await client.get(img.attributes["entity_picture"])
    assert resp.status == 200 and resp.content_type == "image/jpeg" and await resp.read() == JPEG

    m._housekeeping()                          # the purge deletes the .jpg too
    r.update(status="refunded", refunded_at=(dt_util.now() - timedelta(days=8)).isoformat())
    m._housekeeping()
    await hass.async_block_till_done()
    assert not m.data["returns"] and not os.path.exists(hass.config.path(".storage", "parcels_returns", f"{r['id']}.jpg"))


async def test_set_return_qr_rejects_bad_input(hass, tmp_path):
    from homeassistant.exceptions import ServiceValidationError
    m, r = await _set_qr_setup(hass, tmp_path)
    ok = tmp_path / "qr.png"
    ok.write_bytes(PNG)
    outside = os.path.join(os.path.dirname(str(tmp_path)), "not_allowed_qr.png")
    with open(outside, "wb") as f:
        f.write(PNG)
    text, big = tmp_path / "note.png", tmp_path / "big.png"
    text.write_bytes(b"<html>not a picture</html>")
    big.write_bytes(PNG + b"0" * 2_000_001)
    for path in (outside, str(text), str(big), str(tmp_path / "missing.png")):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(DOMAIN, "set_return_qr", {"slot": 1, "path": path}, blocking=True)
    assert r["qr_file"] is None
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "set_return_qr", {"slot": 3, "path": str(ok)}, blocking=True)


# ------------------------------------------------------------ item photo from the product page (email without one)
PAGE_URL = "https://www.amazon.co.uk/dp/B0TEST0001"
MAIN = "https://m.media-amazon.com/images/I/71TESTmain._AC_SL1500_.jpg"
PAGE = (f'<html><body><img alt="Blue Widget" src="https://m.media-amazon.com/images/I/71TESTmain._AC_SX342_.jpg" '
        f'data-old-hires="{MAIN}" id="landingImage"></body></html>').encode()
ITEM_LINKS = [("https://www.amazon.co.uk/gp/product/B0TEST0001?ref_=x", "Blue Widget"), (CODE, "Return code")]
HIDDEN = "https://m.media-amazon.com/images/G/01/TxNotifications/Rio/HiddenAdultASIN_Image2x.jpg"


async def _scan_one(hass, m, mail):
    with patch(FETCH_NEW, AsyncMock(return_value=[mail])), patch(MARK_SEEN, AsyncMock()):
        await m.async_scan()
        await m.async_scan()
    await hass.async_block_till_done()
    [r] = m.data["returns"].values()
    return r


async def test_email_without_photo_takes_it_from_the_product_page(hass, aioclient_mock):
    entry, m = await _setup(hass)
    aioclient_mock.get(QR, content=PNG)
    aioclient_mock.get(PAGE_URL, content=PAGE, headers={"content-type": "text/html; charset=UTF-8"})
    r = await _scan_one(hass, m, _email("Your return summary", REQUEST_TEXT, [QR, HIDDEN], ITEM_LINKS))
    assert r["item"] == "Blue Widget" and r["product_image_url"] == MAIN and r["image_lookup"] == "page"
    assert hass.states.get("sensor.parcels_return_slot_1").attributes["product_image_url"] == MAIN
    pages = [c for c in aioclient_mock.mock_calls if str(c[1]).startswith(PAGE_URL)]
    assert len(pages) == 1, "looked up once, not on every scan"
    assert "HomeAssistant-Parcels" in pages[0][3]["User-Agent"]


async def test_blocked_product_page_leaves_no_photo_and_is_not_retried(hass, aioclient_mock, caplog):
    entry, m = await _setup(hass)
    aioclient_mock.get(QR, content=PNG)
    aioclient_mock.get(PAGE_URL, status=503, content=b"<html>Robot check</html>")
    r = await _scan_one(hass, m, _email("Your return summary", REQUEST_TEXT, [QR, HIDDEN], ITEM_LINKS))
    assert r["product_image_url"] is None and r["image_lookup"] == "none" and r["qr_file"]
    assert hass.states.get("sensor.parcels_return_slot_1").attributes["product_image_url"] is None
    assert len([c for c in aioclient_mock.mock_calls if str(c[1]).startswith(PAGE_URL)]) == 1
    assert "no item photo" in caplog.text and "HTTP 503" in caplog.text


async def test_robot_check_page_with_200_gives_no_photo(hass, aioclient_mock):
    entry, m = await _setup(hass)
    aioclient_mock.get(QR, content=PNG)
    aioclient_mock.get(PAGE_URL, content=b"<html><form action='/errors/validateCaptcha'></form></html>")
    r = await _scan_one(hass, m, _email("Your return summary", REQUEST_TEXT, [QR], ITEM_LINKS))
    assert r["product_image_url"] is None and r["image_lookup"] == "none"


async def test_email_with_a_photo_opens_no_page(hass, aioclient_mock):
    entry, m = await _setup(hass)
    aioclient_mock.get(QR, content=PNG)
    r = await _scan_one(hass, m, _email("Your return of Blue Widget", REQUEST_TEXT, [QR, PHOTO], ITEM_LINKS))
    assert r["product_image_url"] == PHOTO and "image_lookup" not in r and aioclient_mock.call_count == 1


async def test_stored_returns_without_photo_are_looked_up_once(hass, aioclient_mock):
    """Returns saved before this version (no photo, never looked up) get one try at the next scan."""
    entry, m = await _setup(hass)
    aioclient_mock.get(PAGE_URL, content=PAGE)
    old = _add_return(m, "Blue Widget", _in(20), product_image_url=None)
    done = _add_return(m, "Green Gizmo", _in(20), product_image_url=None, image_lookup="none")
    gone = _add_return(m, "Red Gadget", _in(20), product_image_url=None, status="returned")
    m.data["returns_backfilled"] = True
    with patch(FETCH_NEW, AsyncMock(return_value=[])), patch(MARK_SEEN, AsyncMock()):
        await m.async_scan()
        await m.async_scan()
    assert old["product_image_url"] == MAIN and done["product_image_url"] is None and gone["product_image_url"] is None
    assert aioclient_mock.call_count == 1


DROPOFF_TEXT = (f"Hello Sam, Dropoff confirmed. Your return is in-transit. Refund will be issued by {(dt_util.now() + timedelta(days=1)):%b} "
                f"{(dt_util.now() + timedelta(days=1)).day}. Your refund will be issued after drop-off.\n"
                f"Order #{ORDER}\nRefund subtotal £12.99\nTotal estimated refund: £12.99^\n")


async def test_dropoff_email_in_a_scan_moves_the_return_to_dropped_off(hass):
    entry, m = await _setup(hass)
    r = _add_return(m, "Blue Widget", _in(5))
    m._changed()
    await hass.async_block_till_done()
    events = []
    hass.bus.async_listen("parcels_update", lambda e: events.append(e.data))
    mail = _email("Your return drop-off confirmation", DROPOFF_TEXT, [],
                  [("https://www.amazon.co.uk/gp/product/B0TEST0001?ref_=x", "Blue Widget")], key="<d1@example.com>")
    with patch(FETCH_NEW, AsyncMock(return_value=[mail])), patch(MARK_SEEN, AsyncMock()):
        await m.async_scan()
        await m.async_scan()
    await hass.async_block_till_done()
    assert r["status"] == "returned" and r["refund_by"] == (dt_util.now().date() + timedelta(days=1)).isoformat()
    assert m.data["emails"]["<d1@example.com>"]["stage"] == "return"
    assert [e["kind"] for e in events] == ["return_returned"] and events[0]["line"].startswith("Dropped off, refund by ")
    s = hass.states.get("sensor.parcels_return_slot_1")
    assert s.attributes["step"] == 2 and s.attributes["refund_by"] == r["refund_by"]


async def _events_of(hass, m, mail):
    events = []
    hass.bus.async_listen("parcels_update", lambda e: events.append(e.data))
    with patch(FETCH_NEW, AsyncMock(return_value=[mail])), patch(MARK_SEEN, AsyncMock()):
        await m.async_scan()
        await m.async_scan()
    await hass.async_block_till_done()
    return events


async def test_refund_without_a_return_fires_once_and_old_mail_is_quiet(hass):
    _, m = await _setup(hass)
    text = f"We've issued your refund.\nOrder #{ORDER}\nTotal refund \u00a313.00\n"
    [e] = await _events_of(hass, m, _email("Your refund for Blue Widget....", text))
    assert (e["kind"], e["title"], e["line"]) == ("return_refunded", "Blue Widget", "Refund \u00a313.00")
    assert not m.data["returns"]
    old = _email("Your refund for Red Gadget.", text.replace("205-", "206-"), key="<old@example.com>", uid=2)
    old.sent_at = datetime.now(timezone.utc) - timedelta(days=20)
    assert await _events_of(hass, m, old) == []


async def test_undeliverable_parcel_leaves_the_list_and_fires_once(hass):
    _, m = await _setup(hass)
    p = model.new_parcel(dt_util.now())
    p.update(merchant="Amazon", item="Blue Widget", order=ORDER, status="in_transit")
    m.data["parcels"][p["id"]] = p
    m._changed()
    text = f"Your package is being returned to us by the carrier.\nOrder #{ORDER}\nTotal refund* \u00a317.00\n"
    [e] = await _events_of(hass, m, _email("Refund issued for Blue Widget...", text))
    assert (e["kind"], e["parcel_id"], e["title"]) == ("undelivered", p["id"], "Blue Widget")
    assert e["line"] == "Could not be delivered, sent back \u00b7 refund \u00a317.00" and e["status"] == "Undeliverable, refunded"
    assert m.rows() == [] and hass.states.get("sensor.parcels_slot_1").state == "none"
