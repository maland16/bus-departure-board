"""Where buses are: lat/lon fixes from GP Metro's VehiclePosition feed.

The server logs the fixes of buses near the boards' stops every poll (30 s) into busboard.db
`vehicle_positions`, so the boards' WiFi sightings can be compared with when a bus really got to the stop.
The archived feeds (every log_interval_s) carry the same fields, for data from before that log existed.

Each vehicle reports about every 10 s; the feed holds only its latest report, so polling every 30 s gives
one fix in three. Speed is integer m/s. current_status STOPPED_AT is a zone around the stop (seen at
11-16 m/s), so distance and speed say more about arriving than the status does.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from google.transit import gtfs_realtime_pb2 as rt

EARTH_RADIUS_M = 6_371_000


@dataclass(frozen=True)
class Fix:
    vehicle_id: str
    ts: int  # when the vehicle reported this position
    trip_id: str | None
    lat: float
    lon: float
    speed: float | None  # m/s
    bearing: float | None
    stop_id: str | None
    status: int | None  # 0 INCOMING_AT, 1 STOPPED_AT, 2 IN_TRANSIT_TO


def parse_fixes(data: bytes | None) -> list[Fix]:
    """Every vehicle with a position, including ones not on a trip (unlike realtime.parse_vehicle_positions)."""
    if not data:
        return []
    msg = rt.FeedMessage()
    msg.ParseFromString(data)
    out = []
    for e in msg.entity:
        if not e.HasField("vehicle") or not e.vehicle.HasField("position"):
            continue
        v, p = e.vehicle, e.vehicle.position
        if not (p.latitude or p.longitude):
            continue
        out.append(Fix(
            vehicle_id=v.vehicle.id or e.id,
            ts=v.timestamp or msg.header.timestamp,
            trip_id=v.trip.trip_id or None,
            lat=p.latitude,
            lon=p.longitude,
            speed=p.speed if p.HasField("speed") else None,
            bearing=p.bearing if p.HasField("bearing") else None,
            stop_id=v.stop_id or None,
            status=v.current_status if v.HasField("current_status") else None,
        ))
    return out


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def near(fixes: list[Fix], centers: list[tuple[float, float]], radius_m: float) -> list[Fix]:
    """The fixes within radius_m of any of the centers ((lat, lon))."""
    return [f for f in fixes if any(haversine_m(f.lat, f.lon, la, lo) <= radius_m for la, lo in centers)]
