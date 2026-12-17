import math
from collections import defaultdict
from dataclasses import dataclass, replace
from heapq import heappop, heappush


MIN_DISTANCE = 1e-6


class EditorError(Exception):
    pass


@dataclass(frozen=True)
class Node:
    id: str
    point: tuple
    elevation: float | None = None
    heading: float | None = None
    note: str = ""


@dataclass(frozen=True)
class Segment:
    id: str
    a: str
    b: str
    flags: int = 0
    line_name: str = ""
    operator: str = ""
    note: str = ""
    # Preserve values when editing GeoPackages saved with the former attribution fields.
    legacy_attribution: tuple[int, str] = (0, "")

    def other(self, node):
        return self.b if self.a == node else self.a

    def attributes(self):
        return self.flags, self.line_name, self.operator, self.note, self.legacy_attribution


@dataclass(frozen=True)
class Anchor:
    point: tuple
    node: str | None = None
    segment: str | None = None
    fraction: float | None = None
    heading: float | None = None



def foot(point, start, end):
    dx, dy = end[0] - start[0], end[1] - start[1]
    squared = dx * dx + dy * dy
    if squared == 0:
        return 0.0, start
    offset = ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / squared
    offset = max(0.0, min(1.0, offset))
    return offset, (start[0] + offset * dx, start[1] + offset * dy)


def count_coincident_segments(existing, incoming, progress):
    def key(ends):
        return tuple(sorted(tuple(round(value, 3) for value in point) for point in ends))

    positions = set()
    for ends in existing:
        progress.check()
        positions.add(key(ends))
    duplicates = 0
    for ends in incoming:
        progress.check()
        duplicates += key(ends) in positions
    return duplicates


