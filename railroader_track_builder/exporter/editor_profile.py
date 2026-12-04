import heapq
import math
from bisect import bisect_right
from collections import defaultdict
from itertools import chain, combinations, count
from statistics import median

from qgis.core import QgsGeometry, QgsPointXY

from .automatic_profile import _ground_target, _stations, _within_grade
from .line_merge import LinePart
from .route_profile import MeasuredLine
from .terrain import ExportError
from .track_map import segment_direction


def _structure(segment):
    return segment.flags & (2 | 8)  # Bridge or Tunnel.


def _incident(track):
    incident = {identifier: [] for identifier in track.nodes}
    for segment_id in sorted(track.segments):
        segment = track.segments[segment_id]
        incident[segment.a].append(segment_id)
        incident[segment.b].append(segment_id)
    return incident


def _routes(track, incident, progress):
    anchors = {
        node for node, links in incident.items()
        if len(links) != 2 or track.nodes[node].elevation is not None
        or _structure(track.segments[links[0]]) != _structure(track.segments[links[1]])
    }
    pending = set(track.segments)
    # The second pass starts closed routes with no endpoint, junction or fixed height.
    for start in chain(sorted(anchors), sorted(track.nodes)):
        progress.check()
        for edge in incident[start]:
            if edge not in pending:
                continue
            path = [start]
            structure = _structure(track.segments[edge])
            while True:
                progress.check()
                pending.remove(edge)
                following = track.segments[edge].other(path[-1])
                path.append(following)
                if following == start or following in anchors:
                    break
                left, right = incident[following]
                edge = right if left == edge else left
            yield path, structure


def _control_graph(track, incident, terrain, settings, progress):
    ids = sorted(track.nodes)
    indices = {node: index for index, node in enumerate(ids)}
    virtual = count(len(ids))
    samples = defaultdict(list)
    links = defaultdict(list)
    routes = []
    fixed = {
        indices[node]: record.elevation for node, record in track.nodes.items() if record.elevation is not None
    }
    slope = settings.max_grade / 1000
    for path, structure in _routes(track, incident, progress):
        label = f"{path[0]} ～ {path[-1]}"
        geometry = QgsGeometry.fromPolylineXY([QgsPointXY(*track.nodes[node].point) for node in path])
        route = MeasuredLine(LinePart(geometry, label, None, closed=path[0] == path[-1]), progress)
        stations = [0.0, route.length] if structure else _stations(route, settings.control_interval, progress)
        controls = [indices[path[0]], *(next(virtual) for _ in stations[1:-1]), indices[path[-1]]]
        for index, (position, control) in enumerate(zip(stations, controls)):
            progress.check()
            links.setdefault(control, [])
            if not structure and control not in fixed and (not route.closed or index != len(stations) - 1):
                samples[control].append(_ground_target(route, position, terrain, settings, progress))
            if index:
                before = controls[index - 1]
                if before != control:
                    allowance = (position - stations[index - 1]) * slope
                    links[before].append((control, allowance))
                    links[control].append((before, allowance))
        routes.append((path, route.distances, stations, controls))
    for node, edges in incident.items():
        if not edges:
            links.setdefault(indices[node], [])

    targets = {}
    for control in links:
        progress.check()
        if control in fixed:
            targets[control] = fixed[control]
        elif control in samples:
            targets[control] = median(samples[control]) + settings.offset
        else:
            node = ids[control]
            point = track.nodes[node].point
            try:
                targets[control] = terrain.height_at(*point) + settings.offset
            except (ExportError, OSError) as error:
                raise ExportError(f"{node} の地形標高を取得できません。\n{error}") from error
        if not math.isfinite(targets[control]):
            raise ExportError("線路データの標高制御点を有限の数値にできません。")
    return ids, links, targets, fixed, routes


def _envelope(seeds, links, progress):
    values = seeds.copy()
    sources = {node: node for node in seeds}
    queue = [(value, node) for node, value in values.items()]
    heapq.heapify(queue)
    while queue:
        progress.check()
        value, node = heapq.heappop(queue)
        if value != values[node]:
            continue
        for neighbor, allowance in links[node]:
            candidate = value + allowance
            if candidate < values.get(neighbor, math.inf):
                values[neighbor] = candidate
                sources[neighbor] = sources[node]
                heapq.heappush(queue, (candidate, neighbor))
    return values, sources


def _level_components(links, targets, fixed, ids, progress):
    heights = {}
    for start in links:
        if start in heights:
            continue
        pending = [start]
        component = {start}
        while pending:
            progress.check()
            node = pending.pop()
            for neighbor, _ in links[node]:
                if neighbor not in component:
                    component.add(neighbor)
                    pending.append(neighbor)
        pins = sorted(component & fixed.keys())
        if pins:
            level = fixed[pins[0]]
            for pin in pins[1:]:
                if fixed[pin] != level:
                    raise ExportError(f"固定標高 {ids[pins[0]]}・{ids[pin]} の間は最大勾配0‰に収まりません。")
        else:
            level = math.fsum(targets[node] / len(component) for node in sorted(component))
        heights.update(dict.fromkeys(component, level))
    return heights


