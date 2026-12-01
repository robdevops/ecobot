"""Stand-ins for the Ecowitt and AirGradient HTTP APIs."""

import math
import zlib
from functools import lru_cache
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from lib.config import Config

TZ = ZoneInfo("Australia/Melbourne")
MAC = "AA:BB:CC:DD:EE:FF"
EVERY_SOURCE = ("Ecowitt", "AirGradient", "Pollen", "Forecast")   # every source, by name
HISTORY_DAYS = 548  # the fake station is 18 months old: enough for every test, and far quicker to archive than years
STEP = {"5min": 300, "30min": 1800, "4hour": 14400, "1day": 86400}


class StandInService:
    """A test's stand-in for the service's tools (lib.service.Service), served by ecobot-mcp in memory (tests/served.py) for the bot to
    call: `answers` is {tool: its answer}, each a dict (sent as JSON) or a function (args, meta) -> dict; every call is kept in `calls`
    as (tool, args)."""

    def __init__(self, **answers):
        self.answers, self.calls = answers, []

    def get(self, name):
        if name not in self.answers:
            return None
        service = self

        class Tool:
            async def call(self, args=None, meta=None):
                import json
                service.calls.append((name, dict(args or {})))
                answer = service.answers[name]
                return json.dumps(answer(dict(args or {}), meta) if callable(answer) else answer, ensure_ascii=False)
        return Tool()

    def __getitem__(self, name):
        return self.get(name)

    def __contains__(self, name):
        return name in self.answers

    def held(self, names):
        return list(names)


def gauges_result(live: dict, values: dict, today, air: dict | None = None, air_values: dict | None = None) -> dict:
    """current's result with context, as the bot reads it for its gauges, for a live reading ({group: {field: {value, unit}}}) and the
    days' figures (days.day_values_on's): each gauge's reading now and its figures (lib/service/current.py context_of), through JSON.
    With the air sensor's latest reading (`air`: {"pm2_5": {"value": 12.0, "unit": "µg/m³", ...}}, AirGradient.latest()'s, PM2.5 with
    its aqi_us and band worked out when not given) and its day figures ({"pm2_5_max": {day: value}}), its readings too (air_context_of)."""
    import json
    from lib.airgradient.metrics import pm25_aqi
    from lib.ecowitt.dashboard import GAUGES, live_value
    from lib.ecowitt.direction import point
    from lib.series import AIR
    from lib.service.current import air_context_of, air_entry, context_of
    sensors: dict = {}
    for gauge in GAUGES:
        value, beside = live_value(live, gauge.live), context_of(gauge.reading, live, values, {}, today, TZ)
        sent = gauge.live[1] in (live.get(gauge.live[0]) or {})   # (the compass, with no figures: there whenever the station sends it)
        if value is not None or beside or (gauge.kind == "compass" and sent):
            group, name = gauge.reading.split(".", 1)
            sensors.setdefault(group, {})[name] = {"value": value, "unit": gauge.unit, **beside}
            if gauge.kind == "compass" and value is not None:   # (as station_entry gives the wind's direction: its compass point)
                sensors[group][name]["compass"] = point(value)
    for column, metric in AIR.items() if air is not None or air_values else ():
        entry = dict((air or {}).get(column) or {})
        now = entry.get("value")
        if column == "pm2_5" and now is not None and "aqi_us" not in entry:
            entry["aqi_us"], entry["band"] = pm25_aqi(now)
        beside = air_context_of(column, now, metric.unit, air_values or {}, today)
        if now is not None:
            sensors.setdefault("air", {})[column] = {**air_entry(column, {"unit": metric.unit, **entry}), **beside}
        elif beside:
            sensors.setdefault("air", {})[column] = {"value": None, "unit": metric.unit, **beside}
    return json.loads(json.dumps({"sensors": sensors}))


