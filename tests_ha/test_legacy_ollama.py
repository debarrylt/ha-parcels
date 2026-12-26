"""Legacy mode borrows the ollama integration's server and the model chosen there."""
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.parcels.const import DEFAULT_OLLAMA_MODEL, DOMAIN
from custom_components.parcels.manager import ParcelsManager

URL = "http://ollama.example:11434"


def _sub(kind, model, **data):
    return {"data": {"model": model, **data}, "subentry_type": kind, "title": kind, "unique_id": None}


def _ollama(hass, *subs):
    parcels = MockConfigEntry(domain=DOMAIN, data={})
    manager = ParcelsManager.__new__(ParcelsManager)
    manager.hass, manager.entry, manager.own = hass, parcels, False
    entry = MockConfigEntry(domain="ollama", data={"url": URL}, subentries_data=subs)
    manager._loaded = {"ollama": entry}.get     # not added to hass: it was never set up, so it can't be unloaded
    url, key, model, num_ctx = manager._ollama()
    assert (url, key) == (URL, None)
    return model, num_ctx


def _model(hass, *subs):
    return _ollama(hass, *subs)[0]


async def test_model_of_the_conversation_agent(hass):
    assert _model(hass, _sub("conversation", "new-model:1b")) == "new-model:1b"


async def test_the_ai_task_model_comes_first(hass):
    assert _model(hass, _sub("conversation", "chat:1b"), _sub("ai_task_data", "tasks:2b")) == "tasks:2b"


async def test_default_without_a_model_there(hass):
    assert _model(hass) == DEFAULT_OLLAMA_MODEL


async def test_context_size_follows_the_agent_but_never_below_an_emails_need(hass):
    assert _ollama(hass, _sub("conversation", "m:1b", num_ctx=32768.0)) == ("m:1b", 32768)
    assert _ollama(hass, _sub("conversation", "m:1b", num_ctx=2048.0)) == ("m:1b", 8192)
    assert _ollama(hass, _sub("conversation", "m:1b")) == ("m:1b", 8192)
