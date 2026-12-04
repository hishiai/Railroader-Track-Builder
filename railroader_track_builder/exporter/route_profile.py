import math
from bisect import bisect_left
from .terrain import ExportError


def _interpolate(start, end, fraction):
    return tuple(a + (b - a) * fraction for a, b in zip(start, end))


class MeasuredLine:
    def __init__(self, line, progress):
        self.label = line.label
        self.points = []
        for vertex in line.geometry.vertices():
            progress.check()
            point = vertex.x(), vertex.y()
            if not all(math.isfinite(value) for value in point):
                raise ExportError("対象線形に無効な座標があります。")
            if not self.points or self.points[-1] != point:
                self.points.append(point)
        if len(self.points) < 2:
            raise ExportError(f"{self.label} に異なる位置の頂点が2点以上必要です。")
        self.closed = line.closed and self.points[0] == self.points[-1]
        self.distances = [0.0]
        for index in range(1, len(self.points)):
            progress.check()
            distance = self.distances[-1] + math.dist(self.points[index - 1], self.points[index])
            if not math.isfinite(distance) or distance <= self.distances[-1]:
                raise ExportError(f"{self.label} の頂点間の水平距離を計算できません。")
            self.distances.append(distance)
        self.length = self.distances[-1]

    def snap_distance(self, distance):
        index = bisect_left(self.distances, distance)
        nearby = self.distances[max(0, index - 1):index + 1]
        vertex = min(nearby, key=lambda value: abs(value - distance))
        # Snap only roundoff at a vertex. Keep regular control stations between vertices.
        tolerance = 4 * max(math.ulp(vertex), math.ulp(distance))
        return vertex if abs(vertex - distance) <= tolerance else distance

    def point_at(self, distance):
        index = bisect_left(self.distances, distance)
        if self.distances[index] == distance:
            return self.points[index]
        before, after = self.distances[index - 1], self.distances[index]
        return _interpolate(self.points[index - 1], self.points[index], (distance - before) / (after - before))
