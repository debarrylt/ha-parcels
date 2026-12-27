"""ParcelsManager: mailbox scanning, AI processing with retry, 17TRACK sync, follow-ups, actions.

All state lives in one JSON store (HA .storage/parcels.store). Work is serialised by one lock; a 5-minute timer
(and, in legacy mode, the IMAP integration's `imap_content` event) triggers scans. Email bodies are never stored, only
references (UID + Message-ID) so pending emails can be fetched again when the AI is back.

Two modes. Own credentials (entries made by the config flow): the entry names the Home Assistant `imap`
entry that provides the mailbox; the 17TRACK login and AI settings are in the entry. Legacy (entry with empty data): the loaded `imap`, `ollama` and `seventeentrack`
integrations' config entries are borrowed. The switch is `uses_own_credentials(entry.data)`.
"""
from __future__ import annotations

import asyncio
import inspect
import os
import re
from types import SimpleNamespace
import json
import logging
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_create_clientsession, async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import email_ai, mailbox, model, returns, shop
from .const import (AI_NONE, AI_OLLAMA, AI_TASK, CONF_AI_ENTITY, CONF_AI_MODE, CONF_OLLAMA_KEY, CONF_OLLAMA_MODEL,
                    CONF_OLLAMA_URL, CONF_SHIP24_KEY, CONF_SHOP_CHECK, CONF_SHOP_EVERY, CONF_SHOP_START,
                    CONF_SHOP_STOP, CONF_T17_PASSWORD, CONF_T17_USERNAME, DEFAULT_OLLAMA_MODEL,
                    uses_own_credentials, LAST_MILE_EVERY, SHIP24_URL, AI_CHECK_INTERVAL, CARRIER_FIX_AFTER, EMAIL_RECORD_DAYS, EVENT, FIRST_RUN_DAYS, HOUSEKEEPING_INTERVAL,
                    QR_MAX_BYTES, RETURN_PAGE_MAX_BYTES, RETURN_PAGE_TIMEOUT, RETURN_PAGE_USER_AGENT, RETURN_QR_DIR,
                    RETURN_QR_TIMEOUT, RETURNS_BACKFILL_DAYS,
                    SCAN_INTERVAL, SHOP_CHECK_INTERVAL, SHOP_DEFAULTS, SIGNAL_UPDATE, SLOTS, STORE_KEY, STORE_VERSION, TRACK_INTERVAL)
from .parser import (SHOPIFY_ORDER, Extraction, extract, is_home, normalise_tracking, rules,
                     pick_links, shop_links, valid_tracking)

_LOGGER = logging.getLogger(__name__)
MAX_AI_FAILS = 3        # unusable AI answers for one email before its rule-parser result is kept as final


