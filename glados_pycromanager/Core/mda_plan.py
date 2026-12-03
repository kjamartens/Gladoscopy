"""MDA plans with counted repeat loops.

A plain multi-dimensional acquisition is a `useq.MDASequence`: the axes ``t p c z``
nested in some order. An `MDAPlan` adds *repeat levels* (``r1``, ``r2``, ...): counted
loops that can sit anywhere in the loop order, e.g. ``r3 > c > r2 > p > r1 > z > t``
runs the z/t block ``r1`` times at every position, the position tour ``r2`` times for
every channel, and all of that ``r3`` times.

The repeat key is used verbatim as the event index key *and* as the axis name of the
data (pycromanager ``axes``, NDTiff coordinates, the display zarr's dimensions), so no
name mapping exists anywhere.

A level can also *alternate* ("snake"): its values run in reverse on every other pass
of the loops that enclose it, so ``alternate=("z",)`` on ``r1 > z > t`` goes bottom to
top, top to bottom, bottom to top, ... with no move at a turnaround. Event indices keep
the useq index of the position, so the data's ``z`` axis still names the physical plane.

`build_plan` returns the plain `useq.MDASequence` when there are no repeats and nothing
alternates, so such an acquisition takes exactly the code path it always took.

No Qt, no napari, no hardware: this module is pure plan arithmetic.
"""
from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field

#: The useq axes, in the canonical order useq (and so the display) lists them.
PHYSICAL_AXES = ("t", "p", "g", "c", "z")
#: What pycromanager / NDTiff / the display call them.
AXIS_NAMES = {"t": "time", "p": "position", "c": "channel", "z": "z", "g": "g"}
AXIS_TITLES = {"t": "Time", "p": "XY positions", "c": "Channels", "z": "Z", "g": "Grid"}

REPEAT_KEY_PATTERN = re.compile(r"^r[1-9]\d*$")

#: Save formats pymmcore-plus writes itself; it lays a non-MDASequence event stream out
#: as a flat (t, y, x) stack, which would lose every axis of a plan with repeats.
FLAT_ONLY_SAVE_FORMATS = ("ome-zarr", "ome-tiff")


def is_repeat_key(token) -> bool:
    return isinstance(token, str) and bool(REPEAT_KEY_PATTERN.match(token))


def next_repeat_key(existing) -> str:
    """The first free ``r<n>`` key."""
    used = {str(k) for k in existing}
    for n in itertools.count(1):
        if f"r{n}" not in used:
            return f"r{n}"


@dataclass(frozen=True)
class RepeatLevel:
    """One counted loop: run everything inside it `count` times.

    `interval_s` > 0 asks pass k to start no earlier than k x interval after pass 0
    of the same loop started (see `MDAPlan.problems` for where that can be honoured).
    """
    key: str
    count: int = 1
    interval_s: float = 0.0

    def to_dict(self) -> dict:
        return {"count": int(self.count), "interval_s": float(self.interval_s)}


def normalise_repeats(repeats) -> dict:
    """`{key: RepeatLevel}` from the loose forms the GUI state, recipes and the API use:
    a count, a ``{"count": n, "interval_s": s}`` dict or a `RepeatLevel` per key."""
    out = {}
    for key, value in dict(repeats or {}).items():
        key = str(key)
        if not is_repeat_key(key):
            raise ValueError(f"'{key}' is not a repeat key (use r1, r2, ...)")
        if isinstance(value, RepeatLevel):
            count, interval = value.count, value.interval_s
        elif isinstance(value, dict):
            count, interval = value.get("count", 1), value.get("interval_s", 0.0)
        else:
            count, interval = value, 0.0
        try:
            count = int(count)
            interval = float(interval or 0.0)
        except (TypeError, ValueError):
            raise ValueError(f"repeat {key}: count and interval must be numbers")
        if count < 1:
            raise ValueError(f"repeat {key}: count must be at least 1")
        if interval < 0:
            raise ValueError(f"repeat {key}: interval cannot be negative")
        out[key] = RepeatLevel(key, count, interval)
    return out


