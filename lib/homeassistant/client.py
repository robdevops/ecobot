"""Home Assistant's REST API, as both devices read it (the weather station's Ecowitt integration, the air monitor's AirGradient one):
its states now, its settings and its recorded history, and its failing said once for everyone asking.

One client serves the whole process (ecobot_mcp/core.start_sources makes it and hands it to both sources), so its connections, its
shared /api/states answer and its account of an outage (Trouble) are one. Each holder closes it once (`held`, `close`); the last close
closes it.

Home Assistant records a state only when it changes: `states_of` reads an entity's history as [(when, value)], a None from when it was
unavailable, and `cut` ends a value wherever the device it belongs to stopped changing anything for HOLD_SECONDS (REPORT_SECONDS after its last
change, and brings it back when the device does).
"""

import asyncio
import logging
import math
import time
from datetime import UTC, datetime

import httpx
from urllib.parse import urlsplit

from ..netenv import local_name_hint
from ..tls import ssl_context
from ..warm import close_soon

log = logging.getLogger(__name__)

STATES_SHARE_SECONDS = 5.0   # one /api/states answer serves every caller this long (the station's and the air monitor's finding their entities
                             # and their live readings at start ask for it at about the same moment)


def parse_time(text: str) -> float:
    """Home Assistant's ISO time ("2026-10-27T11:22:43.420827+00:00") as an epoch."""
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC).timestamp()


GONE = ("unavailable", "unknown")   # the states Home Assistant gives a sensor it has no reading of: the value before them ends there
HOLD_SECONDS = 600   # how long a device may go without a change of any of its entities before it is taken to have stopped: a working
                     # device (the AirGradient monitor, the Ecowitt gateway) is read every minute or so and changes one or another of them
                     # every time (several sensors, each a little noisy: temperature, humidity, CO2, pressure ...), so ten reports with no
                     # change at all is a stop, not a still night (device.STALE_SECONDS says the same of its live states); one of its
                     # entities alone may rightly stay the same for hours (NOx 1, rain rate 0), and is held while the others change
REPORT_SECONDS = 120   # ... and once it has stopped, how long its values hold past its last change: about two reports (the one that
                       # changed something, and perhaps one more that changed nothing before it went quiet), not the whole HOLD_SECONDS
TOGETHER_SECONDS = 10  # the states of one report: Home Assistant stamps each of a device's entities as it writes it, a little apart, so
                       # a state this soon after the device's first change after a silence is of the same report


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


