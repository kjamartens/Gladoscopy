"""`api/ops/rt.py`'s kwarg metadata carries the conditional-parameter keys."""
import sys
import types

import pytest

from glados_pycromanager.api.ops import rt
from glados_pycromanager.autonomous import registry


@pytest.fixture
def fake_module(monkeypatch):
    module = types.ModuleType("FakeApiCondNode")
    module.__function_metadata__ = lambda: {"Node": {
        "required_kwargs": [{"name": "r", "type": int, "default": 3}],
        "optional_kwargs": [
            {"name": "mode", "type": str, "default": "a", "choices": ["a", "b"]},
            {"name": "x", "type": float, "default": 1.0, "visible_if": {"mode": "b"}},
            {"name": "on", "type": bool, "default": True, "restart_on_change": True},
        ]}}
    monkeypatch.setitem(sys.modules, "FakeApiCondNode", module)
    registry.clear_metadata_cache()
    yield
    registry.clear_metadata_cache()


def test_conditional_keys_are_exposed(fake_module):
    meta = {k["name"]: k for k in rt._kwargs_meta("FakeApiCondNode.Node")}
    assert meta["mode"]["choices"] == ["a", "b"] and meta["mode"]["visible_if"] is None
    assert meta["x"]["visible_if"] == {"mode": "b"} and meta["x"]["choices"] is None
    assert meta["on"]["restart_on_change"] is True and meta["r"]["restart_on_change"] is False
