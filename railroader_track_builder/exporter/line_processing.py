from collections import defaultdict
from dataclasses import dataclass

from qgis.core import (
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsCsException,
    QgsExpression,
    QgsFeatureRequest,
    QgsGeometry,
    QgsProject,
    QgsRectangle,
    QgsTopologyPreservingSimplifier,
    QgsVariantUtils,
    QgsVectorLayer,
)

from .line_merge import LinePart, merge_lines, remove_duplicates, xy, xyz
from .terrain import ExportError


@dataclass
class ExportOptions:
    selection: str
    routes: tuple
    companies: tuple
    extent_mode: str
    canvas_extent: tuple | None
    merge: bool
    join_distance: float
    deduplicate: bool
    simplify_distance: float
    max_spacing: float


def n02_fields(layer):
    if not isinstance(layer, QgsVectorLayer):
        return {}
    names = {field.name().upper(): field.name() for field in layer.fields()}
    return {key: names[key] for key in ("N02_001", "N02_002", "N02_003", "N02_004") if key in names}


def import_fields(layer):
    fields = n02_fields(layer)
    names = {field.name().upper(): field.name() for field in layer.fields()}
    for n02, generic in (("N02_003", "LINE_NAME"), ("N02_004", "OPERATOR")):
        if n02 not in fields and generic in names:
            fields[n02] = names[generic]
    return fields


def _attribute(feature, name):
    value = feature[name]
    return None if QgsVariantUtils.isNull(value) else str(value)


def route_candidates(layer, fields, progress):
    route_field = fields.get("N02_003")
    company_field = fields.get("N02_004")
    attributes = [name for name in (route_field, company_field) if name]
    request = QgsFeatureRequest().setFlags(Qgis.FeatureRequestFlag.NoGeometry)
    request.setSubsetOfAttributes(attributes, layer.fields())
    request.setFeedback(progress.feedback)
    routes, companies = set(), set()
    for count, feature in enumerate(layer.getFeatures(request), 1):
        if count % 1000 == 0:
            progress.set_label(f"抽出候補を読み込んでいます… {count:,} 地物を確認")
        progress.check()
        for name, choices in ((route_field, routes), (company_field, companies)):
            if name:
                value = _attribute(feature, name)
                if value and value.strip():
                    choices.add(value)
    progress.check(force=True)
    return routes, companies


def _feature_request(layer, fields, options, bounds, progress):
    request = QgsFeatureRequest()
    request.setFeedback(progress.feedback)
    request.setSubsetOfAttributes(list(fields.values()), layer.fields())
    if bounds is not None:
        request.setFilterRect(bounds)
    selection_required = options.selection == "selected" or options.extent_mode == "selected"
    conditions = []
    if selection_required:
        ids = layer.selectedFeatureIds()
        if not ids:
            raise ExportError("入力レイヤーに選択中の地物がありません。")
        if options.selection in ("route", "company", "both"):
            conditions.append("$id IN (" + ", ".join(str(fid) for fid in ids) + ")")
        else:
            request.setFilterFids(ids)
    if options.selection in ("route", "both"):
        conditions.append(_field_condition(fields.get("N02_003"), options.routes, "路線名"))
    if options.selection in ("company", "both"):
        conditions.append(_field_condition(fields.get("N02_004"), options.companies, "運営会社名"))
    if conditions:
        request.setFilterExpression(" AND ".join(conditions))
    return request


def _field_condition(name, values, label):
    if not name or not values:
        raise ExportError(f"{label}を選択してください。")
    field = QgsExpression.quotedColumnRef(name)
    choices = ", ".join(QgsExpression.quotedValue(value) for value in values)
    return f"{field} IN ({choices})"


def _transform(source, destination, label):
    if not source.isValid() or not destination.isValid():
        raise ExportError(f"{label}の座標参照系（CRS）が無効です。")
    transform = QgsCoordinateTransform(source, destination, QgsProject.instance())
    if not transform.isValid():
        raise ExportError(f"{label}の座標変換を設定できません。")
    return transform


def _reproject(geometry, transform, label, direction=Qgis.TransformDirection.Forward):
    try:
        result = geometry.transform(transform, direction)
    except QgsCsException as error:
        raise ExportError(f"{label}の座標を変換できません。\n{error}") from error
    if result != Qgis.GeometryOperationResult.Success or not geometry.boundingBox().isFinite():
        raise ExportError(f"{label}の座標を変換できません。変換後の座標が無効です。")


def _line_geometries(geometry):
    if geometry.isEmpty():
        return
    if geometry.isMultipart() or geometry.wkbType() == Qgis.WkbType.GeometryCollection:
        for part in geometry.asGeometryCollection():
            yield from _line_geometries(part)
    elif geometry.type() == Qgis.GeometryType.Line:
        yield geometry


