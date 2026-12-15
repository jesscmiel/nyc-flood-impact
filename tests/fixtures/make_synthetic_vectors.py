#!/usr/bin/env python3
"""Create synthetic NYC vector exposure layers aligned to the SFINCS fixture DEM."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import geopandas as gpd
import numpy as np
from shapely.geometry import Point, box

# Match make_synthetic_sfincs.py domain
ORIGIN_X = 590000.0
ORIGIN_Y = 4495000.0
DOMAIN_SIZE = 1600.0
CRS = "EPSG:32618"


def generate_vectors(out_dir: Path) -> dict:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 3×3 census tracts covering the domain
    tracts = []
    for j in range(3):
        for i in range(3):
            x0 = ORIGIN_X + i * DOMAIN_SIZE / 3
            y0 = ORIGIN_Y + j * DOMAIN_SIZE / 3
            geoid = f"3608100{j}{i}00"
            svi = 0.2 + 0.1 * i + 0.15 * (2 - j)  # higher SVI toward SE / coast
            tracts.append(
                {
                    "GEOID": geoid,
                    "name": f"Tract {j}-{i}",
                    "svi": round(float(svi), 3),
                    "borough": "Queens",
                    "geometry": box(x0, y0, x0 + DOMAIN_SIZE / 3, y0 + DOMAIN_SIZE / 3),
                }
            )
    tracts_gdf = gpd.GeoDataFrame(tracts, crs=CRS)

    # Building footprints (small squares), denser near coast (south)
    rng = np.random.default_rng(7)
    buildings = []
    for k in range(40):
        x = ORIGIN_X + rng.uniform(50, DOMAIN_SIZE - 50)
        # Bias toward south (coast)
        y = ORIGIN_Y + rng.beta(1.5, 3.0) * (DOMAIN_SIZE - 100) + 50
        s = rng.uniform(12, 28)
        buildings.append(
            {
                "building_id": f"B{k:03d}",
                "use": rng.choice(["residential", "commercial", "mixed"]),
                "stories": int(rng.integers(1, 6)),
                "geometry": box(x, y, x + s, y + s),
            }
        )
    buildings_gdf = gpd.GeoDataFrame(buildings, crs=CRS)

    # Critical infrastructure points
    crit_pts = [
        ("C001", "hospital", ORIGIN_X + 400, ORIGIN_Y + 900),
        ("C002", "fire_station", ORIGIN_X + 1100, ORIGIN_Y + 700),
        ("C003", "police", ORIGIN_X + 700, ORIGIN_Y + 1200),
        ("C004", "shelter", ORIGIN_X + 1300, ORIGIN_Y + 400),
        ("C005", "wastewater", ORIGIN_X + 900, ORIGIN_Y + 200),
    ]
    crit_gdf = gpd.GeoDataFrame(
        [
            {"facility_id": i, "type": t, "geometry": Point(x, y)}
            for i, t, x, y in crit_pts
        ],
        crs=CRS,
    )

    # Transit / subway entrances near mid-south
    entrances = []
    for k in range(8):
        x = ORIGIN_X + 500 + k * 80 + rng.uniform(-20, 20)
        y = ORIGIN_Y + 250 + rng.uniform(-40, 120)
        entrances.append(
            {
                "entrance_id": f"S{k:02d}",
                "station": "Synthetic Jamaica Bay",
                "line": rng.choice(["A", "C", "E"]),
                "geometry": Point(x, y),
            }
        )
    transit_gdf = gpd.GeoDataFrame(entrances, crs=CRS)

    paths = {
        "census_tracts": out_dir / "census_tracts.geojson",
        "buildings": out_dir / "buildings.geojson",
        "critical_infrastructure": out_dir / "critical_infrastructure.geojson",
        "transit_entrances": out_dir / "transit_entrances.geojson",
    }
    tracts_gdf.to_file(paths["census_tracts"], driver="GeoJSON")
    buildings_gdf.to_file(paths["buildings"], driver="GeoJSON")
    crit_gdf.to_file(paths["critical_infrastructure"], driver="GeoJSON")
    transit_gdf.to_file(paths["transit_entrances"], driver="GeoJSON")

    repo = Path(__file__).resolve().parents[2]
    summary = {k: v.resolve().relative_to(repo).as_posix() for k, v in paths.items()}
    summary["counts"] = {
        "census_tracts": len(tracts_gdf),
        "buildings": len(buildings_gdf),
        "critical_infrastructure": len(crit_gdf),
        "transit_entrances": len(transit_gdf),
    }
    (out_dir / "vectors_manifest.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--out-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "vectors",
    )
    args = p.parse_args(argv)
    print(json.dumps(generate_vectors(args.out_dir), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
