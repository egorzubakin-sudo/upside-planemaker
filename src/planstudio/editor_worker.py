"""Private process for source decoding, rendering, project IO and export."""
from contextlib import ExitStack
import hashlib
from io import BytesIO
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from xml.etree import ElementTree as ET

from .editor_project import check_style, design_code, read_project, write_project
from .performance import cache_dir, measure

with measure("worker.import.pymupdf"):
    import pymupdf as pdf
with measure("worker.import.render_stack"):
    import cairosvg
    from PIL import Image
    from shapely import Polygon
    from .render import SVG, image, svg_content, vector_check, view
from .source import load, ocgs, page_at

ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")
TAG = "{" + SVG + "}"
PAINT = {TAG + name for name in ("path", "line", "rect", "polygon", "polyline", "ellipse", "circle")}
DOCUMENTS = {}
FILES = {}


def send(data):
    print(json.dumps(data, ensure_ascii=True), flush=True)


def points(rect):
    return [tuple(p) for p in (rect.tl, rect.tr, rect.br, rect.bl)]


def native_reference(page):
    return image(page, page.rect, 144)


def assign_ids(root):
    result, duplicates = [], {}

    def visit(parent, context=()):
        for node in parent:
            if node.tag in PAINT and not node.get("id"):
                identity = repr((context, node.tag, sorted(node.attrib.items())))
                digest = hashlib.sha256(identity.encode()).hexdigest()[:20]
                sequence = duplicates.get(digest, 0) + 1
                duplicates[digest] = sequence
                key = f"psobj-{digest}-{sequence}"
                node.set("id", key)
                result.append(key)
            elif node.tag == TAG + "g":
                identity = tuple(sorted((key, value) for key, value in node.attrib.items()
                                        if key in {"transform", "opacity"} or key.endswith("}label")))
                visit(node, (*context, identity))

    visit(root)
    return result


def import_pdf(path, page, hidden):
    with measure("document.open", page=page):
        if path not in DOCUMENTS:
            DOCUMENTS.clear()
            DOCUMENTS[path] = load(path)
        source = DOCUMENTS[path]
        key = hashlib.sha256(json.dumps(
            [4, pdf.VersionBind, source.digest, page, sorted(hidden)]).encode()).hexdigest()
        source_folder = cache_dir() / "sources"
        source_folder.mkdir(parents=True, exist_ok=True)
        source_copy = source_folder / (source.digest + ".pdf")
        if not source_copy.is_file():
            source_copy.write_bytes(source.data)
        folder = cache_dir() / "documents" / key
        meta_path, base_path = folder / "info.json", folder / "base.svg"
    if meta_path.is_file() and base_path.is_file():
        with measure("document.geometry_cache_hit", page=page):
            metadata = json.loads(meta_path.read_bytes())
        if metadata["svg_sha256"] == hashlib.sha256(base_path.read_bytes()).hexdigest():
            return {**metadata, "source_copy": str(source_copy)}
    with ExitStack() as stack:
        with measure("document.native_open", page=page):
            doc = stack.enter_context(view(source, hidden))
            sheet = page_at(doc, page)
        with measure("document.geometry_extract", page=page):
            raw = svg_content(sheet, sheet.rect, points(sheet.rect))
            root = ET.fromstring(raw)
            ids = assign_ids(root)
            base = ET.tostring(root, encoding="utf-8")
        with measure("document.first_render", page=page):
            raster = cairosvg.svg2png(bytestring=base, dpi=144, background_color="white")
            reference = native_reference(sheet)
            qa = vector_check(reference, Image.open(BytesIO(raster)).convert("RGB"))
        folder.mkdir(parents=True, exist_ok=True)
        base_path.write_bytes(base)
        metadata = {"key": key, "base": str(base_path), "sha256": source.digest,
                    "svg_sha256": hashlib.sha256(base).hexdigest(),
                    "page": page, "pages": len(doc), "rect": list(sheet.rect), "objects": ids,
                    "layers": ocgs(doc), "geometry_qa": qa}
        meta_path.write_text(json.dumps(metadata), encoding="utf-8")
        return {**metadata, "source_copy": str(source_copy)}


def geometry_signature(root):
    fields = {"d", "points", "x", "y", "x1", "x2", "y1", "y2", "width", "height",
              "cx", "cy", "r", "rx", "ry", "transform", "clip-path"}
    result = {}

    def visit(parent, context=()):
        for node in parent:
            key = node.get("id", "")
            if node.tag in PAINT and key.startswith("psobj-"):
                result[key] = (context, node.tag, tuple(sorted((k, v) for k, v in node.attrib.items() if k in fields)))
            elif node.tag == TAG + "g":
                inherited = tuple((k, node.get(k)) for k in ("transform", "clip-path") if node.get(k))
                visit(node, (*context, *inherited))

    visit(root)
    return result


