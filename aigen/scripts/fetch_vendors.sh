#!/usr/bin/env bash
set -euo pipefail

VENDOR_DIR="$(cd "$(dirname "$0")/../static/vendor" && pwd)"
mkdir -p "$VENDOR_DIR"

echo "Downloading Pico.css v2.1.1 (classless)..."
curl -fsSL "https://cdn.jsdelivr.net/npm/@picocss/pico@2.1.1/css/pico.classless.min.css" \
  -o "$VENDOR_DIR/pico.min.css"

echo "Downloading Chart.js v4 UMD..."
curl -fsSL "https://cdn.jsdelivr.net/npm/chart.js@4/dist/chart.umd.min.js" \
  -o "$VENDOR_DIR/chart.umd.min.js"

echo "Done. Files saved to $VENDOR_DIR"
