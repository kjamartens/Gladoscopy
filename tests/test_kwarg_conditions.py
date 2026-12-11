"""Pure rules behind conditional node parameters (autonomous/kwarg_conditions.py)."""
from glados_pycromanager.autonomous import kwarg_conditions as kc

ENTRY = {
    "required_kwargs": [{"name": "radius", "type": int, "default": 3}],
    "optional_kwargs": [
        {"name": "mode", "type": str, "default": "a", "choices": ["a", "b", "c"]},
        {"name": "onlyA", "type": float, "default": 1.0, "visible_if": {"mode": "a"}},
        {"name": "bOrC", "type": float, "default": 1.0, "visible_if": {"mode": ["b", "c"]}},
        {"name": "render", "type": bool, "default": True, "restart_on_change": True},
        {"name": "sigma", "type": float, "default": 1.0, "visible_if": {"render": True}},
        {"name": "both", "type": int, "default": 0, "visible_if": {"render": True, "mode": "a"}},
        {"name": "deep", "type": int, "default": 0, "visible_if": {"sigma": 2.0}},
        {"name": "typo", "type": int, "default": 0, "visible_if": {"noSuchKwarg": 1}},
    ],
}


def test_defaults_decide_when_nothing_is_set():
    vis = kc.visibility_map(ENTRY, {})
    assert vis["radius"] and vis["mode"] and vis["render"]
    assert vis["onlyA"] and not vis["bOrC"]
    assert vis["sigma"] and vis["both"]
    assert not vis["deep"]          # sigma default 1.0 != 2.0
    assert vis["typo"]              # unknown controller never hides


def test_bool_strings_and_choice_any_of():
    vis = kc.visibility_map(ENTRY, {"render": "False", "mode": "c"})
    assert not vis["sigma"] and not vis["both"]
    assert not vis["onlyA"] and vis["bOrC"]


def test_numbers_compare_as_numbers():
    assert kc.visibility_map(ENTRY, {"sigma": "2"})["deep"]


def test_hidden_controller_hides_its_dependents():
    # sigma matches 2.0 but is itself hidden, so deep goes too
    assert not kc.visibility_map(ENTRY, {"sigma": "2.0", "render": "False"})["deep"]


def test_unknown_controller_counts_as_met():
    vis = kc.visibility_map(ENTRY, {"render": "False"}, unknown={"render"})
    assert vis["sigma"]


def test_cycles_do_not_recurse_forever():
    entry = {"required_kwargs": [], "optional_kwargs": [
        {"name": "x", "type": bool, "default": True, "visible_if": {"y": True}},
        {"name": "y", "type": bool, "default": True, "visible_if": {"x": True}},
    ]}
    vis = kc.visibility_map(entry, {})
    assert set(vis) == {"x", "y"}


def test_helpers():
    assert kc.kwarg_choices(ENTRY, "mode") == ["a", "b", "c"]
    assert kc.kwarg_choices(ENTRY, "radius") is None
    assert kc.controller_kwargs(ENTRY) == ["mode", "render", "sigma"]
    assert "onlyA" in kc.conditional_kwargs(ENTRY) and "mode" not in kc.conditional_kwargs(ENTRY)
    assert kc.restarts_on_change(ENTRY, "render") and not kc.restarts_on_change(ENTRY, "sigma")
    assert kc.visibility_map(None, {}) == {}


def test_a_list_of_conditions_is_an_or():
    entry = {"optional_kwargs": [
        {"name": "nena", "type": bool, "default": False},
        {"name": "sr", "type": bool, "default": True},
        {"name": "aim", "type": bool, "default": False, "visible_if": {"sr": True}},
        {"name": "pixel", "type": float, "default": 0.0,
         "visible_if": [{"nena": True}, {"aim": True}]},
    ]}
    assert not kc.visibility_map(entry, {})["pixel"]
    assert kc.visibility_map(entry, {"nena": "True"})["pixel"]
    assert kc.visibility_map(entry, {"aim": "True"})["pixel"]
    # aim is hidden (sr off), so its branch of the OR fails; nena's still works
    assert not kc.visibility_map(entry, {"aim": "True", "sr": "False"})["pixel"]
    assert kc.visibility_map(entry, {"aim": "True", "sr": "False", "nena": "True"})["pixel"]
    assert kc.controller_kwargs(entry) == ["nena", "sr", "aim"]
    assert kc.conditional_kwargs(entry) == ["aim", "pixel"]
