import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

from scripts import places_pack as pp

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 4, 7, 0, tzinfo=timezone.utc)
# Testtown: a square municipal boundary around (42.38, -72.52).
TOWN = [[-72.53, 42.37], [-72.51, 42.37], [-72.51, 42.39], [-72.53, 42.39], [-72.53, 42.37]]


def feature(tags: dict, geometry: dict) -> str:
    return "\x1e" + json.dumps({"type": "Feature", "properties": tags, "geometry": geometry}) + "\n"


def point(lat: float, lon: float) -> dict:
    return {"type": "Point", "coordinates": [lon, lat]}


def line(*coords: tuple[float, float]) -> dict:
    return {"type": "LineString", "coordinates": [[lon, lat] for lat, lon in coords]}


class PlacesPackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = Path(tempfile.mkdtemp())
        features = [
            feature({"highway": "residential", "name": "Main St"}, line((42.380, -72.525), (42.380, -72.515))),
            feature({"highway": "footway", "name": "Campus Walk"}, line((42.381, -72.525), (42.381, -72.515))),
            feature({"addr:housenumber": "12", "addr:street": "Main St"}, point(42.3801, -72.5201)),
            feature({"addr:housenumber": "14;16", "addr:street": "Main St"}, point(42.3801, -72.5191)),
            feature({"addr:housenumber": "3", "addr:street": "Elm Street", "addr:city": "Florence"}, point(42.40, -72.60)),
            feature({"amenity": "university", "name": "Test University", "addr:housenumber": "1",
                     "addr:street": "Main St"}, point(42.3805, -72.5200)),
            feature({"shop": "convenience", "name": "Smith's Market"}, point(42.3802, -72.5180)),
            feature({"highway": "bus_stop", "name": "Main St Stop", "public_transport": "platform"}, point(42.38, -72.52)),
            feature({"place": "town", "name": "Testtown"}, point(42.38, -72.52)),
            feature({"place": "village", "name": "Outerville"}, point(42.45, -72.45)),
            feature({"addr:housenumber": "7", "addr:street": "Far Road"}, point(42.452, -72.452)),
        ]
        (self.work / "features.geojsonseq").write_text("".join(features), encoding="utf-8")
        boundaries = [
            feature({"boundary": "administrative", "admin_level": "8", "name": "Testtown"},
                    {"type": "Polygon", "coordinates": [TOWN]}),
            feature({"boundary": "administrative", "admin_level": "6", "name": "County"},
                    {"type": "Polygon", "coordinates": [[[-73, 42], [-72, 42], [-72, 43], [-73, 43], [-73, 42]]]}),
        ]
        (self.work / "boundaries.geojsonseq").write_text("".join(boundaries), encoding="utf-8")
        self.db_path = self.work / "places.sqlite"
        self.stats = pp.build(self.work / "features.geojsonseq", self.work / "boundaries.geojsonseq", self.db_path,
                              "pvta", "2026-12-01T10:00:00Z", NOW)
        self.db = sqlite3.connect(self.db_path)

    def tearDown(self) -> None:
        self.db.close()

    def test_canonical_form_expands_abbreviations_and_drops_apostrophes(self) -> None:
        self.assertEqual(pp.canonical("Smith's N. Main St"), "smiths north main street")
        self.assertEqual(pp.canonical("981 W 100 S"), "981 west 100 south")
        self.assertEqual(pp.canonical("Stop & Shop"), "stop and shop")
        self.assertEqual(pp.canonical(None), "")

    def test_housenumbers_split_lists_and_ranges(self) -> None:
        self.assertEqual(pp.housenumbers("23;25"), ["23", "25"])
        self.assertEqual(pp.housenumbers("12 A"), ["12a"])
        self.assertEqual(pp.housenumbers("1-3"), ["1-3", "1"])

    def test_cell_uses_floor_division_of_microdegrees(self) -> None:
        self.assertEqual(pp.cell(42_380_100, -72_520_100), 42_380 * 1_000_000 - 72_521)

    def test_streets_and_cities_come_from_boundaries_tags_and_nearest_town(self) -> None:
        rows = self.db.execute("SELECT name, detail, area FROM entry WHERE kind = 1 ORDER BY name").fetchall()
        self.assertEqual(rows, [("Elm Street", "Florence", "florence"), ("Far Road", "Outerville", "outerville"),
                                ("Main St", "Testtown", "testtown")])  # the footway is no street
        numbers = self.db.execute("SELECT h.number, h.cell FROM housenumber h JOIN entry e ON e.id = h.street "
                                  "WHERE e.name = 'Main St' ORDER BY h.number").fetchall()
        self.assertEqual([n for n, _ in numbers], ["1", "12", "14", "16"])  # the university has an address too
        self.assertEqual(numbers[1][1], pp.cell(42_380_100, -72_520_100))

    def test_points_of_interest_carry_address_and_weight(self) -> None:
        rows = dict((n, (d, w)) for n, d, w in self.db.execute("SELECT name, detail, weight FROM entry WHERE kind = 2"))
        self.assertEqual(rows["Test University"], ("1 Main St, Testtown", 1.0))
        self.assertEqual(rows["Smith's Market"], ("Testtown", 0.2))
        self.assertNotIn("Main St Stop", rows)  # stops come from the GTFS feed on the device
        places = self.db.execute("SELECT name, detail FROM entry WHERE kind = 3 ORDER BY name").fetchall()
        self.assertEqual(places, [("Outerville", None), ("Testtown", None)])

    def test_full_text_index_matches_canonical_prefixes(self) -> None:
        def match(expression: str) -> list[str]:
            return [r[0] for r in self.db.execute(
                "SELECT e.name FROM entry_fts JOIN entry e ON e.id = entry_fts.rowid WHERE entry_fts MATCH ? "
                "ORDER BY e.name", (expression,))]
        self.assertEqual(match('"main" AND "street"'), ["Main St"])
        self.assertEqual(match('"smiths"'), ["Smith's Market"])
        self.assertEqual(match('"univ"* AND "testtown"'), ["Test University"])  # city words live in `area`

    def test_entries_beyond_the_core_area_weigh_less(self) -> None:
        core = self.work / "core.sqlite"
        pp.build(self.work / "features.geojsonseq", self.work / "boundaries.geojsonseq", core, "pvta", "", NOW,
                 core_bbox=[-72.53, 42.37, -72.51, 42.39])  # Testtown only
        with sqlite3.connect(core) as db:
            weights = dict(db.execute("SELECT name, weight FROM entry WHERE kind != 1"))
        self.assertEqual(weights["Test University"], 1.0)
        self.assertEqual(weights["Outerville"], dict(self.db.execute(
            "SELECT name, weight FROM entry WHERE name = 'Outerville'"))["Outerville"] * pp.OUTSIDE_CORE_WEIGHT)

    def test_cli_takes_a_core_box_with_negative_longitudes(self) -> None:
        with redirect_stdout(io.StringIO()):
            pp.main(["build", "--agency", "pvta", "--features", str(self.work / "features.geojsonseq"),
                     "--core-bbox=-72.53,42.37,-72.51,42.39", "--out", str(self.work / "cli.sqlite")])
        self.assertTrue((self.work / "cli.sqlite").is_file())

    def test_meta_and_abbreviations_ship_with_the_pack(self) -> None:
        meta = dict(self.db.execute("SELECT key, value FROM meta"))
        self.assertEqual((meta["schema"], meta["format"], meta["agency"]), ("1", "places-v1", "pvta"))
        self.assertEqual(meta["osm_timestamp"], "2026-12-01T10:00:00Z")
        abbreviations = dict(self.db.execute("SELECT short, long FROM abbreviation"))
        self.assertEqual(abbreviations["st"], "street")
        self.assertEqual(abbreviations, pp.ABBREVIATIONS)
        self.assertEqual(self.stats["housenumbers"], 6)
        self.assertEqual(self.stats["boundaries"], 1)

    def test_describe_and_prune(self) -> None:
        pack = self.work / "pvta.tar.xz"
        pack.write_bytes(b"places")
        manifest, name = pp.describe("pvta", pack, "https://x.test/pvta-prerelease/", 9, "", NOW)
        self.assertRegex(name, pp.pack_pattern("pvta"))
        self.assertEqual(manifest["format"], "places-v1")
        self.assertEqual(manifest["asset"]["url"], f"https://x.test/pvta-prerelease/{name}")
        self.assertNotIn("osm_timestamp", manifest)
        names = [name, "pvta-places-20261127-12345678.tar.xz", "pvta-streets-20261127-12345678.tar.xz", "places.json"]
        self.assertEqual(pp.stale("pvta", names, name), ["pvta-places-20261127-12345678.tar.xz"])

    def test_coverage_names_stops_outside_the_places_area(self) -> None:
        import zipfile
        gtfs = self.work / "feed.gtfs.zip"
        with zipfile.ZipFile(gtfs, "w") as archive:
            archive.writestr("stops.txt", "\ufeffstop_id,stop_name,stop_lat,stop_lon\n1,Inside,42.38,-72.52\n"
                                          "2,Greenfield,42.596,-72.5917\n3,Station,,\n")
        self.assertEqual(pp.stops_outside(gtfs, [-72.6, 42.3, -72.4, 42.5]), [("Greenfield", 42.596, -72.5917)])
        config = self.work / "routing.json"
        config.write_text(json.dumps({"agencies": [{"id": "x", "bbox": [-72.6, 42.3, -72.4, 42.5]}]}), encoding="utf-8")
        with redirect_stdout(io.StringIO()) as stdout:
            pp.main(["coverage", "--agency", "x", "--config", str(config), "--gtfs", str(gtfs)])
        warning = "::warning::x: stop 'Greenfield' (42.59600, -72.59170) is outside "
        self.assertEqual(stdout.getvalue(), f"{warning}places_bbox\n{warning}bbox\n")
        config.write_text(json.dumps({"agencies": [{"id": "x", "bbox": [-72.6, 42.3, -72.4, 42.5],
                                                    "places_bbox": [-72.7, 42.3, -72.4, 42.7]}]}), encoding="utf-8")
        with redirect_stdout(io.StringIO()) as stdout:
            pp.main(["coverage", "--agency", "x", "--config", str(config), "--gtfs", str(gtfs)])
        self.assertEqual(stdout.getvalue(), f"x: every stop is inside the places area\n{warning}bbox\n")
        config.write_text(json.dumps({"agencies": [{"id": "x", "bbox": [-72.7, 42.3, -72.4, 42.7]}]}), encoding="utf-8")
        with redirect_stdout(io.StringIO()) as stdout:
            pp.main(["coverage", "--agency", "x", "--config", str(config), "--gtfs", str(gtfs)])
        self.assertEqual(stdout.getvalue(), "x: every stop is inside the places area\nx: every stop is inside the routing area\n")

    def test_cli_describe_round_trip(self) -> None:
        pack = self.work / "uta.tar.xz"
        pack.write_bytes(b"pack")
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            pp.main(["describe", "--agency", "uta", "--pack", str(pack), "--base-url", "https://x.test/uta",
                     "--unpacked-size", "5", "--out-dir", str(self.work / "out")])
        name = stdout.getvalue().strip().removeprefix("asset=")
        self.assertTrue((self.work / "out" / name).is_file())
        self.assertEqual(json.loads((self.work / "out" / "places.json").read_text())["asset"]["name"], name)

    def test_workflow_publishes_places_after_streets(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "motis-data.yml").read_text(encoding="utf-8")
        self.assertLess(workflow.index("name: Publish Street Packs"), workflow.index("name: Build Places Packs"))
        self.assertLess(workflow.index("name: Build Places Packs"), workflow.index("name: Publish Places Packs"))
        self.assertIn('scripts/publish_places.sh "${agency}${suffix}" "$agency"', workflow)
        places_step = workflow[workflow.index("name: Build Places Packs"):workflow.index("name: Publish Places Packs")]
        self.assertIn('area="osm/${agency}-places.osm.pbf"', places_step)
        self.assertIn('area="osm/${agency}-clip.osm.pbf"', places_step)
        self.assertIn('"${points[@]}" "${core[@]}"', places_step)
        self.assertIn('core=("--core-bbox=$(', places_step)  # a separate "-72.98,…" would parse as an option
        self.assertIn('osmium tags-filter --overwrite "$area" \\\n', places_step)
        self.assertIn('places_pack.py coverage --agency "$agency" --gtfs "build/${agency}.gtfs.zip"', places_step)
        self.assertNotIn("streets.osm.pbf", places_step)  # the whole agency clip, not the stop buffer

    def test_workflow_feeds_address_points_into_the_pack_and_its_attribution(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "motis-data.yml").read_text(encoding="utf-8")
        order = ["name: Restore Address Points", "name: Fetch Address Points", "name: Save Address Points",
                 "name: Build Places Packs", "name: Publish Places Packs"]
        self.assertEqual([workflow.index(n) for n in order], sorted(workflow.index(n) for n in order))
        places_step = workflow[workflow.index("name: Build Places Packs"):workflow.index("name: Publish Places Packs")]
        self.assertIn('--address-source "$source"', places_step)
        self.assertIn('copyright --pack "$dir/pack/places.sqlite"', places_step)
        self.assertIn('"$unpacked" "$osm_ts" "$used"', places_step)
        self.assertIn('"$address_source"', workflow[workflow.index("name: Publish Places Packs"):])
        publish = (ROOT / "scripts" / "publish_places.sh").read_text(encoding="utf-8")
        self.assertIn('--address-source "$address_source"', publish)


