"""HTTP range-request static mount for tippecanoe ``.pmtiles`` archives.

Serves files under an ASGI/Starlette app (or a stdlib fallback handler) so
MapLibre ``pmtiles://`` / MVT clients can stream tiles without loading full
GeoJSON into the browser.
"""

from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Any, Callable


def assert_accepts_ranges(headers: dict[str, str] | list[tuple[bytes, bytes]]) -> bool:
    """Return True when response headers advertise byte-range support."""
    if isinstance(headers, dict):
        items = {str(k).lower(): str(v) for k, v in headers.items()}
        return items.get("accept-ranges", "").lower() == "bytes"
    for key, value in headers:
        if key.lower() == b"accept-ranges" and value.lower() == b"bytes":
            return True
    return False


def build_range_headers(
    *,
    start: int,
    end: int,
    total: int,
    content_type: str = "application/octet-stream",
) -> dict[str, str]:
    length = end - start + 1
    return {
        "Accept-Ranges": "bytes",
        "Content-Type": content_type,
        "Content-Length": str(length),
        "Content-Range": f"bytes {start}-{end}/{total}",
    }


def read_file_range(path: Path, start: int, end: int | None = None) -> tuple[bytes, int, int, int]:
    """Read ``[start, end]`` inclusive bytes from ``path`` (HTTP Range semantics)."""
    data = path.read_bytes()
    total = len(data)
    if start < 0 or start >= total:
        raise ValueError(f"invalid range start={start} total={total}")
    if end is None or end >= total:
        end = total - 1
    if end < start:
        raise ValueError(f"invalid range end={end} < start={start}")
    return data[start : end + 1], start, end, total


def parse_bytes_range(header: str | None, total: int) -> tuple[int, int] | None:
    """Parse a single ``bytes=START-END`` Range header."""
    if not header or not header.startswith("bytes="):
        return None
    spec = header.removeprefix("bytes=").strip()
    if "," in spec:
        spec = spec.split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    left, right = spec.split("-", 1)
    if left == "" and right == "":
        return None
    if left == "":
        # suffix bytes
        length = int(right)
        start = max(total - length, 0)
        return start, total - 1
    start = int(left)
    end = int(right) if right else total - 1
    end = min(end, total - 1)
    return start, end


def make_starlette_app(directory: Path):
    """Return a Starlette app mounting ``directory`` with range-request FileResponse."""
    try:
        from starlette.applications import Starlette
        from starlette.responses import FileResponse, Response
        from starlette.routing import Route
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("starlette is required for the ASGI PMTiles mount") from exc

    directory = Path(directory).resolve()

    async def pmtiles_file(request):  # type: ignore[no-untyped-def]
        name = request.path_params["name"]
        path = (directory / name).resolve()
        if not str(path).startswith(str(directory)) or not path.is_file():
            return Response("Not found", status_code=404)
        range_header = request.headers.get("range")
        total = path.stat().st_size
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        parsed = parse_bytes_range(range_header, total)
        if parsed is None:
            resp = FileResponse(path, media_type=content_type)
            resp.headers["Accept-Ranges"] = "bytes"
            return resp
        start, end = parsed
        chunk, start, end, total = read_file_range(path, start, end)
        headers = build_range_headers(start=start, end=end, total=total, content_type=content_type)
        return Response(chunk, status_code=206, headers=headers, media_type=content_type)

    return Starlette(routes=[Route("/pmtiles/{name}", pmtiles_file)])


def range_request_probe(path: Path, start: int = 0, end: int = 6) -> dict[str, Any]:
    """Unit-test helper: simulate a bytes range read of the PMTiles magic header."""
    chunk, start_i, end_i, total = read_file_range(path, start, end)
    headers = build_range_headers(start=start_i, end=end_i, total=total)
    return {
        "ok": chunk[:7] == b"PMTiles" if end_i >= 6 else True,
        "magic": chunk[:7].decode("ascii", "replace") if len(chunk) >= 7 else chunk.decode("ascii", "replace"),
        "headers": headers,
        "accepts_ranges": assert_accepts_ranges(headers),
        "bytes_returned": len(chunk),
        "total": total,
    }


def streamlit_static_mount_note(directory: Path) -> str:
    return (
        f"Mount `{directory}` at `/pmtiles` with Accept-Ranges: bytes "
        "(Starlette `make_starlette_app` or nginx `bytes`)."
    )
