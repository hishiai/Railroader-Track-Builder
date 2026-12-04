from dataclasses import dataclass

from .exporter.automatic_profile import AutomaticSettings


@dataclass(frozen=True)
class ImportSettings:
    merge: bool = True
    deduplicate: bool = True
    simplify_distance: float = 1.0
    max_spacing: float = 500.0
    join_distance: float = 0.0
    reduce_straight_nodes: bool = True
    straight_angle_degrees: float = 1.0
    straight_deviation: float = 0.5


@dataclass(frozen=True)
class GenerationSettings:
    tile_dimension: int = 500
    tile_resolution: int = 513
    node_tile_radius: float = 500.0
    flat_height: float = 0.0
    flat_biome: int = 30
    automatic: AutomaticSettings = AutomaticSettings(
        control_interval=1000.0, max_grade=20.0, window=300.0, sample_interval=25.0, offset=0.2,
    )


@dataclass(frozen=True)
class Preset:
    title: str
    terrain: str


IMPORT = ImportSettings()
GENERATION = GenerationSettings()
DEFAULT_PRESET = "real_standard"
PRESETS = {
    "real_standard": Preset("実地形", "real"),
    "flat": Preset("平面地形", "flat"),
}
