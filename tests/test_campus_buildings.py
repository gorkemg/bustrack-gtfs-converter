import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from scripts import campus_buildings as cb
from scripts import places_pack as pp

NOW = datetime(2026, 12, 31, 7, 0, tzinfo=timezone.utc)
# A square tower around (42.3900, -72.5200), about 33 m a side, with doors on its west and east walls.
TOWER = [[-72.5202, 42.3898], [-72.5198, 42.3898], [-72.5198, 42.3902], [-72.5202, 42.3902], [-72.5202, 42.3898]]
WEST_DOOR = (42.3900, -72.5202)
EAST_DOOR = (42.3900, -72.5198)
NORTH_EXIT = (42.3902, -72.5200)
TOWER_WITH_DOORS = [[-72.5202, 42.3898], [-72.5198, 42.3898], [-72.5198, 42.3900], [-72.5198, 42.3902],
                    [-72.5200, 42.3902], [-72.5202, 42.3902], [-72.5202, 42.3900], [-72.5202, 42.3898]]


def feature(fid, tags: dict, geometry: dict) -> str:
    return "\x1e" + json.dumps({"type": "Feature", "id": fid, "properties": tags, "geometry": geometry}) + "\n"


def point(lat: float, lon: float) -> dict:
    return {"type": "Point", "coordinates": [lon, lat]}


def line(*coords) -> dict:
    return {"type": "LineString", "coordinates": [[lon, lat] for lat, lon in coords]}


def campus_file(work: Path, **overrides) -> Path:
    building = {"id": "test-u:tow", "name": "Research Tower", "codes": ["TOW"], "aliases": ["The Tower"],
                "osm": "w1", "lat": 42.3900, "lon": -72.5200, "address": "1 Campus Way",
                "source": "https://example.edu/buildings", "checked": "2026-12-31", "entrances": []}
    building.update(overrides)
    path = work / "campus.json"
    path.write_text(json.dumps({"campuses": [{"id": "test-u", "name": "Test University",
                                              "buildings": [building]}]}), encoding="utf-8")
    return path


class CampusBuildingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = Path(tempfile.mkdtemp())
        self.features = [
            feature("a2", {"building": "university", "name": "Research Tower", "short_name": "TOW"},  # way 1
                    {"type": "Polygon", "coordinates": [TOWER_WITH_DOORS]}),
            feature("n10", {"entrance": "yes"}, point(*WEST_DOOR)),
            feature("n11", {"entrance": "main", "wheelchair": "yes"}, point(*EAST_DOOR)),
            feature("n12", {"entrance": "emergency"}, point(*NORTH_EXIT)),
            feature("n13", {"entrance": "yes"}, point(42.3950, -72.5300)),  # another building's door
            # Only the west door touches a footway; the east door has none.
            feature("w20", {"highway": "footway"}, line(WEST_DOOR, (42.3900, -72.5210))),
            feature("w21", {"highway": "residential", "name": "Campus Way"}, line((42.3890, -72.5220), (42.3890, -72.5180))),
            # OSM's own entries for the tower: an amenity node and the outline's name, both folded in.
            feature("n30", {"amenity": "university", "name": "Research Tower", "official_name": "The Research Tower"},
                    point(42.39005, -72.52005)),
            feature("a62", {"building": "university", "name": "Research Tower"},  # way 31
                    {"type": "Polygon", "coordinates": [TOWER]}),
            # Same name on another campus far away stays its own entry.
            feature("n40", {"amenity": "university", "name": "Research Tower"}, point(42.45, -72.60)),
        ]
        (self.work / "features.geojsonseq").write_text("".join(self.features), encoding="utf-8")

    def resolved(self, **overrides) -> cb.Building:
        buildings = cb.load_config(campus_file(self.work, **overrides))
        cb.resolve(buildings, pp.read_features(self.work / "features.geojsonseq", with_id=True), date(2026, 12, 31))
        return buildings[0]

    def generated(self, extra: list[str], osm_area: str = "Test University") -> tuple[list[cb.Building], list[cb.Campus]]:
        path = campus_file(self.work)
        data = json.loads(path.read_text(encoding="utf-8"))
        data["campuses"][0].update(osm_area=osm_area, lat=42.3900, lon=-72.5200)
        path.write_text(json.dumps(data), encoding="utf-8")
        (self.work / "features.geojsonseq").write_text("".join(self.features + extra), encoding="utf-8")
        buildings, campuses = cb.load_config(path), cb.load_campuses(path)
        cb.resolve(buildings, pp.read_features(self.work / "features.geojsonseq", with_id=True), date(2026, 12, 31), campuses)
        return buildings, campuses

    @staticmethod
    def square(lat: float, lon: float, half: float = 0.0002) -> dict:
        return {"type": "Polygon", "coordinates": [[[lon - half, lat - half], [lon + half, lat - half],
                                                    [lon + half, lat + half], [lon - half, lat + half],
                                                    [lon - half, lat - half]]]}

    def campus_features(self) -> list[str]:
        return [
            feature("a1001", {"amenity": "university", "name": "Test–University"}, self.square(42.3900, -72.5200, 0.01)),
            feature("a200", {"building": "dormitory", "name": "Maple Hall", "short_name": "MAH;Maple",
                             "addr:housenumber": "5", "addr:street": "Campus Way"}, self.square(42.3930, -72.5230)),
            feature("n50", {"entrance": "main"}, point(42.3930, -72.5232)),
            feature("a202", {"building": "yes", "name": "Maple Hall"}, self.square(42.3933, -72.5230)),  # its wing
            feature("a204", {"building": "roof", "name": "Bike Shelter"}, self.square(42.3940, -72.5210)),
            feature("a212", {"building": "yes", "name": "Stadium Substation"}, self.square(42.3945, -72.5215)),
            feature("a214", {"building": "yes", "bridge": "yes", "name": "East-West Link"}, self.square(42.3955, -72.5215)),
            feature("a206", {"building": "yes"}, self.square(42.3950, -72.5210)),  # no name
            feature("a208", {"building": "yes", "name": "Town Shop"}, self.square(42.4050, -72.5200)),  # off campus
            feature("a210", {"building": "library", "amenity": "library", "name": "North Library"}, self.square(42.3960, -72.5180)),
        ]

    def test_named_osm_buildings_on_the_grounds_join_the_curated_ones(self) -> None:
        buildings, campuses = self.generated(self.campus_features())
        self.assertEqual([b.id for b in buildings], ["test-u:tow", "test-u:w100", "test-u:w105"])
        maple, library = buildings[1:]
        self.assertEqual((maple.codes, maple.aliases, maple.address), (["MAH"], ["Maple"], "5 Campus Way"))
        self.assertEqual([(e.osm, e.verified) for e in maple.entrances], [("n50", "osm")])
        self.assertEqual((maple.status, library.status), ("mapped", "missing"))
        self.assertEqual((maple.source, maple.checked), ("OpenStreetMap", None))
        self.assertEqual(campuses[0].warnings, [])

    def test_an_unknown_campus_area_leaves_the_curated_buildings_and_warns(self) -> None:
        buildings, campuses = self.generated(self.campus_features(), osm_area="Other University")
        self.assertEqual([b.id for b in buildings], ["test-u:tow"])
        self.assertIn("no OSM area named", campuses[0].warnings[0])

    def test_generated_buildings_reach_the_pack_once_with_their_category(self) -> None:
        self.generated(self.campus_features())
        out = self.work / "generated.sqlite"
        stats = pp.build(self.work / "features.geojsonseq", None, out, "test", "", NOW, campus=self.work / "campus.json")
        self.assertEqual((stats["campus"]["buildings"], stats["campus"]["generated"]), (3, 2))
        self.assertEqual(stats["campus"]["per_campus"], {"test-u": 3})
        db = sqlite3.connect(out)
        self.assertEqual(db.execute("SELECT search FROM entry WHERE name = 'Maple Hall' ORDER BY id").fetchall(),
                         [("maple hall",), ("mah",), ("maple",)])
        weight, area = db.execute("SELECT weight, area FROM entry WHERE name = 'North Library'").fetchone()
        self.assertEqual(weight, 0.6)
        self.assertIn("library", area.split())
        self.assertEqual(db.execute("SELECT count(*) FROM entry_building WHERE building = 'test-u:w100'").fetchone(), (3,))
        db.close()

    def test_entrances_on_the_outline_are_found_and_ranked(self) -> None:
        b = self.resolved()
        self.assertEqual([e.osm for e in b.entrances], ["n11", "n10", "n12"])  # main first, emergency last
        east, west, exit_ = b.entrances
        self.assertTrue(east.routable and not east.connected)
        self.assertTrue(west.routable and west.connected)
        self.assertFalse(exit_.routable)
        self.assertEqual({e.verified for e in b.entrances}, {"osm"})
        self.assertEqual(b.status, "mapped")
        self.assertEqual(b.warnings, [])

    def test_curated_check_upgrades_status_and_exclusion_drops_a_door(self) -> None:
        b = self.resolved(entrances=[
            {"osm": "n10", "kind": "main", "verified": "field", "source": "site visit 2026-12-31", "checked": "2026-12-31"},
            {"osm": "n11", "exclude": True, "reason": "staff only"}])
        self.assertEqual([e.osm for e in b.entrances], ["n10", "n12"])
        self.assertEqual((b.entrances[0].kind, b.entrances[0].verified), ("main", "field"))
        self.assertEqual(b.status, "checked")

    def test_temporary_closure_stops_routing_until_its_date(self) -> None:
        b = self.resolved(entrances=[{"osm": "n10", "closed_until": "2027-05-31", "reason": "construction"}])
        west = next(e for e in b.entrances if e.osm == "n10")
        self.assertFalse(west.routable)
        self.assertEqual(west.note, "closed until 2027-05-31: construction")
        self.assertEqual(b.status, "mapped")  # the east door is still routable
        b = self.resolved(entrances=[{"osm": "n10", "closed_until": "2026-12-30"}])
        self.assertTrue(next(e for e in b.entrances if e.osm == "n10").routable)

    def test_osmium_area_ids_name_the_way_or_relation(self) -> None:
        self.assertEqual([cb.osm_id(i) for i in ("a244393434", "a7", "n5", None)], ["w122196717", "r3", "n5", None])
        self.assertEqual(self.resolved().osm, "w1")

    def test_missing_outline_keeps_curated_position_and_reports(self) -> None:
        b = self.resolved(osm="w999", name="Unknown Hall", codes=["UNK"])
        self.assertEqual(b.entrances, [])
        self.assertEqual(b.status, "missing")
        self.assertTrue(any("not found" in w for w in b.warnings))
        self.assertEqual((b.lat, b.lon), (42.3900, -72.5200))

    def test_outline_far_from_curated_position_is_ignored(self) -> None:
        b = self.resolved(lat=42.4100, lon=-72.5200)
        self.assertEqual(b.entrances, [])
        self.assertTrue(any("ignored" in w for w in b.warnings))

    def test_config_rejects_foreign_ids_duplicates_and_unsourced_checks(self) -> None:
        with self.assertRaises(ValueError):
            cb.load_config(campus_file(self.work, id="other:tow"))
        with self.assertRaises(ValueError):
            cb.load_config(campus_file(self.work, entrances=[{"osm": "n10", "verified": "field"}]))
        path = self.work / "dup.json"
        b = {"id": "u:a", "name": "A", "lat": 0, "lon": 0}
        path.write_text(json.dumps({"campuses": [{"id": "u", "name": "U", "buildings": [b, b]}]}), encoding="utf-8")
        with self.assertRaises(ValueError):
            cb.load_config(path)
        self.assertEqual(cb.load_config(self.work / "none.json"), [])

    def test_places_pack_writes_one_building_entry_with_codes_and_entrances(self) -> None:
        out = self.work / "places.sqlite"
        stats = pp.build(self.work / "features.geojsonseq", None, out, "pvta", "", NOW,
                         campus=campus_file(self.work))
        db = sqlite3.connect(out)
        self.assertEqual(db.execute("SELECT value FROM meta WHERE key = 'campus_schema'").fetchone(), ("1",))
        self.assertEqual(db.execute("SELECT value FROM meta WHERE key = 'campus_crowd'").fetchone(), ("1",))
        rows = db.execute("""SELECT e.search, b.building FROM entry e LEFT JOIN entry_building b ON b.entry = e.id
                             WHERE e.name = 'Research Tower' ORDER BY e.id""").fetchall()
        mapped = sorted(search for search, building in rows if building == "test-u:tow")
        self.assertEqual(mapped, ["research tower", "the research tower", "the tower", "tow"])
        self.assertEqual([r for r in rows if r[1] is None], [("research tower", None)])  # the far campus
        self.assertEqual(db.execute("SELECT id, codes, status FROM building").fetchall(),
                         [("test-u:tow", "TOW", "mapped")])
        self.assertEqual(db.execute("SELECT osm, routable, connected FROM entrance ORDER BY seq").fetchall(),
                         [("n11", 1, 0), ("n10", 1, 1), ("n12", 0, 0)])
        detail, area = db.execute("SELECT detail, area FROM entry WHERE search = 'tow'").fetchone()
        self.assertEqual(detail, "1 Campus Way")
        self.assertIn("test university", area)
        self.assertEqual(stats["campus"]["folded_osm_entries"], 3)  # outline w1, node n30, outline w31
        # The FTS index finds the code.
        self.assertEqual(db.execute("SELECT count(*) FROM entry_fts WHERE entry_fts MATCH 'tow'").fetchone(), (1,))
        db.close()

    def test_door_ids_and_crowd_verdict(self) -> None:
        b = self.resolved(entrances=[{"lat": 42.39001, "lon": -72.51990, "kind": "yes", "verified": "desk",
                                      "source": "campus map", "checked": "2026-12-31"}])
        self.assertIn("c:42390010:-72519900", [e.door_id for e in b.entrances])
        self.assertEqual(b.status, "checked")
        b = self.resolved()
        self.assertEqual(b.status, "mapped")
        tallies = [{"building": "test-u:tow", "entrance": "n10", "status": "crowd"},
                   {"building": "test-u:tow", "entrance": "n11", "status": "disputed"},
                   {"building": "test-u:tow", "entrance": "n12", "status": "open"},
                   {"building": "other:x", "entrance": "n10", "status": "crowd"}]
        self.assertEqual(cb.apply_crowd([b], tallies), 2)
        self.assertEqual({e.osm: e.crowd for e in b.entrances}, {"n11": "disputed", "n10": "crowd", "n12": None})
        self.assertEqual(b.status, "checked")  # a routable door confirmed by riders
        # A broken or missing answer is skipped, never fails the build.
        (self.work / "bad.json").write_text("<html>", encoding="utf-8")
        self.assertEqual(cb.load_crowd([self.work / "bad.json", self.work / "missing.json"]), [])

    def test_places_pack_writes_crowd_column(self) -> None:
        answer = self.work / "crowd.json"
        answer.write_text(json.dumps({"campus": "test-u", "entrances": [
            {"building": "test-u:tow", "entrance": "n10", "status": "crowd", "yes": 6, "no": 0, "other": 0}]}),
            encoding="utf-8")
        out = self.work / "crowd.sqlite"
        stats = pp.build(self.work / "features.geojsonseq", None, out, "pvta", "", NOW,
                         campus=campus_file(self.work), campus_crowd=[answer, self.work / "missing.json"])
        db = sqlite3.connect(out)
        self.assertEqual(db.execute("SELECT osm, crowd FROM entrance ORDER BY seq").fetchall(),
                         [("n11", None), ("n10", "crowd"), ("n12", None)])
        self.assertEqual(db.execute("SELECT status FROM building").fetchone(), ("checked",))
        self.assertEqual(stats["campus"]["crowd_verdicts"], 1)
        db.close()

    def test_access_is_its_own_fact_and_staff_doors_are_not_routed_to(self) -> None:
        plan = {"verified": "desk", "source": "https://example.edu/map", "checked": "2026-12-31"}
        b = self.resolved(entrances=[{"osm": "n10", "access": "keycard", **plan},
                                     {"osm": "n11", "access": "staff", **plan}])
        doors = {e.osm: (e.access, e.verified, e.routable) for e in b.entrances}
        self.assertEqual(doors, {"n10": ("keycard", "desk", True), "n11": ("staff", "desk", False),
                                 "n12": (None, "osm", False)})
        # A rider's yes confirms the door, never who may open it.
        cb.apply_crowd([b], [{"building": "test-u:tow", "entrance": "n10", "status": "crowd"}])
        self.assertEqual(next((e.crowd, e.access) for e in b.entrances if e.osm == "n10"), ("crowd", "keycard"))
        with self.assertRaises(ValueError):
            cb.load_config(campus_file(self.work, entrances=[{"osm": "n10", "access": "card", "source": "s"}]))
        with self.assertRaises(ValueError):
            cb.load_config(campus_file(self.work, entrances=[{"osm": "n10", "access": "keycard"}]))

    def test_places_pack_writes_access_column(self) -> None:
        out = self.work / "access.sqlite"
        pp.build(self.work / "features.geojsonseq", None, out, "pvta", "", NOW, campus=campus_file(
            self.work, entrances=[{"osm": "n10", "access": "keycard", "source": "https://example.edu/map"}]))
        db = sqlite3.connect(out)
        self.assertEqual(db.execute("SELECT value FROM meta WHERE key = 'campus_access'").fetchone(), ("1",))
        self.assertEqual(db.execute("SELECT osm, crowd, access FROM entrance ORDER BY seq").fetchall(),
                         [("n11", None, None), ("n10", None, "keycard"), ("n12", None, None)])
        db.close()

    def test_pack_without_campus_file_has_no_campus_tables(self) -> None:
        out = self.work / "plain.sqlite"
        pp.build(self.work / "features.geojsonseq", None, out, "pvta", "", NOW)
        db = sqlite3.connect(out)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertNotIn("building", tables)
        self.assertEqual(db.execute("SELECT count(*) FROM entry WHERE name = 'Research Tower'").fetchone(), (6,))  # names + aliases
        db.close()

    def test_repository_campus_files_load(self) -> None:
        root = Path(__file__).resolve().parent.parent / "config" / "campus"
        for path in sorted(root.glob("*.json")):
            buildings = cb.load_config(path)
            campuses = cb.load_campuses(path)
            self.assertTrue(buildings or campuses, path)
            for campus in campuses:
                self.assertRegex(campus.id, r"^[a-z0-9-]{1,40}$")  # the backend's campus pattern
            for b in buildings:
                self.assertTrue(b.source and b.checked, b.id)
                for item in b.curated:  # typos would be ignored silently
                    self.assertLessEqual(set(item), {"osm", "lat", "lon", "kind", "verified", "name", "level", "wheelchair",
                                                     "source", "checked", "routable", "closed_until", "reason", "exclude",
                                                     "access", "remark"}, b.id)


if __name__ == "__main__":
    unittest.main()
