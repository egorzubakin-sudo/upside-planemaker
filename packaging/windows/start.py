"""Entrypoint used by the bundled Windows Python."""
import ctypes
import os
from pathlib import Path
import sys
import tempfile


def dispatch():
    if len(sys.argv) > 1 and sys.argv[1] == "--cli":
        from planstudio.cli import main

        return main(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "--self-test":
        import tkinter as tk

        import cairosvg
        import ezdxf
        import openpyxl
        import pymupdf
        import shapely

        from planstudio.gui import Studio

        svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="25"><text x="1" y="18">Plan Studio</text></svg>'
        with pymupdf.open(stream=cairosvg.svg2pdf(bytestring=svg), filetype="pdf") as doc:
            if "Plan Studio" not in doc[0].get_text():
                raise RuntimeError("Cairo PDF did not contain the expected text")
        window = tk.Tk()
        try:
            Studio(window)
            window.update()
        finally:
            window.destroy()
        print("Portable smoke test passed")
        return 0

    from planstudio.gui import main

    main()
    return 0


def main():
    portable = Path(__file__).resolve().parent
    libraries = portable / "native"
    with tempfile.TemporaryDirectory(prefix="planstudio-") as cache, os.add_dll_directory(libraries):
        os.environ["PATH"] = str(libraries) + os.pathsep + os.environ.get("PATH", "")
        os.environ["FONTCONFIG_FILE"] = str(libraries / "fonts.conf")
        os.environ["XDG_CACHE_HOME"] = cache
        cairo = ctypes.WinDLL(str(libraries / "cairo.dll"))
        result = dispatch()
        # Retain the explicitly loaded Cairo DLL throughout dispatch.
        del cairo
        return result


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        if Path(sys.executable).name.lower() == "pythonw.exe":
            ctypes.windll.user32.MessageBoxW(None, str(error), "UPSIDE Plan Studio", 0x10)
        raise
