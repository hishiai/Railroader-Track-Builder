from qgis.core import (
    QgsCategorizedSymbolRenderer, QgsFeature, QgsField, QgsGeometry, QgsMarkerSymbol,
    QgsPointXY, QgsRendererCategory, QgsVectorLayer,
)
from qgis.PyQt.QtCore import QVariant

from . import PLUGIN_ID
from .exporter.terrain import ExportError
from .import_lines import local_crs


PREVIEW_PROPERTY = f"{PLUGIN_ID}/node_preview"


def build_node_preview(graph, origin, progress):
    progress.phase("取り込むNodeのプレビューを準備しています…", 0, 100)
    layer = QgsVectorLayer("Point", "Track Builder 取り込みNodeプレビュー", "memory")
    layer.setCrs(local_crs(*origin))
    layer.setCustomProperty(PREVIEW_PROPERTY, True)
    provider = layer.dataProvider()
    if not provider.addAttributes([
        QgsField("node_id", QVariant.String), QgsField("x_m", QVariant.Double),
        QgsField("y_m", QVariant.Double), QgsField("segments", QVariant.Int),
        QgsField("kind", QVariant.String),
    ]):
        raise ExportError("Nodeプレビューレイヤーに属性を追加できません。")
    layer.updateFields()

    count = len(graph.nodes)
    junctions = 0
    batch = []
    for number, (identifier, node) in enumerate(graph.nodes.items(), 1):
        progress.check(number, count)
        x, y = node.point
        geometry = QgsGeometry.fromPointXY(QgsPointXY(x, y))
        degree = len(graph.incident[identifier])
        branch = degree >= 3
        junctions += int(branch)
        feature = QgsFeature(layer.fields())
        feature.setGeometry(geometry)
        feature.setAttributes([identifier, x, y, degree, "branch" if branch else "node"])
        batch.append(feature)
        if len(batch) == 512 or number == count:
            result = provider.addFeatures(batch)
            if not (result[0] if isinstance(result, tuple) else result):
                raise ExportError("Nodeをプレビューレイヤーに追加できません。")
            batch.clear()

    categories = []
    for key, shape, color, size, title in (
        ("node", "circle", "#ffe28a", "3.1", "取り込み予定Node"),
        ("branch", "triangle", "#ff9a3c", "5.1", "取り込み予定の分岐Node"),
    ):
        marker = QgsMarkerSymbol.createSimple({
            "name": shape, "color": color, "size": size, "outline_color": "#6b4400", "outline_width": "0.28",
        })
        categories.append(QgsRendererCategory(key, marker, title))
    layer.setRenderer(QgsCategorizedSymbolRenderer("kind", categories))
    layer.setDisplayExpression('"node_id"')
    layer.setReadOnly(True)
    layer.updateExtents()
    progress.check(force=True)
    return layer, count, junctions