def _overlay_result(result, label):
    if result.lastError():
        raise ExportError(f"{label}の範囲処理に失敗しました。\n{result.lastError()}")
    return result


class _Mask:
    def __init__(self, geometry):
        self.geometry = geometry
        self.bounds = geometry.boundingBox()
        self.engine = QgsGeometry.createGeometryEngine(geometry.constGet())
        self.engine.prepareGeometry()

    def outside(self, line, label):
        if self.engine.contains(line.constGet()):
            return QgsGeometry()
        return _overlay_result(line.difference(self.geometry), label)

    def covers(self, line, label):
        return self.bounds.contains(line.boundingBox()) and self.outside(line, label).isEmpty()

    def clip(self, line, label):
        if self.covers(line, label):
            yield line
        elif self.engine.intersects(line.constGet()):
            overlap = _overlay_result(line.intersection(self.geometry), label)
            yield from _line_geometries(overlap)


def tile_mask(indices, size, progress):
    rows = defaultdict(list)
    for x, z in indices:
        progress.check()
        rows[z].append(x)
    if not rows:
        return None

    strips = []
    for z, columns in rows.items():
        progress.check()
        columns.sort()
        start = end = columns[0]
        for column in columns[1:]:
            if column != end + 1:
                strips.append(QgsGeometry.fromRect(QgsRectangle(
                    start * size, z * size, (end + 1) * size, (z + 1) * size,
                )))
                start = column
            end = column
        strips.append(QgsGeometry.fromRect(QgsRectangle(
            start * size, z * size, (end + 1) * size, (z + 1) * size,
        )))
    mask = _overlay_result(QgsGeometry.unaryUnion(strips), "地形タイル")
    if mask.isEmpty():
        raise ExportError("生成済みの地形範囲を作成できません。")
    return _Mask(mask)


def available_tiles(terrain, progress):
    result = set()
    for index in terrain.ranges:
        progress.check()
        if terrain.has_tile(index):
            result.add(index)
    return result


class Projection:
    def __init__(self, layer_crs, terrain, canvas_extent):
        self.wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
        self.to_wgs84 = _transform(layer_crs, self.wgs84, "入力レイヤーからWGS84への変換")
        self.to_local = None
        if terrain is not None:
            self.set_origin(terrain.latitude, terrain.longitude)
        self.window = None
        if canvas_extent:
            rectangle, canvas_crs = canvas_extent
            if rectangle.isEmpty() or not rectangle.isFinite():
                raise ExportError("有効な出力範囲を指定してください。")
            self.to_canvas = _transform(self.wgs84, canvas_crs, "キャンバス範囲")
            self.window = _Mask(QgsGeometry.fromRect(rectangle))

    def set_origin(self, latitude, longitude):
        local = QgsCoordinateReferenceSystem.fromProj(
            f"+proj=aeqd +lat_0={latitude} +lon_0={longitude} "
            "+datum=WGS84 +units=m +no_defs +type=crs"
        )
        self.to_local = _transform(self.wgs84, local, "地形原点を基準とするAEQD")

    def project(self, geometry, label):
        _reproject(geometry, self.to_local, label)

    def to_geographic(self, geometry, label):
        _reproject(geometry, self.to_local, label, Qgis.TransformDirection.Reverse)

    def request_bounds(self, coverage, extent_mode):
        reverse = Qgis.TransformDirection.Reverse
        try:
            if self.window:
                degrees = self.to_canvas.transformBoundingBox(self.window.bounds, reverse)
            elif extent_mode == "terrain" and coverage is not None:
                degrees = self.to_local.transformBoundingBox(coverage.bounds, reverse)
            else:
                return None
            bounds = self.to_wgs84.transformBoundingBox(degrees, reverse)
        except QgsCsException:
            # This bounding box only narrows provider reads. Exact clipping still follows.
            return None
        if bounds.isEmpty() or not bounds.isFinite():
            return None
        bounds.grow(max(bounds.width(), bounds.height()) * 1e-6)
        return bounds

    def clip_in_canvas(self, line, label):
        if self.window is None:
            yield line, (True, True)
            return
        canvas_line = QgsGeometry(line)
        _reproject(canvas_line, self.to_canvas, label)
        if self.window.bounds.contains(canvas_line.boundingBox()):
            yield line, (True, True)
            return
        canvas_curve = canvas_line.constGet()
        geographic_curve = line.constGet()
        original_ends = {
            xy(canvas_curve.startPoint()): geographic_curve.startPoint(),
            xy(canvas_curve.endPoint()): geographic_curve.endPoint(),
        }
        for part in self.window.clip(canvas_line, label):
            curve = part.constGet()
            start = original_ends.get(xy(curve.startPoint()))
            end = original_ends.get(xy(curve.endPoint()))
            last = curve.numPoints() - 1
            _reproject(part, self.to_canvas, label, Qgis.TransformDirection.Reverse)
            # Keep shared source endpoints exact after the canvas CRS round trip.
            if start is not None:
                part.moveVertex(start, 0)
            if end is not None:
                part.moveVertex(end, last)
            yield part, (start is not None, end is not None)

    def inside_window(self, line, label):
        if self.window is None:
            return True
        canvas_line = QgsGeometry(line)
        _reproject(canvas_line, self.to_local, label, Qgis.TransformDirection.Reverse)
        _reproject(canvas_line, self.to_canvas, label)
        return self.window.covers(canvas_line, label)


