import math

from qgis.core import QgsGeometry, QgsPointXY

from .graph import MIN_DISTANCE, foot


def turn_angle(a, b, c):
    ux, uy = b[0] - a[0], b[1] - a[1]
    vx, vy = c[0] - b[0], c[1] - b[1]
    return math.atan2(abs(ux * vy - uy * vx), ux * vx + uy * vy)


def protected_nodes(graph, anchors, angle_limit, progress):
    protected = set(anchors)
    breaks = set()
    for key, node in graph.nodes.items():
        progress.check()
        edges = graph.incident.get(key, ())
        if len(edges) != 2:
            breaks.add(key)
            if len(edges) >= 3:
                protected.update(graph.segments[edge].other(key) for edge in edges)
            continue
        first, second = (graph.segments[edge] for edge in edges)
        if (node.elevation is not None or node.heading is not None or node.note
                or first.attributes() != second.attributes()):
            protected.add(key)
        a = graph.nodes[first.other(key)].point
        c = graph.nodes[second.other(key)].point
        if turn_angle(a, node.point, c) > angle_limit:
            breaks.add(key)
    return protected, breaks


def follows_chord(points, first, last, deviation, progress):
    a, b = points[first], points[last]
    if math.dist(a, b) < MIN_DISTANCE:
        return False
    # Builder stores straight edges. Monotone projections and bounded vertex
    # offsets bound the deviation from the chord in both directions.
    previous = 0.0
    for index in range(first + 1, last):
        progress.check()
        point = points[index]
        fraction, nearest = foot(point, a, b)
        if not previous < fraction < 1.0 or math.dist(point, nearest) > deviation:
            return False
        previous = fraction
    return True


def collapse_chain(graph, nodes, edges, protected, max_length, deviation, projection, progress):
    points = [graph.nodes[key].point for key in nodes]
    if len(points) < 3 or not follows_chord(points, 0, len(points) - 1, deviation, progress):
        return
    # Only subdivide a chain after checking the entire original chain. This
    # avoids straightening a long, gentle curve in a series of short stretches.
    first = 0
    last = len(points) - 1
    while first < last:
        progress.check()
        end = first + 1
        length = math.dist(points[first], points[end])
        while end < last and nodes[end] not in protected:
            progress.check()
            next_length = length + math.dist(points[end], points[end + 1])
            if max_length and next_length > max_length:
                break
            length = next_length
            end += 1
        if end - first > 1:
            a, b = nodes[first], nodes[end]
            if (not graph.incident[a] & graph.incident[b]
                    and follows_chord(points, first, end, deviation, progress)):
                chord = QgsGeometry.fromPolylineXY([QgsPointXY(*points[first]), QgsPointXY(*points[end])])
                if projection.inside_window(chord, "直線区間のNode削減"):
                    representative = graph.segments[edges[first]]
                    for key in edges[first:end]:
                        graph.remove_segment(key)
                    if representative.a != a:
                        a, b = b, a
                    graph.add_segment(a, b, representative, identifier=representative.id)
                    graph.remove_orphans(nodes[first + 1:end])
        first = end


def reduce_straight_nodes(graph, anchors, settings, max_length, projection, progress):
    protected, breaks = protected_nodes(graph, anchors, math.radians(settings.straight_angle_degrees), progress)
    visited = set()
    starts = [key for key in graph.nodes if key in breaks]
    for start in starts:
        progress.check()
        for edge in sorted(graph.incident.get(start, ())):
            if edge in visited:
                continue
            nodes, edges = [start], []
            while True:
                progress.check()
                visited.add(edge)
                edges.append(edge)
                node = graph.segments[edge].other(nodes[-1])
                nodes.append(node)
                if node in breaks:
                    break
                edge = next(iter(graph.incident[node] - {edge}))
            collapse_chain(graph, nodes, edges, protected, max_length, settings.straight_deviation, projection, progress)
