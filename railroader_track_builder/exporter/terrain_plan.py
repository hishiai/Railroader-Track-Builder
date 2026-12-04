import math
import os
from dataclasses import dataclass

from qgis.core import (
    QgsCategorizedSymbolRenderer,
    QgsFeature,
    QgsField,
    QgsFillSymbol,
    QgsGeometry,
    QgsProject,
    QgsRectangle,
    QgsRendererCategory,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QVariant

from .. import PLUGIN_ID
from .line_processing import Projection, available_tiles, tile_mask
from .terrain import ExportError


PLAN_NAME = "Track Builder 地形計画"
PLAN_PROPERTY = f"{PLUGIN_ID}/terrain_plan"


@dataclass
class TerrainPlan:
    projection: Projection
    latitude: float
    longitude: float
    dimension: int
    node_radius: float
    needed: set
    existing: set
    total_length: float
    existing_length: float
    planned_length: float
    uncovered_segment: str | None
    conflicts: list

    @property
    def missing(self):
        return self.needed - self.existing

    @property
    def radius(self):
        return max(max(abs(x), abs(y)) for x, y in self.needed)

    def summary(self):
        radius = self.radius
        area = len(self.needed) * self.dimension ** 2 / 1_000_000
        current = len(self.existing & self.needed)
        unavailable = max(0.0, self.total_length - self.existing_length)
        lines = [
            f"中心 緯度 {self.latitude:.8f}° / 経度 {self.longitude:.8f}°",
            f"正方形方式 半径 {radius:,} タイル / 全 {(2 * radius + 1) ** 2:,} 枚",
            f"Node周囲 {self.node_radius:g} mの必要タイル {len(self.needed):,} 枚 / {area:,.3f} km²",
            f"必要範囲で生成済み {current:,} 枚 / 不足 {len(self.missing):,} 枚",
            f"対象線路 {self.total_length / 1000:,.3f} km / "
            f"出力可能 {self.existing_length / 1000:,.3f} km / 不足 {unavailable / 1000:,.3f} km",
        ]
        if self.uncovered_segment is not None:
            remaining = max(0.0, self.total_length - self.planned_length)
            lines.append(f"生成後も地形が不足する線路 {remaining / 1000:,.3f} km（例 {self.uncovered_segment}）")
        if self.conflicts:
            lines.append(f"登録とRIFFが一致しない必要タイル {len(self.conflicts):,} 枚\n{self.conflicts[0]}")
        return "\n".join(lines)


def tile_rectangle(index, size):
    x, y = index
    return QgsRectangle(x * size, y * size, (x + 1) * size, (y + 1) * size)


def recommended_origin(lines, progress):
    west, east = math.inf, -math.inf
    south, north = math.inf, -math.inf
    meridian = None
    for line in lines:
        for vertex in line.geometry.vertices():
            progress.check()
            lon, lat = vertex.x(), vertex.y()
            if meridian is None:
                meridian = lon
            lon = meridian + ((lon - meridian + 180) % 360) - 180
            west, east = min(west, lon), max(east, lon)
            south, north = min(south, lat), max(north, lat)
    return (south + north) / 2, ((west + east) / 2 + 180) % 360 - 180


def _tiles_around_nodes(nodes, radius, dimension, progress):
    needed = set()
    for index, node in enumerate(nodes):
        progress.check(index, len(nodes))
        x, y = node.point
        left = math.floor(math.nextafter((x - radius) / dimension, -math.inf))
        right = math.floor((x + radius) / dimension)
        bottom = math.floor(math.nextafter((y - radius) / dimension, -math.inf))
        top = math.floor((y + radius) / dimension)
        for column in range(left, right + 1):
            progress.check()
            dx = max(column * dimension - x, x - (column + 1) * dimension, 0)
            for row in range(bottom, top + 1):
                dy = max(row * dimension - y, y - (row + 1) * dimension, 0)
                if math.hypot(dx, dy) <= radius:
                    needed.add((column, row))
    return needed


def plan_terrain(terrain, projected, node_radius, progress, *, existing_mod):
    projection, lines = projected.prepared
    latitude, longitude = terrain.latitude, terrain.longitude
    dimension = terrain.dimension
    progress.phase("Node周囲の必要タイルを算出しています…", 0, 80)
    needed = _tiles_around_nodes(projected.nodes.values(), node_radius, dimension, progress)
    if not needed:
        raise ExportError("対象Nodeの周囲に必要タイルがありません。")

    progress.phase("既存タイルと線路延長を集計しています…", 80, 100)
    existing = available_tiles(terrain, progress)
    conflicts = []
    for index in sorted(needed - existing):
        progress.check()
        path = terrain.tile_path(index)
        if index in terrain.ranges:
            conflicts.append(f"{index} は登録済みですが、有効なRIFFファイルがありません。 {path}")
        elif existing_mod and os.path.lexists(path):
            conflicts.append(f"{index} のRIFFは存在しますが、Terrain.jsonに未登録です。 {path}")
    coverage = tile_mask(existing, dimension, progress)
    planned_coverage = tile_mask(existing | needed, dimension, progress) if needed - existing else coverage
    total = 0.0
    covered = 0.0
    planned = 0.0
    uncovered_segment = None
    for line in lines:
        progress.check()
        length = line.geometry.length()
        total += length
        present = 0.0
        if coverage is not None:
            present = sum(part.length() for part in coverage.clip(line.geometry, line.label))
        covered += present
        after = present if planned_coverage is coverage else sum(
            part.length() for part in planned_coverage.clip(line.geometry, line.label)
        )
        planned += after
        if uncovered_segment is None and length - after > 1e-6:
            uncovered_segment = line.label
    return TerrainPlan(
        projection, latitude, longitude, dimension, node_radius, needed, existing,
        total, min(covered, total), min(planned, total), uncovered_segment, conflicts,
    )


def show_plan(plan, progress):
    project = QgsProject.instance()
    layer = QgsVectorLayer("Polygon?crs=EPSG:4326", PLAN_NAME, "memory")
    layer.setCustomProperty(PLAN_PROPERTY, True)
    provider = layer.dataProvider()
    provider.addAttributes([
        QgsField("tile_x", QVariant.Int), QgsField("tile_y", QVariant.Int),
        QgsField("needed", QVariant.Bool), QgsField("generated", QVariant.Bool),
        QgsField("latitude", QVariant.Double), QgsField("longitude", QVariant.Double),
        QgsField("status", QVariant.String),
    ])
    layer.updateFields()
    indices = sorted(plan.needed | plan.existing)
    batch = []
    for number, index in enumerate(indices, 1):
        progress.check(number, len(indices))
        rect = tile_rectangle(index, plan.dimension)
        center = QgsGeometry.fromPointXY(rect.center())
        plan.projection.to_geographic(center, f"タイル {index} の中心")
        center_point = center.asPoint()
        footprint = QgsGeometry.fromRect(rect).densifyByCount(4)
        plan.projection.to_geographic(footprint, f"タイル {index} の境界")
        feature = QgsFeature(layer.fields())
        feature.setGeometry(footprint)
        required = index in plan.needed
        existing = index in plan.existing
        status = ("present" if existing else "missing") if required else "outside"
        feature.setAttributes([*index, required, existing, center_point.y(), center_point.x(), status])
        batch.append(feature)
        if len(batch) >= 512 or number == len(indices):
            result = provider.addFeatures(batch)
            if not (result[0] if isinstance(result, tuple) else result):
                raise ExportError("地形計画を一時レイヤーに描画できません。")
            batch.clear()

    categories = []
    for state, color, label in (
        ("present", "76,160,90,110", "必要・生成済み"),
        ("missing", "239,148,48,145", "必要・未生成"),
        ("outside", "147,149,151,90", "生成済み・計画対象外"),
    ):
        symbol = QgsFillSymbol.createSimple({"color": color, "outline_width": "0.18"})
        categories.append(QgsRendererCategory(state, symbol, label))
    layer.setRenderer(QgsCategorizedSymbolRenderer("status", categories))
    layer.updateExtents()
    progress.check(force=True)
    for old in project.mapLayersByName(PLAN_NAME):
        if old.customProperty(PLAN_PROPERTY, False):
            project.removeMapLayer(old.id())
    project.addMapLayer(layer)
