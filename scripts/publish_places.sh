#!/usr/bin/env bash
# Publishes a places pack (scripts/places_pack.py) into an agency release in the safe order: upload the
# content-addressed pack, then replace places.json, then delete packs places.json no longer lists.
#
#   publish_places.sh <release-tag> <agency> <pack.tar.xz> <unpacked-bytes> [osm-timestamp] [address-source]
#
# Needs GH_TOKEN and REPO (owner/name). The release must exist. feeds.json and the feed files are never touched.
set -euo pipefail

release=$1
agency=$2
pack=$3
unpacked=$4
osm_timestamp=${5:-}
address_source=${6:-}
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

python3 "$here/places_pack.py" describe --agency "$agency" --pack "$pack" \
  --base-url "https://github.com/${REPO}/releases/download/${release}" \
  --unpacked-size "$unpacked" --osm-timestamp "$osm_timestamp" --address-source "$address_source" \
  --out-dir "$work" | tee "$work/result"
name=$(sed -n 's/^asset=//p' "$work/result")

gh release upload "$release" "$work/$name" --repo "$REPO" --clobber
gh release upload "$release" "$work/places.json" --repo "$REPO" --clobber

gh release view "$release" --repo "$REPO" --json assets --jq '.assets[].name' > "$work/names"
python3 "$here/places_pack.py" prune --manifest "$work/places.json" --assets "$work/names" > "$work/stale"
while read -r stale_name; do
  [ -n "$stale_name" ] && gh release delete-asset "$release" "$stale_name" --repo "$REPO" --yes
done < "$work/stale"
echo "places.json of ${release} updated (${name})."