def chart_data(title: str = "Temperature", drawn_by: dict | None = None) -> dict:
    """A chart as a service tool gives it (specs.to_json), with its drawn_by."""
    from lib.specs import Chart, Line, Panel, to_json
    data = to_json(Chart(title, "", [Panel(title, "°C", [Line("Outdoor", [1, 2], [1.0, 2.0])])]), TZ)
    return {**data, "drawn_by": drawn_by or {"tool": "summary", "arguments": {"period": "7d"}, "periods": []}}


def config(tmp_path, **over) -> Config:
    base = dict(telegram_token="1:x", openrouter_api_key="k", openrouter_base_url="http://x", openrouter_model="m", tz=TZ,
                ecowitt_api_key="a", ecowitt_app_key="b", airgradient_token="t", airgradient_location="42",
                airgradient_dashboard="https://example.com/live", state_path=tmp_path / "state.json",
                storage_path=tmp_path / "ecobot.sqlite", admin_only=False)   # tests that are about BOT_ADMIN_ONLY switch it on
    return Config(**{**base, **over})


@lru_cache(maxsize=None)  # pure and called for every sample of every request
def temp(ts: int) -> float:
    """Outdoor temperature: daily cycle peaking ~3pm local, slowly warming over the days."""
    local = datetime.fromtimestamp(ts, timezone.utc).astimezone(TZ)
    return 14 + 6 * math.sin((local.hour + local.minute / 60 - 9) / 24 * 2 * math.pi) + ts / 86400 % 5 * 0.1


@lru_cache(maxsize=None)  # pure and called for every sample of every request
def humidity(ts: int) -> float:
    """Outdoor humidity: the mirror of the temperature, so it is highest at night."""
    return 70 - (temp(ts) - 14) * 2.5


@lru_cache(maxsize=None)  # pure and called for every sample of every request
def rain_day(ts: int) -> float:
    """The rain counter, from 2pm to midnight: every 8th day of the year is wet (5 mm), the 4th after
    it is a trace (0.5 mm), the rest are dry."""
    local = datetime.fromtimestamp(ts, timezone.utc).astimezone(TZ)
    amount = {0: 5.0, 4: 0.5}.get(local.timetuple().tm_yday % 8, 0.0)
    return amount if local.hour >= 14 else 0.0


@lru_cache(maxsize=None)  # pure and called for every sample of every request
def gust(ts: int) -> float:
    local = datetime.fromtimestamp(ts, timezone.utc).astimezone(TZ)
    return 20.0 + local.day % 7 * 3 + (10 if local.hour == 15 else 0)


@lru_cache(maxsize=None)  # pure and called for every sample of every request
@lru_cache(maxsize=None)
def pressure(ts: int) -> float:
    """Relative pressure: a slow swing over about a week, with a small twice-daily tide."""
    return 1015 + 8 * math.sin(ts / 86400 / 1.1) + 0.7 * math.sin(ts / 3600 / 12 * 2 * math.pi)


