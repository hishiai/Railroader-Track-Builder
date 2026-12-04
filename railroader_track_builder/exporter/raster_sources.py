import gzip
import io
import json
import math
import struct
import tempfile
import time
from bisect import bisect_right
from collections import OrderedDict
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import numpy as np
from osgeo import gdal, osr
from qgis.PyQt.QtGui import QImage

from .. import VERSION
from .terrain import ExportError


MAPTERHORN = "https://tiles.mapterhorn.com"
WORLDCOVER = "https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map"
COVERAGE_INDEX = "https://download.mapterhorn.com/coverage-index.pmtiles"
WORLD_HALF = math.pi * 6378137
XYZ_PIXELS = 512
COG_BLOCK = 1024

# ESA WorldCover 2021 v200 class codes -> Railroader biomes.
BIOMES = {
    0: 0, 10: 50, 20: 40, 30: 30, 40: 70, 50: 80, 60: 20,
    70: 90, 80: 10, 90: 60, 95: 60, 100: 30,
}


def _request(url, progress, method="GET", byte_range=None):
    headers = {"User-Agent": f"Railroader-Track-Builder/{VERSION}"}
    if byte_range:
        offset, length = byte_range
        headers["Range"] = f"bytes={offset}-{offset + length - 1}"
    for attempt in range(3):
        progress.check()
        wait = 1 + attempt
        try:
            with urlopen(Request(url, method=method, headers=headers), timeout=12) as response:
                if response.status == 204:
                    return None
                if method == "HEAD":
                    return b""
                if byte_range and response.status != 206:
                    raise ExportError("配信元が範囲取得に応答しませんでした。")
                parts = []
                remaining = 6 * 1024 * 1024
                while chunk := response.read(65536):
                    progress.check()
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ExportError(f"想定より大きな応答が返されました。\n{url}")
                    parts.append(chunk)
                data = b"".join(parts)
                if byte_range and len(data) != byte_range[1]:
                    raise ExportError("配信元から不完全な範囲が返されました。")
                return data
        except HTTPError as error:
            if error.code == 404:
                return None
            if error.code not in (408, 429, 500, 502, 503, 504) or attempt == 2:
                raise ExportError(f"データを取得できません。HTTP {error.code}\n{url}") from error
            retry_after = error.headers.get("Retry-After", "")
            if retry_after.isdecimal():
                wait = max(wait, int(retry_after))
            elif retry_after:
                raise ExportError(f"配信元から取得間隔の指定がありました。\n{url}") from error
            if wait > 15:
                raise ExportError(f"配信元から取得間隔の指定がありました。\n{url}") from error
        except (URLError, OSError) as error:
            if attempt == 2:
                raise ExportError(f"データを取得できません。\n{url}\n{error}") from error
        stop = time.monotonic() + wait
        while time.monotonic() < stop:
            progress.check()
            time.sleep(0.1)


def _cache_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        staged = Path(folder) / path.name
        staged.write_bytes(data)
        staged.replace(path)


def _srs(wkt=None, epsg=None):
    spatial = osr.SpatialReference()
    if epsg is None:
        result = spatial.ImportFromWkt(wkt)
    else:
        result = spatial.ImportFromEPSG(epsg)
    if result != 0:
        raise ExportError("ラスタの座標参照系を設定できません。")
    spatial.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return spatial


def _pmtiles_id(zoom, x, y):
    tile_id = (4 ** zoom - 1) // 3
    for power in range(zoom - 1, -1, -1):
        side = 1 << power
        east, north = int(bool(x & side)), int(bool(y & side))
        tile_id += side ** 2 * ((3 * east) ^ north)
        if not north:
            if east:
                x, y = side - 1 - x, side - 1 - y
            x, y = y, x
    return tile_id


