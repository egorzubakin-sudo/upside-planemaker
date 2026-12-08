"""Desktop workspace. Heavy PDF and rendering imports live in editor_worker."""
import json
import os
from pathlib import Path
import sys
import time

from .performance import measure, record

with measure("ui.import.qt"):
    from PySide6 import QtCore as C, QtGui as G, QtSvg, QtWidgets as W

from .editor_project import check_style, design_code, floor, new_project

CSS = """
QMainWindow, QDialog { background: #f5f7fa; color: #17273a; }
QFrame#sidebar, QFrame#inspector { background: #ffffff; }
QLabel#heading { font-size: 15px; font-weight: 700; color: #17273a; }
QLabel#brand { padding: 0 15px; font-size: 17px; font-weight: 700; color: #043e50; }
QToolBar { background: #ffffff; border: 0; border-bottom: 1px solid #dfe6ee; spacing: 9px; padding: 8px; }
QToolButton, QPushButton { padding: 6px 10px; }
QPushButton#primary { background: #086c9a; color: white; border: 0; border-radius: 5px; }
QPushButton#primary:disabled { background: #8098a6; }
QTreeWidget { border: 1px solid #e4e9ef; padding: 4px; outline: 0; }
QTreeWidget::item { min-height: 27px; }
QTreeWidget::item:selected { background: #e0eff8; color: #103f58; }
QGraphicsView { border: 0; background: #dde4ec; }
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox { padding: 4px; }
"""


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

    def submit(self, command, args, success, failure=None):
        self.sequence += 1
        self.pending[self.sequence] = (success, failure or self.problem.emit)
        self.waiting.append((json.dumps({"id": self.sequence, "command": command, "args": args},
                                        ensure_ascii=True) + "\n").encode())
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
        for chunk in self.waiting:
            self.process.write(chunk)
        self.waiting.clear()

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
            elif reply.get("id") in self.pending:
                success, failure = self.pending.pop(reply["id"])
                if "error" in reply:
                    failure(reply["error"])
                else:
                    success(reply["result"])

    def stderr(self):
        self.process.readAllStandardError()

    def process_error(self, _error):
        if self.process.state() == C.QProcess.ProcessState.NotRunning:
            self.finished()

    def finished(self, *_):
        pending, self.pending = self.pending, {}
        self.waiting.clear()
        self.buffer = b""
        for _, failure in pending.values():
            failure("Процесс обработки остановился. Откройте документ повторно.")

    def shutdown(self):
        self.pending.clear()
        if self.process.state() != C.QProcess.ProcessState.NotRunning:
            self.process.kill()
            self.process.waitForFinished(700)


