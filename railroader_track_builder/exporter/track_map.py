import json
import math
import re

from .terrain import ExportError, read_json


def segment_direction(start, end):
    dx, dz = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dz)
    return dx / length, dz / length


def _sequence_start(prefix, entries, progress):
    pattern = re.compile(prefix + r"([0-9]{6,})")
    last = 0
    for identifier in entries:
        if progress is not None:
            progress.check()
        match = pattern.fullmatch(identifier)
        if match:
            last = max(last, int(match[1]))
    return last + 1


_TRACK_DATA = {
    "signals", "ctc", "ctcboard", "switches", "turntables", "trackspans",
    "trackspan", "stations", "industries", "timelines", "maplayers",
}
_ID_PART = re.compile(r"[\w./-]+")
_BARE_ID = re.compile(r"[\w-]+")
_SEQUENTIAL_REFERENCE = re.compile(r"(?<![A-Za-z0-9_])[NS][0-9]{6,}(?![A-Za-z0-9_])")


def _reserved_ids(document, progress):
    # Keep dangling track references from acquiring a newly created node or segment.
    pending = [document]
    reserved = set()
    while pending:
        if progress is not None:
            progress.check()
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, str):
            reserved.update(_SEQUENTIAL_REFERENCE.findall(item))
    return reserved


def _track_reference(value, ids, root, progress):
    pending = [(value, root)]
    while pending:
        progress.check()
        item, path = pending.pop()
        if isinstance(item, dict):
            for key, child in item.items():
                if path == "Map.json.graph" and key in ("nodes", "segments"):
                    continue
                child_path = f"{path}.{key}"
                if key in ids or (key.casefold() in _TRACK_DATA and isinstance(child, (dict, list)) and child):
                    return child_path
                if key.casefold() == "kind" and isinstance(child, str):
                    if child.casefold() in {"signal", "tracksignal", "turntable", "industries", "industry", "station"}:
                        return child_path
                pending.append((child, child_path))
        elif isinstance(item, list):
            pending.extend((child, f"{path}[{index}]") for index, child in enumerate(item))
        elif isinstance(item, str):
            if item in ids or any(part in ids for part in _ID_PART.findall(item)):
                return path
            if any(part in ids for part in _BARE_ID.findall(item)):
                return path
    return None


def _guard_replacement(source, document, ids, progress):
    root = source.parent.parent
    reference = _track_reference(document, ids, "Map.json", progress)
    definitions = root / "Definitions.json"
    if reference is None and definitions.is_file():
        reference = _track_reference(read_json(definitions), ids, "Definitions.json", progress)
    if reference is None:
        data_script = root / "Scripts" / "Data.rl"
        if data_script.is_file():
            reference = str(data_script)
    if reference is not None:
        raise ExportError(f"既存線路との関係を確認できない項目があります。\n置換を中止しました。対象 {reference}")


def _preserve_editor_ids(prefix, entries, blocked, next_id, progress):
    preserved = {identifier for identifier in entries if identifier not in blocked}
    blocked.update(preserved)
    result = {}
    for identifier in sorted(entries):
        progress.check()
        if identifier in preserved:
            result[identifier] = identifier
            continue
        while True:
            replacement = f"{prefix}{next_id:06d}"
            next_id += 1
            if replacement not in blocked:
                break
            progress.check()
        blocked.add(replacement)
        result[identifier] = replacement
    return result


class TrackMap:
    def __init__(self, source, elevation, replace=False, progress=None, document=None):
        self.document = read_json(source) if document is None else document
        graph = self.document.setdefault("graph", {})
        if not isinstance(graph, dict):
            raise ExportError("Map.json のgraphはJSONオブジェクトである必要があります。")
        self.nodes = graph.setdefault("nodes", {})
        self.segments = graph.setdefault("segments", {})
        if not isinstance(self.nodes, dict) or not isinstance(self.segments, dict):
            raise ExportError("Map.json のgraph.nodesとgraph.segmentsはIDで引く形式が必要です。")
        if replace and (self.nodes or self.segments):
            _guard_replacement(source, self.document, self.nodes.keys() | self.segments.keys(), progress)
            graph["nodes"] = self.nodes = {}
            graph["segments"] = self.segments = {}
        self._next_node = _sequence_start("N", self.nodes, progress)
        self._next_segment = _sequence_start("S", self.segments, progress)
        self._reserved_ids = _reserved_ids(self.document, progress)
        self.elevation = elevation
        self.node_count = 0
        self.segment_count = 0

    def horizontal_segments(self, progress):
        points = {}
        for key, node in self.nodes.items():
            progress.check()
            position = node.get("position") if isinstance(node, dict) else None
            if isinstance(position, list) and len(position) == 3 and all(
                type(value) in (int, float) and math.isfinite(value) for value in position
            ):
                points[key] = position[0], position[2]
        for segment in self.segments.values():
            progress.check()
            if isinstance(segment, dict):
                a, b = segment.get("a"), segment.get("b")
                if isinstance(a, str) and isinstance(b, str) and a in points and b in points:
                    yield points[a], points[b]

    def add_editor_graph(self, source, records, segments, progress):
        root = source.parent.parent
        blocked = self._reserved_ids | self.nodes.keys() | self.segments.keys()
        definitions = root / "Definitions.json"
        if definitions.is_file():
            with definitions.open(encoding="utf-8-sig") as stream:
                blocked.update(_reserved_ids(json.load(stream), progress))
        script = root / "Scripts" / "Data.rl"
        if script.is_file():
            blocked.update(_SEQUENTIAL_REFERENCE.findall(script.read_text(encoding="utf-8-sig")))

        node_ids = _preserve_editor_ids("N", records, blocked, self._next_node, progress)
        segment_ids = _preserve_editor_ids("S", segments, blocked, self._next_segment, progress)
        for identifier, record in records.items():
            progress.check()
            target_id = node_ids[identifier]
            self.nodes[target_id] = record
        for identifier, segment in segments.items():
            progress.check()
            record = {"a": node_ids[segment.a], "b": node_ids[segment.b]}
            if segment.flags:
                record["flags"] = segment.flags
            target_id = segment_ids[identifier]
            self.segments[target_id] = record
        self.node_count += len(records)
        self.segment_count += len(segments)
        return node_ids, segment_ids
