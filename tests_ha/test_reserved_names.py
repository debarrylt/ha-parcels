"""Home Assistant imports `<integration>/llm.py` as an LLM tools platform, so none of our own modules may have that name."""
from importlib.util import find_spec


def test_no_module_named_llm():
    assert find_spec("custom_components.parcels.llm") is None
