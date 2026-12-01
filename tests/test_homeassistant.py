from datetime import datetime, UTC

import httpx
import pytest

from lib.ecowitt import Ecowitt
from lib.ecowitt.live import BUCKET
from lib.ecowitt.hass_api import Station
from lib.homeassistant import HOLD_SECONDS, REPORT_SECONDS, TOGETHER_SECONDS, HomeAssistant, cut, ranges_of, states_of
from tests.fakes import archived_station, bands_of, config

M = 1_800_000_000 // BUCKET * BUCKET


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat()


def test_unavailable_ends_a_value_and_another_state_that_is_not_a_number_is_left_out_of_an_entitys_history():
    rows = [{"entity_id": "sensor.a", "state": "12.5", "last_changed": iso(M)}, {"state": "unavailable", "last_changed": iso(M + 60)},
            {"state": "13.0", "last_changed": iso(M + 120)}, {"state": "oops"}, {"state": "9", "last_updated": iso(M + 30)},
            {"state": "nan", "last_changed": iso(M + 180)}, {"state": "inf", "last_changed": iso(M + 240)},   # numbers to float, not readings
            {"state": "unknown", "last_changed": iso(M + 300)}]
    assert states_of(rows) == [(M, 12.5), (M + 30, 9.0), (M + 60, None), (M + 120, 13.0), (M + 300, None)]


def test_a_sensor_unavailable_in_five_minutes_has_no_range_for_them_and_its_value_isnt_held_through_them():
    states = [(M - 3000, 20.0), (M - 200, None), (M + 400, 25.0)]
    found = ranges_of(states, M - 1000, M + 1000, BUCKET)
    assert found[M - 300][1:] == (20.0, 20.0)       # until it went (M - 200)
    assert M not in found                            # unavailable all through M's five minutes: no range, not 20 held
    assert found[M + 300][1:] == (25.0, 25.0)       # back, at M + 400


def test_a_value_is_ended_a_report_or_two_after_the_device_last_changed_anything_once_it_has_been_silent_hold_seconds():
    states = {"a": [(M, 20.0)]}
    assert cut(states, [M, M + 600], M + 3600) == {"a": [(M, 20.0), (M + 600 + REPORT_SECONDS, None)]}   # the device's last change at M + 600
    assert cut(states, list(range(M, M + 3600, 300)), M + 3600) == states   # its other entities changing all along: held to the end
    assert cut(states, [M], M + HOLD_SECONDS) == states                     # not silent long enough yet to be taken for a stop
    assert REPORT_SECONDS < HOLD_SECONDS <= 600                             # ten reports with nothing changed is a stop
    assert cut({"a": [(M, 20.0), (M + 60, None)]}, [M, M + 60], M + 3600) == {"a": [(M, 20.0), (M + 60, None)]}   # already unavailable


def test_a_silence_in_the_middle_is_cut_and_each_value_comes_back_when_the_device_does_unless_it_has_its_own_state_then():
    back = M + 4000
    states = {"steady": [(M, 1.0)],                                  # NOx 1 before and after: Home Assistant records nothing as it comes back
              "moving": [(M, 20.0), (M + 300, 21.0), (back, 19.0)],  # a state of its own as the device comes back
              "gone": [(M, 5.0), (M + 300, None)]}                    # unavailable before the silence: nothing to end or bring back
    changes = [M, M + 300, back, back + 60]
    assert cut(states, changes, back + 600) == {"steady": [(M, 1.0), (M + 300 + REPORT_SECONDS, None), (back, 1.0)],
                                                 "moving": [(M, 20.0), (M + 300, 21.0), (M + 300 + REPORT_SECONDS, None), (back, 19.0)],
                                                 "gone": [(M, 5.0), (M + 300, None)]}
    tail = cut(states, changes, back + 60 + HOLD_SECONDS + 1)["steady"]   # ... and stopped again since: ended again
    assert tail == [(M, 1.0), (M + 300 + REPORT_SECONDS, None), (back, 1.0), (back + 60 + REPORT_SECONDS, None)]