def direction(ts: int) -> float:
    """Wind direction that keeps crossing north: 350, 0, 10 degrees in turn (a plain average would say south)."""
    return (350 + ts // 300 % 3 * 10) % 360


@lru_cache(maxsize=None)  # pure and called for every sample of every request
def wind_speed(ts: int) -> float:
    """Calm from midnight to 6am local, 10 km/h to 6pm, then 25 km/h."""
    hour = datetime.fromtimestamp(ts, timezone.utc).astimezone(TZ).hour
    return 0.0 if hour < 6 else 10.0 if hour < 18 else 25.0


@lru_cache(maxsize=None)
def uv_index(ts: int) -> float:
    """Dark until 7am local, a daytime hump peaking at 11 around 1pm, dark again from 7pm."""
    local = datetime.fromtimestamp(ts, timezone.utc).astimezone(TZ)
    hours = local.hour + local.minute / 60
    return 0.0 if hours < 7 or hours > 19 else round(11 * (1 - ((hours - 13) / 6) ** 2), 1)


WHOLE = ("humidity", "wind_direction")   # what the station writes as whole numbers ("62", "350"); its UV too when it is whole ("3", "10.5")


def written(name: str, value: float) -> str:
    """A reading as the station writes it: one decimal, but none for the WHOLE readings, nor for a UV index that is whole."""
    return writer(name)(value)


def writer(name: str):
    """written(name, ...) as a function of the value alone (the fake history writes a field's every value with it)."""
    base = name.removesuffix("_low").removesuffix("_high")
    if base in WHOLE:
        return "{:.0f}".format
    if base == "uvi":
        return lambda value: out[:-2] if (out := f"{value:.1f}").endswith(".0") else out
    return "{:.1f}".format


class FakeEcowitt:
    """Handles /device/list, /device/real_time and /device/history like api.ecowitt.net."""

    def __init__(self, busy_first: bool = False, history_days: int = HISTORY_DAYS, zone: str | None = "Australia/Melbourne"):
        """zone: the time zone the device list names (date_zone_id), None for none."""
        self.calls: list[dict] = []
        self.busy = busy_first
        self.history_days = history_days
        self.zone = zone

    def __call__(self, request: httpx.Request) -> httpx.Response:
        p = dict(request.url.params)
        self.calls.append({"path": request.url.path.rsplit("/", 1)[-1], **p})
        if self.busy:
            self.busy = False
            return httpx.Response(200, json={"code": -1, "msg": "System is busy."})
        path = request.url.path.rsplit("/", 1)[-1]
        if path == "list":
            return self._ok({"list": [{"mac": MAC.lower(), "name": "Fairleigh", "longitude": 145.0, "latitude": -37.8,
                                       "createtime": int((datetime.now(timezone.utc) - timedelta(days=self.history_days)).timestamp()),
                                       **({"date_zone_id": self.zone} if self.zone else {})}]})
        if path == "real_time":
            now = int(datetime.now(timezone.utc).timestamp())
            return self._ok({"outdoor": {"temperature": {"time": str(now), "unit": "℃", "value": "12.3"}}})
        return self._ok(self._history(p))

    @staticmethod
    def _ok(data):
        return httpx.Response(200, json={"code": 0, "msg": "success", "data": data})

    @staticmethod
    def _history(p: dict) -> dict:
        step = STEP[p["cycle_type"]]
        parse = lambda s: int(datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ).timestamp())
        start, end = parse(p["start_date"]), parse(p["end_date"])
        first = start - start % step if p["cycle_type"] == "1day" else start + -start % step  # on the clock; 1day buckets are UTC days
        times = range(first, end + 1, step)
        keys = [str(ts) for ts in times]
        every = 300 if step <= 1800 else 3600   # each bucket's samples: its first, and its lowest and highest (but for 5 minutes)
        n = step // every
        out: dict = {}
        for group in p["call_back"].split(","):
            named = {"outdoor": [("temperature", temp), ("humidity", humidity), ("dew_point", temp)], "rainfall": [("daily", rain_day)], "pressure": [("relative", pressure)], "wind": [("wind_gust", gust), ("wind_direction", direction), ("wind_speed", wind_speed)], "solar_and_uvi": [("uvi", uv_index), ("solar", lambda ts: uv_index(ts) * 80)]}
            fields: dict = {}
            for name, fn in named.get(group, [("temperature", temp)] if group == "indoor" else []):   # (no piezo gauge)
                if not keys:
                    continue
                unit, write = "%" if name == "humidity" else "℃", writer(name)
                samples = [fn(t) for t in range(first, times[-1] + step, every)]
                if n == 1:
                    fields[name] = {"unit": unit, "list": dict(zip(keys, map(write, samples)))}
                    continue
                buckets = [samples[i:i + n] for i in range(0, len(samples), n)]
                fields[name] = {"unit": unit, "list": {k: write(b[0]) for k, b in zip(keys, buckets)}}
                if p["cycle_type"] != "5min":
                    fields[name + "_low"] = {"unit": unit, "list": {k: write(min(b)) for k, b in zip(keys, buckets)}}
                    fields[name + "_high"] = {"unit": unit, "list": {k: write(max(b)) for k, b in zip(keys, buckets)}}
            out[group] = fields
        return out