def _directory(data):
    def varint():
        value = 0
        for shift in range(0, 70, 7):
            byte = next(stream, None)
            if byte is None:
                break
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ValueError("PMTilesディレクトリの形式が無効です。")

    stream = iter(data)
    count = varint()
    if count > len(data) // 4:
        raise ValueError("PMTilesディレクトリの件数が無効です。")
    ids, tile_id = [], 0
    for _ in range(count):
        tile_id += varint()
        ids.append(tile_id)
    runs = [varint() for _ in ids]
    lengths = [varint() for _ in ids]
    offsets, previous_end = [], 0
    for length in lengths:
        encoded = varint()
        offset = encoded - 1 if encoded else previous_end
        offsets.append(offset)
        previous_end = offset + length
    return ids, list(zip(runs, offsets, lengths))


def _decompress(data, mode):
    if mode == 2:
        limit = 6 * 1024 * 1024
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            result = stream.read(limit + 1)
        if len(result) > limit:
            raise ValueError("Mapterhornの原典インデックスが想定より大きくなっています。")
        return result
    if mode in (0, 1):
        return data
    raise ValueError("PMTilesの圧縮形式に対応していません。")


class _CoverageReader:
    def __init__(self, progress):
        self.progress = progress
        data = self.read(0, 16384)
        if data[:8] != b"PMTiles\x03":
            raise ValueError("Mapterhornの原典インデックスを開けません。")
        root, length, _, _, self.leaf, _, self.tiles = struct.unpack_from("<7Q", data, 8)
        self.internal_compression, self.tile_compression = data[97:99]
        self.root = _directory(_decompress(data[root:root + length], self.internal_compression))
        self.leaves = {}

    def read(self, offset, size):
        if not 0 < size <= 6 * 1024 * 1024:
            raise ValueError("Mapterhornの原典インデックスの範囲が無効です。")
        data = _request(COVERAGE_INDEX, self.progress, byte_range=(offset, size))
        if data is None:
            raise ExportError("Mapterhornの原典インデックスが見つかりません。")
        return data

    def tile(self, zoom, x, y):
        tile_id = _pmtiles_id(zoom, x, y)
        directory = self.root
        for _ in range(4):
            ids, entries = directory
            entry = bisect_right(ids, tile_id) - 1
            if entry < 0:
                return {}
            run, offset, length = entries[entry]
            if run:
                if tile_id >= ids[entry] + run:
                    return {}
                data = self.read(self.tiles + offset, length)
                return json.loads(_decompress(data, self.tile_compression))
            if offset not in self.leaves:
                data = self.read(self.leaf + offset, length)
                self.leaves[offset] = _directory(_decompress(data, self.internal_compression))
            directory = self.leaves[offset]
        raise ValueError("Mapterhornの原典インデックスを読み込めません。")


def _warp(dataset, wkt, bounds, size, algorithm, progress):
    progress.check()
    result = gdal.Warp(
        "", dataset, format="MEM", dstSRS=wkt, outputBounds=bounds, srcBands=[1],
        width=size, height=size, errorThreshold=0, resampleAlg=algorithm,
        outputType=gdal.GDT_Float64, dstNodata=float("nan"), overviewLevel="NONE",
        warpOptions=["INIT_DEST=NO_DATA"], options=["-novshift"],
        callback=lambda *_: int(not progress.cancelled()),
    )
    progress.check()
    if result is None:
        raise ExportError("地形ラスタをゲーム座標系に再投影できません。")
    values = result.GetRasterBand(1).ReadAsArray()
    if values is None:
        raise ExportError("地形グリッドを読み込めません。")
    return values[::-1].copy()


