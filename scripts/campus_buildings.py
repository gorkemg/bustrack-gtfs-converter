"""Campus buildings and their entrances for the places pack (roadmap C1).

Students search a building by its code ("LGRT") or its name and want to walk to a door, not to the
middle of a roof. OSM has most buildings and many entrances, but no stable identity across campuses
and no notion of which door is checked. This module joins a curated campus file with the OSM
features the places pack already reads:

    config/campus/{agency}.json
      {"campuses": [{"id": "umass-amherst", "name": "University of Massachusetts Amherst",
                     "buildings": [{"id": "umass-amherst:lgrt", "name": "Lederle Graduate Research Tower",
                                    "codes": ["LGRT"], "aliases": ["Lederle Tower"], "osm": "w122196717",
                                    "lat": 42.39385, "lon": -72.52768, "address": "710 North Pleasant Street",
                                    "source": "https://…", "checked": "2026-12-31",
                                    "entrances": [ … curated overrides, see below … ]}]}]}

`id` is stable forever (routes, favourites, course data point at it) and carries the campus, so two
universities' "Science Center" never merge. `osm` names the building outline (`w…`/`r…`, from
`osmium export --add-unique-id=type_id`); without it, or when OSM dropped it, the outline is the
building feature of the same name nearest to `lat`/`lon`. The outline must lie within
`MATCH_METERS` of `lat`/`lon`, else the build keeps the curated position, finds no entrances and
reports a warning: a renamed or moved outline never silently moves a building.

Entrances come from OSM nodes tagged `entrance=*` that lie on the outline. Each is kept with:

    kind       OSM's entrance value (main, yes, service, emergency, …)
    routable   1 unless it is an emergency exit, a service or delivery door, access=no/private/
               permit/delivery, or curated as closed
    connected  1 when the node is also a vertex of a walkable OSM way, so street routing reaches
               exactly this door instead of snapping to the nearest path
    verified   osm (mapped by someone, unchecked), desk (checked against an official plan or
               imagery, with `source`), field (someone stood there, with `source`)
    wheelchair OSM's or the curated value; apps show it only when verified is desk or field
    access     who may open the door, curated only and independent of `verified` (a door can be exactly
               where the plan says and still be locked): yes, keycard (at least at times), staff (never
               routed to) or unknown (a source was read and does not say); empty when nobody looked

Curated `entrances` adjust that list: `{"osm": "n123", "exclude": true, "reason": "…"}` drops a node,
`{"osm": "n123", "kind": "main", "verified": "field", "source": "…", "checked": "…"}` upgrades it,
`{"lat": …, "lon": …, "kind": "main", "verified": "desk", "source": "…", "checked": "…"}` adds a door
OSM lacks, and `"closed_until": "2027-05-31"` (with `reason`) keeps a door but stops routing to it
until that day (temporary construction). `"access": "keycard"` needs a `source`.
`"remark"` is for maintainers only and never reaches the pack. No path inside a building is ever invented: a door is a
point on the outline and the route ends there.

Riders confirm or dispute doors in the app (backend crowd check, `GET /v1/campus/entrances`, see
bustrack-iOS docs/campus-buildings.md). `apply_crowd` writes that verdict into `crowd`: `crowd`
(confirmed) or `disputed` (recent riders say it is wrong or closed); the app then prefers other doors.
A door's id for that check is its OSM node (`n123`) or `c:{lat}:{lon}` in microdegrees.

A building's `status` sums this up for the app: `checked` (a routable door verified desk or
field, or confirmed by riders and not disputed), `mapped` (only unchecked OSM doors, at least one routable), `missing` (nothing routable: the
app routes to the building's position and says the door is unknown).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

MATCH_METERS = 150.0
ON_OUTLINE_METERS = 1.5
NOT_ROUTABLE_KINDS = {"emergency", "service", "exit", "no", "garage", "staircase"}
NOT_ROUTABLE_ACCESS = {"no", "private", "permit", "delivery", "customers_only"}
NOT_WALKABLE = {"motorway", "motorway_link", "trunk", "trunk_link", "construction", "proposed", "raceway",
                "abandoned", "razed", "bus_guideway"}
VERIFIED = ("osm", "desk", "field")
ACCESS = ("yes", "keycard", "staff", "unknown")


@dataclass
class Entrance:
    lat: float
    lon: float
    kind: str
    routable: bool
    connected: bool
    verified: str
    osm: str | None = None
    name: str | None = None
    level: str | None = None
    wheelchair: str | None = None
    source: str | None = None
    checked: str | None = None
    note: str | None = None
    crowd: str | None = None  # crowd | disputed, from apply_crowd
    access: str | None = None  # one of ACCESS, curated only

    @property
    def door_id(self) -> str:
        """The id the app sends with a crowd answer: the OSM node, else the position in microdegrees."""
        if self.osm and self.osm.startswith("n"):
            return self.osm
        return f"c:{round(self.lat * 1_000_000)}:{round(self.lon * 1_000_000)}"


@dataclass
class Building:
    id: str
    campus: str
    campus_name: str
    name: str
    codes: list[str]
    aliases: list[str]
    lat: float
    lon: float
    address: str | None
    source: str | None
    checked: str | None
    osm: str | None = None
    entrances: list[Entrance] = field(default_factory=list)
    curated: list[dict] = field(default_factory=list, repr=False)
    warnings: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        routable = [e for e in self.entrances if e.routable]
        if any(e.verified in ("desk", "field") or e.crowd == "crowd" for e in routable):
            return "checked"
        if routable:
            return "mapped"
        return "missing"

    def names(self) -> list[str]:
        """Every name the building is searched by: official name, codes, aliases."""
        return list(dict.fromkeys([self.name, *self.codes, *self.aliases]))


CROWD_STATUSES = ("crowd", "disputed")


def load_crowd(paths: list[Path]) -> list[dict]:
    """Door tallies from saved `GET /v1/campus/entrances` answers; a missing or broken file is skipped
    (the backend may be down or not deployed yet: the pack then simply carries no crowd verdict)."""
    tallies = []
    for path in paths:
        try:
            tallies.extend(json.loads(path.read_text(encoding="utf-8")).get("entrances") or [])
        except (OSError, ValueError, AttributeError):
            continue
    return tallies


def apply_crowd(buildings: list[Building], tallies: list[dict]) -> int:
    """Sets `crowd` on the doors the backend rated crowd or disputed; returns how many it set."""
    verdict = {(t.get("building"), t.get("entrance")): t.get("status") for t in tallies
               if t.get("status") in CROWD_STATUSES}
    applied = 0
    for b in buildings:
        for e in b.entrances:
            e.crowd = verdict.get((b.id, e.door_id))
            applied += e.crowd is not None
    return applied


def meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    scale = math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot((lat1 - lat2) * 111_320, (lon1 - lon2) * 111_320 * scale)


def rings(geometry: dict) -> list[list[list[float]]]:
    if geometry["type"] == "Polygon":
        return geometry["coordinates"]
    if geometry["type"] == "MultiPolygon":
        return [ring for polygon in geometry["coordinates"] for ring in polygon]
    return []


def centroid(geometry: dict) -> tuple[float, float]:
    """(lat, lon): vertex mean of the outer rings, good enough for a building's label point."""
    outer = [geometry["coordinates"][0]] if geometry["type"] == "Polygon" else [p[0] for p in geometry["coordinates"]]
    pts = [p for ring in outer for p in ring[:-1]] or [p for ring in outer for p in ring]
    return sum(p[1] for p in pts) / len(pts), sum(p[0] for p in pts) / len(pts)