class ParcelsManager:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass, self.entry = hass, entry
        self._store: Store = Store(hass, STORE_VERSION, STORE_KEY)
        self.data: dict[str, Any] = model.new_store()
        self.own = uses_own_credentials(entry.data)     # True: own credentials; False: legacy (borrowed entries)
        self.ai_online = False
        self._t17_client = None                          # own mode: logged-in pyseventeentrack client
        self._t17_login_failed = False
        self.last_scan: datetime | None = None
        self.last_error: str | None = None
        self._lock = asyncio.Lock()
        self._scan_later = None
        self._shop_running = False
        self.last_mile: str | None = None      # outcome of the last 17TRACK detail lookup (sensor attribute)

    # ---------------------------------------------------------------- lifecycle
    async def async_start(self) -> None:
        self.data = await self._store.async_load() or model.new_store()
        e = self.entry
        e.async_on_unload(async_track_time_interval(self.hass, self._tick_scan, SCAN_INTERVAL))
        e.async_on_unload(async_track_time_interval(self.hass, self._tick_ai, AI_CHECK_INTERVAL))
        e.async_on_unload(async_track_time_interval(self.hass, self._tick_track, TRACK_INTERVAL))
        e.async_on_unload(async_track_time_interval(self.hass, self._tick_housekeeping, HOUSEKEEPING_INTERVAL))
        e.async_on_unload(async_track_time_interval(self.hass, self._tick_shop, SHOP_CHECK_INTERVAL))
        if not self.own:    # legacy: HA's imap integration wakes us up; otherwise the 5-minute scan is the trigger
            e.async_on_unload(self.hass.bus.async_listen("imap_content", self._on_imap))
        e.async_on_unload(async_at_started(self.hass, self._on_started))
        e.async_on_unload(self._cancel_scan_later)

    @callback
    def _cancel_scan_later(self) -> None:
        if self._scan_later:
            self._scan_later()
            self._scan_later = None

    async def async_flush(self) -> None:
        await self._store.async_save(self.data)

    async def _on_started(self, _hass: HomeAssistant) -> None:
        await self._tick_ai(None)
        self._background(self._first_run(), "parcels first scan")

    async def _first_run(self) -> None:
        """At start: mail, then 17TRACK straight away (not 15 minutes later)."""
        await self.async_scan()
        await self.async_track()
        await self.async_shop_check()

    def _background(self, coro, name: str) -> None:
        self.entry.async_create_background_task(self.hass, coro, name)

    @callback
    def _on_imap(self, event: Event) -> None:
        if self._imap_entry() and event.data.get("entry_id") == self._imap_entry().entry_id:
            self._cancel_scan_later()
            self._scan_later = async_call_later(self.hass, 5, self._on_imap_later)

    async def _on_imap_later(self, _now) -> None:
        self._scan_later = None
        await self.async_scan()

    async def _tick_scan(self, _now) -> None:
        await self.async_scan()

    async def _tick_ai(self, _now) -> None:
        was = self.ai_online
        self.ai_online = await self._ai_check()
        if self.ai_online != was:
            self._changed(save=False)
            if self.ai_online and self._pending():
                self._background(self.async_reprocess(), "parcels reprocess")

    async def _tick_track(self, _now) -> None:
        await self.async_track()

    async def _tick_shop(self, _now) -> None:
        await self.async_shop_check()

    async def _tick_housekeeping(self, _now) -> None:
        async with self._lock:
            self._housekeeping()
        if self.ai_online and self._pending():
            await self.async_reprocess()
        self._changed()

    # ---------------------------------------------------------------- sources
    def _loaded(self, domain: str) -> ConfigEntry | None:
        for e in self.hass.config_entries.async_entries(domain):
            if e.state is ConfigEntryState.LOADED:
                return e
        return None

    def _imap_entry(self) -> ConfigEntry | None:
        """The loaded Home Assistant `imap` entry that provides the mailbox (the one we name, or the first, legacy)."""
        e = mailbox.imap_entry(self.hass, self.entry.data)
        return e if e is not None and e.state is ConfigEntryState.LOADED else None

    def _ollama(self) -> tuple[str | None, str | None, str, int]:
        """Ollama URL, API key, model and context size: from our settings (own mode) or the loaded ollama entry (legacy)."""
        if self.own:
            o = {**self.entry.data, **self.entry.options}
            return (o.get(CONF_OLLAMA_URL) or None, o.get(CONF_OLLAMA_KEY) or None,
                    o.get(CONF_OLLAMA_MODEL) or DEFAULT_OLLAMA_MODEL, email_ai.NUM_CTX)
        e = self._loaded("ollama")
        if e is None:
            return None, None, DEFAULT_OLLAMA_MODEL, email_ai.NUM_CTX
        # The model chosen there too (AI task first, else the conversation agent), so it is set in one place.
        subs = sorted(e.subentries.values(), key=lambda s: s.subentry_type != "ai_task_data")
        agent = next((s.data for s in subs if s.data.get("model")), {})
        # Its context size too, or Ollama would reload the model for each email; never less than an email needs.
        return (e.data.get("url"), e.data.get("api_key"), agent.get("model") or DEFAULT_OLLAMA_MODEL,
                max(email_ai.NUM_CTX, int(agent.get("num_ctx") or 0)))

    @property
    def ai_mode(self) -> str:
        """none | ai_task | ollama. Legacy entries always use Ollama."""
        return (self.entry.options.get(CONF_AI_MODE) or AI_NONE) if self.own else AI_OLLAMA

    @property
    def ai_enabled(self) -> bool:
        """False = rules only: emails are final after the rule parser and never wait for an AI."""
        return self.ai_mode != AI_NONE

    async def _ai_check(self) -> bool:
        """Is the configured AI reachable right now?"""
        mode = self.ai_mode
        if mode == AI_TASK:
            st = self.hass.states.get(self.entry.options.get(CONF_AI_ENTITY) or "")
            return st is not None and st.state != "unavailable"
        if mode == AI_OLLAMA:
            url, key, mdl, _ = self._ollama()
            return bool(url) and await email_ai.online(async_get_clientsession(self.hass), url, key, mdl)
        return False

    async def _ai_extract(self, ex: Extraction, text: str) -> Extraction:
        if self.ai_mode == AI_TASK:
            return await email_ai.extract_ai_task(self.hass, self.entry.options.get(CONF_AI_ENTITY), ex, text)
        url, key, mdl, ctx = self._ollama()
        return await email_ai.extract_ollama(async_get_clientsession(self.hass), url, key, ex, text, mdl, ctx)

    async def _t17(self):
        """The 17TRACK profile (a pyseventeentrack Profile), or None when not configured / not reachable."""
        if not self.own:
            e = self._loaded("seventeentrack")
            return e.runtime_data.client.profile if e and getattr(e, "runtime_data", None) else None
        user, pw = self.entry.data.get(CONF_T17_USERNAME), self.entry.data.get(CONF_T17_PASSWORD)
        if not user or not pw:
            return None                               # no 17TRACK account: parcels still come from emails
        if self._t17_client is None:
            from pyseventeentrack import Client
            from pyseventeentrack.errors import SeventeenTrackError
            client = Client(session=async_create_clientsession(self.hass))
            try:
                if not await client.profile.login(user, pw):
                    raise SeventeenTrackError("login refused")
            except Exception as err:  # noqa: BLE001
                if not self._t17_login_failed:        # log once, not every 15 minutes
                    _LOGGER.warning("Parcels: 17TRACK login failed (%s); check the account in the Parcels settings", err)
                self._t17_login_failed = True
                return None
            self._t17_login_failed = False
            self._t17_client = client
        return self._t17_client.profile

    def _t17_reset(self) -> None:
        """Drop the cached client so the next sync logs in again (session expired, auth error)."""
        self._t17_client = None

    # ---------------------------------------------------------------- email
    async def async_scan(self) -> None:
        entry = self._imap_entry()
        if not entry:
            self.last_error = "IMAP integration not loaded"
            _LOGGER.warning("Parcels: the Home Assistant IMAP entry is missing or not loaded; skipping this scan")
            return
        async with self._lock:
            last = int(self.data.get("last_uid", 0))
            try:
                mails = await mailbox.fetch_new(entry.data, last,
                                                since=(dt_util.now() - FIRST_RUN_DAYS).date() if last == 0 else None)
            except Exception as err:  # noqa: BLE001 - network / server errors: retry on the next tick
                self.last_error = f"Mailbox: {err}"
                _LOGGER.warning("Parcels: mailbox scan failed: %r", err)
                return
            for mail in mails:
                try:
                    await self._process(mail)
                except Exception:  # noqa: BLE001 - one bad email must not stall the mailbox
                    _LOGGER.exception("Parcels: could not process email uid %s (%s)", mail.uid, mail.subject[:60])
                    self.data["emails"][mail.key] = {"uid": mail.uid, "date": model._iso(dt_util.now()),
                                                     "stage": "error", "parcel": None, "pending": False}
                self.data["last_uid"] = max(int(self.data.get("last_uid", 0)), mail.uid)
            self.last_scan, self.last_error = dt_util.now(), None
            self._housekeeping()
            await self._backfill_returns(entry)
            for r in [r for r in self.data.get("returns", {}).values() if r.get("status") == "open"]:
                await self._find_product_image(r)
            await self._backfill_links(entry)
            await self._backfill_shop_links(entry)
            await self._backfill_ship_to(entry)
            await self._backfill_notes(entry)
            await self._recheck_delivered(entry)
            await self._recheck_rule_statuses(entry)
            await self._undo_user_deliveries(entry)
            await self._split_shipments(entry)
            await self._backfill_lines(entry)
            await self._mark_read(entry)
        self._changed()
        if mails:
            await self.async_track()
            try:                                  # a shipping email without a number: open its tracking page now
                await self.async_shop_check()
            except Exception:  # noqa: BLE001 - never let the page check break the scan
                _LOGGER.exception("Parcels: order page check failed")

    async def _backfill_returns(self, entry: ConfigEntry) -> None:
        """First run with returns: read the last RETURNS_BACKFILL_DAYS of mail from the return senders (BODY.PEEK, so
        nothing is marked read) so existing returns appear. Old QR links have expired: the return code link remains."""
        if self.data.get("returns_backfilled"):
            return
        senders = list(rules().returns.senders)
        try:
            mails = await mailbox.fetch_from(entry.data, senders, (dt_util.now() - timedelta(days=RETURNS_BACKFILL_DAYS)).date())
        except Exception as err:  # noqa: BLE001 - retried by the next scan
            _LOGGER.warning("Parcels: could not read old return emails: %r", err)
            return
        r = rules()
        for mail in mails:
            if not returns.parse_return(mail.subject, mail.sender, mail.text, mail.links, mail.images,
                                        mail.sent_at or dt_util.now(), r):
                continue                     # not a return email: not ours to read (and never the shipping pipeline)
            try:
                await self._process(mail)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Parcels: could not process return email uid %s", mail.uid)
            rec = self.data["emails"].get(mail.key)
            if rec:
                rec["seen"] = True           # old mail: leave it unread as it is
        self.data["returns_backfilled"] = True

    async def _backfill_links(self, entry: ConfigEntry) -> None:
        """Look once through the emails of parcels recorded before their links were kept. A failure retries next scan."""
        todo = [p for p in self.data["parcels"].values() if model.active(p) and not p.get("links_checked")]
        uids = sorted({e["uid"] for p in todo for e in p["emails"] if e.get("uid")})
        try:
            mails = await mailbox.fetch_uids(entry.data, uids) if uids else {}
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("Parcels: could not re-read emails for their links: %r", err)
            return
        for p in todo:
            for e in p["emails"]:
                mail = mails.get(e.get("uid"))
                if mail:
                    order, track = pick_links(mail.links, p["tracking"], p.get("carrier"))
                    p["order_url"] = p.get("order_url") or order
                    p["carrier_url"] = p.get("carrier_url") or track
            p["links_checked"] = True

    async def _backfill_shop_links(self, entry: ConfigEntry) -> None:
        """Once per active parcel without a number recorded before Shopify's long links were kept."""
        todo = [p for p in self.data["parcels"].values() if model.needs_tracking(p) and not p.get("shop_links_checked")
                and not p.get("shop_order_url")]
        uids = sorted({e["uid"] for p in todo for e in p["emails"] if e.get("uid")})
        try:
            mails = await mailbox.fetch_uids(entry.data, uids) if uids else {}
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("Parcels: could not re-read emails for their shop links: %r", err)
            return
        for p in todo:
            for e in p["emails"]:
                mail = mails.get(e.get("uid"))
                if mail and mail.key == e.get("key"):
                    order, app = shop_links(mail.links)
                    p["shop_order_url"] = p.get("shop_order_url") or order
                    p["shop_url"] = p.get("shop_url") or app
            p["shop_links_checked"] = True

    def _set_ship_to(self, p: dict, ship_to: str | None) -> None:
        """Keep the address the latest email names; `elsewhere` = it is not home (not counted as
        arriving today). Home = the postcode / names in the settings; without them nothing is marked elsewhere."""
        if not ship_to:
            return
        names = [n for n in (self.entry.options.get("home_names") or "").split(",") if n.strip()]
        p["ship_to"] = ship_to[:120]
        p["elsewhere"] = is_home(ship_to, self.entry.options.get("home_postcode"), names) is False

    async def _backfill_ship_to(self, entry: ConfigEntry) -> None:
        """Look once through the emails of active parcels recorded before addresses were read (Nov 2026)."""
        todo = [p for p in self.data["parcels"].values() if model.active(p) and not p.get("ship_to_checked")]
        uids = sorted({e["uid"] for p in todo for e in p["emails"] if e.get("uid")})
        try:
            mails = await mailbox.fetch_uids(entry.data, uids) if uids else {}
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("Parcels: could not re-read emails for their address: %r", err)
            return
        for p in todo:
            for e in sorted(p["emails"], key=lambda e: e.get("date") or ""):
                mail = mails.get(e.get("uid"))
                if mail:
                    self._set_ship_to(p, extract(mail.subject, mail.sender, mail.text, mail.sent_at, mail.links).ship_to)
            p["ship_to_checked"] = True

    async def _backfill_notes(self, entry: ConfigEntry) -> None:
        """Once per active parcel recorded before emails had a note ("Delayed · new date Fri 20 Nov"): read it with the
        rules. A failure retries next scan."""
        todo = [p for p in self.data["parcels"].values() if model.active(p) and not p.get("notes_checked")]
        uids = sorted({e["uid"] for p in todo for e in p["emails"] if e.get("uid") and "note" not in e})
        try:
            mails = await mailbox.fetch_uids(entry.data, uids) if uids else {}
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("Parcels: could not re-read emails for their notes: %r", err)
            return
        for p in todo:
            for e in p["emails"]:
                mail = mails.get(e.get("uid"))
                if mail and "note" not in e:
                    e["note"] = model.email_note(extract(mail.subject, mail.sender, mail.text, mail.sent_at, mail.links))
            p["notes_checked"] = True

    async def _backfill_lines(self, entry: ConfigEntry, limit: int = 3) -> None:
        """Once per parcel recorded before order lines were kept: re-read its emails with the AI for the lines only.
        A few parcels per scan (the AI is slow); an AI failure retries on a later scan."""
        if not self.ai_online:
            return
        todo = [p for p in self.data["parcels"].values() if not p.get("lines_checked") and not p.get("merged_into")]
        if not todo:
            return
        todo = todo[:limit]
        uids = sorted({e["uid"] for p in todo for e in p["emails"] if e.get("uid")})
        try:
            mails = await mailbox.fetch_uids(entry.data, uids) if uids else {}
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("Parcels: could not re-read emails for their order lines: %r", err)
            return
        for p in todo:
            lines = []
            for e in p["emails"]:
                mail = mails.get(e.get("uid"))
                if mail is None or mail.key != e.get("key"):
                    continue
                ex = extract(mail.subject, mail.sender, mail.text, mail.sent_at or dt_util.now(), mail.links)
                try:
                    lines = model.merge_lines(lines, (await self._ai_extract(ex, mail.text)).lines)
                except Exception as err:  # noqa: BLE001 - AI offline: try again later
                    _LOGGER.info("Parcels: order lines for %s not read yet (%s)", model.title(p), err)
                    return
            p["lines"] = model.merge_lines(p.get("lines"), lines)
            p["lines_checked"] = True
            _LOGGER.info("Parcels: %s has %d order line(s)", model.title(p), len(p["lines"]))

    async def _recheck_delivered(self, entry: ConfigEntry) -> None:
        """Once per parcel (per version of this check): re-read the emails behind a "delivered" the rules may have misread."""
        for p in self.data["parcels"].values():    # the first version of this check wrongly undid a real delivery
            if model.active(p) and p.get("delivered_rechecked"):
                model.restore_carrier_delivery(p)
        todo = [p for p in self.data["parcels"].values() if model.active(p) and p.get("status") == "delivered"
                and p.get("status_source") == "email"
                and not (p.get("delivered_rechecked") and p.get("delivered_v5_checked"))]
        uids = sorted({e["uid"] for p in todo for e in p["emails"] if e.get("uid")})
        try:
            mails = await mailbox.fetch_uids(entry.data, uids) if uids else {}
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("Parcels: could not re-read emails to check a delivery: %r", err)
            return
        for p in todo:
            found = [mails.get(e.get("uid")) for e in p["emails"]]
            # Only the emails with the bar can have misled the rules. An email that's gone can't be replayed. Without the
            # bar the delivery may have come from the AI, which the rules alone can't confirm: leave those parcels alone.
            # Same when the email that set "delivered" said "is due to be delivered today" (read as delivered until
            # 2026-11-11). Only that email: a later real delivery email keeps the parcel delivered.
            # Since 2026-12-10 also when today's rules read that email as an earlier status (DPD's "as proof it has been
            # delivered" in its "we're expecting your parcel" email): the rules, not the AI, set that delivery.
            misread = [m for m in found if m and model._dt(p.get("status_at")) == m.sent_at
                       and (rules().to_be_delivered.search(f"{m.subject}\n{m.text}")
                            or extract(m.subject, m.sender, m.text, m.sent_at, m.links).status not in (None, "delivered"))]
            if found and all(found) and (any(rules().progress_bar.search(m.text) for m in found) or misread):
                exs = [extract(m.subject, m.sender, m.text, m.sent_at, m.links) for m in found]
                if model.rebuild_status(p, exs):
                    for e, ex in zip(p["emails"], exs):      # the email list said "Delivered" too
                        e["note"] = model.email_note(ex)
                    _LOGGER.info("Parcels: %s was not delivered after all", model.title(p))
            p["delivered_rechecked"] = p["delivered_v4_checked"] = p["delivered_v5_checked"] = True

    async def _recheck_rule_statuses(self, entry: ConfigEntry) -> None:
        """Once per parcel: replay the rules after they stopped reading "will notify you once it's on the way" as shipped.

        Only parcels whose status came from emails, and only when the rules find a status in every one of them: the AI
        only fills a status the rules leave empty, so then the stored status is the rules' own and can be redone.
        """
        todo = [p for p in self.data["parcels"].values() if model.active(p) and p.get("status_source") == "email"
                and p.get("status") != "delivered" and not (p.get("t17") or {}).get("status")
                and not p.get("rules_v3_checked")]
        uids = sorted({e["uid"] for p in todo for e in p["emails"] if e.get("uid")})
        try:
            mails = await mailbox.fetch_uids(entry.data, uids) if uids else {}
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("Parcels: could not re-read emails to check a status: %r", err)
            return
        for p in todo:
            found = [mails.get(e.get("uid")) for e in p["emails"]]
            if found and all(found):
                exs = [extract(m.subject, m.sender, m.text, m.sent_at, m.links) for m in found]
                old = p.get("status")
                if all(ex.status for ex in exs) and model.rebuild_status(p, exs) and p.get("status") != old:
                    _LOGGER.info("Parcels: %s is %s, not %s", model.title(p), p.get("status"), old)
            p["rules_v3_checked"] = True

    async def _undo_user_deliveries(self, entry: ConfigEntry | None, todo: list[dict] | None = None) -> None:
        """Marking a parcel received also marks it delivered (status_source "user"); when "received" is undone (an
        accidental tap on a dashboard, Nov 2026: a parcel just ordered stayed "Delivered, confirm?" and its "Dispatched"
        email could not move it back), the status comes from its emails again. Parcels whose emails are gone keep it."""
        if todo is None:
            todo = [p for p in self.data["parcels"].values() if model.active(p) and p.get("status") == "delivered"
                    and p.get("status_source") == "user" and p.get("user_delivery_checked") != p.get("status_at")]
        if not todo or entry is None:
            return
        uids = sorted({e["uid"] for p in todo for e in p["emails"] if e.get("uid")})
        try:
            mails = await mailbox.fetch_uids(entry.data, uids) if uids else {}
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("Parcels: could not re-read emails to undo a delivery: %r", err)
            return
        for p in todo:
            found = [mails.get(e.get("uid")) for e in p["emails"]]
            if found and all(found):
                exs = [extract(m.subject, m.sender, m.text, m.sent_at, m.links) for m in found]
                if model.rebuild_status(p, exs):
                    model.restore_carrier_delivery(p)
                    _LOGGER.info("Parcels: %s is %s again (received was undone)", model.title(p), p.get("status"))
            p["user_delivery_checked"] = p.get("status_at")

    async def _split_shipments(self, entry: ConfigEntry) -> None:
        """Once per Amazon parcel (Nov 2026): an order Amazon shipped as several packages was one parcel, so a delayed
        package showed as delivered. Re-read the parcel's emails; with 2+ packages (shipmentId) each gets its own parcel,
        rebuilt by replaying its emails (rules, then the AI as in a normal scan). No events are fired: nothing is news,
        and one "new parcel" notification per piece would only be noise. Parcels the user received or merged are skipped."""
        todo = []
        for p in self.data["parcels"].values():
            if p.get("shipments_checked") or not model.active(p):      # received / merged parcels: the user decided
                continue
            if model.needs_shipment_check(p):
                todo.append(p)
            elif model.active(p) and (p.get("carrier") == "amazon" or model.norm_name(p.get("merchant")).startswith("amazon")):
                _LOGGER.info("Parcels: %s is not checked for several packages (merged by hand)", model.title(p))
                p["shipments_checked"] = True
            else:
                p["shipments_checked"] = True
        uids = sorted({e["uid"] for p in todo for e in p["emails"] if e.get("uid")})
        try:
            mails = await mailbox.fetch_uids(entry.data, uids) if uids else {}
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("Parcels: could not re-read emails to look for several packages: %r", err)
            return
        for p in todo:
            found = [mails.get(e.get("uid")) for e in p["emails"]]
            if not all(found) or any(m.key != e.get("key") for m, e in zip(found, p["emails"])):
                p["shipments_checked"] = True       # an email is gone: it can't be replayed, leave the parcel as it is
                continue
            now = dt_util.now()
            exs = [extract(m.subject, m.sender, m.text, m.sent_at or now, m.links) for m in found]
            replay = []
            for ex, m in zip(exs, found):
                stage = "regex"
                if self.ai_online and len({e.shipment for e in exs if e.shipment}) >= 2:
                    try:
                        ex, stage = await self._ai_extract(ex, m.text), "llm"
                    except Exception as err:  # noqa: BLE001 - AI offline: the email is read again later (pending)
                        _LOGGER.info("Parcels: AI extraction failed during the package split (%s)", err)
                        self.ai_online = False
                replay.append((ex, self._meta(m), stage))
            parts = model.split_by_shipment(self.data, p, replay, now)
            if len(parts) > 1:
                for ex, meta, stage in replay:
                    rec = self.data["emails"].get(meta["key"])
                    if rec is not None:
                        rec.update(stage=stage, pending=self.ai_enabled and stage != "llm")
                self._refresh_pending_flags()
                _LOGGER.info("Parcels: an Amazon order shipped in %d packages is now %d parcels", len(parts), len(parts))

    def _meta(self, mail: mailbox.Mail) -> dict:
        rec = self.data["emails"].get(mail.key) or {}
        return {"key": mail.key, "uid": mail.uid, "date": rec.get("date") or model._iso(mail.sent_at), "subject": mail.subject[:120]}

    def _pending(self) -> list[str]:
        return [k for k, e in self.data["emails"].items() if e.get("pending")]

    async def async_reprocess(self) -> None:
        entry = self._imap_entry()
        if not entry or not self.ai_online:
            return
        async with self._lock:
            keys = sorted(self._pending(), key=lambda k: self.data["emails"][k]["uid"])
            if not keys:
                return
            try:
                mails = await mailbox.fetch_uids(entry.data, [self.data["emails"][k]["uid"] for k in keys])
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Parcels: re-fetch failed: %s", err)
                return
            for k in keys:
                rec = self.data["emails"][k]
                mail = mails.get(rec["uid"])
                if mail is None or mail.key != k:     # deleted from the mailbox: keep the regex result
                    rec["pending"] = False
                    continue
                try:
                    await self._process(mail, force_llm=True)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Parcels: reprocessing uid %s failed", rec["uid"])
                    rec["pending"] = False
                if not self.ai_online:
                    break
            self._refresh_pending_flags()
            await self._mark_read(entry)
        self._changed()

    async def _mark_read(self, entry: ConfigEntry) -> None:
        """Mark fully processed emails as read; those still waiting for the AI stay unread. Failures retry next scan."""
        recs = [e for e in self.data["emails"].values() if not e.get("pending") and not e.get("seen")][:200]
        if not recs:
            return
        try:
            await mailbox.mark_seen(entry.data, [e["uid"] for e in recs])
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Parcels: could not mark emails as read: %s", err)
            return
        for e in recs:
            e["seen"] = True

    async def _process(self, mail: mailbox.Mail, force_llm: bool = False) -> None:
        rec = self.data["emails"].get(mail.key)
        if rec and rec.get("stage") == "llm" and not force_llm:
            return
        if rec and rec.get("stage") in ("regex", "return") and not force_llm and not rec.get("pending"):
            return
        now = dt_util.now()
        ret = returns.parse_return(mail.subject, mail.sender, mail.text, mail.links, mail.images, mail.sent_at or now, rules())
        if ret:
            await self._process_return(mail, ret, rec, now)
            return
        ex = extract(mail.subject, mail.sender, mail.text, mail.sent_at or now, mail.links)
        hinted = ex.is_shipping or bool(rules().shipping_hint.search(ex.subject))
        rec = rec or {"uid": mail.uid, "date": model._iso(ex.sent_at or now), "stage": None, "parcel": None}
        self.data["emails"][mail.key] = rec
        if not hinted:
            rec.update(stage="ignored", pending=False)
            return
        stage = "regex"
        if self.ai_online:
            try:
                ex = await self._ai_extract(ex, mail.text)
                stage = "llm"
            except Exception as err:  # noqa: BLE001 - AI offline, model loading, bad JSON: retry later
                if isinstance(err, ValueError):      # the AI answered, but not with usable JSON: give up after a few tries
                    rec["ai_fails"] = rec.get("ai_fails", 0) + 1
                _LOGGER.info("Parcels: AI extraction failed (%s); will retry", err)
                self.ai_online = False
                self._changed(save=False)
        parcel, events = model.apply_extraction(
            self.data, ex, {"key": mail.key, "uid": mail.uid, "date": rec["date"], "subject": ex.subject[:120]},
            now, stage)
        waiting = self.ai_enabled and stage != "llm" and rec.get("ai_fails", 0) < MAX_AI_FAILS
        rec.update(stage=stage if parcel or stage == "llm" else "ignored", pending=waiting,
                   parcel=parcel["id"] if parcel else rec.get("parcel"))
        if parcel:
            parcel["details_pending"] = waiting
            self._set_ship_to(parcel, ex.ship_to)
            parcel["ship_to_checked"] = True
        self._fire(events)

    async def _process_return(self, mail: mailbox.Mail, ret: dict, rec: dict | None, now: datetime) -> None:
        """A return request or refund email: update the returns and skip the shipping pipeline."""
        self.data["emails"][mail.key] = (rec or {"uid": mail.uid, "date": model._iso(mail.sent_at or now)}) | {
            "stage": "return", "parcel": None, "pending": False}
        recent = now - (mail.sent_at or now) < timedelta(days=3)     # the first run reads months of old mail
        if ret["kind"] == "undelivered":
            await self._process_undelivered(ret, now, recent)
            return
        events = returns.apply_return(self.data, ret, mail.key, now, announce=recent)
        r = returns.find_by_email(self.data, mail.key)
        if ret["kind"] == "request" and r and r["status"] == "open" and ret.get("qr_url") and not r.get("qr_file"):
            await self._download_qr(r, ret["qr_url"])
        if ret["kind"] == "request" and r and r["status"] == "open":
            await self._find_product_image(r)
        self._fire_returns(events)

    async def _process_undelivered(self, ret: dict, now: datetime, announce: bool) -> None:
        """Refunded because the carrier sent the parcel back: close it, or note the items of it that never came."""
        p = model.apply_undelivered(self.data, ret["order"], ret["items"], now)
        if announce:
            self.hass.bus.async_fire(EVENT, {
                "kind": "undelivered", "parcel_id": p["id"] if p else None,
                "title": ", ".join(ret["items"]) or (model.title(p) if p else "Parcel"),
                "line": "Could not be delivered, sent back" + (f" · refund {ret['refund']}" if ret.get("refund") else ""),
                "order": ret["order"], "refund": ret.get("refund"),
                "status": model.status_text(p) if p else "Undeliverable, refunded"})
        self._changed()
        if p and p.get("undeliverable"):
            await self._t17_archive(p)

    async def _find_product_image(self, r: dict) -> None:
        """A return whose email had no item photo (Amazon hides some): look for it once on the item's web page. Blocked,
        no photo or any error = no photo (dashboards show their generic icon). Only pages built from the rules'
        product_page templates are opened, redirects must stay on that host, and the photo must be a product_image."""
        if r.get("product_image_url") or r.get("image_lookup"):
            return
        pages = returns.product_pages(rules(), r.get("asin"))
        if not pages:
            return
        r["image_lookup"] = "none"
        for page in pages:
            host = urlparse(page).hostname
            try:
                async with asyncio.timeout(RETURN_PAGE_TIMEOUT):
                    resp = await async_get_clientsession(self.hass).get(
                        page, max_redirects=3,
                        headers={"User-Agent": RETURN_PAGE_USER_AGENT, "Accept": "text/html", "Accept-Language": "en"})
                    if resp.status != 200:
                        raise ValueError(f"HTTP {resp.status}")
                    if resp.url.host != host:
                        raise ValueError(f"redirected to {resp.url.host}")
                    body = bytearray()
                    while len(body) < RETURN_PAGE_MAX_BYTES and (chunk := await resp.content.read(65536)):
                        body += chunk
                url = returns.image_from_product_page(rules(), bytes(body).decode(resp.charset or "utf-8", "replace"))
                if not url:
                    raise ValueError("no photo on the page (blocked?)")
            except Exception as err:  # noqa: BLE001 - network, timeout, robot check page
                why = str(err) if isinstance(err, ValueError) else type(err).__name__
                _LOGGER.info("Parcels: no item photo for return %s from %s: %s", r["id"], page, why)
                continue
            r.update(product_image_url=url, image_lookup="page")
            return

    def _qr_path(self, rid: str, ext: str = "png") -> str:
        if not re.fullmatch(r"[0-9a-f]{8}", rid or "") or ext not in ("png", "jpg"):
            raise ValueError("bad return id")
        return self.hass.config.path(".storage", RETURN_QR_DIR, f"{rid}.{ext}")

    def _qr_file_path(self, r: dict) -> str:
        """The stored picture of a return (its qr_file is <id>.png or <id>.jpg)."""
        return self._qr_path(r["id"], (r.get("qr_file") or "").rpartition(".")[2])

    async def async_set_qr(self, r: dict, path: str) -> None:
        """parcels.set_return_qr: use a picture from the user's disk (a PNG or JPEG of at most 2 MB) as the QR code."""
        if not self.hass.config.is_allowed_path(path):
            raise ServiceValidationError(f"Path {path} is not allowed; add its folder to allowlist_external_dirs")

        def read() -> bytes:
            with open(path, "rb") as f:
                return f.read(QR_MAX_BYTES + 1)
        try:
            body = await self.hass.async_add_executor_job(read)
        except OSError as err:
            raise ServiceValidationError(f"Cannot read {path}: {err.strerror or type(err).__name__}") from err
        if len(body) > QR_MAX_BYTES:
            raise ServiceValidationError("The picture is larger than 2 MB")
        ext = "png" if body.startswith(b"\x89PNG\r\n\x1a\n") else "jpg" if body.startswith(b"\xff\xd8\xff") else None
        if ext is None:
            raise ServiceValidationError("The file is not a PNG or JPEG picture")
        old = r.get("qr_file")
        await self.hass.async_add_executor_job(self._write_file, self._qr_path(r["id"], ext), body)
        r.update(qr_file=f"{r['id']}.{ext}", updated=model._iso(dt_util.now()))
        if old and old != r["qr_file"]:
            await self.hass.async_add_executor_job(self._delete_files, [self._qr_path(r["id"], old.rpartition(".")[2])])
        self._changed()

    async def _download_qr(self, r: dict, url: str) -> None:
        """Save the QR picture now: its link expires after a week. Failure leaves qr_file empty (the return code link is
        the fallback). The file sits under .storage, never under www/."""
        shown = url.split("?", 1)[0]
        try:
            async with asyncio.timeout(RETURN_QR_TIMEOUT):
                resp = await async_get_clientsession(self.hass).get(url, allow_redirects=False)
                if resp.status != 200:
                    raise ValueError(f"HTTP {resp.status}")
                body = await resp.read()
            if not body.startswith(b"\x89PNG") or len(body) > QR_MAX_BYTES:
                raise ValueError("not a PNG picture")
            await self.hass.async_add_executor_job(self._write_file, self._qr_path(r["id"]), body)
        except Exception as err:  # noqa: BLE001 - network, timeout, expired link, disk
            why = str(err) if isinstance(err, ValueError) else type(err).__name__      # aiohttp errors can carry the URL
            _LOGGER.warning("Parcels: could not save the QR code of return %s from %s: %s", r["id"], shown, why)
            return
        r["qr_file"] = f"{r['id']}.png"

    @staticmethod
    def _write_file(path: str, body: bytes) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(body)

    @staticmethod
    def _delete_files(paths: list[str]) -> None:
        for path in paths:
            try:
                os.remove(path)
            except OSError:
                pass

    def _refresh_pending_flags(self) -> None:
        pending = {e.get("parcel") for e in self.data["emails"].values() if e.get("pending")}
        for p in self.data["parcels"].values():
            p["details_pending"] = p["id"] in pending

    # ---------------------------------------------------------------- 17TRACK
    async def async_track(self) -> None:
        profile = await self._t17()
        if not profile:
            return
        now = dt_util.now()
        try:
            for p in [p for p in list(self.data["parcels"].values()) if model.active(p) and p["tracking"]]:
                if p.get("carrier") == "amazon" or p["tracking"][0].startswith("TBA"):
                    continue
                for number in p["tracking"]:       # every number: a merged parcel has the export + last-mile ones
                    if number not in model.t17_registered(p):
                        await self._t17_add(profile, p, number)
            packages = await profile.packages(show_archived=False)
        except Exception as err:  # noqa: BLE001 - cloud API hiccups: next tick
            _LOGGER.warning("Parcels: 17TRACK sync failed: %s", err)
            self._t17_reset()                  # own mode: log in again next time (expired session)
            return
        rows = await self._last_mile_rows(now)
        by_number = {}
        for pk in packages:
            at = pk.timestamp if isinstance(pk.timestamp, datetime) else (
                dt_util.parse_datetime(str(pk.timestamp)) if pk.timestamp else None)
            if at and at.tzinfo is None:
                at = at.replace(tzinfo=dt_util.UTC)
            by_number[normalise_tracking(pk.tracking_number)] = SimpleNamespace(   # the library's packages are frozen
                status=pk.status, info_text=pk.info_text, location=pk.location, timestamp=at)
        async with self._lock:
            events = []
            for p in list(self.data["parcels"].values()):
                if not model.active(p) and not (p.get("cancelled_at") and not p.get("received_at") and not p.get("merged_into")):
                    continue
                for number in p["tracking"]:       # already in the account: re-adding it only returns an error code
                    if number in by_number and number not in model.t17_registered(p):
                        self._t17_registered_now(p, number)
                picked = model.pick_t17(p, by_number)     # the most recently updated of the parcel's numbers
                if not picked:
                    continue
                number, pk = picked
                if p["t17"].get("number") != number:
                    _LOGGER.info("Parcels: %s follows 17TRACK number %s", p["id"], number)
                    p["t17"]["number"] = number
                    p["t17"].pop("at", None)             # take the new number's event even if it is not newer
                events += model.apply_t17(p, str(pk.status), pk.info_text, pk.timestamp, pk.location, now)
                if str(pk.status).lower() == "not found" and not p["t17"].get("carrier_set") \
                        and now - model._dt(p["t17"].get("added") or p["created"]) > CARRIER_FIX_AFTER:
                    await self._t17_set_carrier(profile, p, number)
            for src, dst in model.last_mile_links(self.data, rows):
                _LOGGER.info("Parcels: Ship24 links %s to %s: merged",
                             self.data["parcels"][src]["tracking"][0], self.data["parcels"][dst]["tracking"][0])
                model.merge(self.data, src, dst, now, "last_mile")
            self._fire(events)
        self._changed()

    async def _last_mile_rows(self, now: datetime) -> list[dict]:
        """Ship24's record of each candidate parcel, raw: {"number": number, "detail": json text}.

        When an export carrier hands a parcel to a local one (4PX -> Evri, Nov 2026), Ship24 lists both numbers on the
        shipment ("Handled by"; API: shipment.trackingNumbers). 17TRACK knows it too but only shows it on its website
        (signed requests) or its paid API. The record is searched whole for other parcels' numbers by
        model.last_mile_links(). Only when a carrier email named no shop (model.export_candidates). Needs a Ship24
        API key in the Parcels settings (free plan: 10 parcels a month; a parcel looked up again is the same tracker). Each candidate at most every LAST_MILE_EVERY after a lookup that
        answered; the outcome is in sensor.parcels_in_flight (attribute last_mile)."""
        cands = [p for p in model.export_candidates(self.data, now)    # only while a shop-less carrier parcel waits
                 if not p.get("last_mile_at") or now - model._dt(p["last_mile_at"]) > LAST_MILE_EVERY]
        if not cands:
            return []
        key = (self.entry.data.get(CONF_SHIP24_KEY) or self.entry.options.get(CONF_SHIP24_KEY) or "").strip()
        if not key:
            self.last_mile = "no Ship24 API key (Parcels settings)"
            return []
        session = async_get_clientsession(self.hass)
        rows, errors = [], []
        for p in cands:
            number = p["tracking"][0]
            try:
                async with session.post(f"{SHIP24_URL}/trackers/track", json={"trackingNumber": number}, timeout=30,
                                        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}) as r:
                    body = await r.json(content_type=None)
                    if r.status >= 400:
                        raise HomeAssistantError(f"HTTP {r.status} {json.dumps((body or {}).get('errors'))[:100]}")
            except Exception as err:  # noqa: BLE001 - cloud API: retried at the next sync (15 min)
                errors.append(f"{number}: {str(err)[:100]}")
                continue
            rows.append({"number": number, "detail": json.dumps(body)})
            p["last_mile_at"] = model._iso(now)       # only a lookup that answered counts
        self.last_mile = f"Ship24: {len(rows)}/{len(cands)} read {now:%d %b %H:%M}" + (f"; {errors[0]}" if errors else "")
        if errors:
            _LOGGER.warning("Parcels: Ship24 lookup failed: %s", "; ".join(errors))
        return rows

    def _t17_registered_now(self, p: dict, number: str) -> None:
        p["t17"]["numbers"] = sorted(model.t17_registered(p) | {number})
        p["t17"].update(registered=True, added=p["t17"].get("added") or model._iso(dt_util.now()))

    async def _t17_add(self, profile, p: dict, number: str) -> None:
        code = self._carrier_code(p, number)
        kwargs = {"first_carrier": code} if code and "first_carrier" in inspect.signature(profile.add_package).parameters else {}
        try:
            await profile.add_package(number, model.title(p)[:40], **kwargs)
        except Exception as err:  # noqa: BLE001
            if "exist" not in str(err).lower():     # network / quota: retry on the next sync (max 10 tries)
                p["t17"]["add_failures"] = p["t17"].get("add_failures", 0) + 1
                if p["t17"]["add_failures"] < 10:
                    _LOGGER.info("Parcels: 17TRACK add %s failed: %s", number, err)
                    return
            kwargs = {}                              # already in the account: carrier fixed later if needed
        self._t17_registered_now(p, number)
        if number == model.main_number(p):
            p["t17"]["carrier_set"] = bool(kwargs)

    async def _t17_set_carrier(self, profile, p: dict, number: str) -> None:
        code = self._carrier_code(p, number)
        p["t17"]["carrier_set"] = True
        if not code or not hasattr(profile, "set_carrier_by_tracking_number"):
            return
        try:
            await profile.set_carrier_by_tracking_number(number, first_carrier=code)
            _LOGGER.info("Parcels: 17TRACK carrier for %s set to %s", number, code)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Parcels: 17TRACK set carrier %s failed: %s", number, err)

    @staticmethod
    def _carrier_code(p: dict, number: str) -> int | None:
        """The parcel carrier's 17TRACK code, only for a number in that carrier's format: a merged parcel's export
        number (4PX...) is not the last-mile carrier's (Evri), and 17TRACK errors when told it is."""
        if p.get("carrier") not in rules().carriers or not model.fits_carrier(p["carrier"], number):
            return None
        return rules().carriers[p["carrier"]][1]

    async def _t17_archive(self, p: dict) -> None:
        profile = await self._t17()
        if not profile or not model.t17_registered(p):
            return
        for number in p["tracking"]:
            try:
                await profile.archive_package(number)
            except Exception as err:  # noqa: BLE001
                _LOGGER.info("Parcels: 17TRACK archive %s: %s", number, err)

    # ---------------------------------------------------------------- shop order page (orders without a number)
    def _shop_option(self, key: str):
        return self.entry.options.get(key, SHOP_DEFAULTS[key])

    async def async_shop_check(self) -> None:
        """Open the order page of orders still without a tracking number (see shop.py), when switched on."""
        if not self._shop_option(CONF_SHOP_CHECK) or self._shop_running:
            return
        self._shop_running = True
        try:
            await self._shop_check()
        finally:
            self._shop_running = False

    async def _shop_check(self) -> None:
        limits = [float(self._shop_option(k)) for k in (CONF_SHOP_START, CONF_SHOP_EVERY, CONF_SHOP_STOP)]
        found = False
        for p in list(self.data["parcels"].values()):
            due = model.shop_check_due(p, dt_util.now(), *limits)
            if due is None:
                continue
            if due == "check":
                # recorded before the visit, so a crash or restart cannot turn into a visit every time
                model.shop_check_result(p, shop.RETRY, "started", dt_util.now(), False)
                await self.async_flush()
            res = await shop.check(p["shop_order_url"]) if due == "check" else shop.Result(shop.NOT_YET, reason="gave up")
            now = dt_util.now()
            async with self._lock:
                if not model.needs_tracking(p) or p["id"] not in self.data["parcels"]:     # an email was faster
                    continue
                if due == "check":
                    p["shop_check"]["tries"] -= 1          # shop_check_result counts it again, with its outcome
                # the page's own order code (also in its address) is not a tracking number
                if res.outcome == shop.FOUND and (model.same_tracking(res.number, normalise_tracking(p.get("order") or ""))
                                                  or res.number in normalise_tracking(p["shop_order_url"])):
                    res = shop.Result(shop.NOT_YET, reason="only the order number on the page")
                if res.outcome == shop.FOUND:
                    # a carrier's own email may have made a parcel of this number already: join it to the order
                    other = next((o for o in self.data["parcels"].values()
                                  if o is not p and model.active(o) and not o.get("order")
                                  and any(model.same_tracking(res.number, t) for t in o["tracking"])), None)
                    blocked = any(o is not p and model.active(o) and o.get("order")
                                  and any(model.same_tracking(res.number, t) for t in o["tracking"])
                                  for o in self.data["parcels"].values())
                    try:
                        if other and not blocked:
                            model.merge(self.data, other["id"], p["id"], now, "page")
                            _LOGGER.info("Parcels: %s joined %s (%s)", other["id"], p["id"], model.MERGE_HOW["page"])
                            if p.get("flagged") and p.get("flag_reason") == model.NO_TRACKING_REASON:
                                p.update(flagged=False, flag_reason=None, flag_cleared_at=model._iso(now))
                        else:
                            model.add_tracking(self.data, p, res.number, now, "shop")
                    except ValueError as err:
                        res = shop.Result(shop.UNREADABLE, reason=str(err))
                done = res.outcome in (shop.FOUND, shop.UNREADABLE) or due == "give_up"
                _LOGGER.info("Parcels: order page of %s: %s%s", model.title(p), res.outcome,
                             f" ({res.reason})" if res.reason else "")
                # only a Shopify order page is worth asking about; another shop's page may need a login or a browser
                flagged = model.shop_check_result(p, res.outcome, res.reason, now, done,
                                                  bool(SHOPIFY_ORDER.match(p["shop_order_url"])))
                self._fire([("follow_up", p)] if flagged else [])
            found = found or res.outcome == shop.FOUND
            self._changed()
        if found:
            await self.async_track()

    async def async_add_tracking(self, p: dict, number: str) -> None:
        """A number the user typed (dashboard, action)."""
        value = valid_tracking(number)
        if not value:
            raise HomeAssistantError("That does not look like a tracking number (8 to 34 letters and digits)")
        async with self._lock:
            try:
                model.add_tracking(self.data, p, value, dt_util.now(), "user")
            except ValueError as err:
                raise HomeAssistantError(str(err)) from err
        self._changed()
        await self.async_track()

    # ---------------------------------------------------------------- housekeeping
    def _housekeeping(self) -> None:
        now = dt_util.now()
        events = []
        for p in self.data["parcels"].values():
            if model.check_follow_up(p, now.date(), now):
                events.append(("follow_up", p))
        model.backfill_merges(self.data)
        for src, dst in model.merge_order_twins(self.data, now):
            _LOGGER.info("Parcels: %s joined %s (same order)", src, dst)
        for src, dst, how in model.timing_pairs(self.data, now):
            model.merge(self.data, src, dst, now, how)
            _LOGGER.info("Parcels: %s joined %s (%s)", src, dst, model.MERGE_HOW[how])
        model.purge(self.data, now)
        gone = [self._qr_file_path(r) for r in returns.purge(self.data, now)
                if r.get("qr_file") and re.fullmatch(r"[0-9a-f]{8}\.(?:png|jpg)", r["qr_file"])]
        if gone:
            self.hass.async_add_executor_job(self._delete_files, gone)
        cutoff = now - timedelta(days=EMAIL_RECORD_DAYS)
        for k in [k for k, e in self.data["emails"].items() if (model._dt(e.get("date")) or now) < cutoff]:
            del self.data["emails"][k]
        self._fire(events)

    # ---------------------------------------------------------------- views
    def rows(self) -> list[dict]:
        today = dt_util.now().date()
        return [model.view(p, today) for p in sorted((p for p in self.data["parcels"].values() if model.active(p)),
                                                    key=lambda p: model.sort_key(p, today))]

    def received_recent(self) -> list[dict]:
        today = dt_util.now().date()
        return [model.view(p, today) for p in self.data["parcels"].values()
                if p.get("received_at") and not p.get("cancelled_at") and not p.get("merged_into")]

    def summary(self) -> dict[str, Any]:
        today = dt_util.now().date().isoformat()
        act = [p for p in self.data["parcels"].values() if model.active(p)]
        home = [p for p in act if not p.get("elsewhere")]     # parcels going to another address don't count here
        return {
            # still coming to the door today (dashboards): out for delivery (even without a date) or
            # due today; not delivered, received or waiting at a pickup point
            "arriving_today": sum(1 for p in home if not model.closed(p) and p.get("status") not in ("delivered", "pickup")
                                  and (model.out_today(p, dt_util.now().date()) or p.get("eta_date") == today)),
            # carrier said so, or with the carrier and due today (no "out for delivery" email on the day)
            "out_for_delivery": sum(1 for p in home if model.out_today(p, dt_util.now().date())),
            "delivered_to_confirm": sum(1 for p in act if p.get("status") == "delivered"),
            "follow_up": sum(1 for p in act if p.get("flagged")),
            "details_pending": sum(1 for p in act if p.get("details_pending")),
            "more": max(0, len(act) - SLOTS),
            # for the welcome-back page: what was delivered when (14 days)
            "delivered_log": [{"title": model.title(p), "at": p["delivered_at"]} for p in self.data["parcels"].values()
                              if p.get("delivered_at") and not p.get("cancelled_at") and not p.get("merged_into")],
            "last_scan": model._iso(self.last_scan), "last_error": self.last_error, "last_mile": self.last_mile,
        }

    def delivered(self, since) -> list[dict]:
        return model.delivered_since(self.data, since)

    # ---------------------------------------------------------------- returns
    def return_rows(self) -> list[dict]:
        """The returns list as dashboard rows (open, dropped off, recently refunded); the first RETURN_SLOTS fill the slots."""
        now = dt_util.now()
        return [returns.view(r, now.date()) for r in returns.listed_returns(self.data, now)]

    def resolve_return(self, return_id: str | None = None, slot: int | None = None) -> dict:
        rets = returns.returns_of(self.data)
        if return_id and return_id in rets:
            return rets[return_id]
        if slot:
            rows = self.return_rows()
            if 1 <= slot <= len(rows):
                return rets[rows[slot - 1]["id"]]
        raise HomeAssistantError(f"No return {return_id or f'in slot {slot}'}")

    def async_returned(self, r: dict) -> None:
        self._fire_returns(returns.mark_returned(self.data, r["id"], dt_util.now()))
        self._changed()

    def async_refunded(self, r: dict) -> None:
        self._fire_returns(returns.mark_refunded(self.data, r["id"], dt_util.now()))
        self._changed()

    async def async_qr_bytes(self, r: dict) -> bytes | None:
        if not r.get("qr_file"):
            return None

        def read() -> bytes | None:
            try:
                with open(self._qr_file_path(r), "rb") as f:
                    return f.read()
            except (OSError, ValueError):
                return None
        return await self.hass.async_add_executor_job(read)

    @staticmethod
    def _dropped_off_line(r: dict) -> str:
        if r.get("refund_by"):
            d = date.fromisoformat(r["refund_by"])
            return f"Dropped off, refund by {d:%a} {d.day} {d:%b}"
        return "Dropped off"

    def _fire_returns(self, events: list[tuple[str, dict]]) -> None:
        for kind, r in events:
            line = {"return_new": f"Drop off by {r['deadline']}" if r.get("deadline") else "Return requested",
                    "return_refunded": f"Refund {r['refund']}" if r.get("refund") else "Refunded",
                    "return_returned": self._dropped_off_line(r)}[kind]
            self.hass.bus.async_fire(EVENT, {"kind": kind, "return_id": r["id"], "title": r.get("item"), "line": line,
                                             "order": r.get("order"), "deadline": r.get("deadline"),
                                             "refund": r.get("refund"), "status": r["status"]})
        if events:
            self._changed()

    # ---------------------------------------------------------------- actions
    def resolve(self, parcel_id: str | None = None, slot: int | None = None) -> dict:
        if parcel_id and parcel_id in self.data["parcels"]:
            return self.data["parcels"][parcel_id]
        if slot:
            rows = self.rows()
            if 1 <= slot <= len(rows):
                return self.data["parcels"][rows[slot - 1]["parcel_id"]]
        raise HomeAssistantError(f"No parcel {parcel_id or f'in slot {slot}'}")

    async def async_received(self, p: dict, received: bool = True) -> None:
        now = dt_util.now()
        p.update(received_at=model._iso(now) if received else None, flagged=False if received else p["flagged"],
                 updated=model._iso(now))
        if received and p.get("status") != "delivered":
            model.set_status(p, "delivered", now, "user")
        self._fire([("received" if received else "unreceived", p)])
        if not received and p.get("status_source") == "user":
            await self._undo_user_deliveries(self._imap_entry(), [p])
        self._changed()
        if received:
            await self._t17_archive(p)

    async def async_cancelled(self, p: dict, cancelled: bool = True) -> None:
        """The order was cancelled (or undo): the parcel leaves the list and nothing is tracked or announced for it.
        It is purged after KEEP_RECEIVED, never into the delivered archive."""
        now = dt_util.now()
        p.update(cancelled_at=model._iso(now) if cancelled else None, undeliverable=False, flagged=False if cancelled else p["flagged"],
                 flag_reason=None if cancelled else p.get("flag_reason"), updated=model._iso(now))
        self._fire([("cancelled" if cancelled else "uncancelled", p)])
        self._changed()
        if cancelled:
            await self._t17_archive(p)

    def follow_up(self, p: dict, flag: bool | None = None, reason: str | None = None) -> None:
        flag = not p.get("flagged") if flag is None else flag
        now = dt_util.now()
        p.update(flagged=flag, flag_reason=((reason or "").strip()[:60] or p.get("flag_reason") or "Follow up") if flag else None,
                 flag_cleared_at=None if flag else model._iso(now), updated=model._iso(now))
        self._changed()

    def merge(self, source: dict, target: dict) -> None:
        model.merge(self.data, source["id"], target["id"], dt_util.now())
        self._changed()

    async def async_remove(self, p: dict) -> None:
        del self.data["parcels"][p["id"]]
        self._changed()
        await self._t17_archive(p)

    def update_fields(self, p: dict, title: str | None = None, due: date | None = None,
                      tracking: str | None = None) -> None:
        if title is not None:
            p["title"] = title.strip() or None
        if due is not None:
            p.update(eta_date=due.isoformat(), eta_window=None, eta_at=model._iso(dt_util.now()))
        if tracking:
            t = normalise_tracking(tracking)
            if p.get("flag_reason") == model.NO_TRACKING_REASON:      # what the flag asked for
                p.update(flagged=False, flag_reason=None)
            if t not in p["tracking"]:
                p["tracking"].append(t)                # added to 17TRACK at the next sync (t17_registered)
        p["updated"] = model._iso(dt_util.now())
        self._changed()

    def add_manual(self, title: str, due: date | None, tracking: str | None) -> dict:
        now = dt_util.now()
        p = model.new_parcel(now)
        p.update(title=title.strip() or "Parcel", manual=True)
        self.data["parcels"][p["id"]] = p
        self.update_fields(p, due=due, tracking=tracking)
        return p

    # ---------------------------------------------------------------- plumbing
    def _fire(self, events: list[tuple[str, dict]]) -> None:
        today = dt_util.now().date()
        for kind, p in events:
            v = model.view(p, today)
            self.hass.bus.async_fire(EVENT, {"kind": kind, "parcel_id": p["id"], "title": v["title"], "line": v["line"],
                                             "status": v["status"], "flag_reason": p.get("flag_reason"), "url": v["url"],
                                             "elsewhere": v["elsewhere"]})

    @callback
    def _changed(self, save: bool = True) -> None:
        if save:
            self._store.async_delay_save(lambda: self.data, 2)
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)