class RasterSources:
    def __init__(self, cache, wkt, progress):
        self.progress = progress
        self.cache = cache
        self.wkt = wkt
        self.geo = _srs(epsg=4326)
        self.mercator = _srs(epsg=3857)
        local = _srs(wkt=wkt)
        self.to_geo = osr.CoordinateTransformation(local, self.geo)
        self.to_mercator = osr.CoordinateTransformation(local, self.mercator)
        self.decoded = OrderedDict()
        self.xyz_missing = set()
        self.xyz_used = set()
        self.cover_sources = OrderedDict()
        self.cover_meta = {}
        self.cover_used = set()

    def heights(self, bounds, size):
        x0, y0, x1, y1 = bounds
        half_step = (x1 - x0) / (size - 1) / 2
        grid = x0 - half_step, y0 - half_step, x1 + half_step, y1 + half_step
        geographic = self.to_geo.TransformBounds(*grid, 21)
        if geographic[0] > geographic[2] or max(abs(geographic[1]), abs(geographic[3])) > 85.05112878:
            raise ExportError("Mapterhornの自動取得は日付変更線をまたぐタイルとWebメルカトルの範囲外に対応していません。")
        mercator = self.to_mercator.TransformBounds(*grid, 21)
        latitude = (geographic[1] + geographic[3]) / 2
        # Aim for about five metres on the ground. Coarser Mapterhorn levels fill regional gaps.
        ground_width = 2 * WORLD_HALF * math.cos(math.radians(latitude))
        zoom = max(10, min(15, round(math.log2(ground_width / (XYZ_PIXELS * 5)))))
        for level in range(zoom, 7, -1):
            dataset = self._xyz_mosaic(mercator, level)
            if dataset is not None:
                samples = _warp(dataset, self.wkt, grid, size, "bilinear", self.progress)
                if np.isfinite(samples).all():
                    return samples
        raise ExportError("Mapterhornから対象タイル全域の標高を取得できませんでした。")

    def _xyz_mosaic(self, bounds, zoom):
        west, south, east, north = bounds
        span = 2 * WORLD_HALF / 2 ** zoom
        pixel = span / XYZ_PIXELS
        edge = 2 ** zoom - 1
        left = max(0, math.floor((west + WORLD_HALF - 2 * pixel) / span))
        right = min(edge, math.floor((east + WORLD_HALF + 2 * pixel) / span))
        top = max(0, math.floor((WORLD_HALF - north - 2 * pixel) / span))
        bottom = min(edge, math.floor((WORLD_HALF - south + 2 * pixel) / span))
        cols, rows = right - left + 1, bottom - top + 1
        if cols <= 0 or rows <= 0 or cols * rows > 36:
            return None
        mosaic = gdal.GetDriverByName("MEM").Create("", cols * XYZ_PIXELS, rows * XYZ_PIXELS, 1, gdal.GDT_Float32)
        mosaic.SetProjection(self.mercator.ExportToWkt())
        mosaic.SetGeoTransform((-WORLD_HALF + left * span, pixel, 0, WORLD_HALF - top * span, 0, -pixel))
        band = mosaic.GetRasterBand(1)
        band.SetNoDataValue(float("nan"))
        band.Fill(float("nan"))
        used = set()
        for x in range(left, right + 1):
            for y in range(top, bottom + 1):
                tile = zoom, x, y
                values = self._xyz_tile(tile)
                if values is not None:
                    band.WriteArray(values, (x - left) * XYZ_PIXELS, (y - top) * XYZ_PIXELS)
                    used.add(tile)
        self.xyz_used.update(used)
        return mosaic if used else None

    def _xyz_tile(self, tile):
        self.progress.check()
        if tile in self.xyz_missing:
            return None
        if tile in self.decoded:
            self.decoded.move_to_end(tile)
            return self.decoded[tile]
        zoom, x, y = tile
        name = f"{zoom}/{x}/{y}.webp"
        path = self.cache / "mapterhorn" / name
        saved = path.is_file()
        content = path.read_bytes() if saved else _request(f"{MAPTERHORN}/{name}", self.progress)
        if content is None:
            self.xyz_missing.add(tile)
            return None
        image = QImage.fromData(content)
        if (image.width(), image.height()) != (XYZ_PIXELS, XYZ_PIXELS):
            raise ExportError(f"Mapterhornの標高タイルを復号できません。\n{name}")
        image = image.convertToFormat(QImage.Format_RGBA8888)
        pointer = image.constBits()
        pointer.setsize(image.sizeInBytes())
        raw = np.frombuffer(pointer, dtype=np.uint8).reshape(XYZ_PIXELS, image.bytesPerLine())
        pixels = raw[:, :XYZ_PIXELS * 4].reshape(XYZ_PIXELS, XYZ_PIXELS, 4)
        dem = (pixels[:, :, 0].astype(np.float32) * 256 + pixels[:, :, 1]
               + pixels[:, :, 2] / np.float32(256) - 32768)
        dem[pixels[:, :, 3] == 0] = np.nan
        if not saved:
            _cache_bytes(path, content)
        self.decoded[tile] = dem
        if len(self.decoded) > 24:
            self.decoded.popitem(last=False)
        return dem

    def cover(self, bounds):
        west, south, east, north = self.to_geo.TransformBounds(*bounds, 21)
        if west > east:
            raise ExportError("WorldCoverの自動取得は日付変更線をまたぐタイルに対応していません。")
        blocks = self._worldcover_blocks((west, south, east, north))
        if not blocks:
            return np.zeros((256, 256), dtype=np.uint8)
        mosaic = gdal.BuildVRT("", [str(path) for path in blocks], srcNodata=0, VRTNodata=0)
        if mosaic is None:
            raise ExportError("WorldCoverの取得範囲を合成できません。")
        values = _warp(mosaic, self.wkt, bounds, 256, "near", self.progress)
        result = np.zeros((256, 256), dtype=np.uint8)
        for source, biome in BIOMES.items():
            if biome:
                result[values == source] = biome
        return result

    def _worldcover_blocks(self, bounds):
        west, south, east, north = bounds
        # Include pixels either side of COG boundaries for nearest-neighbor sampling.
        west, south, east, north = west - 0.0002, south - 0.0002, east + 0.0002, north + 0.0002
        result = []
        for lon in range(max(-180, math.floor(west / 3) * 3), min(177, math.floor(east / 3) * 3) + 1, 3):
            for lat in range(max(-90, math.floor(south / 3) * 3), min(87, math.floor(north / 3) * 3) + 1, 3):
                self.progress.check()
                tile = f"{'N' if lat >= 0 else 'S'}{abs(lat):02d}{'E' if lon >= 0 else 'W'}{abs(lon):03d}"
                metadata = self._worldcover_info(tile)
                if metadata is None:
                    continue
                self.cover_used.add(tile)
                cols, rows, transform = metadata
                left = max(0, math.floor((west - transform[0]) / transform[1]))
                right = min(cols - 1, math.floor((east - transform[0]) / transform[1]))
                top = max(0, math.floor((north - transform[3]) / transform[5]))
                bottom = min(rows - 1, math.floor((south - transform[3]) / transform[5]))
                for x in range(left // COG_BLOCK, right // COG_BLOCK + 1):
                    for y in range(top // COG_BLOCK, bottom // COG_BLOCK + 1):
                        path = self.cache / "worldcover-2021-v200" / tile / f"{x}_{y}.tif"
                        if not path.is_file():
                            bx, by = x * COG_BLOCK, y * COG_BLOCK
                            self._cache_cog_block(tile, path, [bx, by, min(COG_BLOCK, cols - bx), min(COG_BLOCK, rows - by)])
                        result.append(path)
        return result

    @staticmethod
    def _worldcover_url(tile):
        return f"{WORLDCOVER}/ESA_WorldCover_10m_2021_v200_{tile}_Map.tif"

    def _worldcover_dataset(self, tile):
        if tile not in self.cover_sources:
            url = self._worldcover_url(tile)
            try:
                dataset = gdal.OpenEx("/vsicurl/" + url, gdal.OF_RASTER | gdal.OF_READONLY)
            except RuntimeError:
                if _request(url, self.progress, "HEAD") is None:
                    return None
                raise
            if dataset is None:
                if _request(url, self.progress, "HEAD") is None:
                    return None
                raise ExportError(f"WorldCoverのCOGを開けません。\n{url}")
            self.cover_sources[tile] = dataset
            if len(self.cover_sources) > 6:
                self.cover_sources.popitem(last=False)
        self.cover_sources.move_to_end(tile)
        return self.cover_sources[tile]

    def _worldcover_info(self, tile):
        if tile not in self.cover_meta:
            path = self.cache / "worldcover-2021-v200" / tile / "grid.json"
            if path.is_file():
                info = json.loads(path.read_text(encoding="utf-8"))
            else:
                dataset = self._worldcover_dataset(tile)
                info = None if dataset is None else (
                    dataset.RasterXSize, dataset.RasterYSize, dataset.GetGeoTransform(),
                )
                _cache_bytes(path, json.dumps(info).encode("utf-8"))
            if info is not None:
                _, _, transform = info
                if transform[1] <= 0 or transform[5] >= 0 or transform[2] or transform[4]:
                    raise ExportError(f"WorldCover {tile} のグリッドが正しくありません。")
            self.cover_meta[tile] = info
        return self.cover_meta[tile]

    def _cache_cog_block(self, tile, path, window):
        self.progress.check()
        dataset = self._worldcover_dataset(tile)
        if dataset is None:
            raise ExportError(f"WorldCoverの取得元が見つかりません。\n{self._worldcover_url(tile)}")
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as folder:
            staging = Path(folder) / path.name
            block = gdal.Translate(
                str(staging), dataset, format="GTiff", srcWin=window, bandList=[1],
                creationOptions=["TILED=YES", "COMPRESS=DEFLATE"],
                callback=lambda *_: int(not self.progress.cancelled()),
            )
            self.progress.check()
            if block is None:
                raise ExportError(f"WorldCover {tile} から必要な範囲を取得できません。")
            block = None
            staging.replace(path)

    def credits(self):
        elevation = {
            "provider": "Mapterhorn", "dataset": "Terrarium DEM",
            "attribution": "https://mapterhorn.com/attribution/",
            "license_catalog": "https://download.mapterhorn.com/attribution.json",
            "coverage": "https://mapterhorn.com/coverage/",
            "vertical_reference": "Provider heights in metres; source vertical datums retained.",
            "source_tiles_zxy": [list(tile) for tile in sorted(self.xyz_used)],
        }
        landcover = {
            "provider": "ESA WorldCover", "dataset": "10 m 2021 v200",
            "license": "https://creativecommons.org/licenses/by/4.0/",
            "citation": "https://doi.org/10.5281/zenodo.7254221",
            "attribution": "© ESA WorldCover project 2021 / Contains modified Copernicus Sentinel data (2021) processed by ESA WorldCover consortium",
            "source_tiles": [self._worldcover_url(tile) for tile in sorted(self.cover_used)],
        }
        if self.xyz_used:
            self.progress.status = (
                self.progress.status[0], self.progress.status[1], "Mapterhornの原典情報を記録しています…",
            )
            elevation.update(self._mapterhorn_origins())
        return {"elevation": elevation, "landcover": landcover}

    def _mapterhorn_origins(self):
        parents = set()
        for zoom, x, y in self.xyz_used:
            target_zoom = min(zoom, 12)
            parents.add((target_zoom, x >> (zoom - target_zoom), y >> (zoom - target_zoom)))
        origins = {}
        reader = None
        for zoom, x, y in sorted(parents):
            self.progress.check()
            cache = self.cache / "mapterhorn-attribution" / str(zoom) / str(x) / f"{y}.json"
            try:
                if cache.is_file():
                    sources = json.loads(cache.read_text(encoding="utf-8"))
                else:
                    if reader is None:
                        reader = _CoverageReader(self.progress)
                    sources = reader.tile(zoom, x, y)
                    if not isinstance(sources, dict):
                        raise ValueError("原典情報が不正です。")
                    _cache_bytes(cache, json.dumps(sources).encode("utf-8"))
                if not isinstance(sources, dict):
                    raise ValueError("原典情報が不正です。")
                origins.update(sources)
            except (ExportError, OSError, ValueError) as error:
                return {"original_sources": origins, "regional_attribution_incomplete": str(error)}
        return {"original_sources": origins}
