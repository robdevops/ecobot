"""The station's readings as Home Assistant saw them, for the lowest and highest of each 5 minutes (the bands of the 5-minute rows).

Home Assistant's Ecowitt integration is sent every reading the gateway makes (every 16 to 60 seconds, as the gateway is set), and keeps
every change of each sensor for a while (10 days unless its recorder is set otherwise). That is finer than anything Ecowitt's cloud gives
(one reading a minute live, one value per 5 minutes in its history), and it covers the time the bot was not running. So the bot reads
those changes back through Home Assistant's REST API and folds them into the same 5-minute ranges its own live readings go to.

Home Assistant records a state only when it changes, so the value a sensor held at the start of a stretch (its last state before it)
counts in that stretch too. A stretch where it did not change has a range of nothing, which is a range all the same.
Entities are found by their names: the Ecowitt integration calls them sensor.<station>_outdoor_temperature, sensor.<station>_humidity ...
"""

import asyncio
import logging
import math
import time
from bisect import bisect_left
from datetime import UTC, datetime

import httpx
from urllib.parse import urlsplit

from ..netenv import local_name_hint
from ..series import derives_range
from ..tls import ssl_context
from .hass_map import ANCHOR, ENTITIES, HEARTBEAT, NO_RANGE, convert, entity_ids
from .live import BUCKET

log = logging.getLogger(__name__)

HALF = BUCKET // 2
STATES_SHARE_SECONDS = 5.0   # one /api/states answer serves every caller this long (the station's and the air monitor's finding their entities
                             # and their live readings at start ask for it at about the same moment)
RANGE_SERIES = [e.series for e in ENTITIES.values() if e.group != "rainfall" and e.series not in NO_RANGE and derives_range(e.field)]   # what a chart shades


def parse_time(text: str) -> float:
    """Home Assistant's ISO time ("2026-10-27T11:22:43.420827+00:00") as an epoch."""
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC).timestamp()


GONE = ("unavailable", "unknown")   # the states Home Assistant gives a sensor it has no reading of: the value before them ends there
HOLD_SECONDS = 900   # how long a value holds past the device's last change of any of its entities, once none of them changes: a working
                     # device (the AirGradient monitor, the Ecowitt gateway) changes one or another of them every minute or few (temperature,
                     # humidity, CO2, pressure ...), with room to spare for a still night; one of its entities alone may rightly stay the
                     # same for hours (NOx 1, rain rate 0), and is held while the others change


def states_of(rows: list[dict]) -> list[tuple[float, float | None]]:
    """[(when, value)] from one entity's history (Home Assistant's minimal_response), oldest first: "unavailable" and "unknown" are
    (when, None), the time from which it had no value (until its next number); another state that is not a number is left out."""
    out: list[tuple[float, float | None]] = []
    for row in rows:
        try:
            when = parse_time(row.get("last_changed") or row["last_updated"])
            if str(row["state"]).lower() in GONE:
                out.append((when, None))
                continue
            value = float(row["state"])
            if math.isfinite(value):   # ("nan" and "inf" are numbers to float, not readings)
                out.append((when, value))
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(out, key=lambda s: s[0])


def ended(states: list[tuple[float, float | None]], heard: float | None, end: float) -> list[tuple[float, float | None]]:
    """These states with the last value ended (a None) HOLD_SECONDS after `heard`, the device's last change of any entity of it, when that
    is before `end`: a device that stops reporting without Home Assistant marking it unavailable keeps its entities' last states there,
    which are not readings of the time after."""
    if not states or states[-1][1] is None or heard is None:
        return states
    stop = max(heard, states[-1][0]) + HOLD_SECONDS
    return [*states, (stop, None)] if stop < end else states


