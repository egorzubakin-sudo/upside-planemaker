"""Small timing logger shared by the UI and the isolated renderer."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import time


def cache_dir():
    override = os.environ.get("PLANSTUDIO_CACHE_DIR")
    if override:
        return Path(override)
    if os.name == "nt":
        return Path(os.environ["LOCALAPPDATA"]) / "UPSIDE" / "PlanStudio"
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "planstudio"


def record(stage, milliseconds, **data):
    try:
        folder = cache_dir()
        folder.mkdir(parents=True, exist_ok=True)
        line = {"stage": stage, "ms": round(milliseconds, 2), "pid": os.getpid(),
                "time_unix_ms": time.time_ns() // 1_000_000, **data}
        with (folder / "performance.log").open("a", encoding="utf-8") as log:
            log.write(json.dumps(line) + "\n")
    except OSError:
        pass  # Timing must not prevent the application from starting.


@contextmanager
def measure(stage, **data):
    start = time.perf_counter()
    try:
        yield
    finally:
        record(stage, (time.perf_counter() - start) * 1000, **data)
