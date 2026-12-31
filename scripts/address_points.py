"""Authoritative address points for the places packs.

OpenStreetMap misses house numbers in many towns; states and cities publish
complete address point layers as ArcGIS services:

    massgis  MassGIS Master Address Points, Massachusetts (weekly)
    ugrc     UGRC Utah Address Points, CC BY 4.0 (monthly in populous counties)
    madison  City of Madison Address Points, open data (city only; points sit at
             the centre of the tax parcel, so OSM's positions stay preferred)

`fetch` pages through an agency's layer (`address_points` in
config/routing.json) by OBJECTID ranges, keeps the points inside the agency's
bounding box and writes them as GeoJSON text sequences with OSM tags
(`addr:housenumber`, `addr:street`, `addr:postcode`), which
`places_pack.py build --addresses` adds where OSM has no such number on the
street. Cities are not taken from the source: the pack assigns them from the
same municipal boundaries as OSM's addresses, so both agree.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PAGE = 2000
ID_LIMIT = 1_000_000  # hosted layers return at most this many ids per query (UGRC's is exactly this)
WORKERS = 4  # concurrent page requests: polite to a public server, ~4x faster than one at a time
DIRECTIONS = {"n": "North", "s": "South", "e": "East", "w": "West",
              "ne": "Northeast", "nw": "Northwest", "se": "Southeast", "sw": "Southwest"}
STREET_TYPES = {
    "st": "Street", "ave": "Avenue", "av": "Avenue", "rd": "Road", "dr": "Drive", "blvd": "Boulevard",
    "ln": "Lane", "ct": "Court", "pl": "Place", "pkwy": "Parkway", "hwy": "Highway", "cir": "Circle",
    "ter": "Terrace", "sq": "Square", "trl": "Trail", "cv": "Cove", "aly": "Alley", "way": "Way",
    "expy": "Expressway", "fwy": "Freeway", "loop": "Loop", "run": "Run", "row": "Row", "xing": "Crossing",
    "hts": "Heights", "pt": "Point", "plz": "Plaza", "rdg": "Ridge", "holw": "Hollow", "cres": "Crescent",
    "bnd": "Bend", "gln": "Glen", "grn": "Green", "trce": "Trace", "vw": "View",
}
SOURCES = {
    "massgis": {
        "fields": "FULL_NUMBER_STANDARDIZED,STREET_NAME,POSTCODE",
        "attribution": "Address points: MassGIS (Bureau of Geographic Information), Commonwealth of Massachusetts EOTSS",
        "license": "LicenseRef-MassGIS-Public-Records",
        "copyright": (
            "Address points: MassGIS (Bureau of Geographic Information), Commonwealth of Massachusetts EOTSS.\n"
            "MassGIS Master Address Points, a public resource that may be used by anyone; the data are public\n"
            "records and are not a legal description. MassGIS, EOTSS and the Commonwealth of Massachusetts are not\n"
            "liable for errors, inaccuracies or omissions. Filtered to the agency area and reformatted.\n"
            "https://www.mass.gov/info-details/massgis-data-master-address-data\n"
        ),
    },
    "ugrc": {
        "fields": "AddNum,AddNumSuffix,PrefixDir,StreetName,StreetType,SuffixDir,ZipCode",
        "attribution": "Address points: Utah Geospatial Resource Center (UGRC), CC BY 4.0",
        "license": "CC-BY-4.0",
        "copyright": (
            "Address points: Utah Address Points, Utah Geospatial Resource Center (UGRC), State of Utah.\n"
            "Licensed under the Creative Commons Attribution 4.0 International License:\n"
            "https://creativecommons.org/licenses/by/4.0/\n"
            "Changes: filtered to the agency area, street names spelled out, units of one building merged.\n"
            "The data are provided \"as is\" and \"as available\", without guarantees of availability, completeness\n"
            "or accuracy and without any express or implied warranties. Neither UGRC nor the State of Utah are\n"
            "responsible for any misuse or misrepresentation of the data.\n"
            "https://gis.utah.gov/products/sgid/location/address-points/\n"
        ),
    },
    "madison": {
        "fields": "HouseNbr,StreetDir,StreetName,StreetType,ZipCode",
        "attribution": "Address points: City of Madison, Wisconsin",
        "license": "LicenseRef-Madison-Open-Data",
        "copyright": (
            "Address points: Address Points (Assessor Property Information), City of Madison Assessor's Office.\n"
            "Public data set under the City's open data ordinance (Madison General Ordinances, Sec. 3.72), which\n"
            "makes public data sets available without license requirement or restrictions on their use.\n"
            "Changes: filtered to the agency area, street names spelled out, units of one building merged.\n"
            "Provided for informational purposes. The City of Madison does not warrant completeness, accuracy or\n"
            "fitness for a particular purpose and is not liable for applications that use the data.\n"
            "https://www.cityofmadison.com/policy/data\n"
        ),
    },
}


def word(text: str) -> str:
    """'MCKINLEY' -> 'Mckinley', "O'BRIEN" -> "O'Brien", '1ST' -> '1st'."""
    return re.sub(r"[A-Za-z]+", lambda m: m.group(0)[0].upper() + m.group(0)[1:].lower(), text.lower(), count=0) \
        if text[:1].isalpha() else text.lower()


def street_name(text: str, keep_case: bool = False) -> str:
    """Display form: 'N PLEASANT ST' -> 'North Pleasant Street', 'W 700 S' -> 'West 700 South'.
    Only a leading or trailing direction and a trailing street type are spelled out ('ST GEORGE BLVD'
    keeps its 'St'). `keep_case` is for sources in mixed case ('McKenna Blvd')."""
    tokens = text.split()
    if not tokens:
        return ""
    out = list(tokens) if keep_case else [word(t) for t in tokens]
    lower = [t.lower().rstrip(".") for t in tokens]
    if len(tokens) > 1 and lower[0] in DIRECTIONS:
        out[0] = DIRECTIONS[lower[0]]
    last = len(tokens) - 1
    if last > 0 and lower[last] in DIRECTIONS:
        out[last] = DIRECTIONS[lower[last]]
        last -= 1
    if last > 0 and lower[last] in STREET_TYPES:
        out[last] = STREET_TYPES[lower[last]]
    return " ".join(out)


def massgis_record(a: dict) -> tuple[str, str, str | None] | None:
    number, street = (a.get("FULL_NUMBER_STANDARDIZED") or "").strip(), (a.get("STREET_NAME") or "").strip()
    if not number or not street or number == "0":
        return None
    return number, street_name(street), (a.get("POSTCODE") or "").strip()[:5] or None


def ugrc_record(a: dict) -> tuple[str, str, str | None] | None:
    number = ((a.get("AddNum") or "").strip() + (a.get("AddNumSuffix") or "").strip())
    parts = [(a.get(k) or "").strip() for k in ("PrefixDir", "StreetName", "StreetType", "SuffixDir")]
    if not number or not parts[1] or number == "0":
        return None
    return number, street_name(" ".join(p for p in parts if p)), (a.get("ZipCode") or "").strip()[:5] or None


def madison_record(a: dict) -> tuple[str, str, str | None] | None:
    number = a.get("HouseNbr")  # an integer, like the ZIP code
    parts = [(a.get(k) or "").strip() for k in ("StreetDir", "StreetName", "StreetType")]
    if not number or not parts[1]:
        return None
    postcode = str(a.get("ZipCode") or "")
    return (str(number), street_name(" ".join(p for p in parts if p), keep_case=True),
            postcode if len(postcode) == 5 else None)


RECORDS = {"massgis": massgis_record, "ugrc": ugrc_record, "madison": madison_record}


def query_url(service: str, where: str, bbox: list[float] | None = None, **params) -> str:
    """`bbox` filters on the server (MassGIS, Madison); services that refuse spatial queries (UGRC's hosted layer)
    narrow `where` instead (counties) and are clipped here."""
    query = {"where": where, "f": "json", **params}
    if bbox:
        query.update({"geometry": ",".join(str(v) for v in bbox), "geometryType": "esriGeometryEnvelope",
                      "inSR": 4326, "spatialRel": "esriSpatialRelIntersects"})
    return f"{service.rstrip('/')}/query?{urllib.parse.urlencode(query)}"


def ids_url(service: str, where: str, bbox: list[float] | None = None) -> str:
    """Every matching OBJECTID in one answer (not capped by maxRecordCount)."""
    return query_url(service, where, bbox, returnIdsOnly="true")


def page_url(service: str, where: str, fields: str, first: int, last: int, bbox: list[float] | None = None) -> str:
    """The features with OBJECTID in [first, last]: at most PAGE of the matching ones by construction."""
    return query_url(service, f"({where}) AND OBJECTID >= {first} AND OBJECTID <= {last}", bbox,
                     outFields=f"OBJECTID,{fields}", resultRecordCount=PAGE, outSR=4326, returnGeometry="true")


def get_json(url: str, attempts: int = 5) -> dict:
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=120) as response:
                data = json.load(response)
            if "error" in data:
                raise RuntimeError(f"ArcGIS error: {data['error']}")
            return data
        except Exception:  # noqa: BLE001 - network and service hiccups: back off and retry
            if attempt == attempts - 1:
                raise
            time.sleep(2 ** attempt)
    raise AssertionError("unreachable")


def fetch(config: dict, bbox: list[float], out: Path, load=get_json, workers: int = WORKERS) -> dict:
    """Write the layer's points inside `bbox` (west, south, east, north) to `out`; return counts.
    The ids come first, then pages of PAGE consecutive ids, a few at a time: one page after another
    takes PVTA's 160 pages about 6 minutes on MassGIS' server."""
    source = config["source"]
    record, fields = RECORDS[source], SOURCES[source]["fields"]
    wheres = config.get("where", "1=1")
    wheres = [wheres] if isinstance(wheres, str) else wheres
    server_bbox = bbox if config.get("bbox_filter") else None
    west, south, east, north = bbox
    pages, total = [], 0
    for where in wheres:
        ids = sorted(load(ids_url(config["service"], where, server_bbox)).get("objectIds") or [])
        if len(ids) >= ID_LIMIT:
            raise RuntimeError(f"{source}: {len(ids)} ids for {where!r}, the server's cap: split the where clause")
        total += len(ids)
        pages += [(where, ids[i:i + PAGE]) for i in range(0, len(ids), PAGE)]

    def page(job: tuple[str, list[int]]) -> list[dict]:
        where, chunk = job
        # Hosted layers flag exceededTransferLimit on any full page, so the count is the check.
        features = load(page_url(config["service"], where, fields, chunk[0], chunk[-1], server_bbox)).get("features") or []
        if len(features) != len(chunk):
            raise RuntimeError(f"{source}: {len(features)} features for the {len(chunk)} ids {chunk[0]}..{chunk[-1]}")
        return features

    seen: set[tuple] = set()
    written, skipped = 0, 0
    with out.open("w", encoding="utf-8") as handle, ThreadPoolExecutor(max_workers=workers) as pool:
        for features in pool.map(page, pages):  # in id order
            for feature in features:
                attributes, geometry = feature.get("attributes") or {}, feature.get("geometry") or {}
                x, y = geometry.get("x"), geometry.get("y")
                parsed = record(attributes)
                if parsed is None or x is None or y is None or not (west <= x <= east and south <= y <= north):
                    skipped += 1
                    continue
                number, street, postcode = parsed
                key = (number.lower(), street.lower(), round(x, 5), round(y, 5))
                if key in seen:  # stacked units of one building
                    continue
                seen.add(key)
                tags = {"addr:housenumber": number, "addr:street": street}
                if postcode:
                    tags["addr:postcode"] = postcode
                handle.write("\x1e" + json.dumps({"type": "Feature", "properties": tags, "geometry": {
                    "type": "Point", "coordinates": [round(x, 7), round(y, 7)]}}) + "\n")
                written += 1
    return {"source": source, "ids": total, "pages": len(pages), "points": written, "skipped": skipped}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    fetch_cmd = sub.add_parser("fetch", help="write an agency's address points as geojsonseq")
    fetch_cmd.add_argument("--agency", required=True)
    fetch_cmd.add_argument("--config", type=Path, default=Path("config/routing.json"))
    fetch_cmd.add_argument("--out", type=Path, required=True)
    attribution_cmd = sub.add_parser("attribution", help="print the agency's address source attribution line")
    attribution_cmd.add_argument("--agency", required=True)
    attribution_cmd.add_argument("--config", type=Path, default=Path("config/routing.json"))
    args = parser.parse_args(argv)

    agencies = {a["id"]: a for a in json.loads(args.config.read_text(encoding="utf-8"))["agencies"]}
    agency = agencies[args.agency]
    config = agency.get("address_points")
    if args.command == "attribution":
        if config:
            print(SOURCES[config["source"]]["attribution"])
        return 0
    if not config:
        args.out.write_text("", encoding="utf-8")
        print(json.dumps({"source": None, "points": 0}))
        return 0
    print(json.dumps(fetch(config, agency.get("places_bbox") or agency["bbox"], args.out)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
