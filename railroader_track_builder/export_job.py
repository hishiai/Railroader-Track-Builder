from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from qgis.core import QgsApplication
from qgis.PyQt.QtWidgets import QApplication

from . import PLUGIN_ID
from .exporter.editor_profile import editor_track_records
from .exporter.file_output import Output, commit_outputs, direct_path, file_state, write_json
from .exporter.graph_input import new_map_origin, project_graph
from .exporter.junctions import CSV_NAME, graph_junctions, write_junction_csv
from .exporter.line_processing import require_track_coverage
from .exporter.project import (
    ModInfo, complete_n02_source, empty_map, mod_root, mod_work_folder, n02_source_details,
    new_mod_target, require_existing_mod, stage_attribution, stage_legacy_csv, stage_sources,
)
from .exporter.terrain import ExportCancelled, ExportError, Terrain, read_json
from .exporter.terrain_plan import plan_terrain, show_plan
from .exporter.terrain_tiles import WorkerProgress
from .exporter.track_map import TrackMap
from .graph import count_coincident_segments
from .import_lines import local_crs
from .presets import GENERATION, Preset


@dataclass(frozen=True)
class ExportRequest:
    folder: str
    preset: Preset
    action: str
    track_mode: str
    info: ModInfo | None = None
    plan_adds_terrain: bool = True


def new_terrain(directory, graph, crs, progress):
    latitude, longitude = new_map_origin(graph, crs, progress)
    return Terrain(directory, manifest={
        "origin": {"latitude": latitude, "longitude": longitude},
        "tileDimension": GENERATION.tile_dimension,
        "heightmapResolution": GENERATION.tile_resolution,
        "tiles": [],
    })


