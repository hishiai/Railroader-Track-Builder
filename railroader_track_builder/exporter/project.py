import json
import os
import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from .file_output import Output, direct_path, file_state, write_json
from .junctions import CSV_NAME
from .terrain import ExportError, read_json


SOURCES_NAME = "Terrain.sources.json"
ATTRIBUTION_NAME = "DataAttribution.txt"
N02_CREDIT = "線路: 国土交通省「国土数値情報（鉄道データ）」を加工して作成"
N02_TERMS = "利用条件: https://nlftp.mlit.go.jp/ksj/other/faq.html"
_PACK_ID = re.compile(r"([a-z0-9-]+(?:\.[a-z0-9-]+)*)/([a-z0-9-]+(?:\.[a-z0-9-]+)*)")
_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]?)\.(?:0|[1-9][0-9]?)[a-z]?")
_N02_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*年度")
_N02_URL = re.compile(
    r"https?://nlftp\.mlit\.go\.jp/ksj/(?:gml|gmlold|jpgis)/datalist/"
    r"(?:gmlold_)?KsjTmplt-N02(?:-[\w.]+)?\.html", re.IGNORECASE,
)


def n02_source_details(credits):
    years = set(_N02_YEAR.findall(credits))
    urls = set(_N02_URL.findall(credits))
    year = int(next(iter(years))) if len(years) == 1 else None
    url = next(iter(urls)) if len(urls) == 1 else None
    if url:
        match = re.search(r"-(202[1-5])\.html$", url)
        if match:
            page_year = int(match[1])
            if year is not None and year != page_year:
                return None, None
            if not years:
                year = page_year
    return year, url


def n02_source_page(year):
    if 2021 <= year <= 2025:
        page = year
    elif 2015 <= year <= 2020:
        page = 2020
    elif year in (2005, 2006, 2007, 2008, 2011, 2012, 2013, 2014):
        page = 2014
    else:
        return None
    return f"https://nlftp.mlit.go.jp/ksj/gml/datalist/KsjTmplt-N02-{page}.html"


def complete_n02_source(credits, inferred_year=None):
    year, url = n02_source_details(credits)
    if not _N02_YEAR.search(credits):
        year = year or inferred_year
        if year:
            credits = "\n".join(filter(None, (credits, f"N02使用年度 {year}年度")))
    if year and not url and not _N02_URL.search(credits):
        page = n02_source_page(year)
        if page:
            credits = f"{credits}\nN02データページ {page}"
    return credits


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


def stage_sources(mod, management, identifier, staging, provenance, progress, *, existing):
    target = direct_path(management / SOURCES_NAME)
    state = file_state(target)
    history = read_json(target) if state is not None else {}
    if state is not None and history.get("pack_identifier") != identifier:
        raise ExportError(f"Exporterの地形出典情報が別のMODを指しています。\n{target}")
    changed = provenance is not None
    if state is None and existing:
        shared = mod.parent / "Exporter" / SOURCES_NAME
        if shared.is_file():
            try:
                previous = read_json(direct_path(shared))
            except ExportError:
                previous = {}
            if previous.get("pack_identifier") == identifier:
                history = previous
                changed = True
    runs = history.setdefault("runs", [])
    legacy = history.setdefault("legacy", {})
    if not isinstance(runs, list) or not isinstance(legacy, dict):
        raise ExportError(f"地形出典履歴の形式が無効です。\n{target}")
    legacy_directory = direct_path(mod / "Terrain")
    paths = set(legacy_directory.glob("Terrain.sources_*.json"))
    old_single = legacy_directory / SOURCES_NAME
    if file_state(old_single) is not None:
        paths.add(old_single)
    for source in sorted(paths):
        progress.check()
        contents = direct_path(source).read_bytes()
        relative = source.relative_to(mod.parent).as_posix()
        digest = sha256(contents).hexdigest()
        versions = legacy.setdefault(relative, {})
        if not isinstance(versions, dict):
            raise ExportError(f"旧地形出典の履歴形式が無効です。\n{target}")
        if digest not in versions:
            try:
                versions[digest] = json.loads(contents.decode("utf-8-sig"))
            except (UnicodeError, ValueError) as error:
                raise ExportError(f"旧地形出典を読み込めません。\n{source}\n{error}") from error
            changed = True
    if provenance is not None:
        runs.append(provenance)
    result = None
    if changed:
        history["pack_identifier"] = identifier
        prepared = staging / SOURCES_NAME
        write_json(prepared, history, progress)
        result = Output(prepared, target, backup=True, expected=state)
    records = [*runs]
    for versions in legacy.values():
        if isinstance(versions, dict):
            records.extend(versions.values())
    return result, records


