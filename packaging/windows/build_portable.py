"""Cross-build the Windows x64 ZIP on Linux using locked upstream artifacts."""
import argparse
from hashlib import file_digest
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
from zipfile import ZIP_DEFLATED, ZipFile

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[1]
# Direct and transitive Cairo DLL imports, plus the VC runtime for Python wheels.
CAIRO_DLLS = {
    "cairo.dll", "charset.dll", "fontconfig-1.dll", "freetype.dll", "iconv.dll",
    "intl-8.dll", "libbz2.dll", "libexpat.dll", "libpng16.dll", "pixman-1-0.dll", "zlib.dll",
}
STDLIB_TOOLS = {"ensurepip", "idlelib", "pip", "turtledemo"}
PYTHON = {
    "url": "https://github.com/astral-sh/python-build-standalone/releases/download/20261201/"
           "cpython-3.12.16%2B20261201-x86_64-pc-windows-msvc-install_only.tar.gz",
    "sha256": "67d952ecde2c1e0b8d1ccc2912944e44399a7b6d67e5d23184d63c8ae6e8f4fa",
}


def checksum(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def fetch(record, cache, filename):
    target = cache / filename
    if not target.is_file() or checksum(target) != record["sha256"]:
        with tempfile.NamedTemporaryFile(dir=cache, delete=False) as stream:
            pending = Path(stream.name)
        try:
            with urllib.request.urlopen(record["url"], timeout=90) as response, pending.open("wb") as stream:
                shutil.copyfileobj(response, stream)
            if checksum(pending) != record["sha256"]:
                raise ValueError(f"SHA-256 mismatch: {filename}")
            pending.replace(target)
        finally:
            pending.unlink(missing_ok=True)
    return target


def extract_runtime(record, cache, runtime):
    source = fetch(record, cache, "python.tar.gz")
    runtime.mkdir(parents=True)
    with tarfile.open(source) as bundle, ZipFile(runtime / "python312.zip", "w", ZIP_DEFLATED) as stdlib:
        for member in bundle:
            relative = Path(member.name).relative_to("python")
            if (not member.isfile() or relative.suffix.lower() in {".pdb", ".lib", ".pyc"}
                    or relative.parts[:1] in {("include",), ("Scripts",)}
                    or relative.parts[:2] == ("Lib", "test")):
                continue
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError("Unexpected Python runtime archive path")
            if relative.parts[0] == "Lib":
                child = relative.parts[1]
                if child in STDLIB_TOOLS or child.startswith("pip-"):
                    continue
                if child == "site-packages" and len(relative.parts) > 2:
                    installed = relative.parts[2]
                    if installed == "pip" or installed.startswith("pip-"):
                        continue
                if child != "site-packages" and relative.name != "os.py":
                    with bundle.extractfile(member) as archive:
                        stdlib.writestr(Path(*relative.parts[1:]).as_posix(), archive.read())
                    continue
            target = runtime / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.extractfile(member) as archive, target.open("wb") as stream:
                shutil.copyfileobj(archive, stream)


def extract_native(cache, native, licenses):
    packages = json.loads((HERE / "native.lock.json").read_bytes())
    for record in packages:
        archive = fetch(record, cache, record["filename"])
        with ZipFile(archive) as conda:
            for purpose in ("pkg", "info"):
                compressed = next(name for name in conda.namelist() if name.startswith(purpose + "-"))
                payload = subprocess.run(["zstd", "-dc"], input=conda.read(compressed),
                                         check=True, stdout=subprocess.PIPE).stdout
                with tarfile.open(fileobj=BytesIO(payload), mode="r:") as package:
                    for member in package:
                        path = Path(member.name)
                        if not member.isfile() or ".." in path.parts or path.is_absolute():
                            continue
                        if purpose == "pkg" and path.parent in {Path("Library/bin"), Path("DLLs")} and path.suffix.lower() == ".dll":
                            filename = path.name.lower()
                            if filename not in CAIRO_DLLS and not record["filename"].startswith(("vc14_runtime-", "vcomp14-")):
                                continue
                            destination = native / path.name
                        elif (purpose == "pkg" and record["filename"].startswith("font-ttf-")
                              and path.suffix.lower() == ".ttf"):
                            destination = native / "fonts" / path.name
                        elif purpose == "info" and path.parts[:2] == ("info", "licenses"):
                            destination = licenses / record["filename"] / Path(*path.parts[2:])
                        else:
                            continue
                        data = package.extractfile(member).read()
                        if destination.exists() and destination.read_bytes() != data:
                            raise ValueError(f"Conflicting native library: {destination.name}")
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        destination.write_bytes(data)


def trim_qt(site_packages):
    qt = site_packages / "PySide6"
    modules = {"Core", "Gui", "Widgets", "Svg", "Network", "OpenGL"}
    for path in qt.iterdir():
        name = path.name
        if name.startswith("Qt6") and path.suffix == ".dll" and path.stem[3:] not in modules:
            path.unlink()
        elif name.startswith("Qt") and path.suffix in {".pyd", ".pyi"} and path.stem[2:] not in modules:
            path.unlink()
        elif path.suffix == ".exe" or name == "opengl32sw.dll":
            path.unlink()
        elif path.is_dir() and name in {"qml", "metatypes", "include", "typesystems", "resources", "translations"}:
            shutil.rmtree(path)
    for group in (qt / "plugins").iterdir():
        if group.is_dir() and group.name not in {"platforms", "styles", "imageformats"}:
            shutil.rmtree(group)
    for platform in (qt / "plugins/platforms").glob("*.dll"):
        if platform.name not in {"qwindows.dll", "qoffscreen.dll", "qminimal.dll"}:
            platform.unlink()


def build(directory, cache, zig):
    project = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    name = f"PlanStudio-{project['version']}-x64"
    target = directory / f"{name}.zip"
    if target.exists():
        raise FileExistsError(target)
    with tempfile.TemporaryDirectory(prefix="planstudio-build-", dir=directory) as work:
        # A short root leaves room for a long user or Downloads directory.
        staging = Path(work) / "PS"
        runtime = staging / "runtime"
        native = staging / "native"
        extract_runtime(PYTHON, cache, runtime)
        extract_native(cache, native, staging / "licenses")
        for library in native.glob("*.dll"):
            if (runtime / library.name).is_file():
                shutil.copyfile(library, runtime / library.name)
        site_packages = runtime / "Lib/site-packages"
        subprocess.run(
            [sys.executable, "-m", "pip", "--disable-pip-version-check", "install", "--no-compile",
             "--only-binary=:all:", "--no-deps", "--require-hashes", "--platform", "win_amd64",
             "--implementation", "cp", "--python-version", "3.12", "--abi", "cp312",
             "--target", str(site_packages), "-r", str(HERE / "wheels.lock")],
            check=True,
        )
        trim_qt(site_packages)
        for development in ("bin", "pymupdf/mupdf-devel", "numpy/_core/include",
                            "numpy/f2py/tests", "numpy/ma/tests", "numpy/typing/tests",
                            "numpy/_core/tests", "numpy/lib/tests", "numpy/tests",
                            "numpy/fft/tests", "numpy/linalg/tests", "numpy/polynomial/tests",
                            "numpy/random/tests", "shapely/tests"):
            candidate = site_packages / development
            if candidate.is_dir():
                shutil.rmtree(candidate)
        shutil.copytree(PROJECT / "src/planstudio", site_packages / "planstudio",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for filename in ("start.py", "planstudio-cli.cmd", "ПУСК.md"):
            shutil.copyfile(HERE / filename, staging / filename)
        shutil.copyfile(HERE / "fonts.conf", native / "fonts.conf")
        shutil.copytree(HERE, staging / "packaging/windows",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copytree(PROJECT / "src/planstudio", staging / "src/planstudio",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for filename in ("README.md", "pyproject.toml"):
            shutil.copyfile(PROJECT / filename, staging / filename)
        shutil.copytree(PROJECT / "configs", staging / "configs")
        env = os.environ.copy()
        env["ZIG_GLOBAL_CACHE_DIR"] = str(cache / "zig-cache")
        env["ZIG_LOCAL_CACHE_DIR"] = str(Path(work) / "zig-local")
        subprocess.run([zig, "cc", "-target", "x86_64-windows-gnu", "-municode",
                        "-O2", "-s", "-Wl,--subsystem,windows", str(HERE / "launcher.c"), "-o", str(staging / "Plan Studio.exe"),
                        "-luser32"], check=True, env=env)
        created = Path(shutil.make_archive(str(Path(work) / name), "zip", work, staging.name))
        created.rename(target)
    target.with_suffix(".zip.sha256").write_text(f"{checksum(target)}  {target.name}\n", encoding="ascii")
    print(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--cache", required=True, type=Path)
    parser.add_argument("--zig", default="zig")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    args.cache.mkdir(parents=True, exist_ok=True)
    build(args.output.resolve(), args.cache.resolve(), args.zig)
