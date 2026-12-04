from dataclasses import dataclass, replace
from pathlib import Path
from unicodedata import normalize

from qgis.core import (
    Qgis, QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform,
    QgsCsException, QgsProject, QgsRectangle, QgsSettings, QgsVectorLayer,
)
from qgis.gui import QgsMapLayerComboBox
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (
    QAbstractItemView, QAction, QComboBox, QDockWidget, QFileDialog, QFormLayout, QGridLayout,
    QGroupBox, QHBoxLayout, QLabel, QLineEdit, QListWidget, QMessageBox, QPushButton, QScrollArea,
    QStyle, QToolButton, QVBoxLayout, QWidget,
)

from . import PLUGIN_ID, PLUGIN_NAME, VERSION
from .export_job import ExportRequest, run_export
from .exporter.file_output import file_state
from .exporter.line_processing import ExportOptions, import_fields, route_candidates
from .exporter.project import ModInfo
from .exporter.terrain import ExportCancelled, ExportError
from .graph import EditorError, Graph
from .import_lines import append_graph, import_graph, local_crs, same_layout
from .map_tools import EditTool
from .node_preview import PREVIEW_PROPERTY, build_node_preview
from .package import Package
from .presets import DEFAULT_PRESET, IMPORT, PRESETS
from .progress import Progress, RectangleTool
from .session import ROLE, Session


def combo(parent, items):
    control = QComboBox(parent)
    for label, value in items:
        control.addItem(label, value)
    return control


def label(parent, text=""):
    control = QLabel(text, parent)
    control.setTextFormat(Qt.PlainText)
    control.setWordWrap(True)
    return control


class NameFilter(QWidget):
    def __init__(self, parent, title):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(label(self, f"{title}（複数選択可）"))
        self.search = QLineEdit(self)
        self.search.setPlaceholderText(f"{title}を検索")
        self.search.setAccessibleName(f"{title}を検索")
        self.search.setClearButtonEnabled(True)
        layout.addWidget(self.search)
        self.choices = QListWidget(self)
        self.choices.setSelectionMode(QAbstractItemView.MultiSelection)
        self.choices.setMaximumHeight(95)
        self.choices.setAccessibleName(f"{title}の候補")
        layout.addWidget(self.choices)
        self.summary = label(self)
        layout.addWidget(self.summary)
        self.loaded = False
        self.entries = []
        self.search.textChanged.connect(self.apply_filter)
        self.choices.itemSelectionChanged.connect(self.update_summary)

    @staticmethod
    def searchable(text):
        return normalize("NFKC", text).casefold()

    def clear(self):
        self.loaded = False
        self.entries.clear()
        self.choices.clear()
        self.search.clear()
        self.update_summary()

    def set_names(self, names):
        selected = set(self.selected())
        self.entries.clear()
        blocked = self.choices.blockSignals(True)
        try:
            self.choices.clear()
            ordered = sorted(names)
            self.choices.addItems(ordered)
            self.entries = [
                (self.choices.item(index), self.searchable(name)) for index, name in enumerate(ordered)
            ]
            for item, _ in self.entries:
                item.setSelected(item.text() in selected)
            self.loaded = True
        finally:
            self.choices.blockSignals(blocked)
        self.apply_filter(self.search.text())

    def selected(self):
        return tuple(item.text() for item, _ in self.entries if item.isSelected())

    def apply_filter(self, text):
        words = self.searchable(text).split()
        blocked = self.choices.blockSignals(True)
        try:
            for item, name in self.entries:
                selected = item.isSelected()
                item.setHidden(not all(word in name for word in words))
                if selected and not item.isSelected():
                    item.setSelected(True)
        finally:
            self.choices.blockSignals(blocked)
        self.update_summary()

    def update_summary(self):
        if not self.loaded:
            self.summary.clear()
            return
        matches = sum(not item.isHidden() for item, _ in self.entries)
        selected = self.selected()
        message = f"候補 {matches:,} 件 / 選択 {len(selected):,} 件"
        hidden = sum(item.isHidden() and item.isSelected() for item, _ in self.entries)
        if hidden:
            message += f"（検索結果外の選択 {hidden:,} 件を含む）"
        self.summary.setText(message)


@dataclass(frozen=True)
class ImportDestination:
    path: Path
    package: Package | None
    file_state: tuple | None
    revision: int | None
    append: bool


@dataclass(frozen=True)
class PendingImport:
    options: ExportOptions
    credits: str
    origin: tuple
    graph: Graph
    start_ids: tuple = (1, 1)
    destination: ImportDestination | None = None