# series -> (the entity's name after sensor.ws2900_, Home Assistant's unit, its number at a time): what a Home Assistant with the Ecowitt integration holds
HA_PREFIX = "sensor.ws2900_"
HA_STATES = {
    "outdoor_temperature": ("°C", temp, 1), "humidity": ("%", humidity, 0), "dewpoint": ("°C", lambda t: temp(t) - 3, 1),
    "feels_like_temperature": ("°C", lambda t: temp(t) - 1, 1), "indoor_temperature": ("°C", lambda t: 21.0, 1),
    "indoor_humidity": ("%", lambda t: 55.0, 0), "relative_pressure": ("hPa", pressure, 1), "wind_speed": ("km/h", wind_speed, 1),
    "wind_gust": ("km/h", gust, 1), "wind_direction": ("°", direction, 0), "daily_rain": ("mm", rain_day, 1), "rain_rate": ("mm/h", lambda t: 0.0, 1),
    "solar_radiation": ("W/m²", lambda t: uv_index(t) * 80, 1), "uv_index": ("UV index", uv_index, 1),
}
HA_STEP = 64   # the gateway reports about once a minute
# A real gateway's readings almost never repeat from one report to the next (several sensors, each a little noisy): the entities it is
# told stopped by (lib/ecowitt/hass_map.py HEARTBEAT) each wobble a little from report to report around the weather functions, so one or
# another of them changes every report, as Home Assistant records of a working station
HA_WOBBLE = {"outdoor_temperature": 0.2, "humidity": 1, "indoor_temperature": 0.3, "indoor_humidity": 1, "relative_pressure": 0.1}


def wobble(name: str, ts: float) -> float:
    """The report at `ts`'s own wobble of a HEARTBEAT entity (0 for the others): -1, 0 or 1 times its HA_WOBBLE, the same each time asked."""
    if name not in HA_WOBBLE:
        return 0.0
    return HA_WOBBLE[name] * (zlib.crc32(f"{name}:{int(ts) // HA_STEP}".encode()) % 3 - 1)


