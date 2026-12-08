"""Versioned project bundles and portable design-code definitions."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile

FORMAT = "upside-plan-studio"
DESIGN = "upside-design-code"
MAX_PDF = 192 * 1024**2
MAX_GEOMETRY = 96 * 1024**2
STYLE_KEYS = {"stroke", "fill", "opacity", "width", "visible", "order"}


def default_design():
    return {"format": DESIGN, "version": 1, "label": "DEMO • маркетинг", "categories": {
        "Стены": {"fill": "#405160"}, "Колонны": {"fill": "#526779"},
        "Перегородки": {"stroke": "#8292a2"}, "Окна": {"stroke": "#7299c0"},
        "Двери": {"stroke": "#55728e"}, "Офисы": {"fill": "#dfeaf5"},
        "Ритейл": {"fill": "#e7e5f1"}, "МОП": {"fill": "#e6e9ed"},
        "Технические помещения": {}, "Мебель": {"stroke": "#607e96"},
        "Инженерные обозначения": {}, "Технические": {"visible": False},
        "Подписи": {}, "Неизвестные": {},
    }}


def design_code(value):
    if (value.get("format") != DESIGN or value.get("version") != 1
            or not isinstance(value.get("categories"), dict) or len(value["categories"]) > 256):
        raise ValueError("Неподдерживаемый формат дизайн-кода.")
    for name, rules in value["categories"].items():
        if not name.strip():
            raise ValueError("У категории должно быть имя.")
        check_style(rules)
    return value


def check_style(style):
    if not isinstance(style, dict) or style.keys() - STYLE_KEYS:
        raise ValueError("Неизвестный параметр стиля.")
    for key, value in style.items():
        if key in {"stroke", "fill"}:
            valid = isinstance(value, str) and bool(re.fullmatch(r"#[a-fA-F0-9]{6}|none", value))
        elif key == "visible":
            valid = type(value) is bool
        elif key == "order":
            valid = type(value) is int and -1000 <= value <= 1000
        else:
            valid = (type(value) in (int, float) and math.isfinite(value)
                     and 0 <= value <= (1 if key == "opacity" else 100))
        if not valid:
            raise ValueError(f"Недопустимое значение {key}.")
    return style


def new_project(name, digest):
    return {"format": FORMAT, "version": 2, "source": {"name": name, "sha256": digest},
            "design_code": default_design(), "building": {"id": "building-1", "name": "", "floors": {}},
            "active_page": 1}


def migrate(model):
    if model.get("format") != FORMAT or model.get("version") not in {1, 2}:
        raise ValueError("Неподдерживаемая версия проекта.")
    if model["version"] == 1:
        model["building"] = {"id": "building-1", "name": "", "floors": model.pop("floors")}
        model["version"] = 2
        for data in model["building"]["floors"].values():
            for index, lot in enumerate(data["lots"], 1):
                lot.update(id=f"lot-{index}", crm=None, variants=[], exports=[])
    return model


def floor(project, page):
    return project["building"]["floors"].setdefault(str(page), {"name": f"Лист {page}",
        "source_page": page, "hidden": [], "assignments": {}, "overrides": {}, "lots": [],
        "scale_mm_per_pt": None, "variants": [{"id": "base", "name": "План", "overrides": {}}],
        "exports": []})


def make_variants():
    return [{"id": key, "kind": key, "name": title, "overrides": {}}
            for key, title in (("A", "A · Пустая"), ("B", "B · Размеры"),
                               ("V1", "C · Мебель V1"), ("V2", "D · Мебель V2"))]


def make_lot(id, name, vertices, *, wall="axis", area_pt2=None):
    return {"id": id, "name": name, "vertices": vertices, "confirmed": True,
            "wall": wall, "area_pt2": area_pt2, "crm": None, "variants": make_variants(), "exports": []}


def write_project(path, model, source, geometry):
    if hashlib.sha256(source).hexdigest() != model["source"]["sha256"]:
        raise ValueError("Исходный PDF не совпадает с ревизией проекта.")
    design_code(model["design_code"])
    path = Path(path)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
    try:
        with ZipFile(pending, "w", ZIP_DEFLATED) as package:
            package.writestr("project.json", json.dumps(model, ensure_ascii=False))
            package.writestr("source.pdf", source)
            for key, svg in geometry.items():
                if not re.fullmatch(r"[a-f0-9]{64}", key) or len(svg) > MAX_GEOMETRY:
                    raise ValueError("Некорректный кеш геометрии.")
                package.writestr(f"geometry/{key}.svg", svg)
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def read_project(path):
    with ZipFile(path) as package:
        members = package.infolist()
        names = {entry.filename for entry in members}
        if (len(members) != len(names) or len(names) > 102
                or not {"project.json", "source.pdf"} <= names):
            raise ValueError("Повреждённый или неподдерживаемый проект.")
        for entry in members:
            name = entry.filename
            limit = (MAX_PDF if name == "source.pdf" else 8 * 1024**2 if name == "project.json"
                     else MAX_GEOMETRY if re.fullmatch(r"geometry/[a-f0-9]{64}\.svg", name) else 0)
            if not limit or entry.file_size > limit:
                raise ValueError("Недопустимый файл в проекте.")
        if sum(entry.file_size for entry in members) > 512 * 1024**2:
            raise ValueError("Проект превышает допустимый объём.")
        model = json.loads(package.read("project.json"))
        source = package.read("source.pdf")
        geometry = {Path(name).stem: package.read(name) for name in names if name.startswith("geometry/")}
    model = migrate(model)
    if model["source"]["sha256"] != hashlib.sha256(source).hexdigest():
        raise ValueError("Исходный PDF в проекте изменён.")
    design_code(model["design_code"])
    return model, source, geometry
