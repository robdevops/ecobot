"""A device's entities in Home Assistant, for either device: found by their names (an integration names them sensor.<device>_<what>), and
whether what its states say is of now.
"""

import math

from .client import parse_time

STALE_SECONDS = 600   # a device none of whose states Home Assistant has heard of for longer than this has stopped reporting: its states
                      # are its last values, not a reading of now (the other source, where there is one, is asked instead)


def find_prefix(states: list[dict], anchors: tuple[str, ...], near: dict | None = None) -> tuple[str | None, int]:
    """(the start of a device's entity names, "sensor.ws2900_", found by the entities whose names end in one of `anchors` ("_" + anchor);
    None when Home Assistant has none: how many such devices it has). With several, the one whose first anchor's state is nearest
    `near`'s ({anchor: ecobot-mcp's own reading}), else the first by name."""
    found: dict[str, dict] = {}
    for s in states:
        entity = str(s.get("entity_id", "")) if isinstance(s, dict) else ""
        for anchor in anchors:
            if entity.startswith("sensor.") and entity.endswith("_" + anchor):
                found.setdefault(entity[: -len(anchor)], {})[anchor] = s.get("state")
    if not found:
        return None, 0

    def distance(prefix: str) -> float:
        for anchor in anchors:
            try:
                return abs(float(found[prefix][anchor]) - float((near or {})[anchor]))
            except (KeyError, TypeError, ValueError):
                continue
        return math.inf
    return min(sorted(found), key=distance), len(found)


def entity_ids(prefix: str, suffixes: dict, states: list[dict] | None = None) -> dict[str, object]:
    """{entity id: its key} for a device's entities ({key: the end of its name}) under `prefix`; with `states`, only those Home
    Assistant has."""
    have = None if states is None else {s.get("entity_id") for s in states if isinstance(s, dict)}
    return {prefix + suffix: key for key, suffix in suffixes.items() if have is None or prefix + suffix in have}


def heard(states: list[dict], ids) -> float | None:
    """When Home Assistant last heard of the device whose entities are `ids`: the newest time of any of their states that is a number
    (its `last_reported`, else `last_updated`, else `last_changed`); None when none says. That is told of the device as a whole: a state's
    own time is no guide, as one entity may rightly stay the same for hours (NOx 1, rain rate 0), and Home Assistant moves its time only on
    a change (`last_reported`, as /api/states serves it, isn't moved by a report of the same value)."""
    newest = None
    for s in states:
        if not isinstance(s, dict) or s.get("entity_id") not in ids:
            continue
        try:
            if not math.isfinite(float(s.get("state"))):
                continue
            when = s.get("last_reported") or s.get("last_updated") or s.get("last_changed")
            at = parse_time(when) if when else None
        except (TypeError, ValueError):
            continue
        if at is not None:
            newest = at if newest is None else max(newest, at)
    return newest


def fresh(heard_at: float | None, now: float) -> bool:
    """Is a device last heard of at `heard_at` (heard) still reporting at `now`? It is when that is not known."""
    return heard_at is None or now - heard_at <= STALE_SECONDS


__all__ = ["STALE_SECONDS", "entity_ids", "find_prefix", "fresh", "heard"]
