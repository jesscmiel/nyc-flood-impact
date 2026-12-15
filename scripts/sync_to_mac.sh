#!/usr/bin/env bash
# Package lightweight, dashboard-ready NYC flood artifacts for MacBook sync.
# Excludes raw multi-GB sfincs_map.nc and data/source/.
#
# Usage:
#   scripts/sync_to_mac.sh --pack-tar outputs/nyc_flood_portable_bundle.tar.gz
#   scripts/sync_to_mac.sh --push-mac macbook-tailscale
#   scripts/sync_to_mac.sh --stage-only
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

STAGE_DIR="${SYNC_STAGE_DIR:-$ROOT/outputs/portable_stage}"
PACK_TAR=""
PUSH_HOST=""
STAGE_ONLY=0
REMOTE_PATH="${SYNC_REMOTE_PATH:-~/nyc-flood-impact-portable}"

usage() {
  cat <<'EOF'
Usage: scripts/sync_to_mac.sh [--pack-tar PATH] [--push-mac HOST] [--stage-only]

Packages dashboard-ready artifacts only (no sfincs_map.nc, no data/source/):
  outputs/cogs/*.tif
  outputs/pmtiles/*.pmtiles  (also mirrored under outputs/tiles/)
  outputs/benchmarks/*.{json,md}
  outputs/validation/*.{json,gpkg,geojson}
  data/exposure/*.gpkg  data/validation/*.gpkg  data/static/*.nc  (when present)

Options:
  --pack-tar PATH   Write tar.gz + companion bundle_manifest.json (SHA-256)
  --push-mac HOST   rsync -avz --progress staged tree to HOST:REMOTE_PATH
  --stage-only      Only refresh the staging directory
  -h, --help        Show this help
EOF
}

die() { echo "ERROR: $*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --pack-tar) PACK_TAR="${2:-}"; shift 2 ;;
    --push-mac) PUSH_HOST="${2:-}"; shift 2 ;;
    --stage-only) STAGE_ONLY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown arg: $1" ;;
  esac
done

if [[ -z "$PACK_TAR" && -z "$PUSH_HOST" && "$STAGE_ONLY" -eq 0 ]]; then
  usage
  die "specify --pack-tar, --push-mac, and/or --stage-only"
fi

stage_file() {
  local src="$1" dest="$2"
  if [[ -f "$src" ]]; then
    mkdir -p "$(dirname "$dest")"
    # idempotent copy (preserve mtime)
    cp -u "$src" "$dest" 2>/dev/null || cp "$src" "$dest"
  fi
}

echo "==> Staging portable artifacts into $STAGE_DIR"
rm -rf "$STAGE_DIR"
mkdir -p \
  "$STAGE_DIR/outputs/cogs" \
  "$STAGE_DIR/outputs/pmtiles" \
  "$STAGE_DIR/outputs/tiles" \
  "$STAGE_DIR/outputs/benchmarks" \
  "$STAGE_DIR/outputs/validation" \
  "$STAGE_DIR/data/exposure" \
  "$STAGE_DIR/data/validation" \
  "$STAGE_DIR/data/static" \
  "$STAGE_DIR/docs"

# COGs — ensemble exports + optional canonical aliases
shopt -s nullglob
for f in \
  outputs/sfincs_gpu_ensemble/cogs/hmax_p*.tif \
  outputs/sfincs_gpu_ensemble/hmax_p*.tif \
  outputs/cogs/*.tif
do
  [[ -f "$f" ]] || continue
  base="$(basename "$f")"
  # Prefer *_cog naming in the portable tree when missing the suffix.
  if [[ "$base" == hmax_p*.tif && "$base" != *_cog.tif ]]; then
    stem="${base%.tif}"
    stage_file "$f" "$STAGE_DIR/outputs/cogs/${stem}_cog.tif"
  fi
  stage_file "$f" "$STAGE_DIR/outputs/cogs/$base"
done

# PMTiles
for f in \
  outputs/sfincs_gpu_ensemble/vector/*.pmtiles \
  outputs/pmtiles/*.pmtiles \
  outputs/tiles/*.pmtiles
do
  [[ -f "$f" ]] || continue
  base="$(basename "$f")"
  stage_file "$f" "$STAGE_DIR/outputs/pmtiles/$base"
  stage_file "$f" "$STAGE_DIR/outputs/tiles/$base"
done

# Benchmarks + log audit
for f in outputs/benchmarks/*.{json,md}; do
  [[ -f "$f" ]] || continue
  stage_file "$f" "$STAGE_DIR/outputs/benchmarks/$(basename "$f")"
done

# Validation reports (lightweight only)
for f in outputs/validation/*.{json,gpkg,geojson} outputs/validation/*.json; do
  [[ -f "$f" ]] || continue
  case "$f" in
    *.png|*.nc) continue ;;
  esac
  stage_file "$f" "$STAGE_DIR/outputs/validation/$(basename "$f")"
done

# Staged exposure / validation / static (may be absent on workstation)
for f in data/exposure/*.gpkg data/validation/*.gpkg data/static/*.nc data/static/*.gpkg; do
  [[ -f "$f" ]] || continue
  rel="${f#./}"
  stage_file "$f" "$STAGE_DIR/$rel"
done

# Docs for offline Mac launch
stage_file docs/SFINCS_LOCAL_PIPELINE.md "$STAGE_DIR/docs/SFINCS_LOCAL_PIPELINE.md"

# Explicitly ensure we never staged forbidden payloads
find "$STAGE_DIR" -name 'sfincs_map.nc' -delete 2>/dev/null || true
find "$STAGE_DIR" -path '*/data/source/*' -delete 2>/dev/null || true
rm -rf "$STAGE_DIR/data/source" 2>/dev/null || true

FILE_COUNT="$(find "$STAGE_DIR" -type f | wc -l | tr -d ' ')"
echo "==> Staged $FILE_COUNT files"

write_manifest() {
  local root="$1"
  local manifest="$2"
  python3 - "$root" "$manifest" <<'PY'
import hashlib, json, sys
from pathlib import Path
root = Path(sys.argv[1])
manifest = Path(sys.argv[2])
entries = []
for path in sorted(root.rglob("*")):
    if not path.is_file():
        continue
    rel = path.relative_to(root).as_posix()
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    entries.append({"path": rel, "sha256": h.hexdigest(), "bytes": path.stat().st_size})
payload = {
    "files": entries,
    "file_count": len(entries),
    "total_bytes": sum(e["bytes"] for e in entries),
    "excludes": ["sfincs_map.nc", "data/source/", "*.zarr"],
    "comment": "Research Screening — Not Official NWS Guidance",
}
manifest.write_text(json.dumps(payload, indent=2))
print(f"manifest {manifest} files={len(entries)} bytes={payload['total_bytes']}")
PY
}

validate_manifest() {
  local root="$1"
  local manifest="$2"
  python3 - "$root" "$manifest" <<'PY'
import hashlib, json, sys
from pathlib import Path
root = Path(sys.argv[1])
manifest = json.loads(Path(sys.argv[2]).read_text())
errors = []
for entry in manifest["files"]:
    path = root / entry["path"]
    if not path.is_file():
        errors.append(f"missing {entry['path']}")
        continue
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    if h.hexdigest() != entry["sha256"]:
        errors.append(f"sha mismatch {entry['path']}")
if errors:
    print("MANIFEST_INVALID:")
    print("\n".join(errors))
    sys.exit(2)
print(f"MANIFEST_OK files={manifest['file_count']}")
PY
}

if [[ -n "$PACK_TAR" ]]; then
  mkdir -p "$(dirname "$PACK_TAR")"
  MANIFEST_IN_STAGE="$STAGE_DIR/bundle_manifest.json"
  write_manifest "$STAGE_DIR" "$MANIFEST_IN_STAGE"
  validate_manifest "$STAGE_DIR" "$MANIFEST_IN_STAGE"
  # Place a copy of the manifest next to the tarball as well.
  OUT_MANIFEST="${PACK_TAR%.tar.gz}_manifest.json"
  if [[ "$OUT_MANIFEST" == "$PACK_TAR" ]]; then
    OUT_MANIFEST="${PACK_TAR}.manifest.json"
  fi
  # Prefer the requested companion name bundle_manifest.json beside the archive.
  SIDE_MANIFEST="$(dirname "$PACK_TAR")/bundle_manifest.json"
  cp "$MANIFEST_IN_STAGE" "$SIDE_MANIFEST"
  cp "$MANIFEST_IN_STAGE" "$OUT_MANIFEST"
  echo "==> Writing $PACK_TAR"
  tar -C "$STAGE_DIR" -czf "$PACK_TAR" .
  # Validate by extracting to a temp dir and re-checking hashes
  TMP_EXTRACT="$(mktemp -d)"
  tar -xzf "$PACK_TAR" -C "$TMP_EXTRACT"
  validate_manifest "$TMP_EXTRACT" "$TMP_EXTRACT/bundle_manifest.json"
  rm -rf "$TMP_EXTRACT"
  echo "==> Pack complete: $PACK_TAR"
  ls -lh "$PACK_TAR" "$SIDE_MANIFEST"
fi

if [[ -n "$PUSH_HOST" ]]; then
  echo "==> rsync → ${PUSH_HOST}:${REMOTE_PATH}"
  rsync -avz --progress --delete \
    --exclude 'sfincs_map.nc' \
    --exclude 'data/source/' \
    "$STAGE_DIR"/ "${PUSH_HOST}:${REMOTE_PATH}/"
  echo "==> Push complete"
fi

if [[ "$STAGE_ONLY" -eq 1 ]]; then
  write_manifest "$STAGE_DIR" "$STAGE_DIR/bundle_manifest.json"
  validate_manifest "$STAGE_DIR" "$STAGE_DIR/bundle_manifest.json"
  echo "==> Stage-only complete at $STAGE_DIR"
fi

echo "DONE"
