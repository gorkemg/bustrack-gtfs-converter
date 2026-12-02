#!/usr/bin/env bash
# Adds a built feed to the feeds.json of a release (scripts/feeds_manifest.py) and publishes it in the safe order:
# upload the content-addressed files, then replace feeds.json, then delete files the manifest no longer lists.
#
#   publish_manifest.sh <release-tag> <agency> <current|next> <sqlite.zip> <gtfs.zip>
#   publish_manifest.sh <release-tag> <agency> rollback
#
# Needs GH_TOKEN and REPO (owner/name). The release must exist. The fixed {agency}.sqlite.zip and
# {agency}.gtfs.zip assets are never touched here.
set -euo pipefail

release=$1
agency=$2
mode=$3
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

mkdir -p "$work/in" "$work/out"
# Only a missing feeds.json starts a fresh manifest; a failed download must not drop previous/next feeds.
if gh release view "$release" --repo "$REPO" --json assets --jq '.assets[].name' | grep -qx feeds.json; then
  gh release download "$release" --repo "$REPO" --pattern feeds.json --dir "$work/in"
fi

# First staged feed of a release without feeds.json: list the feed that is in service now as current first,
# so the manifest never shows a future feed alone.
if [ "$mode" = next ] && [ ! -s "$work/in/feeds.json" ]; then
  mkdir -p "$work/legacy" "$work/boot"
  gh release download "$release" --repo "$REPO" --pattern "${agency}.sqlite.zip" --pattern "${agency}.gtfs.zip" --dir "$work/legacy"
  python3 "$here/feeds_manifest.py" publish --agency "$agency" --channel current \
    --sqlite "$work/legacy/${agency}.sqlite.zip" --gtfs "$work/legacy/${agency}.gtfs.zip" \
    --base-url "https://github.com/${REPO}/releases/download/${release}" --out-dir "$work/boot" | tee "$work/boot.result"
  for name in $(sed -n 's/^assets=//p' "$work/boot.result"); do
    gh release upload "$release" "$work/boot/$name" --repo "$REPO" --clobber
  done
  cp "$work/boot/feeds.json" "$work/in/feeds.json"
fi

case "$mode" in
  current|next)
    python3 "$here/feeds_manifest.py" publish --agency "$agency" --channel "$mode" --sqlite "$4" --gtfs "$5" \
      --base-url "https://github.com/${REPO}/releases/download/${release}" \
      --manifest "$work/in/feeds.json" --out-dir "$work/out" | tee "$work/result"
    assets=$(sed -n 's/^assets=//p' "$work/result")
    for name in $assets; do
      gh release upload "$release" "$work/out/$name" --repo "$REPO" --clobber
    done
    ;;
  rollback)
    if [ ! -s "$work/in/feeds.json" ]; then
      echo "${release} has no feeds.json; nothing to roll back."
      exit 0
    fi
    python3 "$here/feeds_manifest.py" rollback --manifest "$work/in/feeds.json" --out "$work/out/feeds.json"
    ;;
  *)
    echo "unknown mode: $mode" >&2
    exit 2
    ;;
esac

gh release upload "$release" "$work/out/feeds.json" --repo "$REPO" --clobber

if [ "$mode" != rollback ]; then
  gh release view "$release" --repo "$REPO" --json assets --jq '.assets[].name' > "$work/names"
  python3 "$here/feeds_manifest.py" prune --manifest "$work/out/feeds.json" --assets "$work/names" > "$work/stale"
  while read -r name; do
    [ -n "$name" ] && gh release delete-asset "$release" "$name" --repo "$REPO" --yes
  done < "$work/stale"
fi
echo "feeds.json of ${release} updated (${mode})."
