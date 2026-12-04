import csv
from collections import defaultdict
from dataclasses import dataclass

from qgis.core import QgsGeometry, QgsPointXY


CSV_NAME = "TrackConnectionCandidates.csv"
CSV_COLUMNS = (
    "Junction_ID", "Node_ID", "X", "Y", "Z", "Original_Node_IDs", "Original_Node_Y",
    "Y_Difference", "Segment_IDs", "Latitude", "Longitude",
)


@dataclass(frozen=True)
class Junction:
    node_id: str
    position: tuple
    original_node_ids: tuple
    original_heights: tuple
    segment_ids: tuple
    latitude: float
    longitude: float


def graph_junctions(track, segment_records, node_ids, segment_ids, projection, progress):
    incident = defaultdict(list)
    for identifier, segment in segment_records.items():
        progress.check()
        incident[segment.a].append(segment_ids[identifier])
        incident[segment.b].append(segment_ids[identifier])
    junctions = []
    for identifier, edges in sorted(incident.items(), key=lambda item: int(item[0][1:])):
        progress.check()
        if len(edges) < 3:
            continue
        node_id = node_ids[identifier]
        x, y, z = track.nodes[node_id]["position"]
        point = QgsGeometry.fromPointXY(QgsPointXY(x, z))
        projection.to_geographic(point, f"分岐Node {node_id}")
        coordinate = point.asPoint()
        junctions.append(Junction(
            node_id, (x, y, z), (identifier,), (y,),
            tuple(sorted(edges, key=lambda edge: int(edge[1:]))), coordinate.y(), coordinate.x(),
        ))
    return junctions



def write_junction_csv(path, junctions, progress):
    with path.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(CSV_COLUMNS)
        for index, junction in enumerate(junctions, 1):
            progress.check(index, len(junctions))
            writer.writerow((
                f"J{index:06d}", junction.node_id, *(f"{value:.3f}" for value in junction.position),
                ";".join(junction.original_node_ids), ";".join(map(str, junction.original_heights)),
                max(junction.original_heights) - min(junction.original_heights),
                ";".join(junction.segment_ids), f"{junction.latitude:.9f}", f"{junction.longitude:.9f}",
            ))