def run_export(package, request, report_plan, progress, *, confirm_append):
    graph = package.graph
    if not graph.segments:
        raise ExportError("取り込みまたは編集でSegmentを作成してください。")
    source_origin = package.latitude, package.longitude
    crs = local_crs(*source_origin)
    new = request.track_mode == "new"
    action = request.action
    if new and action == "track":
        raise ExportError("新規MODは「地形のみ」または「地形・線路一括」で作成してください。")
    projection_start = 5 if new else 0
    if action == "plan":
        if new:
            terrain = new_terrain(Path("."), graph, crs, progress.span(0, projection_start))
        else:
            mod = mod_root(request.folder)
            require_existing_mod(mod)
            terrain = Terrain(mod / "Terrain")
        projected = project_graph(graph, source_origin, crs, terrain, progress.span(projection_start, 20))
        plan = plan_terrain(
            terrain, projected, GENERATION.node_tile_radius, progress.span(20, 85), existing_mod=not new,
            add_tiles=request.plan_adds_terrain,
        )
        progress.phase("地形計画をキャンバスに表示しています…", 85, 100)
        show_plan(plan, progress)
        report_plan(plan)
        target = "新規MODの計画" if new else str(mod)
        return f"地形計画を表示しました。\n{target}"

    mod = mod_root(request.folder)
    root_state = new_mod_target(mod) if new else None
    if not new:
        require_existing_mod(mod)
    manifest_path = mod / "Terrain" / "Terrain.json"
    manifest_state = file_state(manifest_path)
    package_state = file_state(package.path)
    source_states = {}
    writes_track = action in ("track", "combined")
    creates_terrain = action in ("terrain", "combined")
    if new:
        info = request.info
        if info is None:
            raise ExportError("新規MODのマップ名、識別子、バージョンを入力してください。")
        identifier = info.identifier
        terrain = new_terrain(manifest_path.parent, graph, crs, progress.span(0, projection_start))
    else:
        paths = [mod / "Info.json", mod / "Definitions.json"]
        if writes_track:
            paths.append(direct_path(mod / "Scripts" / "Data.rl"))
        source_states = {path: file_state(path) for path in paths}
        identifier = read_json(mod / "Info.json").get("identifier")
        if not isinstance(identifier, str) or not identifier:
            raise ExportError(f"更新対象のInfo.jsonにMOD識別子が必要です。\n{mod}")
        terrain = Terrain(manifest_path.parent)
    management = mod_work_folder(mod, identifier)

    def guard():
        if file_state(package.path) != package_state:
            raise ExportError("処理中に編集用GeoPackageが変更されました。開き直してから出力してください。")
        package.confirm_saved()
        if new:
            if new_mod_target(mod) != root_state:
                raise ExportError("処理中に新規MODの出力先が変更されたため、出力を中止しました。")
        else:
            require_existing_mod(mod)
            if any(file_state(path) != state for path, state in source_states.items()):
                raise ExportError("処理中に更新対象のMODが変更されたため、出力を中止しました。")
        if file_state(manifest_path) != manifest_state:
            raise ExportError("処理中にTerrain.jsonが変更されたため、出力を中止しました。")

    destination = direct_path(mod / "Data" / "Map.json")
    csv_destination = direct_path(management / CSV_NAME)
    if writes_track:
        destination_state = file_state(destination)
        csv_state = file_state(csv_destination)
        if csv_state is not None and not csv_destination.is_file():
            raise ExportError(f"分岐CSVの保存先を使用できません。\n{csv_destination}")
        uniform = GENERATION.flat_height + GENERATION.automatic.offset
        track = TrackMap(
            destination, uniform, replace=request.track_mode == "replace", progress=progress,
            document=empty_map() if new else None,
        )

    projected = project_graph(
        graph, source_origin, crs, terrain, progress.span(projection_start, 15 if creates_terrain else 70),
    )
    if writes_track and request.track_mode == "append":
        progress.set_label("既存MODの線路と重なる区間を確認しています…")
        points = projected.nodes
        duplicates = count_coincident_segments(
            track.horizontal_segments(progress),
            ((points[segment.a].point, points[segment.b].point) for segment in projected.segments.values()),
            progress,
        )
        if duplicates:
            progress.confirm(lambda: confirm_append(mod, duplicates))
    plan = None
    missing = set()
    if creates_terrain:
        plan = plan_terrain(
            terrain, projected, GENERATION.node_tile_radius, progress.span(15, 25), existing_mod=not new,
        )
        report_plan(plan)
        if plan.conflicts:
            detail = "\n".join(plan.conflicts[:12])
            raise ExportError(f"必要タイルにTerrain.jsonとRIFFの不整合があります。\n{detail}")
        if writes_track and plan.uncovered_segment is not None:
            raise ExportError(
                f"Node周囲 {plan.node_radius:g} mのタイルを生成しても地形が不足する区間があります。"
                f"\n{plan.uncovered_segment} を分割してから地形計画を確認してください。"
            )
        missing = plan.missing

    parent = direct_path(mod.parent)
    parent.mkdir(parents=True, exist_ok=True)
    backup = None
    result = [f"マップMODを{'作成' if new else '更新'}しました。\n{mod}"]
    with TemporaryDirectory(dir=parent, prefix=".railroader-builder-") as temporary:
        staging = Path(temporary)
        files = staging / "files"
        files.mkdir()
        publish = None
        output_mod = mod
        if new:
            output_mod = staging / "pack"
            (output_mod / "Data").mkdir(parents=True)
            (output_mod / "Terrain").mkdir()
            terrain.directory = output_mod / "Terrain"
            info.write(output_mod, progress)
            publish = output_mod, mod, root_state is not None

        outputs = []
        provenance = None
        if missing:
            tiles = staging / "tiles"
            tiles.mkdir()
            terrain_outputs, provenance = build_terrain(
                terrain, plan, request.preset, tiles, manifest_state, progress.span(25, 70 if writes_track else 95),
            )
            outputs.extend(terrain_outputs)

        if writes_track:
            projection, lines = projected.prepared
            progress.phase("地形が線路全体を覆うことを確認しています…", 70, 78)
            require_track_coverage(terrain, lines, progress)
            automatic = GENERATION.automatic if request.preset.terrain == "real" else None
            records = editor_track_records(projected, terrain, track.elevation, automatic, progress.span(78, 91))
            progress.phase("既存マップのIDと参照を照合しています…", 91, 94)
            node_ids, segment_ids = track.add_editor_graph(destination, records, projected.segments, progress)
            progress.phase("Map.jsonと分岐地点CSVを準備しています…", 94, 97)
            junctions = graph_junctions(track, projected.segments, node_ids, segment_ids, projection, progress)
            csv_file = files / CSV_NAME
            write_junction_csv(csv_file, junctions, progress)
            map_file = files / "Map.json"
            write_json(map_file, track.document, progress)
            outputs.extend((
                Output(map_file, output_mod / "Data" / "Map.json", backup=True, expected=destination_state),
                Output(csv_file, csv_destination, backup=True, expected=csv_state),
            ))
            remapped = sum(old != target for ids in (node_ids, segment_ids) for old, target in ids.items())
            result.append(
                f"Node {track.node_count:,} 個、Segment {track.segment_count:,} 本、分岐 {len(junctions):,} 件。"
                f"衝突回避で変更したID {remapped:,} 件。\n{csv_destination}"
            )
        elif new:
            write_json(output_mod / "Data" / "Map.json", empty_map(), progress)

        if not new:
            legacy_csv = stage_legacy_csv(mod, management, files)
            if legacy_csv is not None:
                outputs.append(legacy_csv)
        source_output, provenance_history = stage_sources(
            mod, management, identifier, files, provenance, progress, existing=not new,
        )
        if source_output is not None:
            outputs.append(source_output)
        exported_segments = tuple(projected.segments.values()) if writes_track else ()
        n02_sources = {segment.source for segment in exported_segments if segment.n02}
        n02_credits = {complete_n02_source(credit) for credit in n02_sources}
        other_credits = {segment.source for segment in exported_segments if not segment.n02 and segment.source}
        line_credits = sorted(other_credits | (n02_credits - {""}))
        attribution = stage_attribution(
            output_mod, files, provenance_history, bool(n02_credits),
            line_credits, progress,
        )
        if attribution is not None:
            outputs.append(attribution)
        if any(not all(n02_source_details(credit)) for credit in n02_credits):
            result.append("使用年度またはURLを特定できないN02の線路があります。公開前にDataAttribution.txtに補足してください。")
        if outputs or publish:
            progress.phase("バックアップとファイルの配置を行っています…", 97, 100)
            backup = commit_outputs(outputs, progress, parent, management / "Backups", guard, new_pack=publish)

    if plan is not None:
        plan.existing.update(plan.needed)
        report_plan(plan)
        result.insert(1, f"地形タイルを {len(missing):,} 枚追加しました。")
    if management.is_dir():
        result.append(f"制作作業用フォルダー\n{management}")
    if backup is not None:
        result.append(f"バックアップ\n{backup}")
    return "\n\n".join(result)


