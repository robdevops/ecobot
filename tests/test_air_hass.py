"""The air sensor's ranges read back from Home Assistant: its entities found by name, its states told as 5-minute lows and highs, and only
those kept whose average agrees with ecobot-mcp's reading."""
import logging
import time
from datetime import datetime, timezone

import httpx
import pytest

from lib.airgradient import AirGradient
from lib.airgradient.homeassistant import checked, entity_ids, find_prefix, live, ranges
from lib.airgradient.metrics import STORED
from lib.homeassistant import HOLD_SECONDS, REPORT_SECONDS, HomeAssistant
from lib.timeutil import naive_local
from tests.fakes import air_transport, config

pytestmark = pytest.mark.usefixtures("ha_states_unshared")   # (its fake Home Assistant changes between requests)

PREFIX = "sensor.open_air_"


def state(entity, value, unit=""):
    return {"entity_id": entity, "state": str(value), "attributes": {"unit_of_measurement": unit} if unit else {}}


def test_the_sensor_is_found_by_its_index_entities_and_with_several_the_one_whose_reading_is_nearest():
    states = [state("sensor.ws2900_outdoor_temperature", 18), state(PREFIX + "voc_index", 140), state(PREFIX + "pm2_5", 6, "µg/m³"),
              state("sensor.kitchen_voc_index", 300), state("light.kitchen", "on")]
    assert find_prefix(states, {"voc_index": 150}) == (PREFIX, 2)
    assert find_prefix(states, {"voc_index": 290}) == ("sensor.kitchen_", 2)
    assert find_prefix([state("sensor.ws2900_humidity", 60)]) == (None, 0)
    assert entity_ids(PREFIX, states) == {PREFIX + "voc_index": "voc_index", PREFIX + "pm2_5": "pm2_5"}   # only what it has


def test_states_become_each_five_minutes_mean_lowest_and_highest_and_a_bucket_still_going_waits():
    t0 = 1_793_000_100 // 300 * 300
    history = {PREFIX + "voc_index": [(t0 - 30, 100.0), (t0 + 60, 120.0), (t0 + 240, 90.0), (t0 + 360, 110.0)],
               PREFIX + "temperature": [(t0 - 30, 68.0)]}
    ids = {PREFIX + "voc_index": "voc_index", PREFIX + "temperature": "air_temperature"}
    got = ranges(history, ids, {PREFIX + "temperature": "°F"}, t0, t0 + 599, now=t0 + 450, width=300)
    mean, lo, hi = got["voc_index"][t0]
    assert (lo, hi) == (90.0, 120.0) and abs(mean - (100 * 60 + 120 * 180 + 90 * 60) / 300) < 1e-9
    assert t0 + 300 not in got["voc_index"]                                         # still going at now: left for the next time
    assert got["air_temperature"][t0] == (20.0, 20.0, 20.0)                          # 68°F in ecobot-mcp's °C; it never changed


def test_only_agreeing_buckets_of_agreeing_metrics_are_kept_and_the_bots_own_range_stays():
    rows = [{"ts": t * 300, "voc_index": 100.0, "pm2_5": 5.0, **({"_range": {"voc_index": (95, 105)}} if t == 0 else {})} for t in range(20)]
    found = {"voc_index": {t * 300: (100.0 + (30 if t == 5 else 2), 90.0, 115.0) for t in range(20)},   # one five minutes is off
             "pm2_5": {t * 300: (11.0, 9.0, 13.0) for t in range(20)},                                 # raw PM2.5: twice the reading
             "co2": {t * 300: (450.0, 440.0, 460.0) for t in range(20)}}                              # no reading to compare: no line
    keep, fill, verdict = checked(found, rows)
    assert set(keep["voc_index"]) == {t * 300 for t in range(20)} - {0, 1500}         # ecobot-mcp's own and the one that is off are not
    assert "pm2_5" not in keep and verdict["pm2_5"] == (20, 0) and verdict["voc_index"] == (20, 19)
    assert keep["co2"] == {} and verdict["co2"] == (0, 0)
    assert fill == [{"ts": t * 300, "co2": 450.0, "_range": {"co2": (440.0, 460.0)}} for t in range(20)]   # what ecobot-mcp lacks of an agreeing metric