def ranges_of(states: list[tuple[float, float | None]], start: float, end: float) -> dict[int, tuple[int, float, float]]:
    """{5-minute mark: (readings, lowest, highest)} for each mark whose five minutes (centred on it) fall within [start, end] and in which the
    sensor had a value: the states changed to in those minutes, and the one it held when they began (a None is no value: the sensor was
    unavailable). Fewer than two readings count as two."""
    times = [t for t, _ in states]
    out = {}
    for mark in range(int(start // BUCKET + 1) * BUCKET, int(end // BUCKET) * BUCKET + 1, BUCKET):
        lo_t, hi_t = mark - HALF, mark + HALF
        if hi_t > end:
            break
        inside = [v for _, v in states[bisect_left(times, lo_t):bisect_left(times, hi_t)] if v is not None]
        before = bisect_left(times, lo_t)
        if before and states[before - 1][1] is not None:   # what it held as the stretch began (None: it had no value)
            inside.append(states[before - 1][1])
        if inside:
            out[mark] = (max(2, len(inside)), min(inside), max(inside))
    return out


NAME_NOT_FOUND = ("name or service not known", "nodename nor servname", "temporary failure in name resolution", "getaddrinfo failed")


class Trouble:
    """Home Assistant failing, said once for all the places that ask it (the live poll, the minutes, the ranges, the history), not once
    for each; and that it is answering again, once."""

    def __init__(self, url: str):
        self.url, self.failing = url, False

    def failed(self, what: str, error: object, then: str = ""):
        if self.failing:
            return
        self.failing = True
        hint = ""
        if any(m in str(error).lower() for m in NAME_NOT_FOUND):
            hint = local_name_hint(urlsplit(self.url).hostname or "", "MCP_HOMEASSISTANT_URL") or (
                f". The name in MCP_HOMEASSISTANT_URL ({self.url}) can't be found from here: check it, or use the address (http://192.168.x.x:8123)")
        log.warning("Home Assistant: the %s failed (%s)%s%s", what, error, f"; {then}" if then else "", hint)

    def ok(self):
        if self.failing:
            self.failing = False
            log.info("Home Assistant is answering again")


class HomeAssistant:
    """Home Assistant's REST API: the station's entities (found by name), their states now and their history."""

    def __init__(self, url: str, token: str, transport=None, clock=time.monotonic):
        self.client = httpx.AsyncClient(base_url=url.rstrip("/"), headers={"Authorization": f"Bearer {token}"}, timeout=60, transport=transport,
                                        verify=ssl_context())
        self.trouble = Trouble(url)
        self.prefix: str | None = None
        self.units: dict[str, str] = {}   # entity id -> the unit Home Assistant shows it in (read with its states)
        self.clock = clock
        self._states: tuple[float, list[dict]] | None = None   # (when it came, the last /api/states answer), shared STATES_SHARE_SECONDS
        self._states_flight: asyncio.Future | None = None       # the /api/states request out now, which every caller awaits

    async def close(self):
        if self._states_flight is not None and not self._states_flight.done():
            self._states_flight.cancel()
        await self.client.aclose()

    async def _get(self, path: str, **params):
        res = await self.client.get(path, params=params or None)
        res.raise_for_status()
        return res.json()

    async def states(self) -> list[dict]:
        """Every entity's state now ({"entity_id", "state", "attributes", "last_changed", "last_updated" ...}); the units of the station's
        are kept for converting what its history says. One answer is shared: a request already out is awaited rather than sent again,
        and an answer under STATES_SHARE_SECONDS old is used as it is (callers only read it)."""
        if self._states is not None and self.clock() - self._states[0] < STATES_SHARE_SECONDS:
            return self._states[1]
        if self._states_flight is None or self._states_flight.done():
            self._states_flight = asyncio.ensure_future(self._fetch_states())
            self._states_flight.add_done_callback(lambda t: t.cancelled() or t.exception())   # (its failure is its callers')
        return await asyncio.shield(self._states_flight)

    async def _fetch_states(self) -> list[dict]:
        found = await self._get("/api/states")
        for s in found:
            if isinstance(s, dict) and (unit := (s.get("attributes") or {}).get("unit_of_measurement")):
                self.units[s.get("entity_id", "")] = unit
        self._states = (self.clock(), found)
        return found

    async def config(self) -> dict:
        """Home Assistant's own settings: its time zone, its location and name."""
        return await self._get("/api/config")

    async def find_prefix(self, states: list[dict] | None = None) -> str | None:
        """The start of the Ecowitt entities' names ("sensor.ws2900_"), found from the one called ...outdoor_temperature; None when there is none."""
        found = sorted(s["entity_id"] for s in (states if states is not None else await self.states())
                       if str(s.get("entity_id", "")).startswith("sensor.") and s["entity_id"].endswith("_" + ANCHOR))
        if not found:
            return None
        if len(found) > 1:
            log.warning("Home Assistant has %d stations' outdoor temperatures (%s); using %s", len(found), ", ".join(found), found[0])
        return found[0][: -len(ANCHOR)]

    async def station(self) -> str:
        """The station's entity prefix, found once. LookupError when Home Assistant has no Ecowitt sensors."""
        if self.prefix is None:
            self.prefix = await self.find_prefix()
            if self.prefix is None:
                raise LookupError("Home Assistant has no sensor ending in _" + ANCHOR + " (is the Ecowitt integration set up?)")
        return self.prefix

    async def history(self, ids: list[str], start: float, end: float,
                      device: list[str] | None = None) -> dict[str, list[tuple[float, float | None]]]:
        """{entity id: [(when, value)]} for these entities between two epochs, each oldest first, as Home Assistant recorded them: a state
        only when it changed, the one held at `start` first; None from when it was unavailable. A value is not held past HOLD_SECONDS
        after the last change of any of these entities or of `device`'s (the rest of their device's, read with them so that a steady
        reading asked for alone, rain rate 0 or solar 0 at night, isn't taken for a stop: `ended`). An entity it has no states for is
        left out."""
        when = lambda t: datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        found = await self._get(f"/api/history/period/{when(start)}", end_time=when(end), filter_entity_id=",".join(dict.fromkeys([*ids, *(device or ())])),
                                minimal_response="", no_attributes="")
        out, heard = {}, None
        for rows in found:
            if rows and (entity := rows[0].get("entity_id")) in {*ids, *(device or ())} and (states := states_of(rows)):
                heard = states[-1][0] if heard is None else max(heard, states[-1][0])
                if entity in ids:
                    out[entity] = states
        # Home Assistant records a state only when it changes, so its history can't tell a steady value from a device that stopped
        # reporting (nor can its states: their `last_reported`, as /api/states serves it, isn't moved by a report of the same value).
        # A working device changes one entity or another every minute or two: once none has for HOLD_SECONDS, it has stopped.
        return {entity: ended(states, heard, end) for entity, states in out.items()}

    async def ranges(self, start: float, end: float | None = None) -> dict[str, dict[int, tuple[int, float, float]]]:
        """{series: {5-minute mark: (readings, lowest, highest)}} for the readings Home Assistant kept from `start` to `end` (epoch seconds;
        now by default). A series it has no entity or no states for is left out."""
        end = time.time() if end is None else end
        names = entity_ids(await self.station(), RANGE_SERIES)
        out = {}
        for entity, states in (await self.history(list(names), start - BUCKET, end, list(entity_ids(self.prefix, HEARTBEAT)))).items():
            e = names[entity]
            converted = [(t, None if v is None else round(convert(v, e.kind, self.units.get(entity), e.scale), 6)) for t, v in states]
            if found := ranges_of(converted, start, end):
                out[e.series] = {m: (n, lo, hi) for m, (n, lo, hi) in found.items()}
        return out
