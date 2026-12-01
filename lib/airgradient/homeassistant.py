"""The air monitor's readings as Home Assistant saw them: the readings of the times ecobot-mcp did not read the monitor itself, their
lowest and highest of each 5 minutes (the bands), its states at the end of each minute (the minutes), and its states now (the live
reading while the monitor does not answer).

AirGradient's cloud keeps one average per 5 minutes and the monitor's own server only the reading of the moment. Home Assistant's
AirGradient integration reads the monitor every minute and keeps each change (10 days unless its recorder is set otherwise), so it holds
the time before ecobot-mcp was reading the monitor, or while it was down, which is read back from it. Its entities are found by the names
the integration gives them: sensor.<device>_voc_index, sensor.<device>_pm2_5 ...

A metric of Home Assistant's is taken only where its average over the five minutes agrees with the reading ecobot-mcp holds for them (the
source ranked above it): Home Assistant may show another variant of a reading (the monitor's raw PM2.5 where ecobot-mcp keeps the corrected
one), whose range would not fit the line and whose readings would put a step in it. A metric that disagrees in most of the five minutes
compared is that: none of its ranges are kept and it fills no gaps. The same rule judges the cloud's readings against ecobot-mcp's (verdicts).
"""

import math
from datetime import UTC, datetime

from ..homeassistant import converted, device, fresh, heard, rollup
from .metrics import STORED

# ecobot-mcp's metric -> the end of its entity's name in Home Assistant (sensor.<device>_<suffix>) and what it measures, for its unit
ENTITIES = {"pm1": ("pm1", ""), "pm2_5": ("pm2_5", ""), "pm10": ("pm10", ""), "co2": ("carbon_dioxide", ""),
            "voc_index": ("voc_index", ""), "nox_index": ("nox_index", ""),
            "air_temperature": ("temperature", "temperature"), "air_humidity": ("humidity", "")}
ANCHORS = ("voc_index", "nox_index")   # the names that find the sensor (the other integrations' sensors are not called so)
# How far Home Assistant's average over five minutes may be from ecobot-mcp's reading for them and still be the same reading: this much,
# or REL of the reading, whichever is more
ABS = {"pm1": 2.0, "pm2_5": 2.0, "pm10": 2.0, "co2": 20.0, "voc_index": 8.0, "nox_index": 1.0, "air_temperature": 0.5, "air_humidity": 3.0}
REL = 0.15
MATCH = 0.8          # the share of the five minutes compared that must agree for a metric's ranges to be kept ...
MIN_COMPARED = 12    # ... once this many were compared (fewer: each five minutes is judged on its own)


def find_prefix(states: list[dict], current: dict | None = None) -> tuple[str | None, int]:
    """(the start of the air sensor's entity names, "sensor.open_air_"; None when Home Assistant has none, how many sensors it has).
    With several, the one whose VOC (or NOx) index is now nearest ecobot-mcp's own reading."""
    return device.find_prefix(states, ANCHORS, current)


def entity_ids(prefix: str, states: list[dict]) -> dict[str, str]:
    """{entity id: ecobot-mcp's metric} for the metrics Home Assistant has an entity for."""
    return device.entity_ids(prefix, {name: suffix for name, (suffix, _) in ENTITIES.items()}, states)


def ranges(history: dict[str, list[tuple[float, float]]], ids: dict[str, str], units: dict[str, str], start: float, end: float,
           now: float, width: int) -> dict[str, dict[int, tuple[float, float, float]]]:
    """{metric: {bucket start: (mean, lowest, highest)}} of each bucket of `width` seconds (ecobot-mcp's 5 minutes) from the one holding `start`
    to the one holding `end` that Home Assistant had a value in (the last, still going at `now`, is left for the next time)."""
    out = {}
    for entity, states in history.items():
        name = ids[entity]
        found = rollup(converted(states, ENTITIES[name][1], units.get(entity)), "mean", start, end, width, now)
        out[name] = {b: r for b, r in found.items() if b + width <= now}
    return out


