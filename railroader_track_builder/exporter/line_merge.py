import math
from collections import defaultdict
from dataclasses import dataclass

from qgis.core import QgsGeometry, QgsPointXY, QgsRectangle, QgsSpatialIndex, QgsWkbTypes

from .terrain import ExportError


def xy(point):
    return point.x(), point.y()


def xyz(point):
    z = point.z()
    return point.x(), point.y(), z if math.isfinite(z) else None


@dataclass
class LinePart:
    geometry: QgsGeometry
    label: str
    group: tuple | None
    joinable: tuple = (True, True)
    closed: bool = False


def _same_line(first, second):
    first_3d = QgsWkbTypes.hasZ(first.wkbType())
    if first_3d != QgsWkbTypes.hasZ(second.wkbType()):
        return False
    if not first_3d:
        return first.isGeosEqual(second)
    a = [xyz(point) for point in first.vertices()]
    b = [xyz(point) for point in second.vertices()]
    return a == b or a == b[::-1]


def remove_duplicates(lines, progress):
    groups = defaultdict(list)
    unique = []
    for index, line in enumerate(lines, 1):
        progress.check(index, len(lines))
        bounds = line.geometry.boundingBox()
        key = bounds.xMinimum(), bounds.yMinimum(), bounds.xMaximum(), bounds.yMaximum()
        candidates = groups[key]
        for previous in candidates:
            progress.check()
            if _same_line(line.geometry, previous.geometry):
                # A shared route section has no unique continuation by route name.
                if previous.group != line.group:
                    previous.group = None
                break
        else:
            candidates.append(line)
            unique.append(line)
    return unique


def _ends(line):
    curve = line.geometry.constGet()
    return xyz(curve.startPoint()), xyz(curve.endPoint())


def _compatible(lines, ends, a, b):
    first, second = lines[a // 2], lines[b // 2]
    return (
        a // 2 != b // 2 and first.group is not None and first.group == second.group
        and first.joinable[a % 2] and second.joinable[b % 2]
        and ends[a][2] == ends[b][2]
    )


def _outward(lines, endpoint, ends):
    curve = lines[endpoint // 2].geometry.constGet()
    neighbor = curve.pointN(1 if endpoint % 2 == 0 else curve.numPoints() - 2)
    dx, dy = ends[endpoint][0] - neighbor.x(), ends[endpoint][1] - neighbor.y()
    length = math.hypot(dx, dy)
    if not length:
        return 0.0, 0.0, 0.0
    return dx / length, dy / length, length


def _continues_at_shared_end(lines, ends, a, b):
    ax, ay, a_length = _outward(lines, a, ends)
    bx, by, b_length = _outward(lines, b, ends)
    # Two segments following the same ray from the joint overlap, rather than continue.
    return a_length and b_length and (ax * bx + ay * by <= 0 or abs(ax * by - ay * bx) > 1e-12)


def _aligned_gap(lines, ends, a, b):
    dx, dy = ends[b][0] - ends[a][0], ends[b][1] - ends[a][1]
    gap = math.hypot(dx, dy)
    ax, ay, a_length = _outward(lines, a, ends)
    bx, by, b_length = _outward(lines, b, ends)
    if gap >= min(a_length, b_length):
        return False
    # Both endpoints must face the gap. Parallel tracks must also be collinear.
    if ax * dx + ay * dy < 0.866 * gap or -bx * dx - by * dy < 0.866 * gap:
        return False
    return abs(ax * by - ay * bx) > 1e-6 or abs(ax * dy - ay * dx) <= 1e-6


def _nearby_connections(lines, ends, buckets, distance, bounds_ok, progress):
    end_index = QgsSpatialIndex()
    line_index = QgsSpatialIndex()
    for index, line in enumerate(lines):
        progress.check()
        line_index.addFeature(index, line.geometry.boundingBox())
    for index, (x, y, _) in enumerate(ends):
        progress.check()
        end_index.addFeature(index, QgsRectangle(x, y, x, y))

    neighbors = {}
    for index, (x, y, _) in enumerate(ends):
        progress.check()
        if len(buckets[x, y]) != 1 or not lines[index // 2].joinable[index % 2]:
            continue
        nearby = []
        box = QgsRectangle(x - distance, y - distance, x + distance, y + distance)
        for other in end_index.intersects(box):
            if other != index and math.hypot(ends[other][0] - x, ends[other][1] - y) <= distance:
                nearby.append(other)
                if len(nearby) > 1:
                    break
        if len(nearby) == 1:
            neighbors[index] = nearby[0]

    for a, b in neighbors.items():
        progress.check()
        if a >= b or neighbors.get(b) != a or not _compatible(lines, ends, a, b):
            continue
        if not _aligned_gap(lines, ends, a, b):
            continue
        gap = QgsGeometry.fromPolylineXY([QgsPointXY(*ends[index][:2]) for index in (a, b)])
        if not bounds_ok(gap):
            continue
        if any(
            line_id not in (a // 2, b // 2) and lines[line_id].geometry.intersects(gap)
            for line_id in line_index.intersects(gap.boundingBox())
        ):
            continue
        midpoint = tuple((ends[a][axis] + ends[b][axis]) / 2 for axis in (0, 1))
        snapped = []
        for endpoint in (a, b):
            geometry = QgsGeometry(lines[endpoint // 2].geometry)
            last = geometry.constGet().numPoints() - 1
            if not geometry.moveVertex(*midpoint, last if endpoint % 2 else 0):
                raise ExportError(f"{lines[endpoint // 2].label} の端点を結合できません。")
            snapped.append(geometry)
        if all(bounds_ok(geometry) for geometry in snapped):
            for endpoint, geometry in zip((a, b), snapped):
                lines[endpoint // 2].geometry = geometry
            yield a, b


def merge_lines(lines, distance, bounds_ok, progress):
    buckets = defaultdict(list)
    ends = []
    for line in lines:
        progress.check()
        for end in _ends(line):
            buckets[end[:2]].append(len(ends))
            ends.append(end)

    connections = {}
    for bucket in buckets.values():
        progress.check()
        # Degree two is required across the selected input, including other routes.
        if len(bucket) == 2 and _compatible(lines, ends, *bucket):
            a, b = bucket
            if _continues_at_shared_end(lines, ends, a, b):
                connections[a], connections[b] = b, a
    if distance > 0:
        for a, b in _nearby_connections(lines, ends, buckets, distance, bounds_ok, progress):
            connections[a], connections[b] = b, a

    visited = set()
    for index, line in enumerate(lines):
        progress.check(index + 1, len(lines))
        if index in visited:
            continue
        pending = [index]
        component = []
        closed = True
        while pending:
            progress.check()
            current = pending.pop()
            if current in visited:
                continue
            visited.add(current)
            component.append(current)
            for endpoint in (2 * current, 2 * current + 1):
                neighbor = connections.get(endpoint)
                if neighbor is None:
                    closed = False
                else:
                    pending.append(neighbor // 2)
        if len(component) == 1:
            yield line
            continue

        # Collect without a planar union, which would split lines at crossings.
        geometry = QgsGeometry.collectGeometry([lines[i].geometry for i in component]).mergeLines()
        if geometry.isEmpty():
            raise ExportError(f"{line.label} から始まるラインの結合に失敗しました。\n{geometry.lastError()}")
        parts = geometry.asGeometryCollection() if geometry.isMultipart() else [geometry]
        if len(parts) != 1:
            raise ExportError(f"{line.label} から始まるラインを1本につなげられませんでした。")
        label = f"{line.label} を含む結合ライン（{len(component)}パート）"
        yield LinePart(parts[0], label, line.group, closed=closed)