def _terrain_credits(record):
    elevation = record.get("elevation")
    if isinstance(elevation, dict) and elevation.get("provider") == "uniform":
        cover = record.get("landcover", {})
        biome = cover.get("rbio") if isinstance(cover, dict) else None
        if biome is not None:
            yield f"平面地形: 設定標高 {elevation.get('height_m')} m、土地被覆 RBIO {biome}。隣接タイルの境界標高に整合。"
    if isinstance(elevation, dict) and elevation.get("provider") == "Mapterhorn":
        yield (
            "標高: Mapterhorn Terrarium DEM（再投影・補間・量子化）\n"
            "原典とライセンス: https://mapterhorn.com/attribution/\n"
            "原典カタログ: https://download.mapterhorn.com/attribution.json"
        )
        origins = elevation.get("original_sources")
        if isinstance(origins, dict):
            for source_id, source in sorted(origins.items()):
                parts = [source_id]
                if isinstance(source, dict):
                    for key in ("name", "title", "attribution", "license", "license_url", "url"):
                        value = source.get(key)
                        if isinstance(value, str) and value and value not in parts:
                            parts.append(value)
                elif isinstance(source, str) and source and source != source_id:
                    parts.append(source)
                yield "Mapterhorn 原典: " + " / ".join(parts)
    landcover = record.get("landcover")
    if isinstance(landcover, dict) and landcover.get("provider") == "ESA WorldCover":
        yield (
            "土地被覆: ESA WorldCover 2021 v200（再投影と分類変換）\n"
            "© ESA WorldCover project 2021 / Contains modified Copernicus Sentinel data (2021) "
            "processed by ESA WorldCover consortium\n"
            "CC BY 4.0: https://creativecommons.org/licenses/by/4.0/\n"
            "データセット: https://doi.org/10.5281/zenodo.7254221"
        )
    notes = record.get("local_source_notes")
    if isinstance(notes, str) and notes.strip():
        yield f"ローカル地形データの出典・利用条件: {notes.strip()}"


def stage_attribution(mod, staging, records, n02, line_credits, progress):
    credits = []
    for record in records:
        progress.check()
        if isinstance(record, dict):
            credits.extend(_terrain_credits(record))
    if n02:
        credits.append(f"{N02_CREDIT}\n{N02_TERMS}")
    credits.extend(f"線路データの出典・利用条件: {credit}" for credit in line_credits)
    if not credits:
        return None
    target = direct_path(mod / ATTRIBUTION_NAME)
    state = file_state(target)
    original = target.read_text(encoding="utf-8-sig") if state is not None else ""
    sections = original.strip().split("\n\n")
    changed = False
    if n02:
        legacy = f"{N02_CREDIT}\nデータ: {n02_source_page(2025)}\n{N02_TERMS}"
        if legacy in sections:
            sections = [section for section in sections if section != legacy]
            changed = True
    existing_sections = set(sections)
    additions = [credit for credit in dict.fromkeys(credits) if credit not in existing_sections]
    if not additions and not changed:
        return None
    existing_text = "\n\n".join(sections) if changed else original.rstrip()
    combined = "\n\n".join(filter(None, (existing_text, *additions))) + "\n"
    prepared = staging / ATTRIBUTION_NAME
    prepared.write_text(combined, encoding="utf-8", newline="\n")
    return Output(prepared, target, backup=True, expected=state)
