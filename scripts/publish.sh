#!/bin/bash
# Publish a new version: tag, push to origin (StudioProLLC) + the public
# Marketplace mirror (Th30wl), and cut a GitHub release on BOTH so the
# Home Assistant Marketplace sees the update (Settings > Updates).
#
# Usage: ./scripts/publish.sh 0.3.0
#
# Prereq: bump "version" in custom_components/ankermake/manifest.json first.
set -euo pipefail
cd "$(dirname "$0")/.."

VER="${1:?usage: publish.sh <version> (e.g. 0.3.0)}"
TAG="v$VER"

git tag -f "$TAG"
git push origin main "$TAG" --force
git push public main "$TAG" --force || echo "warn: mirror push failed"

gh release create "$TAG" --title "$TAG" --generate-notes --target main \
  || gh release edit "$TAG" --title "$TAG" || true
gh release create "$TAG" --repo Th30wl/ankermake-ha --title "$TAG" \
  --generate-notes --target main || true

echo
echo "Published $TAG."
echo "In HA: Settings > Updates > AnkerMake M5 > Install, then restart."