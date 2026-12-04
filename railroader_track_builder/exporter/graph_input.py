import math
from dataclasses import dataclass, replace

from qgis.core import Qgis, QgsGeometry, QgsPointXY

from ..graph import MIN_DISTANCE, Graph
from .line_merge import LinePart
from .line_processing import Projection, _reproject
from .terrain import ExportError


@dataclass
class ProjectedTrack:
    nodes: dict
    segments: dict
    prepared: tuple


def _connected_node_ids(graph):
    return {key for segment in graph.segments.values() for key in (segment.a, segment.b)}


def new_map_origin(graph: Graph, crs, progress):
    progress.phase("出力する線路の中心付近からマップ原点を選んでいます…", 0, 100)
    connected = _connected_node_ids(graph)
    west = south = math.inf
    east = north = -math.inf
    for identifier in connected:
        progress.check()
        x, z = graph.nodes[identifier].point
        west, east = min(west, x), max(east, x)
        south, north = min(south, z), max(north, z)
    center = (west + east) / 2, (south + north) / 2

    def from_center(identifier):
        progress.check()
        return math.dist(graph.nodes[identifier].point, center), identifier

    anchor = min(connected, key=from_center)
    projection = Projection(crs, None, None)
    geographic = _geographic_point(graph.nodes[anchor].point, projection, anchor).asPoint()
    return geographic.y(), geographic.x()


def project_graph(graph: Graph, source_origin, crs, terrain, progress):
    progress.phase("編集中のNodeとSegmentをゲーム座標に変換しています…", 0, 100)
    projection = Projection(crs, terrain, None)
    if terrain is None:
        projection.set_origin(*source_origin)
    same_origin = terrain is None or source_origin == (terrain.latitude, terrain.longitude)
    segments = graph.segments
    connected = _connected_node_ids(graph)
    nodes = {}
    total = len(connected) + len(segments)
    for index, (identifier, node) in enumerate(graph.nodes.items()):
        progress.check(index, len(graph.nodes) + len(segments))
        if identifier not in connected:
            continue
        point = _project_point(node.point, projection, identifier, same_origin)
        heading = node.heading
        if heading is not None and not same_origin:
            heading = _project_heading(node, point, projection, identifier)
        nodes[identifier] = replace(node, point=point, heading=heading)

    lines = []
    for index, (identifier, segment) in enumerate(segments.items(), len(connected)):
        progress.check(index, total)
        start, end = nodes[segment.a].point, nodes[segment.b].point
        if math.dist(start, end) < MIN_DISTANCE:
            raise ExportError(f"{identifier} の両端を投影後の座標で区別できません。")
        geometry = QgsGeometry.fromPolylineXY([QgsPointXY(*start), QgsPointXY(*end)])
        lines.append(LinePart(geometry, identifier, None))
    return ProjectedTrack(nodes, segments, (projection, lines))


def _geographic_point(point, projection, label):
    geometry = QgsGeometry.fromPointXY(QgsPointXY(*point))
    _reproject(geometry, projection.to_wgs84, label)
    geographic = geometry.asPoint()
    if not (-180 <= geographic.x() <= 180 and -90 <= geographic.y() <= 90):
        raise ExportError(f"{label} を有効な経緯度に変換できません。")
    restored = QgsGeometry(geometry)
    _reproject(restored, projection.to_wgs84, label, Qgis.TransformDirection.Reverse)
    original = restored.asPoint()
    if math.dist(point, (original.x(), original.y())) > 0.001:
        raise ExportError(f"{label} の座標をAEQDとWGS84の間で一意に変換できません。")
    return geometry


def _project_point(point, projection, label, same_origin=False):
    geometry = _geographic_point(point, projection, label)
    if same_origin:
        return point
    geographic = geometry.asPoint()
    projection.project(geometry, label)
    projected = geometry.asPoint()
    result = projected.x(), projected.y()
    if not all(math.isfinite(value) for value in result):
        raise ExportError(f"{label} の更新先座標が無効です。")
    projection.to_geographic(geometry, label)
    recovered = geometry.asPoint()
    east = (recovered.x() - geographic.x() + 180) % 360 - 180
    north = recovered.y() - geographic.y()
    if not math.hypot(east * math.cos(math.radians(geographic.y())), north) <= 1e-8:
        raise ExportError(f"{label} の位置を更新先のAEQDで一意に保持できません。")
    return result


def _project_heading(node, point, projection, identifier):
    # Heading is clockwise from +north in the Editor's projected grid.
    angle = math.radians(node.heading)
    x, y = node.point
    east, north = math.sin(angle), math.cos(angle)
    label = f"{identifier} の指定方位角"
    before = _project_point((x - east, y - north), projection, label)
    after = _project_point((x + east, y + north), projection, label)
    incoming = point[0] - before[0], point[1] - before[1]
    outgoing = after[0] - point[0], after[1] - point[1]
    dx, dz = after[0] - before[0], after[1] - before[1]
    if math.hypot(dx, dz) <= 1e-9 or incoming[0] * outgoing[0] + incoming[1] * outgoing[1] <= 0:
        raise ExportError(f"{label}を更新先のAEQD座標系に変換できません。")
    return math.degrees(math.atan2(dx, dz)) % 360.0
