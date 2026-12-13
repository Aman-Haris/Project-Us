"""Free drive-time lookups via the public OSRM demo server (OpenStreetMap data, no API key).

The demo server is for light use, which suits a personal wishlist; results are cached for a
week. If it's unreachable, callers fall back to a straight-line estimate."""
import requests
import streamlit as st

from sheets_data import haversine_km

OSRM_TABLE_URL = "https://router.project-osrm.org/table/v1/driving/"
WEEK = 7 * 24 * 3600
BLOCK = 50
ROAD_FACTOR = 1.4     # straight-line -> typical road distance
AVG_KMH = 40.0        # rough average speed for the fallback estimate


class RoutingError(Exception):
    pass


def _near_pairs(points, max_km):
    return {
        (i, j) for i in range(len(points)) for j in range(i + 1, len(points))
        if haversine_km(points[i][1], points[i][2], points[j][1], points[j][2]) <= max_km
    }


def estimate_matrix(points, max_km=50.0):
    """Straight-line fallback: minutes = km * ROAD_FACTOR / AVG_KMH."""
    return {
        (points[i][0], points[j][0]): round(
            haversine_km(points[i][1], points[i][2], points[j][1], points[j][2]) * ROAD_FACTOR / AVG_KMH * 60)
        for i, j in _near_pairs(points, max_km)
    }


@st.cache_data(ttl=WEEK, show_spinner=False)
def drive_time_matrix(points, max_km=50.0):
    """points: tuple of (id, lat, lng). Returns {(id_a, id_b): minutes} by road for pairs within
    max_km straight-line. Raises RoutingError on failure (so failures are never cached)."""
    near = _near_pairs(points, max_km)
    result = {}
    for o_start in range(0, len(points), BLOCK):
        for d_start in range(0, len(points), BLOCK):
            o_idx = list(range(o_start, min(o_start + BLOCK, len(points))))
            d_idx = list(range(d_start, min(d_start + BLOCK, len(points))))
            if not any((min(i, j), max(i, j)) in near for i in o_idx for j in d_idx if i != j):
                continue
            coords = ";".join(f"{points[k][2]},{points[k][1]}" for k in o_idx + d_idx)  # lng,lat
            try:
                resp = requests.get(
                    OSRM_TABLE_URL + coords, timeout=30,
                    params={"annotations": "duration",
                            "sources": ";".join(str(n) for n in range(len(o_idx))),
                            "destinations": ";".join(str(len(o_idx) + n) for n in range(len(d_idx)))},
                    headers={"User-Agent": "TravelPlannerApp/1.0"},
                )
                data = resp.json()
            except (requests.RequestException, ValueError) as e:
                raise RoutingError(f"Routing service unreachable: {e}") from e
            if resp.status_code >= 400 or data.get("code") != "Ok":
                raise RoutingError(data.get("message") or data.get("code") or f"HTTP {resp.status_code}")
            for a, row in enumerate(data["durations"]):
                for b, secs in enumerate(row):
                    i, j = o_idx[a], d_idx[b]
                    pair = (min(i, j), max(i, j))
                    if i == j or secs is None or pair not in near:
                        continue
                    result.setdefault((points[pair[0]][0], points[pair[1]][0]), round(secs / 60))
    return result
