"""Desktop workspace. Heavy PDF and rendering imports live in editor_worker."""
import json
import math
import os
from pathlib import Path
import sys
import time

from .performance import measure, record

with measure("ui.import.qt"):
    from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

from .editor_project import check_style, default_design, design_code, floor, make_lot, make_variants, new_project
from .editor_theme import STYLE
from .performance import cache_dir
from uuid import uuid4

MISSING = object()


class MappingEdit(G.QUndoCommand):
    def __init__(self, mapping, key, value, title, changed):
        super().__init__(title)
        self.mapping, self.key, self.after = mapping, key, value
        self.before = mapping.get(key, MISSING)
        self.changed = changed

    def apply(self, value):
        if value is MISSING:
            self.mapping.pop(self.key, None)
        else:
            self.mapping[self.key] = value
        self.changed()

    def undo(self):
        self.apply(self.before)

    def redo(self):
        self.apply(self.after)


class Worker(C.QObject):
    progress = C.Signal(int, int)
    problem = C.Signal(str)

    def __init__(self, parent):
        super().__init__(parent)
        self.process = C.QProcess(self)
        self.process.readyReadStandardOutput.connect(self.receive)
        self.process.readyReadStandardError.connect(self.stderr)
        self.process.started.connect(self.flush)
        self.process.errorOccurred.connect(self.process_error)
        self.process.finished.connect(self.finished)
        self.buffer = b""
        self.waiting = []
        self.pending = {}
        self.sequence = 0
        self.active = None
        self.lanes = {}

    def cancel(self, lane):
        obsolete = self.lanes.pop(lane, None)
        if obsolete is not None:
            self.pending.pop(obsolete, None)
            self.waiting = [(key, data) for key, data in self.waiting if key != obsolete]

    def submit(self, command, args, success, failure=None, *, lane=None):
        if lane is not None:
            self.cancel(lane)
        self.sequence += 1
        if lane is not None:
            self.lanes[lane] = self.sequence
        self.pending[self.sequence] = (success, failure or self.problem.emit)
        data = (json.dumps({"id": self.sequence, "command": command, "args": args},
                           ensure_ascii=True) + "\n").encode()
        self.waiting.append((self.sequence, data))
        state = self.process.state()
        if state == C.QProcess.ProcessState.NotRunning:
            boot = os.environ.get("PLANSTUDIO_BOOTSTRAP")
            command_line = ["-I", "-B", "-X", "utf8", boot, "--worker"] if boot else ["-m", "planstudio.editor_worker"]
            program = Path(sys.executable)
            if program.name.lower() == "pythonw.exe":
                program = program.with_name("python.exe")
            self.process.start(str(program), command_line)
        elif state == C.QProcess.ProcessState.Running:
            self.flush()

    def flush(self):
        if self.active is None and self.waiting:
            self.active, data = self.waiting.pop(0)
            self.process.write(data)

    def receive(self):
        self.buffer += bytes(self.process.readAllStandardOutput())
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            if reply.get("event") == "progress":
                self.progress.emit(reply["done"], reply["total"])
            elif reply.get("id") == self.active:
                key, self.active = self.active, None
                for lane, request in list(self.lanes.items()):
                    if request == key:
                        del self.lanes[lane]
                callback = self.pending.pop(key, None)
                if callback is not None:
                    success, failure = callback
                    if "error" in reply:
                        failure(reply["error"])
                    else:
                        success(reply["result"])
                self.flush()

    def stderr(self):
        self.process.readAllStandardError()

    def process_error(self, _error):
        if self.process.state() == C.QProcess.ProcessState.NotRunning:
            self.finished()

    def finished(self, *_):
        pending, self.pending = self.pending, {}
        self.waiting.clear()
        self.buffer = b""
        self.active = None
        self.lanes.clear()
        for _, failure in pending.values():
            failure("Процесс обработки остановился. Откройте документ повторно.")

    def shutdown(self):
        self.pending.clear()
        if self.process.state() != C.QProcess.ProcessState.NotRunning:
            self.process.closeWriteChannel()
            if not self.process.waitForFinished(300):
                self.process.kill()
                self.process.waitForFinished(400)


FURNITURE_MIME = "application/x-planstudio-block"


class LibraryList(W.QListWidget):
    def mimeData(self, items):
        data = C.QMimeData()
        if items:
            data.setData(FURNITURE_MIME, items[0].data(C.Qt.ItemDataRole.UserRole).encode())
        return data


