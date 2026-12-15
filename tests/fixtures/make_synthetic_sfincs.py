#!/usr/bin/env python3
"""Generate lightweight synthetic SFINCS v2.5.0 UGRID quadtree fixtures.

Creates:
  - tests/fixtures/subgrid_dem.tif          (EPSG:32618 DEM)
  - tests/fixtures/cpu_baseline/sfincs_map.nc
  - tests/fixtures/gpu_candidate/sfincs_map.nc

The GPU candidate includes small floating-point perturbations and realistic
CFL-limiting cells so Phase 1–3 pipelines can run fully offline.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import rasterio
from rasterio.transform import from_origin
from rasterio.crs import CRS

try:
    import netCDF4 as nc
except ImportError as exc:  # pragma: no cover
    raise SystemExit("netCDF4 is required to write sfincs_map.nc") from exc


# Jamaica Bay / South Queens vicinity (UTM 18N meters)
ORIGIN_X = 590000.0
ORIGIN_Y = 4495000.0
DOMAIN_SIZE = 1600.0  # meters
COARSE_DX = 200.0
DEM_RES = 10.0
HUMIN = 0.05  # dry/noise threshold used by SFINCS-like huvmin

FIXTURE_META = {
    "sfincs_version": "2.5.0",
    "conventions": "CF-1.8 UGRID-1.0",
    "crs": "EPSG:32618",
    "domain": "synthetic Jamaica Bay / South Queens",
}


def _fixture_root() -> Path:
    return Path(__file__).resolve().parent


def build_quadtree_faces(
    origin_x: float = ORIGIN_X,
    origin_y: float = ORIGIN_Y,
    domain: float = DOMAIN_SIZE,
    coarse_dx: float = COARSE_DX,
) -> dict[str, np.ndarray]:
    """Build a multi-level unstructured quadtree face table.

    Levels:
      0 — coarse (200 m)
      1 — refined (100 m) over SE quadrant
      2 — further refined (50 m) over a coastal strip
    """
    faces: list[dict] = []
    n_coarse = int(domain / coarse_dx)

    def add_face(x0: float, y0: float, dx: float, level: int) -> None:
        faces.append(
            {
                "x0": x0,
                "y0": y0,
                "dx": dx,
                "level": level,
                "xc": x0 + dx / 2.0,
                "yc": y0 + dx / 2.0,
            }
        )

    for j in range(n_coarse):
        for i in range(n_coarse):
            x0 = origin_x + i * coarse_dx
            y0 = origin_y + j * coarse_dx
            # Refine SE quadrant (higher i, lower-mid j) to level 1
            refine_l1 = i >= n_coarse // 2 and j < n_coarse // 2 + 1
            if not refine_l1:
                add_face(x0, y0, coarse_dx, 0)
                continue
            half = coarse_dx / 2.0
            for sj in range(2):
                for si in range(2):
                    x1 = x0 + si * half
                    y1 = y0 + sj * half
                    # Further refine a coastal strip (southernmost band) to level 2
                    refine_l2 = j == 0 and sj == 0
                    if not refine_l2:
                        add_face(x1, y1, half, 1)
                        continue
                    q = half / 2.0
                    for tj in range(2):
                        for ti in range(2):
                            add_face(x1 + ti * q, y1 + tj * q, q, 2)

    n = len(faces)
    face_x = np.array([f["xc"] for f in faces], dtype=np.float64)
    face_y = np.array([f["yc"] for f in faces], dtype=np.float64)
    face_dx = np.array([f["dx"] for f in faces], dtype=np.float64)
    face_level = np.array([f["level"] for f in faces], dtype=np.int32)
    x0 = np.array([f["x0"] for f in faces], dtype=np.float64)
    y0 = np.array([f["y0"] for f in faces], dtype=np.float64)

    # 4 nodes per face (CCW): BL, BR, TR, TL
    node_coords: dict[tuple[float, float], int] = {}
    face_nodes = np.full((n, 4), -1, dtype=np.int32)
    node_x_list: list[float] = []
    node_y_list: list[float] = []

    def node_id(px: float, py: float) -> int:
        key = (round(px, 6), round(py, 6))
        if key not in node_coords:
            node_coords[key] = len(node_x_list)
            node_x_list.append(px)
            node_y_list.append(py)
        return node_coords[key]

    for k in range(n):
        dx = face_dx[k]
        face_nodes[k, 0] = node_id(x0[k], y0[k])
        face_nodes[k, 1] = node_id(x0[k] + dx, y0[k])
        face_nodes[k, 2] = node_id(x0[k] + dx, y0[k] + dx)
        face_nodes[k, 3] = node_id(x0[k], y0[k] + dx)

    return {
        "face_x": face_x,
        "face_y": face_y,
        "face_dx": face_dx,
        "face_level": face_level,
        "face_nodes": face_nodes,
        "node_x": np.asarray(node_x_list, dtype=np.float64),
        "node_y": np.asarray(node_y_list, dtype=np.float64),
        "x0": x0,
        "y0": y0,
    }


def _bathymetry(face_x: np.ndarray, face_y: np.ndarray) -> np.ndarray:
    """Synthetic bed elevation: higher inland (N), sloping to bay (S)."""
    nx = (face_x - ORIGIN_X) / DOMAIN_SIZE
    ny = (face_y - ORIGIN_Y) / DOMAIN_SIZE
    zb = 2.0 + 8.0 * ny - 3.0 * nx + 0.5 * np.sin(4 * np.pi * nx) * np.cos(3 * np.pi * ny)
    # Coastal depression near south edge
    zb -= 4.0 * np.exp(-((ny - 0.1) ** 2) / 0.02)
    return zb.astype(np.float32)


def _flood_fields(
    mesh: dict[str, np.ndarray],
    rng: np.random.Generator,
    *,
    perturb: float = 0.0,
) -> dict[str, np.ndarray]:
    """Synthesize zsmax / hmax / uv with optional GPU-like perturbation."""
    face_x = mesh["face_x"]
    face_y = mesh["face_y"]
    face_level = mesh["face_level"]
    zb = _bathymetry(face_x, face_y)

    nx = (face_x - ORIGIN_X) / DOMAIN_SIZE
    ny = (face_y - ORIGIN_Y) / DOMAIN_SIZE

    # Surge + pluvial ponding: wetter near coast and refined SE
    water_surface = (
        1.8
        + 1.2 * np.exp(-((ny - 0.08) ** 2) / 0.04)
        + 0.6 * np.exp(-(((nx - 0.75) ** 2 + (ny - 0.35) ** 2) / 0.08))
        + 0.15 * rng.normal(size=face_x.shape)
    ).astype(np.float32)

    if perturb:
        water_surface = water_surface + perturb * rng.normal(size=face_x.shape).astype(np.float32)

    hmax = np.maximum(water_surface - zb, 0.0).astype(np.float32)
    # Dry a few inland cells
    dry = (ny > 0.75) & (nx < 0.35)
    hmax[dry] = 0.0
    zsmax = (zb + hmax).astype(np.float32)

    # Velocity magnitude larger in refined coastal cells
    uv = (0.05 + 0.8 * (hmax / (hmax.max() + 1e-6)) * (1.0 + 0.3 * face_level)).astype(
        np.float32
    )
    if perturb:
        uv = np.maximum(uv + 0.5 * perturb * rng.normal(size=uv.shape).astype(np.float32), 0.0)

    # CFL diagnostics: refined (small dx) cells limit timestep more
    dx = mesh["face_dx"].astype(np.float32)
    cfl_depth = np.maximum(hmax, HUMIN)
    # dt_req ~ dx / (sqrt(g*h) + |u|)
    celerity = np.sqrt(9.81 * cfl_depth) + uv
    avg_req_dt = (0.7 * dx / np.maximum(celerity, 1e-3)).astype(np.float32)
    # Percentage of timesteps where this face was limiting
    pct_limit = np.clip(
        100.0 * (1.0 / (1.0 + avg_req_dt / avg_req_dt.min())) * (face_level + 1) / 3.0
        + rng.uniform(0, 5, size=face_x.shape),
        0.0,
        100.0,
    ).astype(np.float32)
    # Amplify a few intentional bottleneck faces
    bottleneck = np.argsort(avg_req_dt)[:8]
    pct_limit[bottleneck] = np.clip(pct_limit[bottleneck] + 40.0, 0, 100)

    return {
        "zb": zb,
        "zsmax": zsmax,
        "hmax": hmax,
        "uv": uv,
        "average_required_timestep": avg_req_dt,
        "percentage_limiting_timestep": pct_limit,
    }


def write_sfincs_map(path: Path, mesh: dict[str, np.ndarray], fields: dict[str, np.ndarray]) -> None:
    """Write a SFINCS v2.5.0-like UGRID NetCDF map file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    nfaces = mesh["face_x"].size
    nnodes = mesh["node_x"].size

    with nc.Dataset(path, "w", format="NETCDF4") as ds:
        ds.title = "Synthetic SFINCS map output"
        ds.Conventions = FIXTURE_META["conventions"]
        ds.sfincs_version = FIXTURE_META["sfincs_version"]
        ds.institution = "nyc-flood-impact synthetic fixture"
        ds.crs = FIXTURE_META["crs"]
        ds.huvmin = np.float32(HUMIN)
        ds.proj4_string = "+proj=utm +zone=18 +datum=WGS84 +units=m +no_defs"
        ds.epsg = np.int32(32618)

        ds.createDimension("mesh2d_nFaces", nfaces)
        ds.createDimension("mesh2d_nNodes", nnodes)
        ds.createDimension("mesh2d_nMax_face_nodes", 4)
        ds.createDimension("time", 1)

        mesh_var = ds.createVariable("mesh2d", "i4")
        mesh_var.cf_role = "mesh_topology"
        mesh_var.topology_dimension = np.int32(2)
        mesh_var.node_coordinates = "mesh2d_node_x mesh2d_node_y"
        mesh_var.face_coordinates = "mesh2d_face_x mesh2d_face_y"
        mesh_var.face_node_connectivity = "mesh2d_face_nodes"
        mesh_var.long_name = "Topology data of 2D mesh"

        for name, data, units, long_name in [
            ("mesh2d_node_x", mesh["node_x"], "m", "x-coordinate of mesh nodes"),
            ("mesh2d_node_y", mesh["node_y"], "m", "y-coordinate of mesh nodes"),
            ("mesh2d_face_x", mesh["face_x"], "m", "x-coordinate of mesh faces"),
            ("mesh2d_face_y", mesh["face_y"], "m", "y-coordinate of mesh faces"),
        ]:
            v = ds.createVariable(name, "f8", ("mesh2d_nNodes",) if "node" in name else ("mesh2d_nFaces",))
            v[:] = data
            v.units = units
            v.long_name = long_name
            v.standard_name = "projection_x_coordinate" if name.endswith("_x") else "projection_y_coordinate"

        fn = ds.createVariable("mesh2d_face_nodes", "i4", ("mesh2d_nFaces", "mesh2d_nMax_face_nodes"))
        fn[:] = mesh["face_nodes"]
        fn.cf_role = "face_node_connectivity"
        fn.start_index = np.int32(0)
        fn.long_name = "Vertex indices of mesh faces"

        lvl = ds.createVariable("mesh2d_face_level", "i4", ("mesh2d_nFaces",))
        lvl[:] = mesh["face_level"]
        lvl.long_name = "quadtree refinement level"
        lvl.comment = "0=coarse, higher=finer"

        fdx = ds.createVariable("mesh2d_face_dx", "f4", ("mesh2d_nFaces",))
        fdx[:] = mesh["face_dx"].astype(np.float32)
        fdx.units = "m"
        fdx.long_name = "face edge length"

        t = ds.createVariable("time", "f8", ("time",))
        t[:] = [0.0]
        t.units = "seconds since 2021-09-01 12:00:00"
        t.standard_name = "time"
        t.long_name = "time"

        field_meta = {
            "zb": ("m", "bed level", "altitude"),
            "zsmax": ("m", "maximum water level", "sea_surface_height_above_geoid"),
            "hmax": ("m", "maximum water depth", "flood_water_depth"),
            "uv": ("m s-1", "maximum flow speed", "sea_water_speed"),
            "average_required_timestep": ("s", "average CFL-required timestep", None),
            "percentage_limiting_timestep": ("%", "percentage of timesteps face was CFL-limiting", None),
        }
        for key, (units, long_name, standard) in field_meta.items():
            fill = np.float32(-9999.0) if key in {"hmax", "zsmax", "uv"} else None
            v = ds.createVariable(
                key,
                "f4",
                ("mesh2d_nFaces",),
                zlib=True,
                complevel=4,
                fill_value=fill,
            )
            v[:] = fields[key]
            v.units = units
            v.long_name = long_name
            v.mesh = "mesh2d"
            v.location = "face"
            v.coordinates = "mesh2d_face_x mesh2d_face_y"
            if standard:
                v.standard_name = standard


