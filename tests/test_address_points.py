import io
import json
import re
import tempfile
import unittest
import urllib.parse
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import address_points as ap

ROOT = Path(__file__).resolve().parent.parent
BOX = [-72.6, 42.3, -72.4, 42.5]


def massgis(oid: int, number: str, street: str, x: float, y: float, postcode: str = "01002") -> dict:
    return {"attributes": {"OBJECTID": oid, "FULL_NUMBER_STANDARDIZED": number, "STREET_NAME": street,
                           "POSTCODE": postcode}, "geometry": {"x": x, "y": y}}


class FakeService:
    """Answers id and id-range queries the way an ArcGIS layer does."""

    def __init__(self, features: list[dict], drop: int | None = None) -> None:
        self.features, self.drop, self.urls = features, drop, []

    def __call__(self, url: str) -> dict:
        self.urls.append(url)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        if query.get("returnIdsOnly") == ["true"]:
            return {"objectIdFieldName": "OBJECTID", "objectIds": [f["attributes"]["OBJECTID"] for f in self.features]}
        first, last = (int(v) for v in re.findall(r"OBJECTID [<>]= (\d+)", query["where"][0]))
        return {"features": [f for f in self.features if first <= f["attributes"]["OBJECTID"] <= last
                             and f["attributes"]["OBJECTID"] != self.drop]}


class AddressPointsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = Path(tempfile.mkdtemp())

    def test_street_names_spell_out_directions_and_types(self) -> None:
        self.assertEqual(ap.street_name("N PLEASANT ST"), "North Pleasant Street")
        self.assertEqual(ap.street_name("W 700 S"), "West 700 South")
        self.assertEqual(ap.street_name("KELLOGG AVENUE"), "Kellogg Avenue")
        self.assertEqual(ap.street_name("ST GEORGE BLVD"), "St George Boulevard")  # only a trailing type
        self.assertEqual(ap.street_name("O'BRIEN WAY"), "O'Brien Way")
        self.assertEqual(ap.street_name("1ST AVE"), "1st Avenue")
        self.assertEqual(ap.street_name("N"), "N")  # a lone letter is a name, not a direction
        self.assertEqual(ap.street_name(""), "")

    def test_records_of_both_sources(self) -> None:
        self.assertEqual(ap.massgis_record({"FULL_NUMBER_STANDARDIZED": "101", "STREET_NAME": "N PLEASANT ST",
                                            "POSTCODE": "01002-1234"}), ("101", "North Pleasant Street", "01002"))
        self.assertIsNone(ap.massgis_record({"FULL_NUMBER_STANDARDIZED": "0", "STREET_NAME": "MAIN ST"}))
        self.assertIsNone(ap.massgis_record({"FULL_NUMBER_STANDARDIZED": "5", "STREET_NAME": None}))
        self.assertEqual(ap.ugrc_record({"AddNum": "981", "AddNumSuffix": "", "PrefixDir": "W", "StreetName": "100",
                                         "StreetType": "", "SuffixDir": "S", "ZipCode": "84104"}),
                         ("981", "West 100 South", "84104"))
        self.assertEqual(ap.ugrc_record({"AddNum": "12", "AddNumSuffix": "B", "PrefixDir": "", "StreetName": "MAIN",
                                         "StreetType": "ST", "SuffixDir": None, "ZipCode": None}),
                         ("12B", "Main Street", None))
        self.assertIsNone(ap.ugrc_record({"AddNum": "", "StreetName": "MAIN"}))

    def test_madison_records_have_integers_and_mixed_case(self) -> None:
        self.assertEqual(ap.madison_record({"HouseNbr": 7718, "StreetDir": "", "StreetName": "Gray Fox",
                                            "StreetType": "Trl", "ZipCode": 53717}), ("7718", "Gray Fox Trail", "53717"))
        self.assertEqual(ap.madison_record({"HouseNbr": 2, "StreetDir": "S", "StreetName": "McKenna",
                                            "StreetType": "Blvd", "ZipCode": None}), ("2", "South McKenna Boulevard", None))
        self.assertIsNone(ap.madison_record({"HouseNbr": 0, "StreetName": "Main", "StreetType": "St"}))
        self.assertIsNone(ap.madison_record({"HouseNbr": 5, "StreetName": None}))

    def test_queries_ask_for_ids_then_id_ranges_and_filter_the_box_only_when_asked(self) -> None:
        def params(url: str) -> dict:
            return urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        ids = params(ap.ids_url("https://x.test/MapServer/0/", "CountyID = '49035'"))
        self.assertEqual((ids["where"], ids["returnIdsOnly"]), (["CountyID = '49035'"], ["true"]))
        self.assertNotIn("geometry", ids)
        page = params(ap.page_url("https://x.test/0", "CountyID = '49035'", "A,B", 42, 99))
        self.assertEqual(page["where"], ["(CountyID = '49035') AND OBJECTID >= 42 AND OBJECTID <= 99"])
        self.assertEqual((page["outFields"], page["outSR"], page["resultRecordCount"]),
                         (["OBJECTID,A,B"], ["4326"], [str(ap.PAGE)]))
        boxed = params(ap.page_url("https://x.test/0", "1=1", "A", 1, 2, BOX))
        self.assertEqual((boxed["geometry"], boxed["inSR"]), (["-72.6,42.3,-72.4,42.5"], ["4326"]))
        self.assertTrue(ap.ids_url("https://x.test/0/", "1=1").startswith("https://x.test/0/query?"))

    def test_fetch_pages_clips_merges_units_and_writes_osm_tags(self) -> None:
        features = [
            massgis(1, "101", "N PLEASANT ST", -72.5195, 42.3778),
            massgis(2, "101", "N PLEASANT ST", -72.519500001, 42.377800001),  # unit B of the same building
            massgis(3, "7", "MAIN ST", -73.0, 42.4),  # outside the box
            massgis(5, "0", "MAIN ST", -72.5, 42.4),  # no number
            massgis(8, "9", "ELM ST", -72.5, 42.4, postcode=""),
        ]
        service = FakeService(features)
        out = self.work / "points.geojsonseq"
        with patch.object(ap, "PAGE", 2):
            stats = ap.fetch({"source": "massgis", "service": "https://x.test/0", "bbox_filter": True}, BOX, out,
                             service, workers=2)
        self.assertEqual(stats, {"source": "massgis", "ids": 5, "pages": 3, "points": 2, "skipped": 2})
        self.assertTrue(all("geometry=" in url for url in service.urls))
        self.assertEqual(sorted(re.findall(r"OBJECTID\+%3E%3D\+(\d+)", " ".join(service.urls))), ["1", "3", "8"])
        lines = out.read_text(encoding="utf-8").split("\n")
        written = [json.loads(line.lstrip("\x1e")) for line in lines if line]
        self.assertTrue(all(line.startswith("\x1e") for line in lines if line))
        self.assertEqual([f["properties"] for f in written], [
            {"addr:housenumber": "101", "addr:street": "North Pleasant Street", "addr:postcode": "01002"},
            {"addr:housenumber": "9", "addr:street": "Elm Street"}])
        self.assertEqual(written[0]["geometry"], {"type": "Point", "coordinates": [-72.5195, 42.3778]})

    def test_fetch_fails_when_a_page_comes_back_short(self) -> None:
        service = FakeService([massgis(1, "1", "A ST", -72.5, 42.4), massgis(2, "2", "A ST", -72.5, 42.4)], drop=2)
        with self.assertRaisesRegex(RuntimeError, "1 features for the 2 ids 1..2"):
            ap.fetch({"source": "massgis", "service": "https://x.test/0"}, BOX, self.work / "p.geojsonseq", service)

    def test_fetch_runs_each_where_clause_and_refuses_a_capped_id_list(self) -> None:
        service = FakeService([massgis(1, "1", "A ST", -72.5, 42.4), massgis(2, "2", "B ST", -72.5, 42.41)])
        out = self.work / "p.geojsonseq"
        stats = ap.fetch({"source": "massgis", "service": "https://x.test/0", "where": ["A = 1", "A = 2"]}, BOX, out,
                         service)
        self.assertEqual((stats["ids"], stats["pages"]), (4, 2))  # the fake ignores `where`: both see both ids
        wheres = [urllib.parse.parse_qs(urllib.parse.urlparse(u).query)["where"][0] for u in service.urls]
        self.assertEqual(sorted(w for w in wheres if "OBJECTID" not in w), ["A = 1", "A = 2"])
        with patch.object(ap, "ID_LIMIT", 2), self.assertRaisesRegex(RuntimeError, "split the where clause"):
            ap.fetch({"source": "massgis", "service": "https://x.test/0"}, BOX, out, service)

    def test_cli_writes_an_empty_file_for_an_agency_without_points(self) -> None:
        config = self.work / "routing.json"
        config.write_text(json.dumps({"agencies": [{"id": "x", "bbox": BOX}]}), encoding="utf-8")
        out = self.work / "x.geojsonseq"
        with redirect_stdout(io.StringIO()) as stdout:
            ap.main(["fetch", "--agency", "x", "--config", str(config), "--out", str(out)])
        self.assertEqual(out.read_text(encoding="utf-8"), "")
        self.assertEqual(json.loads(stdout.getvalue()), {"source": None, "points": 0})
        with redirect_stdout(io.StringIO()) as stdout:
            ap.main(["attribution", "--agency", "x", "--config", str(config)])
        self.assertEqual(stdout.getvalue(), "")

    def test_cli_fetches_the_places_area_when_wider(self) -> None:
        config = self.work / "routing.json"
        config.write_text(json.dumps({"agencies": [{"id": "x", "bbox": BOX, "places_bbox": [-73, 42, -72, 43],
                                                    "address_points": {"source": "massgis", "service": "https://x.test/0"}}]}),
                          encoding="utf-8")
        seen = []
        with patch.object(ap, "fetch", lambda c, box, out: seen.append(box) or {"points": 0}), \
                redirect_stdout(io.StringIO()):
            ap.main(["fetch", "--agency", "x", "--config", str(config), "--out", str(self.work / "x.geojsonseq")])
        self.assertEqual(seen, [[-73, 42, -72, 43]])

    def test_routing_config_names_a_known_source_for_each_agency(self) -> None:
        agencies = json.loads((ROOT / "config" / "routing.json").read_text(encoding="utf-8"))["agencies"]
        sources = {a["id"]: a["address_points"]["source"] for a in agencies}
        self.assertEqual(sources, {"pvta": "massgis", "uta": "ugrc", "madison": "madison"})
        for agency in agencies:
            config = agency["address_points"]
            self.assertTrue(config["service"].startswith("https://") and re.search(r"/\d+$", config["service"]))
            self.assertTrue(config.get("bbox_filter") or config.get("where"), agency["id"])  # never the whole state

    def test_every_source_carries_its_terms(self) -> None:
        for name, source in ap.SOURCES.items():
            self.assertIn(source["license"], ("CC-BY-4.0", "LicenseRef-MassGIS-Public-Records",
                                              "LicenseRef-Madison-Open-Data"), name)
            self.assertTrue(source["copyright"].endswith("\n"), name)
        ugrc = ap.SOURCES["ugrc"]["copyright"]
        self.assertIn("https://creativecommons.org/licenses/by/4.0/", ugrc)  # CC BY 4.0: link, changes, disclaimer
        self.assertIn("Changes:", ugrc)
        self.assertIn("without any express or implied warranties", ugrc)
        self.assertIn("MassGIS (Bureau of Geographic Information), Commonwealth of Massachusetts EOTSS",
                      ap.SOURCES["massgis"]["attribution"])  # MassGIS' requested credit line


if __name__ == "__main__":
    unittest.main()