def _fit_controls(links, targets, fixed, ids, settings, progress):
    if settings.max_grade == 0:
        return _level_components(links, targets, fixed, ids, progress)
    if fixed:
        upper, sources = _envelope(fixed, links, progress)
        for pin, height in fixed.items():
            bound = upper[pin]
            if height - bound > 16 * max(math.ulp(height), math.ulp(bound)):
                raise ExportError(
                    f"固定標高 {ids[sources[pin]]}・{ids[pin]} の間が最大勾配 {settings.max_grade:g}‰ に収まりません。"
                )
        lower_negative, _ = _envelope({key: -value for key, value in fixed.items()}, links, progress)
        for node, value in targets.items():
            progress.check()
            if node in upper and node not in fixed:
                targets[node] = min(upper[node], max(-lower_negative[node], value))
    lower, _ = _envelope(targets, links, progress)
    upper_negative, _ = _envelope({key: -value for key, value in targets.items()}, links, progress)
    heights = {node: value / 2 - upper_negative[node] / 2 for node, value in lower.items()}
    heights.update(fixed)
    return heights


def _automatic_heights(track, incident, terrain, settings, progress):
    progress.phase("線路の接続区間から標高制御点を準備しています…", 0, 60)
    ids, links, targets, fixed, routes = _control_graph(track, incident, terrain, settings, progress)
    progress.phase("固定標高と最大勾配を考慮して標高を決定しています…", 60, 100)
    controls = _fit_controls(links, targets, fixed, ids, settings, progress)
    heights = {ids[key]: height for key, height in controls.items() if key < len(ids)}
    for path, distances, stations, route_controls in routes:
        for node, distance in zip(path[1:-1], distances[1:-1]):
            progress.check()
            index = bisect_right(stations, distance) - 1
            fraction = (distance - stations[index]) / (stations[index + 1] - stations[index])
            low, high = controls[route_controls[index]], controls[route_controls[index + 1]]
            heights[node] = (1 - fraction) * low + fraction * high

    conflict = _grade_conflict(track, heights, settings, progress)
    if conflict is not None:
        # Cumulative station distances can lose precision when a short edge follows a long route.
        index = {node: number for number, node in enumerate(ids)}
        edges = {number: [] for number in range(len(ids))}
        for segment in track.segments.values():
            progress.check()
            a, b = segment.a, segment.b
            allowance = math.dist(track.nodes[a].point, track.nodes[b].point) * (settings.max_grade / 1000)
            edges[index[a]].append((index[b], allowance))
            edges[index[b]].append((index[a], allowance))
        targets = {index[node]: height for node, height in heights.items()}
        fitted = _fit_controls(edges, targets, fixed, ids, settings, progress)
        heights = {ids[node]: height for node, height in fitted.items()}
        conflict = _grade_conflict(track, heights, settings, progress)
    if conflict is not None:
        identifier, a, b = conflict
        raise ExportError(f"{identifier}（{a} → {b}）を最大勾配 {settings.max_grade:g}‰ に収められません。")
    return heights


def _grade_conflict(track, heights, settings, progress):
    for identifier, segment in track.segments.items():
        progress.check()
        a, b = segment.a, segment.b
        distance = math.dist(track.nodes[a].point, track.nodes[b].point)
        if not all(math.isfinite(heights[node]) for node in (a, b)):
            raise ExportError(f"{identifier}（{a} → {b}）の標高を計算できません。")
        if not _within_grade(heights[a], heights[b], distance, settings.max_grade):
            return identifier, a, b
    return None


def _rotation(node, identifier, track, edges, heights, progress):
    directions = []
    for edge in edges:
        progress.check()
        segment = track.segments[edge]
        other = segment.other(identifier)
        point = track.nodes[other].point
        east, north = segment_direction(node.point, point)
        rise = heights[other] - heights[identifier]
        angle = -math.degrees(math.atan2(rise, math.dist(node.point, point)))
        directions.append((east, north, angle, segment.a == identifier))

    if node.heading is not None:
        heading = math.radians(node.heading)
        east, north = math.sin(heading), math.cos(heading)
        aligned = [(x * east + z * north, pitch) for x, z, pitch, _ in directions]
        pitch = []
        if aligned:
            forward = max(aligned, key=lambda item: item[0])
            backward = min(aligned, key=lambda item: item[0])
            if forward[0] > 1e-12:
                pitch.append(forward[1])
            if backward[0] < -1e-12:
                pitch.append(-backward[1])
        return [(sum(pitch) / len(pitch)) % 360 if pitch else 0.0, node.heading, 0.0]
    if not directions:
        return [0.0, 0.0, 0.0]
    if len(directions) == 1:
        east, north, pitch, outgoing = directions[0]
        sign = 1 if outgoing else -1
    else:
        first, second = min(
            combinations(directions, 2),
            key=lambda pair: pair[0][0] * pair[1][0] + pair[0][1] * pair[1][1],
        )
        east, north = second[0] - first[0], second[1] - first[1]
        pitch = (second[2] - first[2]) / 2
        sign = -1 if first[3] else 1
        if math.hypot(east, north) < 1e-12:
            east, north, pitch, outgoing = first
            sign = 1 if outgoing else -1
    return [(sign * pitch) % 360, math.degrees(math.atan2(sign * east, sign * north)) % 360, 0.0]


def editor_track_records(track, terrain, uniform, automatic, progress):
    incident = _incident(track)
    if automatic is None:
        heights = {
            identifier: uniform if node.elevation is None else node.elevation for identifier, node in track.nodes.items()
        }
    else:
        heights = _automatic_heights(track, incident, terrain, automatic, progress.span(0, 86))
    progress.phase("線路の接続関係と属性を保ったままマップデータを準備しています…", 86, 100)
    records = {}
    for index, (identifier, node) in enumerate(track.nodes.items()):
        progress.check(index, len(track.nodes))
        recorded = heights[identifier]
        if not math.isfinite(recorded):
            raise ExportError(f"{identifier} の出力標高が無効です。")
        x, z = node.point
        records[identifier] = {
            "position": [x, recorded, z], "rotation": _rotation(node, identifier, track, incident[identifier], heights, progress),
        }
    return records