CAMPUS = [[-72.54, 42.38], [-72.52, 42.38], [-72.52, 42.40], [-72.54, 42.40], [-72.54, 42.38]]
STRIP = [[-72.50, 42.30], [-72.49, 42.30], [-72.49, 42.31], [-72.50, 42.31], [-72.50, 42.30]]


class PlacesEnrichmentTests(unittest.TestCase):
    """Other names, surrounding campuses, categories, postcodes and route numbers."""

    def setUp(self) -> None:
        self.work = Path(tempfile.mkdtemp())
        features = [
            feature({"amenity": "university", "name": "University of Testachusetts", "short_name": "UTest",
                     "alt_name": "Test U;UT Amherst"}, {"type": "Polygon", "coordinates": [CAMPUS]}),
            feature({"building": "college", "name": "Campus Center"}, point(42.39, -72.53)),
            feature({"amenity": "cafe", "name": "Bean There", "addr:postcode": "01003-9300"}, point(42.395, -72.535)),
            feature({"landuse": "retail", "name": "Testville Mall", "wikidata": "Q1"},
                    {"type": "Polygon", "coordinates": [[[-72.48, 42.30], [-72.47, 42.30], [-72.47, 42.31],
                                                         [-72.48, 42.31], [-72.48, 42.30]]]}),
            feature({"landuse": "retail", "name": "Strip"}, {"type": "Polygon", "coordinates": [STRIP]}),
            feature({"shop": "clothes", "name": "Strip Shop"}, point(42.305, -72.495)),
            feature({"aeroway": "aerodrome", "name": "Testtown Regional Airport", "iata": "TTR"},
                    point(42.35, -72.45)),
            feature({"highway": "primary", "name": "Russell Street", "ref": "MA 9;US 202"},
                    line((42.36, -72.64), (42.36, -72.62))),
            feature({"highway": "primary", "name": "Russell Street"}, line((42.36, -72.70), (42.36, -72.68))),
            feature({"addr:housenumber": "5", "addr:street": "Russell Street", "addr:postcode": "01035"},
                    point(42.361, -72.63)),
            feature({"place": "town", "name": "Testtown"}, point(42.36, -72.66)),
        ]
        (self.work / "features.geojsonseq").write_text("".join(features), encoding="utf-8")
        self.db_path = self.work / "places.sqlite"
        self.stats = pp.build(self.work / "features.geojsonseq", None, self.db_path, "pvta", "", NOW)
        self.db = sqlite3.connect(self.db_path)

    def tearDown(self) -> None:
        self.db.close()

    def rows(self, name: str) -> list[tuple[str, str]]:
        return self.db.execute("SELECT search, area FROM entry WHERE name = ? ORDER BY id", (name,)).fetchall()

    def test_other_names_get_rows_of_their_own(self) -> None:
        rows = self.rows("University of Testachusetts")
        self.assertEqual([r[0] for r in rows], ["university of testachusetts", "test u", "ut amherst", "utest"])
        self.assertEqual(len({r[1] for r in rows}), 1)  # same area, position and display everywhere
        self.assertEqual([r[0] for r in self.rows("Testtown Regional Airport")],
                         ["testtown regional airport", "ttr"])
        self.assertGreaterEqual(self.stats["aliases"], 4)

    def test_points_inside_a_campus_carry_its_names(self) -> None:
        (search, area), = self.rows("Campus Center")
        self.assertEqual(search, "campus center")
        for word in ("university", "testachusetts", "utest", "test", "u", "ut", "amherst"):
            self.assertIn(word, area.split())
        self.assertNotIn("testachusetts", self.rows("University of Testachusetts")[0][1])  # not its own container

    def test_categories_and_postcodes_live_in_area(self) -> None:
        (_, area), = self.rows("Bean There")
        self.assertIn("cafe coffee", area)
        self.assertIn("01003", area.split())
        self.assertIn("airport", self.rows("Testtown Regional Airport")[0][1].split())

    def test_only_known_retail_areas_are_places_and_containers(self) -> None:
        (_, mall_area), = self.rows("Testville Mall")  # a Wikidata item makes landuse=retail a place
        self.assertIn("mall", mall_area.split())
        self.assertEqual(self.rows("Strip"), [])
        (_, shop_area), = self.rows("Strip Shop")
        self.assertNotIn("strip", shop_area.split())

    def test_streets_carry_route_numbers_postcodes_and_sit_near_the_town(self) -> None:
        streets = self.db.execute("SELECT search, area, lon FROM entry WHERE kind = 1 ORDER BY id").fetchall()
        self.assertEqual([s[0] for s in streets],
                         ["russell street", "route 9", "route 202", "ma 9", "us 202"])
        self.assertIn("01035", streets[0][1].split())
        # Both pieces lie in Testtown (nearest town); the entry sits on the piece nearest the town node.
        self.assertEqual(streets[0][2], -72_680_000)

    def test_route_names(self) -> None:
        self.assertEqual(pp.route_names("MA 9;US 202"), ["route 9", "route 202", "ma 9", "us 202"])
        self.assertEqual(pp.route_names("I 15"), ["route 15", "i 15"])
        self.assertEqual(pp.route_names(None), [])


