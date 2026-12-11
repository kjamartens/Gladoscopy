"""Conditional node parameters: dropdown choices, ``visible_if`` and ``restart_on_change``.

Qt-free. A node declares these per kwarg in its ``__function_metadata__()``::

    {"name": "detection", "type": str, "default": "B-spline wavelet",
     "choices": ["B-spline wavelet", "Raw threshold"]},
    {"name": "srRender", "type": bool, "default": True, "restart_on_change": True},
    {"name": "srSigma", "type": float, "default": 1.0, "visible_if": {"srRender": True}},

- ``choices``: the kwarg is edited with a dropdown of these values.
- ``visible_if``: ``{controller: value or [values]}``. Every key must match (AND); a list
  matches any of its values. The controller's current value (the string the GUI stores)
  is coerced to the controller's declared type before comparing, so ``True`` matches
  ``"True"``. A kwarg whose controller is itself hidden is hidden too. A controller whose
  value cannot be known in the GUI (a Nodz Variable/Advanced reference) counts as
  matching, so its dependents stay visible. A *list* of such dicts means OR: the kwarg
  is shown when any one of them matches, e.g.
  ``[{"nenaFrc": True}, {"aimDrift": True}]``.
- ``restart_on_change``: changing it on a running RT analysis restarts that analysis
  (the RT panel's Reset), for kwargs that decide e.g. which napari layers exist.

Hidden kwargs keep their values and are still passed to the node. See
docs/developer/rt-analysis-parameters.md, section 5.
"""
from __future__ import annotations

from typing import Iterable, Mapping

__all__ = [
    "kwarg_entries",
    "kwarg_entry",
    "kwarg_choices",
    "alternatives",
    "controller_kwargs",
    "conditional_kwargs",
    "restarts_on_change",
    "values_match",
    "visibility_map",
]

_TRUE = ('true', '1', 'yes', 'on')
_FALSE = ('false', '0', 'no', 'off', '')


def kwarg_entries(entry: Mapping | None) -> list[dict]:
    """Every kwarg dict of one node function's metadata entry, required first."""
    if not entry:
        return []
    out = []
    for group in ('required_kwargs', 'optional_kwargs'):
        for kwarg in entry.get(group, []) or []:
            if isinstance(kwarg, Mapping) and 'name' in kwarg:
                out.append(kwarg)
    return out


def kwarg_entry(entry: Mapping | None, name: str) -> dict | None:
    return next((k for k in kwarg_entries(entry) if k['name'] == name), None)


def kwarg_choices(entry: Mapping | None, name: str) -> list[str] | None:
    """The kwarg's dropdown choices as strings, or None when it has none."""
    kwarg = kwarg_entry(entry, name)
    choices = kwarg.get('choices') if kwarg else None
    if not choices:
        return None
    return [str(c) for c in choices]


def alternatives(kwarg: Mapping) -> list[dict]:
    """A kwarg's ``visible_if`` as a list of AND-dicts, any one of which suffices."""
    cond = kwarg.get('visible_if')
    if isinstance(cond, Mapping):
        return [dict(cond)] if cond else []
    if isinstance(cond, (list, tuple)):
        return [dict(c) for c in cond if isinstance(c, Mapping) and c]
    return []


def conditional_kwargs(entry: Mapping | None) -> list[str]:
    """Names of kwargs that declare a ``visible_if``."""
    return [k['name'] for k in kwarg_entries(entry) if alternatives(k)]


def controller_kwargs(entry: Mapping | None) -> list[str]:
    """Names of kwargs some other kwarg's ``visible_if`` depends on, in declaration order."""
    used = set()
    for kwarg in kwarg_entries(entry):
        for alternative in alternatives(kwarg):
            used.update(alternative)
    return [k['name'] for k in kwarg_entries(entry) if k['name'] in used]


def restarts_on_change(entry: Mapping | None, name: str) -> bool:
    kwarg = kwarg_entry(entry, name)
    return bool(kwarg and kwarg.get('restart_on_change'))


def _normalise(value, declared_type):
    """A comparable form of a GUI string or a metadata value."""
    if declared_type is bool:
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
        return text
    if declared_type in (int, float):
        try:
            return float(value)
        except (TypeError, ValueError):
            return str(value).strip()
    return str(value).strip()


def values_match(current, wanted, declared_type=None) -> bool:
    """Whether a controller's ``current`` value satisfies one ``visible_if`` value (or list)."""
    options = wanted if isinstance(wanted, (list, tuple, set, frozenset)) else [wanted]
    have = _normalise(current, declared_type)
    return any(have == _normalise(option, declared_type) for option in options)


def visibility_map(entry: Mapping | None, values: Mapping[str, object],
                   unknown: Iterable[str] = ()) -> dict[str, bool]:
    """``{kwarg: visible}`` for every kwarg of ``entry``.

    ``values`` maps kwarg name to its current value (as the GUI stores it; a missing
    controller falls back to its declared default). ``unknown`` names controllers whose
    value the GUI cannot know (Variable/Advanced mode): their conditions count as met.
    Cycles count as hidden rather than recursing forever.
    """
    kwargs = {k['name']: k for k in kwarg_entries(entry)}
    unknown = set(unknown)
    result: dict[str, bool] = {}
    visiting: set[str] = set()

    def visible(name: str) -> bool:
        if name in result:
            return result[name]
        kwarg = kwargs.get(name)
        if kwarg is None:
            return True
        if name in visiting:
            return False
        visiting.add(name)
        alts = alternatives(kwarg)
        ok = not alts or any(met(alt) for alt in alts)
        visiting.discard(name)
        result[name] = ok
        return ok

    def met(conditions: dict) -> bool:
        for controller, wanted in conditions.items():
            ctrl = kwargs.get(controller)
            if ctrl is None:
                continue  # a typo'd controller never hides anything
            if not visible(controller):
                return False
            if controller in unknown:
                continue
            current = values.get(controller, ctrl.get('default'))
            if not values_match(current, wanted, ctrl.get('type')):
                return False
        return True

    for name in kwargs:
        visible(name)
    return result
