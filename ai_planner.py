"""Gemini-powered trip clustering and itineraries.

Your sheet supplies opening hours and ratings, free OSRM routing supplies road drive times, and
Gemini supplies the judgement (which places make a good trip together, and in what order). The key lives in
.streamlit/secrets.toml under [gemini] api_key; without it the feature reports itself
unavailable and the rest of the app is untouched."""
import json
from itertools import permutations

import pandas as pd
import streamlit as st
from pydantic import BaseModel

from routing import RoutingError, drive_time_matrix, estimate_matrix
from sheets_data import get_home_locations
from ui_helpers import _is_food_category as _is_food

GEMINI_MODEL = "gemini-3.5-flash-lite"  # single place to change the model
MAX_PAIR_MINUTES = 60              # only drive times at or under this reach the prompt
MAX_CLUSTER_SPAN = 40              # every pair inside one cluster must be within this many minutes
MAX_VISITED_PER_CLUSTER = 1        # revisit places per cluster
MAX_REVISIT_MINUTES = 20           # a revisit place must be this close to a To Visit member
MAX_FOOD_MIXED = 3                # cafes/restaurants allowed alongside activity/city places
MAX_FOOD_ONLY = 2                  # cafes/restaurants allowed in a food-only cluster
ROUTE_MIN_MINUTES = 75             # a "route" trip's farthest place is at least this far from Aman's home
MAX_ROUTE_DETOUR = 25              # extra minutes (vs. riding straight to the farthest place) the stops may add
ROUTE_MIN_STOP_MINUTES = 40        # every place in a route trip is at least this far from home
MAX_ROUTE_PLACES = 5              # places in one route trip
LONG_RANGE_KM = 800.0              # straight-line radius for which drive times are fetched
HOME_NAMES = {"HA": "Aman's home", "HS": "Sandra's home"}
REVISIT_VALUES = {"yes", "maybe"}


# ── Schemas ──────────────────────────────────────────────────────────────────
class Cluster(BaseModel):
    name: str
    reason: str
    duration: str          # e.g. "Half day", "Full day", "Weekend"
    member_ids: list[str]
    kind: str = "local"    # "local" (places close to each other) or "route" (places along one long ride)


class ClusterResult(BaseModel):
    clusters: list[Cluster]


class Stop(BaseModel):
    id: str
    arrive: str
    depart: str
    note: str


class Itinerary(BaseModel):
    summary: str
    stops: list[Stop]
    tips: list[str]


# ── Gemini client ────────────────────────────────────────────────────────────
def gemini_key():
    return st.secrets.get("gemini", {}).get("api_key")


def ai_available():
    return bool(gemini_key())


@st.cache_resource
def _client():
    from google import genai
    return genai.Client(api_key=gemini_key())


def _generate(prompt, schema):
    from google.genai import types
    resp = _client().models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=schema,
            temperature=0.3,
        ),
    )
    if resp.parsed is None:
        raise RuntimeError("Gemini returned no structured result — try again.")
    return resp.parsed


# ── Payload building (pure, no network) ──────────────────────────────────────
def _hours_is_blank(text):
    return str(text or "").strip().lower() in ("", "anytime")


def collect_places(to_visit_df, visited_df):
    """To Visit places plus revisit-worthy Visited ones, as plain dicts. Only rows with
    resolved coordinates are included; the rest are returned separately as 'unmapped'."""
    places, unmapped = [], []

    def add(df, prefix, visited):
        if df is None or df.empty:
            return
        for n, (_, r) in enumerate(df.iterrows()):
            if visited and str(r.get('Revisit Worthy', '')).strip().lower() not in REVISIT_VALUES:
                continue
            p = {
                "id": f"{prefix}{n}",
                "name": r.get('Place Name', ''),
                "category": r.get('Category', ''),
                "city": r.get('City', ''),
                "area": r.get('Area/Location', ''),                "ideal_for": r.get('Ideal For', ''),
                "cost": float(r.get('Estimated Cost') or 0),
                "rating": float(r.get('Google Rating') or 0),
                "hours": '' if _hours_is_blank(r.get('Best Time to Visit')) else str(r.get('Best Time to Visit')).strip(),
                "maps_link": r.get('Google Maps Link', ''),
                "visited": visited,
                "lat": r.get('Latitude'),
                "lng": r.get('Longitude'),
            }
            if pd.notna(p["lat"]) and pd.notna(p["lng"]):
                p["lat"], p["lng"] = float(p["lat"]), float(p["lng"])
                places.append(p)
            elif not visited:
                unmapped.append(p)

    add(to_visit_df, "T", False)
    add(visited_df, "V", True)
    return places, unmapped


