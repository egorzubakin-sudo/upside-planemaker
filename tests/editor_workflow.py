"""Opt-in PySide6 workflow on a real single-layer PDF; run with PDF and output paths."""
import json
from pathlib import Path
import sys
import time
from unittest.mock import patch

from PySide6 import QtCore as C, QtGui as G

from planstudio.gui import ExportDialog, Studio, W

source, output = (Path(arg).resolve() for arg in sys.argv[1:])
output.mkdir(parents=True, exist_ok=True)
app = W.QApplication([])
errors = []


def window():
    studio = Studio(time.perf_counter())
    studio.worker.problem.disconnect()
    studio.worker.problem.connect(errors.append)
    studio.problem = errors.append
    studio.show()
    return studio


def wait(predicate):
    deadline = time.monotonic() + 30
    while not predicate():
        app.processEvents()
        if errors:
            raise RuntimeError(errors)
        if time.monotonic() > deadline:
            raise TimeoutError("The Qt editor did not finish its task")
        time.sleep(0.02)


def click(view, coordinates):
    local = view.mapFromScene(C.QPointF(*coordinates))
    viewport = view.viewport()
    global_position = viewport.mapToGlobal(local)
    button = C.Qt.MouseButton.LeftButton
    for event_type, buttons in ((C.QEvent.Type.MouseButtonPress, button),
                                (C.QEvent.Type.MouseButtonRelease, C.Qt.MouseButton.NoButton)):
        W.QApplication.sendEvent(viewport, G.QMouseEvent(event_type, C.QPointF(local),
            C.QPointF(global_position), button, buttons, C.Qt.KeyboardModifier.NoModifier))


studio = window()
studio.open_pdf(str(source))
wait(lambda: studio.doc and studio.base_item is not None)
wait(lambda: not studio.worker.pending)
if hasattr(studio, "request_detail"):
    studio.canvas.scale(5, 5)
    studio.canvas.centerOn(C.QPointF(110, 125))
    studio.request_detail()
    wait(lambda: studio.detail_item is not None)
    assert studio.detail_item.sceneBoundingRect().width() < studio.canvas.sceneRect().width()
    studio.fit()
    wait(lambda: studio.detail_item is None)
for coordinates in ((30, 23), (36, 25), (63, 24), (71, 25)):
    click(studio.canvas, coordinates)
    wait(lambda: not studio.worker.pending)
    if studio.selected:
        break
assert studio.selected
styled_object = studio.selected
studio.category.setCurrentText("Архитектура • проверка")
studio.assign_category()
studio.category_scope.setChecked(True)
studio.controls["stroke"].setText("#236576")
studio.controls["stroke"].textEdited.emit("#236576")
studio.controls["fill"].setText("#29acaa")
studio.controls["fill"].textEdited.emit("#29acaa")
studio.controls["opacity"].setValue(0.8)
studio.controls["width"].setValue(1.2)
studio.controls["order"].setValue(2)
if hasattr(studio, "undo"):
    studio.undo.undo()
    assert "order" not in studio.project["design_code"]["categories"]["Архитектура • проверка"]
    studio.undo.redo()
    assert studio.project["design_code"]["categories"]["Архитектура • проверка"]["order"] == 2
studio.category_scope.setChecked(False)
for coordinates in ((25, 82), (27, 105), (68, 51), (75, 58)):
    click(studio.canvas, coordinates)
    wait(lambda: not studio.worker.pending)
    if studio.selected and studio.selected != styled_object:
        break
assert studio.selected and studio.selected != styled_object
hidden_object = studio.selected
studio.controls["visible"].setChecked(False)
studio.begin_lot()
for coordinates in ((21, 21), (210, 21), (210, 190), (21, 190)):
    click(studio.canvas, coordinates)
with patch.object(W.QInputDialog, "getText", return_value=("Тестовый лот", True)):
    studio.finish_lot()
wait(lambda: len(studio.active()["lots"]) == 1)
path = str(output / "workflow.psplan")
if hasattr(studio, "recovery_path"):
    recovery_file = studio.recovery_path()
    wait(recovery_file.is_file)
    recovered = window()
    recovered.open_project(str(recovery_file), recovery=True)
    wait(lambda: recovered.doc and recovered.base_item is not None)
    assert recovered.active()["lots"][0]["name"] == "Тестовый лот"
    assert recovered.project_path is None
    recovered.dirty = False
    recovered.close()
studio.save_project(path)
wait(lambda: studio.project_path == path)

dialog = ExportDialog(studio)
dialog.show()
dialog.targets.item(0).setCheckState(C.Qt.CheckState.Unchecked)
dialog.targets.item(1).setCheckState(C.Qt.CheckState.Checked)
dialog.directory.setText(str(output))
dialog.prefix.setText("lot")
dialog.start.click()
wait(lambda: hasattr(dialog, "export_report"))
assert dialog.export_report["status"] == "complete", dialog.export_report
assert dialog.export_report["base_geometry_qa"]["max_tile_channel_mean"] < 24
svg = Path(dialog.export_report["directory"], "lot-01.svg").read_text(encoding="utf-8")
assert "#29acaa" in svg and "#236576" in svg
assert f'id="{hidden_object}"' not in svg
dialog.close()
if studio.dirty:
    studio.save_project(path)
    wait(lambda: not studio.dirty)
studio.grab().save(str(output / "workspace.png"))
studio.close()

studio = window()
studio.open_project(path)
wait(lambda: studio.doc and studio.base_item is not None)
assert studio.active()["lots"][0]["name"] == "Тестовый лот"
assert studio.project["design_code"]["categories"]["Архитектура • проверка"]["fill"] == "#29acaa"
assert len(studio.active()["assignments"]) == 1
assert studio.active()["overrides"][hidden_object]["visible"] is False

partial = ExportDialog(studio)
partial.directory.setText(str(output))
partial.prefix.setText("format-error")
partial.dpi.setValue(600)  # This full sheet is larger than the PNG pixel budget.
partial.start.click()
wait(lambda: hasattr(partial, "export_report"))
assert partial.export_report["status"] == "partial", partial.export_report
assert {row["format"]: row["status"] for row in partial.export_report["items"]} == {
    "svg": "ok", "pdf": "ok", "png": "error",
}
partial.close()
studio.dirty = False
studio.close()
print(json.dumps({"workflow": "passed", "test_document": source.name,
                  "vector_objects": len(studio.doc["objects"]), "partial_export": "passed"},
                 ensure_ascii=False))