def test_a_value_from_before_a_silence_is_not_put_back_when_the_entity_has_a_new_one_in_the_same_report_a_moment_later():
    """Home Assistant stamps each entity of a report as it writes it, a little apart: only the first is at the device's first change
    after the silence. The others' new values, a moment later, are theirs; the old one from before the silence is not put back."""
    back = M + 5000.0
    states = {"a": [(M, 10.0), (back + 0.05, 25.0)], "b": [(M, 50.0), (back, 60.0)], "steady": [(M, 1.0)]}
    got = cut(states, [M, back, back + 0.05], back + 300)
    assert got == {"a": [(M, 10.0), (M + REPORT_SECONDS, None), (back + 0.05, 25.0)],
                   "b": [(M, 50.0), (M + REPORT_SECONDS, None), (back, 60.0)],
                   "steady": [(M, 1.0), (M + REPORT_SECONDS, None), (back, 1.0)]}          # (no state of its own then: back)
    assert ranges_of(got["a"], back - 300, back + 300, BUCKET) == {M + 5100: (2, 25.0, 25.0)}   # its band as it came back: 25, not 10 to 25
    later = cut({"a": [(M, 10.0), (back + TOGETHER_SECONDS + 30, 25.0)]}, [M, back, back + TOGETHER_SECONDS + 30], back + 300)
    assert later["a"] == [(M, 10.0), (M + REPORT_SECONDS, None), (back, 10.0), (back + TOGETHER_SECONDS + 30, 25.0)]   # a later report's: back first


def station_history(rows_of):
    """A Home Assistant whose history of each entity asked for is rows_of(entity) (an empty list: none)."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/states":
            return httpx.Response(200, json=[{"entity_id": "sensor.ws2900_outdoor_temperature", "state": "20.0", "last_changed": iso(M - 1000)}])
        return httpx.Response(200, json=[r for e in request.url.params["filter_entity_id"].split(",") if (r := rows_of(e))])
    return Station(HomeAssistant("http://ha.local:8123/", "secret", httpx.MockTransport(handler)))


async def test_a_steady_reading_of_a_station_still_reporting_is_held_and_one_that_stopped_has_no_ranges_after_it_stopped():
    temperature = [{"entity_id": "sensor.ws2900_outdoor_temperature", "state": "20.0", "last_changed": iso(M - 1000)}]   # steady
    pressure = lambda until: [{"entity_id": "sensor.ws2900_absolute_pressure", "state": str(1000 + t // 60 % 3), "last_changed": iso(t)}
                              for t in range(M - 1200, until, 60)]
    rows = lambda until: lambda e: temperature if e.endswith("outdoor_temperature") else pressure(until) if e.endswith("absolute_pressure") else []
    found = (await station_history(rows(M + 3000)).ranges(M - 1200, M + 3000))["outdoor.temperature"]
    assert max(found) == M + 3000 - 300 and all(v[1:] == (20.0, 20.0) for v in found.values())   # the pressure still changing: held
    found = (await station_history(rows(M - 900)).ranges(M - 1200, M + 3000))["outdoor.temperature"]
    assert max(found) == M - 900   # nothing of the station changed after M - 960: held REPORT_SECONDS (to M - 840), then none


def test_a_five_minutes_range_is_the_states_changed_to_in_it_and_the_one_held_as_it_began():
    states = [(M - 3000, 20.0), (M + 10, 22.0), (M + 100, 19.5), (M + 400, 25.0)]
    found = ranges_of(states, M - 1000, M + 1000, BUCKET)
    assert found[M] == (4, 19.5, 22.0) or found[M][1:] == (19.5, 22.0)      # 20 (held as it began), 22 and 19.5 inside
    assert found[M - 300][1:] == (20.0, 20.0) and found[M - 300][0] == 2     # nothing changed: a range of nothing, counted as two readings
    assert found[M + 300][1:] == (19.5, 25.0)                                # 19.5 held at the start, 25.0 arrived
    assert min(found) == M - 900 and max(found) == M + 600                   # (the stretch around M + 900 is not over yet at M + 1000)
    assert ranges_of([], M - 1000, M + 1000, BUCKET) == {} and ranges_of([(M + 5000, 1.0)], M - 1000, M + 1000, BUCKET) == {}   # nothing known before


def station(entities: dict[str, list[dict]], extra_states=()):
    """A Home Assistant that answers /api/states and /api/history/period with these entities' histories."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, dict(request.url.params), request.headers.get("authorization")))
        if request.url.path == "/api/states":
            return httpx.Response(200, json=[{"entity_id": e} for e in [*entities, *extra_states]])
        wanted = request.url.params["filter_entity_id"].split(",")
        return httpx.Response(200, json=[[{"entity_id": e, **rows[0]}, *rows[1:]] for e, rows in entities.items() if e in wanted])
    return httpx.MockTransport(handler), seen


