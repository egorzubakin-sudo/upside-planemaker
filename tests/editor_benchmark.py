"""Measure the opt-in desktop benchmark against a local, real PDF."""
import json
import sys
import time

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

from planstudio.gui import Studio

app = W.QApplication([])
studio = Studio()
errors = []
studio.worker.problem.disconnect()
studio.worker.problem.connect(errors.append)
studio.show()


def wait_until(predicate):
    until = time.perf_counter() + 40
    while not predicate():
        app.processEvents()
        if errors:
            raise RuntimeError(errors)
        if time.perf_counter() > until:
            raise TimeoutError("Editor did not complete the benchmark operation")
        time.sleep(0.002)


def elapsed(start):
    return round((time.perf_counter() - start) * 1000, 2)


def rendered():
    if hasattr(studio, "base_item"):
        return studio.base_item is not None
    return studio.doc is not None and studio.canvas.scene().items() and not studio.worker.pending


def idle():
    return (not studio.preview_timer.isActive() and not studio.worker.pending
            and getattr(studio.worker, "active", None) is None)


def style(color):
    start = time.perf_counter()
    studio.set_style("stroke", color)
    handler = elapsed(start)
    wait_until(idle)
    return handler, elapsed(start)


def measure():
    metrics = {}
    start = time.perf_counter()
    studio.open_pdf(sys.argv[1])
    wait_until(rendered)
    metrics["first_preview_ms"] = elapsed(start)
    wait_until(idle)

    start = time.perf_counter()
    for _ in range(12):
        studio.pick(C.QPointF(30, 25))
        wait_until(idle)
    metrics["mean_hit_test_ms"] = round((time.perf_counter() - start) * 1000 / 12, 2)
    studio.selected = studio.doc["objects"][40]
    studio.properties()
    studio.category.setCurrentText("Benchmark")
    studio.assign_category()
    studio.category_scope.setChecked(True)
    metrics["style_handler_ms"], metrics["new_category_ms"] = style("#157685")
    style("#5a7963")
    _, metrics["cached_category_ms"] = style("#157685")

    start = time.perf_counter()
    studio.open_page(1)
    wait_until(idle)
    metrics["cached_page_reopen_ms"] = elapsed(start)

    # Feed actual wheel events at a paced 60 Hz. Offscreen viewport paints are
    # synchronous here; this does not measure a Windows monitor or compositor.
    start = time.perf_counter()
    max_frame_time = 0
    count = 48
    viewport = studio.canvas.viewport()
    center = viewport.rect().center()
    for tick in range(count):
        frame = time.perf_counter()
        wheel = G.QWheelEvent(C.QPointF(center), C.QPointF(viewport.mapToGlobal(center)),
                              C.QPoint(), C.QPoint(0, 120 if tick % 2 == 0 else -120),
                              C.Qt.MouseButton.NoButton, C.Qt.KeyboardModifier.NoModifier,
                              C.Qt.ScrollPhase.ScrollUpdate, False)
        W.QApplication.sendEvent(viewport, wheel)
        viewport.repaint()
        app.processEvents()
        max_frame_time = max(max_frame_time, elapsed(frame))
        remaining = start + (tick + 1) / 60 - time.perf_counter()
        if remaining > 0:
            time.sleep(remaining)
    metrics["paced_offscreen_test_fps"] = round(count / (time.perf_counter() - start), 2)
    metrics["max_offscreen_frame_ms"] = max_frame_time
    wait_until(idle)
    return metrics


result = measure()
studio.dirty = False
studio.close()
print(json.dumps(result), flush=True)