def write_subgrid_dem(path: Path) -> dict:
    """Write a mock subgrid DEM GeoTIFF in EPSG:32618."""
    path.parent.mkdir(parents=True, exist_ok=True)
    width = int(DOMAIN_SIZE / DEM_RES)
    height = int(DOMAIN_SIZE / DEM_RES)
    xs = ORIGIN_X + (np.arange(width) + 0.5) * DEM_RES
    ys = ORIGIN_Y + DOMAIN_SIZE - (np.arange(height) + 0.5) * DEM_RES
    xx, yy = np.meshgrid(xs, ys)
    nx = (xx - ORIGIN_X) / DOMAIN_SIZE
    ny = (yy - ORIGIN_Y) / DOMAIN_SIZE
    dem = (
        2.0
        + 8.0 * ny
        - 3.0 * nx
        + 0.5 * np.sin(4 * np.pi * nx) * np.cos(3 * np.pi * ny)
        - 4.0 * np.exp(-((ny - 0.1) ** 2) / 0.02)
    ).astype(np.float32)

    transform = from_origin(ORIGIN_X, ORIGIN_Y + DOMAIN_SIZE, DEM_RES, DEM_RES)
    profile = {
        "driver": "GTiff",
        "height": height,
        "width": width,
        "count": 1,
        "dtype": "float32",
        "crs": CRS.from_epsg(32618),
        "transform": transform,
        "nodata": -9999.0,
        "compress": "deflate",
        "tiled": True,
        "blockxsize": 256,
        "blockysize": 256,
    }
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(dem, 1)
        dst.update_tags(
            AREA_OR_POINT="Area",
            description="Synthetic NYC subgrid DEM for SFINCS fixture",
            sfincs_version=FIXTURE_META["sfincs_version"],
        )
    return {"width": width, "height": height, "res": DEM_RES, "crs": "EPSG:32618"}


