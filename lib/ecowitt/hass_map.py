"""Home Assistant's Ecowitt entities as ecobot-mcp's series, and Home Assistant's numbers in ecobot-mcp's units.

The Ecowitt integration names its sensors sensor.<station>_<what>: sensor.ws2900_outdoor_temperature, sensor.ws2900_relative_pressure ...
Each is one of ecobot-mcp's series ("group.field", as Ecowitt's cloud names them), written in the unit the cloud writes it, so everything
downstream (the cache, the charts, the report) sees the same thing whichever one the readings came from. Home Assistant shows a sensor in
the unit its owner chose (°F, mph, inHg ...); `convert` (lib/homeassistant/units.py) brings that to ecobot-mcp's (°C, km/h, hPa, mm), as
each entity's `kind` and `scale` say.
"""

from dataclasses import dataclass

from ..homeassistant import device
from ..homeassistant.units import convert


@dataclass(frozen=True)
class Entity:
    series: str            # "group.field"
    suffix: str            # the entity's name after sensor.<station>_
    unit: str              # the unit as the cloud writes it
    mode: str              # how a stretch of readings is told as one: "mean" (over time), "max" (gusts), "last" (a counter, a compass point)
    kind: str = ""         # what it measures, when Home Assistant's own unit may need converting: temperature, pressure, speed, length, rate
    scale: float = 1.0     # then multiplied by this (the vapour pressure deficit is kPa here and hPa in Home Assistant)
    decimals: int = 1      # how many a reading is written with

    @property
    def group(self) -> str:
        return self.series.split(".", 1)[0]

    @property
    def field(self) -> str:
        return self.series.split(".", 1)[1]


def _entities(*rows) -> dict[str, Entity]:
    return {e.series: e for e in (Entity(*row) for row in rows)}


# series, suffix, unit, mode, kind, scale[, decimals]
ENTITIES = _entities(
    ("outdoor.temperature", "outdoor_temperature", "℃", "mean", "temperature", 1.0),
    ("outdoor.humidity", "humidity", "%", "mean", "", 1.0, 0),
    ("outdoor.dew_point", "dewpoint", "℃", "mean", "temperature", 1.0),
    ("outdoor.feels_like", "feels_like_temperature", "℃", "mean", "temperature", 1.0),
    ("outdoor.vpd", "vapour_pressure_deficit", "kPa", "mean", "pressure", 0.1, 3),
    ("indoor.temperature", "indoor_temperature", "℃", "mean", "temperature", 1.0),
    ("indoor.humidity", "indoor_humidity", "%", "mean", "", 1.0, 0),
    ("indoor.dew_point", "indoor_dewpoint", "℃", "mean", "temperature", 1.0),
    ("pressure.relative", "relative_pressure", "hPa", "mean", "pressure", 1.0),
    ("pressure.absolute", "absolute_pressure", "hPa", "mean", "pressure", 1.0),
    ("wind.wind_speed", "wind_speed", "km/h", "mean", "speed", 1.0),
    ("wind.wind_gust", "wind_gust", "km/h", "max", "speed", 1.0),
    ("wind.wind_direction", "wind_direction", "º", "last", "", 1.0, 0),
    ("rainfall.rain_rate", "rain_rate", "mm/hr", "mean", "rate", 1.0),
    ("rainfall.daily", "daily_rain", "mm", "last", "length", 1.0),
    ("rainfall.event", "event_rain", "mm", "last", "length", 1.0),
    ("rainfall.1_hour", "hourly_rain", "mm", "last", "length", 1.0),
    ("rainfall.weekly", "weekly_rain", "mm", "last", "length", 1.0),
    ("rainfall.monthly", "monthly_rain", "mm", "last", "length", 1.0),
    ("rainfall.yearly", "yearly_rain", "mm", "last", "length", 1.0),
    ("solar_and_uvi.solar", "solar_radiation", "W/m²", "mean", "", 1.0),
    ("solar_and_uvi.uvi", "uv_index", "", "mean", "", 1.0),
)
ANCHOR = ENTITIES["outdoor.temperature"].suffix   # the entity the station's name is read from
NO_RANGE = ("wind.wind_direction",)               # a compass point has no lowest or highest
# The station's entities read with any of its history (lib/homeassistant/client.py HomeAssistant.history's `device`): one or another of them changes
# every few minutes while the gateway reports, so a stop is told from a steady reading (rain rate 0, solar 0 at night) asked for alone
HEARTBEAT = ("outdoor.temperature", "outdoor.humidity", "indoor.temperature", "indoor.humidity", "pressure.relative", "pressure.absolute")


def written(value: float, decimals: int) -> str:
    """A reading as the cloud writes one ("12.3", "94"): a zero is never written with a minus."""
    text = f"{value:.{decimals}f}"
    return text.lstrip("-") if float(text) == 0 else text


def entity_ids(prefix: str, series: list[str] | None = None) -> dict[str, Entity]:
    """{entity id: Entity} for these series (all of them when None) under the station's name `prefix` ("sensor.ws2900_")."""
    return {i: ENTITIES[s] for i, s in device.entity_ids(prefix, {s: e.suffix for s, e in ENTITIES.items() if series is None or s in series}).items()}


__all__ = ["ANCHOR", "ENTITIES", "HEARTBEAT", "NO_RANGE", "Entity", "convert", "entity_ids", "written"]
