"""Home Assistant's numbers in ecobot-mcp's units. Home Assistant shows a sensor in the unit its owner chose (°F, mph, inHg ...); `convert`
brings that to ecobot-mcp's (°C, km/h, hPa, mm) for the kind of reading it is. Which kind each entity is, and any further scale, is its
device's (lib/ecowitt/hass_map.py, lib/airgradient/homeassistant.py)."""

# Home Assistant's units -> ecobot-mcp's, per kind: a factor, or for the temperature a pair of (offset, factor): (value + offset) * factor
FACTORS = {
    "pressure": {"hPa": 1.0, "mbar": 1.0, "mb": 1.0, "kPa": 10.0, "Pa": 0.01, "inHg": 33.8639, "mmHg": 1.33322, "psi": 68.9476},
    "speed": {"km/h": 1.0, "mph": 1.609344, "m/s": 3.6, "kn": 1.852, "ft/s": 1.09728},
    "length": {"mm": 1.0, "cm": 10.0, "in": 25.4},
    "rate": {"mm/h": 1.0, "mm/hr": 1.0, "in/h": 25.4, "in/hr": 25.4},
}
TEMPERATURE = {"°C": (0.0, 1.0), "℃": (0.0, 1.0), "°F": (-32.0, 5 / 9), "K": (-273.15, 1.0)}


def convert(value: float, kind: str, unit: str | None, scale: float = 1.0) -> float:
    """`value` in Home Assistant's `unit` as ecobot-mcp's unit for this kind of reading (then times `scale`). A unit it does not know, or
    a reading with no kind, is taken to be ecobot-mcp's already."""
    if kind == "temperature" and unit in TEMPERATURE:
        offset, factor = TEMPERATURE[unit]
        value = (value + offset) * factor
    elif kind in FACTORS and unit in FACTORS[kind]:
        value *= FACTORS[kind][unit]
    return value * scale


def converted(states: list[tuple[float, float | None]], kind: str, unit: str | None, scale: float = 1.0) -> list[tuple[float, float | None]]:
    """An entity's states ([(when, value)]) in ecobot-mcp's units (a None stays None)."""
    return [(t, None if v is None else convert(v, kind, unit, scale)) for t, v in states]


__all__ = ["FACTORS", "TEMPERATURE", "convert", "converted"]