def pair_lines(ids, matrix, max_minutes=MAX_PAIR_MINUTES):
    """Drive times among the given ids, one 'A-B: N min' line per pair, short pairs only."""
    keep = set(ids)
    lines = []
    for (a, b), minutes in sorted(matrix.items()):
        if a in keep and b in keep and minutes <= max_minutes:
            lines.append(f"{a}-{b}: {minutes} min")
    return "\n".join(lines)


def _compact(p):
    keys = ("id", "name", "category", "city", "area", "ideal_for", "cost", "rating", "hours", "visited", "home_min")
    return {k: p[k] for k in keys if p.get(k) not in ("", None)}


def _pair_minutes(matrix, a, b):
    return matrix.get((a, b), matrix.get((b, a)))  # None = unknown / unroutable


def _route_detour(members, places, matrix):
    """Extra minutes, versus riding straight from Aman's home to the farthest member, needed to
    also stop at every other member (best visiting order, one-way). inf if any leg is unknown."""
    anchor = max(members, key=lambda m: places[m].get("home_min") or 0)
    direct = _pair_minutes(matrix, "HA", anchor)
    if direct is None:
        return float("inf")
    best = float("inf")
    for perm in permutations([m for m in members if m != anchor]):
        path = ["HA", *perm, anchor]
        legs = [_pair_minutes(matrix, a, b) for a, b in zip(path, path[1:])]
        if all(x is not None for x in legs):
            best = min(best, sum(legs))
    return best - direct


def route_hints(places, matrix):
    """Lines like 'T7: T3 (+12 min detour)': to-visit places that sit on the way to a far-away
    place (>= ROUTE_MIN_MINUTES from home), so Gemini can propose route trips."""
    far = [p for p in places.values() if not p["visited"] and (p.get("home_min") or 0) >= ROUTE_MIN_MINUTES]
    lines = []
    for f in far:
        hits = []
        for c in places.values():
            if (c["visited"] or c["id"] == f["id"] or not c.get("home_min") or c["home_min"] >= f["home_min"]
                    or c["home_min"] < ROUTE_MIN_STOP_MINUTES):
                continue
            t = _pair_minutes(matrix, c["id"], f["id"])
            if t is not None and c["home_min"] + t - f["home_min"] <= MAX_ROUTE_DETOUR:
                hits.append((c["home_min"] + t - f["home_min"], c["id"]))
        if hits:
            hits.sort()
            lines.append(f"{f['id']}: " + ", ".join(f"{cid} (+{d} min)" for d, cid in hits[:6]))
    return "\n".join(lines)


