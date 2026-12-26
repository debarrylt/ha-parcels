"""Legacy mode borrows the ollama integration's server and the model chosen there."""
from homeassistant.config_entries import ConfigEntryState
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.parcels.const import DEFAULT_OLLAMA_MODEL, DOMAIN
from custom_components.parcels.manager import ParcelsManager

URL = "http://ollama.example:11434"


def _sub(kind, model):
    return {"data": {"model": model}, "subentry_type": kind, "title": kind, "unique_id": None}


def _model(hass, *subs):
    parcels = MockConfigEntry(domain=DOMAIN, data={})
    manager = ParcelsManager.__new__(ParcelsManager)
    manager.hass, manager.entry, manager.own = hass, parcels, False
    entry = MockConfigEntry(domain="ollama", data={"url": URL}, subentries_data=subs, state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    url, key, model = manager._ollama()
    assert (url, key) == (URL, None)
    return model


async def test_model_of_the_conversation_agent(hass):
    assert _model(hass, _sub("conversation", "new-model:1b")) == "new-model:1b"


async def test_the_ai_task_model_comes_first(hass):
    assert _model(hass, _sub("conversation", "chat:1b"), _sub("ai_task_data", "tasks:2b")) == "tasks:2b"


async def test_default_without_a_model_there(hass):
    assert _model(hass) == DEFAULT_OLLAMA_MODEL