if __name__ == "__main__":
    unittest.main()


class PlacesAddressPointsTests(unittest.TestCase):
    """Authoritative address points fill in the house numbers OSM lacks."""

    def setUp(self) -> None:
        self.work = Path(tempfile.mkdtemp())
        features = [
            feature({"highway": "residential", "name": "Main Street"}, line((42.380, -72.525), (42.380, -72.515))),
            feature({"addr:housenumber": "12", "addr:street": "Main Street"}, point(42.3801, -72.5201)),
            # OSM names the postal village; the boundary says Testtown.
            feature({"addr:housenumber": "20", "addr:street": "Main Street", "addr:city": "Florence"},
                    point(42.3801, -72.5180)),
        ]
        (self.work / "features.geojsonseq").write_text("".join(features), encoding="utf-8")
        (self.work / "boundaries.geojsonseq").write_text(feature(
            {"boundary": "administrative", "admin_level": "8", "name": "Testtown"},
            {"type": "Polygon", "coordinates": [TOWN]}), encoding="utf-8")
        points = [
            feature({"addr:housenumber": "12", "addr:street": "Main Street"}, point(42.38012, -72.52012)),  # OSM's
            feature({"addr:housenumber": "14", "addr:street": "Main Street", "addr:postcode": "01062"},
                    point(42.3802, -72.5195)),
            feature({"addr:housenumber": "20", "addr:street": "Main Street"}, point(42.38015, -72.51805)),  # OSM's
            feature({"addr:housenumber": "5", "addr:street": "Oak Lane"}, point(42.385, -72.522)),
            feature({"addr:street": "Oak Lane"}, point(42.385, -72.522)),  # no number
        ]
        (self.work / "points.geojsonseq").write_text("".join(points), encoding="utf-8")
        self.db_path = self.work / "places.sqlite"
        self.stats = pp.build(self.work / "features.geojsonseq", self.work / "boundaries.geojsonseq", self.db_path,
                              "pvta", "", NOW, self.work / "points.geojsonseq", "massgis")
        self.db = sqlite3.connect(self.db_path)

    def tearDown(self) -> None:
        self.db.close()

    def numbers(self, street: str, city: str = "Testtown") -> dict[str, tuple[int, int]]:
        return {n: (lat, lon) for n, lat, lon in self.db.execute(
            "SELECT h.number, h.lat, h.lon FROM housenumber h JOIN entry e ON e.id = h.street "
            "WHERE e.name = ? AND e.detail = ?", (street, city))}

    def test_points_add_missing_numbers_and_keep_osm_positions(self) -> None:
        main = self.numbers("Main Street")
        self.assertEqual(sorted(main), ["12", "14"])
        self.assertEqual(main["12"], (42_380_100, -72_520_100))  # OSM's position wins
        self.assertEqual(self.numbers("Oak Lane"), {"5": (42_385_000, -72_522_000)})
        self.assertEqual(self.stats["address_points"],
                         {"source": "massgis", "read": 4, "housenumbers": 2, "streets": 1, "osm_nearby": 2})

    def test_a_point_near_osm_number_in_another_city_entry_is_not_repeated(self) -> None:
        self.assertEqual(sorted(self.numbers("Main Street", "Florence")), ["20"])
        self.assertNotIn("20", self.numbers("Main Street"))

    def test_points_take_their_city_from_boundaries_and_add_postcodes(self) -> None:
        oak = self.db.execute("SELECT detail FROM entry WHERE name = 'Oak Lane'").fetchone()
        self.assertEqual(oak, ("Testtown",))
        area = self.db.execute("SELECT area FROM entry WHERE name = 'Main Street' AND detail = 'Testtown'").fetchone()[0]
        self.assertIn("01062", area)

    def test_attribution_follows_the_pack(self) -> None:
        self.assertEqual(pp.pack_address_source(self.db_path), "massgis")
        copyright_path = self.work / "COPYRIGHT.txt"
        with redirect_stdout(io.StringIO()) as stdout:
            pp.main(["copyright", "--pack", str(self.db_path), "--out", str(copyright_path)])
        self.assertEqual(stdout.getvalue().strip(), "massgis")
        text = copyright_path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith(pp.COPYRIGHT))
        self.assertIn("MassGIS (Bureau of Geographic Information)", text)

        pack = self.work / "uta.tar.xz"
        pack.write_bytes(b"pack")
        manifest, _ = pp.describe("uta", pack, "https://x.test/uta", 4, "", NOW, "ugrc")
        self.assertEqual(manifest["license"], "ODbL-1.0 AND CC-BY-4.0")
        self.assertEqual(manifest["attribution"],
                         "© OpenStreetMap contributors; Address points: Utah Geospatial Resource Center (UGRC), CC BY 4.0")
        self.assertEqual([s["name"] for s in manifest["sources"]], ["OpenStreetMap", "ugrc"])

    def test_without_points_the_pack_names_osm_alone(self) -> None:
        plain = self.work / "plain.sqlite"
        stats = pp.build(self.work / "features.geojsonseq", None, plain, "pvta", "", NOW,
                         None, "massgis")
        self.assertEqual(stats["address_points"]["source"], None)
        self.assertIsNone(pp.pack_address_source(plain))
        self.assertEqual(pp.copyright_text(None), pp.COPYRIGHT)
        pack = self.work / "p.tar.xz"
        pack.write_bytes(b"p")
        manifest, _ = pp.describe("pvta", pack, "https://x.test/p", 1, "", NOW)
        self.assertEqual((manifest["license"], manifest["attribution"]), (pp.LICENSE, pp.ATTRIBUTION))


