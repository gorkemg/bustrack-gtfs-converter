from __future__ import annotations

import copy
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from scripts import motis_build


class MotisBuildTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = motis_build.load_routing_config()

    def test_repository_routing_config_covers_converter_agencies(self) -> None:
        agencies = json.loads((motis_build.REPO_ROOT / "config" / "agencies.json").read_text(encoding="utf-8"))
        self.assertEqual(
            sorted(entry["id"] for entry in agencies),
            sorted(agency["id"] for agency in self.config["agencies"]),
        )

    def test_agencies_outside_the_shared_dataset_get_clips_but_no_server_data(self) -> None:
        self.assertEqual([a["id"] for a in motis_build.server_agencies(self.config)], ["pvta", "uta"])
        self.assertNotIn("madison", motis_build.render_motis_config(self.config))
        info = motis_build.build_info(self.config, {}, "beta", datetime(2026, 12, 31, tzinfo=timezone.utc))
        self.assertEqual(info["agencies"], ["pvta", "uta"])
        self.assertNotIn("madison", info["smoke_trips"])
        self.assertTrue(any("madison-clip" in command[-1] for command in motis_build.osm_clip_commands(self.config)))
        workflow = (motis_build.REPO_ROOT / ".github" / "workflows" / "motis-data.yml").read_text(encoding="utf-8")
        self.assertIn("motis_build.py server-clips", workflow)
        self.assertNotIn("osmium merge --overwrite osm/*-clip.osm.pbf", workflow)
        broken = copy.deepcopy(self.config)
        broken["agencies"][0]["shared_dataset"] = "no"
        with self.assertRaises(ValueError):
            motis_build.validate_routing_config(broken)

    def test_agency_outside_the_shared_dataset_gets_its_own(self) -> None:
        self.assertEqual([a["id"] for a in motis_build.own_dataset_agencies(self.config)], ["madison"])
        rendered = motis_build.render_motis_config(self.config, "madison-clip.osm.pbf", "madison")
        self.assertIn('osm: "madison-clip.osm.pbf"', rendered)
        self.assertIn('path: "madison.gtfs.zip"', rendered)
        self.assertNotIn("pvta", rendered)
        self.assertIn("\ngeocoding: false\nreverse_geocoding: false\n", rendered)
        self.assertIn("\ngeocoding: true\nreverse_geocoding: true\n", motis_build.render_motis_config(self.config))
        info = motis_build.build_info(self.config, {}, "beta", datetime(2026, 12, 31, tzinfo=timezone.utc), "madison")
        self.assertEqual(info["agencies"], ["madison"])
        self.assertEqual(list(info["smoke_trips"]), ["madison"])
        with self.assertRaises(ValueError):
            motis_build.dataset_agencies(self.config, "pvta")

    def test_every_agency_needs_a_smoke_trip(self) -> None:
        broken = copy.deepcopy(self.config)
        del broken["agencies"][-1]["smoke_trip"]
        with self.assertRaises(ValueError):
            motis_build.validate_routing_config(broken)

    def test_gtfs_asset_picks_the_current_variant_feed(self) -> None:
        def feed(channel, plain, variant=None):
            entry = {"channel": channel, "assets": {"gtfs": {"name": plain}}}
            if variant:
                entry["variants"] = [{"requires": ["rail"], "assets": {"gtfs": {"name": variant}}}]
            return entry
        manifest = {"feeds": [
            feed("previous", "pvta-a.gtfs.zip", "pvta-a-rail.gtfs.zip"),
            feed("current", "pvta-b.gtfs.zip", "pvta-b-rail.gtfs.zip"),
            feed("next", "pvta-c.gtfs.zip", "pvta-c-rail.gtfs.zip"),
        ]}
        self.assertEqual(motis_build.gtfs_asset_name(manifest, ["rail"]), "pvta-b-rail.gtfs.zip")
        self.assertIsNone(motis_build.gtfs_asset_name(manifest, []))
        self.assertIsNone(motis_build.gtfs_asset_name(manifest, ["ferry"]))
        self.assertIsNone(motis_build.gtfs_asset_name({"feeds": [feed("current", "pvta-b.gtfs.zip")]}, ["rail"]))
        unsafe = {"feeds": [feed("current", "x.gtfs.zip", "../evil.gtfs.zip")]}
        self.assertIsNone(motis_build.gtfs_asset_name(unsafe, ["rail"]))

    def test_repository_routes_pvta_on_the_rail_variant(self) -> None:
        config = motis_build.load_routing_config(motis_build.ROUTING_CONFIG_PATH)
        agencies = {agency["id"]: agency for agency in config["agencies"]}
        self.assertEqual(agencies["pvta"].get("gtfs_variant"), ["rail"])
        self.assertNotIn("gtfs_variant", agencies["uta"])

    def test_validate_rejects_bad_bbox_and_http(self) -> None:
        broken = copy.deepcopy(self.config)
        broken["agencies"][0]["bbox"] = [1, 2, 0, 3]
        with self.assertRaises(ValueError):
            motis_build.validate_routing_config(broken)
        broken = copy.deepcopy(self.config)
        broken["agencies"][0]["realtime"] = ["http://insecure.example"]
        with self.assertRaises(ValueError):
            motis_build.validate_routing_config(broken)
        broken = copy.deepcopy(self.config)
        broken["agencies"].append(copy.deepcopy(broken["agencies"][0]))
        with self.assertRaises(ValueError):
            motis_build.validate_routing_config(broken)

    def test_places_bbox_must_contain_bbox(self) -> None:
        broken = copy.deepcopy(self.config)
        broken["agencies"][0]["places_bbox"] = [-72.9, 41.9, -72.2, 42.5]  # inside bbox
        with self.assertRaises(ValueError):
            motis_build.validate_routing_config(broken)

    def test_places_clip_only_where_places_bbox_is_wider(self) -> None:
        commands = motis_build.osm_clip_commands(self.config)
        outputs = [c[-1] for c in commands]
        self.assertEqual(outputs, ["osm/pvta-clip.osm.pbf", "osm/pvta-places.osm.pbf", "osm/uta-clip.osm.pbf",
                                   "osm/madison-clip.osm.pbf"])
        self.assertIn("-73.3997,41.8675,-71.6493,42.6538", commands[1])
        self.assertEqual(commands[1][-3], "osm/pvta-source.osm.pbf")
        wider = copy.deepcopy(self.config)
        wider["agencies"][0]["places_bbox"] = [-74.0, 41.0, -71.0, 43.0]
        self.assertNotEqual(motis_build.osm_cache_key(wider), motis_build.osm_cache_key(self.config))

    def test_render_config_tags_datasets_by_agency(self) -> None:
        rendered = motis_build.render_motis_config(self.config)
        self.assertIn('osm: "merged.osm.pbf"', rendered)
        self.assertIn('    pvta:\n      path: "pvta.gtfs.zip"\n', rendered)
        self.assertIn('    uta:\n      path: "uta.gtfs.zip"\n      rt:\n        - url: "https://apps.rideuta.com/tms/gtfs/TripUpdate"', rendered)
        self.assertNotIn("pvta.gtfs.zip\"\n      rt:", rendered)
        self.assertIn("host: 127.0.0.1", rendered)
        self.assertIn("geocoding: true", rendered)

    def test_osm_clip_commands_use_bbox(self) -> None:
        commands = motis_build.osm_clip_commands(self.config)
        self.assertEqual(commands[0][:2], ["osmium", "extract"])
        self.assertIn("-73.3038,41.8675,-71.7452,42.646", commands[0])
        self.assertEqual(commands[0][-1], "osm/pvta-clip.osm.pbf")

    def test_osm_cache_key_follows_only_what_the_clips_depend_on(self) -> None:
        key = motis_build.osm_cache_key(self.config)
        other = copy.deepcopy(self.config)
        other["agencies"][0]["smoke_trip"] = {"from": [0, 0], "to": [1, 1]}
        other["agencies"][0]["address_points"] = {"source": "massgis"}
        self.assertEqual(motis_build.osm_cache_key(other), key)
        other["agencies"][0]["bbox"] = [-73.0, 41.8675, -71.7452, 42.646]
        self.assertNotEqual(motis_build.osm_cache_key(other), key)

    def test_workflow_keeps_osm_downloads_on_https(self) -> None:
        workflow = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "motis-data.yml").read_text()
        self.assertNotIn("hashFiles('config/routing.json')", workflow[:workflow.index("name: Merge OSM Clips")])
        self.assertEqual(workflow.count("osm-clips-${{ env.OSM_CONFIG }}-"), 3)  # restore, fallback, save
        self.assertNotIn("--location", workflow)  # redirects are resolved hop by hop, upgraded to https
        self.assertIn('url="https://${location#*://}"', workflow)

    def test_next_weekday_morning_skips_weekend(self) -> None:
        friday_evening_utc = datetime(2026, 11, 13, 23, 0, tzinfo=timezone.utc)
        when = motis_build.next_weekday_morning("America/New_York", friday_evening_utc)
        self.assertEqual((when.weekday(), when.hour, when.minute), (0, 8, 0))
        self.assertEqual(when.date().isoformat(), "2026-11-16")

    def test_weekday_mornings_probe_past_holidays_and_weekends(self) -> None:
        # Wednesday before Thanksgiving: Thu (holiday, no UTA service), Fri, Mon.
        wednesday_utc = datetime(2026, 11, 25, 9, 15, tzinfo=timezone.utc)
        mornings = motis_build.weekday_mornings("America/Denver", wednesday_utc)
        self.assertEqual(
            [m.date().isoformat() for m in mornings],
            ["2026-11-26", "2026-11-27", "2026-11-30"],
        )
        self.assertTrue(all(m.hour == 8 and m.minute == 0 for m in mornings))

    def test_plan_url_uses_utc_time(self) -> None:
        when = datetime(2026, 11, 16, 8, 0, tzinfo=motis_build.ZoneInfo("America/Denver"))
        url = motis_build.plan_url("http://127.0.0.1:8080/", [40.7, -111.8], [40.8, -111.9], when)
        self.assertTrue(url.startswith("http://127.0.0.1:8080/api/v6/plan?"))
        self.assertIn("time=2026-11-16T15%3A00%3A00Z", url)
        self.assertIn("fromPlace=40.7%2C-111.8", url)

    def test_smoke_check_requires_tagged_transit_leg(self) -> None:
        walk_only = {"itineraries": [{"legs": [{"mode": "WALK"}]}]}
        self.assertIsNotNone(motis_build.smoke_check(walk_only, "pvta"))
        wrong_tag = {"itineraries": [{"legs": [{"mode": "BUS", "tripId": "20261116_08:00_uta_123"}]}]}
        self.assertIsNotNone(motis_build.smoke_check(wrong_tag, "pvta"))
        good = {"itineraries": [{"legs": [{"mode": "WALK"}, {"mode": "BUS", "tripId": "20261116_08:00_pvta_t1"}]}]}
        self.assertIsNone(motis_build.smoke_check(good, "pvta"))

    def test_build_info_hashes_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "pvta.gtfs.zip"
            path.write_bytes(b"abc")
            info = motis_build.build_info(self.config, {path.name: path}, "beta", datetime(2026, 11, 12, tzinfo=timezone.utc))
        self.assertEqual(info["inputs"]["pvta.gtfs.zip"], "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
        self.assertEqual(info["channel"], "beta")
        self.assertEqual(info["built_at"], "2026-11-12T00:00:00Z")
        self.assertEqual(info["motis_version"], self.config["motis"]["version"])
        first = self.config["agencies"][0]
        self.assertEqual(info["smoke_trips"][first["id"]]["from"], first["smoke_trip"]["from"])


if __name__ == "__main__":
    unittest.main()
