#!/usr/bin/env python3
"""Download the Historical Ida archives FloodOps expects.

MRMS MultiSensor QPE 1 h files land in ``data/raw/rainfall/mrms_qpe_01h/``.
GOES-16 ABI-L2 CMIPC C13 scans land in ``data/raw/goes16/ida_2021_c13/``.

These are observed NOAA products. This script does not synthesize rainfall or
brightness temperature. Downloads use public NOAA S3 (no credentials). Decoding
the cubes later needs the ``historical`` extra (``pygrib``, ``h5netcdf``).
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from forecast.goes_archive import fetch_all as fetch_goes  # noqa: E402

INIT = datetime(2021, 9, 1, 12, 0, tzinfo=timezone.utc)
N_HOURS = 36  # T0 through T+36 h; radar cube uses these 36 ending stamps
QPE_PRODUCT = "MultiSensor_QPE_01H_Pass1_00.00"
MRMS_DIR = ROOT / "data" / "raw" / "rainfall" / "mrms_qpe_01h"


def fetch_hourly_qpe(timestamp: datetime) -> Path:
    """Download one MultiSensor 1 h QPE GRIB2.gz ending at ``timestamp`` (UTC)."""
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    else:
        timestamp = timestamp.astimezone(timezone.utc)
    filename = f"MRMS_{QPE_PRODUCT}_{timestamp:%Y%m%d-%H%M%S}.grib2.gz"
    dest = MRMS_DIR / filename
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    url = f"https://noaa-mrms-pds.s3.amazonaws.com/CONUS/{QPE_PRODUCT}/{timestamp:%Y%m%d}/{filename}"
    response = requests.get(url, timeout=180)
    response.raise_for_status()
    dest.write_bytes(response.content)
    return dest


def fetch_mrms(*, n_files: int = N_HOURS) -> list[Path]:
    paths: list[Path] = []
    for k in range(n_files):
        ts = INIT + timedelta(hours=k)
        path = fetch_hourly_qpe(ts)
        paths.append(path)
        print(f"MRMS {k:02d}/{n_files - 1} {path.name}")
    return paths


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mrms-only", action="store_true")
    parser.add_argument("--goes-only", action="store_true")
    parser.add_argument("--n-goes-steps", type=int, default=145)
    args = parser.parse_args()
    if not args.goes_only:
        fetch_mrms()
    if not args.mrms_only:
        print(fetch_goes(args.n_goes_steps))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
