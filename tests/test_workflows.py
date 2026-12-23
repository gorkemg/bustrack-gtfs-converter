"""Static guards for the publishing pipeline (overview/git-branching-model.md).

`main` is integration only: nothing may publish from it. Publishing code comes from the `production` or `staging`
pointers, which promote.yml fast-forwards (production only by the owner).
"""

import pathlib
import re
import unittest

WORKFLOWS = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows"
PUBLISHING = ("gtfs-sync-release.yml", "gtfs-staging-prerelease.yml", "motis-data.yml", "rollback.yml", "gtfs-promote-next.yml")


def read(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def push_branches(text: str) -> list[str]:
    match = re.search(r"^  push:\n    branches:\n((?:      - .+\n)+)", text, re.M)
    return [line.strip()[2:].strip() for line in match.group(1).splitlines()] if match else []


class PublishingPipelineTest(unittest.TestCase):
    def test_no_publishing_workflow_listens_to_main_pushes(self):
        for name in PUBLISHING:
            self.assertNotIn("main", push_branches(read(name)), name)
        self.assertEqual(push_branches(read("gtfs-sync-release.yml")), ["production"])
        self.assertEqual(push_branches(read("gtfs-staging-prerelease.yml")), ["staging"])
        self.assertFalse((WORKFLOWS / "gtfs-beta-prerelease.yml").exists())

    def test_publishing_checkouts_use_a_pointer(self):
        for name in PUBLISHING:
            text = read(name)
            for block in re.findall(r"uses: actions/checkout@[^\n]+\n((?:        .+\n)+)", text):
                self.assertRegex(block, r"ref: .*(production|SOURCE_REF)", name)

    def test_motis_follows_production_runs(self):
        self.assertIn("branches: [production, main]", read("motis-data.yml"))

    def test_promote_is_fast_forward_only_and_owner_gated(self):
        text = read("promote.yml")
        self.assertIn("environment: ${{ inputs.target }}", text)
        self.assertIn('"$TRIGGERING_ACTOR" != "gorkemg"', text)
        self.assertIn("merge-base --is-ancestor", text)
        self.assertNotIn("--force", text)
        self.assertIn("ssh-key: ${{ secrets.PROMOTE_SSH_KEY }}", text)

    def test_pointer_rollback_is_owner_gated_and_tag_bound(self):
        text = read("rollback-pointer.yml")
        self.assertIn('"$TRIGGERING_ACTOR" != "gorkemg"', text)
        self.assertIn("^prod-[0-9]{8}-[0-9]{4}", text)

    def test_every_feed_publication_updates_the_manifest(self):
        sync = read("gtfs-sync-release.yml")
        self.assertIn('publish_manifest.sh "$AGENCY" "$AGENCY" current', sync)
        self.assertIn('publish_manifest.sh "$AGENCY" "$AGENCY" next', sync)
        self.assertIn('publish_manifest.sh "${AGENCY}-prerelease" "$AGENCY" current', sync)
        promote = read("gtfs-promote-next.yml")
        # The manifest must move to the promoted files before {agency}-next disappears.
        self.assertLess(promote.index('publish_manifest.sh "$agency" "$agency" current'),
                        promote.index('gh release delete "$next"'))
        self.assertIn('publish_manifest.sh "$AGENCY" "$AGENCY" rollback', read("rollback.yml"))

    def test_sync_reads_the_osm_clips_motis_caches(self):
        # A cache entry is found only with the same key prefix and the same path list.
        def osm_cache_blocks(text: str) -> list[tuple[str, str]]:
            return re.findall(r"path: \|\n((?:            osm/.+\n)+)          key: (osm-clips-.+)\n", text)
        motis, sync = osm_cache_blocks(read("motis-data.yml")), osm_cache_blocks(read("gtfs-sync-release.yml"))
        self.assertTrue(motis)
        self.assertEqual(len(sync), 1)
        self.assertIn(sync[0], motis)
        text = read("gtfs-sync-release.yml")
        self.assertIn("actions/cache/restore@", text)
        self.assertNotIn("actions/cache/save@", text.split("Restore OSM Clips")[1].split("Run Converter")[0])
        self.assertIn('args+=(--osm-roads "$OSM_ROADS"', text)

    def test_previous_asset_is_picked_by_exact_name(self):
        # The production release also holds content-addressed *.sqlite.zip copies listed in feeds.json.
        self.assertNotIn('.endswith(".sqlite.zip")', read("gtfs-sync-release.yml"))


if __name__ == "__main__":
    unittest.main()
