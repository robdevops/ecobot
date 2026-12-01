"""Home Assistant, as both devices read it (the weather station through its Ecowitt integration, the air monitor through its
AirGradient one): client (the REST API, one per process), history (its recorded states as ecobot-mcp's buckets and 5-minute ranges),
device (a device's entities found by name, and whether its states are of now), units (its numbers in ecobot-mcp's units). What is a
device's own (its entities, their kinds, the checks of its readings) is in lib/ecowitt/hass_*.py and lib/airgradient/homeassistant.py."""

from .client import HOLD_SECONDS, REPORT_SECONDS, TOGETHER_SECONDS, HomeAssistant, Trouble, cut, parse_time, states_of
from .device import STALE_SECONDS, entity_ids, find_prefix, fresh, heard
from .history import ranges_of, rollup
from .units import convert, converted

__all__ = ["HOLD_SECONDS", "REPORT_SECONDS", "STALE_SECONDS", "TOGETHER_SECONDS", "HomeAssistant", "Trouble", "convert", "converted", "cut", "entity_ids", "find_prefix",
           "fresh", "heard", "parse_time", "ranges_of", "rollup", "states_of"]