def _source_lines(layer, fields, request, projection, progress):
    for feature in layer.getFeatures(request):
        progress.check()
        geometry = feature.geometry()
        if geometry.isEmpty():
            continue
        label = f"地物 ID {feature.id()}"
        if geometry.type() != Qgis.GeometryType.Line:
            raise ExportError(f"{label} にライン形状が必要です。")
        if geometry.requiresConversionToStraightSegments():
            geometry.convertToStraightSegment()
        _reproject(geometry, projection.to_wgs84, label)
        group = tuple(_attribute(feature, name) for name in fields.values())
        route_field = fields.get("N02_003")
        if route_field and not (_attribute(feature, route_field) or "").strip():
            group = None
        for number, line in enumerate(_line_geometries(geometry), 1):
            part_label = f"{label}、パート {number}"
            for piece, joinable in projection.clip_in_canvas(line, part_label):
                progress.check()
                if projection.to_local is not None:
                    projection.project(piece, part_label)
                piece.removeDuplicateNodes()
                if piece.length() > 0:
                    curve = piece.constGet()
                    closed = xyz(curve.startPoint()) == xyz(curve.endPoint())
                    yield LinePart(piece, part_label, group, joinable, closed)


def _require_terrain(mask, line):
    outside = mask.outside(line.geometry, line.label)
    if not outside.isEmpty():
        point = next(outside.vertices())
        raise ExportError(
            f"{line.label} が生成済みの地形範囲外を通ります。\n"
            f"範囲外区間の境界または頂点 X={point.x():.3f} m、Z={point.y():.3f} m"
        )


def _simplify(geometry, simplifier, line, coverage, projection):
    candidate = simplifier.simplify(geometry)
    if candidate.isEmpty() or candidate.isMultipart():
        return geometry
    before, after = geometry.constGet(), candidate.constGet()
    if xy(before.startPoint()) != xy(after.startPoint()) or xy(before.endPoint()) != xy(after.endPoint()):
        return geometry
    if coverage is not None and not coverage.covers(candidate, line.label):
        return geometry
    if not projection.inside_window(candidate, line.label):
        return geometry
    return candidate


def layer_crs(layer):
    if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
        raise ExportError("有効なラインレイヤーを選んでください。")
    if not layer.crs().isValid():
        raise ExportError("入力レイヤーの座標参照系（CRS）を設定してください。")
    return layer.crs()


def collect_lines(layer, options, projection, progress, coverage=None, fields=None):
    bounds = projection.request_bounds(coverage, options.extent_mode)
    fields = import_fields(layer) if fields is None else fields
    request = _feature_request(layer, fields, options, bounds, progress)
    request.addOrderBy("$id")
    lines = []
    for line in _source_lines(layer, fields, request, projection, progress):
        if coverage is not None:
            if options.extent_mode != "terrain":
                _require_terrain(coverage, line)
            elif not coverage.engine.intersects(line.geometry.constGet()):
                continue
        lines.append(line)
    if not lines:
        raise ExportError("指定した条件と範囲に出力できるラインがありません。")
    return lines


def connect_lines(lines, options, projection, progress, coverage=None):
    if options.deduplicate:
        progress.phase("重複する線形を整理しています…", 0, 40)
        lines = remove_duplicates(lines, progress)
    if options.merge:
        progress.phase("連続するラインを結合しています…", 40, 100)

        def can_snap(geometry):
            return (
                (coverage is None or coverage.covers(geometry, "端点結合"))
                and projection.inside_window(geometry, "端点結合")
            )

        lines = list(merge_lines(lines, options.join_distance, can_snap, progress))
    if options.deduplicate and options.merge:
        progress.phase("結合後の重複を整理しています…", 90, 100)
        lines = remove_duplicates(lines, progress)
    return lines


def _generated_coverage(terrain, progress):
    coverage = tile_mask(available_tiles(terrain, progress), terrain.dimension, progress)
    if coverage is None:
        raise ExportError("Terrain.jsonに対応する地形RIFFファイルがありません。")
    return coverage


def require_track_coverage(terrain, lines, progress):
    coverage = _generated_coverage(terrain, progress)
    for line in lines:
        progress.check()
        _require_terrain(coverage, line)
