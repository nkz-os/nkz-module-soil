"""Readers for NGSI-LD values as the context broker returns them."""
from __future__ import annotations

from typing import Any


def as_list(value: Any) -> list:
    """A list value as a list: the broker answers a one-element array as the bare element."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def horizons_of(entity: dict) -> list[dict]:
    """The `horizons` list of an entity, normalized or keyValues.

    Orion-LD returns a one-element array unwrapped (the object itself), so a sampling
    point with a single horizon comes back as a dict, not a list.
    """
    from nkz_soil.models.agri_soil_sample import is_agri_soil_sample, to_horizon
    if is_agri_soil_sample(entity):
        # One sampled depth per entity, stored in SDM units: read it in API units.
        return [to_horizon(entity)]
    raw = entity.get("horizons")
    # The attribute itself (normalized form); a horizon never has a `value` key.
    if isinstance(raw, dict) and "value" in raw and raw.get("type", "Property") == "Property":
        raw = raw["value"]
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [h for h in raw if isinstance(h, dict)]
