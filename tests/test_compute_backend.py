"""Phase 1: ComputeContext parity + Alienware FastAPI worker tests."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import geopandas as gpd
import numpy as np
import pytest
from fastapi.testclient import TestClient
from shapely.geometry import Point, box

from compute.backend import ComputeContext, get_compute_context
from compute.remote_worker import RemoteAlienwareClient, create_app, execute_job

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def cpu_ctx() -> ComputeContext:
    return ComputeContext.cpu()


def test_detect_defaults_to_cpu_without_cupy():
    ctx = get_compute_context(force_cpu=True, refresh=True)
    assert ctx.mode == "cpu"
    assert ctx.xp is np


def test_water_depth_parity_cpu(cpu_ctx: ComputeContext):
    zs = np.array([[2.0, 1.5], [0.5, 3.0]], dtype=np.float32)
    dem = np.array([[1.0, 1.0], [1.0, 1.0]], dtype=np.float32)
    valid = np.ones_like(dem, dtype=bool)
    depth = cpu_ctx.water_depth_from_zsmax(zs, dem, nodata=-9999.0, valid_mask=valid)
    expected = np.maximum(zs - dem, 0.0).astype(np.float32)
    np.testing.assert_allclose(depth, expected)


def test_label_and_filter_disconnected(cpu_ctx: ComputeContext):
    # Two wet blobs: a large connected region touching the boundary + a tiny interior puddle
    h = np.zeros((12, 12), dtype=np.float32)
    h[0:3, 0:4] = 0.4  # boundary-connected
    h[6:8, 6:8] = 0.3  # tiny interior (4 cells)
    valid = np.ones_like(h, dtype=bool)
    filtered, removed = cpu_ctx.filter_disconnected_flood(
        h,
        valid_mask=valid,
        wet_threshold_m=0.05,
        min_connected_area_m2=100.0,  # require large area → tiny puddle dropped
        cell_area_m2=1.0,
        nodata=-9999.0,
    )
    assert removed >= 1
    assert filtered[0, 0] > 0
    assert filtered[7, 7] == 0.0


def test_mocked_cuda_path_matches_cpu(cpu_ctx: ComputeContext):
    """Mocked CUDA context must produce identical numpy outputs for depth + label."""
    zs = np.linspace(1.0, 3.0, 16, dtype=np.float32).reshape(4, 4)
    dem = np.full((4, 4), 1.2, dtype=np.float32)
    valid = np.ones((4, 4), dtype=bool)

    cpu_depth = cpu_ctx.water_depth_from_zsmax(zs, dem, nodata=-9999.0, valid_mask=valid)

    # Fake a CUDA context that still uses numpy under the hood
    fake_cuda = ComputeContext(mode="cuda", xp=np, ndimage=__import__("scipy.ndimage", fromlist=["ndimage"]), flags={"cupy": True})
    cuda_depth = fake_cuda.water_depth_from_zsmax(zs, dem, nodata=-9999.0, valid_mask=valid)
    np.testing.assert_array_equal(cpu_depth, cuda_depth)

    mask = cpu_depth > 0.05
    lab_cpu, n_cpu = cpu_ctx.label_connected(mask)
    lab_cuda, n_cuda = fake_cuda.label_connected(mask)
    assert n_cpu == n_cuda
    np.testing.assert_array_equal(lab_cpu, lab_cuda)


def test_spatial_join_parity(cpu_ctx: ComputeContext):
    points = gpd.GeoDataFrame(
        {"pid": [1, 2, 3], "geometry": [Point(0.5, 0.5), Point(1.5, 1.5), Point(5, 5)]},
        crs="EPSG:32618",
    )
    polys = gpd.GeoDataFrame(
        {"poly_id": ["A"], "geometry": [box(0, 0, 2, 2)]},
        crs="EPSG:32618",
    )
    joined = cpu_ctx.spatial_join(points, polys, how="inner", predicate="intersects")
    assert set(joined["pid"].tolist()) == {1, 2}

    # Point (5,5) is outside the unbuffered square but inside a 5 m buffer ring.
    buffered = cpu_ctx.spatial_join(points, polys, how="inner", predicate="intersects", buffer_m=5.0)
    assert set(buffered["pid"].tolist()) == {1, 2, 3}


def test_fastapi_health_endpoint():
    client = TestClient(create_app())
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["compute_mode"] in {"cpu", "cuda"}
    assert "gpu" in body
    assert "disk" in body
    assert "free_gb" in body["disk"]


def test_fastapi_jobs_run_ping():
    client = TestClient(create_app())
    resp = client.post("/jobs/run", json={"kind": "ping", "payload": {}})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["kind"] == "ping"
    assert body["executed_on"] == "alienware"
    assert body["result"]["pong"] is True


def test_fastapi_jobs_run_export(tmp_path: Path):
    client = TestClient(create_app())
    map_path = ROOT / "tests/fixtures/cpu_baseline/sfincs_map.nc"
    dem_path = ROOT / "tests/fixtures/subgrid_dem.tif"
    if not map_path.exists():
        pytest.skip("synthetic SFINCS fixtures missing")
    out_dir = tmp_path / "export"
    resp = client.post(
        "/jobs/run",
        json={
            "kind": "export",
            "payload": {
                "map": str(map_path),
                "dem": str(dem_path),
                "out_dir": str(out_dir),
                "scenario": "worker_test",
            },
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert (out_dir / "hmax_cog.tif").exists()


def test_remote_client_falls_back_when_offline(tmp_path: Path):
    client = RemoteAlienwareClient(host="127.0.0.1", port=9, timeout_s=0.2)
    assert client.is_reachable() is False
    assert "Offline" in client.status_badge()

    result = client.run_job("ping", {})
    assert result.ok is True
    assert result.executed_on == "local"
    assert result.result.get("pong") is True


def test_remote_client_uses_remote_when_reachable():
    client = RemoteAlienwareClient(host="127.0.0.1", port=8765, timeout_s=0.2)
    with patch.object(RemoteAlienwareClient, "is_reachable", return_value=True):
        with patch("urllib.request.urlopen") as urlopen:
            mock_resp = MagicMock()
            mock_resp.read.return_value = b'{"ok":true,"kind":"ping","executed_on":"alienware","result":{"pong":true},"error":null,"elapsed_s":0.01}'
            mock_resp.__enter__.return_value = mock_resp
            mock_resp.__exit__.return_value = False
            urlopen.return_value = mock_resp
            result = client.run_job("ping", {})
    assert result.ok is True
    assert result.executed_on == "alienware"


def test_execute_job_ping_local():
    out = execute_job("ping", {})
    assert out["pong"] is True