def distance_to_outline(lat: float, lon: float, geometry: dict) -> float:
    """Metres from the point to the nearest edge of the outline (local equirectangular projection)."""
    scale = math.cos(math.radians(lat)) * 111_320
    best = math.inf
    for ring in rings(geometry):
        for (x1, y1, *_), (x2, y2, *_) in zip(ring, ring[1:]):
            ax, ay = (x1 - lon) * scale, (y1 - lat) * 111_320
            bx, by = (x2 - lon) * scale, (y2 - lat) * 111_320
            dx, dy = bx - ax, by - ay
            length = dx * dx + dy * dy
            t = 0.0 if length == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / length))
            best = min(best, math.hypot(ax + t * dx, ay + t * dy))
    return best


def vertex_key(lat: float, lon: float) -> tuple[int, int]:
    return round(lat * 10_000_000), round(lon * 10_000_000)


def osm_id(fid: str | None) -> str | None:
    """osmium's type_id for an area ("a" + 2 * way id, or 2 * relation id + 1) as the OSM object: "w123"."""
    if fid and fid.startswith("a") and fid[1:].isdigit():
        n = int(fid[1:])
        return f"w{n // 2}" if n % 2 == 0 else f"r{(n - 1) // 2}"
    return fid


def load_config(path: Path) -> list[Building]:
    """Buildings of an agency's campus file; no file means no campus."""
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    buildings: list[Building] = []
    seen: set[str] = set()
    for campus in data.get("campuses", []):
        for b in campus.get("buildings", []):
            if not b["id"].startswith(campus["id"] + ":"):
                raise ValueError(f"building {b['id']!r} must start with its campus id {campus['id']!r}:")
            if b["id"] in seen:
                raise ValueError(f"building id {b['id']!r} appears twice")
            seen.add(b["id"])
            for entrance in b.get("entrances", []):
                if entrance.get("verified", "osm") not in VERIFIED:
                    raise ValueError(f"{b['id']}: verified must be one of {VERIFIED}")
                if entrance.get("verified") in ("desk", "field") and not entrance.get("source"):
                    raise ValueError(f"{b['id']}: a {entrance['verified']} check needs a source")
                if "access" in entrance and entrance["access"] not in ACCESS:
                    raise ValueError(f"{b['id']}: access must be one of {ACCESS}")
                if "access" in entrance and not entrance.get("source"):
                    raise ValueError(f"{b['id']}: access needs a source")
            buildings.append(Building(id=b["id"], campus=campus["id"], campus_name=campus["name"], name=b["name"],
                                      codes=list(b.get("codes", [])), aliases=list(b.get("aliases", [])),
                                      lat=float(b["lat"]), lon=float(b["lon"]), address=b.get("address"),
                                      source=b.get("source"), checked=b.get("checked"), osm=b.get("osm"),
                                      curated=list(b.get("entrances", []))))
    return buildings


