import math
import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from osgeo import gdal, ogr, osr

from .graph import EditorError, Graph, Node, Segment


NODES = "nodes"
SEGMENTS = "segments"
METADATA = "track_builder_metadata"
SCHEMA = 1

NODE_FIELDS = (
    ("node_id", ogr.OFTString), ("elevation", ogr.OFTReal),
    ("heading", ogr.OFTReal), ("note", ogr.OFTString),
)
SEGMENT_FIELDS = (
    ("segment_id", ogr.OFTString), ("start_node", ogr.OFTString),
    ("end_node", ogr.OFTString), ("flags", ogr.OFTInteger64),
    ("line_name", ogr.OFTString), ("operator", ogr.OFTString), ("note", ogr.OFTString),
)
META_FIELDS = (
    ("schema_version", ogr.OFTInteger), ("origin_latitude", ogr.OFTReal),
    ("origin_longitude", ogr.OFTReal), ("next_node", ogr.OFTInteger64),
    ("next_segment", ogr.OFTInteger64), ("revision", ogr.OFTInteger64),
)


def fid(identifier):
    return int(identifier[1:])


def check_result(result, message):
    if result != ogr.OGRERR_NONE:
        detail = gdal.GetLastErrorMsg()
        raise EditorError(f"{message}\n{detail}" if detail else message)


def insert_layer(dataset, name, kind, fields, srs=None):
    layer = dataset.CreateLayer(name, srs, kind)
    if layer is None:
        raise EditorError(f"{name} テーブルを作成できません。")
    for key, field_type in fields:
        field = ogr.FieldDefn(key, field_type)
        if key not in ("elevation", "heading"):
            field.SetNullable(False)
        if key in ("node_id", "segment_id"):
            field.SetUnique(True)
        if key == "flags":
            field.SetDefault("0")
        check_result(layer.CreateField(field), f"{key} フィールドを作成できません。")
    return layer


@contextmanager
def transaction(dataset):
    check_result(dataset.StartTransaction(), "GeoPackageの編集を開始できません。")
    try:
        yield
        check_result(dataset.CommitTransaction(), "GeoPackageに保存できません。")
    except BaseException:
        dataset.RollbackTransaction()
        raise


def feature(layer, number, fields, points=()):
    row = ogr.Feature(layer.GetLayerDefn())
    check_result(row.SetFID(number), "地物IDを設定できません。")
    for key, value in fields.items():
        if value is None:
            row.SetFieldNull(key)
        else:
            row.SetField(key, value)
    if points:
        geometry = ogr.Geometry(ogr.wkbPoint if len(points) == 1 else ogr.wkbLineString)
        for x, y in points:
            geometry.AddPoint_2D(x, y)
        check_result(row.SetGeometry(geometry), "地物の形状を設定できません。")
    return row


def node_feature(layer, node):
    return feature(layer, fid(node.id), {
        "node_id": node.id, "elevation": node.elevation, "heading": node.heading, "note": node.note,
    }, (node.point,))


def segment_feature(layer, graph, segment):
    fields = {
        "segment_id": segment.id, "start_node": segment.a, "end_node": segment.b,
        "flags": segment.flags, "line_name": segment.line_name, "operator": segment.operator,
        "note": segment.note,
    }
    if layer.GetLayerDefn().GetFieldIndex("source") >= 0:
        fields["n02"], fields["source"] = segment.legacy_attribution
    return feature(layer, fid(segment.id), fields, graph.ends(segment))

def write_feature(layer, row, exists=False):
    result = layer.SetFeature(row) if exists else layer.CreateFeature(row)
    check_result(result, f"{layer.GetName()} の地物 {row.GetFID()} を保存できません。")


def differences(before, after):
    return {
        key: (before.get(key), after.get(key)) for key in before.keys() | after.keys()
        if before.get(key) != after.get(key)
    }


@dataclass
class Edit:
    nodes: dict
    segments: dict

    @classmethod
    def between(cls, before, after):
        return cls(differences(before.nodes, after.nodes), differences(before.segments, after.segments))

    def restored(self, graph, index):
        nodes, segments = graph.nodes.copy(), graph.segments.copy()
        for changes, records in ((self.nodes, nodes), (self.segments, segments)):
            for key, values in changes.items():
                value = values[index]
                if value is None:
                    records.pop(key, None)
                else:
                    records[key] = value
        return Graph(nodes, segments, graph.next_node, graph.next_segment)


