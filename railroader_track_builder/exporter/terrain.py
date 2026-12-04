import json
import math
import struct
from collections import OrderedDict


class ExportError(Exception):
    pass


class ExportCancelled(Exception):
    pass


def read_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ExportError(f"{path} を読み込めません。\n{error}") from error
    if not isinstance(data, dict):
        raise ExportError(f"{path} の先頭にJSONオブジェクトが必要です。")
    return data


class HeightTile:
    def __init__(self, path, resolution, expected_range):
        try:
            self._read(path.read_bytes(), resolution, expected_range)
        except (OSError, ValueError) as error:
            raise ExportError(f"地形タイル {path} を読み込めません。\n{error}") from error

    def _read(self, data, resolution, expected_range):
        if len(data) < 12:
            raise ValueError("RIFFヘッダーが途中で切れています。")
        magic, size, form = struct.unpack_from("<4sI4s", data)
        if magic != b"RIFF" or form != b"RRT0" or size != len(data) - 8:
            raise ValueError("RIFF/RRT0の識別子またはファイル長が一致しません。")

        chunks = {}
        offset = 12
        while offset < len(data):
            if len(data) - offset < 8:
                raise ValueError("チャンクのヘッダーが途中で切れています。")
            name, size = struct.unpack_from("<4sI", data, offset)
            start = offset + 8
            end = start + size
            offset = end + (size % 2)
            if offset > len(data):
                raise ValueError("チャンクの長さがファイルの末尾を超えています。")
            if name in (b"RHGI", b"RHGT"):
                if name in chunks:
                    raise ValueError("標高チャンクが重複しています。")
                chunks[name] = memoryview(data)[start:end]

        info = chunks.get(b"RHGI", b"")
        heights = chunks.get(b"RHGT", b"")
        if len(info) != 12 or len(heights) < 12:
            raise ValueError("RHGIまたはRHGT標高チャンクが欠落または破損しています。")
        version, low, high = struct.unpack("<iii", info)
        if version not in (0, 1) or low > high or (low, high) != expected_range:
            raise ValueError("RHGIの版または標高範囲がTerrain.jsonの地形に対応していません。")
        pixel_format, width, height = struct.unpack_from("<4sii", heights)
        if pixel_format != b"R16 " or (width, height) != (resolution, resolution):
            raise ValueError("RHGTにTerrain.jsonと同じ解像度のR16標高が必要です。")
        if len(heights) != 12 + 2 * width * height:
            raise ValueError("RHGTの標高サンプル数が一致しません。")

        self.resolution = resolution
        self.low = low
        self.scale = (high - low) / 65535
        self.samples = heights[12:]

    def height_at(self, x_fraction, z_fraction):
        last = self.resolution - 1
        column = x_fraction * last
        row = z_fraction * last
        left, bottom = int(column), int(row)
        right, top = min(left + 1, last), min(bottom + 1, last)
        x_weight, z_weight = column - left, row - bottom
        south = self._sample(left, bottom) * (1 - x_weight) + self._sample(right, bottom) * x_weight
        north = self._sample(left, top) * (1 - x_weight) + self._sample(right, top) * x_weight
        return self.low + self.scale * (south * (1 - z_weight) + north * z_weight)

    def _sample(self, column, row):
        offset = 2 * (row * self.resolution + column)
        return struct.unpack_from("<H", self.samples, offset)[0]


class Terrain:
    def __init__(self, directory, manifest=None):
        self.directory = directory
        path = directory / "Terrain.json"
        if manifest is None:
            manifest = read_json(path)
        self.manifest = manifest
        self.staged = {}
        origin = manifest.get("origin")
        if not isinstance(origin, dict):
            raise ExportError(f"{path} に地形原点が必要です。")
        self.latitude = origin.get("latitude")
        self.longitude = origin.get("longitude")
        if (
            type(self.latitude) not in (int, float) or not -90 <= self.latitude <= 90
            or type(self.longitude) not in (int, float) or not -180 <= self.longitude <= 180
        ):
            raise ExportError(f"{path} の原点緯度・経度が無効です。")

        self.dimension = manifest.get("tileDimension")
        self.resolution = manifest.get("heightmapResolution", 513)
        if type(self.dimension) is not int or self.dimension <= 0:
            raise ExportError(f"{path} のtileDimensionは正の整数で指定してください。")
        if type(self.resolution) is not int or self.resolution < 2:
            raise ExportError(f"{path} のheightmapResolutionは2以上の整数で指定してください。")

        tiles = manifest.get("tiles")
        if not isinstance(tiles, list):
            raise ExportError(f"{path} に地形タイルの一覧が必要です。")
        self.ranges = {}
        self.cache = OrderedDict()
        self.available = {}
        for tile in tiles:
            if not isinstance(tile, dict) or any(
                type(tile.get(key)) is not int for key in ("x", "y", "min", "max")
            ):
                raise ExportError(f"{path} のタイル座標または標高範囲が無効です。")
            index = tile["x"], tile["y"]
            if index in self.ranges or tile["min"] > tile["max"]:
                raise ExportError(f"{path} のタイル {index} に重複または無効な標高範囲があります。")
            self.ranges[index] = tile["min"], tile["max"]

    def tile_path(self, index):
        tile_x, tile_z = index
        x_name = f"{tile_x:0{4 if tile_x < 0 else 3}d}"
        z_name = f"{tile_z:0{4 if tile_z < 0 else 3}d}"
        return self.directory / f"tile_{x_name}_{z_name}.riff"

    def has_tile(self, index):
        if index in self.staged:
            return True
        if index not in self.ranges:
            return False
        if index not in self.available:
            self.available[index] = self.tile_path(index).is_file()
        return self.available[index]

    def load_tile(self, index):
        if index not in self.cache:
            path = self.staged.get(index, self.tile_path(index))
            self.cache[index] = HeightTile(path, self.resolution, self.ranges[index])
            if len(self.cache) > 32:
                self.cache.popitem(last=False)
        self.cache.move_to_end(index)
        return self.cache[index]

    def height_at(self, x, z):
        x_units, z_units = x / self.dimension, z / self.dimension
        column, row = math.floor(x_units), math.floor(z_units)
        # At a shared edge, either adjacent tile can supply the edge samples.
        x_tiles = self._tile_candidates(x_units, column)
        z_tiles = self._tile_candidates(z_units, row)
        for tile_x in x_tiles:
            for tile_z in z_tiles:
                index = tile_x, tile_z
                if not self.has_tile(index):
                    continue
                return self.load_tile(index).height_at(
                    min(1.0, max(0.0, x_units - tile_x)),
                    min(1.0, max(0.0, z_units - tile_z)),
                )
        raise ExportError(
            f"X={x:.3f} m、Z={z:.3f} mを含む地形タイル ({column}, {row}) が"
            "Terrain.jsonに未登録か、RIFFファイルがありません。"
        )

    @staticmethod
    def _tile_candidates(units, index):
        edge = round(units)
        if abs(units - edge) <= 1e-9:
            other = edge - 1 if index == edge else edge
            return index, other
        return (index,)