class Canvas(W.QGraphicsView):
    select_at = C.Signal(C.QPointF)
    polygon_done = C.Signal(list)

    def __init__(self):
        super().__init__()
        self.scene_ref = W.QGraphicsScene(self)
        self.setScene(self.scene_ref)
        self.setDragMode(W.QGraphicsView.DragMode.ScrollHandDrag)
        self.setRenderHint(G.QPainter.RenderHint.Antialiasing)
        self.vertices = None
        self.mark = None
        self.lot_marks = []

    def wheelEvent(self, event):
        self.setTransformationAnchor(W.QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        ratio = 1.18 if event.angleDelta().y() > 0 else 1 / 1.18
        self.scale(ratio, ratio)

    def begin_polygon(self):
        self.vertices = []
        self.setDragMode(W.QGraphicsView.DragMode.NoDrag)
        self.setCursor(C.Qt.CursorShape.CrossCursor)

    def finish_polygon(self):
        if self.vertices is None or len(self.vertices) < 3:
            return
        vertices, self.vertices = self.vertices, None
        self.setDragMode(W.QGraphicsView.DragMode.ScrollHandDrag)
        self.unsetCursor()
        self.polygon_done.emit(vertices)

    def mousePressEvent(self, event):
        self.clicked = event.position().toPoint()
        if self.vertices is not None:
            if event.button() == C.Qt.MouseButton.RightButton:
                self.finish_polygon()
                return
            if event.button() == C.Qt.MouseButton.LeftButton:
                spot = self.mapToScene(self.clicked)
                if self.sceneRect().contains(spot):
                    self.vertices.append([spot.x(), spot.y()])
                    self.mark_polygon(self.vertices)
                return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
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
            for variant in active["variants"]:
                title = (lot["name"] if lot else "Этаж целиком") + " · " + variant["name"]
                item = W.QListWidgetItem(title, self.targets)
                item.setData(C.Qt.ItemDataRole.UserRole, {"lot": lot, "variant": variant["overrides"], "name": title})
                item.setCheckState(C.Qt.CheckState.Checked if self.targets.count() == 1 else C.Qt.CheckState.Unchecked)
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
        self.targets.setCurrentRow(0)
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
                                             "preview_lot": target["lot"]},
                                  self.show_preview, self.report.setPlainText)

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
        self.setStyleSheet(CSS)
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
        self.svg_renderer = QtSvg.QSvgRenderer(self)
        self.picking_key = None
        self.hit_stack = []
        self.hit_cursor = -1
        self.preview_timer = C.QTimer(self, interval=180, singleShot=True)
        self.preview_timer.timeout.connect(self.request_preview)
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
        brand = W.QLabel("UPSIDE  /  Plan Studio")
        brand.setObjectName("brand")
        bar.addWidget(brand)
        for label, action in (("Открыть PDF", self.ask_pdf), ("Открыть проект", self.ask_project),
                              ("Сохранить проект", self.ask_save), ("Вписать", self.fit),
                              ("Контур лота", self.begin_lot), ("Завершить контур", self.finish_lot),
                              ("Дизайн-код", self.design_menu), ("Экспорт", self.export_dialog)):
            bar.addAction(label, action)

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
        split = W.QSplitter(C.Qt.Orientation.Horizontal)
        self.setCentralWidget(split)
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
        self.variants = W.QComboBox()
        self.variants.currentIndexChanged.connect(self.change_variant)
        projects.addWidget(W.QLabel("Вариант"))
        projects.addWidget(self.variants)
        add = W.QPushButton("Новый вариант")
        add.clicked.connect(self.new_variant)
        projects.addWidget(add)
        split.addWidget(left)
        self.canvas = Canvas()
        self.canvas.select_at.connect(self.pick)
        self.canvas.polygon_done.connect(self.add_lot)
        split.addWidget(self.canvas)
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
        properties.addStretch(1)
        split.addWidget(right)
        split.setSizes([255, 850, 300])
        split.setStretchFactor(1, 1)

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
        self.source, self.project, self.project_path = path, None, None
        self.doc, self.geometry, self.dirty = None, {}, False
        self.open_page(1)

    def open_page(self, number, visibility=None):
        self.generation += 1
        current = self.generation
        hidden = visibility if visibility is not None else floor(self.project, number)["hidden"] if self.project else []
        self.statusBar().showMessage(f"Чтение листа {number}…")
        self.worker.submit("open", {"path": self.source, "page": number, "hidden": hidden},
            lambda result: self.document_ready(result, visibility) if current == self.generation else None,
            self.open_failed)

    def open_failed(self, error):
        if self.doc:
            self.refresh_tree()
        self.problem(error)

    def document_ready(self, result, visibility=None):
        self.doc = result
        self.selected, self.variant = None, 0
        self.hit_stack, self.hit_cursor = [], -1
        if self.project is None:
            self.project = new_project(Path(self.source).name, result["sha256"])
        self.source = result["source_copy"]
        self.project["active_page"] = result["page"]
        self.variant = min(self.active().get("active_variant", 0), len(self.active()["variants"]) - 1)
        if visibility is not None:
            self.active()["hidden"] = visibility
            self.dirty = True
        self.geometry[result["key"]] = result["base"]
        self.refresh_tree()
        self.properties()
        self.request_preview(fit=True)

    def active(self):
        return floor(self.project, self.doc["page"])

    def refresh_tree(self):
        self.tree.blockSignals(True)
        self.tree.clear()
        self.scale.blockSignals(True)
        self.variants.blockSignals(True)
        top = W.QTreeWidgetItem(self.tree, [self.project["source"]["name"]])
        for number in range(1, self.doc["pages"] + 1):
            item = W.QTreeWidgetItem(top, [f"Лист {number}"])
            item.setData(0, C.Qt.ItemDataRole.UserRole, ("page", number))
            if number == self.doc["page"]:
                layers = W.QTreeWidgetItem(item, ["Слои"])
                for layer in self.doc["layers"]:
                    node = W.QTreeWidgetItem(layers, [layer["name"]])
                    node.setData(0, C.Qt.ItemDataRole.UserRole, ("layer", layer["xref"]))
                    node.setCheckState(0, C.Qt.CheckState.Checked if layer["default_on"] else C.Qt.CheckState.Unchecked)
                lots = W.QTreeWidgetItem(item, ["Лоты"])
                for lot in self.active()["lots"]:
                    node = W.QTreeWidgetItem(lots, [lot["name"]])
                    node.setData(0, C.Qt.ItemDataRole.UserRole, ("lot", lot["vertices"]))
                item.setExpanded(True)
                layers.setExpanded(True)
                lots.setExpanded(True)
        top.setExpanded(True)
        self.scale.setValue(self.active()["scale_mm_per_pt"] or 0)
        self.variants.clear()
        self.variants.addItems([value["name"] for value in self.active()["variants"]])
        self.variants.setCurrentIndex(self.variant)
        self.variants.blockSignals(False)
        self.scale.blockSignals(False)
        self.tree.blockSignals(False)

    def tree_clicked(self, item, _column):
        data = item.data(0, C.Qt.ItemDataRole.UserRole)
        if data and data[0] == "page" and data[1] != self.doc["page"]:
            self.open_page(data[1])
        elif data and data[0] == "lot":
            self.canvas.mark_polygon(data[1])

    def layer_changed(self, item, _column):
        data = item.data(0, C.Qt.ItemDataRole.UserRole)
        if not data or data[0] != "layer":
            return
        hidden = set(self.active()["hidden"])
        xref = data[1]
        if item.checkState(0) == C.Qt.CheckState.Checked:
            hidden.discard(xref)
        else:
            hidden.add(xref)
        self.open_page(self.doc["page"], sorted(hidden))

    def render_args(self):
        active = self.active()
        return {**self.doc, "design": self.project["design_code"], "assignments": active["assignments"],
                "overrides": active["overrides"], "variant": active["variants"][self.variant]["overrides"]}

    def request_preview(self, fit=False):
        if not self.doc:
            return
        current = self.generation
        self.worker.submit("preview", self.render_args(),
            lambda result: self.show_preview(result, fit) if current == self.generation else None)

    def show_preview(self, result, fit):
        with measure("ui.present_preview"):
            self.canvas.scene_ref.clear()
            self.canvas.mark = None
            pixmap = G.QPixmap(result["png"])
            painter = self.canvas.scene_ref.addPixmap(pixmap)
            x0, y0, x1, y1 = self.doc["rect"]
            rect = C.QRectF(x0, y0, x1-x0, y1-y0)
            painter.setScale(rect.width() / pixmap.width())
            self.canvas.setSceneRect(rect)
            if self.picking_key != self.doc["key"]:
                with measure("ui.prepare_picking"):
                    self.svg_renderer.load(self.doc["base"])
                self.picking_key = self.doc["key"]
            if fit:
                self.fit()
            if self.canvas.vertices:
                self.canvas.mark_polygon(self.canvas.vertices)
            self.statusBar().showMessage(f"Лист {self.doc['page']} · {len(self.doc['objects'])} векторных объектов")

    def fit(self):
        if self.doc:
            self.canvas.fitInView(self.canvas.sceneRect(), C.Qt.AspectRatioMode.KeepAspectRatio)

    def pick(self, at):
        matches = []
        for obj in self.doc["objects"] if self.doc else []:
            if self.svg_renderer.elementExists(obj):
                rect = self.svg_renderer.transformForElement(obj).mapRect(self.svg_renderer.boundsOnElement(obj))
                if rect.adjusted(-2, -2, 2, 2).contains(at):
                    matches.append((rect.width() * rect.height(), obj, rect))
        if matches:
            matches.sort(key=lambda match: match[0])
            stack = [item[1] for item in matches]
            self.hit_cursor = (self.hit_cursor + 1) % len(stack) if stack == self.hit_stack else 0
            self.hit_stack = stack
            _, self.selected, rect = matches[self.hit_cursor]
            self.canvas.mark_polygon([(rect.left(), rect.top()), (rect.right(), rect.top()),
                                      (rect.right(), rect.bottom()), (rect.left(), rect.bottom())])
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
            keys = set(active["assignments"]) | set(active["overrides"]) | set(active["variants"][self.variant]["overrides"])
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
            style.update(self.active()["variants"][self.variant]["overrides"].get(self.selected, {}))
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

    def assign_category(self):
        if not self.selected:
            return
        name = self.category.currentText().strip()
        if name:
            self.project["design_code"]["categories"].setdefault(name, {})
            self.active()["assignments"][self.selected] = name
        else:
            self.active()["assignments"].pop(self.selected, None)
        self.changed()
        self.properties()

    def style_target(self):
        if self.category_scope.isChecked():
            name = self.active()["assignments"].get(self.selected)
            return self.project["design_code"]["categories"].get(name)
        overrides = self.active()["variants"][self.variant]["overrides"] if self.variant else self.active()["overrides"]
        return overrides.setdefault(self.selected, {})

    def set_style(self, key, value):
        if not self.selected:
            return
        if key in {"stroke", "fill"} and not value.strip():
            target = self.style_target()
            if target is not None:
                target.pop(key, None)
                self.changed()
            return
        try:
            check_style({key: value})
        except ValueError:
            return  # A partially typed HEX value is not a committed edit.
        target = self.style_target()
        if target is not None:
            target[key] = value
            self.changed()

    def choose_color(self, key):
        selected = W.QColorDialog.getColor(parent=self)
        if selected.isValid():
            self.controls[key].setText(selected.name())
            self.set_style(key, selected.name())

    def reset_style(self):
        if self.selected:
            target = self.style_target()
            if target is not None:
                target.clear()
                self.changed()
                self.properties()

    def changed(self):
        self.dirty = True
        self.preview_timer.start()

    def begin_lot(self):
        if self.doc:
            self.canvas.begin_polygon()
            self.statusBar().showMessage("Поставьте вершины контура. Правая кнопка завершает контур.")

    def finish_lot(self):
        self.canvas.finish_polygon()

    def add_lot(self, vertices):
        name, ok = W.QInputDialog.getText(self, "Подтвердить границу лота", "Имя лота")
        if ok and name.strip():
            generation = self.generation

            def confirmed(_):
                if generation == self.generation:
                    self.active()["lots"].append({"name": name.strip(), "vertices": vertices, "confirmed": True})
                    self.dirty = True
                    self.refresh_tree()

            self.worker.submit("validate_lot", {"vertices": vertices, "rect": self.doc["rect"]}, confirmed)

    def save_scale(self):
        if self.doc:
            scale = self.scale.value() or None
            if scale != self.active()["scale_mm_per_pt"]:
                self.active()["scale_mm_per_pt"] = scale
                self.dirty = True

    def change_variant(self, index):
        if self.doc and index >= 0:
            self.variant = index
            self.active()["active_variant"] = index
            self.dirty = True
            self.properties()
            self.request_preview()

    def new_variant(self):
        if not self.doc:
            return
        name, ok = W.QInputDialog.getText(self, "Вариант", "Имя варианта")
        if ok and name.strip():
            variants = self.active()["variants"]
            variants.append({"name": name.strip(), "id": str(len(variants)), "overrides": {}})
            self.variant = len(variants) - 1
            self.active()["active_variant"] = self.variant
            self.refresh_tree()
            self.changed()

    def ask_save(self):
        if not self.project:
            return
        path = self.project_path
        if not path:
            path, _ = W.QFileDialog.getSaveFileName(self, "Сохранить проект", filter="Plan Studio (*.psplan)")
        if path:
            self.save_project(path)

    def save_project(self, path):
        if not Path(path).suffix:
            path += ".psplan"
        self.worker.submit("save", {"path": path, "source": self.source, "model": self.project,
                                    "geometry": self.geometry}, lambda _: self.saved(path))

    def saved(self, path):
        self.project_path, self.dirty = path, False
        self.statusBar().showMessage("Проект сохранён")

    def ask_project(self):
        if self.confirm_discard():
            path, _ = W.QFileDialog.getOpenFileName(self, "Открыть проект", filter="Plan Studio (*.psplan)")
            if path:
                self.open_project(path)

    def open_project(self, path):
        def restored(data):
            self.source, self.project, self.project_path = data["source"], data["model"], path
            self.geometry, self.dirty = data["geometry"], False
            self.open_page(self.project["active_page"])
        self.worker.submit("load_project", {"path": path}, restored)

    def design_menu(self):
        if not self.project:
            return
        menu = W.QMenu(self)
        menu.addAction("Загрузить дизайн-код JSON", self.read_design)
        menu.addAction("Сохранить дизайн-код JSON", self.write_design)
        menu.exec(G.QCursor.pos())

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
