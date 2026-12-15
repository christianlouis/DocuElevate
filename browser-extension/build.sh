#!/usr/bin/env bash
# Build the Chrome Web Store upload package: dist/docuelevate-extension-<version>.zip
# Only runtime files go into the zip (no docs, tests or store assets).
set -euo pipefail
cd "$(dirname "$0")"
version=$(python3 -c "import json; print(json.load(open('manifest.json'))['version'])")
mkdir -p dist
out="dist/docuelevate-extension-${version}.zip"
rm -f "$out"
zip -qr "$out" manifest.json _locales icons popup scripts -x '*.DS_Store'
echo "$out"