def normalise_loop_order(loop_order, repeats, default_axis_order="tpgcz") -> tuple:
    """A full loop order, outermost first.

    Accepts a list of tokens or a string (``"r2 p r1 z t"``, ``"r2,p,r1,z,t"`` or, for
    plain plans, ``"tpcz"``). Repeats missing from it go outermost, physical axes
    missing from it go innermost in `default_axis_order`.
    """
    if loop_order is None:
        tokens = []
    elif isinstance(loop_order, str):
        parts = [p for p in re.split(r"[\s,>]+", loop_order.strip()) if p]
        tokens = []
        for part in parts:
            if is_repeat_key(part) or part in PHYSICAL_AXES:
                tokens.append(part)
            elif all(ch in PHYSICAL_AXES for ch in part):
                tokens.extend(part)
            else:
                raise ValueError(f"unknown loop '{part}' in the loop order")
    else:
        tokens = [str(t) for t in loop_order]
    seen = set()
    for token in tokens:
        if token in seen:
            raise ValueError(f"'{token}' appears twice in the loop order")
        seen.add(token)
        if is_repeat_key(token):
            if token not in repeats:
                raise ValueError(f"the loop order names repeat '{token}', which is not defined")
        elif token not in PHYSICAL_AXES:
            raise ValueError(f"unknown loop '{token}' in the loop order")
    missing_repeats = [k for k in repeats if k not in seen]
    missing_axes = [a for a in default_axis_order if a not in seen]
    return tuple(missing_repeats + tokens + missing_axes)


def normalise_alternate(alternate, loop_order) -> tuple:
    """The alternating ("snake") loops as a tuple of loop tokens, in loop order.

    Accepts None, one token (``"z"``, or several as ``"z,c"``) or a list of them.
    Raises `ValueError` for a token that is not a loop of `loop_order` (the already
    normalised loop order).
    """
    if alternate is None:
        return ()
    if isinstance(alternate, str):
        tokens = [t for t in re.split(r"[\s,]+", alternate.strip()) if t]
    else:
        try:
            tokens = [t if isinstance(t, str) else None for t in alternate]
        except TypeError:
            raise ValueError(f"alternate must be a list of loop names, not {alternate!r}")
    order = tuple(loop_order)
    for token in tokens:
        if token is None:
            raise ValueError(f"alternate must be a list of loop names, not {alternate!r}")
        if token not in order:
            raise ValueError(f"alternate names '{token}', which is not a loop of this plan "
                             f"(loops: {', '.join(order)})")
    return tuple(t for t in order if t in tokens)


def _plain(index) -> dict:
    """An event index with plain-`str` keys (useq hands out `Axis` enum members)."""
    return {str(getattr(k, "value", k)): int(v) for k, v in dict(index).items()}


@dataclass
class _Level:
    key: str
    values: tuple
    interval_s: float = 0.0

    @property
    def count(self):
        return len(self.values)