class Package:
    def __init__(self, path, graph, latitude, longitude, revision):
        self.path = Path(path).resolve()
        self.graph = graph
        self.latitude = latitude
        self.longitude = longitude
        self.revision = revision
        self.undo_stack = []
        self.redo_stack = []

    @classmethod
    def create(cls, path, graph, crs, latitude, longitude):
        path = Path(path).resolve()
        if path.exists():
            raise EditorError("既存のGeoPackageと異なるファイル名を指定してください。")
        package = cls(path, graph, latitude, longitude, 0)
        with TemporaryDirectory(prefix="railroader-track-builder-", dir=path.parent) as staging:
            staged = Path(staging) / path.name
            dataset = ogr.GetDriverByName("GPKG").CreateDataSource(str(staged))
            if dataset is None:
                raise EditorError("GeoPackageを作成できません。")
            try:
                srs = osr.SpatialReference()
                check_result(srs.ImportFromWkt(crs.toWkt()), "AEQD座標参照系を保存できません。")
                nodes = insert_layer(dataset, NODES, ogr.wkbPoint, NODE_FIELDS, srs)
                segments = insert_layer(dataset, SEGMENTS, ogr.wkbLineString, SEGMENT_FIELDS, srs)
                metadata = insert_layer(dataset, METADATA, ogr.wkbNone, META_FIELDS)
                with transaction(dataset):
                    for node in graph.nodes.values():
                        write_feature(nodes, node_feature(nodes, node))
                    for segment in graph.segments.values():
                        write_feature(segments, segment_feature(segments, graph, segment))
                    write_feature(metadata, package.metadata_row(metadata, graph, 0))
            finally:
                result = dataset.Close()
            if result != gdal.CE_None:
                raise EditorError("GeoPackageの作成を完了できませんでした。")
            if os.name == "nt":
                os.rename(staged, path)
            else:
                os.link(staged, path)
        return package

    @classmethod
    def open(cls, path):
        dataset = gdal.OpenEx(str(path), gdal.OF_VECTOR | gdal.OF_READONLY, ["GPKG"])
        if dataset is None:
            raise EditorError("GeoPackageを開けません。")
        try:
            _, row = cls.read_metadata(dataset)
            node_layer = dataset.GetLayerByName(NODES)
            segment_layer = dataset.GetLayerByName(SEGMENTS)
            if node_layer is None or segment_layer is None:
                raise EditorError("NodeとSegmentのレイヤーがそろっていません。")
            latitude, longitude = row["origin_latitude"], row["origin_longitude"]
            if latitude is None or longitude is None or not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
                raise EditorError("GeoPackageのAEQD原点が無効です。")
            expected_crs = osr.SpatialReference()
            check_result(expected_crs.ImportFromProj4(
                f"+proj=aeqd +lat_0={latitude} +lon_0={longitude} +datum=WGS84 +units=m +no_defs +type=crs"
            ), "GeoPackageの座標参照系を再現できません。")
            for layer in (node_layer, segment_layer):
                saved_crs = layer.GetSpatialRef()
                if saved_crs is None or not saved_crs.IsSame(expected_crs, ["IGNORE_DATA_AXIS_TO_SRS_AXIS_MAPPING=YES"]):
                    raise EditorError(f"{layer.GetName()} の座標参照系が保存されたAEQD原点と一致しません。")
            graph = Graph(next_node=row["next_node"], next_segment=row["next_segment"])
            for item in node_layer:
                identifier = item["node_id"]
                ensure_identifier(identifier, "N", item.GetFID(), graph.next_node)
                geometry = item.GetGeometryRef()
                if geometry is None or geometry.IsEmpty() or geometry.GetGeometryName() != "POINT":
                    raise EditorError(f"{identifier} のNode形状が無効です。")
                point = (geometry.GetX(), geometry.GetY())
                elevation, heading = item["elevation"], item["heading"]
                if any(not math.isfinite(number) for number in (*point, elevation, heading) if number is not None):
                    raise EditorError(f"{identifier} の座標または数値属性が無効です。")
                graph.nodes[identifier] = Node(identifier, point, elevation, heading, item["note"])
            legacy_attribution = segment_layer.GetLayerDefn().GetFieldIndex("source") >= 0
            for item in segment_layer:
                identifier = item["segment_id"]
                ensure_identifier(identifier, "S", item.GetFID(), graph.next_segment)
                a, b, flags = item["start_node"], item["end_node"], item["flags"]
                if not isinstance(flags, int):
                    raise EditorError(f"{identifier} のflagsに整数が必要です。")
                graph.check_connection(a, b)
                geometry = item.GetGeometryRef()
                expected = [graph.nodes[key].point for key in (a, b)]
                if (geometry is None or geometry.GetGeometryName() != "LINESTRING"
                        or geometry.GetPointCount() != 2
                        or [geometry.GetPoint(i)[:2] for i in range(2)] != expected):
                    raise EditorError(f"{identifier} の線形と両端のNodeが一致しません。")
                source = Segment(
                    identifier, a, b, flags, item["line_name"], item["operator"], item["note"],
                    (item["n02"], item["source"]) if legacy_attribution else (0, ""),
                )
                graph.add_segment(a, b, source, identifier=identifier)
            return cls(path, graph, latitude, longitude, row["revision"])
        finally:
            dataset.Close()

    @staticmethod
    def read_metadata(dataset):
        metadata = dataset.GetLayerByName(METADATA)
        row = metadata.GetFeature(1) if metadata is not None else None
        if row is None or row["schema_version"] != SCHEMA:
            raise EditorError("Railroader Track Builderで保存したGeoPackageを指定してください。")
        return metadata, row

    def metadata_row(self, layer, graph, revision):
        return feature(layer, 1, {
            "schema_version": SCHEMA, "origin_latitude": self.latitude,
            "origin_longitude": self.longitude, "next_node": graph.next_node,
            "next_segment": graph.next_segment, "revision": revision,
        })

    def check_metadata(self, row):
        if (
            row["revision"], row["origin_latitude"], row["origin_longitude"],
            row["next_node"], row["next_segment"],
        ) != (
            self.revision, self.latitude, self.longitude, self.graph.next_node, self.graph.next_segment,
        ):
            raise EditorError("別の編集が保存されています。GeoPackageを開き直してください。")

    def confirm_saved(self):
        dataset = gdal.OpenEx(str(self.path), gdal.OF_VECTOR | gdal.OF_READONLY, ["GPKG"])
        if dataset is None:
            raise EditorError(f"保存済みのGeoPackageを開けません。\n{self.path}")
        try:
            _, row = self.read_metadata(dataset)
            self.check_metadata(row)
        finally:
            dataset.Close()

    def save_edit(self, target, *, remember=True):
        edit = Edit.between(self.graph, target)
        if not edit.nodes and not edit.segments:
            return False
        dataset = gdal.OpenEx(str(self.path), gdal.OF_VECTOR | gdal.OF_UPDATE, ["GPKG"])
        if dataset is None:
            raise EditorError("GeoPackageを書き込み用に開けません。")
        revision = self.revision + 1
        try:
            with transaction(dataset):
                metadata, row = self.read_metadata(dataset)
                self.check_metadata(row)
                self.write_edit(dataset, target, edit)
                write_feature(metadata, self.metadata_row(metadata, target, revision), exists=True)
        finally:
            dataset.Close()
        self.graph, self.revision = target, revision
        if remember:
            self.undo_stack.append(edit)
            self.redo_stack.clear()
        return True

    def write_edit(self, dataset, target, edit):
        nodes = dataset.GetLayerByName(NODES)
        segments = dataset.GetLayerByName(SEGMENTS)
        redraw = set()
        for key, (_, after) in edit.segments.items():
            if after is None:
                check_result(segments.DeleteFeature(fid(key)), f"{key} を削除できません。")
        for key, (before, after) in edit.nodes.items():
            if after is not None:
                write_feature(nodes, node_feature(nodes, after), exists=before is not None)
                if before is not None and before.point != after.point:
                    redraw.update(target.incident.get(key, ()))
        for key in sorted(redraw | (edit.segments.keys() & target.segments.keys())):
            segment = target.segments[key]
            write_feature(segments, segment_feature(segments, target, segment), exists=key in self.graph.segments)
        for key, (_, after) in edit.nodes.items():
            if after is None:
                check_result(nodes.DeleteFeature(fid(key)), f"{key} を削除できません。")

    def undo(self, reverse=False):
        source, destination = (self.redo_stack, self.undo_stack) if reverse else (self.undo_stack, self.redo_stack)
        if not source:
            return False
        edit = source[-1]
        self.save_edit(edit.restored(self.graph, int(reverse)), remember=False)
        destination.append(source.pop())
        return True


def ensure_identifier(identifier, prefix, number, next_number):
    if number < 1 or number >= next_number or identifier != f"{prefix}{number:06d}":
        raise EditorError(f"{prefix} のIDまたは採番情報が無効です。")