def cut(found: dict[str, list[tuple[float, float | None]]], changes: list[float], end: float) -> dict[str, list[tuple[float, float | None]]]:
    """These entities' states ({entity: [(when, value)]}) with every silence of their device cut: wherever `changes` (the times of every
    state of the device's entities, oldest first) are more than HOLD_SECONDS apart, or the last of them is more than HOLD_SECONDS before
    `end`, the device had stopped reporting without Home Assistant marking it unavailable. Each value held there ends (a None)
    REPORT_SECONDS after the device's last change; and where the device changes again, the value comes back unless the entity has a
    state of its own in that report (within TOGETHER_SECONDS of the device's first change then; its value from before the silence is
    not put back for a moment, nor into that stretch's lows and highs): Home Assistant records nothing when a device resumes with the
    same value (NOx 1, rain rate 0), so without it a steady entity would stay blank after the device was back."""
    marks = sorted(set(changes))
    gaps = [(a + REPORT_SECONDS, b) for a, b in zip(marks, [*marks[1:], None]) if (end if b is None else b) - a > HOLD_SECONDS]
    if not gaps:
        return found
    out = {}
    for entity, states in found.items():
        told: list[tuple[float, float | None]] = []
        i = 0
        for stop, back in gaps:   # (no state of any of the device's entities lies between a gap's stop and its back)
            while i < len(states) and states[i][0] < stop:
                told.append(states[i])
                i += 1
            held = told[-1][1] if told else None
            if held is None:
                continue
            told.append((stop, None))
            if back is not None and not (i < len(states) and states[i][0] - back <= TOGETHER_SECONDS):
                told.append((back, held))
        out[entity] = told + states[i:]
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
    """Home Assistant's REST API: every entity's state now, its settings and the recorded history of some entities."""

    def __init__(self, url: str, token: str, transport=None, clock=time.monotonic):
        self.client = httpx.AsyncClient(base_url=url.rstrip("/"), headers={"Authorization": f"Bearer {token}"}, timeout=60, transport=transport,
                                        verify=ssl_context())
        self.trouble = Trouble(url)
        self.units: dict[str, str] = {}   # entity id -> the unit Home Assistant shows it in (read with its states)
        self.clock = clock
        self._states: tuple[float, list[dict]] | None = None   # (when it came, the last /api/states answer), shared STATES_SHARE_SECONDS
        self._states_flight: asyncio.Future | None = None       # the /api/states request out now, which every caller awaits
        self._holders = 1                                       # its maker, and each `held` since: the last to close closes it

    def held(self) -> "HomeAssistant":
        """This client, taken by one more holder (a source, the station's API), which closes it once as its maker does."""
        self._holders += 1
        return self

    async def close(self):
        """Let go of it: closed once the last holder has."""
        self._holders -= 1
        if self._holders > 0:
            return
        if self._states_flight is not None and not self._states_flight.done():
            self._states_flight.cancel()
        await self.client.aclose()

    def let_go(self):
        """close() where nothing can be awaited (a constructor that fails, letting go of the hold it took): the hold is let go of now,
        and the client closed in the background if it was the last."""
        self._holders -= 1
        if self._holders <= 0:
            self._holders += 1   # (close lets go of it)
            close_soon(self.close)

    async def _get(self, path: str, **params):
        res = await self.client.get(path, params=params or None)
        res.raise_for_status()
        return res.json()

    async def states(self) -> list[dict]:
        """Every entity's state now ({"entity_id", "state", "attributes", "last_changed", "last_updated" ...}); their units are kept for
        converting what their history says. One answer is shared: a request already out is awaited rather than sent again,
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

    async def history(self, ids: list[str], start: float, end: float,
                      device: list[str] | None = None) -> dict[str, list[tuple[float, float | None]]]:
        """{entity id: [(when, value)]} for these entities between two epochs, each oldest first, as Home Assistant recorded them: a state
        only when it changed, the one held at `start` first; None from when it was unavailable. A value is not held across a silence of
        the device, HOLD_SECONDS with no change of any of these entities or of `device`'s (the rest of their device's, read with them so
        that a steady reading asked for alone, rain rate 0 or solar 0 at night, isn't taken for a stop): `cut`. An entity it has no states
        for is left out."""
        when = lambda t: datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        # (asked from HOLD_SECONDS earlier: the state Home Assistant gives as held at the start of a request is dated to the start, so a
        # silence that began before it would otherwise look like a change there, and its value be held into the time asked for)
        found = await self._get(f"/api/history/period/{when(start - HOLD_SECONDS)}", end_time=when(end),
                                filter_entity_id=",".join(dict.fromkeys([*ids, *(device or ())])), minimal_response="", no_attributes="")
        out, changes = {}, []
        for rows in found:
            if rows and (entity := rows[0].get("entity_id")) in {*ids, *(device or ())} and (states := states_of(rows)):
                changes += [t for t, _ in states]
                if entity in ids:
                    out[entity] = states
        # Home Assistant records a state only when it changes, so its history can't tell a steady value from a device that stopped
        # reporting (nor can its states: their `last_reported`, as /api/states serves it, isn't moved by a report of the same value).
        # A working device changes one entity or another every report, about every minute: once none has for HOLD_SECONDS, it has stopped.
        return {entity: from_start(states, start) for entity, states in cut(out, changes, end).items()}


def from_start(states: list[tuple[float, float | None]], start: float) -> list[tuple[float, float | None]]:
    """These states from `start`: the one held then (dated `start`) first, then those after it."""
    i = 0
    while i < len(states) and states[i][0] <= start:
        i += 1
    return [(start, states[i - 1][1]), *states[i:]] if i else states


__all__ = ["GONE", "HOLD_SECONDS", "REPORT_SECONDS", "TOGETHER_SECONDS", "HomeAssistant", "Trouble", "cut", "parse_time", "states_of"]