def minutes(history: dict[str, list[tuple[float, float]]], ids: dict[str, str], units: dict[str, str], start: float, end: float,
            now: float) -> list[dict]:
    """The state held at the end of each minute from `start` to `end` as readings ([{"ts", metric...}], oldest first), of the minutes
    that are over at `now`."""
    rows: dict[int, dict] = {}
    for entity, states in history.items():
        name = ids[entity]
        for minute, (value, _, _) in rollup(converted(states, ENTITIES[name][1], units.get(entity)), "last", start, end, 60, now).items():
            if minute + 60 <= now:
                rows.setdefault(minute, {"ts": minute})[name] = value
    return [rows[t] for t in sorted(rows)]


def live(states: list[dict], ids: dict[str, str], now: float) -> dict | None:
    """The monitor's reading now from Home Assistant's states, in the cloud's shape (the fields metrics.STORED reads first, stamped with
    the newest state's time, else `now`); None when it has none of the metrics, or when Home Assistant has heard of none of its entities
    for STALE_SECONDS (lib/homeassistant/device.py heard and fresh, the rule the station's live reading follows too): the monitor has
    stopped reporting, and Home Assistant keeps showing its last values."""
    newest = heard(states, ids)
    if not fresh(newest, now):   # nothing heard of lately
        return None
    row = {}
    for s in states:
        if not isinstance(s, dict) or (name := ids.get(str(s.get("entity_id", "")))) is None:
            continue
        try:
            value = float(s.get("state"))
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            row[STORED[name][0][0]] = value
    if not row:
        return None
    return {**row, "timestamp": datetime.fromtimestamp(newest or now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}


def agrees(name: str, mean: float, value: float) -> bool:
    return abs(mean - value) <= max(ABS[name], REL * abs(value))


def verdicts(found: dict[str, dict[int, float]], rows: list[dict]) -> dict[str, tuple[int, int]]:
    """{metric: (five minutes compared, how many agreed)}: a source's five-minute values ({metric: {bucket start: value}}) against the
    readings ecobot-mcp holds for the same five minutes (`rows`), the buckets that hold both."""
    readings = {r["ts"]: r for r in rows}
    out = {}
    for name, buckets in found.items():
        compared = agreed = 0
        for b, value in buckets.items():
            row = readings.get(b)
            if row is not None and name in row:
                compared += 1
                agreed += agrees(name, value, row[name])
        out[name] = (compared, agreed)
    return out


def same_reading(verdict: tuple[int, int]) -> bool:
    """Does a metric's verdict say the source gives the reading ecobot-mcp keeps? It does while too few five minutes were compared to say."""
    compared, agreed = verdict
    return compared < MIN_COMPARED or agreed >= MATCH * compared


def checked(found: dict[str, dict[int, tuple[float, float, float]]], rows: list[dict]) -> tuple[dict[str, dict[int, tuple[float, float]]],
                                                                                             list[dict], dict[str, tuple[int, int]]]:
    """(the ranges to keep, the readings to fill ecobot-mcp's gaps with, the verdicts), of the metrics that agree in most of the five minutes
    compared (`rows`: the readings ecobot-mcp holds): the ranges of the buckets that hold a reading of the metric (a bucket without one has
    no line to shade) and whose mean agrees with it (a bucket ecobot-mcp recorded itself has its own range already: it only counts in the
    comparison), and where ecobot-mcp holds no reading of the metric, each five minutes' mean with its lowest and highest as the band."""
    readings = {r["ts"]: r for r in rows}
    verdict = verdicts({name: {b: mean for b, (mean, _, _) in buckets.items()} for name, buckets in found.items()}, rows)
    keep: dict[str, dict[int, tuple[float, float]]] = {}
    fill: dict[int, dict] = {}
    for name, buckets in found.items():
        if not same_reading(verdict[name]):
            continue
        keep[name] = {}
        for b, (mean, lo, hi) in buckets.items():
            row = readings.get(b)
            if row is None or name not in row:
                gap = fill.setdefault(b, {"ts": b, "_range": {}})
                gap[name], gap["_range"][name] = mean, (lo, hi)
            elif agrees(name, mean, row[name]) and name not in row.get("_range", {}):
                keep[name][b] = (lo, hi)
    return keep, [fill[b] for b in sorted(fill)], verdict


__all__ = ["ENTITIES", "checked", "entity_ids", "find_prefix", "live", "minutes", "ranges", "same_reading", "verdicts"]