def generate_all(out_root: Path | None = None, seed: int = 42) -> dict:
    """Generate DEM + CPU/GPU sfincs_map.nc fixtures. Returns a summary dict."""
    root = out_root or _fixture_root()
    mesh = build_quadtree_faces()
    dem_info = write_subgrid_dem(root / "subgrid_dem.tif")

    cpu_rng = np.random.default_rng(seed)
    cpu_fields = _flood_fields(mesh, cpu_rng, perturb=0.0)
    write_sfincs_map(root / "cpu_baseline" / "sfincs_map.nc", mesh, cpu_fields)

    gpu_rng = np.random.default_rng(seed + 7)
    gpu_fields = _flood_fields(mesh, gpu_rng, perturb=0.02)
    write_sfincs_map(root / "gpu_candidate" / "sfincs_map.nc", mesh, gpu_fields)

    summary = {
        **FIXTURE_META,
        "n_faces": int(mesh["face_x"].size),
        "n_nodes": int(mesh["node_x"].size),
        "levels": {
            str(int(lvl)): int((mesh["face_level"] == lvl).sum())
            for lvl in np.unique(mesh["face_level"])
        },
        "dem": dem_info,
        "cpu_map": (root / "cpu_baseline" / "sfincs_map.nc").resolve().relative_to(Path(__file__).resolve().parents[2]).as_posix(),
        "gpu_map": (root / "gpu_candidate" / "sfincs_map.nc").resolve().relative_to(Path(__file__).resolve().parents[2]).as_posix(),
        "dem_path": (root / "subgrid_dem.tif").resolve().relative_to(Path(__file__).resolve().parents[2]).as_posix(),
        "huvmin": HUMIN,
        "wet_faces_cpu": int((cpu_fields["hmax"] > HUMIN).sum()),
        "wet_faces_gpu": int((gpu_fields["hmax"] > HUMIN).sum()),
    }
    (root / "fixture_manifest.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out-root",
        type=Path,
        default=None,
        help="Fixture output directory (default: tests/fixtures)",
    )
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args(argv)
    summary = generate_all(args.out_root, seed=args.seed)
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
