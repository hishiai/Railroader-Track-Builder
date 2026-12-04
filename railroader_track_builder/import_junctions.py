import math
from collections import defaultdict

from .graph import MIN_DISTANCE


def merge_junctions(graph, endpoints, progress):
    # Merge three-leg junctions using the imported planar positions.
    positions = defaultdict(list)
    for node in graph.nodes.values():
        progress.check()
        positions[tuple(round(value, 3) for value in node.point)].append(node.id)
    for keys in positions.values():
        progress.check()
        if len(keys) < 2 or endpoints.isdisjoint(keys):
            continue
        group = set(keys)
        connections = set().union(*(graph.incident[key] for key in keys))
        if len(connections) != 3:
            continue
        neighbors = set()
        for identifier in connections:
            segment = graph.segments[identifier]
            if (segment.a in group) == (segment.b in group):
                break
            neighbor = segment.b if segment.a in group else segment.a
            if neighbor in neighbors or math.dist(graph.nodes[neighbor].point, graph.nodes[keys[0]].point) < MIN_DISTANCE:
                break
            neighbors.add(neighbor)
        else:
            for key in keys[1:]:
                graph.merge_nodes(key, keys[0])
