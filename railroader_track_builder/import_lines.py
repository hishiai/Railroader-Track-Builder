import math
import re

from qgis.core import (
    QgsCoordinateReferenceSystem, QgsTopologyPreservingSimplifier,
)

from .exporter.line_merge import xy
from .exporter.line_processing import Projection, _simplify, collect_lines, connect_lines, import_fields, layer_crs, n02_fields
from .exporter.project import complete_n02_source, n02_source_details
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


def source_attribution(layer, credits):
    if "N02_003" not in n02_fields(layer):
        return credits, ""
    origin = layer.source().partition("|")[0]
    marks = re.findall(r"(?:^|[/\\])N02-((?:19|20)\d{2}|\d{2})(?=[_./\\-])", origin, re.IGNORECASE)
    years = {int(mark) + (2000 if len(mark) == 2 else 0) for mark in marks}
    inferred_year = next(iter(years)) if len(years) == 1 else None
    credits = complete_n02_source(credits, inferred_year)
    year, url = n02_source_details(credits)
    if year and url:
        return credits, f"N02の出典 {year}年度のデータページを記録します。"
    return credits, "N02の使用年度とデータページのURLを［出典の補足］に入力してください。"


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


def append_graph(existing, imported):
    if not existing.nodes.keys().isdisjoint(imported.nodes) or not existing.segments.keys().isdisjoint(imported.segments):
        raise EditorError("取り込み先のIDが変更されました。GeoPackageを開き直してください。")
    return Graph(
        existing.nodes | imported.nodes, existing.segments | imported.segments,
        imported.next_node, imported.next_segment,
    )
