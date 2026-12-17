import os
import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from .file_output import Output, direct_path, file_state, write_json
from .junctions import CSV_NAME
from .terrain import ExportError


_PACK_ID = re.compile(r"([a-z0-9-]+(?:\.[a-z0-9-]+)*)/([a-z0-9-]+(?:\.[a-z0-9-]+)*)")
_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]?)\.(?:0|[1-9][0-9]?)[a-z]?")


def mod_root(folder):
    if not folder:
        raise ExportError("MOD出力先フォルダを指定してください。")
    root = direct_path(Path(os.path.abspath(Path(folder).expanduser())))
    if root == root.parent or root.name.casefold() == "exporter":
        raise ExportError("親フォルダーに制作作業用のExporterを配置できるMODフォルダーを指定してください。")
    if root.exists() and not root.is_dir():
        raise ExportError(f"MOD出力先をフォルダーとして開けません。\n{root}")
    return root


def require_existing_mod(mod):
    for relative in ("Info.json", "Definitions.json", "Data/Map.json", "Terrain/Terrain.json"):
        path = direct_path(mod / relative)
        if not path.is_file():
            raise ExportError(f"指定したMOD出力先に更新対象のマップMODがありません。必要なファイル: {path}")


def new_mod_target(mod):
    state = file_state(direct_path(mod))
    if state is not None and (not mod.is_dir() or next(mod.iterdir(), None) is not None):
        raise ExportError(
            f"新規MODの出力先には未作成か空のフォルダーを指定してください。\n{mod}\n"
            "このフォルダーの既存MODを更新する場合は、出力方式を切り替えてください。"
        )
    return state


def mod_work_folder(mod, identifier):
    key = sha256(identifier.encode("utf-8")).hexdigest()[:20]
    folder = direct_path(mod.parent / "Exporter" / "Mods" / mod.name / key)
    if folder.exists() and not folder.is_dir():
        raise ExportError(f"制作作業用フォルダーを使用できません。\n{folder}")
    return folder


@dataclass(frozen=True)
class ModInfo:
    identifier: str
    name: str
    author: str
    version: str
    description: str
    license: str

    def __post_init__(self):
        match = _PACK_ID.fullmatch(self.identifier)
        domain = match[1] if match else ""
        if not match or domain in {"rr", "core", "builtin"} or domain.startswith("steam-"):
            raise ExportError("MOD識別子は予約ドメインを避け、半角小文字・数字・ハイフン・ドットの domain/name 形式で指定してください。")
        if not _VERSION.fullmatch(self.version):
            raise ExportError("MODバージョンを major.minor.patch 形式で指定してください。minorとpatchは0～99で、末尾に小文字1字を追加できます。")
        if not self.name:
            raise ExportError("MOD表示名を入力してください。")

    def write(self, staging, progress):
        info = {
            "identifier": self.identifier, "name": self.name, "version": self.version,
            "dependencies": {"required": ["rr/game >=0.6.3"]},
        }
        for field in ("author", "description", "license"):
            value = getattr(self, field)
            if value:
                info[field] = value
        terrain_id = f"{self.identifier}-terrain"
        write_json(staging / "Info.json", info, progress)
        write_json(staging / "Definitions.json", {"objects": [
            {
                "identifier": self.identifier,
                "metadata": {"name": self.name, "description": self.description, "tags": [], "credits": self.author},
                "definition": {
                    "kind": "Map", "role": "map", "mapData": "./Map.json", "terrainTileSets": [terrain_id],
                },
            },
            {
                "identifier": terrain_id,
                "metadata": {"name": f"{self.name} Terrain", "description": "", "tags": [], "credits": ""},
                "definition": {"kind": "TerrainTileSet", "path": "Terrain"},
            },
        ]}, progress)


def empty_map():
    return {"graph": {"groups": {}, "nodes": {}, "segments": {}, "turntables": {}}}


def stage_legacy_csv(mod, management, staging):
    legacy = direct_path(mod / "Data" / CSV_NAME)
    if file_state(legacy) is None:
        return None
    contents = legacy.read_bytes()
    digest = sha256(contents).hexdigest()
    target = direct_path(management / "Backups" / "Legacy" / "Data" / digest / CSV_NAME)
    if file_state(target) is not None:
        if not target.is_file() or target.read_bytes() != contents:
            raise ExportError(f"旧CSVの退避先に別のファイルが存在します。\n{target}")
        return None
    prepared = staging / "LegacyTrackConnectionCandidates.csv"
    prepared.write_bytes(contents)
    return Output(prepared, target, expected=None)
