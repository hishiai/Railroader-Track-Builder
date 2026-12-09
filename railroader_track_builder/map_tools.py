import math

from qgis.core import Qgis, QgsCsException, QgsGeometry, QgsPointXY, QgsTolerance
from qgis.gui import QgsMapTool, QgsRubberBand
from qgis.PyQt.QtCore import QPointF, QRectF, Qt
from qgis.PyQt.QtGui import QColor

from .graph import Anchor, EditorError, foot


INSTRUCTIONS = {
    "select": "NodeまたはSegmentをクリックして選択します。",
    "rectangle_select": "キャンバスをドラッグして範囲を選択します。",
    "route_select": "経路の始点Nodeをクリックしてください。",
    "lay": "線路の点を順にクリックし、右クリックかEnterで確定します。",
    "branch": "既存のNodeまたはSegmentから始め、右クリックかEnterで確定します。",
    "connect": "線路を追加する両端のNodeを順にクリックします。",
    "add_node": "空いている位置をクリックしてNodeを追加します。",
    "move": "Nodeをドラッグするか、Nodeと移動先を順にクリックします。",
    "split": "分割する線路区間上の位置をクリックします。",
}
SELECTION_MODES = ("select", "rectangle_select", "route_select")


def xy(point):
    return point.x(), point.y()


