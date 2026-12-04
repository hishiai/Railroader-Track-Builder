import math

from qgis.core import (
    QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsCsException, QgsPointXY,
    QgsTopologyPreservingSimplifier,
)

from .exporter.line_merge import xy
from .exporter.line_processing import Projection, _simplify, collect_lines, connect_lines, import_fields, layer_crs, n02_fields
from .exporter.terrain_plan import recommended_origin
from .graph import EditorError, Graph, MIN_DISTANCE, Segment
from .import_junctions import merge_junctions
from .presets import IMPORT
from .straight_reduction import reduce_straight_nodes


def local_crs(latitude, longitude):
    crs = QgsCoordinateReferenceSystem.fromProj(
        f"+proj=aeqd +lat_0={latitude} +lon_0={longitude} +datum=WGS84 +units=m +no_defs +type=crs"
    )
    if not crs.isValid():
        raise EditorError("編集用の座標参照系を設定できません。")
    return crs


def import_graph(layer, options, origin, credits, progress, *, next_ids=(1, 1), existing_nodes=()):
    fields = import_fields(layer)
    n02 = "N02_003" in n02_fields(layer)
    projection = Projection(layer_crs(layer), None, options.canvas_extent)
    progress.phase("入力ラインを抽出しています…", 0, 25)
    lines = collect_lines(layer, options, projection, progress, fields=fields)
    if origin is None:
        origin = recommended_origin(lines, progress)
    projection.set_origin(*origin)
    progress.phase("編集用の座標に変換しています…", 25, 45)
    protected_positions = set()
    for index, line in enumerate(lines):
        progress.check(index, len(lines))
        projection.project(line.geometry, line.label)
        if IMPORT.reduce_straight_nodes and not line.closed:
            curve = line.geometry.constGet()
            protected_positions.update(junction_position(xy(point)) for point in (curve.startPoint(), curve.endPoint()))
    lines = connect_lines(lines, options, projection, progress.span(45, 65))
    graph = make_graph(lines, projection, options, fields, n02, credits, progress.span(65, 90), next_ids)
    if IMPORT.reduce_straight_nodes:
        progress.phase("直線区間のNodeを整理しています…", 90, 100)
        for node in existing_nodes:
            progress.check()
            protected_positions.add(junction_position(node.point))
        anchors = set()
        for key, node in graph.nodes.items():
            progress.check()
            if junction_position(node.point) in protected_positions:
                anchors.add(key)
        reduce_straight_nodes(graph, anchors, IMPORT, options.max_spacing, projection, progress)
    return origin, graph


def junction_position(point):
    return tuple(round(value, 3) for value in point)


def make_graph(lines, projection, options, fields, n02, credits, progress, next_ids):
    progress.phase("NodeとSegmentを生成しています…", 0, 85)
    graph = Graph(next_node=next_ids[0], next_segment=next_ids[1])
    endpoints = set()
    simplifier = None
    if not IMPORT.reduce_straight_nodes and options.simplify_distance:
        simplifier = QgsTopologyPreservingSimplifier(options.simplify_distance)
    source_endpoints = set()
    if simplifier:
        for line in lines:
            progress.check()
            if not line.closed:
                curve = line.geometry.constGet()
                source_endpoints.update(
                    junction_position(xy(point)) for point, allowed in
                    zip((curve.startPoint(), curve.endPoint()), line.joinable) if allowed
                )

    for index, line in enumerate(lines):
        progress.check(index, len(lines))
        geometry = line.geometry
        if simplifier:
            vertices = list(geometry.vertices())
            interior = vertices[:-1] if line.closed else vertices[1:-1]
            if not any(junction_position(xy(point)) in source_endpoints for point in interior):
                geometry = _simplify(geometry, simplifier, line, None, projection)
        if options.max_spacing:
            geometry = geometry.densifyByDistance(options.max_spacing)
        points = []
        for vertex in geometry.vertices():
            progress.check()
            point = xy(vertex)
            if not points or math.dist(point, points[-1]) >= MIN_DISTANCE:
                points.append(point)
        if len(points) < 2:
            continue
        closed = line.closed and len(points) > 3 and points[0] == points[-1]
        keys = [graph.add_node(point) for point in (points[:-1] if closed else points)]
        if closed:
            keys.append(keys[0])
        else:
            endpoints.update(key for key, allowed in zip((keys[0], keys[-1]), line.joinable) if allowed)
        attributes = dict(zip(fields, line.group or ()))
        source = Segment(
            "", "", "", line_name=attributes.get("N02_003") or "",
            operator=attributes.get("N02_004") or "", n02=n02, source=credits,
        )
        for a, b in zip(keys, keys[1:]):
            graph.add_segment(a, b, source)
    if not graph.segments:
        raise EditorError("指定条件で使える入力ラインがありません。")
    progress.phase("取り込んだ線形の分岐Nodeを整理しています…", 85, 100)
    merge_junctions(graph, endpoints, progress)
    return graph


def same_layout(previous, previous_origin, current, current_origin, project, progress):
    if len(previous.nodes) != len(current.nodes) or len(previous.segments) != len(current.segments):
        return False
    transform = None
    if previous_origin != current_origin:
        transform = QgsCoordinateTransform(local_crs(*previous_origin), local_crs(*current_origin), project)
    # IDs may be renumbered for the destination. Match nodes in generation order so
    # separate nodes at the same position remain distinct when comparing connections.
    node_ids = {}
    for old, new in zip(previous.nodes.values(), current.nodes.values()):
        progress.check()
        point = old.point
        if transform is not None:
            try:
                projected = transform.transform(QgsPointXY(*point))
            except QgsCsException:
                return False
            point = projected.x(), projected.y()
        if not math.isclose(math.dist(point, new.point), 0.0, abs_tol=MIN_DISTANCE):
            return False
        node_ids[old.id] = new.id
    for segment in previous.segments.values():
        progress.check()
        a, b = node_ids[segment.a], node_ids[segment.b]
        if not current.incident[a].intersection(current.incident[b]):
            return False
    return True


def append_graph(existing, imported):
    if not existing.nodes.keys().isdisjoint(imported.nodes) or not existing.segments.keys().isdisjoint(imported.segments):
        raise EditorError("取り込み先のIDが変更されました。プレビューを作り直してください。")
    return Graph(
        existing.nodes | imported.nodes, existing.segments | imported.segments,
        imported.next_node, imported.next_segment,
    )