class FakeHomeAssistant:
    """Handles /api/config, /api/states and /api/history/period like Home Assistant with the Ecowitt integration set up, from the same weather
    functions as FakeEcowitt. It has recorded `history_days` days; a state is recorded only when its number changes, as Home Assistant does.
    `off`: it answers 503 (it is down); `units`: another unit for an entity (what its owner chose to see); `outages`: [(from, until)]
    epochs when the station was off, which its history records as each entity's "unavailable" (then nothing until it is back);
    `silences`: [(from, until)] epochs when the station stopped reporting without Home Assistant marking it unavailable, which its history
    records nothing of (the value before held as the state, as Home Assistant gives it), and its states show unchanged since `from`."""

    def __init__(self, history_days: float = 10, begins: float | None = None, units: dict | None = None, token: str = "tok",
                 outages: list[tuple[float, float]] | None = None, silences: list[tuple[float, float]] | None = None):
        self.begins = begins if begins is not None else datetime.now(timezone.utc).timestamp() - history_days * 86400
        self.units, self.token, self.off = units or {}, token, False
        self.outages, self.silences = outages or [], silences or []
        self.calls: list[dict] = []
        self._answered: dict[tuple, bytes] = {}   # the history of a finished span, once made (the archive asks for each day once a cycle)

    def number(self, name: str, ts: float) -> float:
        unit, fn, decimals = HA_STATES[name]
        value = round(fn(int(ts)) + wobble(name, ts), decimals)
        return self.convert(name, value)

    def convert(self, name: str, value: float) -> float:
        """The number in the unit its owner chose to see (Fahrenheit, mph ... as `units` says)."""
        unit = self.units.get(name)
        return {"°F": lambda v: round(v * 9 / 5 + 32, 1), "mph": lambda v: round(v / 1.609344, 1), "inHg": lambda v: round(v / 33.8639, 2)}[unit](value) if unit else value

    def unit(self, name: str) -> str:
        return self.units.get(name, HA_STATES[name][0])

    def apart(self, name: str) -> float:
        """How long after a report's first entity this one is written: Home Assistant stamps each as it writes it, a few ms apart."""
        return list(HA_STATES).index(name) * 0.004

    def out(self, ts: float) -> bool:
        return any(a <= ts < b for a, b in self.outages)

    def silent(self, ts: float) -> float | None:
        """The start of the silence `ts` is in (None: the station is reporting then)."""
        return next((a for a, b in self.silences if a <= ts < b), None)

    def recorded(self, name: str, ts: float):
        """What Home Assistant holds for an entity at `ts`: "unavailable" in an outage, else its number then, or in a silence the number
        of the last report before it."""
        if (began := self.silent(ts)) is not None:
            ts = (int(began) - 1) // HA_STEP * HA_STEP
        return "unavailable" if self.out(ts) else self.number(name, ts)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append({"path": request.url.path, **dict(request.url.params)})
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"message": "401: Unauthorized"})
        if self.off:
            return httpx.Response(503, text="unavailable")
        path = request.url.path
        now = datetime.now(timezone.utc).timestamp()
        if path == "/api/config":
            return httpx.Response(200, json={"time_zone": "Australia/Melbourne", "latitude": -37.8, "longitude": 145.0, "location_name": "Home"})
        if path == "/api/states":
            began = self.silent(now)
            at = datetime.fromtimestamp(now - 20 if began is None else began - 20, timezone.utc).isoformat()
            states = [{"entity_id": HA_PREFIX + n, "state": str(self.number(n, now) if began is None else self.recorded(n, now)), "attributes": {"unit_of_measurement": self.unit(n)},
                       "last_changed": at, "last_updated": at} for n in HA_STATES]
            return httpx.Response(200, json=[*states, {"entity_id": "light.kitchen", "state": "on", "attributes": {}}])
        start = datetime.fromisoformat(path.rsplit("/", 1)[-1]).timestamp()
        end = datetime.fromisoformat(request.url.params["end_time"]).timestamp() if "end_time" in request.url.params else start + 86400
        key = (start, end, request.url.params["filter_entity_id"])
        if end < now and key in self._answered:
            return httpx.Response(200, content=self._answered[key], headers={"content-type": "application/json"})
        out = []
        for entity in request.url.params["filter_entity_id"].split(","):
            name = entity.removeprefix(HA_PREFIX)
            if name not in HA_STATES:
                continue
            rows, last = [], None
            first = int(max(start, self.begins) // HA_STEP * HA_STEP)
            if self.begins < start:   # held before the start: its state at the start is the first row
                last = self.recorded(name, int(start) // HA_STEP * HA_STEP)
                rows.append({"entity_id": entity, "state": str(last), "last_changed": datetime.fromtimestamp(start, timezone.utc).isoformat()})
            for ts in range(first, int(min(end, now)), HA_STEP):
                if ts < self.begins or self.silent(ts) is not None:   # (nothing is recorded in a silence)
                    continue
                value = "unavailable" if self.out(ts) else self.number(name, ts)
                if value != last:
                    row = {"state": str(value), "last_changed": datetime.fromtimestamp(ts + 0.25 + self.apart(name), timezone.utc).isoformat()}
                    rows.append({"entity_id": entity, **row} if not rows else row)
                    last = value
            if rows:
                out.append(rows)
        reply = httpx.Response(200, json=out)
        if end < now:
            self._answered[key] = reply.content
        return reply


def home_assistant_transport(fake: FakeHomeAssistant | None = None, **kw) -> tuple[httpx.MockTransport, FakeHomeAssistant]:
    fake = fake or FakeHomeAssistant(**kw)
    return httpx.MockTransport(fake), fake


def ecowitt_transport(fake: FakeEcowitt | None = None, history_days: int = HISTORY_DAYS) -> tuple[httpx.MockTransport, FakeEcowitt]:
    """history_days: how old the fake station is; tests of the archive's behaviour use a young one, which is much quicker."""
    fake = fake or FakeEcowitt(history_days=history_days)
    return httpx.MockTransport(fake), fake


def air_row(ts: datetime, pm25: float = 5.0, pm10: float = 8.0, pm1: float = 3.0) -> dict:
    return {"timestamp": ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"), "locationName": "Outdoor",
            "locationType": "outdoor", "pm02_corrected": pm25, "pm10_corrected": pm10, "pm01_corrected": pm1, "rco2_corrected": 450,
            "tvocIndex": 100, "noxIndex": 1, "atmp_corrected": 18.0 + ts.hour / 4, "rhum_corrected": 60.0 - ts.hour}


def air_transport(rows_per_day: int = 24, oldest: datetime | None = None, hourly_before: datetime | None = None,
                  outage: tuple[datetime, datetime] | None = None) -> tuple[httpx.MockTransport, list]:
    """Like AirGradient's v1 API: `past` takes at most 10 days (422 otherwise), answers 404 when
    there is no data, and gives 5-minute buckets (rows_per_day = 288) or hourly ones for anything
    before hourly_before. oldest: the sensor's first reading; outage: (from, to) with no readings. transport.spans lists each past request."""
    calls: list = []
    spans: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        kind = request.url.path.rsplit("/", 1)[-1]
        calls.append(kind)
        if kind == "current":
            return httpx.Response(200, json=air_row(datetime.now(timezone.utc), pm25=12.0))
        start = datetime.strptime(request.url.params["from"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        end = datetime.strptime(request.url.params["to"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        spans.append((start, end))
        if end - start > timedelta(days=10):
            return httpx.Response(422, json={"message": "from .. to interval is too large"})
        rows, t = [], start
        while t <= end:
            hourly = hourly_before is not None and t < hourly_before
            if (oldest is None or t >= oldest) and not (outage and outage[0] <= t < outage[1]):
                rows.append(air_row(t, pm25=5 + (t.hour % 12)))
            t += timedelta(hours=1 if hourly else 24 / rows_per_day)
        return httpx.Response(200, json=rows) if rows else httpx.Response(404, json={"message": "No data available"})

    transport = httpx.MockTransport(handler)
    transport.spans = spans
    return transport, calls


# ---------- the bot's file, holding what a test puts in it ----------
def storage_with(tmp_path, *responses, mac: str = "M", now: float | None = None):
    """A new storage (lib/storage) holding these Ecowitt responses, written as a fetch writes them: (cycle, groups, data, start, end)
    each, data in the cloud's shape ({group: {field: {"unit", "list"}}})."""
    from lib.storage import Storage
    storage = Storage(tmp_path / "ecobot.sqlite", TZ)
    for cycle, groups, data, start, end in responses:
        storage.writer.run(lambda w: w.put_ecowitt(mac, cycle, groups, data, start, end, now), ())
    return storage


def bands_of(storage, mac: str, series: str, start: int, end: int) -> dict[int, tuple[float, float]]:
    """{5-minute mark: (lowest, highest)} of a reading's bands in the storage (those of the newest 5 minutes too, which may have no reading
    yet)."""
    from lib.storage.catalogue import column_of
    group, field = series.split(".", 1)
    sensor, (column, _) = storage.sensors.find(mac, group), column_of(group, field)
    rows = storage.read_now(lambda r: r.db.execute(f'SELECT ts, "{column}_lo", "{column}_hi" FROM {sensor.kind} WHERE sensor = ? AND res = '
                                                   f"'5min' AND ts BETWEEN ? AND ? AND \"{column}_lo\" IS NOT NULL", (sensor.id, start, end)).fetchall())
    return {ts: (lo, hi) for ts, lo, hi in rows}


def fetcher_on(storage, api=None, groups=(), mac: str = "M"):
    """A fetcher of the station's history from `storage` (asking `api` for what it lacks)."""
    from lib.ecowitt.fetch import Fetcher, Recent
    return Fetcher(api, storage, Recent(), mac, list(groups), TZ)


# ---------- a station whose whole history is already archived (built once per test session) ----------
async def archived_station(tmp_path, cache_file):
    """(Ecowitt, fake) with a copy of the session's archive (its ecobot.sqlite): what `await Archive(eco).run_once()` would leave,
    without paying for it in every test. fake.calls is empty."""
    import shutil

    from lib.ecowitt import Ecowitt
    transport, fake = ecowitt_transport()
    cfg = config(tmp_path)
    shutil.copy(cache_file, cfg.storage_path)
    eco = Ecowitt(cfg, transport=transport)
    await eco.start()
    fake.calls.clear()
    return eco, fake


def draws(monkeypatch, render):
    """ecobot-mcp's drawing (lib/chart_images.render, which the server in memory draws with, tests/served.py: the bot draws nothing
    itself) stood in for by render(chart, tz) -> PNG bytes (or anything the test sends as the picture)."""
    from lib import chart_images
    monkeypatch.setattr(chart_images, "render", lambda chart, tz, dark=None: (render(chart, tz), bool(dark)))


# ---------- the irrigation controller (lib/irrigation: the bot's and irrigation-mcp's) ----------
TUYA_SECRET = "s3cret"
TUYA_STATUS = [{"code": "switch", "value": False}, {"code": "battery_percentage", "value": 100}, {"code": "weather_delay", "value": "cancel"},
               {"code": "countdown", "value": 0}, {"code": "work_state", "value": "idle"}, {"code": "use_time_one", "value": 40}]   # as the controller answered


def tuya_config(tmp_path, **over) -> Config:
    """The settings with the controller's three (client id "cid", secret TUYA_SECRET, device "dev1")."""
    return config(tmp_path, tuya_device_id="dev1", tuya_client_id="cid", tuya_client_secret=TUYA_SECRET, **over)


class FakeTuya:
    """Stands in for the Tuya cloud: records the signed requests it gets and checks each signature."""

    def __init__(self, status=None, fail_token_once=False):
        self.calls, self.status, self.token_n, self.fail_token_once = [], status if status is not None else TUYA_STATUS, 0, fail_token_once

    def __call__(self, request: httpx.Request) -> httpx.Response:
        import json

        from lib.irrigation.tuya import sign
        h, path = request.headers, request.url.raw_path.decode()
        body = request.content
        token = h.get("access_token", "")
        expected = sign("cid", TUYA_SECRET, token, h["t"], h["nonce"], request.method, path, body)   # signed over what was sent
        assert h["sign"] == expected and h["client_id"] == "cid" and h["sign_method"] == "HMAC-SHA256"
        if path.startswith("/v1.0/token"):
            self.token_n += 1
            return httpx.Response(200, json={"success": True, "result": {"access_token": f"tok{self.token_n}", "expire_time": 7200}})
        self.calls.append((request.method, path, json.loads(body) if body else None, token))
        if self.fail_token_once and token == "tok1":
            self.fail_token_once = False
            return httpx.Response(200, json={"success": False, "code": 1010, "msg": "token invalid"})
        if path.endswith("/status"):
            return httpx.Response(200, json={"success": True, "result": self.status})
        return httpx.Response(200, json={"success": True, "result": True})


class FakeController:
    """The irrigation controller (lib/irrigation/tuya.Tuya's methods) in memory: its status, the commands it was sent, and `down` (it
    can't be reached: IrrigationError)."""

    def __init__(self, **status):
        self.status_now = {"switch": False, "battery_percentage": 100, "weather_delay": "cancel", "work_state": "idle", **status}
        self.commands, self.down = [], False

    def _reachable(self):
        from lib.irrigation import IrrigationError
        if self.down:
            raise IrrigationError("Tuya request failed (ConnectError)")

    async def status(self):
        self._reachable()
        return dict(self.status_now)

    async def delay(self, duration):
        self._reachable()
        self.commands.append(("delay", duration))
        self.status_now["weather_delay"] = duration                      # the controller reports it

    async def set_switch(self, on):
        self._reachable()
        self.commands.append(("switch", on))
        self.status_now["switch"] = on

    async def water(self, minutes):
        self._reachable()
        self.commands.append(("water", minutes))
        self.status_now.update(switch=True, work_state="manual", countdown=minutes * 60)