@dataclass
class MDAPlan:
    """A `useq.MDASequence` plus repeat levels placed in a loop order.

    `alternate` lists loops that snake: on every other pass of the loops enclosing
    one (the parity of the linear index of the combination of *all* of them, so the
    direction flips on every consecutive pass whatever the nesting), its values run
    in reverse. Loops inside it are unaffected, and an event keeps the index of its
    position, so only the order changes, never the labels or the event count.
    """
    sequence: object
    loop_order: tuple
    repeats: dict = field(default_factory=dict)
    alternate: tuple = ()

    def __post_init__(self):
        self.repeats = normalise_repeats(self.repeats)
        self.loop_order = normalise_loop_order(
            self.loop_order, self.repeats,
            default_axis_order="".join(str(a) for a in self.sequence.axis_order))
        self.alternate = normalise_alternate(self.alternate, self.loop_order)
        physical = "".join(t for t in self.loop_order if not is_repeat_key(t))
        if "".join(str(a) for a in self.sequence.axis_order) != physical:
            self.sequence = self.sequence.replace(axis_order=physical)
        self._events = None
        self._levels = None
        self._base = None

    # ------------------------------------------------------------ structure

    def _base_events(self):
        if self._base is None:
            self._base = {}
            for event in self.sequence:
                index = _plain(event.index)
                self._base[tuple(sorted(index.items()))] = (event, index)
        return self._base

    def levels(self) -> list:
        """The loops that actually iterate, outermost first."""
        if self._levels is None:
            seen = {}
            time_starts = {}
            for event, index in self._base_events().values():
                for key, value in index.items():
                    seen.setdefault(key, set()).add(value)
                if "t" in index and event.min_start_time:
                    time_starts[index["t"]] = float(event.min_start_time)
            levels = []
            for token in self.loop_order:
                if is_repeat_key(token):
                    level = self.repeats[token]
                    levels.append(_Level(token, tuple(range(level.count)), level.interval_s))
                elif token in seen:
                    # A physical axis is "timed" when useq scheduled any of its events.
                    interval = max(time_starts.values()) if token == "t" and time_starts else 0.0
                    levels.append(_Level(token, tuple(sorted(seen[token])), interval))
            self._time_starts = time_starts
            self._levels = levels
        return self._levels

    def timed_levels(self) -> list:
        return [lvl for lvl in self.levels() if lvl.interval_s > 0 and lvl.count > 1]

    def sizes(self) -> dict:
        """`{axis name: count}` in loop order (axis names as the data carries them)."""
        return {AXIS_NAMES.get(lvl.key, lvl.key): lvl.count for lvl in self.levels()}

    @property
    def n_events(self) -> int:
        return len(self.events())

    def describe(self) -> str:
        levels = self.levels()
        if not levels:
            return "1 frame"
        chain = " > ".join(
            f"{lvl.key}×{lvl.count}" + (" (snake)" if lvl.key in self.alternate else "")
            for lvl in levels)
        n = self.n_events
        return f"{chain} = {n:,} frame{'s' if n != 1 else ''}".replace(",", " ")

    # --------------------------------------------------------------- events

    def events(self) -> list:
        """Every `useq.MDAEvent` of the plan, in acquisition order (cached)."""
        if self._events is None:
            self._events = list(self._generate())
        return self._events

    def iter_events(self):
        return iter(self.events())

    __iter__ = iter_events

    def _positions(self, levels):
        """``(counter, positions)`` for every combination of the levels, in acquisition
        order: `counter` is the plain odometer over each level's `values`, `positions`
        the same with alternating levels reversed on odd passes."""
        counts = [lvl.count for lvl in levels]
        snake = [i for i, lvl in enumerate(levels) if lvl.key in self.alternate and i > 0]
        for counter in itertools.product(*[range(n) for n in counts]):
            if not snake:
                yield counter, counter
                continue
            positions = list(counter)
            for i in snake:
                # Pass parity: the linear index of the counter over all enclosing levels.
                linear = 0
                for j in range(i):
                    linear = linear * counts[j] + counter[j]
                if linear % 2:
                    positions[i] = counts[i] - 1 - counter[i]
            yield counter, tuple(positions)

    def _generate(self):
        levels = self.levels()
        base = self._base_events()
        timed = self.timed_levels()
        timed_level = timed[0] if len(timed) == 1 else None
        timed_pos = levels.index(timed_level) if timed_level is not None else -1
        physical_keys = [lvl.key for lvl in levels if not is_repeat_key(lvl.key)]
        last_prefix = object()
        for counter, positions in self._positions(levels):
            combo = tuple(lvl.values[p] for lvl, p in zip(levels, positions))
            index = {lvl.key: value for lvl, value in zip(levels, combo)}
            hit = base.get(tuple(sorted((k, index[k]) for k in physical_keys)))
            if hit is None:
                continue  # useq skipped this combination (acquire_every, do_stack, ...)
            event, base_index = hit
            update = {"index": {**base_index, **{k: v for k, v in index.items()
                                                  if is_repeat_key(k)}}}
            if timed_level is not None:
                # Start times follow the step within the pass, not the value: an
                # alternating timed loop still runs forwards in time.
                step = counter[timed_pos]
                if timed_level.key == "t":
                    start = self._time_starts.get(timed_level.values[step], 0.0)
                else:
                    start = step * timed_level.interval_s
                # One event clock exists per run: restart it on the first event of
                # every fresh pass through the timed loop.
                prefix = counter[:timed_pos]
                update["reset_event_timer"] = bool(timed_pos > 0 and prefix != last_prefix)
                last_prefix = prefix
                update["min_start_time"] = float(start)
            elif len(timed) == 0:
                update["min_start_time"] = None
                update["reset_event_timer"] = False
            yield event.model_copy(update=update)

    def to_pycromanager(self) -> list:
        """The plan as pycromanager event dicts; repeat keys lead the ``axes`` dict
        (outermost first), followed by useq's own time/position/channel/z."""
        from useq.pycromanager import to_pycromanager
        repeat_keys = [lvl.key for lvl in self.levels() if is_repeat_key(lvl.key)]
        out = []
        for event in self.events():
            pycro = to_pycromanager(event)
            axes = {k: int(event.index[k]) for k in repeat_keys}
            axes.update(pycro.get("axes", {}))
            pycro["axes"] = axes
            if event.min_start_time is None:
                pycro.pop("min_start_time", None)
            out.append(pycro)
        return out

    # ----------------------------------------------------------- validation

    def problems(self, *, pycromanager_backend: bool = False, save_format=None) -> list:
        """Why this plan cannot run as asked; empty when it can."""
        out = []
        levels = self.levels()
        timed = self.timed_levels()
        if len(timed) > 1:
            names = ", ".join(AXIS_TITLES.get(lvl.key, lvl.key) for lvl in timed)
            out.append(f"Only one loop can have an interval; {names} all have one.")
        elif len(timed) == 1 and pycromanager_backend:
            position = levels.index(timed[0])
            if any(lvl.count > 1 for lvl in levels[:position]):
                name = AXIS_TITLES.get(timed[0].key, timed[0].key)
                out.append(
                    f"On the pycromanager backends an interval only works on the outermost "
                    f"loop (start times count from the start of the run); move {name} to "
                    f"the top, set its interval to 0, or use the PyMMCorePlus backend.")
        if (self.repeats or self.alternate) and save_format in FLAT_ONLY_SAVE_FORMATS:
            what = "Repeats" if self.repeats else "Alternating loops"
            out.append(f"{what} cannot be saved as {save_format} (it would be written as "
                       f"one flat stack); set the MDA save format to ndtiff.")
        if not self.events():
            out.append("The plan has no events.")
        return out

    # -------------------------------------------------------------- JSON

    def to_dict(self) -> dict:
        return {"sequence": self.sequence.model_dump(mode="json", exclude_unset=True),
                "loop_order": list(self.loop_order),
                "repeats": {k: v.to_dict() for k, v in self.repeats.items()},
                "alternate": list(self.alternate)}

    @classmethod
    def from_dict(cls, data):
        """Inverse of `to_dict`; a dict written before `alternate` existed loads too."""
        import useq
        return cls(useq.MDASequence.model_validate(data.get("sequence") or {}),
                   tuple(data.get("loop_order") or ()), data.get("repeats") or {},
                   data.get("alternate") or ())