def _kind_and_routable(tags: dict) -> tuple[str, bool]:
    kind = tags.get("entrance") or "yes"
    routable = kind not in NOT_ROUTABLE_KINDS and tags.get("access") not in NOT_ROUTABLE_ACCESS \
        and tags.get("amenity") != "loading_dock"
    return kind, routable


def resolve(buildings: list[Building], features, today: date) -> list[Building]:
    """Fill each building's outline position and entrances from OSM features.

    `features` yields (id or None, tags, geometry) for everything the places pack reads plus
    `entrance` nodes; it is read once."""
    outlines: list[tuple[str | None, dict, dict]] = []
    entrances: list[tuple[str | None, dict, float, float]] = []
    walkable: set[tuple[int, int]] = set()
    for fid, tags, geometry in features:
        if tags.get("building") and geometry["type"] in ("Polygon", "MultiPolygon"):
            outlines.append((osm_id(fid), tags, geometry))
        if tags.get("entrance") and geometry["type"] == "Point":
            lon, lat = geometry["coordinates"][:2]
            entrances.append((fid, tags, lat, lon))
        highway = tags.get("highway")
        if highway and highway not in NOT_WALKABLE and tags.get("access") not in ("no", "private") \
                and tags.get("foot") not in ("no",) and geometry["type"] in ("LineString", "MultiLineString"):
            lines = [geometry["coordinates"]] if geometry["type"] == "LineString" else geometry["coordinates"]
            for coords in lines:
                for lon, lat, *_ in coords:
                    walkable.add(vertex_key(lat, lon))

    for b in buildings:
        outline = None
        if b.osm:
            outline = next((o for o in outlines if o[0] == b.osm), None)
            if outline is None:
                b.warnings.append(f"OSM outline {b.osm} not found; matching by name")
        if outline is None:
            named = [o for o in outlines if b.name in (o[1].get("name"), o[1].get("official_name"))
                     or any(c == o[1].get("short_name") for c in b.codes)]
            outline = min(named, key=lambda o: meters(b.lat, b.lon, *centroid(o[2])), default=None)
        if outline is not None:
            clat, clon = centroid(outline[2])
            if meters(b.lat, b.lon, clat, clon) > MATCH_METERS:
                b.warnings.append(f"OSM outline {outline[0] or outline[1].get('name')} lies "
                                  f"{meters(b.lat, b.lon, clat, clon):.0f} m from the curated position; ignored")
                outline = None
        if outline is None:
            b.warnings.append("no OSM outline: building keeps its curated position and has no OSM entrances")
        else:
            b.lat, b.lon = centroid(outline[2])
            b.osm = outline[0] or b.osm
            for fid, tags, lat, lon in entrances:
                if abs(lat - b.lat) > 0.005 or abs(lon - b.lon) > 0.007:
                    continue
                if distance_to_outline(lat, lon, outline[2]) > ON_OUTLINE_METERS:
                    continue
                kind, routable = _kind_and_routable(tags)
                b.entrances.append(Entrance(lat=lat, lon=lon, kind=kind, routable=routable,
                                            connected=vertex_key(lat, lon) in walkable, verified="osm", osm=fid,
                                            name=tags.get("entrance_name") or tags.get("name"),
                                            level=tags.get("level"), wheelchair=tags.get("wheelchair"),
                                            source="OpenStreetMap"))
        _apply_curated(b, b.curated, walkable, today)
        b.entrances.sort(key=lambda e: (not e.routable, e.kind != "main", not e.connected, e.osm or ""))
    return buildings


def _apply_curated(b: Building, curated: list[dict], walkable: set[tuple[int, int]], today: date) -> None:
    for item in curated:
        if item.get("osm"):
            match = next((e for e in b.entrances if e.osm == item["osm"]), None)
            if match is None:
                b.warnings.append(f"curated entrance {item['osm']} is not on the outline in OSM any more")
                continue
            if item.get("exclude"):
                b.entrances.remove(match)
                continue
        else:
            match = Entrance(lat=float(item["lat"]), lon=float(item["lon"]), kind=item.get("kind", "yes"),
                             routable=True, connected=vertex_key(float(item["lat"]), float(item["lon"])) in walkable,
                             verified="osm")
            b.entrances.append(match)
        for key in ("kind", "verified", "name", "level", "wheelchair", "access", "source", "checked"):
            if key in item:
                setattr(match, key, item[key])
        if match.access == "staff":
            match.routable = False
        if "routable" in item:
            match.routable = bool(item["routable"])
        until = item.get("closed_until")
        if until and date.fromisoformat(until) >= today:
            match.routable = False
            match.note = f"closed until {until}" + (f": {item['reason']}" if item.get("reason") else "")