def _enforce_rules(members, places, matrix, kind="local"):
    """Apply the hard rules to one cluster's member ids (order preserved); returns the kept ids.
    1. Shape. 'local': every pair within MAX_CLUSTER_SPAN minutes; 'route': the farthest place is
       at least ROUTE_MIN_MINUTES from home and the other stops add at most MAX_ROUTE_DETOUR minutes
       to the ride there, with at most MAX_ROUTE_PLACES places. Violating members are dropped
       one at a time (a pair missing from the matrix counts as a violation).
    2. At most MAX_VISITED_PER_CLUSTER revisit places; in local clusters each must be within
       MAX_REVISIT_MINUTES of a To Visit member.
    3. Food cap: a cluster with any non-food place holds at most MAX_FOOD_MIXED food places;
       an all-food cluster holds at most MAX_FOOD_ONLY."""
    members = list(members)
    if kind == "route" and members:
        anchor = max(members, key=lambda m: places[m].get("home_min") or 0)
        if (places[anchor].get("home_min") or 0) < ROUTE_MIN_MINUTES:
            kind = "local"  # not actually a long trip; hold it to the compact rule

    if kind == "route":
        # long-route places only: nothing from around home (e.g. city cafes) tags along
        members = [m for m in members if (places[m].get("home_min") or 0) >= ROUTE_MIN_STOP_MINUTES]
        while len(members) > 1:
            anchor = max(members, key=lambda m: places[m].get("home_min") or 0)
            if len(members) <= MAX_ROUTE_PLACES and _route_detour(members, places, matrix) <= MAX_ROUTE_DETOUR:
                break
            # drop whichever non-anchor member leaves the smallest detour (visited ones first on ties)
            members.remove(min((m for m in members if m != anchor),
                               key=lambda m: (_route_detour([x for x in members if x != m], places, matrix),
                                              not places[m]["visited"])))
    else:
        def too_far(a, b):
            m = _pair_minutes(matrix, a, b)
            return m is None or m > MAX_CLUSTER_SPAN

        while len(members) > 1:
            bad = {m: sum(too_far(m, o) for o in members if o != m) for m in members}
            worst = max(members, key=lambda m: (bad[m], places[m]["visited"]))
            if bad[worst] == 0:
                break
            members.remove(worst)

    tv = [m for m in members if not places[m]["visited"]]
    revisits = []
    for m in members:
        if places[m]["visited"]:
            near = [_pair_minutes(matrix, m, t) for t in tv]
            close_enough = kind == "route" or any(x is not None and x <= MAX_REVISIT_MINUTES for x in near)
            if len(revisits) < MAX_VISITED_PER_CLUSTER and close_enough:
                revisits.append(m)
    members = [m for m in members if not places[m]["visited"] or m in revisits]

    food = [m for m in members if _is_food(places[m]["category"])]
    cap = MAX_FOOD_MIXED if len(food) < len(members) else MAX_FOOD_ONLY
    for m in food[cap:]:
        members.remove(m)
    return members


def validate_clusters(result, places, matrix):
    """Drop invented ids and repeats, enforce the hard rules in _enforce_rules, then drop
    clusters left with under 2 members or no To Visit place."""
    seen, out = set(), []
    for c in result.clusters:
        members = []
        for pid in c.member_ids:
            if pid in places and pid not in seen:
                members.append(pid)
                seen.add(pid)
        members = _enforce_rules(members, places, matrix, c.kind)
        if len(members) >= 2 and any(not places[m]["visited"] for m in members):
            out.append(Cluster(name=c.name, reason=c.reason, duration=c.duration, member_ids=members, kind=c.kind))
    return out


def _is_activity(cat):
    return "activity" in (cat or "").lower()


def add_meal_stops(clusters, places, matrix):
    """A cluster with 2+ activity places and no cafe/restaurant gets the best-fitting unclustered
    To Visit food place, if one satisfies the cluster's shape rules without displacing anyone.
    'Best' = least extra travel (sum of minutes to members for local, extra detour for route)."""
    used = {m for c in clusters for m in c.member_ids}
    pool = [p["id"] for p in places.values() if not p["visited"] and p["id"] not in used and _is_food(p["category"])]
    out = []
    for c in clusters:
        members = c.member_ids
        needs = (sum(_is_activity(places[m]["category"]) for m in members) >= 2
                 and not any(_is_food(places[m]["category"]) for m in members))
        best = None
        for cand in pool if needs else []:
            kept = _enforce_rules(members + [cand], places, matrix, c.kind)
            if cand in kept and len(kept) == len(members) + 1:
                cost = (_route_detour(kept, places, matrix) if c.kind == "route"
                        else sum(_pair_minutes(matrix, cand, m) or 999 for m in members))
                if best is None or cost < best[0]:
                    best = (cost, cand)
        if best:
            pool.remove(best[1])
            c = Cluster(name=c.name, reason=c.reason, duration=c.duration, kind=c.kind,
                        member_ids=members + [best[1]])
        out.append(c)
    return out