def build_terrain(terrain, plan, preset, staging, manifest_state, progress):
    from .exporter.terrain_builder import prepare_flat_terrain, prepare_terrain

    worker = WorkerProgress()
    missing = plan.missing
    count = len(missing)
    if preset.terrain == "flat":
        builder = prepare_flat_terrain
        arguments = (terrain, missing, GENERATION.flat_height, GENERATION.flat_biome)
    else:
        builder = prepare_terrain
        cache = Path(QgsApplication.qgisSettingsDirPath()) / PLUGIN_ID / "terrain-cache"
        wkt = plan.projection.to_local.destinationCrs().toWkt()
        arguments = (terrain, missing, wkt, cache)

    progress.phase(f"地形タイル 0 / {count:,} 枚を準備しています…", 0, 100)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(builder, *arguments, staging, manifest_state, worker)
        previous = None
        while not future.done():
            if worker.cancelled():
                QApplication.processEvents()
            else:
                try:
                    current = worker.status
                    done, total, label = current
                    if current != previous:
                        progress.set_label(f"{label}\n準備済み {done:,} / {total or count:,} 枚")
                        previous = current
                    progress.check(done, total or count, force=True)
                except ExportCancelled:
                    worker.stop.set()
            try:
                future.result(timeout=0.05)
            except TimeoutError:
                continue
        if worker.cancelled():
            raise ExportCancelled()
        result = future.result()
        progress.check(count, count, force=True)
        return result