async def test_the_readings_home_assistant_kept_become_ranges_by_series_with_the_stations_names_found():
    temperature = [{"state": "20.0", "last_changed": iso(M - 500)}, {"state": "23.0", "last_changed": iso(M + 20)}]   # (a station
    vpd = [{"state": "8.0", "last_changed": iso(M - 500)}, {"state": "12.0", "last_changed": iso(M + 20)}]               # still reporting)
    transport, seen = station({"sensor.ws2900_outdoor_temperature": temperature, "sensor.ws2900_vapour_pressure_deficit": vpd,
                               "sensor.ws2900_wind_speed": [{"state": "5", "last_changed": iso(M)}]})
    home = Station(HomeAssistant("http://ha.local:8123/", "secret", transport))
    found = await home.ranges(M - 400, M + 700)
    assert set(found) == {"outdoor.temperature", "outdoor.vpd"}                          # the others the station has no history for
    assert found["outdoor.temperature"][M][1:] == (20.0, 23.0)
    assert found["outdoor.vpd"][M][1:] == (0.8, 1.2)                                     # hPa to kPa
    paths = [p for p, _, _ in seen]
    assert paths[0] == "/api/states" and paths[1].startswith("/api/history/period/") and {a for _, _, a in seen} == {"Bearer secret"}
    assert "sensor.ws2900_outdoor_temperature" in seen[1][1]["filter_entity_id"] and "sensor.ws2900_wind_speed" not in seen[1][1]["filter_entity_id"]
    await home.ha.close()


async def test_a_home_assistant_without_the_ecowitt_integration_says_so():
    transport, _ = station({"sensor.other_thing": [{"state": "1", "last_changed": iso(M)}]})
    home = Station(HomeAssistant("http://ha.local", "t", transport))
    with pytest.raises(LookupError, match="outdoor_temperature"):
        await home.ranges(M - 400, M + 700)
    await home.ha.close()


async def test_the_station_folds_home_assistants_readings_into_its_ranges_and_logs_a_failure_once(tmp_path, archived_cache, caplog):
    eco, _ = await archived_station(tmp_path, archived_cache)
    assert eco.ha is None and await eco.import_ranges() is None                         # no Home Assistant set: nothing
    now = datetime.now(UTC).timestamp()
    t0 = now - 7200
    changes = [{"state": str(10 + (i % 4)), "last_changed": iso(t0 + 60 * i)} for i in range(100)]
    transport, _ = station({"sensor.ws2900_outdoor_temperature": changes})
    eco.ha = HomeAssistant("http://ha", "t", transport)
    eco.station = Station(eco.ha)
    caplog.set_level("INFO")
    await eco.import_ranges()
    marks = bands_of(eco.storage, eco.mac, "outdoor.temperature", int(t0), int(now))
    assert len(marks) > 15 and any(lo < hi for lo, hi in marks.values())      # (a stretch where it did not change has no width)
    assert "Backfill HA (Ecowitt): " in caplog.text and " 5-min bands widened across " in caplog.text and eco.ranges_from_ha

    def down(request):
        raise httpx.ConnectError("no route")
    eco.ha.client = httpx.AsyncClient(base_url="http://ha", transport=httpx.MockTransport(down))
    caplog.clear()
    await eco.import_ranges()
    await eco.import_ranges()
    assert caplog.text.count("Home Assistant: the history") == 1                                   # once, not every 15 minutes
    await eco.close()


def test_home_assistant_is_on_only_with_its_address_and_its_token(tmp_path):
    assert not config(tmp_path).homeassistant
    assert not config(tmp_path, homeassistant_url="http://ha").homeassistant
    assert config(tmp_path, homeassistant_url="http://ha", homeassistant_token="t").homeassistant


async def test_with_home_assistant_as_the_stations_source_nothing_is_read_back_for_the_bands(tmp_path):
    from tests.fakes import home_assistant_transport
    transport, home = home_assistant_transport()
    eco = Ecowitt(config(tmp_path, ecowitt_api_key="", ecowitt_app_key="", homeassistant_url="http://ha", homeassistant_token="tok"), None, transport)
    assert eco.ha is not None and not eco.ranges_from_ha                      # its history carries the bands with the readings
    before = len(home.calls) if hasattr(home, "calls") else None
    assert await eco.import_ranges() is None
    assert before is None or len(home.calls) == before                           # (nothing was asked)
    await eco.close()