class PlacesGridDirectionTests(unittest.TestCase):
    """Utah's points put a grid direction before names OSM writes without one."""

    def setUp(self) -> None:
        self.work = Path(tempfile.mkdtemp())
        features = [
            feature({"highway": "residential", "name": "Zaffre Hills Lane"}, line((42.380, -72.525), (42.380, -72.515))),
            feature({"highway": "residential", "name": "East 600 South"}, line((42.385, -72.525), (42.385, -72.515))),
            feature({"addr:housenumber": "10", "addr:street": "Zaffre Hills Lane"}, point(42.3801, -72.5201)),
        ]
        (self.work / "features.geojsonseq").write_text("".join(features), encoding="utf-8")
        (self.work / "boundaries.geojsonseq").write_text(feature(
            {"boundary": "administrative", "admin_level": "8", "name": "Testtown"},
            {"type": "Polygon", "coordinates": [TOWN]}), encoding="utf-8")
        points = [
            feature({"addr:housenumber": "10", "addr:street": "West Zaffre Hills Lane"}, point(42.38011, -72.52011)),
            feature({"addr:housenumber": "14", "addr:street": "West Zaffre Hills Lane"}, point(42.3802, -72.5195)),
            feature({"addr:housenumber": "20", "addr:street": "West 600 South"}, point(42.3851, -72.5240)),
        ]
        (self.work / "points.geojsonseq").write_text("".join(points), encoding="utf-8")
        self.db_path = self.work / "places.sqlite"
        self.stats = pp.build(self.work / "features.geojsonseq", self.work / "boundaries.geojsonseq", self.db_path,
                              "uta", "", NOW, self.work / "points.geojsonseq", "ugrc")
        self.db = sqlite3.connect(self.db_path)

    def tearDown(self) -> None:
        self.db.close()

    def test_split_direction(self) -> None:
        self.assertEqual(pp.split_direction("west zaffre hills lane"), ("west", "zaffre hills lane"))
        self.assertEqual(pp.split_direction("north street"), ("", "north street"))
        self.assertEqual(pp.split_direction("main street"), ("", "main street"))

    def test_a_directed_point_joins_the_undirected_osm_street(self) -> None:
        rows = self.db.execute("SELECT e.name, h.number FROM housenumber h JOIN entry e ON e.id = h.street "
                               "ORDER BY e.name, h.number").fetchall()
        self.assertEqual(rows, [("West 600 South", "20"), ("Zaffre Hills Lane", "10"), ("Zaffre Hills Lane", "14")])
        area = self.db.execute("SELECT area FROM entry WHERE name = 'Zaffre Hills Lane'").fetchone()[0]
        self.assertTrue(area.endswith("west"))  # "14 w zaffre hills ln" matches every word
        self.assertEqual(self.stats["address_points"]["osm_nearby"], 1)  # 10 W Zaffre Hills is OSM's 10

    def test_another_direction_is_another_street(self) -> None:
        east = self.db.execute("SELECT area FROM entry WHERE name = 'East 600 South'").fetchone()[0]
        self.assertNotIn("west", east)
