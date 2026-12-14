"""Earth2Studio atmospheric forcing for the NYC Flood Susceptibility Decision Desk."""

__all__ = [
    "Earth2ForcingConfig",
    "run_forcing_pipeline",
    "MultiscaleConfig",
    "run_multiscale_pipeline",
    "HISTORICAL_STORM_CATALOG",
    "fetch_live_nyc_conditions",
    "run_stormscope_radar_nowcast",
    "build_live_stormscope_scene",
]


def __getattr__(name: str):
    if name in {"Earth2ForcingConfig", "run_forcing_pipeline"}:
        from . import earth2_pipeline as _m

        return getattr(_m, name)
    if name in {"MultiscaleConfig", "run_multiscale_pipeline", "HISTORICAL_STORM_CATALOG"}:
        from . import earth2_multiscale as _m

        return getattr(_m, name)
    if name in {
        "fetch_live_nyc_conditions",
        "run_stormscope_radar_nowcast",
        "build_live_stormscope_scene",
    }:
        from . import live_stormscope as _m

        return getattr(_m, name)
    raise AttributeError(name)
