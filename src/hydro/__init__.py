"""HydroMT-SFINCS quadtree build + GPU ensemble runner."""

__all__ = [
    "QuadtreeBuildConfig",
    "build_quadtree_model",
    "SfincsGpuConfig",
    "run_sfincs_gpu_ensemble",
]


def __getattr__(name: str):
    if name in {"QuadtreeBuildConfig", "build_quadtree_model"}:
        from . import build_quadtree as _m

        return getattr(_m, name)
    if name in {"SfincsGpuConfig", "run_sfincs_gpu_ensemble"}:
        from . import run_sfincs_gpu as _m

        return getattr(_m, name)
    raise AttributeError(name)
