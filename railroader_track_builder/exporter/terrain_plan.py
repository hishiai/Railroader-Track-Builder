import math
import os
from dataclasses import dataclass

from qgis.core import (
    QgsCategorizedSymbolRenderer,
    QgsFeature,
    QgsField,
    QgsFillSymbol,
    QgsGeometry,
    QgsLineSymbol,
    QgsPalLayerSettings,
    QgsProject,
    QgsRectangle,
    QgsRendererCategory,
    QgsSingleSymbolRenderer,
    QgsVectorLayer,
    QgsVectorLayerSimpleLabeling,
)
from qgis.PyQt.QtCore import QVariant

from .. import PLUGIN_ID
from .line_processing import Projection, _line_geometries, available_tiles, tile_mask
from .terrain import ExportError


PLAN_NAME = "Track Builder 地形計画"
GAPS_NAME = "Track Builder 地形が不足する線路"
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
    add_tiles: bool
    total_length: float
    planned_length: float
    uncovered: dict
    conflicts: list

    @property
    def missing(self):
        return self.needed - self.existing

    @property
    def uncovered_segment(self):
        return next(iter(self.uncovered), None)

    def summary(self):
        current = len(self.existing & self.needed)
        additional = len(self.missing) if self.add_tiles else 0
        lines = [
            f"必要タイル {len(self.needed):,} 枚 / 生成済み {current:,} 枚 / 追加予定 {additional:,} 枚",
        ]
        if self.uncovered:
            remaining = max(0.0, self.total_length - self.planned_length)
            ids = list(self.uncovered)
            shown = "、".join(ids[:8]) + (f" ほか {len(ids) - 8:,} 本" if len(ids) > 8 else "")
            lines.append(f"出力後も地形が不足する線路 {remaining / 1000:,.3f} km / Segment {len(ids):,} 本")
            lines.append(shown)
        else:
            lines.append("出力後に地形が不足する線路はありません。")
        lines.append(f"地図の中心 緯度 {self.latitude:.8f}° / 経度 {self.longitude:.8f}°")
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


def plan_terrain(terrain, projected, node_radius, progress, *, existing_mod, add_tiles=True):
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
    planned_coverage = tile_mask(existing | needed if add_tiles else existing, dimension, progress)
    total = 0.0
    planned = 0.0
    uncovered = {}
    for line in lines:
        progress.check()
        length = line.geometry.length()
        total += length
        gaps = (
            list(_line_geometries(planned_coverage.outside(line.geometry, line.label)))
            if planned_coverage else [line.geometry]
        )
        gap_length = sum(part.length() for part in gaps)
        planned += max(0.0, length - gap_length)
        if gap_length > 1e-6:
            uncovered[line.label] = gaps
    return TerrainPlan(
        projection, latitude, longitude, dimension, node_radius, needed, existing, add_tiles,
        total, min(planned, total), uncovered, conflicts,
    )


def clear_plan_layers(project):
    ids = [layer.id() for layer in project.mapLayers().values() if layer.customProperty(PLAN_PROPERTY, False)]
    if ids:
        project.removeMapLayers(ids)


def _gap_layer(plan, progress):
    layer = QgsVectorLayer("LineString", GAPS_NAME, "memory")
    layer.setCrs(plan.projection.to_local.destinationCrs())
    layer.setCustomProperty(PLAN_PROPERTY, True)
    layer.setReadOnly(True)
    provider = layer.dataProvider()
    provider.addAttributes([QgsField("segment_id", QVariant.String)])
    layer.updateFields()
    for identifier, parts in plan.uncovered.items():
        progress.check()
        batch = []
        for part in parts:
            feature = QgsFeature(layer.fields())
            feature.setGeometry(part)
            feature.setAttributes([identifier])
            batch.append(feature)
        result = provider.addFeatures(batch)
        if not (result[0] if isinstance(result, tuple) else result):
            raise ExportError("地形が不足する線路を地図に描画できません。")
    layer.setDisplayExpression('"segment_id"')
    labels = QgsPalLayerSettings()
    labels.fieldName = "segment_id"
    layer.setLabeling(QgsVectorLayerSimpleLabeling(labels))
    layer.setLabelsEnabled(True)
    layer.setRenderer(QgsSingleSymbolRenderer(QgsLineSymbol.createSimple({
        "line_color": "183,24,79,255", "line_width": "0.95",
    })))
    layer.updateExtents()
    return layer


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
        status = ("present" if existing else "missing" if plan.add_tiles else "unavailable") if required else "outside"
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
        ("missing", "239,148,48,145", "追加予定"),
        ("unavailable", "214,95,115,125", "不足・追加なし"),
        ("outside", "147,149,151,90", "生成済み・計画対象外"),
    ):
        symbol = QgsFillSymbol.createSimple({"color": color, "outline_width": "0.18"})
        categories.append(QgsRendererCategory(state, symbol, label))
    layer.setRenderer(QgsCategorizedSymbolRenderer("status", categories))
    layer.updateExtents()
    progress.check(force=True)
    gaps = _gap_layer(plan, progress) if plan.uncovered else None
    clear_plan_layers(project)
    project.addMapLayer(layer)
    if gaps is not None:
        project.addMapLayer(gaps)
