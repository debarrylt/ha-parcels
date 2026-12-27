"""ETA of a delayed package: "Now arriving tomorrow. Previously expected 27 November" is due tomorrow. Made-up data."""
import sys
import types
from datetime import date, datetime, timezone
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "custom_components" / "parcels"
if "parcels_core" not in sys.modules:      # normally set up by conftest.py
    pkg = types.ModuleType("parcels_core")
    pkg.__path__ = [str(PKG)]
    sys.modules["parcels_core"] = pkg
from parcels_core import email_ai as L  # noqa: E402
from parcels_core import model as M  # noqa: E402
from parcels_core import parser as P  # noqa: E402

SENDER = "Amazon.co.uk <shipment-tracking@amazon.co.uk>"


def t(day, hour=12):
    return datetime(2026, 11, day, hour, 0, tzinfo=timezone.utc)


def test_now_arriving_tomorrow_beats_previously_expected():
    body = "Your package is delayed\nNow arriving tomorrow\nPreviously expected 27 November\nWe're sorry for the delay.\n"
    ex = P.extract("Delivery update: 'Blue Widget...'", SENDER, body, t(28), [])
    assert ex.eta_date == date(2026, 11, 29)
    assert M.email_note(ex) == "Delayed · new date Sun 29 Nov"
    ex = P.extract("Delivery update: 'Blue Widget...'", SENDER, body.replace("tomorrow", "Tuesday"), t(23), [])
    assert ex.eta_date == date(2026, 11, 24)
    ex = P.extract("Delivery update: 'Blue Widget...'", SENDER,
                   "Now arriving 3 December\nPreviously expected 27 November\n", t(26), [])
    assert ex.eta_date == date(2026, 12, 3)
    ex = P.extract("Delivery update: 'Blue Widget...'", SENDER, "Delayed. Previously expected 27 November\n", t(26), [])
    assert ex.eta_date is None


def test_ai_prompt_says_the_new_date_wins():
    assert "previously expected" in L.SYSTEM.lower()