class EditTool(QgsMapTool):
    def __init__(self, panel, session, mode):
        super().__init__(session.canvas)
        self.panel = panel
        self.session = session
        self.mode = mode
        self.picked = []
        self.move_press = None
        self.selection_press = None
        self.preview_type = Qgis.GeometryType.Polygon if mode == "rectangle_select" else Qgis.GeometryType.Line
        self.preview = QgsRubberBand(session.canvas, self.preview_type)
        self.preview.setColor(QColor("#f39c12"))
        self.preview.setWidth(3)
        self.preview.setLineStyle(Qt.DashLine)

    @property
    def graph(self):
        return self.session.package.graph

    def activate(self):
        super().activate()
        self.panel.message(INSTRUCTIONS[self.mode])

    def deactivate(self):
        self.reset()
        super().deactivate()

    def reset(self):
        self.picked.clear()
        self.move_press = None
        self.selection_press = None
        self.preview.reset(self.preview_type)

    def dispose(self):
        self.session.canvas.scene().removeItem(self.preview)
        self.deleteLater()

    def on_canvas(self, point):
        return xy(self.canvas().mapSettings().layerToMapCoordinates(self.session.nodes, QgsPointXY(*point)))

    def on_track(self, point):
        return xy(self.canvas().mapSettings().mapToLayerCoordinates(self.session.nodes, point))

    def anchor(self, point, *, nodes=True, segments=True):
        canvas = self.canvas()
        settings = canvas.mapSettings()
        tolerance = max(QgsTolerance.vertexSearchRadius(settings), settings.mapUnitsPerPixel())
        locator = canvas.snappingUtils()
        visible = canvas.layers()
        if nodes and self.session.nodes in visible:
            hits = []
            for match in locator.locatorForLayer(self.session.nodes).verticesInRect(point, tolerance):
                key = f"N{match.featureId():06d}"
                distance = math.dist(xy(point), xy(match.point()))
                if key in self.graph.nodes and distance <= tolerance:
                    hits.append((distance, key))
            if hits:
                key = min(hits)[1]
                return Anchor(self.graph.nodes[key].point, node=key)
        if segments and self.session.segments in visible:
            hits = []
            local = self.on_track(point)
            for match in locator.locatorForLayer(self.session.segments).edgesInRect(point, tolerance):
                key = f"S{match.featureId():06d}"
                segment = self.graph.segments.get(key)
                if segment is None:
                    continue
                ends = self.graph.ends(segment)
                _, projected = foot(xy(point), *map(self.on_canvas, ends))
                distance = math.dist(xy(point), projected)
                if distance <= tolerance:
                    _, snapped = foot(local, *ends)
                    hits.append((distance, key, snapped))
            if hits:
                _, key, snapped = min(hits)
                return Anchor(snapped, segment=key)
        return None

    def run(self, operation, *args):
        if not self.session.is_open():
            self.panel.stop_tool()
            self.panel.message("編集用GeoPackageを開き直してください。", warning=True)
            return
        try:
            operation(*args)
        except (EditorError, QgsCsException, OSError, RuntimeError, ValueError) as error:
            self.panel.message(str(error), warning=True)

    def canvasPressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        if self.mode == "rectangle_select":
            self.selection_press = event.pos()
        elif self.mode == "move" and not self.picked:
            self.run(self.begin_move, event.mapPoint(), event.pos())

    def begin_move(self, point, pixel):
        anchor = self.anchor(point, segments=False)
        self.move_press = (anchor, pixel) if anchor else None

    def canvasReleaseEvent(self, event):
        if event.button() == Qt.RightButton:
            if self.mode in ("lay", "branch") and self.picked:
                self.run(self.finish_lay)
            else:
                self.panel.stop_tool()
        elif event.button() == Qt.LeftButton:
            if self.mode == "rectangle_select":
                self.run(self.select_rectangle, event.pos(), event.modifiers())
            else:
                self.run(self.click, event.mapPoint(), event.pos(), event.modifiers())

    def canvasMoveEvent(self, event):
        if not self.session.is_open():
            return
        if self.mode == "rectangle_select":
            if self.selection_press is not None:
                rectangle = self.drag_rectangle(event.pos())
                corners = (rectangle.topLeft(), rectangle.topRight(), rectangle.bottomRight(), rectangle.bottomLeft())
                points = [self.toMapCoordinates(corner.toPoint()) for corner in corners]
                self.preview.reset(self.preview_type)
                self.preview.addGeometry(QgsGeometry.fromPolygonXY([points + points[:1]]), None)
            return
        if self.mode == "route_select":
            return
        try:
            point = xy(event.mapPoint())
            self.preview.reset(Qgis.GeometryType.Line)
            start = self.move_press[0] if self.move_press else None
            if self.mode == "move" and self.picked:
                start = self.picked[0]
            if start:
                for identifier in self.graph.incident.get(start.node, ()):
                    segment = self.graph.segments[identifier]
                    other = self.graph.nodes[segment.other(start.node)].point
                    self.draw_preview([self.on_canvas(other), point])
            elif self.picked:
                self.draw_preview([self.on_canvas(anchor.point) for anchor in self.picked] + [point])
        except QgsCsException:
            self.preview.reset(Qgis.GeometryType.Line)

    def draw_preview(self, points):
        geometry = QgsGeometry.fromPolylineXY([QgsPointXY(*point) for point in points])
        self.preview.addGeometry(geometry, None)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            if self.mode in SELECTION_MODES:
                self.run(self.clear_selection)
            else:
                self.panel.stop_tool()
        elif event.key() == Qt.Key_Delete:
            self.panel.delete_selection()
        elif self.mode in ("lay", "branch") and event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.run(self.finish_lay)
        elif self.mode in ("lay", "branch") and event.key() == Qt.Key_Backspace and self.picked:
            self.picked.pop()
            self.preview.reset(Qgis.GeometryType.Line)
        else:
            super().keyPressEvent(event)

    def change(self, operation):
        self.panel.change(operation)
        self.reset()

    def click(self, point, pixel, modifiers):
        if self.mode == "select":
            anchor = self.anchor(point)
            self.session.select(
                (anchor.node,) if anchor and anchor.node else (),
                (anchor.segment,) if anchor and anchor.segment else (),
                modifiers,
            )
            self.panel.message(f"選択対象 {anchor.node or anchor.segment}" if anchor else INSTRUCTIONS[self.mode])
        elif self.mode == "route_select":
            self.select_route(point, modifiers)
        elif self.mode == "add_node":
            self.change(lambda graph: graph.add_node(self.on_track(point)))
        elif self.mode == "split":
            anchor = self.anchor(point, nodes=False)
            if anchor is None:
                raise EditorError("分割するSegmentをクリックしてください。")
            if self.graph.split_location(anchor)[0] is not None:
                raise EditorError("Segmentの端点から離れた位置をクリックしてください。")
            self.change(lambda graph: graph.resolve([anchor]))
        elif self.mode == "move":
            self.move(point, pixel)
        elif self.mode == "connect":
            anchor = self.anchor(point, segments=False)
            if anchor is None:
                raise EditorError("既存Nodeをクリックしてください。")
            if self.picked:
                self.change(lambda graph: graph.add_segment(self.picked[0].node, anchor.node))
            else:
                self.picked.append(anchor)
                self.panel.message("接続先のNodeをクリックしてください。")
        else:
            anchor = self.anchor(point)
            if anchor is None and self.mode == "branch" and not self.picked:
                raise EditorError("分岐元の既存NodeまたはSegmentをクリックしてください。")
            self.picked.append(anchor or Anchor(self.on_track(point)))

    def clear_selection(self):
        self.reset()
        self.session.select()
        self.panel.message(INSTRUCTIONS[self.mode])

    def drag_rectangle(self, pixel):
        return QRectF(QPointF(self.selection_press), QPointF(pixel)).normalized()

    def select_rectangle(self, pixel, modifiers):
        if self.selection_press is None:
            return
        rectangle = self.drag_rectangle(pixel)
        self.reset()
        if rectangle.isEmpty():
            return
        settings = self.canvas().mapSettings()
        map_to_pixel = settings.mapToPixel()
        nodes = set()
        for key, node in self.graph.nodes.items():
            try:
                point = settings.layerToMapCoordinates(self.session.nodes, QgsPointXY(*node.point))
            except QgsCsException:
                continue
            screen = map_to_pixel.transform(point)
            if rectangle.contains(QPointF(screen.x(), screen.y())):
                nodes.add(key)
        segments = {
            key for node in nodes for key in self.graph.incident.get(node, ())
            if self.graph.segments[key].other(node) in nodes
        }
        self.session.select(nodes, segments, modifiers)

    def select_route(self, point, modifiers):
        anchor = self.anchor(point, segments=False)
        if anchor is None:
            raise EditorError("既存Nodeをクリックしてください。")
        if not self.picked:
            self.picked.append(anchor)
            self.panel.message(f"始点 {anchor.node}。経路の終点Nodeをクリックしてください。")
            return
        start = self.picked[0].node
        if start == anchor.node:
            raise EditorError("始点と異なる終点Nodeを指定してください。")
        route = self.graph.shortest_path(start, anchor.node)
        if route is None:
            raise EditorError("始点と終点の間に接続された経路がありません。")
        self.session.select(*route, modifiers=modifiers)
        self.reset()
        self.panel.message(INSTRUCTIONS[self.mode])

    def move(self, point, pixel):
        if self.picked:
            identifier = self.picked[0].node
        elif self.move_press:
            anchor, press = self.move_press
            self.move_press = None
            if math.dist(xy(press), xy(pixel)) < 3:
                self.picked.append(anchor)
                self.panel.message("移動先をクリックしてください。")
                return
            identifier = anchor.node
        else:
            raise EditorError("移動するNodeをクリックしてください。")
        self.change(lambda graph: graph.move_node(identifier, self.on_track(point)))

    def finish_lay(self):
        if len(self.picked) < 2:
            raise EditorError("線路を確定するには2点以上を指定してください。")

        def lay(graph):
            nodes = graph.resolve(self.picked)
            for first, second in zip(nodes, nodes[1:]):
                graph.add_segment(first, second)

        self.change(lay)