def style_svg(base, design, assignments, overrides, variant):
    categories = design_code(design)["categories"]
    root = ET.fromstring(base)
    original = geometry_signature(root)
    styles = {}
    for parent in root.iter():
        if parent.tag not in {TAG + "svg", TAG + "g"}:
            continue
        for node in parent:
            key = node.get("id", "")
            if node.tag not in PAINT or not key.startswith("psobj-"):
                continue
            style = {**categories.get(assignments.get(key), {}),
                     **check_style(overrides.get(key, {})), **check_style(variant.get(key, {}))}
            styles[key] = style
            for prop, attribute in (("stroke", "stroke"), ("fill", "fill"),
                                    ("width", "stroke-width"), ("opacity", "opacity")):
                if prop in style:
                    node.set(attribute, str(style[prop]))
            if style.get("visible") is False:
                parent.remove(node)
    # Reordering uses the source paint order to break ties. Keep clipping and
    # transforms attached by carrying their ancestor groups with each object.
    if any(style.get("order", 0) for style in styles.values()):
        ordered = []
        root_defs = []

        def pull(group, ancestors):
            for node in group:
                if node.tag == TAG + "defs":
                    # MuPDF uses document-wide IDs even when its defs sit
                    # inside the wrapper used for the application's page clip.
                    root_defs.append(node)
                elif node.tag == TAG + "g":
                    if any(attr in node.attrib for attr in ("opacity", "mask", "filter", "style")):
                        raise ValueError("Группа со смешиванием должна сохранять исходный порядок.")
                    pull(node, [*ancestors, node.attrib])
                else:
                    order = styles.get(node.get("id"), {}).get("order", 0)
                    for attributes in reversed(ancestors):
                        shell = ET.Element(TAG + "g", {key: value for key, value in attributes.items() if key != "id"})
                        shell.append(node)
                        node = shell
                    ordered.append((order, node))

        pull(root, [])
        root[:] = [*root_defs, *(node for _, node in sorted(ordered, key=lambda pair: pair[0]))]
    expected = {key: geometry for key, geometry in original.items()
                if styles.get(key, {}).get("visible") is not False}
    if geometry_signature(root) != expected:
        raise ValueError("Изменение нарушило исходные пути или геометрические трансформации.")
    return root


def plan_svg(request, lot=None):
    base = Path(request["base"]).read_bytes()
    if hashlib.sha256(base).hexdigest() != request["svg_sha256"]:
        raise ValueError("Кеш геометрии изменился. Откройте этаж повторно.")
    root = style_svg(base, request["design"], request["assignments"], request["overrides"], request["variant"])
    if lot is not None:
        shape = Polygon(lot["vertices"])
        if not shape.is_valid or shape.area <= 0:
            raise ValueError("Контур лота должен быть замкнутым простым многоугольником.")
        x, y, right, bottom = shape.bounds
        if not Polygon(points(pdf.Rect(request["rect"]))).covers(shape):
            raise ValueError("Контур выходит за пределы листа.")
        root.attrib.update(width=f"{right-x}pt", height=f"{bottom-y}pt",
                           viewBox=f"{x} {y} {right-x} {bottom-y}")
        defs = ET.SubElement(root, TAG + "defs")
        clipping = ET.SubElement(defs, TAG + "clipPath", {"id": "ps-lot-boundary"})
        ET.SubElement(clipping, TAG + "polygon", {"points": " ".join(
            f"{x},{y}" for x, y in lot["vertices"])})
        group = ET.Element(TAG + "g", {"clip-path": "url(#ps-lot-boundary)"})
        for child in list(root):
            if child.tag != TAG + "defs":
                root.remove(child)
                group.append(child)
        root.append(group)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def render_preview(request):
    with measure("document.repeat_render", page=request["page"]):
        styled = plan_svg(request, request.get("preview_lot"))
        key = hashlib.sha256(styled).hexdigest()
        filename = cache_dir() / f"preview-{os.getpid()}.png"
        svg_path = cache_dir() / f"preview-{os.getpid()}.svg"
        if FILES.get("preview_key") != key or not filename.is_file():
            filename.write_bytes(cairosvg.svg2png(bytestring=styled, dpi=120, background_color="white"))
            svg_path.write_bytes(styled)
            FILES["preview_key"] = key
    return {"png": str(filename), "svg": str(svg_path)}


