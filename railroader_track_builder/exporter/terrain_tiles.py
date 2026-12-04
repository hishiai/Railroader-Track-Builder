import struct
from datetime import datetime
from threading import Event

from .file_output import Output, write_json
from .terrain import ExportCancelled, ExportError


class WorkerProgress:
    def __init__(self):
        self.stop = Event()
        self.status = 0, 0, "地形タイルの準備を開始しています…"

    def cancelled(self):
        return self.stop.is_set()

    def check(self):
        if self.cancelled():
            raise ExportCancelled()


def _chunk(tag, payload):
    return struct.pack("<4sI", tag, len(payload)) + payload + (b"\0" if len(payload) % 2 else b"")


def riff_bytes(resolution, low, high, height_samples, biome_samples):
    if low < -(2 ** 31) or high >= 2 ** 31:
        raise ExportError("標高がRIFFの有効範囲を超えています。")
    body = b"RRT0" + _chunk(b"RHGI", struct.pack("<iii", 1, low, high))
    body += _chunk(b"RHGT", struct.pack("<4sii", b"R16 ", resolution, resolution) + height_samples)
    body += _chunk(b"RBIO", struct.pack("<4sii", b"R8  ", 256, 256) + biome_samples)
    return struct.pack("<4sI", b"RIFF", len(body)) + body


def stage_terrain_metadata(terrain, staging, manifest_state, indices, provenance, progress):
    progress.check()
    manifest = staging / "Terrain.json"
    write_json(manifest, terrain.manifest, progress)
    provenance.update({
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "origin": terrain.manifest["origin"],
        "tiles": [list(index) for index in indices],
    })
    return Output(manifest, terrain.directory / manifest.name, backup=True, expected=manifest_state)
