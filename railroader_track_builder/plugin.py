from dataclasses import dataclass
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
    QGroupBox, QHBoxLayout, QLabel, QLineEdit, QListWidget, QMenu, QMessageBox, QPushButton, QScrollArea,
    QStyle, QToolButton, QVBoxLayout, QWidget,
)

from . import PLUGIN_ID, PLUGIN_NAME, VERSION
from .export_job import ExportRequest, run_export
from .exporter.file_output import file_state
from .exporter.line_processing import ExportOptions, import_fields, route_candidates
from .exporter.project import ModInfo, mod_folder_name, mod_root, require_existing_mod
from .exporter.terrain import ExportCancelled, ExportError
from .exporter.terrain_plan import PLAN_PROPERTY, clear_plan_layers
from .graph import EditorError, Graph, count_coincident_segments
from .import_lines import append_graph, import_graph, local_crs
from .map_tools import EditTool, INSTRUCTIONS, SELECTION_MODES
from .node_preview import PREVIEW_PROPERTY, build_node_preview
from .package import SEGMENT_FIELDS, Package
from .presets import DEFAULT_PRESET, GENERATION, IMPORT, PRESETS
from .progress import Progress, RectangleTool
from .session import ROLE, Session, layers_from_package


EDITOR_SEGMENT_FIELDS = {name for name, _ in SEGMENT_FIELDS}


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
        self.preview_extent = None
        self.preview_summary = ""
        self.last_imported_segments = set()
        self.output_folders = {"new": "", "existing": ""}
        self.import_generation = 0
        self.plan_generation = 0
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
        self.import_target.currentIndexChanged.connect(self.update_import_destination)
        self.routes.choices.itemSelectionChanged.connect(self.invalidate_import)
        self.companies.choices.itemSelectionChanged.connect(self.invalidate_import)
        self.action.currentIndexChanged.connect(self.update_output_controls)
        self.output_mode.currentIndexChanged.connect(self.output_changed)
        self.track_update.currentIndexChanged.connect(self.update_output_controls)
        self.preset.currentIndexChanged.connect(self.update_output_controls)
        self.height.currentIndexChanged.connect(self.update_output_controls)
        self.mod_fields["identifier"].textChanged.connect(self.update_output_controls)
        self.folder.textChanged.connect(self.output_folder_changed)
        self.visibilityChanged.connect(self.visibility_changed)
        self.project.cleared.connect(self.reset_project)
        self.project.layersAdded.connect(self.refresh_input_layers)
        self.project.layersRemoved.connect(self.layers_removed)
        self.project.transformContextChanged.connect(self.project_context_changed)
        self.canvas.extentsChanged.connect(self.update_extent_status)
        self.canvas.destinationCrsChanged.connect(self.canvas_crs_changed)
        self.refresh_input_layers()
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
        self.filter_status = label(group)
        form.addRow(self.filter_status)
        self.name_box = QWidget(group)
        names = QVBoxLayout(self.name_box)
        names.setContentsMargins(0, 0, 0, 0)
        self.routes = NameFilter(self.name_box, "路線名")
        self.companies = NameFilter(self.name_box, "運営会社名")
        names.addWidget(self.routes)
        names.addWidget(self.companies)
        refresh = QPushButton("候補を更新", group)
        refresh.clicked.connect(lambda: self.perform(self.load_names, self.import_status))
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
        self.extent_status = label(group)
        form.addRow(self.extent_status)
        self.import_target = combo(group, (
            ("GeoPackageを選んで保存（新規・上書き）", "file"),
            ("開いているGeoPackageに追記", "append"),
        ))
        form.addRow("取り込み先", self.import_target)
        self.preview_button = QPushButton("Nodeプレビュー", group)
        self.preview_button.clicked.connect(lambda: self.perform(self.preview_import, self.import_status))
        self.import_button = QPushButton("線形を取り込む", group)
        self.import_button.clicked.connect(lambda: self.perform(self.import_lines, self.import_status))
        self.import_context = label(group)
        form.addRow(self.import_context)
        self.preview_status = label(group)
        form.addRow(self.preview_status)
        self.import_status = label(group)
        self.import_status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        form.addRow(self.import_status)
        buttons = QHBoxLayout()
        buttons.addWidget(self.import_button)
        buttons.addWidget(self.preview_button)
        form.addRow(buttons)
        self.zoom_import_button = QPushButton("追加範囲を表示", group)
        self.zoom_import_button.clicked.connect(lambda: self.perform(self.show_imported_range, self.import_status))
        self.zoom_import_button.hide()
        form.addRow(self.zoom_import_button)
        return group

    def edit_controls(self):
        group = QGroupBox("線形編集", self)
        layout = QVBoxLayout(group)
        file_row = QHBoxLayout()
        for title, handler in (("新規GeoPackage…", self.new_package), ("開く…", self.open_package)):
            button = QPushButton(title, group)
            button.clicked.connect(lambda _=False, action=handler: self.perform(action))
            file_row.addWidget(button)
        layout.addLayout(file_row)
        self.workspace = label(group)
        layout.addWidget(self.workspace)
        selection_group = QGroupBox("選択", group)
        selection_grid = QGridLayout(selection_group)
        layout.addWidget(selection_group)
        grid = QGridLayout()
        self.tools = {}
        for mode, title, icon in (
            ("select", "クリック", "mActionSelect.svg"),
            ("rectangle_select", "矩形範囲", "mActionSelectRectangle.svg"),
            ("route_select", "経路区間", "mActionSelect.svg"),
            ("lay", "線路を描く", "mActionAddLine.svg"),
            ("connect", "2点間に線路を追加", "mActionMergeFeatures.svg"),
            ("add_node", "Node追加", "mActionAddPoint.svg"),
            ("move", "Node移動", "mActionMoveFeature.svg"),
            ("split", "線路区間を分割", "mActionSplitFeatures.svg"),
            ("delete", "削除", "mActionDeleteSelected.svg"),
            ("undo", "元に戻す", "mActionUndo.svg"),
            ("redo", "やり直す", "mActionRedo.svg"),
        ):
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
            if mode in INSTRUCTIONS:
                button.setToolTip(INSTRUCTIONS[mode])
            self.tools[mode] = button
            if mode in SELECTION_MODES:
                selection_grid.addWidget(button, 0, SELECTION_MODES.index(mode))
            else:
                index = len(self.tools) - len(SELECTION_MODES) - 1
                grid.addWidget(button, index // 2, index % 2)
        draw = self.tools["lay"]
        draw_menu = QMenu(draw)
        for mode, title in (("lay", "地図上から描く"), ("branch", "既存線路から分岐を描く")):
            action = draw_menu.addAction(title)
            action.triggered.connect(lambda _=False, tool_mode=mode: self.perform(lambda: self.edit_action(tool_mode)))
        draw.setMenu(draw_menu)
        draw.setPopupMode(QToolButton.MenuButtonPopup)
        draw.setToolTip("線路を描きます。メニューから既存線路を始点とする分岐を選べます。")
        self.tools["branch"] = draw
        layout.addLayout(grid)
        self.edit_selection = label(group)
        selection_grid.addWidget(self.edit_selection, 1, 0, 1, 3)
        self.edit_status = label(group)
        layout.addWidget(self.edit_status)
        return group

    def output_controls(self):
        group = QGroupBox("マップ出力", self)
        form = QFormLayout(group)
        self.new_mod_fields = QWidget(group)
        primary = QFormLayout(self.new_mod_fields)
        primary.setContentsMargins(0, 0, 0, 0)
        self.mod_fields = {}
        for key, title, placeholder in (
            ("name", "マップ名", "新規MODの表示名"),
            ("identifier", "MOD識別子", "例 example/my-map"),
            ("version", "MODバージョン", "例 1.0.0"),
        ):
            field = QLineEdit(self.new_mod_fields)
            field.setPlaceholderText(placeholder)
            primary.addRow(title, field)
            self.mod_fields[key] = field
        self.mod_fields["version"].setText("0.1.0")
        form.addRow(self.new_mod_fields)

        self.folder = QLineEdit(group)
        self.folder_label = label(group)
        self.folder_label.setBuddy(self.folder)
        browse = QPushButton("参照…", group)
        browse.clicked.connect(lambda: self.perform(self.browse_output, self.output_status))
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.folder, 1)
        folder_row.addWidget(browse)
        form.addRow(self.folder_label, folder_row)
        self.preset = combo(group, [(entry.title, key) for key, entry in PRESETS.items()])
        self.preset.setCurrentIndex(self.preset.findData(DEFAULT_PRESET))
        self.preset_label = label(group, "地形の種類")
        form.addRow(self.preset_label, self.preset)
        self.height = combo(group, (
            ("既存地形から計算", DEFAULT_PRESET), ("標高未指定のNodeに一定値を使用", "flat"),
        ))
        self.height_label = label(group, "線路の標高")
        form.addRow(self.height_label, self.height)
        self.height_status = label(group)
        form.addRow(self.height_status)

        toggle = QToolButton(group)
        toggle.setText("詳細設定")
        toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        toggle.setArrowType(Qt.RightArrow)
        toggle.setCheckable(True)
        form.addRow(toggle)
        details = QWidget(group)
        advanced = QFormLayout(details)
        advanced.setContentsMargins(0, 0, 0, 0)
        self.output_mode = combo(details, (("新規MOD", "new"), ("既存MODを更新", "existing")))
        advanced.addRow("出力方式", self.output_mode)
        self.action = QComboBox(details)
        advanced.addRow("実行モード", self.action)
        self.track_update = combo(details, (
            ("選択してください", None), ("既存MODに線路を追記", "append"), ("既存MODの線路を全置換", "replace"),
        ))
        self.track_update_label = label(details, "既存線路の扱い")
        advanced.addRow(self.track_update_label, self.track_update)

        self.optional_mod_fields = QWidget(details)
        optional = QFormLayout(self.optional_mod_fields)
        optional.setContentsMargins(0, 0, 0, 0)
        for key, title in (("author", "作者"), ("description", "説明"), ("license", "ライセンス")):
            field = QLineEdit(self.optional_mod_fields)
            optional.addRow(f"{title}（任意）", field)
            self.mod_fields[key] = field
        advanced.addRow(self.optional_mod_fields)
        details.hide()
        toggle.toggled.connect(details.setVisible)
        toggle.toggled.connect(lambda opened: toggle.setArrowType(Qt.DownArrow if opened else Qt.RightArrow))
        form.addRow(details)

        self.output_context = label(group)
        form.addRow(self.output_context)
        self.plan_summary = label(group)
        self.plan_summary.setTextInteractionFlags(Qt.TextSelectableByMouse)
        form.addRow(self.plan_summary)
        self.output_status = label(group)
        self.output_status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        form.addRow(self.output_status)
        self.plan_button = QPushButton("地形計画を確認", group)
        self.plan_button.clicked.connect(lambda: self.perform(lambda: self.execute_export("plan"), self.output_status))
        self.generate_button = QPushButton("MODを生成", group)
        self.generate_button.clicked.connect(
            lambda: self.perform(lambda: self.execute_export(self.action.currentData()), self.output_status),
        )
        buttons = QHBoxLayout()
        buttons.addWidget(self.generate_button)
        buttons.addWidget(self.plan_button)
        form.addRow(buttons)
        return group

    def perform(self, operation, status=None):
        if self.busy:
            return
        try:
            operation()
        except ExportCancelled:
            if status is None:
                self.message("処理をキャンセルしました。")
            else:
                status.setText("処理をキャンセルしました。")
        except (EditorError, ExportError, QgsCsException, OSError, RuntimeError, ValueError, ImportError, KeyError) as error:
            if status is None:
                self.message(str(error), warning=True)
            else:
                status.setText(str(error))

    def process(self, title, operation, *, inline=None):
        self.busy = True
        self.content.setEnabled(False)
        progress = None
        success = False
        try:
            progress = Progress(self, title, inline)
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
        if not self.is_source_layer(layer):
            raise EditorError("取り込み元のラインレイヤーを選択してください。")
        return layer

    def is_source_layer(self, layer):
        return (
            isinstance(layer, QgsVectorLayer) and layer.isValid()
            and layer.geometryType() == Qgis.GeometryType.Line
            and not self.exclude_input_layer(layer)
        )

    @staticmethod
    def exclude_input_layer(layer):
        return (
            layer.customProperty(ROLE, "") or layer.customProperty(PLAN_PROPERTY, False)
            or (
                isinstance(layer, QgsVectorLayer) and layer.providerType() == "ogr"
                and layer.source().partition("|")[0].lower().endswith(".gpkg")
                and EDITOR_SEGMENT_FIELDS.issubset(layer.fields().names())
            )
        )

    def refresh_input_layers(self, *_):
        self.layers.setExceptedLayerList([
            layer for layer in self.project.mapLayers().values() if self.exclude_input_layer(layer)
        ])

    def layer_changed(self, *_):
        self.disconnect_source_layer()
        self.invalidate_import()
        self.routes.clear()
        self.companies.clear()
        layer = self.layers.currentLayer()
        available = self.is_source_layer(layer)
        fields = import_fields(layer) if available else {}
        model = self.selection.model()
        model.item(self.selection.findData("route")).setEnabled("N02_003" in fields)
        model.item(self.selection.findData("company")).setEnabled("N02_004" in fields)
        model.item(self.selection.findData("both")).setEnabled({"N02_003", "N02_004"} <= fields.keys())
        self.selection.setCurrentIndex(0)
        if available:
            self.source_layer_id = layer.id()
            layer.selectionChanged.connect(self.source_selection_changed)
            layer.subsetStringChanged.connect(self.invalidate_import)
            layer.dataChanged.connect(self.invalidate_import)
            layer.layerModified.connect(self.invalidate_import)
            layer.crsChanged.connect(self.invalidate_import)
            layer.dataSourceChanged.connect(self.layer_changed)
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
            layer.dataSourceChanged.disconnect(self.layer_changed)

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
            self.perform(self.load_names, self.import_status)

    def load_names(self):
        layer = self.source_layer()
        generation = self.import_generation
        routes, companies = self.process(
            "抽出候補を読み込んでいます…",
            lambda progress: route_candidates(layer, import_fields(layer), progress),
            inline=self.import_status,
        )
        if generation != self.import_generation:
            raise EditorError("読み込み中に入力条件が変わりました。候補を更新してください。")
        self.invalidate_import()
        self.routes.set_names(routes)
        self.companies.set_names(companies)
        self.update_import_controls()
        self.import_status.setText(f"路線名 {len(routes):,} 件、運営会社名 {len(companies):,} 件を読み込みました。")

    def extent_changed(self, *_):
        self.invalidate_import()
        rectangle = self.source_extent.currentData() == "rectangle"
        self.rectangle_button.setEnabled(rectangle)
        if not rectangle:
            self.stop_rectangle()
        self.update_rectangle_outline()

    def start_rectangle(self):
        if not self.picking:
            self.stop_tool()
            self.previous_tool = self.canvas.mapTool()
            self.picking = True
            self.canvas.setMapTool(self.rectangle_tool)
            self.canvas.setFocus()
            self.import_status.setText("キャンバスをドラッグして取り込み範囲を指定してください。")

    def rectangle_selected(self, extent):
        if not self.picking or extent.isEmpty() or not extent.isFinite():
            return
        self.rectangle = QgsRectangle(extent), self.canvas.mapSettings().destinationCrs()
        self.invalidate_import()
        self.rectangle_button.setText("矩形を再指定…")
        self.stop_rectangle()
        self.update_rectangle_outline()
        self.import_status.setText("取り込み範囲を設定しました。")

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

    def current_canvas_extent(self):
        return QgsRectangle(self.canvas.extent()), self.canvas.mapSettings().destinationCrs()

    def canvas_crs_changed(self):
        self.update_rectangle_outline()
        self.update_extent_status()

    def project_context_changed(self):
        self.update_rectangle_outline()
        self.invalidate_import()
        self.clear_plan()

    def update_rectangle_outline(self):
        show = self.isVisible() and self.source_extent.currentData() == "rectangle"
        self.rectangle_tool.show_outline(self.rectangle if show else None)

    def update_extent_status(self):
        mode = self.source_extent.currentData()
        message = ""
        if mode == "canvas":
            rect, crs = self.current_canvas_extent()
            message = (
                f"取り込み実行時の表示範囲を使用します。現在 {crs.authid() or crs.description()} "
                f"X {rect.xMinimum():.6g}〜{rect.xMaximum():.6g} / Y {rect.yMinimum():.6g}〜{rect.yMaximum():.6g}"
            )
        elif mode == "rectangle":
            message = "地図上の枠を取り込み範囲として使います。" if self.rectangle else "地図上で矩形を指定してください。"
        self.extent_status.setText(message)
        stale = self.preview_extent is not None and self.preview_extent != self.current_canvas_extent()
        note = "\n表示範囲が変わったため、このプレビューは以前の範囲です。" if stale else ""
        self.preview_status.setText(self.preview_summary + note)

    def import_problem(self, layer):
        mode = self.selection.currentData()
        if not self.is_source_layer(layer):
            return "取り込み元のラインレイヤーを選んでください。"
        if not layer.crs().isValid():
            return "入力レイヤーの座標参照系（CRS）を設定してください。"
        missing = []
        if mode == "selected" and not layer.selectedFeatureCount():
            missing.append("地図上で入力レイヤーの地物を選択してください。")
        if mode in ("route", "both") and not self.routes.selected():
            missing.append("路線名を選択してください。")
        if mode in ("company", "both") and not self.companies.selected():
            missing.append("運営会社名を選択してください。")
        return "\n".join(missing)

    def update_import_controls(self):
        layer = self.layers.currentLayer()
        problem = self.import_problem(layer)
        mode = self.selection.currentData()
        notes = []
        if mode == "selected" and self.is_source_layer(layer):
            notes.append(f"選択地物 {layer.selectedFeatureCount():,} 件")
        elif mode == "both":
            notes.append("路線名と運営会社名の両方に一致する地物を取り込みます。")
        if problem:
            notes.append(problem)
        self.filter_status.setText("\n".join(notes))
        ready = not problem and (self.source_extent.currentData() != "rectangle" or self.rectangle is not None)
        self.import_button.setEnabled(ready)
        self.preview_button.setEnabled(ready)
        self.update_extent_status()

    def import_options(self, layer):
        problem = self.import_problem(layer)
        if problem:
            raise EditorError(problem)
        mode = self.source_extent.currentData()
        if mode == "rectangle" and self.rectangle is None:
            raise EditorError("取り込み範囲の矩形を指定してください。")
        extent = self.rectangle if mode == "rectangle" else self.current_canvas_extent() if mode == "canvas" else None
        return ExportOptions(
            selection=self.selection.currentData(), routes=self.routes.selected(),
            companies=self.companies.selected(), extent_mode=mode,
            canvas_extent=extent, merge=IMPORT.merge, join_distance=IMPORT.join_distance,
            deduplicate=IMPORT.deduplicate, simplify_distance=IMPORT.simplify_distance,
            max_spacing=IMPORT.max_spacing,
        )

    def preview_import(self):
        layer = self.source_layer()
        options = self.import_options(layer)
        generation = self.import_generation
        self.stop_rectangle()
        self.stop_tool()

        def work(progress):
            origin, graph = import_graph(layer, options, None, progress.span(0, 80))
            preview = build_node_preview(graph, origin, progress.span(80, 100))
            return graph, preview

        self.import_status.setText("Nodeプレビューを準備しています…")
        graph, (preview, nodes, junctions) = self.process("Nodeプレビューを準備しています…", work)
        if generation != self.import_generation:
            raise EditorError("プレビューの準備中に入力条件が変更されました。")
        self.clear_node_preview()
        self.project.addMapLayer(preview, False)
        self.project.layerTreeRoot().insertLayer(0, preview)
        self.preview_layer_id = preview.id()
        self.preview_extent = options.canvas_extent if options.extent_mode == "canvas" else None
        self.preview_summary = (
            f"プレビュー Node {nodes:,} 個（分岐 {junctions:,} 個）、Segment {len(graph.segments):,} 本"
        )
        self.update_extent_status()
        self.import_status.clear()

    def update_import_destination(self, *_):
        if self.import_target.currentData() == "append" and self.session is not None and self.session.is_open():
            self.import_context.setText(
                f"追記先 {self.session.package.path}\n既存線路と独立した線路として追加します。"
            )
        else:
            self.import_context.setText("［線形を取り込む］を押すと、新規保存または上書きするGeoPackageを選べます。")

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
            package.confirm_saved()
        revision = package.revision if package else None
        return ImportDestination(path, package, state, revision, append)

    def check_import_destination(self, generation, destination):
        package = destination.package
        if (
            generation != self.import_generation or file_state(destination.path) != destination.file_state
            or (package is not None and package.revision != destination.revision)
        ):
            raise EditorError("取り込み中に入力条件または保存先が変わりました。対象を確認して取り込み直してください。")
        if destination.append and (self.session is None or self.session.package is not package or not self.session.is_open()):
            raise EditorError("取り込み中に開いているGeoPackageが変わりました。")
        if package is not None and any(layer.isEditable() for layer in layers_from_package(self.project, package.path)):
            raise EditorError("取り込み先のQGIS標準の編集を終了してください。")

    def confirm_action(self, message):
        return QMessageBox.question(
            self, PLUGIN_NAME, message, QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) == QMessageBox.Yes

    def confirm_duplicate(self, target, count):
        return self.confirm_action(
            f"追記先 {target}\n"
            f"既存線路と両端がほぼ同じSegmentが {count:,} 本あります。線路が重複する可能性があります。"
            "\n独立した線路として追記しますか？"
        )

    def import_lines(self):
        layer = self.source_layer()
        # Capture the current canvas extent when the user starts the import.
        options = self.import_options(layer)
        generation = self.import_generation
        self.stop_rectangle()
        self.stop_tool()
        destination = self.import_destination()
        if destination is None:
            return
        self.check_import_destination(generation, destination)
        package = destination.package
        operation = "追記" if destination.append else "上書き" if package else "新規保存"
        if not destination.append:
            self.import_context.setText(f"{operation}先 {destination.path}")
        if package is not None and not destination.append and not self.confirm_action(
            f"上書き先 {destination.path}\n"
            f"既存のNode {len(package.graph.nodes):,} 個とSegment {len(package.graph.segments):,} 本を、"
            "今回取り込む線路に置き換えます。\n上書きしますか？"
        ):
            raise ExportCancelled()

        def work(progress):
            self.check_import_destination(generation, destination)
            origin = (package.latitude, package.longitude) if package else None
            next_ids = (package.graph.next_node, package.graph.next_segment) if package else (1, 1)
            existing_nodes = package.graph.nodes.values() if destination.append else ()
            origin, imported = import_graph(
                layer, options, origin, progress.span(0, 80), next_ids=next_ids,
                existing_nodes=existing_nodes,
            )
            target = imported
            if destination.append:
                progress.phase("既存線路と重なる区間を確認しています…", 80, 95)
                existing = package.graph
                duplicates = count_coincident_segments(
                    (existing.ends(segment) for segment in existing.segments.values()),
                    (imported.ends(segment) for segment in imported.segments.values()), progress,
                )
                if duplicates:
                    progress.confirm(lambda: self.confirm_duplicate(destination.path, duplicates))
                target = append_graph(existing, imported)
            progress.phase("編集用GeoPackageに保存しています…", 95, 100)
            self.check_import_destination(generation, destination)
            if package is None:
                return Package.create(destination.path, imported, local_crs(*origin), *origin), imported
            package.save_edit(target)
            return package, imported

        self.import_status.setText(f"線形を取り込んでいます…\n{destination.path}")
        saved, imported = self.process("線形を取り込んでいます…", work)
        self.invalidate_import()
        if self.session is None or self.session.package is not saved:
            self.use_package(saved)
            self.layers.setLayer(layer)
        else:
            self.session.refresh()
            self.clear_plan()
        self.last_imported_segments = set(imported.segments) if destination.append else set()
        self.update_session()
        if destination.append:
            self.session.select(segments=self.last_imported_segments)
        else:
            self.session.zoom_to_track()
        if not destination.append:
            self.import_context.setText(f"{operation}先 {destination.path}")
        self.import_status.setText(
            f"Node {len(imported.nodes):,} 個、Segment {len(imported.segments):,} 本を{operation}しました。"
            + ("\n［追加範囲を表示］で既存線路との位置関係を確認できます。" if destination.append else "")
        )

    def show_imported_range(self):
        session = self.require_session()
        graph = session.package.graph
        segments = self.last_imported_segments & graph.segments.keys()
        nodes = {key for identifier in segments for key in (graph.segments[identifier].a, graph.segments[identifier].b)}
        if nodes:
            for identifier in session.layer_ids:
                item = self.project.layerTreeRoot().findLayer(identifier)
                if item is not None:
                    item.setItemVisibilityCheckedParentRecursive(True)
            session.select(segments=segments)
            session.zoom_to_track(nodes)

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
        self.message(f"GeoPackageを作成しました。Node 0 個、Segment 0 本。\n{self.session.package.path}")

    def open_package(self):
        folder = QgsSettings().value(f"{PLUGIN_ID}/workspace_folder", "", type=str)
        filename, _ = QFileDialog.getOpenFileName(self, "編集用GeoPackageを開く", folder, "GeoPackage (*.gpkg)")
        if filename:
            self.use_package(Package.open(filename))
            self.session.zoom_to_track()
            graph = self.session.package.graph
            self.message(
                f"GeoPackageを開きました。Node {len(graph.nodes):,} 個、Segment {len(graph.segments):,} 本。"
                f"\n{self.session.package.path}"
            )

    def use_package(self, package):
        self.stop_rectangle()
        self.stop_tool()
        self.invalidate_import()
        session = Session(self.iface, package)
        self.disconnect_session()
        self.session = session
        self.last_imported_segments.clear()
        session.nodes.selectionChanged.connect(self.selection_changed)
        session.segments.selectionChanged.connect(self.selection_changed)
        QgsSettings().setValue(f"{PLUGIN_ID}/workspace_folder", str(package.path.parent))
        self.clear_plan()
        self.import_target.setCurrentIndex(self.import_target.findData("file"))
        self.update_session()

    def update_session(self):
        ready = self.session is not None and self.session.is_open()
        if ready:
            path = self.session.package.path
            self.workspace.setText(f"{path.name} / 自動保存済み")
            self.workspace.setToolTip(str(path))
        else:
            self.workspace.setText("編集中のGeoPackageはありません。")
            self.workspace.setToolTip("")
        for mode, button in self.tools.items():
            button.setEnabled(ready)
            if mode in ("undo", "redo"):
                button.setEnabled(ready and bool(getattr(self.session.package, f"{mode}_stack")))
        self.selection_changed()
        self.import_target.model().item(self.import_target.findData("append")).setEnabled(ready)
        if not ready:
            self.import_target.setCurrentIndex(self.import_target.findData("file"))
        self.update_import_destination()
        self.zoom_import_button.setVisible(bool(ready and self.last_imported_segments & self.session.package.graph.segments.keys()))
        self.update_output_buttons()

    def selection_changed(self, *_):
        ready = self.session is not None and self.session.is_open()
        nodes = self.session.nodes.selectedFeatureCount() if ready else 0
        segments = self.session.segments.selectedFeatureCount() if ready else 0
        self.edit_selection.setText(f"選択中のNode {nodes:,} 個、Segment {segments:,} 本" if ready else "")
        self.tools["delete"].setEnabled(bool(nodes or segments))

    def require_session(self):
        if self.session is None or not self.session.is_open():
            raise EditorError("編集用GeoPackageを開いてください。")
        if any(layer.isEditable() for layer in layers_from_package(self.project, self.session.package.path)):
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
            package = session.package
            try:
                saved = package.undo(reverse=mode == "redo")
            except (EditorError, OSError, RuntimeError, ValueError):
                self.workspace.setText(f"{package.path.name} / 今回の編集は保存できませんでした")
                raise
            if saved:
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
        try:
            saved = package.save_edit(target)
        except (EditorError, OSError, RuntimeError, ValueError):
            self.workspace.setText(f"{package.path.name} / 今回の編集は保存できませんでした")
            raise
        if saved:
            self.graph_changed()

    def graph_changed(self):
        self.session.refresh()
        self.invalidate_import()
        self.clear_plan()
        self.update_session()
        graph = self.session.package.graph
        self.message(
            f"保存しました。現在のNode {len(graph.nodes):,} 個、Segment {len(graph.segments):,} 本。"
            f"\n{self.session.package.path}"
        )

    def clear_node_preview(self):
        layer_id, self.preview_layer_id = self.preview_layer_id, None
        self.preview_extent = None
        self.preview_summary = ""
        if layer_id is not None and self.project.mapLayer(layer_id) is not None:
            self.project.removeMapLayer(layer_id)

    def invalidate_import(self, *_):
        self.import_generation += 1
        self.clear_node_preview()
        self.update_import_controls()

    def clear_plan(self, *_):
        self.plan_generation += 1
        self.plan_summary.clear()
        clear_plan_layers(self.project)

    def reset_track_update(self):
        blocked = self.track_update.blockSignals(True)
        self.track_update.setCurrentIndex(0)
        self.track_update.blockSignals(blocked)

    def output_changed(self, *_):
        mode = self.output_mode.currentData()
        new = mode == "new"
        self.folder_label.setText("出力先の親フォルダー" if new else "更新するMODフォルダー")
        self.folder.setPlaceholderText("この中にMODフォルダーを作成" if new else "Info.jsonがあるフォルダー")
        folder_blocked = self.folder.blockSignals(True)
        self.folder.setText(self.output_folders[mode])
        self.folder.blockSignals(folder_blocked)
        current = self.action.currentData()
        blocked = self.action.blockSignals(True)
        self.action.clear()
        for title, action in (("地形・線路一括", "combined"), ("地形のみ", "terrain"), ("線路のみ", "track")):
            if not new or action != "track":
                self.action.addItem(title, action)
        self.action.setCurrentIndex(max(0, self.action.findData(current)))
        self.action.blockSignals(blocked)
        self.reset_track_update()
        self.update_output_controls()

    def output_folder_changed(self, folder):
        self.output_folders[self.output_mode.currentData()] = folder
        self.reset_track_update()
        self.update_output_controls()

    def update_output_controls(self, *_):
        new = self.output_mode.currentData() == "new"
        action = self.action.currentData()
        track_only = action == "track"
        updates_track = not new and action != "terrain"
        self.new_mod_fields.setVisible(new)
        self.optional_mod_fields.setVisible(new)
        self.track_update_label.setVisible(updates_track)
        self.track_update.setVisible(updates_track)
        self.preset_label.setVisible(not track_only)
        self.preset.setVisible(not track_only)
        self.height_label.setVisible(track_only)
        self.height.setVisible(track_only)
        self.height_status.setVisible(track_only)
        if track_only:
            height = GENERATION.flat_height + GENERATION.automatic.offset
            self.height_status.setText(
                "標高未指定のNodeは既存地形から計算します。"
                if self.height.currentData() == DEFAULT_PRESET
                else f"標高未指定のNodeは {height:g} mで出力します。"
            )
        choice = self.track_update.currentData()
        modes = {"combined": "地形・線路一括", "terrain": "地形のみ", "track": "線路のみ"}
        operation = "新規MOD" if new else "既存MODの更新"
        details = ""
        if updates_track:
            if not choice:
                details = "\n［詳細設定］で既存線路の扱いを選んでください。"
            elif choice == "append":
                details = "\n既存線路と独立した線路として追記します。"
            else:
                details = "\n既存のNode・Segmentを今回の線路に置き換えます。"
        folder = self.folder.text().strip()
        destination = f"出力先 {folder or '未指定'}"
        if folder and new:
            try:
                name = mod_folder_name(self.mod_fields["identifier"].text().strip())
                destination = f"作成先 {Path(folder) / name}"
            except ExportError:
                destination = "作成先は有効なMOD識別子を入力すると表示されます。"
        self.output_context.setText(f"{operation} / {modes.get(action, '地形・線路一括')}\n{destination}" + details)
        self.update_output_buttons()
        self.clear_plan()

    def update_output_buttons(self):
        has_segments = self.session is not None and self.session.is_open() and bool(self.session.package.graph.segments)
        new = self.output_mode.currentData() == "new"
        folder = bool(self.folder.text().strip())
        choice = new or self.action.currentData() == "terrain" or self.track_update.currentData() is not None
        self.plan_button.setEnabled(has_segments and (new or folder))
        self.generate_button.setEnabled(has_segments and folder and choice)

    def browse_output(self):
        settings = QgsSettings()
        setting = "mod_output_parent" if self.output_mode.currentData() == "new" else "mod_output_folder"
        key = f"{PLUGIN_ID}/{setting}"
        current = self.folder.text().strip() or settings.value(key, "", type=str)
        folder = QFileDialog.getExistingDirectory(
            self, f"{self.folder_label.text()}を選択", current,
            options=QFileDialog.ShowDirsOnly | QFileDialog.DontUseNativeDialog,
        )
        if folder:
            self.folder.setText(folder)
            settings.setValue(key, folder)

    def execute_export(self, action):
        session = self.require_session()
        session.package.confirm_saved()
        new = self.output_mode.currentData() == "new"
        chosen_action = self.action.currentData()
        track_mode = "new" if new else "update"
        folder = self.folder.text().strip()
        info = None
        if action != "plan":
            if new:
                if action in ("combined", "terrain"):
                    info = ModInfo(**{key: field.text().strip() for key, field in self.mod_fields.items()})
            else:
                folder = str(mod_root(folder))
                require_existing_mod(Path(folder))
                if action != "terrain":
                    track_mode = self.track_update.currentData()
                    if track_mode is None:
                        raise ExportError("［詳細設定］で追記または線路の全置換を選んでください。")
        if track_mode == "replace" and not self.confirm_action(
            f"置換先 {folder}\n既存MODのNodeとSegmentをすべて今回の線路に置き換えます。\n全置換しますか？"
        ):
            raise ExportCancelled()
        preset = self.height.currentData() if chosen_action == "track" else self.preset.currentData()
        request = ExportRequest(
            folder, PRESETS[preset], action, track_mode, info, plan_adds_terrain=chosen_action != "track",
        )
        self.stop_rectangle()
        self.stop_tool()
        self.clear_plan()
        generation = self.plan_generation

        def report_plan(plan):
            if generation == self.plan_generation:
                self.plan_summary.setText(plan.summary())
            else:
                clear_plan_layers(self.project)

        title = "地形計画を作成しています…" if action == "plan" else "MODの出力を準備しています…"
        self.output_status.setText(title)
        result = self.process(
            title,
            lambda progress: run_export(
                session.package, request, report_plan, progress, confirm_append=self.confirm_duplicate,
            ),
        )
        if action == "plan" and generation != self.plan_generation:
            raise ExportError("計画中に出力条件が変わりました。地形計画を作り直してください。")
        self.output_status.setText(result)

    def layers_removed(self, *_):
        if self.session is not None and not self.session.is_open():
            self.reset_project()
        elif self.preview_layer_id is not None and self.project.mapLayer(self.preview_layer_id) is None:
            self.invalidate_import()
        self.refresh_input_layers()

    def visibility_changed(self, visible):
        if not visible:
            self.stop_rectangle()
            self.stop_tool()
        self.update_rectangle_outline()

    def reset_project(self):
        self.stop_rectangle()
        self.stop_tool()
        self.disconnect_session()
        self.session = None
        self.rectangle = None
        self.last_imported_segments.clear()
        self.rectangle_button.setText("矩形を指定…")
        self.update_rectangle_outline()
        self.invalidate_import()
        self.clear_plan()
        self.update_session()

    def dispose(self):
        self.stop_rectangle()
        self.stop_tool()
        self.project.cleared.disconnect(self.reset_project)
        self.project.layersAdded.disconnect(self.refresh_input_layers)
        self.project.layersRemoved.disconnect(self.layers_removed)
        self.project.transformContextChanged.disconnect(self.project_context_changed)
        self.canvas.extentsChanged.disconnect(self.update_extent_status)
        self.canvas.destinationCrsChanged.disconnect(self.canvas_crs_changed)
        self.disconnect_source_layer()
        self.clear_node_preview()
        self.clear_plan()
        self.rectangle_tool.dispose()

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
