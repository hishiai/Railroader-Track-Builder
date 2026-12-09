from pathlib import Path

from qgis.core import (
    QgsCoordinateTransform, QgsCsException, QgsExpressionContextUtils, QgsLineSymbol, QgsMarkerSymbol,
    QgsProject, QgsProviderRegistry, QgsRectangle, QgsRuleBasedRenderer, QgsSingleSymbolRenderer, QgsVectorLayer,
)
from qgis.PyQt.QtCore import Qt

from . import PLUGIN_ID
from .graph import EditorError
from .package import NODES, SEGMENTS


ROLE = f"{PLUGIN_ID}/role"
JUNCTIONS = f"{PLUGIN_ID}_junction_nodes"


def layers_from_package(project, path):
    registry = QgsProviderRegistry.instance()
    for layer in project.mapLayers().values():
        if isinstance(layer, QgsVectorLayer) and layer.isValid() and layer.providerType() == "ogr":
            filename = registry.decodeUri("ogr", layer.source()).get("path")
            if filename and filename.lower().endswith(".gpkg") and Path(filename).resolve() == path:
                yield layer


def node_style(layer):
    root = QgsRuleBasedRenderer.Rule(None)
    branch = f'array_contains(string_to_array(coalesce(@{JUNCTIONS}, \'\'), \',\'), "node_id")'
    for name, color, size, label, expression in (
        ("circle", "24,87,113,255", "2.2", "通常Node", f"NOT {branch}"),
        ("triangle", "195,43,49,255", "4.1", "分岐Node", branch),
    ):
        rule = QgsRuleBasedRenderer.Rule(QgsMarkerSymbol.createSimple({
            "name": name, "color": color, "size": size,
            "outline_color": "255,255,255,255", "outline_width": "0.22",
        }))
        rule.setLabel(label)
        rule.setFilterExpression(expression)
        root.appendChild(rule)
    layer.setRenderer(QgsRuleBasedRenderer(root))


class Session:
    def __init__(self, iface, package):
        self.canvas = iface.mapCanvas()
        self.project = QgsProject.instance()
        self.package = package
        layers = {}
        for layer in layers_from_package(self.project, package.path):
            if layer.isEditable():
                raise EditorError("編集中のレイヤーを保存してから開き直してください。")
            role = layer.customProperty(ROLE, "")
            if role in (NODES, SEGMENTS):
                layers[role] = layer
        new = {}
        for role, title in ((NODES, "Node"), (SEGMENTS, "Segment")):
            layer = layers.get(role)
            if layer is None:
                layer = QgsVectorLayer(f"{package.path.as_posix()}|layername={role}", title, "ogr")
                if not layer.isValid() or not layer.crs().isValid():
                    raise EditorError(f"{title} レイヤーを読み込めません。")
                new[role] = layers[role] = layer
            layer.setCustomProperty(ROLE, role)
            layer.setReadOnly(True)
        self.nodes, self.segments = layers[NODES], layers[SEGMENTS]
        self.layer_ids = self.nodes.id(), self.segments.id()

        if new:
            empty_project = not self.project.mapLayers()
            group = self.project.layerTreeRoot().insertGroup(0, f"Track Builder | {package.path.stem}")
            for role, layer in new.items():
                if role == NODES:
                    node_style(layer)
                else:
                    layer.setRenderer(QgsSingleSymbolRenderer(QgsLineSymbol.createSimple({
                        "line_color": "24,87,113,255", "line_width": "0.72",
                    })))
                self.project.addMapLayer(layer, False)
                group.addLayer(layer)
            if empty_project:
                self.project.setCrs(self.nodes.crs())
                if not package.graph.nodes:
                    self.canvas.setExtent(QgsRectangle(-250, -250, 250, 250))
        iface.setActiveLayer(self.segments)
        self.refresh()

    def is_open(self):
        return all(self.project.mapLayer(identifier) is not None for identifier in self.layer_ids)

    def refresh(self):
        graph = self.package.graph
        junctions = sorted(key for key, edges in graph.incident.items() if len(edges) >= 3)
        QgsExpressionContextUtils.setLayerVariable(self.nodes, JUNCTIONS, ",".join(junctions))
        for layer, prefix, records in ((self.nodes, "N", graph.nodes), (self.segments, "S", graph.segments)):
            selected = [i for i in layer.selectedFeatureIds() if f"{prefix}{i:06d}" in records]
            layer.reload()
            layer.updateExtents(True)
            layer.selectByIds(selected)
            locator = self.canvas.snappingUtils().locatorForLayer(layer)
            if locator is not None:
                locator.destroyIndex()
            layer.triggerRepaint()
        self.canvas.refresh()

    def select(self, nodes=(), segments=(), modifiers=Qt.NoModifier):
        for layer, keys in ((self.nodes, nodes), (self.segments, segments)):
            ids = {int(key[1:]) for key in keys}
            if modifiers & Qt.ControlModifier:
                ids ^= set(layer.selectedFeatureIds())
            elif modifiers & Qt.ShiftModifier:
                ids |= set(layer.selectedFeatureIds())
            layer.selectByIds(list(ids))

    def zoom_to_track(self, identifiers=None):
        nodes = self.package.graph.nodes
        if not nodes:
            return
        if identifiers is None:
            bounds = QgsRectangle(self.nodes.extent())
        else:
            points = [nodes[key].point for key in identifiers]
            if not points:
                return
            xs, ys = zip(*points)
            bounds = QgsRectangle(min(xs), min(ys), max(xs), max(ys))
        bounds.grow(max(10, 0.05 * max(bounds.width(), bounds.height())))
        transform = QgsCoordinateTransform(self.nodes.crs(), self.canvas.mapSettings().destinationCrs(), self.project)
        try:
            bounds = transform.transformBoundingBox(bounds)
        except QgsCsException:
            return
        if bounds.isFinite() and not bounds.isEmpty():
            self.canvas.setExtent(bounds)
            self.canvas.refresh()
