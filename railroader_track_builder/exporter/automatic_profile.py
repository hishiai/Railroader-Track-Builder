import math
from dataclasses import dataclass
from statistics import median

from .terrain import ExportError


@dataclass(frozen=True)
class AutomaticSettings:
    control_interval: float
    max_grade: float
    window: float
    sample_interval: float
    offset: float

    def __post_init__(self):
        for label, value in (
            ("標高制御点間隔", self.control_interval), ("最大勾配", self.max_grade),
            ("標高取得範囲", self.window), ("標高サンプリング間隔", self.sample_interval),
            ("標高オフセット", self.offset),
        ):
            if not math.isfinite(value):
                raise ExportError(f"{label}を有限の数値で指定してください。")
        if self.control_interval <= 0 or self.sample_interval <= 0:
            raise ExportError("標高制御点間隔と標高サンプリング間隔は正の値を指定してください。")
        if self.max_grade < 0 or self.window < 0:
            raise ExportError("最大勾配と標高取得範囲には0以上の値を指定してください。")


def _stations(route, spacing, progress):
    intervals = max(1, math.ceil(route.length / spacing))
    distances = [0.0]
    for index in range(1, intervals):
        progress.check()
        distance = route.snap_distance(route.length * (index / intervals))
        if distance <= distances[-1] or distance >= route.length:
            raise ExportError(f"{route.label} の標高制御点が近すぎて位置を区別できません。")
        distances.append(distance)
    distances.append(route.length)
    return distances


def _sample_stations(center, route, settings):
    length = route.length
    yield center
    half = settings.window / 2
    if route.closed:
        half = min(half, length / 2)
    else:
        half = min(half, max(center, length - center))
    for index in range(1, math.floor(half / settings.sample_interval) + 1):
        offset = index * settings.sample_interval
        before, after = center - offset, center + offset
        if route.closed:
            yield before % length
            if offset < length / 2:
                yield after % length
        else:
            if before >= 0:
                yield before
            if after <= length:
                yield after


def _ground_target(route, station, terrain, settings, progress):
    heights = []
    for distance in _sample_stations(station, route, settings):
        progress.check()
        x, z = route.point_at(distance)
        try:
            height = terrain.height_at(x, z)
        except (ExportError, OSError) as error:
            raise ExportError(
                f"{route.label} の {distance / 1000:.6f} km（X={x:.3f} m、Z={z:.3f} m）"
                f"で地形標高を取得できません。\n{error}"
            ) from error
        if not math.isfinite(height):
            raise ExportError(f"{route.label} の {distance / 1000:.6f} km で地形標高が無効です。")
        heights.append(height)
    return median(heights)


def _within_grade(first, second, horizontal, max_grade):
    allowed = horizontal * (max_grade / 1000)
    roundoff = 16 * max(math.ulp(first), math.ulp(second), math.ulp(allowed))
    return abs(second - first) <= allowed + roundoff