def export_selection(request):
    options = request["options"]
    folder = Path(options["directory"])
    if not folder.is_dir():
        raise ValueError("Выберите существующую папку экспорта.")
    if not re.fullmatch(r"[\w .-]{1,70}", options["prefix"]) or options["prefix"] in {".", ".."}:
        raise ValueError("Недопустимый префикс имени файла.")
    dpi = options["dpi"]
    if type(dpi) is not int or not 36 <= dpi <= 600:
        raise ValueError("Разрешение PNG должно быть в диапазоне 36–600 DPI.")
    items, done = [], 0
    count = len(options["targets"]) * len(options["formats"])
    if not count:
        raise ValueError("Выберите лот или этаж и хотя бы один формат.")
    run = folder / f"{options['prefix']}-{time.time_ns()}"
    run.mkdir()
    with measure("export.total", jobs=count):
        for number, target in enumerate(options["targets"], 1):
            lot = target["lot"]
            for fmt in options["formats"]:
                record = {"target": target["name"], "format": fmt}
                try:
                    with measure("export." + fmt, page=request["page"]):
                        if lot and lot.get("confirmed") is not True:
                            raise ValueError("Подтвердите границу лота.")
                        svg = plan_svg({**request, "variant": target["variant"]}, lot)
                        name = f"{options['prefix']}-{number:02d}.{fmt}"
                        if fmt == "svg":
                            data = svg
                        elif fmt == "png":
                            viewport = ET.fromstring(svg).get("viewBox").split()
                            if math.prod(float(v)*dpi/72 for v in viewport[2:]) > 20_000_000:
                                raise ValueError("PNG слишком велик. Уменьшите DPI.")
                            data = cairosvg.svg2png(bytestring=svg, dpi=dpi,
                                background_color=None if options["transparent"] else "white")
                        elif fmt == "pdf":
                            data = cairosvg.svg2pdf(bytestring=svg)
                            expected = Image.open(BytesIO(cairosvg.svg2png(
                                bytestring=svg, dpi=144, background_color="white"))).convert("RGB")
                            with pdf.open(stream=data, filetype="pdf") as doc:
                                sheet = doc[0]
                                if sheet.get_image_info():
                                    raise ValueError("PDF содержит растровые объекты.")
                                record["vector_qa"] = vector_check(expected, image(sheet, sheet.rect, 144))
                        else:
                            raise ValueError("Формат недоступен.")
                        (run / name).write_bytes(data)
                        record.update(status="ok", file=name)
                except Exception as error:
                    record.update(status="error", error=str(error))
                items.append(record)
                done += 1
                send({"event": "progress", "done": done, "total": count})
    successful = sum(item["status"] == "ok" for item in items)
    status = "complete" if successful == len(items) else "partial" if successful else "failed"
    report = {"status": status,
              "publication": "internal_review_only", "base_geometry_qa": request["geometry_qa"],
              "items": items, "directory": str(run)}
    (run / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def dispatch(command, args):
    if command == "open":
        return import_pdf(**args)
    if command == "preview":
        return render_preview(args)
    if command == "export":
        return export_selection(args)
    if command == "validate_lot":
        shape = Polygon(args["vertices"])
        if not shape.is_valid or shape.area <= 0 or not Polygon(points(pdf.Rect(args["rect"]))).covers(shape):
            raise ValueError("Контур должен быть простым многоугольником внутри листа.")
        return {}
    if command == "save":
        write_project(args["path"], args["model"], Path(args["source"]).read_bytes(),
                      {key: Path(path).read_bytes() for key, path in args["geometry"].items()})
        return {}
    if command == "load_project":
        model, source, geometry = read_project(args["path"])
        folder = cache_dir() / "sources"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (model["source"]["sha256"] + ".pdf")
        path.write_bytes(source)
        assets = folder / (model["source"]["sha256"] + "-project")
        assets.mkdir(exist_ok=True)
        for key, svg in geometry.items():
            (assets / (key + ".svg")).write_bytes(svg)
        return {"source": str(path), "model": model,
                "geometry": {key: str(assets / (key + ".svg")) for key in geometry}}
    raise ValueError("Неизвестная операция.")


def main():
    for line in sys.stdin:
        request = json.loads(line)
        try:
            result = dispatch(request["command"], request["args"])
            send({"id": request["id"], "result": result})
        except Exception as error:
            send({"id": request["id"], "error": str(error)})


if __name__ == "__main__":
    main()