class Canvas(W.QGraphicsView):
    select_at = C.Signal(C.QPointF)
    polygon_done = C.Signal(list)
    measured = C.Signal(list)
    area_selected = C.Signal(list)
    furniture_dropped = C.Signal(str, list)
    view_changed = C.Signal()

    def __init__(self):
        super().__init__()
        self.scene_ref = W.QGraphicsScene(self)
        self.setScene(self.scene_ref)
        self.setDragMode(W.QGraphicsView.DragMode.ScrollHandDrag)
        self.setAcceptDrops(True)
        self.setRenderHint(G.QPainter.RenderHint.Antialiasing)
        self.vertices = None
        self.mark = None
        self.measure_points = None
        self.moving_vertex = None
        self.editing_outline = False
        self.area_start = None
        self.area_mode = False

    def dragEnterEvent(self, event):
        if event.mimeData().hasFormat(FURNITURE_MIME):
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if event.mimeData().hasFormat(FURNITURE_MIME):
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event):
        if event.mimeData().hasFormat(FURNITURE_MIME):
            block = bytes(event.mimeData().data(FURNITURE_MIME)).decode()
            point = self.mapToScene(event.position().toPoint())
            self.furniture_dropped.emit(block, [point.x(), point.y()])
            event.acceptProposedAction()
        else:
            super().dropEvent(event)

    def wheelEvent(self, event):
        self.setTransformationAnchor(W.QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        ratio = 1.18 if event.angleDelta().y() > 0 else 1 / 1.18
        if 0.03 <= self.transform().m11() * ratio <= 40:
            self.scale(ratio, ratio)
            self.view_changed.emit()

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        self.view_changed.emit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.view_changed.emit()

    def begin_polygon(self, vertices=None):
        self.measure_points = None
        self.vertices = [list(p) for p in vertices] if vertices else []
        self.editing_outline = bool(vertices)
        self.moving_vertex = None
        if vertices:
            self.mark_polygon(self.vertices)
        self.setDragMode(W.QGraphicsView.DragMode.NoDrag)
        self.setCursor(C.Qt.CursorShape.CrossCursor)

    def finish_polygon(self):
        if self.vertices is None or len(self.vertices) < 3:
            return
        vertices, self.vertices = self.vertices, None
        self.setDragMode(W.QGraphicsView.DragMode.ScrollHandDrag)
        self.unsetCursor()
        self.moving_vertex = None
        self.polygon_done.emit(vertices)

    def start_measurement(self):
        self.vertices = None
        self.measure_points = []
        self.setDragMode(W.QGraphicsView.DragMode.NoDrag)
        self.setCursor(C.Qt.CursorShape.CrossCursor)

    def start_area(self):
        self.vertices = self.measure_points = None
        self.area_mode = True
        self.area_start = None
        self.setDragMode(W.QGraphicsView.DragMode.NoDrag)
        self.setCursor(C.Qt.CursorShape.CrossCursor)

    def mousePressEvent(self, event):
        self.clicked = event.position().toPoint()
        if self.area_mode and event.button() == C.Qt.MouseButton.LeftButton:
            self.area_start = self.mapToScene(self.clicked)
            return
        if self.measure_points is not None and event.button() == C.Qt.MouseButton.LeftButton:
            spot = self.mapToScene(self.clicked)
            if self.sceneRect().contains(spot):
                self.measure_points.append([spot.x(), spot.y()])
                if len(self.measure_points) == 2:
                    positions, self.measure_points = self.measure_points, None
                    self.setDragMode(W.QGraphicsView.DragMode.ScrollHandDrag)
                    self.unsetCursor()
                    self.measured.emit(positions)
            return
        if self.vertices is not None:
            if event.button() == C.Qt.MouseButton.RightButton:
                self.finish_polygon()
                return
            if event.button() == C.Qt.MouseButton.LeftButton:
                spot = self.mapToScene(self.clicked)
                if self.sceneRect().contains(spot):
                    if self.editing_outline and self.moving_vertex is None:
                        vertex = min(range(len(self.vertices)), key=lambda i: math.dist(
                            self.vertices[i], (spot.x(), spot.y())))
                        if math.dist(self.vertices[vertex], (spot.x(), spot.y())) * self.transform().m11() <= 14:
                            self.moving_vertex = vertex
                            return
                    if self.moving_vertex is not None:
                        self.vertices[self.moving_vertex] = [spot.x(), spot.y()]
                        self.moving_vertex = None
                    else:
                        self.vertices.append([spot.x(), spot.y()])
                    self.mark_polygon(self.vertices)
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.area_mode and self.area_start is not None:
            current = self.mapToScene(event.position().toPoint())
            self.mark_polygon([[self.area_start.x(), self.area_start.y()],
                [current.x(), self.area_start.y()], [current.x(), current.y()], [self.area_start.x(), current.y()]])
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.area_mode and self.area_start is not None and event.button() == C.Qt.MouseButton.LeftButton:
            rect = C.QRectF(self.area_start, self.mapToScene(event.position().toPoint())).normalized()
            self.area_start = None
            self.area_mode = False
            self.unsetCursor()
            self.setDragMode(W.QGraphicsView.DragMode.ScrollHandDrag)
            if rect.width() > 0 and rect.height() > 0:
                self.area_selected.emit([rect.left(), rect.top(), rect.right(), rect.bottom()])
            return
        super().mouseReleaseEvent(event)
        if (self.vertices is None and event.button() == C.Qt.MouseButton.LeftButton
                and (event.position().toPoint() - self.clicked).manhattanLength() < 4):
            self.select_at.emit(self.mapToScene(event.position().toPoint()))

    def mark_polygon(self, vertices):
        if self.mark is not None:
            self.scene_ref.removeItem(self.mark)
        self.mark = self.scene_ref.addPolygon(G.QPolygonF([C.QPointF(*p) for p in vertices]),
            G.QPen(G.QColor("#019dba"), 1.4), G.QBrush(G.QColor(0, 157, 186, 36)))


class ExportDialog(W.QDialog):
    def __init__(self, studio):
        super().__init__(studio)
        self.studio = studio
        self.setWindowTitle("Экспорт материалов")
        self.resize(790, 560)
        layout = W.QHBoxLayout(self)
        fields = W.QVBoxLayout()
        layout.addLayout(fields, 3)
        heading = W.QLabel("Экспорт выбранного этажа")
        heading.setObjectName("heading")
        fields.addWidget(heading)
        self.targets = W.QListWidget()
        active = studio.active()
        for lot in [None, *active["lots"]]:
            variants = studio.variants_for(lot)
            for variant in variants:
                title = (lot["name"] if lot else "Этаж целиком") + " · " + variant["name"]
                item = W.QListWidgetItem(title, self.targets)
                item.setData(C.Qt.ItemDataRole.UserRole, {"lot": lot, "variant": variant["overrides"], "name": title,
                             "layout_variant": variant if lot else None})
                first_variant = variant is variants[0]
                default = (lot is None and studio.current_lot is None) or (
                    lot is not None and lot["id"] == studio.current_lot)
                item.setCheckState(C.Qt.CheckState.Checked if default and first_variant else C.Qt.CheckState.Unchecked)
                if variant.get("kind") in {"B", "V1", "V2"} and not (
                        variant.get("annotations") or variant.get("placements")):
                    item.setFlags(item.flags() & ~C.Qt.ItemFlag.ItemIsEnabled)
                    item.setToolTip("Сначала настройте этот вариант.")
        fields.addWidget(self.targets)
        form = W.QFormLayout()
        formats = W.QHBoxLayout()
        self.formats = {name: W.QCheckBox(name.upper()) for name in ("svg", "pdf", "png")}
        for toggle in self.formats.values():
            toggle.setChecked(True)
            formats.addWidget(toggle)
        form.addRow("Форматы", formats)
        self.alpha = W.QCheckBox("Прозрачный PNG")
        form.addRow("", self.alpha)
        self.dpi = W.QSpinBox()
        self.dpi.setRange(36, 600)
        self.dpi.setValue(144)
        form.addRow("Разрешение PNG", self.dpi)
        self.prefix = W.QLineEdit("plan")
        form.addRow("Префикс имён", self.prefix)
        self.directory = W.QLineEdit()
        browse = W.QPushButton("Выбрать")
        browse.clicked.connect(self.choose_directory)
        row = W.QHBoxLayout()
        row.addWidget(self.directory)
        row.addWidget(browse)
        form.addRow("Папка", row)
        fields.addLayout(form)
        self.bar = W.QProgressBar()
        fields.addWidget(self.bar)
        self.report = W.QPlainTextEdit()
        self.report.setReadOnly(True)
        self.report.setMaximumHeight(105)
        fields.addWidget(self.report)
        self.start = W.QPushButton("Экспортировать")
        self.start.setObjectName("primary")
        self.start.clicked.connect(self.run_export)
        fields.addWidget(self.start)
        self.preview = W.QLabel("Предпросмотр")
        self.preview.setAlignment(C.Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumWidth(284)
        layout.addWidget(self.preview, 2)
        self.targets.currentItemChanged.connect(self.refresh_preview)
        self.targets.itemChanged.connect(lambda item: self.targets.setCurrentItem(item)
                                         if item.checkState() == C.Qt.CheckState.Checked else None)
        chosen = next((i for i in range(self.targets.count())
                       if self.targets.item(i).checkState() == C.Qt.CheckState.Checked), 0)
        self.targets.setCurrentRow(chosen)
        studio.worker.progress.connect(self.progress)

    def choose_directory(self):
        directory = W.QFileDialog.getExistingDirectory(self, "Куда сохранить материалы")
        if directory:
            self.directory.setText(directory)

    def refresh_preview(self, current, _previous):
        if not current:
            return
        target = current.data(C.Qt.ItemDataRole.UserRole)
        self.studio.worker.submit("preview", {**self.studio.render_args(), "variant": target["variant"],
                                             "preview_lot": target["lot"], "layout_lot": target["lot"],
                                             "layout_variant": target["layout_variant"]},
                                  self.show_preview, self.report.setPlainText, lane="export_preview")

    def show_preview(self, result):
        self.preview.setPixmap(G.QPixmap(result["png"]).scaled(
            290, 485, C.Qt.AspectRatioMode.KeepAspectRatio, C.Qt.TransformationMode.SmoothTransformation))

    def progress(self, value, total):
        self.bar.setRange(0, total)
        self.bar.setValue(value)

    def run_export(self):
        targets = [self.targets.item(i).data(C.Qt.ItemDataRole.UserRole)
                   for i in range(self.targets.count())
                   if self.targets.item(i).checkState() == C.Qt.CheckState.Checked]
        if not self.directory.text().strip():
            self.report.setPlainText("Выберите папку экспорта.")
            return
        options = {"targets": targets, "formats": [name for name, flag in self.formats.items() if flag.isChecked()],
                   "dpi": self.dpi.value(), "transparent": self.alpha.isChecked(),
                   "prefix": self.prefix.text().strip(), "directory": self.directory.text()}
        self.start.setEnabled(False)
        self.report.setPlainText("Экспорт для внутреннего ревью…")
        self.studio.worker.submit("export", {**self.studio.render_args(), "options": options}, self.finished,
                                  self.failed)

    def failed(self, reason):
        self.report.setPlainText(reason)
        self.start.setEnabled(True)

    def finished(self, report):
        self.export_report = report
        if report["status"] in {"complete", "partial"}:
            self.studio.active().setdefault("exports", []).append({
                "directory": report["directory"], "status": report["status"], "items": report["items"]})
            self.studio.mark_dirty()
        title = {"complete": "Готово", "partial": "Экспорт выполнен не полностью",
                 "failed": "Экспорт не выполнен"}[report["status"]]
        self.report.setPlainText(title + "\n" + report["directory"] + "\n" + "\n".join(
            f"{item['target']} / {item['format'].upper()} — {item.get('file', item.get('error'))}"
            for item in report["items"]))
        self.start.setEnabled(True)


class Studio(W.QMainWindow):
    def __init__(self, launched=None):
        super().__init__()
        self.launched = launched
        self.setWindowTitle("UPSIDE Plan Studio")
        self.resize(1400, 840)
        self.setStyleSheet(STYLE)
        self.worker = Worker(self)
        self.worker.problem.connect(self.problem)
        self.source = None
        self.project = None
        self.project_path = None
        self.doc = None
        self.selected = None
        self.variant = 0
        self.geometry = {}
        self.generation = 0
        self.dirty = False
        self.edit_revision = 0
        self.recovery_id = uuid4().hex[:12]
        self.current_lot = None
        self.edit_lot = None
        self.measure_mode = "scale"
        self.place_block = None
        self.furniture_move = None
        self.mark_symbol = None
        self.candidates = []
        self.candidate_marks = None
        self.undo = G.QUndoStack(self)
        self.undo.setUndoLimit(80)
        self.undo.indexChanged.connect(lambda _: self.refresh_library() if hasattr(self, "library") else None)
        self.autosave_timer = C.QTimer(self, interval=2200, singleShot=True)
        self.autosave_timer.timeout.connect(self.autosave)
        self.base_item = None
        self.detail_item = None
        self.pending_visibility = None
        self.open_started = None
        self.hit_stack = []
        self.hit_cursor = -1
        self.preview_timer = C.QTimer(self, interval=180, singleShot=True)
        self.preview_timer.timeout.connect(self.request_preview)
        self.view_timer = C.QTimer(self, interval=190, singleShot=True)
        self.view_timer.timeout.connect(self.request_detail)
        self.toolbar()
        self.workspace()
        self.statusBar().showMessage("Откройте PDF или сохранённый проект")

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.launched is not None:
            record("ui.first_paint", (time.perf_counter() - self.launched) * 1000)
            launcher = os.environ.pop("PLANSTUDIO_LAUNCH_UNIX_MS", None)
            if launcher:
                record("launcher.to_first_paint", time.time_ns() / 1_000_000 - int(launcher))
            self.launched = None

    def toolbar(self):
        bar = self.addToolBar("Инструменты")
        bar.setMovable(False)
        brand = W.QLabel("Plan Studio")
        brand.setObjectName("brand")
        bar.addWidget(brand)
        entries = (
            ("PDF", self.ask_pdf, "Ctrl+O"),
            ("Проект", self.ask_project, "Ctrl+Shift+O"),
            ("Сохранить", self.ask_save, "Ctrl+S"),
            ("Восстановить", self.ask_recovery, ""),
            ("Вписать", self.fit, "0"),
            ("Очистка", self.clean_dialog, ""),
            ("Контуры", self.lot_menu, "L"),
            ("Готов контур", self.finish_lot, "Return"),
            ("Дизайн-код", self.design_menu, ""),
            ("Экспорт", self.export_dialog, "Ctrl+E"),
        )
        for label, callback, shortcut in entries:
            action = bar.addAction(label, callback)
            if shortcut:
                action.setShortcut(G.QKeySequence(shortcut))
        bar.addSeparator()
        undo = self.undo.createUndoAction(self, "Отмена")
        undo.triggered.connect(self.properties)
        undo.setIcon(self.style().standardIcon(W.QStyle.StandardPixmap.SP_ArrowBack))
        undo.setShortcut(G.QKeySequence.StandardKey.Undo)
        redo = self.undo.createRedoAction(self, "Повтор")
        redo.triggered.connect(self.properties)
        redo.setIcon(self.style().standardIcon(W.QStyle.StandardPixmap.SP_ArrowForward))
        redo.setShortcut(G.QKeySequence.StandardKey.Redo)
        bar.addActions([undo, redo])
        for action in (undo, redo):
            button = bar.widgetForAction(action)
            button.setToolButtonStyle(C.Qt.ToolButtonStyle.ToolButtonIconOnly)

    def panel(self, name, title):
        frame = W.QFrame()
        frame.setObjectName(name)
        layout = W.QVBoxLayout(frame)
        layout.setContentsMargins(14, 14, 14, 12)
        label = W.QLabel(title)
        label.setObjectName("heading")
        layout.addWidget(label)
        return frame, layout

    def workspace(self):
        center = W.QWidget()
        central_layout = W.QVBoxLayout(center)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(3)
        self.setCentralWidget(center)
        left, projects = self.panel("sidebar", "Проект")
        self.tree = W.QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.itemClicked.connect(self.tree_clicked)
        self.tree.itemChanged.connect(self.layer_changed)
        projects.addWidget(self.tree)
        self.scale = W.QDoubleSpinBox()
        self.scale.setRange(0, 10_000_000)
        self.scale.setDecimals(4)
        self.scale.setSpecialValueText("Масштаб не задан")
        self.scale.setSuffix(" мм/пт")
        self.scale.editingFinished.connect(self.save_scale)
        projects.addWidget(W.QLabel("Подтверждённый масштаб"))
        projects.addWidget(self.scale)
        calibrate = W.QPushButton("Калибровать по двум точкам")
        calibrate.clicked.connect(self.start_calibration)
        projects.addWidget(calibrate)
        self.wall_rule = W.QComboBox()
        for title, rule in (("По внутренней грани", "inner"), ("По оси стены", "axis"), ("По внешней грани", "outer")):
            self.wall_rule.addItem(title, rule)
        self.wall_rule.setCurrentIndex(1)
        projects.addWidget(W.QLabel("Правило границы лота"))
        projects.addWidget(self.wall_rule)
        self.snap_lot = W.QCheckBox("Привязывать вершины к чертежу")
        projects.addWidget(self.snap_lot)
        self.lot_area = W.QLabel("")
        self.lot_area.setWordWrap(True)
        projects.addWidget(self.lot_area)
        self.variants = W.QComboBox()
        self.variants.currentIndexChanged.connect(self.change_variant)
        self.add_panel("Проект", left, C.Qt.DockWidgetArea.LeftDockWidgetArea, 235)
        self.canvas = Canvas()
        self.canvas.select_at.connect(self.pick)
        self.canvas.view_changed.connect(self.schedule_detail)
        self.canvas.polygon_done.connect(self.add_lot)
        self.canvas.measured.connect(self.calibrated)
        self.canvas.area_selected.connect(self.hide_area)
        self.canvas.furniture_dropped.connect(self.drop_furniture)
        self.workflow = W.QLabel("Откройте чертёж")
        central_layout.addWidget(self.workflow)
        central_layout.addWidget(self.canvas, 1)
        bottom = W.QHBoxLayout()
        bottom.setContentsMargins(10, 4, 10, 4)
        bottom.addWidget(W.QLabel("Вариант планировки"))
        bottom.addWidget(self.variants, 1)
        add = W.QPushButton("Новый вариант")
        add.clicked.connect(self.new_variant)
        bottom.addWidget(add)
        layout_tools = W.QPushButton("Размеры и мебель")
        layout_tools.clicked.connect(self.variant_menu)
        bottom.addWidget(layout_tools)
        central_layout.addLayout(bottom)
        right, properties = self.panel("inspector", "Свойства")
        self.selection = W.QLabel("Выберите графический объект на плане")
        self.selection.setWordWrap(True)
        properties.addWidget(self.selection)
        self.edited = W.QComboBox()
        self.edited.activated.connect(self.select_edited)
        properties.addWidget(W.QLabel("Изменённые объекты"))
        properties.addWidget(self.edited)
        self.category = W.QComboBox()
        self.category.setEditable(True)
        self.category.lineEdit().editingFinished.connect(self.assign_category)
        self.category.activated.connect(lambda _: self.assign_category())
        form = W.QFormLayout()
        form.addRow("Категория", self.category)
        self.controls = {}
        for rule, label in (("stroke", "Цвет линии"), ("fill", "Заливка")):
            row = W.QHBoxLayout()
            field = W.QLineEdit()
            field.setPlaceholderText("#17646f или none")
            field.textEdited.connect(lambda value, name=rule: self.set_style(name, value))
            palette = W.QPushButton("Цвет")
            palette.clicked.connect(lambda _, name=rule: self.choose_color(name))
            row.addWidget(field)
            row.addWidget(palette)
            form.addRow(label, row)
            self.controls[rule] = field
        for key, label, lo, hi in (("width", "Толщина, пт", 0, 100),
                                   ("opacity", "Непрозрачность", 0, 1),
                                   ("order", "Порядок", -1000, 1000)):
            field = W.QSpinBox() if key == "order" else W.QDoubleSpinBox()
            field.setRange(lo, hi)
            field.valueChanged.connect(lambda value, name=key: self.set_style(name, value))
            form.addRow(label, field)
            self.controls[key] = field
        visible = W.QCheckBox("Виден на плане")
        visible.toggled.connect(lambda value: self.set_style("visible", value))
        self.controls["visible"] = visible
        form.addRow("", visible)
        self.category_scope = W.QCheckBox("Применять ко всей категории")
        self.category_scope.toggled.connect(lambda _: self.properties())
        form.addRow("", self.category_scope)
        properties.addLayout(form)
        reset = W.QPushButton("Сбросить параметры")
        reset.clicked.connect(self.reset_style)
        properties.addWidget(reset)
        similar = W.QPushButton("Назначить категорию похожим")
        similar.clicked.connect(self.assign_similar)
        properties.addWidget(similar)
        area = W.QPushButton("Скрыть объекты в рамке")
        area.clicked.connect(self.begin_hide_area)
        properties.addWidget(area)
        properties.addWidget(W.QLabel("Библиотека мебели"))
        self.library = LibraryList()
        self.library.setDragEnabled(True)
        self.library.setMaximumHeight(110)
        self.library.itemDoubleClicked.connect(self.choose_furniture)
        properties.addWidget(self.library)
        properties.addStretch(1)
        self.add_panel("Свойства", right, C.Qt.DockWidgetArea.RightDockWidgetArea, 290)

    def add_panel(self, name, body, area, width):
        dock = W.QDockWidget(name, self)
        dock.setObjectName(name)
        dock.setFeatures(W.QDockWidget.DockWidgetFeature.DockWidgetMovable)
        body.setMinimumWidth(width)
        dock.setWidget(body)
        self.addDockWidget(area, dock)

    def problem(self, message):
        self.statusBar().showMessage(message)
        W.QMessageBox.warning(self, "Plan Studio", message)

    def confirm_discard(self):
        return not self.dirty or W.QMessageBox.question(self, "Несохранённые изменения",
            "Продолжить без сохранения изменений проекта?") == W.QMessageBox.StandardButton.Yes

    def ask_pdf(self):
        if self.confirm_discard():
            path, _ = W.QFileDialog.getOpenFileName(self, "Открыть чертёж", filter="PDF (*.pdf)")
            if path:
                self.open_pdf(path)

    def open_pdf(self, path):
        self.autosave_timer.stop()
        self.undo.clear()
        self.recovery_id = uuid4().hex[:12]
        self.source, self.project, self.project_path = path, None, None
        self.doc, self.geometry, self.dirty = None, {}, False
        self.clear_candidates()
        self.canvas.scene_ref.clear()
        self.canvas.mark = self.base_item = self.detail_item = None
        self.open_page(1)

    def open_page(self, number, visibility=None):
        self.generation += 1
        current = self.generation
        self.open_started = time.perf_counter()
        self.preview_timer.stop()
        self.view_timer.stop()
        for lane in ("preview", "detail", "index", "pick"):
            self.worker.cancel(lane)
        self.pending_visibility = visibility
        self.clear_candidates()
        hidden = visibility if visibility is not None else floor(self.project, number)["hidden"] if self.project else []
        self.statusBar().showMessage(f"Чтение листа {number}…")
        self.worker.submit("open", {"path": self.source, "page": number, "hidden": hidden},
            lambda result: self.document_ready(result, visibility) if current == self.generation else None,
            self.open_failed, lane="open")

    def open_failed(self, error):
        self.pending_visibility = None
        if self.doc:
            self.refresh_tree()
        self.problem(error)

    def document_ready(self, result, visibility=None):
        self.doc = result
        self.current_lot = self.edit_lot = None
        self.place_block = self.furniture_move = self.mark_symbol = None
        self.lot_area.clear()
        self.pending_visibility = None
        self.selected, self.variant = None, 0
        self.hit_stack, self.hit_cursor = [], -1
        if self.project is None:
            self.project = new_project(Path(self.source).name, result["sha256"])
        self.source = result["source_copy"]
        self.project["active_page"] = result["page"]
        self.variant = min(self.active().get("active_variant", 0), len(self.active()["variants"]) - 1)
        if visibility is not None:
            self.active()["hidden"] = visibility
            self.mark_dirty()
        self.geometry[result["key"]] = result["base"]
        self.refresh_tree()
        self.properties()
        self.refresh_library()
        self.update_workflow()
        self.request_preview(fit=True)

    def active(self):
        return floor(self.project, self.doc["page"])

    def variants_for(self, lot):
        if lot is None:
            return self.active()["variants"]
        if not lot.get("variants"):
            lot["variants"] = make_variants()
        return lot["variants"]

    def current_variants(self):
        return self.variants_for(self.selected_lot())

    def refresh_tree(self):
        self.tree.blockSignals(True)
        self.tree.clear()
        self.scale.blockSignals(True)
        self.variants.blockSignals(True)
        top = W.QTreeWidgetItem(self.tree, [self.project["source"]["name"]])
        building = W.QTreeWidgetItem(top, [self.project["building"]["name"] or "Здание"])
        building.setExpanded(True)
        for number in range(1, self.doc["pages"] + 1):
            name = self.project["building"]["floors"].get(str(number), {}).get("name", f"Лист {number}")
            item = W.QTreeWidgetItem(building, [name])
            item.setData(0, C.Qt.ItemDataRole.UserRole, ("page", number))
            if number == self.doc["page"]:
                layers = W.QTreeWidgetItem(item, ["Слои"])
                groups = {}
                for layer in self.doc["layers"]:
                    groups.setdefault(layer["name"], []).append(layer)
                for name, entries in groups.items():
                    parent = layers
                    if len(entries) > 1:
                        parent = W.QTreeWidgetItem(layers, [f"{name} · {len(entries)}"])
                    for i, layer in enumerate(entries, 1):
                        node = W.QTreeWidgetItem(parent, [name if len(entries) == 1 else f"Экземпляр {i}"])
                        node.setData(0, C.Qt.ItemDataRole.UserRole, ("layer", layer["xref"]))
                        node.setCheckState(0, C.Qt.CheckState.Checked if layer["default_on"] else C.Qt.CheckState.Unchecked)
                lots = W.QTreeWidgetItem(item, ["Лоты"])
                for lot in self.active()["lots"]:
                    node = W.QTreeWidgetItem(lots, [lot["name"]])
                    node.setData(0, C.Qt.ItemDataRole.UserRole, ("lot", lot["id"]))
                item.setExpanded(True)
                layers.setExpanded(True)
                lots.setExpanded(True)
        top.setExpanded(True)
        self.scale.setValue(self.active()["scale_mm_per_pt"] or 0)
        self.variants.clear()
        self.variants.addItems([value["name"] for value in self.current_variants()])
        self.variants.setCurrentIndex(self.variant)
        self.variants.blockSignals(False)
        self.scale.blockSignals(False)
        self.tree.blockSignals(False)

    def tree_clicked(self, item, _column):
        data = item.data(0, C.Qt.ItemDataRole.UserRole)
        if data and data[0] == "page" and data[1] != self.doc["page"]:
            self.open_page(data[1])
        elif data and data[0] == "page":
            if self.current_lot is not None:
                self.current_lot = None
                self.variant = self.active().get("active_variant", 0)
                self.refresh_tree()
                self.request_preview()
        elif data and data[0] == "lot":
            self.current_lot = data[1]
            lot = self.selected_lot()
            if lot:
                self.canvas.mark_polygon(lot["vertices"])
                self.wall_rule.setCurrentIndex(max(0, self.wall_rule.findData(lot.get("wall", "axis"))))
                self.variant = lot.get("active_variant", 0)
                self.refresh_tree()
                self.update_lot_area()
                self.request_preview()

    def layer_changed(self, item, _column):
        data = item.data(0, C.Qt.ItemDataRole.UserRole)
        if not data or data[0] != "layer":
            return
        hidden = set(self.pending_visibility if self.pending_visibility is not None else self.active()["hidden"])
        xref = data[1]
        if item.checkState(0) == C.Qt.CheckState.Checked:
            hidden.discard(xref)
        else:
            hidden.add(xref)
        self.open_page(self.doc["page"], sorted(hidden))

    def render_args(self):
        active = self.active()
        lot = self.selected_lot()
        layout = self.current_variants()[self.variant]
        return {**self.doc, "design": self.project["design_code"], "assignments": active["assignments"],
                "overrides": active["overrides"], "variant": layout["overrides"],
                "layout_variant": layout if lot else None, "layout_lot": lot,
                "scale": active["scale_mm_per_pt"], "library": self.project.get("library", {})}

    def request_preview(self, fit=False):
        if not self.doc:
            return
        current = self.generation
        self.worker.cancel("detail")
        self.worker.submit("preview", self.render_args(),
            lambda result: self.show_preview(result, fit) if current == self.generation else None,
            lane="preview")

    def add_pixmap(self, result, z):
        pixmap = G.QPixmap(result["png"])
        if pixmap.isNull():
            return None
        item = self.canvas.scene_ref.addPixmap(pixmap)
        x0, y0, x1, y1 = result["rect"]
        item.setPos(x0, y0)
        item.setTransformationMode(C.Qt.TransformationMode.SmoothTransformation)
        item.setTransform(G.QTransform.fromScale((x1-x0)/pixmap.width(), (y1-y0)/pixmap.height()))
        item.setZValue(z)
        return item

    def show_preview(self, result, fit):
        with measure("ui.present_preview"):
            self.clear_detail()
            if self.base_item is not None:
                self.canvas.scene_ref.removeItem(self.base_item)
            self.base_item = self.add_pixmap(result, -2)
            x0, y0, x1, y1 = self.doc["rect"]
            self.canvas.setSceneRect(C.QRectF(x0, y0, x1-x0, y1-y0))
            if fit:
                self.fit()
            collisions = result.get("variant_review", {}).get("furniture", {}).get("collisions", [])
            warning = f" · пересечения мебели: {len(collisions)}" if collisions else ""
            self.statusBar().showMessage(f"Лист {self.doc['page']} · {len(self.doc['objects'])} векторных объектов{warning}")
            if self.open_started is not None:
                record("ui.open_to_first_preview", (time.perf_counter() - self.open_started) * 1000)
                self.open_started = None
        if fit:
            self.worker.submit("index", self.doc, lambda _: None, lane="index")
        self.schedule_detail()

    def clear_detail(self):
        if self.detail_item is not None:
            self.canvas.scene_ref.removeItem(self.detail_item)
            self.detail_item = None

    def schedule_detail(self):
        if self.doc and self.base_item is not None:
            self.worker.cancel("detail")
            self.view_timer.start()

    def request_detail(self):
        if not self.doc or self.preview_timer.isActive() or self.open_started is not None:
            return
        scale = self.canvas.transform().m11() * self.canvas.devicePixelRatioF()
        if scale <= 1.4:
            self.clear_detail()
            return
        # Round into reusable viewport cells and select a discrete resolution.
        view = self.canvas.mapToScene(self.canvas.viewport().rect()).boundingRect()
        x0, y0, x1, y1 = self.doc["rect"]
        cell = 64
        bounds = [max(x0, math.floor(view.left()/cell)*cell),
                  max(y0, math.floor(view.top()/cell)*cell),
                  min(x1, math.ceil(view.right()/cell)*cell),
                  min(y1, math.ceil(view.bottom()/cell)*cell)]
        width, height = bounds[2]-bounds[0], bounds[3]-bounds[1]
        if width <= 0 or height <= 0:
            return
        dpi = min(576, 72 * 2 ** math.ceil(math.log2(scale)), 72 * math.sqrt(5_000_000/(width*height)))
        current = self.generation

        def show(result):
            if current == self.generation:
                self.clear_detail()
                self.detail_item = self.add_pixmap(result, -1)

        self.worker.submit("preview", {**self.render_args(), "viewport": bounds, "dpi": dpi},
                           show, lane="detail")

    def fit(self):
        if self.doc:
            self.canvas.fitInView(self.canvas.sceneRect(), C.Qt.AspectRatioMode.KeepAspectRatio)

    def pick(self, at):
        if not self.doc:
            return
        if self.furniture_move:
            variant, identifier = self.furniture_move
            self.furniture_move = None
            self.move_furniture(variant, identifier, [at.x(), at.y()])
            return
        if self.place_block:
            block, self.place_block = self.place_block, None
            self.drop_furniture(block, [at.x(), at.y()])
            return
        if self.mark_symbol:
            kind, self.mark_symbol = self.mark_symbol, None
            self.edit_annotation("symbols", {"kind": kind, "at": [at.x(), at.y()], "confirmed": True})
            return
        if self.candidates:
            hits = [item for item in self.candidates if G.QPolygonF([
                C.QPointF(*p) for p in item["vertices"]]).containsPoint(at, C.Qt.FillRule.OddEvenFill)]
            if hits:
                candidate = min(hits, key=lambda item: item["area_pt2"])
                self.review_candidate(candidate)
            return
        current = self.generation
        self.worker.submit("pick", {**self.doc, "at": [at.x(), at.y()]},
            lambda matches: self.show_picks(matches) if current == self.generation else None,
            lane="pick")

    def show_picks(self, matches):
        if matches:
            stack = [item[0] for item in matches]
            self.hit_cursor = (self.hit_cursor + 1) % len(stack) if stack == self.hit_stack else 0
            self.hit_stack = stack
            self.selected, left, top, right, bottom = matches[self.hit_cursor]
            self.canvas.mark_polygon([(left, top), (right, top), (right, bottom), (left, bottom)])
        else:
            self.selected = None
            self.hit_stack, self.hit_cursor = [], -1
        self.properties()

    def properties(self):
        categories = self.project["design_code"]["categories"] if self.project else {}
        self.edited.blockSignals(True)
        self.edited.clear()
        self.edited.addItem("Выбрать из списка", None)
        if self.doc:
            active = self.active()
            keys = set(active["assignments"]) | set(active["overrides"]) | set(self.current_variants()[self.variant]["overrides"])
            for key in sorted(keys):
                self.edited.addItem(key.removeprefix("psobj-")[:12], key)
        self.edited.blockSignals(False)
        name = self.active()["assignments"].get(self.selected, "") if self.selected else ""
        self.selection.setText(f"Объект {self.selected.removeprefix('psobj-')}" if self.selected else
                               "Выберите графический объект на плане")
        self.category.blockSignals(True)
        self.category.clear()
        self.category.addItems(["", *categories])
        self.category.setCurrentText(name)
        self.category.blockSignals(False)
        style = dict(categories.get(name, {}))
        if self.selected and not self.category_scope.isChecked():
            style.update(self.active()["overrides"].get(self.selected, {}))
            style.update(self.current_variants()[self.variant]["overrides"].get(self.selected, {}))
        for key, widget in self.controls.items():
            widget.blockSignals(True)
            if key in {"stroke", "fill"}:
                widget.setText(style.get(key, ""))
            elif key == "visible":
                widget.setChecked(style.get(key, True))
            else:
                widget.setValue(style.get(key, {"order": 0, "opacity": 1, "width": 1}[key]))
            widget.blockSignals(False)
            widget.setEnabled(bool(self.selected))

    def select_edited(self, index):
        self.selected = self.edited.itemData(index)
        self.properties()

    def record_edit(self, mapping, key, value, title):
        if mapping.get(key, MISSING) != value:
            self.undo.push(MappingEdit(mapping, key, value, title, self.changed))

    def assign_category(self):
        if not self.selected:
            return
        name = self.category.currentText().strip()
        categories = self.project["design_code"]["categories"]
        if name and name not in categories:
            self.undo.beginMacro("Создать и назначить категорию")
            try:
                self.record_edit(categories, name, {}, "Создать категорию")
                self.record_edit(self.active()["assignments"], self.selected, name, "Назначить категорию")
            finally:
                self.undo.endMacro()
        else:
            self.record_edit(self.active()["assignments"], self.selected, name or MISSING, "Назначить категорию")
        self.properties()

    def assign_similar(self):
        if not self.selected:
            return
        category = self.active()["assignments"].get(self.selected)
        if not category:
            self.statusBar().showMessage("Сначала назначьте категорию выбранному объекту.")
            return
        generation = self.generation

        def proposed(keys):
            if generation != self.generation:
                return
            question = (f"Назначить «{category}» {len(keys)} объектам с похожим стилем? "
                        "Проверьте результат на плане. Действие можно отменить.")
            if W.QMessageBox.question(self, "Классификация", question) != W.QMessageBox.StandardButton.Yes:
                return
            assignments = self.active()["assignments"]
            updated = {**assignments, **{key: category for key in keys}}
            self.record_edit(self.active(), "assignments", updated, "Назначить категорию похожим")
            self.properties()

        self.worker.submit("similar", {**self.doc, "object": self.selected}, proposed, lane="similar")

    def style_target(self):
        if self.category_scope.isChecked():
            key = self.active()["assignments"].get(self.selected)
            categories = self.project["design_code"]["categories"]
            return (categories, key) if key in categories else (None, None)
        overrides = self.current_variants()[self.variant]["overrides"] if self.variant else self.active()["overrides"]
        return overrides, self.selected

    def set_style(self, key, value):
        if not self.selected:
            return
        mapping, selected = self.style_target()
        if mapping is None:
            return
        changed = dict(mapping.get(selected, {}))
        if key in {"stroke", "fill"} and not value.strip():
            changed.pop(key, None)
        else:
            try:
                check_style({key: value})
            except ValueError:
                return
            changed[key] = value
        self.record_edit(mapping, selected, changed, "Изменить стиль")

    def choose_color(self, key):
        selected = W.QColorDialog.getColor(parent=self)
        if selected.isValid():
            self.controls[key].setText(selected.name())
            self.set_style(key, selected.name())

    def reset_style(self):
        if self.selected:
            mapping, selected = self.style_target()
            if mapping is not None:
                self.record_edit(mapping, selected, {}, "Сбросить стиль")
                self.properties()

    def mark_dirty(self):
        self.dirty = True
        self.update_workflow()
        self.edit_revision += 1
        self.autosave_timer.start()

    def changed(self):
        self.mark_dirty()
        self.worker.cancel("preview")
        self.worker.cancel("detail")
        self.clear_detail()
        self.preview_timer.start(100)

    def update_workflow(self):
        if not self.doc:
            self.workflow.setText("Откройте чертёж")
            return
        data = self.active()
        stages = (("Импорт", True), ("Очистка", data.get("cleanup_reviewed") or bool(data["hidden"])),
                  ("Оформление", bool(data["assignments"])), ("Лоты", bool(data["lots"])),
                  ("Варианты", len(data["variants"]) > 1 or any(
                      variant.get("annotations") or variant.get("placements") for lot in data["lots"]
                      for variant in lot.get("variants", []))), ("Экспорт", bool(data.get("exports"))))
        self.workflow.setText("   →   ".join(f"{title} {'✓' if done else '○'}" for title, done in stages))

    def begin_hide_area(self):
        if self.doc:
            self.clear_candidates()
            self.canvas.start_area()
            self.statusBar().showMessage("Протяните рамку вокруг деталей, которые нужно скрыть.")

    def hide_area(self, bounds):
        generation = self.generation

        def found(keys):
            if generation != self.generation or not keys:
                return
            confirm = W.QMessageBox.question(self, "Очистка по рамке",
                f"Скрыть {len(keys)} объектов целиком внутри рамки? Исходный PDF сохранится.")
            if confirm != W.QMessageBox.StandardButton.Yes:
                return
            data = self.active()
            overrides = {**data["overrides"], **{key: {**data["overrides"].get(key, {}), "visible": False}
                                                 for key in keys}}
            data["cleanup_reviewed"] = True
            self.record_edit(data, "overrides", overrides, "Очистить выделенную область")

        self.worker.submit("pick_area", {**self.doc, "selection": bounds}, found, lane="pick")

    def clean_dialog(self):
        if not self.doc:
            return
        self.worker.submit("cleanup", self.doc, self.show_cleanup)

    def show_cleanup(self, report):
        dialog = W.QDialog(self)
        dialog.setWindowTitle("Очистка листа · DEMO")
        layout = W.QVBoxLayout(dialog)
        note = W.QLabel("Проверьте флажки предлагаемых технических слоёв. Неизвестные слои сохранены.")
        note.setWordWrap(True)
        layout.addWidget(note)
        layers = W.QListWidget()
        layout.addWidget(layers)
        selected = set(self.active()["hidden"])
        for layer in report["layers"]:
            label = layer["name"].strip() + (" · предложено скрыть" if layer["visibility"] == "hide" else "")
            item = W.QListWidgetItem(label, layers)
            item.setData(C.Qt.ItemDataRole.UserRole, layer["xref"])
            item.setCheckState(C.Qt.CheckState.Checked if layer["visibility"] == "hide" or layer["xref"] in selected
                               else C.Qt.CheckState.Unchecked)
            if layer["name"].strip() == "0":
                item.setFlags(item.flags() & ~C.Qt.ItemFlag.ItemIsEnabled)
        buttons = W.QDialogButtonBox(W.QDialogButtonBox.StandardButton.Ok | W.QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() == W.QDialog.DialogCode.Accepted:
            proposed = sorted(layers.item(i).data(C.Qt.ItemDataRole.UserRole) for i in range(layers.count())
                              if layers.item(i).checkState() == C.Qt.CheckState.Checked)
            self.active()["cleanup_reviewed"] = True
            self.mark_dirty()
            if proposed != self.active()["hidden"]:
                self.open_page(self.doc["page"], proposed)

    def lot_menu(self):
        if not self.doc:
            return
        menu = W.QMenu(self)
        menu.addAction("Нарисовать контур", self.begin_lot)
        menu.addAction("Предложить контуры", self.suggest_lots)
        edit = menu.addAction("Изменить выбранный контур", self.edit_selected_lot)
        edit.setEnabled(self.selected_lot() is not None)
        link = menu.addAction("Связать выбранный лот с CRM", self.link_crm_dialog)
        link.setEnabled(self.selected_lot() is not None)
        menu.addAction("Убрать подсказки контуров", self.clear_candidates)
        menu.exec(G.QCursor.pos())

    def clear_candidates(self):
        self.candidates = []
        if self.candidate_marks is not None:
            self.canvas.scene_ref.removeItem(self.candidate_marks)
            self.candidate_marks = None

    def suggest_lots(self):
        if self.doc:
            self.statusBar().showMessage("Поиск замкнутых контуров…")
            current = self.generation
            self.worker.submit("suggest", {**self.doc, "minimum_area": 750},
                lambda result: self.show_candidates(result) if current == self.generation else None, lane="suggest")

    def show_candidates(self, report):
        self.clear_candidates()
        self.candidates = report["candidates"][:40]
        combined = G.QPainterPath()
        for item in self.candidates:
            combined.addPolygon(G.QPolygonF([C.QPointF(*p) for p in item["vertices"]]))
            combined.closeSubpath()
        self.candidate_marks = self.canvas.scene_ref.addPath(combined, G.QPen(G.QColor("#378ee0"), 1.4))
        count = len(self.candidates)
        self.statusBar().showMessage(f"Показано контуров: {count}. Щёлкните по кандидату для проверки."
                                     if count else "Подходящих замкнутых контуров не найдено. Нарисуйте контур вручную.")

    def review_candidate(self, candidate):
        self.clear_candidates()
        self.edit_lot = None
        self.canvas.begin_polygon(candidate["vertices"])
        self.statusBar().showMessage("Проверьте найденную границу. Можно передвинуть вершины и завершить контур.")

    def selected_lot(self):
        if self.doc:
            return next((lot for lot in self.active()["lots"] if lot["id"] == self.current_lot), None)
        return None

    def edit_selected_lot(self):
        lot = self.selected_lot()
        if lot:
            self.clear_candidates()
            self.edit_lot = lot["id"]
            self.canvas.begin_polygon(lot["vertices"])
            self.statusBar().showMessage("Щёлкните по вершине, затем по её новому месту.")

    def begin_lot(self):
        if self.doc:
            self.clear_candidates()
            self.edit_lot = None
            self.canvas.begin_polygon()
            self.statusBar().showMessage("Поставьте вершины контура. Правая кнопка завершает контур.")

    def finish_lot(self):
        self.canvas.finish_polygon()

    def add_lot(self, vertices):
        lot = next((item for item in self.active()["lots"] if item["id"] == self.edit_lot), None)
        name, ok = W.QInputDialog.getText(self, "Подтвердить границу лота", "Имя лота",
                                         text=lot["name"] if lot else "")
        if ok and name.strip():
            generation = self.generation
            wall = self.wall_rule.currentData()

            def confirmed(result):
                if generation != self.generation:
                    return
                if lot:
                    lot.update(name=name.strip(), wall=wall, **result)
                    # A changed boundary requires fresh review of its CRM binding.
                    lot["crm"] = None
                else:
                    created = make_lot(uuid4().hex[:12], name.strip(), result["vertices"],
                                       wall=wall, area_pt2=result["area_pt2"])
                    self.active()["lots"].append(created)
                    self.current_lot = created["id"]
                    self.variant = 0
                self.edit_lot = None
                self.canvas.mark_polygon(result["vertices"])
                self.mark_dirty()
                self.refresh_tree()
                self.update_lot_area()

            self.worker.submit("validate_lot", {**self.doc, "vertices": vertices, "wall": wall,
                                               "snap": self.snap_lot.isChecked()}, confirmed)

    def link_crm_dialog(self):
        lot = self.selected_lot()
        if not lot:
            return
        path, _ = W.QFileDialog.getOpenFileName(self, "Выберите CRM", filter="Excel (*.xlsx)")
        if not path:
            return
        header, accepted = W.QInputDialog.getInt(self, "Строка заголовков", "Строка заголовков Excel", 1, 1)
        if accepted:
            self.worker.submit("crm_inspect", {"path": path, "header_row": header},
                               lambda report: self.crm_values(path, header, report, lot))

    def crm_values(self, path, header, report, lot):
        dialog = W.QDialog(self)
        dialog.setWindowTitle("Подтвердить сопоставление CRM")
        form = W.QFormLayout(dialog)
        sheet = W.QComboBox()
        sheet.addItems([value["name"] for value in report["sheets"]])
        form.addRow("Лист Excel", sheet)
        key = W.QComboBox()
        second = W.QComboBox()
        value, second_value = W.QLineEdit(), W.QLineEdit()
        value.setText(lot["name"])
        fields = W.QListWidget()

        def fill_columns(index):
            key.clear()
            second.clear()
            fields.clear()
            columns = list(dict.fromkeys(report["sheets"][index]["headers"]))
            key.addItems(columns)
            second.addItems(["", *columns])
            for name in columns:
                item = W.QListWidgetItem(name, fields)
                item.setCheckState(C.Qt.CheckState.Unchecked)

        sheet.currentIndexChanged.connect(fill_columns)
        fill_columns(0)
        form.addRow("Ключ CRM", key)
        form.addRow("Значение", value)
        form.addRow("Второй ключ (если нужен)", second)
        form.addRow("Второе значение", second_value)
        form.addRow("Поля для проекта", fields)
        buttons = W.QDialogButtonBox(W.QDialogButtonBox.StandardButton.Ok | W.QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != W.QDialog.DialogCode.Accepted:
            return
        columns, values = [key.currentText()], [value.text()]
        if second.currentText():
            columns.append(second.currentText())
            values.append(second_value.text())
        requested = [fields.item(i).text() for i in range(fields.count())
                     if fields.item(i).checkState() == C.Qt.CheckState.Checked]
        generation = self.generation

        def saved(link):
            if generation == self.generation:
                self.record_edit(lot, "crm", link, "Подтвердить связь с CRM")
                self.update_lot_area()

        self.worker.submit("crm_link", {**self.doc, "path": path, "sheet": sheet.currentText(),
                                       "header_row": header, "lot": lot, "key_columns": columns,
                                       "key_values": values, "fields": requested}, saved)

    def start_calibration(self):
        if self.doc:
            self.measure_mode = "scale"
            self.clear_candidates()
            self.canvas.start_measurement()
            self.statusBar().showMessage("Укажите две точки с известным расстоянием.")

    def calibrated(self, positions):
        if self.measure_mode == "dimension":
            self.measure_mode = "scale"
            self.edit_annotation("dimensions", {"points": positions, "confirmed": True})
            return
        length = math.dist(*positions)
        if length <= 0.0001:
            self.problem("Выберите две разные точки.")
            return
        mm, ok = W.QInputDialog.getDouble(self, "Калибровка", "Расстояние между точками, мм",
                                         1000, 0.01, 10000000, 2)
        if ok:
            self.scale.setValue(mm / length)
            self.save_scale()

    def update_lot_area(self):
        lot = self.selected_lot()
        if lot is None:
            self.lot_area.clear()
            return
        scale, area = self.active()["scale_mm_per_pt"], lot.get("area_pt2")
        if scale and area is not None:
            message = f"Геометрическая площадь: {area * scale**2 / 1e6:.2f} м²"
        else:
            message = "Геометрическая площадь ожидает подтверждённого масштаба."
        if lot.get("crm"):
            message += "\nCRM: строка " + str(lot["crm"]["crm"]["row"])
        self.lot_area.setText(message)

    def save_scale(self):
        if self.doc:
            scale = self.scale.value() or None
            if scale != self.active()["scale_mm_per_pt"]:
                self.active()["scale_mm_per_pt"] = scale
                self.mark_dirty()
            self.update_lot_area()

    def change_variant(self, index):
        if self.doc and index >= 0:
            self.variant = index
            (self.selected_lot() or self.active())["active_variant"] = index
            self.mark_dirty()
            self.properties()
            self.request_preview()

    def new_variant(self):
        if not self.doc:
            return
        name, ok = W.QInputDialog.getText(self, "Вариант", "Имя варианта")
        if ok and name.strip():
            variants = self.current_variants()
            variants.append({"name": name.strip(), "id": str(len(variants)), "overrides": {}})
            self.variant = len(variants) - 1
            (self.selected_lot() or self.active())["active_variant"] = self.variant
            self.refresh_tree()
            self.changed()

    def variant_menu(self):
        if not self.doc:
            return
        menu = W.QMenu(self)
        menu.addAction("Импорт мебельного блока DXF", self.import_furniture)
        menu.addAction("Поставить выбранную мебель", lambda: self.choose_furniture(self.library.currentItem()))
        menu.addAction("Повернуть, копировать или выровнять мебель", self.edit_furniture)
        menu.addSeparator()
        menu.addAction("Размер по двум точкам", self.start_dimension)
        menu.addAction("Метровая сетка", lambda: self.edit_annotation("grid", True))
        menu.addAction("Масштабная линейка", lambda: self.edit_annotation("ruler", True))
        menu.addAction("Высота потолка из CRM", self.select_ceiling)
        menu.addAction("Инженерная отметка", self.choose_symbol)
        menu.exec(G.QCursor.pos())

    def layout_variant(self, kinds):
        lot = self.selected_lot()
        if not lot:
            self.statusBar().showMessage("Сначала выберите подтверждённый лот в дереве.")
            return None
        if not self.active()["scale_mm_per_pt"]:
            self.statusBar().showMessage("Сначала подтвердите масштаб по известному расстоянию.")
            return None
        variants = self.variants_for(lot)
        current = variants[self.variant]
        if current.get("kind") not in kinds:
            self.statusBar().showMessage("Выберите нужный вариант в нижней панели.")
            return None
        return current

    def start_dimension(self):
        if self.layout_variant({"B"}):
            self.measure_mode = "dimension"
            self.canvas.start_measurement()
            self.statusBar().showMessage("Укажите две точки для размера.")

    def edit_annotation(self, key, value):
        variant = self.layout_variant({"B"})
        if not variant:
            return
        settings = variant.get("annotations", {}).copy()
        if key in {"dimensions", "symbols"}:
            settings[key] = [*settings.get(key, []), value]
        elif key == "grid":
            settings[key] = {"origin": self.selected_lot()["vertices"][0]} if key not in settings else None
            if settings[key] is None:
                del settings[key]
        elif key == "ruler":
            settings[key] = not settings.get(key, False)
        else:
            settings[key] = value
        generation = self.generation

        def accepted(_):
            if generation == self.generation:
                self.record_edit(variant, "annotations", settings, "Обновить размерный вариант")

        self.worker.submit("validate_variant", {"lot": self.selected_lot(), "variant": {**variant, "annotations": settings},
                                               "scale": self.active()["scale_mm_per_pt"]}, accepted)

    def choose_symbol(self):
        if not self.layout_variant({"B"}):
            return
        symbols = {"Вода": "water", "Вентиляция": "ventilation", "Электрика": "power"}
        name, ok = W.QInputDialog.getItem(self, "Подтвердить обозначение", "Тип", list(symbols), editable=False)
        if ok:
            self.mark_symbol = symbols[name]
            self.statusBar().showMessage("Укажите подтверждённую точку размещения обозначения.")

    def select_ceiling(self):
        if not self.layout_variant({"B"}):
            return
        lot = self.selected_lot()
        fields = (lot.get("crm") or {}).get("crm", {}).get("fields", {})
        allowed = [key for key, value in fields.items() if type(value) in (int, float) and value > 0]
        if not allowed:
            self.statusBar().showMessage("Возьмите подтверждённое числовое поле из CRM.")
            return
        field, ok = W.QInputDialog.getItem(self, "Высота потолка", "Поле CRM", allowed, editable=False)
        if ok:
            unit, ok = W.QInputDialog.getItem(self, "Высота потолка", "Единицы поля", ["m", "mm"], editable=False)
            if ok:
                self.edit_annotation("ceiling", {"field": field, "unit": unit, "at": lot["vertices"][0]})

    def import_furniture(self):
        if not self.project:
            return
        path, _ = W.QFileDialog.getOpenFileName(self, "Выберите DXF с мебельными блоками", filter="DXF (*.dxf)")
        if path:
            self.worker.submit("furniture_inspect", {"path": path}, lambda entries: self.confirm_furniture(path, entries))

    def confirm_furniture(self, path, entries):
        if not entries:
            self.statusBar().showMessage("В DXF не найдены размерные мебельные блоки.")
            return
        rows = {}
        for entry in entries:
            x0, y0, x1, y1 = entry["bounds_mm"]
            rows[f"{entry['name']} · {x1-x0:g} × {y1-y0:g} мм"] = entry
        name, ok = W.QInputDialog.getItem(self, "Подтвердить габариты блока", "Блок DXF", list(rows), editable=False)
        if ok:
            self.worker.submit("furniture_import", {"path": path, "entry": rows[name]}, self.save_furniture)

    def save_furniture(self, blocks):
        library = self.project.setdefault("library", {})
        self.record_edit(self.project, "library", {**library, **blocks}, "Импортировать мебельный блок")
        self.refresh_library()

    def refresh_library(self):
        self.library.clear()
        for key, block in (self.project or {}).get("library", {}).items():
            item = W.QListWidgetItem(block["dxf_block"], self.library)
            item.setData(C.Qt.ItemDataRole.UserRole, key)

    def choose_furniture(self, item):
        if item and self.layout_variant({"V1", "V2"}):
            self.place_block = item.data(C.Qt.ItemDataRole.UserRole)
            self.statusBar().showMessage("Щёлкните на плане или перетащите блок из библиотеки.")

    def drop_furniture(self, block, at):
        variant = self.layout_variant({"V1", "V2"})
        if not variant or block not in self.project.get("library", {}):
            return
        placement = {"id": uuid4().hex[:8], "block": block, "at": at, "rotation_deg": 0}
        self.record_edit(variant, "placements", [*variant.get("placements", []), placement], "Поставить мебель")

    def edit_furniture(self):
        variant = self.layout_variant({"V1", "V2"})
        if not variant or not variant.get("placements"):
            return
        placements = [dict(item) for item in variant["placements"]]
        names = {f"{self.project['library'][item['block']]['dxf_block']} · {item['id']}": item
                 for item in placements}
        label, ok = W.QInputDialog.getItem(self, "Мебель в варианте", "Объект", list(names), editable=False)
        if not ok:
            return
        item = names[label]
        action, ok = W.QInputDialog.getItem(self, "Изменить мебель", "Действие",
                         ["Повернуть", "Копировать", "Переместить", "Выровнять по X первого блока",
                          "Сгруппировать с другим блоком", "Разгруппировать", "Удалить"], editable=False)
        if not ok:
            return
        if action == "Повернуть":
            angle, ok = W.QInputDialog.getDouble(self, "Поворот", "Градусы", item["rotation_deg"], -360, 360, 1)
            if not ok:
                return
            item["rotation_deg"] = angle
        elif action == "Копировать":
            x, y = item["at"]
            placements.append({**item, "id": uuid4().hex[:8], "at": [x+12, y]})
        elif action == "Удалить":
            placements.remove(item)
        elif action == "Переместить":
            self.furniture_move = (variant, item["id"])
            self.statusBar().showMessage("Укажите новое положение мебели или её группы.")
            return
        elif action == "Сгруппировать с другим блоком":
            peers = {name: peer for name, peer in names.items() if peer["id"] != item["id"]}
            if not peers:
                return
            name, ok = W.QInputDialog.getItem(self, "Группировка", "Объект группы", list(peers), editable=False)
            if not ok:
                return
            peer = peers[name]
            previous = {group for group in (peer.get("group"), item.get("group")) if group}
            group = peer.get("group") or item.get("group") or uuid4().hex[:8]
            for member in placements:
                if member["id"] in {item["id"], peer["id"]} or member.get("group") in previous:
                    member["group"] = group
        elif action == "Разгруппировать":
            group = item.get("group")
            if group:
                for member in placements:
                    if member.get("group") == group:
                        member.pop("group", None)
        else:
            item["at"] = [placements[0]["at"][0], item["at"][1]]
        self.record_edit(variant, "placements", placements, "Изменить мебель")

    def move_furniture(self, variant, identifier, at):
        current = self.layout_variant({"V1", "V2"})
        if current is not variant:
            return
        placements = [dict(item) for item in variant.get("placements", [])]
        origin = next((item for item in placements if item["id"] == identifier), None)
        if origin is None:
            return
        group = origin.get("group")
        dx, dy = at[0] - origin["at"][0], at[1] - origin["at"][1]
        for item in placements:
            if item["id"] == identifier or (group and item.get("group") == group):
                item["at"] = [item["at"][0]+dx, item["at"][1]+dy]
        self.record_edit(variant, "placements", placements, "Переместить мебель")

    def ask_save(self):
        if not self.project:
            return
        path = self.project_path
        if not path:
            path, _ = W.QFileDialog.getSaveFileName(self, "Сохранить проект", filter="Plan Studio (*.psplan)")
        if path:
            self.save_project(path)

    def save_task(self, path):
        return {"path": str(path), "source": self.source, "model": self.project, "geometry": self.geometry}

    def recovery_path(self):
        directory = cache_dir() / "recovery"
        return directory / f"{self.project['source']['sha256'][:12]}-{self.recovery_id}.psplan"

    def autosave(self):
        if not self.project or not self.doc or not self.dirty:
            return
        path = self.recovery_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            self.statusBar().showMessage(str(error))
            return
        self.worker.submit("save", self.save_task(path), lambda _: None,
                           self.statusBar().showMessage, lane="autosave")

    def ask_recovery(self):
        if not self.confirm_discard():
            return
        folder = cache_dir() / "recovery"
        path, _ = W.QFileDialog.getOpenFileName(self, "Восстановить автосохранённый проект",
                                               str(folder), "Plan Studio (*.psplan)")
        if path:
            self.open_project(path, recovery=True)

    def save_project(self, path):
        if not Path(path).suffix:
            path += ".psplan"
        revision = self.edit_revision
        identity = self.recovery_id
        scratch = self.recovery_path()
        self.worker.cancel("autosave")
        self.worker.submit("save", self.save_task(path),
                           lambda _: self.saved(path, revision, identity, scratch))

    def saved(self, path, revision, identity, scratch):
        if identity != self.recovery_id:
            return
        self.project_path = path
        if revision == self.edit_revision:
            self.dirty = False
            self.autosave_timer.stop()
            scratch.unlink(missing_ok=True)
        self.statusBar().showMessage("Проект сохранён")

    def ask_project(self):
        if self.confirm_discard():
            path, _ = W.QFileDialog.getOpenFileName(self, "Открыть проект", filter="Plan Studio (*.psplan)")
            if path:
                self.open_project(path)

    def open_project(self, path, recovery=False):
        self.autosave_timer.stop()

        def restored(data):
            self.undo.clear()
            self.recovery_id = uuid4().hex[:12]
            self.source, self.project = data["source"], data["model"]
            self.project_path = None if recovery else path
            self.geometry, self.dirty = data["geometry"], recovery
            self.clear_candidates()
            self.canvas.scene_ref.clear()
            self.canvas.mark = self.base_item = self.detail_item = None
            self.open_page(self.project["active_page"])
        self.worker.submit("load_project", {"path": path}, restored)

    def design_menu(self):
        if not self.project:
            return
        menu = W.QMenu(self)
        menu.addAction("Применить DEMO дизайн-код", self.apply_demo)
        menu.addAction("Загрузить дизайн-код JSON", self.read_design)
        menu.addAction("Сохранить дизайн-код JSON", self.write_design)
        menu.exec(G.QCursor.pos())

    def apply_demo(self):
        current = self.project["design_code"]
        demo = default_design()
        demo["categories"] = {**current["categories"], **demo["categories"]}
        self.record_edit(self.project, "design_code", demo, "Применить DEMO дизайн-код")
        self.properties()

    def read_design(self):
        path, _ = W.QFileDialog.getOpenFileName(self, "Дизайн-код", filter="JSON (*.json)")
        if path:
            try:
                self.project["design_code"] = design_code(json.loads(Path(path).read_bytes()))
                self.properties()
                self.changed()
            except (OSError, ValueError) as error:
                self.problem(str(error))

    def write_design(self):
        path, _ = W.QFileDialog.getSaveFileName(self, "Дизайн-код", filter="JSON (*.json)")
        if path:
            Path(path).write_text(json.dumps(self.project["design_code"], ensure_ascii=False, indent=2),
                                  encoding="utf-8")

    def export_dialog(self):
        if self.doc:
            ExportDialog(self).exec()

    def closeEvent(self, event):
        if self.confirm_discard():
            self.worker.shutdown()
            event.accept()
        else:
            event.ignore()


def main():
    launched = time.perf_counter()
    app = W.QApplication(sys.argv)
    app.setApplicationName("UPSIDE Plan Studio")
    studio = Studio(launched)
    studio.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