class FakeHA:
    """Home Assistant with an AirGradient sensor: a VOC index that wanders 20 either side of the cloud's 100 within each five minutes, and a
    PM2.5 that is the raw reading, twice the cloud's corrected one."""

    def __init__(self, voc=True):
        self.voc, self.calls, self.off = voc, [], False
        self.live = lambda: [state(PREFIX + "voc_index", 100), state(PREFIX + "pm2_5", 24, "µg/m³")]   # its states now

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request.url.path)
        if self.off:
            return httpx.Response(503)
        if request.url.path == "/api/states":
            return httpx.Response(200, json=self.live() if self.voc else [state("sensor.ws2900_outdoor_temperature", 18)])
        start = datetime.fromisoformat(request.url.path.rsplit("/", 1)[-1]).timestamp()
        end = min(datetime.fromisoformat(request.url.params["end_time"]).timestamp(), time.time())
        out = []
        for entity in request.url.params["filter_entity_id"].split(","):
            rows = []
            for t in range(int(start) // 60 * 60, int(end), 60):
                value = 100 + (20 if t // 60 % 2 else -20) if entity.endswith("voc_index") else 2 * (5 + datetime.fromtimestamp(t, timezone.utc).hour % 12)
                rows.append({"entity_id": entity, "state": str(value), "last_changed": datetime.fromtimestamp(t, timezone.utc).isoformat()})
            out.append(rows)
        return httpx.Response(200, json=out)


async def air_with(tmp_path, fake):
    transport, _ = air_transport(rows_per_day=288)
    air = AirGradient(config(tmp_path), transport=transport, ha=HomeAssistant("http://ha", "tok", httpx.MockTransport(fake)))
    await air.start()
    await air.settle()   # (the rest of its start, in the warm-up: Home Assistant's entities of it, the cloud's name for it)
    return air


async def test_the_voc_index_gets_home_assistants_ranges_and_the_raw_pm25_none_said_once(tmp_path, caplog):
    fake = FakeHA()
    air = await air_with(tmp_path, fake)
    caplog.set_level(logging.INFO)
    await air.import_history()
    now = time.time()
    rows, _, _ = await air.rows(*(naive_local(t, air.tz) for t in (now - 36 * 3600, now - 600)))   # (a finished day among them: checked against the cloud)
    with_range = [r for r in rows if "voc_index" in r.get("_range", {})]
    assert len(with_range) > 50 and all(r["_range"]["voc_index"] == (80.0, 120.0) for r in with_range)
    line = air._chart(["voc_index"], rows, "today").panels[0].lines[0]
    assert line.low is not None and min(line.low) == 80.0 and max(line.high) == 120.0                 # the chart is shaded from them
    assert "Backfill HA (AirGradient): " in caplog.text
    # Home Assistant is the first source here, so its raw PM2.5 is the one kept for its days, and the cloud's (twice as different) fills no
    # gaps of it: said once, with the fix. Its other metrics (CO2 ...) fill the cells Home Assistant has nothing for
    raw = lambda ts: 2 * (5 + datetime.fromtimestamp(ts, timezone.utc).hour % 12)
    assert all(r["pm2_5"] == raw(r["ts"]) and r["co2"] == 450 for r in rows)
    assert caplog.text.count("the cloud's PM2.5 isn't the reading ecobot-mcp keeps") == 1 and "set the monitor's PM2.5 correction" in caplog.text
    short, _, _ = await air.rows(*(naive_local(t, air.tz) for t in (now - 6 * 3600, now - 600)))   # a few hours: Home Assistant's minutes
    assert len(short) > 300 and {r["voc_index"] for r in short} == {80.0, 120.0} and not any("_range" in r for r in short)
    assert all(r["pm2_5"] == raw(r["ts"]) for r in short)
    await air.import_history()                                                         # the next time: the last hours, nothing said again
    await air.rows(*(naive_local(t, air.tz) for t in (now - 60 * 3600, now - 600)))   # (another day checked against the cloud)
    assert caplog.text.count("isn't the reading ecobot-mcp keeps") == 1 and caplog.text.count("Backfill HA (AirGradient)") == 1
    await air.close()


async def test_no_airgradient_in_home_assistant_is_said_once_and_a_failing_one_is_said_once_too(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    fake = FakeHA(voc=False)
    air = await air_with(tmp_path, fake)                                              # (the monitor is looked for at start)
    await air.import_history()
    await air.import_history()
    assert caplog.text.count("Home Assistant has no AirGradient monitor") == 1 and not [c for c in fake.calls if c.startswith("/api/history")]
    fake.off = True
    await air.import_history()
    await air.import_history()
    assert caplog.text.count("Home Assistant: the history of the air monitor failed") == 1
    fake.off = False
    await air.import_history()
    assert "Home Assistant is answering again" in caplog.text
    await air.close()


async def test_without_home_assistant_there_is_nothing_to_import(tmp_path):
    transport, _ = air_transport()
    air = AirGradient(config(tmp_path), transport=transport)
    assert air.ha is None and await air.import_history() is None
    await air.close()


async def test_the_air_sensor_shares_the_weather_stations_home_assistant_and_its_ranges_are_imported_on_a_schedule(tmp_path, monkeypatch):
    from ecobot_mcp import core
    from lib.ecowitt import Ecowitt
    from tests.fakes import ecowitt_transport, home_assistant_transport
    cfg = config(tmp_path, homeassistant_url="http://ha", homeassistant_token="tok")
    eco_t, _ = ecowitt_transport()
    ha_t, _ = home_assistant_transport()
    air_t, _ = air_transport()
    eco_init, air_init = Ecowitt.__init__, AirGradient.__init__
    monkeypatch.setattr(core.Ecowitt, "__init__", lambda self, c, **kw: eco_init(self, c, eco_t, ha_t, **kw))
    monkeypatch.setattr(core.AirGradient, "__init__", lambda self, c, **kw: air_init(self, c, transport=air_t, **kw))
    monkeypatch.setattr(core, "HomeAssistant", lambda url, token: HomeAssistant(url, token, ha_t))   # (the shared client on the fake)
    sources, _ = await core.start_sources(cfg)
    eco, air = sources
    assert air.ha is eco.ha and air.ha is not None and eco.home.ha is eco.ha              # one client, so Home Assistant failing is said once
    assert (await eco.ha.states())[0]["entity_id"].startswith("sensor.")                  # ... on the fake Home Assistant, not the network
    await air.close()
    assert not eco.ha.client.is_closed                                                   # each holder lets go of it once: the last closes it
    await eco.close()
    assert eco.ha.client.is_closed


async def test_a_weather_station_that_fails_to_start_leaves_the_shared_file_and_client_open_for_the_air_sensor(tmp_path, monkeypatch, caplog):
    from ecobot_mcp import core
    from lib.ecowitt import Ecowitt
    from tests.fakes import ecowitt_transport, home_assistant_transport
    cfg = config(tmp_path, homeassistant_url="http://ha", homeassistant_token="tok")
    eco_t, _ = ecowitt_transport()
    ha_t, _ = home_assistant_transport()
    air_t, _ = air_transport()
    eco_init, air_init = Ecowitt.__init__, AirGradient.__init__
    monkeypatch.setattr(core.Ecowitt, "__init__", lambda self, c, **kw: eco_init(self, c, eco_t, ha_t, **kw))
    monkeypatch.setattr(core.AirGradient, "__init__", lambda self, c, **kw: air_init(self, c, transport=air_t, **kw))
    monkeypatch.setattr(core, "HomeAssistant", lambda url, token: HomeAssistant(url, token, ha_t))

    async def broken(self, wait=True):
        raise RuntimeError("the station's start failed")
    monkeypatch.setattr(core.Ecowitt, "start", broken)
    with caplog.at_level(logging.WARNING):
        (air,) = (await core.start_sources(cfg))[0]
    assert "closed database" not in caplog.text                                         # the station let go of its hold only
    assert await air.store.storage.read(lambda r: r.meta("tz")) is not None              # the file is still open for the sensor
    assert air.ha is not None and not air.ha.client.is_closed
    await air.close()                                                                    # the last holder of both: it closes both
    assert air.ha.client.is_closed
    with pytest.raises(Exception):
        air.store.storage.write_db.execute("SELECT 1")


async def test_the_air_sensor_lets_go_of_the_shared_client_even_when_the_rest_of_its_close_fails(tmp_path, monkeypatch):
    from lib.airgradient import source
    transport, _ = air_transport()
    ha = HomeAssistant("http://ha", "tok")
    air = AirGradient(config(tmp_path, homeassistant_url="http://ha", homeassistant_token="tok"), transport=transport, ha=ha)
    await ha.close()                                                                     # (the maker's hold: the sensor's is the last)

    async def broken(self):
        raise RuntimeError("the file couldn't be closed")
    monkeypatch.setattr(source.Source, "close", broken)
    with pytest.raises(RuntimeError):
        await air.close()
    assert ha.client.is_closed


async def test_without_the_weather_station_the_air_sensor_has_a_home_assistant_client_of_its_own(tmp_path):
    transport, _ = air_transport()
    air = AirGradient(config(tmp_path, homeassistant_url="http://ha", homeassistant_token="tok"), transport=transport)
    assert air.ha is not None
    await air.close()
    assert air.ha.client.is_closed


async def test_home_assistants_states_are_the_live_reading_and_are_sampled_like_the_monitors_while_it_does_not_answer(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from lib.airgradient import source
    from lib.storage.catalogue import HOME_ASSISTANT
    t0 = 1_793_000_100 // 300 * 300
    clock = NS(t=float(t0))
    monkeypatch.setattr(source, "time", NS(time=lambda: clock.t))
    fake = FakeHA()
    fake.live = lambda: [state(PREFIX + "voc_index", 100 + (clock.t - t0) // 60), state(PREFIX + "pm2_5", 24, "µg/m³")]
    air = await air_with(tmp_path, fake)
    reading = (await air.latest()).reading
    assert reading["pm2_5"]["value"] == 24.0 and reading["voc_index"]["value"] == 100.0 and reading["sensor"] == "Outdoor"   # Home Assistant's states, with the cloud's name
    assert air.warmer.interval == source.SAMPLE_SECONDS                                 # read every minute, as the monitor would be
    for k in range(6):
        clock.t = t0 + 60 * k + 1
        await air.warm()
    rows = await air.store.load(t0, t0 + 600, srcs=(HOME_ASSISTANT,))
    assert rows[0]["ts"] == t0 and rows[0]["pm2_5"] == 24.0 and rows[0]["voc_index"] == 102.0 and rows[0]["_range"]["voc_index"] == (100.0, 104.0)   # the five samples' mean and band
    assert len(await air.store.load_minutes(t0, t0 + 360)) == 6
    assert not [c for c in fake.calls if c.endswith("/current")] or air.requests == 1   # the cloud was asked for the name at most
    await air.close()


def test_the_live_reading_is_none_once_home_assistant_has_heard_nothing_of_the_monitor_lately_and_a_steady_state_stays():
    now = 1_793_000_100.0
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
    ids = {PREFIX + "voc_index": "voc_index", PREFIX + "nox_index": "nox_index", PREFIX + "pm2_5": "pm2_5"}
    # NOx steady for hours: /api/states serves a last_reported from about when it changed (HA caches a state's JSON), not its last report
    states = [{**state(PREFIX + "voc_index", 72), "last_updated": iso(now - 60), "last_reported": iso(now - 30)},
              {**state(PREFIX + "nox_index", 1), "last_updated": iso(now - 3 * 3600), "last_reported": iso(now - 3 * 3600)},
              state(PREFIX + "pm2_5", "unavailable")]
    row = live(states, ids, now)
    assert set(row) - {"timestamp"} == {STORED["voc_index"][0][0], STORED["nox_index"][0][0]}   # the steady one too; not the unavailable
    assert row["timestamp"] == datetime.fromtimestamp(now - 30, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stale = [{**s, "last_reported": iso(now - 3 * 3600), "last_updated": iso(now - 3 * 3600)} for s in states[:2]]
    assert live(stale, ids, now) is None                                                      # nothing heard of lately: no reading now
    old_ha = [{**state(PREFIX + "voc_index", 72), "last_updated": iso(now - 7200)}, {**state(PREFIX + "nox_index", 1), "last_updated": iso(now - 60)}]
    assert set(live(old_ha, ids, now)) - {"timestamp"} == {STORED["voc_index"][0][0], STORED["nox_index"][0][0]}   # no last_reported


async def test_a_reading_of_home_assistants_is_recorded_once_at_its_own_time_not_again_while_it_is_stale(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from lib.airgradient import source
    from lib.storage.catalogue import HOME_ASSISTANT
    t0 = 1_793_000_100 // 300 * 300
    clock = NS(t=float(t0))
    monkeypatch.setattr(source, "time", NS(time=lambda: clock.t, monotonic=time.monotonic))
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
    fake = FakeHA()
    reported = NS(t=t0 - 30)
    fake.live = lambda: [{**state(PREFIX + "voc_index", 100), "last_updated": iso(t0 - 3600), "last_reported": iso(reported.t)}]
    air = await air_with(tmp_path, fake)
    for k in range(5):   # the monitor stops reporting after t0 - 30, and Home Assistant shows its last value meanwhile
        clock.t = t0 + 60 * k + 1
        await air.warm()
    assert [m["ts"] for m in await air.store.load_minutes(t0 - 60, t0 + 600)] == [t0 - 60]   # filed once, in the minute it was reported
    reported.t = t0 + 290
    clock.t = t0 + 301
    await air.warm()
    assert [m["ts"] for m in await air.store.load_minutes(t0 - 60, t0 + 600)] == [t0 - 60, t0 + 240]
    rows = await air.store.load(t0 - 600, t0 + 600, srcs=(HOME_ASSISTANT,))
    assert t0 not in {r["ts"] for r in rows}        # (nothing filed in the bucket it was silent in but its own report)
    await air.close()


class OutageHA(FakeHA):
    """Home Assistant whose monitor was unavailable for a while two hours ago, and has been unavailable for the last 20 minutes."""

    def __init__(self, now):
        super().__init__()
        self.gaps = [(now - 7200, now - 3600), (now - 1200, now + 3600)]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        got = super().__call__(request)
        if request.url.path == "/api/states":
            return got
        out = [[{**r, "state": "unavailable"} if any(a <= datetime.fromisoformat(r["last_changed"]).timestamp() < b for a, b in self.gaps) else r
                for r in rows] for rows in got.json()]
        return httpx.Response(200, json=out)


def outside(ts, gaps, slack=0):
    return not any(a + slack <= ts < b - slack for a, b in gaps)


async def test_an_outage_in_home_assistants_history_is_imported_as_no_readings_not_the_last_value_held(tmp_path):
    from lib.storage.catalogue import HOME_ASSISTANT
    now = time.time()
    fake = OutageHA(now)
    air = await air_with(tmp_path, fake)
    await air.import_history()
    minutes = [m for m in await air.store.load_minutes(int(now - 4 * 3600) // 60 * 60, int(now)) if "voc_index" in m]
    assert len(minutes) > 60 and all(outside(m["ts"], fake.gaps, 60) for m in minutes)          # no minute of the outages
    assert any(m["ts"] < now - 7200 for m in minutes) and any(now - 3600 < m["ts"] < now - 1200 for m in minutes)
    rows = await air.store.load(int(now - 4 * 3600), int(now), srcs=(HOME_ASSISTANT,))
    assert rows and all(outside(r["ts"], fake.gaps, 300) for r in rows if "voc_index" in r)       # nor five minutes
    await air.close()


async def test_a_value_that_stopped_reporting_without_going_unavailable_is_not_held_to_now(tmp_path):
    now = time.time()
    fake = FakeHA()
    stop = now - 1800
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
    fake.live = lambda: [{**state(PREFIX + "voc_index", 120), "last_updated": iso(stop), "last_reported": iso(stop)},
                         state(PREFIX + "pm2_5", 24, "µg/m³")]
    plain = fake.__call__

    class Stopped(FakeHA):   # (its history: the minutes up to `stop`, nothing changed since)
        def __call__(self, request):
            got = plain(request)
            if request.url.path == "/api/states":
                return got
            return httpx.Response(200, json=[[r for r in rows if datetime.fromisoformat(r["last_changed"]).timestamp() <= stop]
                                             for rows in got.json()])
    air = await air_with(tmp_path, Stopped.__call__.__get__(fake))
    await air.import_history()
    minutes = [m["ts"] for m in await air.store.load_minutes(int(now - 3 * 3600) // 60 * 60, int(now)) if "voc_index" in m]
    assert minutes and max(minutes) < stop + REPORT_SECONDS + 60                                     # held a report or two past its last change
    await air.close()


def test_a_state_whose_time_cannot_be_read_keeps_its_value_as_one_with_no_time_does():
    """An unreadable time is an unknown one (device.heard skips it), as a missing time always was: the value is still the monitor's."""
    now = 1_800_000_000
    states = [{"entity_id": "sensor.a_pm2_5", "state": "5", "last_reported": "garbage"},
              {"entity_id": "sensor.a_carbon_dioxide", "state": "400", "last_reported": datetime.fromtimestamp(now - 60, timezone.utc).isoformat()}]
    got = live(states, {"sensor.a_pm2_5": "pm2_5", "sensor.a_carbon_dioxide": "co2"}, now)
    assert got[STORED["pm2_5"][0][0]] == 5.0 and got[STORED["co2"][0][0]] == 400.0 and got["timestamp"] == "2027-01-15T07:59:00Z"


class SilentHA(FakeHA):
    """Home Assistant whose monitor stopped reporting for an hour, two hours ago, without being marked unavailable: nothing recorded in it.
    Its NOx index is 1 throughout, so Home Assistant has only the one state of it (none as the monitor came back)."""

    def __init__(self, now):
        super().__init__()
        self.silence = (now - 3 * 3600 - 37, now - 2 * 3600 + 11)
        live = self.live
        self.live = lambda: [*live(), state(PREFIX + "nox_index", 1)]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        got = super().__call__(request)
        if request.url.path == "/api/states":
            return got
        a, b = self.silence
        out = []
        for rows in got.json():
            if rows[0]["entity_id"].endswith("nox_index"):
                out.append([{**rows[0], "state": "1"}])
                continue
            if kept := [r for r in rows if not a <= datetime.fromisoformat(r["last_changed"]).timestamp() < b]:
                out.append([{**kept[0], "entity_id": rows[0]["entity_id"]}, *kept[1:]])
        return httpx.Response(200, json=out)


async def test_a_monitor_silent_mid_history_is_imported_as_no_readings_and_a_steady_one_is_back_after_it(tmp_path):
    from lib.storage.catalogue import HOME_ASSISTANT
    now = time.time()
    fake = SilentHA(now)
    air = await air_with(tmp_path, fake)
    await air.import_history()
    a, b = fake.silence
    held_to = a + REPORT_SECONDS                                # (its last report is held a report or two)
    minutes = await air.store.load_minutes(int(now - 5 * 3600) // 60 * 60, int(now))
    for name in ("voc_index", "nox_index"):
        stamps = [m["ts"] for m in minutes if name in m]
        assert not [t for t in stamps if held_to + 60 <= t < b - 60], name                    # no minute of the silence
        assert any(t < a for t in stamps) and len([t for t in stamps if b + 60 <= t < now - 600]) > 60, name   # either side: back after it
    rows = await air.store.load(int(now - 5 * 3600), int(now), srcs=(HOME_ASSISTANT,))
    for name in ("voc_index", "nox_index"):
        stamps = [r["ts"] for r in rows if name in r]
        assert stamps and not [t for t in stamps if held_to + 300 <= t and t + 300 <= b], name   # nor five minutes
        assert [t for t in stamps if t >= b + 300], name
    await air.close()


async def test_an_air_sensor_that_fails_to_be_made_leaves_the_files_hold_where_it_was(tmp_path, monkeypatch):
    from lib.airgradient import source
    from lib.storage import Storage
    from tests.fakes import TZ
    storage = Storage(tmp_path / "ecobot.sqlite", TZ)
    before = storage._holders

    def broken(*args, **kwargs):
        raise RuntimeError("the warmer couldn't be made")
    monkeypatch.setattr(source, "Warmer", broken)
    transport, _ = air_transport()
    with pytest.raises(RuntimeError):
        AirGradient(config(tmp_path), transport=transport, storage=storage)
    assert storage._holders == before                                                          # its hold let go of as it failed
    monkeypatch.undo()
    air = AirGradient(config(tmp_path), transport=transport, storage=storage)
    assert storage._holders == before + 1
    await air.close()
    assert storage._holders == before                                                          # ... and a made one's at its close
    storage.close()


async def test_an_air_sensor_that_fails_to_be_made_closes_the_clients_it_had_made(tmp_path, monkeypatch):
    import asyncio
    from lib.airgradient import source
    made = []

    class Kept(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

    def broken(*args, **kwargs):
        raise RuntimeError("the warmer couldn't be made")
    monkeypatch.setattr(source.httpx, "AsyncClient", Kept)   # (the sensor's own and its LocalSensor's)
    monkeypatch.setattr(source, "Warmer", broken)
    transport, _ = air_transport()
    with pytest.raises(RuntimeError):
        AirGradient(config(tmp_path, airgradient_local_url="http://monitor.local"), transport=transport)
    await asyncio.sleep(0.05)                                                                 # (closed in the background)
    assert len(made) == 2 and all(c.is_closed for c in made)


async def test_a_weather_station_that_fails_to_be_made_lets_go_of_the_file_and_home_assistant_and_closes_its_cloud_client(tmp_path, monkeypatch):
    import asyncio
    from lib.ecowitt import source
    from lib.storage import Storage
    from tests.fakes import TZ, ecowitt_transport, home_assistant_transport
    storage = Storage(tmp_path / "ecobot.sqlite", TZ)
    ha_t, _ = home_assistant_transport()
    ha = HomeAssistant("http://ha", "tok", ha_t)
    eco_t, _ = ecowitt_transport()
    clouds = []
    plain = source.EcowittAPI

    def kept(*args, **kwargs):
        clouds.append(plain(*args, **kwargs))
        return clouds[-1]

    def broken(*args, **kwargs):
        raise RuntimeError("the warmer couldn't be made")
    monkeypatch.setattr(source, "EcowittAPI", kept)
    monkeypatch.setattr(source, "Warmer", broken)
    with pytest.raises(RuntimeError):
        source.Ecowitt(config(tmp_path, homeassistant_url="http://ha", homeassistant_token="tok"), eco_t, storage=storage, ha=ha)
    await asyncio.sleep(0.05)
    assert storage._holders == 1 and ha._holders == 1                                          # only their makers' holds left
    assert clouds and clouds[0].client.is_closed and not ha.client.is_closed
    with pytest.raises(RuntimeError):                                                          # its own client of Home Assistant: closed
        source.Ecowitt(config(tmp_path, homeassistant_url="http://ha", homeassistant_token="tok"), eco_t, ha_t, storage=storage)
    await asyncio.sleep(0.05)
    assert storage._holders == 1
    await ha.close()
    storage.close()
    assert ha.client.is_closed


async def test_a_source_lets_go_of_its_file_even_when_its_clients_close_fails(tmp_path):
    from lib.storage import Storage
    from tests.fakes import TZ
    storage = Storage(tmp_path / "ecobot.sqlite", TZ)
    transport, _ = air_transport()
    air = AirGradient(config(tmp_path), transport=transport, storage=storage)

    async def broken():
        raise RuntimeError("the client couldn't be closed")
    air.client.aclose = broken
    with pytest.raises(RuntimeError):
        await air.close()
    assert storage._holders == 1
    storage.close()


async def test_a_start_cancelled_as_a_source_starts_closes_it_and_the_file(tmp_path, monkeypatch):
    import asyncio
    from ecobot_mcp import core
    opened = []
    plain = core.Storage

    def kept(*args, **kwargs):
        opened.append(plain(*args, **kwargs))
        return opened[-1]

    async def cancelled(self, wait=True):
        raise asyncio.CancelledError()
    air_t, _ = air_transport()
    air_init = AirGradient.__init__
    monkeypatch.setattr(core, "Storage", kept)
    monkeypatch.setattr(core.AirGradient, "__init__", lambda self, c, **kw: air_init(self, c, transport=air_t, **kw))
    monkeypatch.setattr(core.AirGradient, "start", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await core.start_sources(config(tmp_path, ecowitt_api_key="", ecowitt_app_key=""))
    assert opened and opened[0]._holders == 0                                                  # the sensor's hold and the opener's let go of
