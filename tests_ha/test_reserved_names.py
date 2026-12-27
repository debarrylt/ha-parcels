"""Home Assistant imports `<integration>/llm.py` as an LLM tools platform, so none of our own modules may have that name."""
from pathlib import Path


def test_no_module_named_llm():
    package = Path(__file__).parent.parent / "custom_components" / "parcels"
    assert (package / "manifest.json").exists()
    assert not (package / "llm.py").exists()