class BuilderPanel(QDockWidget):
    def __init__(self, iface):
        super().__init__(f"{PLUGIN_NAME} v{VERSION}", iface.mainWindow())
        self.setObjectName(PLUGIN_ID)
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.project = QgsProject.instance()
        self.session = None
        self.tool = None
        self.preview_layer_id = None
        self.pending_import = None
        self.import_generation = 0
        self.source_layer_id = None
        self.busy = False
        self.rectangle = None
        self.rectangle_tool = RectangleTool(self.canvas)
        self.previous_tool = None
        self.picking = False
        self.rectangle_tool.extentChanged.connect(self.rectangle_selected)
        self.rectangle_tool.canceled.connect(self.stop_rectangle)
        self.rectangle_tool.deactivated.connect(self.rectangle_deactivated)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        self.content = QWidget(scroll)
        layout = QVBoxLayout(self.content)
        layout.addWidget(self.import_controls())
        layout.addWidget(self.edit_controls())
        layout.addWidget(self.output_controls())
        layout.addStretch()
        scroll.setWidget(self.content)
        self.setWidget(scroll)
        self.layers.layerChanged.connect(self.layer_changed)
        self.selection.currentIndexChanged.connect(self.filter_changed)
        self.source_extent.currentIndexChanged.connect(self.extent_changed)
        self.import_target.currentIndexChanged.connect(self.invalidate_import)
        self.credits.textChanged.connect(self.invalidate_import)
        self.routes.choices.itemSelectionChanged.connect(self.invalidate_import)
        self.companies.choices.itemSelectionChanged.connect(self.invalidate_import)
        self.action.currentIndexChanged.connect(self.output_changed)
        self.output_mode.currentIndexChanged.connect(self.output_changed)
        self.preset.currentIndexChanged.connect(self.clear_plan)
        self.mod_fields["name"].textChanged.connect(self.clear_plan)
        self.folder.textChanged.connect(self.clear_plan)
        self.visibilityChanged.connect(self.visibility_changed)
        self.project.cleared.connect(self.reset_project)
        self.project.layersRemoved.connect(self.layers_removed)
        self.project.transformContextChanged.connect(self.invalidate_import)
        self.layer_changed()
        self.extent_changed()
        self.update_session()
        self.output_changed()

    def import_controls(self):
        group = QGroupBox("線形取り込み", self)
        form = QFormLayout(group)
        self.layers = QgsMapLayerComboBox(group)
        self.layers.setFilters(Qgis.LayerFilter.LineLayer)
        active = self.iface.activeLayer()
        if isinstance(active, QgsVectorLayer) and active.geometryType() == Qgis.GeometryType.Line:
            self.layers.setLayer(active)
        form.addRow("入力ラインレイヤー", self.layers)
        self.selection = combo(group, (
            ("レイヤー全体", "all"), ("選択地物のみ", "selected"), ("路線名", "route"),
            ("運営会社名", "company"), ("路線名と運営会社名", "both"),
        ))
        form.addRow("抽出対象", self.selection)
        self.name_box = QWidget(group)
        names = QVBoxLayout(self.name_box)
        names.setContentsMargins(0, 0, 0, 0)
        self.routes = NameFilter(self.name_box, "路線名")
        self.companies = NameFilter(self.name_box, "運営会社名")
        names.addWidget(self.routes)
        names.addWidget(self.companies)
        refresh = QPushButton("候補を更新", group)
        refresh.clicked.connect(lambda: self.perform(self.load_names))
        names.addWidget(refresh)
        form.addRow(self.name_box)

        self.source_extent = combo(group, (
            ("全範囲", "all"), ("現在の表示範囲", "canvas"), ("指定矩形", "rectangle"),
        ))
        self.rectangle_button = QPushButton("矩形を指定…", group)
        self.rectangle_button.clicked.connect(self.start_rectangle)
        extent = QHBoxLayout()
        extent.addWidget(self.source_extent, 1)
        extent.addWidget(self.rectangle_button)
        form.addRow("取り込み範囲", extent)
        self.credits = QLineEdit(group)
        self.credits.setPlaceholderText("使用年・出典・利用条件")
        self.credits.setToolTip("公開用DataAttribution.txtに掲載します。N02の基本出典は自動で記録します。")
        form.addRow("出典の補足（任意）", self.credits)
        self.import_target = combo(group, (
            ("GeoPackageを選んで保存（新規・上書き）", "file"),
            ("開いているGeoPackageに追記", "append"),
        ))
        form.addRow("取り込み先", self.import_target)
        self.preview_button = QPushButton("Nodeプレビュー", group)
        self.preview_button.clicked.connect(lambda: self.perform(self.preview_import))
        self.import_button = QPushButton("線形を取り込む", group)
        self.import_button.clicked.connect(lambda: self.perform(self.import_lines))
        self.import_status = label(group)
        self.import_status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        form.addRow(self.import_status)
        form.addRow(self.preview_button)
        form.addRow(self.import_button)
        return group

    def edit_controls(self):
        group = QGroupBox("線形編集", self)
        layout = QVBoxLayout(group)
        file_row = QHBoxLayout()
        for title, handler in (("新規GeoPackage…", self.new_package), ("開く…", self.open_package)):
            button = QPushButton(title, group)
            button.clicked.connect(lambda _=False, action=handler: self.perform(action))
            file_row.addWidget(button)
        self.save_button = QPushButton("保存", group)
        self.save_button.setToolTip("確定した編集は自動保存されます。GeoPackageの保存状態を確認します。")
        self.save_button.clicked.connect(lambda: self.perform(self.save_package))
        file_row.addWidget(self.save_button)
        layout.addLayout(file_row)
        self.workspace = label(group)
        layout.addWidget(self.workspace)
        grid = QGridLayout()
        self.tools = {}
        for index, (mode, title, icon) in enumerate((
            ("select", "選択", "mActionSelect.svg"),
            ("rectangle_select", "矩形範囲選択", "mActionSelectRectangle.svg"),
            ("route_select", "経路区間選択", "mActionSelect.svg"),
            ("lay", "線路追加", "mActionAddLine.svg"),
            ("branch", "分岐追加", "mActionSplitFeatures.svg"),
            ("connect", "接続", "mActionMergeFeatures.svg"),
            ("add_node", "Node追加", "mActionAddPoint.svg"),
            ("move", "Node移動", "mActionMoveFeature.svg"),
            ("split", "分割", "mActionSplitFeatures.svg"),
            ("delete", "削除", "mActionDeleteSelected.svg"),
            ("undo", "元に戻す", "mActionUndo.svg"),
            ("redo", "やり直す", "mActionRedo.svg"),
        )):
            button = QToolButton(group)
            button.setText(title)
            button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            theme = QgsApplication.getThemeIcon(f"/{icon}")
            if theme.isNull():
                theme = self.style().standardIcon({
                    "delete": QStyle.SP_TrashIcon,
                    "undo": QStyle.SP_ArrowBack,
                    "redo": QStyle.SP_ArrowForward,
                }.get(mode, QStyle.SP_ArrowRight))
            button.setIcon(theme)
            button.setCheckable(mode not in ("delete", "undo", "redo"))
            button.clicked.connect(lambda _=False, tool_mode=mode: self.perform(lambda: self.edit_action(tool_mode)))
            self.tools[mode] = button
            grid.addWidget(button, index // 3, index % 3)
        layout.addLayout(grid)
        self.edit_selection = label(group)
        layout.addWidget(self.edit_selection)
        self.edit_status = label(group)
        layout.addWidget(self.edit_status)
        return group

    def output_controls(self):
        group = QGroupBox("マップ出力", self)
        form = QFormLayout(group)
        self.output_mode = combo(group, (
            ("新規MOD", "new"), ("既存MODに追加", "append"), ("既存MODの線路を全置換", "replace"),
        ))
        form.addRow("出力方式", self.output_mode)

        self.mod_fields = {}
        for key, title, placeholder in (
            ("name", "マップ名", "新規MODの表示名"),
            ("identifier", "MOD識別子", "例 example/my-map"),
            ("version", "MODバージョン", "例 1.0.0"),
            ("author", "作者（任意）", ""),
            ("description", "説明（任意）", ""),
            ("license", "ライセンス（任意）", "このマップMODのライセンス"),
        ):
            field = QLineEdit(group)
            field.setPlaceholderText(placeholder)
            form.addRow(title, field)
            self.mod_fields[key] = field
        self.mod_fields["version"].setText("0.1.0")

        self.folder = QLineEdit(group)
        self.folder.setPlaceholderText("Info.json、Data、Terrainを配置するフォルダ")
        self.folder.setToolTip("未作成のフォルダはパスを入力できます。")
        browse = QPushButton("参照…", group)
        browse.clicked.connect(self.browse_output)
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.folder, 1)
        folder_row.addWidget(browse)
        form.addRow("MOD出力先フォルダ", folder_row)
        self.preset = combo(group, [(entry.title, key) for key, entry in PRESETS.items()])
        self.preset.setCurrentIndex(self.preset.findData(DEFAULT_PRESET))
        form.addRow("生成プリセット", self.preset)
        self.action = combo(group, (
            ("地形・線路一括", "combined"), ("地形のみ", "terrain"),
            ("線路のみ", "track"), ("地形計画のみ", "plan"),
        ))
        form.addRow("実行モード", self.action)
        self.plan_summary = label(group)
        self.plan_summary.setTextInteractionFlags(Qt.TextSelectableByMouse)
        form.addRow(self.plan_summary)
        self.output_status = label(group)
        self.output_status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        form.addRow(self.output_status)
        self.plan_button = QPushButton("地形計画を確認", group)
        self.plan_button.clicked.connect(lambda: self.perform(lambda: self.execute_export("plan")))
        self.generate_button = QPushButton("MODを生成", group)
        self.generate_button.clicked.connect(lambda: self.perform(lambda: self.execute_export(self.action.currentData())))
        output_row = QHBoxLayout()
        output_row.addWidget(self.plan_button)
        output_row.addWidget(self.generate_button)
        form.addRow(output_row)
        return group

    def perform(self, operation):
        if self.busy:
            return
        try:
            operation()
        except ExportCancelled:
            self.message("処理をキャンセルしました。")
        except (EditorError, ExportError, QgsCsException, OSError, RuntimeError, ValueError, ImportError, KeyError) as error:
            self.message(str(error), warning=True)

    def process(self, title, operation):
        self.busy = True
        self.content.setEnabled(False)
        progress = None
        success = False
        try:
            progress = Progress(self, title)
            result = operation(progress)
            success = True
            return result
        finally:
            if progress is not None:
                progress.finish(success)
            self.content.setEnabled(True)
            self.busy = False

    def message(self, text, warning=False):
        self.edit_status.setText(text)
        if warning:
            self.iface.messageBar().pushWarning(PLUGIN_NAME, text)

    def source_layer(self):
        layer = self.layers.currentLayer()
        if not isinstance(layer, QgsVectorLayer) or not layer.isValid() or layer.customProperty(ROLE, ""):
            raise EditorError("取り込み元のラインレイヤーを選択してください。")
        return layer

    def layer_changed(self, *_):
        self.disconnect_source_layer()
        self.invalidate_import()
        self.routes.clear()
        self.companies.clear()
        layer = self.layers.currentLayer()
        available = isinstance(layer, QgsVectorLayer) and not layer.customProperty(ROLE, "")
        fields = import_fields(layer) if available else {}
        model = self.selection.model()
        model.item(self.selection.findData("route")).setEnabled("N02_003" in fields)
        model.item(self.selection.findData("company")).setEnabled("N02_004" in fields)
        model.item(self.selection.findData("both")).setEnabled({"N02_003", "N02_004"} <= fields.keys())
        self.selection.setCurrentIndex(0)
        self.import_button.setEnabled(available)
        self.preview_button.setEnabled(available)
        if available:
            self.source_layer_id = layer.id()
            layer.selectionChanged.connect(self.source_selection_changed)
            layer.subsetStringChanged.connect(self.invalidate_import)
            layer.dataChanged.connect(self.invalidate_import)
            layer.layerModified.connect(self.invalidate_import)
            layer.crsChanged.connect(self.invalidate_import)
            layer.dataSourceChanged.connect(self.invalidate_import)
        self.filter_changed()

    def disconnect_source_layer(self):
        layer_id, self.source_layer_id = self.source_layer_id, None
        layer = self.project.mapLayer(layer_id) if layer_id is not None else None
        if layer is not None:
            layer.selectionChanged.disconnect(self.source_selection_changed)
            layer.subsetStringChanged.disconnect(self.invalidate_import)
            layer.dataChanged.disconnect(self.invalidate_import)
            layer.layerModified.disconnect(self.invalidate_import)
            layer.crsChanged.disconnect(self.invalidate_import)
            layer.dataSourceChanged.disconnect(self.invalidate_import)

    def source_selection_changed(self, *_):
        if self.selection.currentData() == "selected":
            self.invalidate_import()

    def filter_changed(self, *_):
        self.invalidate_import()
        mode = self.selection.currentData()
        show_routes = mode in ("route", "both")
        show_companies = mode in ("company", "both")
        self.name_box.setVisible(show_routes or show_companies)
        self.routes.setVisible(show_routes)
        self.companies.setVisible(show_companies)
        if (show_routes or show_companies) and not self.routes.loaded:
            self.perform(self.load_names)

    def load_names(self):
        layer = self.source_layer()
        routes, companies = self.process(
            "抽出候補を読み込んでいます…",
            lambda progress: route_candidates(layer, import_fields(layer), progress),
        )
        self.invalidate_import()
        self.routes.set_names(routes)
        self.companies.set_names(companies)

    def extent_changed(self, *_):
        self.invalidate_import()
        rectangle = self.source_extent.currentData() == "rectangle"
        self.rectangle_button.setEnabled(rectangle)
        if not rectangle:
            self.stop_rectangle()

    def start_rectangle(self):
        if not self.picking:
            self.stop_tool()
            self.previous_tool = self.canvas.mapTool()
            self.picking = True
            self.canvas.setMapTool(self.rectangle_tool)
            self.canvas.setFocus()
            self.message("キャンバスをドラッグして取り込み範囲を指定してください。")

    def rectangle_selected(self, extent):
        if not self.picking or extent.isEmpty() or not extent.isFinite():
            return
        self.rectangle = QgsRectangle(extent), self.canvas.mapSettings().destinationCrs()
        self.invalidate_import()
        self.rectangle_button.setText("矩形を再指定…")
        self.stop_rectangle()
        self.message("取り込み範囲を設定しました。")

    def rectangle_deactivated(self):
        self.picking = False
        self.previous_tool = None

    def stop_rectangle(self):
        if not self.picking:
            return
        previous = self.previous_tool
        self.picking = False
        self.previous_tool = None
        if self.canvas.mapTool() == self.rectangle_tool:
            if previous is not None:
                self.canvas.setMapTool(previous)
            else:
                self.canvas.unsetMapTool(self.rectangle_tool)

    def preview_import(self):
        self.invalidate_import()
        self.import_status.clear()
        generation = self.import_generation
        layer = self.source_layer()
        mode = self.source_extent.currentData()
        extent = None
        if mode == "rectangle":
            extent = self.rectangle
            if extent is None:
                raise EditorError("取り込む範囲の矩形を指定してください。")
        elif mode == "canvas":
            extent = QgsRectangle(self.canvas.extent()), self.canvas.mapSettings().destinationCrs()
        options = ExportOptions(
            selection=self.selection.currentData(), routes=self.routes.selected(),
            companies=self.companies.selected(), extent_mode=mode,
            canvas_extent=extent, merge=IMPORT.merge, join_distance=IMPORT.join_distance,
            deduplicate=IMPORT.deduplicate, simplify_distance=IMPORT.simplify_distance,
            max_spacing=IMPORT.max_spacing,
        )
        self.stop_rectangle()
        self.stop_tool()
        credits = self.credits.text().strip()

        def work(progress):
            origin, graph = import_graph(layer, options, None, credits, progress.span(0, 80))
            preview = build_node_preview(graph, origin, progress.span(80, 100))
            return PendingImport(options, credits, origin, graph), preview

        pending, preview = self.process("取り込む線形を準備しています…", work)
        if generation != self.import_generation:
            raise EditorError("プレビューの準備中に入力条件が変更されました。作り直してください。")
        self.show_import_preview(pending, preview)

    def show_import_preview(self, pending, preview_data):
        preview, nodes, junctions = preview_data
        self.preview_layer_id = None
        for previous in self.project.mapLayers().values():
            if previous.customProperty(PREVIEW_PROPERTY, False):
                self.project.removeMapLayer(previous.id())
        self.project.addMapLayer(preview, False)
        self.project.layerTreeRoot().insertLayer(0, preview)
        self.preview_layer_id = preview.id()
        self.pending_import = pending
        self.import_button.setText("プレビューを確認して取り込む")
        message = (
            f"取り込み予定のNode {nodes:,} 個（分岐 {junctions:,} 個）、Segment {len(pending.graph.segments):,} 本。"
        )
        destination = pending.destination
        if destination is not None:
            operation = "追記" if destination.append else "上書き"
            message += (
                f"\n{operation}先 {destination.path}"
                "\n保存先に合わせて線形を再計算しました。更新したプレビューを確認し、もう一度取り込むボタンを押してください。"
            )
        self.import_status.setText(message)

    def import_destination(self):
        append = self.import_target.currentData() == "append"
        path = self.require_session().package.path if append else self.save_path(allow_existing=True)
        if path is None:
            return None
        path = path.resolve()
        state = file_state(path)
        if append and state is None:
            raise EditorError("取り込み先のGeoPackageが見つかりません。")
        package = None
        if state is not None:
            if not path.is_file():
                raise EditorError("取り込み先にGeoPackageのファイル名を指定してください。")
            if self.session is not None and self.session.package.path == path:
                package = self.require_session().package
            else:
                package = Package.open(path)
        revision = package.revision if package else None
        return ImportDestination(path, package, state, revision, append)

    def check_import_destination(self, pending, destination):
        package = destination.package
        if (
            pending is not self.pending_import or file_state(destination.path) != destination.file_state
            or (package is not None and package.revision != destination.revision)
        ):
            self.invalidate_import()
            raise EditorError("入力条件または保存先が変わりました。プレビューを作り直してください。")
        if self.session is not None and self.session.package is package:
            self.require_session()

    def import_lines(self):
        pending = self.pending_import
        if pending is None:
            self.preview_import()
            return
        layer = self.source_layer()
        self.stop_rectangle()
        self.stop_tool()
        destination = pending.destination or self.import_destination()
        if destination is None:
            return
        self.check_import_destination(pending, destination)
        package = destination.package
        prepared = pending
        if package is not None:
            origin = package.latitude, package.longitude
            start_ids = package.graph.next_node, package.graph.next_segment
            existing_nodes = package.graph.nodes.values() if destination.append else ()
            needs_anchors = IMPORT.reduce_straight_nodes and existing_nodes and pending.destination is None
            if needs_anchors or (pending.origin, pending.start_ids) != (origin, start_ids):
                def recalculate(progress):
                    self.check_import_destination(pending, destination)
                    _, graph = import_graph(
                        layer, pending.options, origin, pending.credits, progress.span(0, 75), next_ids=start_ids,
                        existing_nodes=existing_nodes,
                    )
                    result = replace(pending, origin=origin, graph=graph, start_ids=start_ids, destination=destination)
                    progress.phase("プレビューと保存予定の線形を比較しています…", 75, 85)
                    if same_layout(pending.graph, pending.origin, graph, origin, self.project, progress):
                        return result, None
                    return result, build_node_preview(graph, origin, progress.span(85, 100))

                prepared, preview = self.process("保存先に合わせて線形を再計算しています…", recalculate)
                self.check_import_destination(pending, destination)
                if preview is not None:
                    self.show_import_preview(prepared, preview)
                    return

        if package is not None and not destination.append:
            answer = QMessageBox.question(
                self, PLUGIN_NAME,
                f"次のGeoPackageのNodeとSegmentを、今回の線形で上書きしますか？\n{destination.path}",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return

        def save(progress):
            progress.phase("編集用GeoPackageに保存しています…", 0, 100)
            self.check_import_destination(pending, destination)
            if package is None:
                return Package.create(destination.path, prepared.graph, local_crs(*prepared.origin), *prepared.origin)
            target = append_graph(package.graph, prepared.graph) if destination.append else prepared.graph
            package.save_edit(target)
            return package

        package = self.process("線形を取り込んでいます…", save)
        self.invalidate_import()
        if self.session is None or self.session.package is not package:
            self.use_package(package)
            self.session.zoom_to_track()
            self.layers.setLayer(layer)
        else:
            self.session.refresh()
            self.clear_plan()
            self.update_session()
        self.import_status.setText(
            f"Node {len(prepared.graph.nodes):,} 個とSegment {len(prepared.graph.segments):,} 本を取り込みました。"
            f"\n{destination.path}"
        )

    def save_path(self, *, allow_existing=False):
        settings = QgsSettings()
        folder = settings.value(f"{PLUGIN_ID}/workspace_folder", "", type=str)
        default = str(Path(folder) / "TrackBuilder.gpkg") if folder else "TrackBuilder.gpkg"
        if allow_existing and self.session is not None and self.session.is_open():
            default = str(self.session.package.path)
        filename, _ = QFileDialog.getSaveFileName(
            self, "編集用GeoPackageの保存先", default, "GeoPackage (*.gpkg)",
            options=QFileDialog.DontConfirmOverwrite,
        )
        if not filename:
            return None
        path = Path(filename)
        if path.suffix.lower() != ".gpkg":
            path = Path(f"{path}.gpkg")
        if path.exists() and not allow_existing:
            raise EditorError("新しいファイル名を指定してください。")
        return path

    def new_package(self):
        path = self.save_path()
        if path is None:
            return
        settings = self.canvas.mapSettings()
        source = settings.destinationCrs()
        if source.isValid():
            transform = QgsCoordinateTransform(source, QgsCoordinateReferenceSystem("EPSG:4326"), self.project)
            center = transform.transform(self.canvas.center())
            origin = center.y(), center.x()
        else:
            origin = (0.0, 0.0)
        self.use_package(Package.create(path, Graph(), local_crs(*origin), *origin))
        self.message("GeoPackageを作成しました。線路追加または線形取り込みを選択してください。")

    def open_package(self):
        folder = QgsSettings().value(f"{PLUGIN_ID}/workspace_folder", "", type=str)
        filename, _ = QFileDialog.getOpenFileName(self, "編集用GeoPackageを開く", folder, "GeoPackage (*.gpkg)")
        if filename:
            self.use_package(Package.open(filename))
            self.session.zoom_to_track()
            self.message("GeoPackageを開きました。")

    def save_package(self):
        package = self.require_session().package
        package.confirm_saved()
        self.message(f"確定済みの編集はGeoPackageに保存されています。\n{package.path}")

    def use_package(self, package):
        self.stop_rectangle()
        self.stop_tool()
        self.invalidate_import()
        session = Session(self.iface, package)
        self.disconnect_session()
        self.session = session
        session.nodes.selectionChanged.connect(self.selection_changed)
        session.segments.selectionChanged.connect(self.selection_changed)
        QgsSettings().setValue(f"{PLUGIN_ID}/workspace_folder", str(package.path.parent))
        self.clear_plan()
        self.update_session()
        self.import_target.setCurrentIndex(self.import_target.findData("append"))

    def update_session(self):
        ready = self.session is not None and self.session.is_open()
        self.workspace.setText(str(self.session.package.path) if ready else "編集用GeoPackageを開いてください。")
        self.save_button.setEnabled(ready)
        for mode, button in self.tools.items():
            button.setEnabled(ready)
            if mode in ("undo", "redo"):
                button.setEnabled(ready and bool(getattr(self.session.package, f"{mode}_stack")))
        self.selection_changed()
        self.import_target.model().item(self.import_target.findData("append")).setEnabled(ready)
        if not ready:
            self.import_target.setCurrentIndex(self.import_target.findData("file"))
        has_segments = ready and bool(self.session.package.graph.segments)
        self.plan_button.setEnabled(has_segments)
        self.generate_button.setEnabled(has_segments)

    def selection_changed(self, *_):
        ready = self.session is not None and self.session.is_open()
        nodes = self.session.nodes.selectedFeatureCount() if ready else 0
        segments = self.session.segments.selectedFeatureCount() if ready else 0
        self.edit_selection.setText(f"選択中のNode {nodes:,} 個、Segment {segments:,} 本" if ready else "")
        self.tools["delete"].setEnabled(bool(nodes or segments))

    def require_session(self):
        if self.session is None or not self.session.is_open():
            raise EditorError("編集用GeoPackageを開いてください。")
        if self.session.nodes.isEditable() or self.session.segments.isEditable():
            raise EditorError("QGIS標準の編集を終了してからTrack Builderを使用してください。")
        return self.session

    def stop_tool(self):
        tool, self.tool = self.tool, None
        if tool is not None:
            if self.canvas.mapTool() == tool:
                self.canvas.unsetMapTool(tool)
                self.iface.actionPan().trigger()
            tool.dispose()
        for button in self.tools.values():
            button.setChecked(False)

    def edit_action(self, mode):
        session = self.require_session()
        if mode == "delete":
            self.delete_selection()
        elif mode in ("undo", "redo"):
            self.stop_tool()
            self.stop_rectangle()
            if session.package.undo(reverse=mode == "redo"):
                self.graph_changed()
        else:
            previous = self.tool
            was_active = previous is not None and previous.mode == mode and self.canvas.mapTool() == previous
            self.stop_rectangle()
            self.stop_tool()
            if was_active:
                return
            self.tool = EditTool(self, session, mode)
            self.tool.deactivated.connect(lambda: self.tools[mode].setChecked(False))
            self.canvas.setMapTool(self.tool)
            self.canvas.setFocus()
            self.tools[mode].setChecked(True)

    def delete_selection(self):
        def delete():
            session = self.require_session()
            nodes = {f"N{fid:06d}" for fid in session.nodes.selectedFeatureIds()} & session.package.graph.nodes.keys()
            segments = {f"S{fid:06d}" for fid in session.segments.selectedFeatureIds()} & session.package.graph.segments.keys()
            if not nodes and not segments:
                raise EditorError("削除するNodeまたはSegmentを選択してください。")
            if not segments and all(session.package.graph.incident.get(node) for node in nodes):
                self.message("接続中のNodeを削除するには、削除するSegmentも選択してください。")
                return
            if self.tool is not None:
                self.tool.reset()

            def operation(graph):
                graph.remove_segments(segments)
                graph.remove_orphans(nodes & graph.nodes.keys())

            self.change(operation)

        self.perform(delete)

    def change(self, operation):
        package = self.require_session().package
        target = package.graph.copy()
        operation(target)
        if package.save_edit(target):
            self.graph_changed()

    def graph_changed(self):
        self.session.refresh()
        self.invalidate_import()
        self.clear_plan()
        self.update_session()
        self.message("GeoPackageに保存しました。")

    def invalidate_import(self, *_):
        self.import_generation += 1
        layer_id, self.preview_layer_id = self.preview_layer_id, None
        self.pending_import = None
        self.import_button.setText("線形を取り込む")
        if layer_id is not None:
            self.import_status.clear()
            if self.project.mapLayer(layer_id) is not None:
                self.project.removeMapLayer(layer_id)

    def clear_plan(self, *_):
        self.plan_summary.clear()

    def output_changed(self, *_):
        new = self.output_mode.currentData() == "new"
        for field in self.mod_fields.values():
            field.setEnabled(new)
        self.generate_button.setText("地形計画を表示" if self.action.currentData() == "plan" else "MODを生成")
        self.clear_plan()

    def browse_output(self):
        settings = QgsSettings()
        key = f"{PLUGIN_ID}/mod_output_folder"
        current = self.folder.text().strip() or settings.value(key, "", type=str)
        folder = QFileDialog.getExistingDirectory(
            self, "MOD出力先フォルダを選択", current,
            options=QFileDialog.ShowDirsOnly | QFileDialog.DontUseNativeDialog,
        )
        if folder:
            self.folder.setText(folder)
            settings.setValue(key, folder)

    def execute_export(self, action):
        session = self.require_session()
        track_mode = self.output_mode.currentData()
        self.stop_rectangle()
        self.stop_tool()
        if action in ("track", "combined") and track_mode == "replace":
            answer = QMessageBox.question(
                self, PLUGIN_NAME, "既存MODのNodeとSegmentをすべて置き換えますか？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return
        self.output_status.setText("処理中…")
        try:
            info = None
            if track_mode == "new" and action in ("combined", "terrain"):
                info = ModInfo(**{key: field.text().strip() for key, field in self.mod_fields.items()})
            request = ExportRequest(
                self.folder.text().strip(), PRESETS[self.preset.currentData()], action, track_mode, info,
            )
            result = self.process(
                "Railroader用のデータを準備しています…",
                lambda progress: run_export(session.package, request, lambda plan: self.plan_summary.setText(plan.summary()), progress),
            )
        except ExportCancelled:
            self.output_status.setText("処理をキャンセルしました。")
            return
        except (ExportError, OSError, ValueError, RuntimeError, ImportError, EditorError, QgsCsException) as error:
            self.output_status.setText(str(error))
            self.iface.messageBar().pushWarning(PLUGIN_NAME, str(error))
            return
        if action != "plan" and track_mode == "new":
            self.output_mode.blockSignals(True)
            self.output_mode.setCurrentIndex(self.output_mode.findData("append"))
            self.output_mode.blockSignals(False)
            for field in self.mod_fields.values():
                field.setEnabled(False)
        self.output_status.setText(result)

    def layers_removed(self, *_):
        if self.session is not None and not self.session.is_open():
            self.reset_project()
        elif self.preview_layer_id is not None and self.project.mapLayer(self.preview_layer_id) is None:
            self.invalidate_import()

    def visibility_changed(self, visible):
        if not visible:
            self.stop_rectangle()
            self.stop_tool()

    def reset_project(self):
        self.stop_rectangle()
        self.stop_tool()
        self.disconnect_session()
        self.session = None
        self.rectangle = None
        self.rectangle_button.setText("矩形を指定…")
        self.invalidate_import()
        self.clear_plan()
        self.update_session()

    def dispose(self):
        self.stop_rectangle()
        self.stop_tool()
        self.project.cleared.disconnect(self.reset_project)
        self.project.layersRemoved.disconnect(self.layers_removed)
        self.project.transformContextChanged.disconnect(self.invalidate_import)
        self.disconnect_source_layer()
        self.invalidate_import()
        self.rectangle_tool.deleteLater()

    def disconnect_session(self):
        if self.session is not None:
            for identifier in self.session.layer_ids:
                layer = self.project.mapLayer(identifier)
                if layer is not None:
                    layer.selectionChanged.disconnect(self.selection_changed)


class TrackBuilder:
    def __init__(self, iface):
        self.iface = iface
        self.panel = None
        self.action = None

    def initGui(self):
        icon = QgsApplication.getThemeIcon("/mActionAddLine.svg")
        self.action = QAction(icon, PLUGIN_NAME, self.iface.mainWindow())
        self.action.setObjectName(f"{PLUGIN_ID}_open")
        self.action.triggered.connect(self.show_panel)
        self.iface.addPluginToMenu(PLUGIN_NAME, self.action)
        self.iface.addToolBarIcon(self.action)

    def show_panel(self):
        if self.panel is None:
            self.panel = BuilderPanel(self.iface)
            self.iface.addDockWidget(Qt.RightDockWidgetArea, self.panel)
        self.panel.show()
        self.panel.raise_()

    def unload(self):
        if self.action is not None:
            self.iface.removePluginMenu(PLUGIN_NAME, self.action)
            self.iface.removeToolBarIcon(self.action)
            self.action.deleteLater()
        if self.panel is not None:
            self.panel.dispose()
            self.iface.removeDockWidget(self.panel)
            self.panel.deleteLater()