# ── Gemini calls (cached on their text inputs) ───────────────────────────────
CLUSTER_PROMPT = """You are helping a couple plan trips in and around India from a wishlist.
Group the places below into trip clusters: sets of places that make a sensible single outing
(a half day, a full day, or a weekend), mainly because they are close in DRIVE TIME.

Rules:
- Use only ids from the list. Each id appears in at most one cluster.
- GOAL: cover as many "visited": false places as reasonably possible, without breaking the
  limits below. A place may be left out only if it has no DRIVE TIMES entry to any other place.
- Each cluster has a kind. They travel by motorbike (Aman rides, Sandra pillion), so long
  rides are tiring: keep them purposeful.
- kind "local" (the default): EVERY pair of places in the cluster must be within {span} minutes
  of each other per DRIVE TIMES (check all pairs, not just neighbours in a chain). A pair
  missing from DRIVE TIMES is too far apart. About 20 minutes suits a half day, up to {span}
  a full day.
- kind "route": for a long ride out from home. Use it only when a far place has a
  "home_min" of {route_min} or more AND other places lie on the way. ROUTE HINTS below lists, per
  far place, the places on its route with the extra minutes each adds as a detour. Build the
  cluster from the far place plus hint places only (every place in it must have a "home_min"
  of at least {route_stop_min}: never add places from around home, such as city cafes, to a
  route trip; at most {route_places} places in total, and
  together their detours must stay within {route_detour} extra minutes). Pairs inside a route
  cluster do not need to be within {span} minutes of each other. Duration is "Full day" or
  "Weekend".
- FOOD LIMIT: places whose category is Cafe or Restaurant count as food. A cluster that has
  at least one non-food place (activity, city spot, drive...) may include at most 3 food
  places. A cluster of only food places may have at most 2 places in total. Nobody eats at
  five cafes in a day, so never stack them.
- MEALS: when a cluster has two or more places with category Activity, include one Cafe or
  Restaurant that fits the cluster's shape rules, if one is available.
- REVISITS: include at most ONE "visited": true place per cluster, and only if it is within
  {revisit} minutes of a "visited": false place in that cluster (route clusters: only if on
  the way). When unsure, leave revisits out.
- Opening hours are only a secondary hint. Blank hours mean "unknown", not "closed": never
  leave a place out or split a cluster because its hours are blank.
- Mood is a tiebreaker, e.g. an activity plus a nearby cafe makes a nice outing.
- Never build a cluster made only of visited places.
- Each cluster needs a short catchy name, a one-sentence reason, and a duration.

PLACES (JSON):
{places}

DRIVE TIMES (minutes, only pairs within {max_min} min):
{pairs}

ROUTE HINTS (far place: places on the way with extra detour minutes; empty = none):
{route_hints}
"""

ITINERARY_PROMPT = """Plan one outing covering exactly the PLACES below, in a sensible order.
Respect each place's opening hours (blank hours = no known constraint), use the drive times
between stops, leave time at each stop, and slot in a meal break where a cafe/restaurant
fits. Return stops using the given ids only, with 24-hour or AM/PM clock times as strings.
Keep notes to one short sentence. Tips: at most 3, practical.

TRAVEL: they ride one motorbike (Aman rides, Sandra pillion); drive times are road estimates.
Plan a short rest stop roughly every 1.5 hours of riding, avoid riding in the dark where
possible (aim to be home by about 8 PM), and if the total riding exceeds about 6 hours, say in
the tips that an early start (or an overnight stay) is wise.
{home_rules}
PLACES (JSON):
{places}

DRIVE TIMES (minutes, all pairs):
{pairs}
"""

HOME_RULES = """
TRIP SHAPE: the trip starts and ends at home. Aman leaves Aman's home (id HA) on the
bike and picks up Sandra at Sandra's home (id HS); together they ride to the first place, visit
all places in the best order, then Aman drops Sandra at HS and returns to HA. So the stops list
must begin with HA (departure) then HS (pickup), end with HS (drop-off) then HA (arrival), and
use the DRIVE TIMES involving HA and HS for those legs. Choose the place order that keeps
the total riding short (for a long outing, visit places in order of distance from home on the
way out, so the return is direct), and say in the summary when they should leave home and get back.
HOMES: {homes}
"""


@st.cache_data(ttl=3600, show_spinner=False)
def suggest_clusters(places_json, pairs_text, route_hints_text=""):
    prompt = CLUSTER_PROMPT.format(places=places_json, pairs=pairs_text or "(none)", max_min=MAX_PAIR_MINUTES,
                                   span=MAX_CLUSTER_SPAN, revisit=MAX_REVISIT_MINUTES,
                                   route_min=ROUTE_MIN_MINUTES, route_places=MAX_ROUTE_PLACES,
                                   route_detour=MAX_ROUTE_DETOUR, route_stop_min=ROUTE_MIN_STOP_MINUTES,
                                   route_hints=route_hints_text or "(none)")
    return _generate(prompt, ClusterResult)