def build_plan(sequence, loop_order=None, repeats=None, alternate=None):
    """The object to acquire: the plain `useq.MDASequence` when there are no repeats and
    nothing alternates (with `loop_order`'s axis order applied), an `MDAPlan` otherwise.

    `alternate` lists the loops that snake (see `MDAPlan`): ``["z"]``.
    Raises `ValueError` for an unusable loop order, repeat definition or `alternate`.
    """
    levels = normalise_repeats(repeats)
    if alternate is not None:
        order = normalise_loop_order(loop_order, levels,
                                     "".join(str(a) for a in sequence.axis_order))
        if normalise_alternate(alternate, order):
            return MDAPlan(sequence, order, levels, alternate)
    if not levels:
        if loop_order is not None:
            order = normalise_loop_order(
                loop_order, {}, "".join(str(a) for a in sequence.axis_order))
            physical = "".join(order)
            if physical != "".join(str(a) for a in sequence.axis_order):
                sequence = sequence.replace(axis_order=physical)
        return sequence
    return MDAPlan(sequence, loop_order, levels)


def is_plan(obj) -> bool:
    return isinstance(obj, MDAPlan)


def plan_events(obj):
    """What `core.run_mda` should be given: the sequence itself, or a plan's event list."""
    return obj.events() if isinstance(obj, MDAPlan) else obj


def plan_event_count(obj):
    try:
        if isinstance(obj, MDAPlan):
            return obj.n_events
        return len(list(obj.iter_events()))
    except Exception:  # noqa: BLE001
        return None


def plan_problems(obj, *, pycromanager_backend=False, save_format=None) -> list:
    return obj.problems(pycromanager_backend=pycromanager_backend,
                        save_format=save_format) if isinstance(obj, MDAPlan) else []


def plan_to_dict(obj) -> dict:
    if isinstance(obj, MDAPlan):
        return obj.to_dict()
    try:
        return {"sequence": obj.model_dump(mode="json", exclude_unset=True),
                "loop_order": [str(a) for a in obj.axis_order], "repeats": {},
                "alternate": []}
    except Exception:  # noqa: BLE001 -- a pycromanager event list, a raw dict, ...
        return {"sequence": None, "loop_order": [], "repeats": {}, "alternate": []}
