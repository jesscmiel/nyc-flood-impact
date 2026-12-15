#!/usr/bin/env python3
"""Serve Decision Desk static assets with Range support for COGs / PMTiles.

Serves:
- figures/product_map.html (legacy Leaflet desk)
- figures/desk/ (MapLibre + Deck.gl build when present)
- figures/product_assets/*.geojson (empty FeatureCollections return 200)
- outputs/sfincs_gpu_ensemble/{cogs,vector}/ via /tiles/...

file:// opens fail browser fetch/CORS for local GeoJSON and show layer errors.
"""

from __future__ import annotations

import argparse
import functools
import http.server
import mimetypes
import socketserver
from pathlib import Path
from urllib.parse import unquote, urlparse

from nyc_flash_flood_case_study.config import FIGURES_DIR, PROJECT_ROOT

EMPTY_FC = b'{"type":"FeatureCollection","features":[]}\n'
EMPTY_PMTILES_HEADER = b"PMTiles\x03"  # minimal magic; clients that probe get a short body


class DeskHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, figures_root: Path, tiles_root: Path, **kwargs):
        self.figures_root = figures_root
        self.tiles_root = tiles_root
        super().__init__(*args, directory=str(figures_root), **kwargs)

    def _send_bytes(self, data: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Expose-Headers", "Accept-Ranges, Content-Length, Content-Range")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _send_file_ranged(self, path: Path, content_type: str) -> None:
        data = path.read_bytes()
        size = len(data)
        range_hdr = self.headers.get("Range")
        if range_hdr and range_hdr.startswith("bytes="):
            spec = range_hdr.split("=", 1)[1].split(",")[0].strip()
            start_s, _, end_s = spec.partition("-")
            try:
                start = int(start_s) if start_s else 0
                end = int(end_s) if end_s else size - 1
            except ValueError:
                start, end = 0, size - 1
            end = min(end, size - 1)
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            chunk = data[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(chunk)))
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(chunk)
            return
        self._send_bytes(data, content_type)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)

        if path in {"/", "/desk", "/desk/"}:
            desk = self.figures_root / "desk" / "index.html"
            if desk.exists():
                self.path = "/desk/index.html"
            else:
                self.path = "/product_map.html"

        if path.startswith("/tiles/"):
            rel = path[len("/tiles/") :]
            target = (self.tiles_root / rel).resolve()
            try:
                target.relative_to(self.tiles_root.resolve())
            except ValueError:
                self.send_error(403, "forbidden")
                return
            if not target.exists():
                # Empty-layer contract: valid empty GeoJSON / short PMTiles probe body
                if rel.endswith(".geojson"):
                    self._send_bytes(EMPTY_FC, "application/geo+json")
                    return
                if rel.endswith(".pmtiles"):
                    self._send_bytes(EMPTY_PMTILES_HEADER, "application/octet-stream")
                    return
                self.send_error(404, "tile missing")
                return
            ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            if target.suffix.lower() in {".tif", ".tiff", ".pmtiles"}:
                self._send_file_ranged(target, ctype)
                return
            self._send_bytes(target.read_bytes(), ctype)
            return

        # Empty GeoJSON layers under product_assets should not 500 the client
        if path.endswith(".geojson"):
            candidate = (self.figures_root / path.lstrip("/")).resolve()
            try:
                candidate.relative_to(self.figures_root.resolve())
            except ValueError:
                self.send_error(403, "forbidden")
                return
            if not candidate.exists():
                self._send_bytes(EMPTY_FC, "application/geo+json")
                return

        return super().do_GET()

    def do_HEAD(self) -> None:  # noqa: N802
        return self.do_GET()

    def end_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        super().end_headers()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind address (default 127.0.0.1; use 0.0.0.0 for LAN)",
    )
    parser.add_argument(
        "--dir",
        type=Path,
        default=FIGURES_DIR,
        help="Directory containing product_map.html + product_assets/",
    )
    parser.add_argument(
        "--tiles-dir",
        type=Path,
        default=PROJECT_ROOT / "outputs" / "sfincs_gpu_ensemble",
        help="COG / PMTiles root exposed at /tiles/",
    )
    args = parser.parse_args()
    root = args.dir.resolve()
    tiles = args.tiles_dir.resolve()
    if not (root / "product_map.html").exists() and not (root / "desk" / "index.html").exists():
        raise SystemExit(f"missing product_map.html or desk/ under {root}")
    if not (root / "product_assets").is_dir():
        raise SystemExit(f"missing product_assets/ under {root}")
    vendor_js = root / "vendor" / "leaflet" / "1.9.4" / "leaflet.js"
    vendor_maplibre = root / "vendor" / "maplibre" / "3.6.2" / "maplibre-gl.js"
    vendor_fonts = root / "vendor" / "fonts" / "fonts.css"
    if not vendor_js.exists() or not vendor_fonts.exists():
        raise SystemExit(
            "missing figures/vendor (Leaflet/fonts). Run: python scripts/vendor_static_assets.py"
        )
    if not vendor_maplibre.exists():
        raise SystemExit(
            "missing figures/vendor/maplibre. Run: python scripts/vendor_static_assets.py"
        )

    handler = functools.partial(DeskHandler, figures_root=root, tiles_root=tiles)
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer((args.host, args.port), handler) as httpd:
        print(f"Serving {root}")
        print(f"Tiles root {tiles} -> /tiles/")
        print(f"Open http://127.0.0.1:{args.port}/desk/ (MapLibre desk) or /product_map.html")
        if args.host not in ("127.0.0.1", "localhost"):
            print(f"Bound on {args.host}:{args.port}")
        print("Offline chrome: vendor/ Leaflet+fonts · paper basemap (uncheck Online streets if offline)")
        httpd.serve_forever()


if __name__ == "__main__":
    main()
