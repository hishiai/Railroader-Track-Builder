import math
from contextlib import contextmanager
from pathlib import Path

import numpy as np
from osgeo import gdal

from .. import VERSION
from .file_output import Output
from .raster_sources import RasterSources
from .terrain import ExportError
from .terrain_tiles import riff_bytes, stage_terrain_metadata


@contextmanager
def _network_settings():
    settings = {
        "GDAL_HTTP_CONNECTTIMEOUT": "8", "GDAL_HTTP_TIMEOUT": "15",
        "GDAL_HTTP_MAX_RETRY": "2", "GDAL_HTTP_RETRY_DELAY": "1",
        "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
        "GDAL_HTTP_USERAGENT": f"Railroader-Track-Builder/{VERSION}",
    }
    previous = {key: gdal.GetThreadLocalConfigOption(key) for key in settings}
    try:
        for key, value in settings.items():
            gdal.SetThreadLocalConfigOption(key, value)
        yield
    finally:
        for key, value in previous.items():
            gdal.SetThreadLocalConfigOption(key, value)


def _write_tile(path, elevation, biome):
    low = math.floor(float(elevation.min()))
    high = math.ceil(float(elevation.max()))
    if high == low:
        high += 1
    if low < -(2 ** 31) or high >= 2 ** 31:
        raise ExportError("標高がRIFFの有効範囲を超えています。")
    samples = np.zeros(elevation.shape, dtype="<u2")
    if high != low:
        samples = np.clip(np.rint((elevation - low) * (65535 / (high - low))), 0, 65535).astype("<u2")
    with path.open("xb") as stream:
        stream.write(riff_bytes(elevation.shape[0], low, high, samples.tobytes(), biome.tobytes()))
    return low, high


def _border_slice(offset):
    # Keep a one-element slice for the fixed axis so edges and corner views stay writable.
    return slice(0, 1) if offset < 0 else slice(-1, None) if offset > 0 else slice(None)


def _match_boundaries(terrain, index, values, progress):
    x, y = index
    adjacent = []
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            other = x + dx, y + dy
            if (dx or dy) and terrain.has_tile(other):
                adjacent.append((other in terrain.staged, dx, dy, other))
    if not adjacent:
        return
    # Existing files take precedence over tiles prepared in this run.
    assigned = np.zeros(values.shape, dtype=bool)
    steps = np.zeros(values.shape, dtype=np.float64)
    for _, dx, dy, other in sorted(adjacent):
        progress.check()
        tile = terrain.load_tile(other)
        source_side = _border_slice(-dy), _border_slice(-dx)
        target_side = _border_slice(dy), _border_slice(dx)
        raw = np.frombuffer(tile.samples, dtype="<u2").reshape(values.shape)[source_side]
        border = tile.low + raw * tile.scale
        current = values[target_side]
        mask = assigned[target_side]
        tolerance = steps[target_side] + tile.scale + 1e-6
        if np.any(mask & (np.abs(current - border) > tolerance)):
            raise ExportError(f"{index} で隣接する地形の境界標高が一致しません。対象 {other}")
        current[~mask] = border[~mask]
        steps[target_side][~mask] = tile.scale
        mask[:] = True


def prepare_terrain(terrain, missing, local_wkt, cache: Path, staging, manifest_state, progress):
    with _network_settings(), gdal.ExceptionMgr(useExceptions=True):
        sources = RasterSources(cache, local_wkt, progress)

        def grids(bounds, resolution):
            heights = sources.heights(bounds, resolution)
            if not np.isfinite(heights).all():
                raise ExportError("必要な標高グリッドに欠損があります。")
            return heights, sources.cover(bounds)

        def credits():
            provenance = sources.credits()
            provenance["processing"] = [
                "WGS84 AEQD grid; bilinear DEM sampling at vertices; R16 quantization",
                "Existing decoded edge samples reused; original RIFF tiles retained",
                "WorldCover classes recoded for RBIO; nearest-neighbor sampling at cell centers",
            ]
            return provenance

        return _prepare_tiles(
            terrain, missing, grids, credits, "取得・変換", staging, manifest_state, progress,
        )


def prepare_flat_terrain(terrain, missing, height, biome, staging, manifest_state, progress):
    if not math.isfinite(height) or type(biome) is not int or not 0 <= biome <= 255:
        raise ExportError("平面地形の標高または土地被覆の内部設定が無効です。")
    cover = np.full((256, 256), biome, dtype=np.uint8)

    def grids(_bounds, resolution):
        return np.full((resolution, resolution), height, dtype=np.float64), cover

    def credits():
        return {
            "elevation": {"provider": "uniform", "height_m": height},
            "landcover": {"provider": "uniform", "rbio": biome},
            "processing": [
                "Uniform R16 height grid with neighboring RIFF elevations reused at shared edges",
                "Uniform R8 land cover",
            ],
        }

    return _prepare_tiles(terrain, missing, grids, credits, "平面生成", staging, manifest_state, progress)


def _prepare_tiles(terrain, missing, grids, credits, label, staging, manifest_state, progress):
    if not missing:
        return [], None
    pending = sorted(missing, key=lambda index: (index[1], index[0]))
    count = len(pending)
    outputs = []
    size = terrain.dimension
    for number, (x, y) in enumerate(pending, 1):
        progress.check()
        index = x, y
        progress.status = number - 1, count, f"地形タイル ({x}, {y}) を{label}しています…"
        bounds = x * size, y * size, (x + 1) * size, (y + 1) * size
        target = terrain.tile_path(index)
        temporary = staging / target.name
        try:
            heights, biomes = grids(bounds, terrain.resolution)
            _match_boundaries(terrain, index, heights, progress)
            low, high = _write_tile(temporary, heights, biomes)
        except (ExportError, OSError, RuntimeError, ValueError) as error:
            progress.check()
            raise ExportError(f"地形タイル ({x}, {y}) を生成できません。\n{error}") from error
        terrain.manifest["tiles"].append({"x": x, "y": y, "min": low, "max": high})
        terrain.ranges[index] = low, high
        terrain.staged[index] = temporary
        outputs.append(Output(temporary, target, expected=None))
        progress.status = number, count, "地形タイルを準備しています…"

    provenance = credits()
    outputs.append(stage_terrain_metadata(terrain, staging, manifest_state, pending, provenance, progress))
    return outputs, provenance
