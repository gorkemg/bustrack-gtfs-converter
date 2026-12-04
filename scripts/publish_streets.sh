#!/usr/bin/env bash
# Publishes a street pack (scripts/streets_pack.py) into an agency release in the safe order: upload the
# content-addressed pack, then replace streets.json, then delete packs streets.json no longer lists.
#
#   publish_streets.sh <release-tag> <agency> <pack.tar.xz> <motis-version> <unpacked-bytes> [osm-timestamp]
#
# Needs GH_TOKEN and REPO (owner/name). The release must exist. feeds.json and the feed files are never touched.
set -euo pipefail

release=$1
agency=$2
pack=$3
motis_version=$4
unpacked=$5
osm_timestamp=${6:-}
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

python3 "$here/streets_pack.py" describe --agency "$agency" --pack "$pack" \
  --base-url "https://github.com/${REPO}/releases/download/${release}" \
  --motis-version "$motis_version" --unpacked-size "$unpacked" --osm-timestamp "$osm_timestamp" \
  --out-dir "$work" | tee "$work/result"
name=$(sed -n 's/^asset=//p' "$work/result")

gh release upload "$release" "$work/$name" --repo "$REPO" --clobber
gh release upload "$release" "$work/streets.json" --repo "$REPO" --clobber

gh release view "$release" --repo "$REPO" --json assets --jq '.assets[].name' > "$work/names"
python3 "$here/streets_pack.py" prune --manifest "$work/streets.json" --assets "$work/names" > "$work/stale"
while read -r stale_name; do
  [ -n "$stale_name" ] && gh release delete-asset "$release" "$stale_name" --repo "$REPO" --yes
done < "$work/stale"
echo "streets.json of ${release} updated (${name})."
