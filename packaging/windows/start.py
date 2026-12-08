"""Portable entry points. Cairo is loaded in the renderer and CLI only."""
import ctypes
import os
from pathlib import Path
import sys
import time

START = time.perf_counter()


def with_native(operation):
    from planstudio.performance import cache_dir, measure

    libraries = Path(__file__).resolve().parent / "native"
    cache = cache_dir()
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "fontconfig").mkdir(exist_ok=True)
    with os.add_dll_directory(libraries):
        os.environ["PATH"] = str(libraries) + os.pathsep + os.environ.get("PATH", "")
        os.environ["FONTCONFIG_FILE"] = str(libraries / "fonts.conf")
        os.environ["XDG_CACHE_HOME"] = str(cache)
        with measure("worker.cairo_dll"):
            cairo = ctypes.WinDLL(str(libraries / "cairo.dll"))
        result = operation()
        del cairo
        return result


def launch_cli():
    from planstudio.cli import main

    return main(sys.argv[2:])


def run_worker():
    from planstudio.editor_worker import main

    main()


def main():
    from planstudio.performance import record

    os.environ["PLANSTUDIO_BOOTSTRAP"] = str(Path(__file__).resolve())
    record("bootstrap.python_entry", (time.perf_counter() - START) * 1000)
    option = sys.argv[1] if len(sys.argv) > 1 else None
    if option == "--cli":
        return with_native(launch_cli)
    if option == "--worker":
        return with_native(run_worker)

    from planstudio.gui import Studio, W, main as launch_gui

    if option == "--self-test":
        app = W.QApplication([])
        studio = Studio(START)
        studio.show()
        app.processEvents()
        if not studio.isVisible():
            raise RuntimeError("The Qt window did not appear")
        studio.close()
        print("Portable Qt smoke test passed")
        return 0
    return launch_gui()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        if Path(sys.executable).name.lower() == "pythonw.exe":
            ctypes.windll.user32.MessageBoxW(None, str(error), "UPSIDE Plan Studio", 0x10)
        raise
