"""Optional lat/lon helpers for Gen-2 / week dispatch geography (knob 30).

Cluster-only tasks ignore this module. Authors opt in with
`dispatch_geo: true` (fixture top-level or `_hidden.dispatch_geo`) plus
optional `lat` / `lon` on `sites[]` and `techs[]`.
"""

from __future__ import annotations

import math
from typing import Any

EARTH_RADIUS_MI = 3958.8
DEFAULT_SPEED_MPH = 45.0


def dispatch_geo_enabled(fixture: dict | None = None,
                         hidden: dict | None = None) -> bool:
    """True when the episode opted into coordinate dispatch."""
    fixture = fixture or {}
    hidden = hidden or {}
    return bool(fixture.get("dispatch_geo") or hidden.get("dispatch_geo"))


def coords_of(obj: dict | None) -> tuple[float, float] | None:
    """Return (lat, lon) if both are present and numeric; else None."""
    if not obj:
        return None
    if "lat" not in obj or "lon" not in obj:
        return None
    try:
        return float(obj["lat"]), float(obj["lon"])
    except (TypeError, ValueError):
        return None


def haversine_mi(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in statute miles."""
    rlat1, rlon1, rlat2, rlon2 = map(math.radians, (lat1, lon1, lat2, lon2))
    dlat = rlat2 - rlat1
    dlon = rlon2 - rlon1
    a = (math.sin(dlat / 2) ** 2
         + math.cos(rlat1) * math.cos(rlat2) * math.sin(dlon / 2) ** 2)
    return 2 * EARTH_RADIUS_MI * math.asin(min(1.0, math.sqrt(a)))


def eta_minutes_from_distance(distance_mi: float,
                              speed_mph: float = DEFAULT_SPEED_MPH) -> int:
    """Travel minutes from distance; ceil to at least 1 when distance > 0."""
    if speed_mph <= 0:
        speed_mph = DEFAULT_SPEED_MPH
    if distance_mi <= 0:
        return 0
    return max(1, int(math.ceil(distance_mi / speed_mph * 60.0)))


def eta_minutes_between(a: dict | None, b: dict | None,
                        speed_mph: float = DEFAULT_SPEED_MPH) -> int | None:
    """Haversine ETA in minutes, or None if either side lacks coords."""
    ca, cb = coords_of(a), coords_of(b)
    if ca is None or cb is None:
        return None
    return eta_minutes_from_distance(
        haversine_mi(ca[0], ca[1], cb[0], cb[1]), speed_mph)


def distance_mi_between(a: dict | None, b: dict | None) -> float | None:
    ca, cb = coords_of(a), coords_of(b)
    if ca is None or cb is None:
        return None
    return haversine_mi(ca[0], ca[1], cb[0], cb[1])


def nearest_tech(site: dict, techs: list[dict],
                 *, among_ids: list[str] | None = None,
                 clock_min: int | None = None) -> dict | None:
    """Return the closest tech by haversine among those with coords.

    Skips techs still unavailable when `clock_min` is set and the tech has
    `available_from_min`. Optional `among_ids` filters the roster.
    """
    site_c = coords_of(site)
    if site_c is None:
        return None
    best: dict | None = None
    best_mi: float | None = None
    allow = None
    if among_ids:
        allow = {str(x).casefold() for x in among_ids}
    for tech in techs:
        tid = str(tech.get("id", ""))
        if allow is not None and tid.casefold() not in allow:
            continue
        if clock_min is not None and tech.get("available_from_min") is not None:
            if clock_min < int(tech["available_from_min"]):
                continue
        tc = coords_of(tech)
        if tc is None:
            continue
        d = haversine_mi(site_c[0], site_c[1], tc[0], tc[1])
        if best_mi is None or d < best_mi:
            best_mi = d
            best = tech
    return best


def geo_eta_for_dispatch(tech: dict, site: dict,
                         fixture: dict | None = None,
                         hidden: dict | None = None) -> int | None:
    """ETA minutes from haversine when dispatch_geo is on; else None.

    Authors may set `speed_mph` on the tech, or
    `fixture.geo_speed_mph` / `_hidden.geo_speed_mph` (default 45).
    """
    if not dispatch_geo_enabled(fixture, hidden):
        return None
    fixture = fixture or {}
    hidden = hidden or {}
    speed = float(
        tech.get("speed_mph")
        or fixture.get("geo_speed_mph")
        or hidden.get("geo_speed_mph")
        or DEFAULT_SPEED_MPH)
    return eta_minutes_between(tech, site, speed)


def annotate_coords(out: dict, src: dict) -> dict:
    """Copy optional lat/lon onto a tool payload when present."""
    c = coords_of(src)
    if c is not None:
        out["lat"] = c[0]
        out["lon"] = c[1]
    return out