class Graph:
    def __init__(self, nodes=None, segments=None, next_node=1, next_segment=1):
        self.nodes = dict(nodes or {})
        self.segments = dict(segments or {})
        self.next_node = next_node
        self.next_segment = next_segment
        self.incident = defaultdict(set)
        for segment in self.segments.values():
            self.incident[segment.a].add(segment.id)
            self.incident[segment.b].add(segment.id)

    def copy(self):
        return Graph(self.nodes, self.segments, self.next_node, self.next_segment)

    def add_node(self, point, source=None):
        if not all(math.isfinite(value) for value in point):
            raise EditorError("Nodeの座標が無効です。")
        identifier = f"N{self.next_node:06d}"
        self.next_node += 1
        self.nodes[identifier] = Node(identifier, point) if source is None else replace(
            source, id=identifier, point=point
        )
        return identifier

    def add_segment(self, a, b, source=None, *, identifier=None, line_name="", operator=""):
        self.check_connection(a, b)
        if identifier is None:
            identifier = f"S{self.next_segment:06d}"
            self.next_segment += 1
        if identifier in self.segments:
            raise EditorError(f"Segment ID {identifier} が重複しています。")
        self.segments[identifier] = Segment(
            identifier, a, b, line_name=line_name, operator=operator
        ) if source is None else replace(source, id=identifier, a=a, b=b)
        self.incident[a].add(identifier)
        self.incident[b].add(identifier)
        return identifier

    def check_connection(self, a, b, exclude=None):
        if a not in self.nodes or b not in self.nodes:
            raise EditorError("接続先のNodeが見つかりません。")
        if a == b or math.dist(self.nodes[a].point, self.nodes[b].point) < MIN_DISTANCE:
            raise EditorError("区間の両端には異なる位置のNodeを指定してください。")
        if (self.incident[a] & self.incident[b]) - {exclude}:
            raise EditorError(f"{a} と {b} の間にすでにSegmentがあります。")

    def remove_segment(self, identifier):
        segment = self.segments.pop(identifier)
        self.incident[segment.a].remove(identifier)
        self.incident[segment.b].remove(identifier)
        return segment

    def remove_orphans(self, identifiers):
        for identifier in identifiers:
            if not self.incident[identifier]:
                self.nodes.pop(identifier, None)
                self.incident.pop(identifier, None)

    def remove_segments(self, identifiers):
        ends = set()
        for identifier in identifiers:
            segment = self.remove_segment(identifier)
            ends.update((segment.a, segment.b))
        self.remove_orphans(ends)

    def remove_node(self, identifier):
        incident = sorted(self.incident[identifier])
        if len(incident) == 2:
            first, second = [self.segments[key] for key in incident]
            if first.attributes() != second.attributes():
                raise EditorError("両側のSegment属性が異なるため結合できません。")
            self.remove_segment(first.id)
            self.remove_segment(second.id)
            self.add_segment(first.other(identifier), second.other(identifier), first, identifier=first.id)
        else:
            self.remove_segments(incident)
        self.remove_orphans([identifier])

    def move_node(self, identifier, point):
        if not all(math.isfinite(value) for value in point):
            raise EditorError("移動先の座標が無効です。")
        self.nodes[identifier] = replace(self.nodes[identifier], point=point)
        for key in self.incident[identifier]:
            segment = self.segments[key]
            self.check_connection(segment.a, segment.b, key)

    def merge_nodes(self, source, target):
        if source == target:
            raise EditorError("別のNodeを接続先に指定してください。")
        old, kept = self.nodes[source], self.nodes[target]
        left = (old.elevation, old.heading, old.note or None)
        right = (kept.elevation, kept.heading, kept.note or None)
        if any(a is not None and b is not None and a != b for a, b in zip(left, right)):
            raise EditorError("Nodeの標高・方位角・備考が異なります。属性をそろえてから接続してください。")
        elevation, heading, note = (b if b is not None else a for a, b in zip(left, right))
        self.nodes[target] = replace(kept, elevation=elevation, heading=heading, note=note or "")
        for key in sorted(self.incident[source]):
            segment = self.remove_segment(key)
            a = target if segment.a == source else segment.a
            b = target if segment.b == source else segment.b
            self.add_segment(a, b, segment, identifier=key)
        self.remove_orphans([source])


    def ends(self, segment):
        return self.nodes[segment.a].point, self.nodes[segment.b].point

    def shortest_path(self, start, end):
        distances = {start: 0.0}
        previous = {}
        queue = [(0.0, start)]
        while queue:
            distance, node = heappop(queue)
            if distance != distances[node]:
                continue
            if node == end:
                nodes, segments = [end], []
                while node != start:
                    node, segment = previous[node]
                    nodes.append(node)
                    segments.append(segment)
                return nodes[::-1], segments[::-1]
            for key in self.incident.get(node, ()):
                segment = self.segments[key]
                adjacent = segment.other(node)
                length = distance + math.dist(*self.ends(segment))
                if length < distances.get(adjacent, math.inf):
                    distances[adjacent] = length
                    previous[adjacent] = node, key
                    heappush(queue, (length, adjacent))
        return None

    def split_location(self, anchor):
        segment = self.segments[anchor.segment]
        start, end = self.ends(segment)
        fraction, point = (foot(anchor.point, start, end) if anchor.fraction is None
                           else (anchor.fraction, anchor.point))
        if math.dist(point, start) <= MIN_DISTANCE:
            return segment.a, fraction, point
        if math.dist(point, end) <= MIN_DISTANCE:
            return segment.b, fraction, point
        return None, fraction, point


    def resolve(self, anchors):
        resolved = [None] * len(anchors)
        splits = defaultdict(list)
        for index, anchor in enumerate(anchors):
            if anchor.node:
                resolved[index] = anchor.node
            elif anchor.segment:
                node, fraction, point = self.split_location(anchor)
                if node is not None:
                    resolved[index] = node
                else:
                    splits[anchor.segment].append((fraction, index, point, anchor.heading))
            else:
                resolved[index] = self.add_node(anchor.point)
        for identifier, entries in splits.items():
            segment = self.remove_segment(identifier)
            previous = segment.a
            piece_id = identifier
            for _, index, point, heading in sorted(entries):
                if math.dist(point, self.nodes[previous].point) > MIN_DISTANCE:
                    node = self.add_node(point)
                    if heading is not None:
                        self.nodes[node] = replace(self.nodes[node], heading=heading)
                    self.add_segment(previous, node, segment, identifier=piece_id)
                    previous, piece_id = node, None
                resolved[index] = previous
            self.add_segment(previous, segment.b, segment, identifier=piece_id)
        return resolved