async def test_a_station_outage_home_assistant_recorded_gives_no_bands_and_no_value_carried_across_it(tmp_path, archived_cache):
    eco, _ = await archived_station(tmp_path, archived_cache)
    now = datetime.now(UTC).timestamp()
    t0 = now - 7200
    out_from, out_until = t0 + 1800, t0 + 3600   # the station off: Home Assistant marks its entities unavailable, then nothing until it is back
    changes = [{"state": "unavailable" if out_from <= t0 + 60 * i < out_until else str(10 + (i % 4)), "last_changed": iso(t0 + 60 * i)}
               for i in range(100) if not (out_from + 60 <= t0 + 60 * i < out_until)]
    transport, _ = station({"sensor.ws2900_outdoor_temperature": changes})
    eco.ha = HomeAssistant("http://ha", "t", transport)
    eco.station = Station(eco.ha)
    await eco.import_ranges()                                                     # (import_ranges -> Station.ranges -> put_ranges)
    marks = bands_of(eco.storage, eco.mac, "outdoor.temperature", int(t0), int(now))
    inside = [m for m in marks if out_from + BUCKET // 2 <= m <= out_until - BUCKET // 2]
    assert not inside                                                             # no band in the outage, not the last value held through it
    assert any(m < out_from for m in marks) and any(m > out_until for m in marks)  # the bands either side are kept
    await eco.close()


async def test_a_station_that_falls_silent_mid_history_gives_no_bands_in_the_silence_and_none_missing_anywhere_else(tmp_path, archived_cache):
    """No "unavailable": Home Assistant just records nothing while the gateway is silent. The values end REPORT_SECONDS after its last report
    and come back with it; over ten days of a working station (its readings change every report, as a real one's do) no stretch is lost."""
    from tests.fakes import home_assistant_transport
    eco, _ = await archived_station(tmp_path, archived_cache)
    now = datetime.now(UTC).timestamp()
    silence = (now - 6 * 3600 - 37, now - 4 * 3600 + 11)
    transport, home = home_assistant_transport(history_days=10, silences=[silence])
    eco.ha = HomeAssistant("http://ha", "tok", transport)
    eco.station = Station(eco.ha)
    await eco.import_ranges()
    held_to = silence[0] + REPORT_SECONDS + BUCKET                   # (the last report before it is held a report or two)
    for series in ("outdoor.temperature", "solar_and_uvi.solar"):   # (the solar: steady, at 0 all night)
        marks = bands_of(eco.storage, eco.mac, series, int(home.begins), int(now))
        assert not [m for m in marks if held_to <= m <= silence[1] - BUCKET // 2], series   # nothing in the silence
        every = range(int(home.begins) // BUCKET * BUCKET + 2 * BUCKET, int(now) - 2 * BUCKET, BUCKET)
        lost = [m for m in every if m not in marks and not silence[0] - BUCKET <= m <= silence[1] + BUCKET]
        assert not lost, (series, lost[:5])                          # ... and a band for every other five minutes of the ten days
    await eco.close()


async def test_a_station_back_from_a_silence_has_each_new_value_at_its_own_time_not_the_old_one_put_back_a_moment_before():
    """Home Assistant stamps each entity of the gateway's report a few ms apart (the fake as well): only the first is at the station's
    first change after the silence, and the others' values from before it are not put back for those few ms (nor into the band)."""
    from tests.fakes import HA_PREFIX, home_assistant_transport
    now = datetime.now(UTC).timestamp()
    silence = (now - 3 * 3600 - 37, now - 2 * 3600 + 11)
    transport, home = home_assistant_transport(history_days=1, silences=[silence])
    ha = HomeAssistant("http://ha", "tok", transport)
    heartbeat = [HA_PREFIX + n for n in ("outdoor_temperature", "humidity", "indoor_temperature", "indoor_humidity", "relative_pressure")]
    found = await ha.history(heartbeat, silence[0] - 600, silence[1] + 600, heartbeat)
    for entity in heartbeat[1:]:   # (the first is the station's first change)
        states = found[entity]
        i = next(k for k, (_, v) in enumerate(states) if v is None)
        assert silence[0] < states[i][0] < silence[0] + REPORT_SECONDS, entity        # held a report or two, then none
        t, v = states[i + 1]
        frozen = states[i - 1][1]
        assert t > silence[1] and (v == home.number(entity.removeprefix(HA_PREFIX), t) or v == frozen), entity   # its own, or unchanged
        assert not (v == frozen and states[i + 2:] and states[i + 2][0] - t <= TOGETHER_SECONDS), entity   # not the old one just before it
    await ha.close()