@st.cache_data(ttl=3600, show_spinner=False)
def plan_itinerary(places_json, pairs_text, homes_json=""):
    home_rules = HOME_RULES.format(homes=homes_json) if homes_json else ""
    prompt = ITINERARY_PROMPT.format(places=places_json, pairs=pairs_text or "(none)", home_rules=home_rules)
    return _generate(prompt, Itinerary)


# ── Orchestration used by the view ───────────────────────────────────────────
def build_clusters(to_visit_df, visited_df):
    """Full pipeline: collect -> drive times -> Gemini -> validated clusters.
    Returns {'clusters': [...], 'places': {id: place}, 'matrix': {...}, 'unclustered': [...],
    'unmapped': [...]}."""
    places, unmapped = collect_places(to_visit_df, visited_df)
    if len([p for p in places if not p["visited"]]) < 2:
        return {"clusters": [], "places": {}, "matrix": {}, "unclustered": [], "unmapped": unmapped}
    by_id = {p["id"]: p for p in places}
    points = tuple((p["id"], p["lat"], p["lng"]) for p in places)
    aman = get_home_locations().get("Aman")
    if aman:  # Aman's home joins the matrix so long "route" trips can be recognised
        points = (("HA", *aman),) + points
    try:
        matrix = drive_time_matrix(points, max_km=LONG_RANGE_KM)
    except RoutingError as e:
        matrix = estimate_matrix(points, max_km=LONG_RANGE_KM)
        st.warning(f"Road routing unavailable ({e}); using straight-line estimates for travel times.")
    if aman:  # only minutes reach Gemini, never coordinates
        for p in places:
            p["home_min"] = _pair_minutes(matrix, "HA", p["id"])
    result = suggest_clusters(json.dumps([_compact(p) for p in places], ensure_ascii=False),
                              pair_lines(by_id, matrix), route_hints(by_id, matrix) if aman else "")
    to_visit_ids = {p["id"] for p in places if not p["visited"]}
    clusters = add_meal_stops(validate_clusters(result, by_id, matrix), by_id, matrix)
    used = {m for c in clusters for m in c.member_ids}
    unclustered = [by_id[i] for i in by_id if i in to_visit_ids and i not in used]
    for p in unclustered:  # lets the UI tell "genuinely isolated" apart from "Gemini skipped it"
        near = [(m, by_id[b if a == p["id"] else a]["name"]) for (a, b), m in matrix.items()
                if p["id"] in (a, b) and a in by_id and b in by_id and m <= MAX_PAIR_MINUTES]
        p["nearest"] = min(near) if near else None
    return {
        "clusters": clusters,
        "places": by_id,
        "matrix": matrix,
        "unclustered": unclustered,
        "unmapped": unmapped,
    }


def itinerary_for(cluster, places, matrix):
    """Itinerary for one cluster. When both homes are configured the trip is shaped as
    Aman's home -> Sandra's home -> places -> Sandra's home -> Aman's home, with real drive
    times for those legs. Only drive times in minutes reach Gemini, never home coordinates."""
    members = [places[m] for m in cluster.member_ids]
    homes = get_home_locations()
    if "Aman" not in homes or "Sandra" not in homes:
        return plan_itinerary(json.dumps([_compact(p) for p in members], ensure_ascii=False),
                              pair_lines(cluster.member_ids, matrix, max_minutes=10_000))
    points = (("HA", *homes["Aman"]), ("HS", *homes["Sandra"])) + tuple((p["id"], p["lat"], p["lng"]) for p in members)
    try:
        full = drive_time_matrix(points, max_km=2000.0)
    except RoutingError:
        full = estimate_matrix(points, max_km=2000.0)
    ids = ["HA", "HS"] + list(cluster.member_ids)
    return plan_itinerary(json.dumps([_compact(p) for p in members], ensure_ascii=False),
                          pair_lines(ids, full, max_minutes=100_000),
                          json.dumps([{"id": k, "name": v} for k, v in HOME_NAMES.items()]))
