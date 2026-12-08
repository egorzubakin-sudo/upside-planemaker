"""Private process for source decoding, rendering, project IO and export."""
from functools import cache
import hashlib
from importlib.metadata import version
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
from .performance import cache_dir, measure, record
from .preview_cache import Recent, atomic_write, cache_key

with measure("worker.import.pymupdf"):
    import pymupdf as pdf
with measure("worker.import.pdf_adapter"):
    from .render import SVG, image, svg_content, vector_check, view

from .source import load, ocgs, page_at

ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")
TAG = "{" + SVG + "}"
PAINT = {TAG + name for name in ("path", "line", "rect", "polygon", "polyline", "ellipse", "circle")}
SOURCES = Recent(2)
DOCUMENTS = Recent(3, lambda pair: pair[0].__exit__(None, None, None))
STYLED = Recent(8)
MODELS = Recent(4)
PICKERS = Recent(2)
QA = Recent(8)
CONTOURS = Recent(2)
QT_CORE = None
CAIRO = None


def send(data):
    print(json.dumps(data, ensure_ascii=True), flush=True)


def points(rect):
    return [tuple(p) for p in (rect.tl, rect.tr, rect.br, rect.bl)]


def cairo_renderer():
    global CAIRO
    if CAIRO is None:
        with measure("worker.import.cairo"):
            import cairosvg

            CAIRO = cairosvg
    return CAIRO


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


def read_source(path):
    stat = Path(path).stat()
    return SOURCES.get((path, stat.st_size, stat.st_mtime_ns), lambda: load(path))


def native_document(source, hidden):
    def open_document():
        with measure("document.native_open"):
            manager = view(source, hidden)
            return manager, manager.__enter__()

    return DOCUMENTS.get((source.digest, tuple(sorted(hidden))), open_document)[1]


def import_pdf(path, page, hidden):
    with measure("document.open", page=page):
        source = read_source(path)
        key = cache_key(4, pdf.VersionBind, source.digest, page, sorted(hidden))
        # Keep the pilot's existing object IDs and format. The versioned cache
        # key also includes the page and the requested layer visibility.
        folder = cache_dir() / "documents" / key
        meta_path, base_path = folder / "info.json", folder / "base.svg"
        source_copy = cache_dir() / "sources" / (source.digest + ".pdf")
        if not source_copy.is_file():
            atomic_write(source_copy, source.data)

    if meta_path.is_file() and base_path.is_file():
        with measure("document.geometry_cache_hit", page=page):
            metadata = json.loads(meta_path.read_bytes())
        return {**metadata, "source_copy": str(source_copy), "hidden": hidden}

    doc = native_document(source, hidden)
    sheet = page_at(doc, page)
    with measure("document.geometry_extract", page=page):
        raw = svg_content(sheet, sheet.rect, points(sheet.rect))
        root = ET.fromstring(raw)
        ids = assign_ids(root)
        base = ET.tostring(root, encoding="utf-8")
    metadata = {"key": key, "base": str(base_path), "sha256": source.digest,
                "svg_sha256": hashlib.sha256(base).hexdigest(),
                "page": page, "pages": len(doc), "rect": list(sheet.rect), "objects": ids,
                "layers": ocgs(doc)}
    atomic_write(base_path, base)
    atomic_write(meta_path, json.dumps(metadata).encode())
    return {**metadata, "source_copy": str(source_copy), "hidden": hidden}


def base_model(request):
    def read():
        base = Path(request["base"]).read_bytes()
        if hashlib.sha256(base).hexdigest() != request["svg_sha256"]:
            raise ValueError("Кеш геометрии изменился. Откройте этаж повторно.")
        return base

    return MODELS.get((request["base"], request["svg_sha256"]), read)


def baseline_qa(request):
    def compare():
        from PIL import Image

        with measure("export.baseline_qa", page=request["page"]):
            source = read_source(request["source_copy"])
            page = page_at(native_document(source, request["hidden"]), request["page"])
            raster = cairo_renderer().svg2png(bytestring=base_model(request), dpi=144, background_color="white")
            return vector_check(image(page, page.rect, 144), Image.open(BytesIO(raster)).convert("RGB"))

    return QA.get(request["key"], compare)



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


def style_svg(base, design, assignments, overrides, variant, *, verify=True):
    categories = design_code(design)["categories"]
    root = ET.fromstring(base)
    original = geometry_signature(root) if verify else None
    styles = {}
    for parent in root.iter():
        if parent.tag not in {TAG + "svg", TAG + "g"}:
            continue
        for node in list(parent):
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
    if original is not None:
        expected = {key: geometry for key, geometry in original.items()
                    if styles.get(key, {}).get("visible") is not False}
        if geometry_signature(root) != expected:
            raise ValueError("Изменение нарушило исходные пути или геометрические трансформации.")
    return root


def styled_page(request, *, verify=False):
    key = cache_key(request["svg_sha256"], request["design"], request["assignments"],
                    request["overrides"], request["variant"], verify)

    def build():
        return ET.tostring(style_svg(base_model(request), request["design"], request["assignments"],
                                    request["overrides"], request["variant"], verify=verify),
                           encoding="utf-8")

    return STYLED.get(key, build)


def plan_svg(request, lot=None, *, verify=False, viewport=None):
    if lot is None and viewport is None:
        return styled_page(request, verify=verify)
    root = ET.fromstring(styled_page(request, verify=verify))
    if viewport is not None:
        x, y, right, bottom = viewport
        root.attrib.update(width=f"{right-x}pt", height=f"{bottom-y}pt",
                           viewBox=f"{x} {y} {right-x} {bottom-y}")
    if lot is not None:
        from shapely import Polygon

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


@cache
def svg_renderer_version():
    # Resolve the wheel metadata without loading the renderer on a cache hit.
    return version("CairoSVG")


def preview_identity(request, native):
    renderer = "mupdf-" + pdf.VersionBind if native else "cairosvg-" + svg_renderer_version()
    return cache_key(3, renderer, request["svg_sha256"], request["design"], request["assignments"],
                     request["overrides"], request["variant"], request.get("preview_lot"),
                     request.get("viewport"), request.get("dpi", 84),
                     request.get("layout_variant"), request.get("layout_lot"), request.get("scale"),
                     request.get("library"))


def render_preview(request):
    lot = request.get("preview_lot")
    viewport = request.get("viewport")
    dpi = request.get("dpi", 84)
    bounds = viewport or request["rect"]
    layout = request.get("layout_variant") or {}
    additions = layout.get("annotations") or layout.get("placements")
    native = lot is None and not additions and not any(request[k] for k in ("assignments", "overrides", "variant"))
    if lot is not None:
        from shapely import Polygon

        bounds = list(Polygon(lot["vertices"]).bounds)
    key = preview_identity(request, native)
    folder = cache_dir() / "previews"
    filename = folder / f"{key}.png"
    sidecar = folder / f"{key}.json"
    if filename.is_file():
        with measure("document.preview_cache_hit", page=request["page"]):
            return {"png": str(filename), "rect": bounds,
                    "variant_review": json.loads(sidecar.read_bytes()) if sidecar.is_file() else {}}
    details = {}
    with measure("document." + ("viewport_render" if viewport else "preview_render"), page=request["page"]):
        if native:
            source = read_source(request["source_copy"])
            doc = native_document(source, request["hidden"])
            sheet = page_at(doc, request["page"])
            matrix = pdf.Matrix(dpi / 72, dpi / 72)
            raster = sheet.get_pixmap(matrix=matrix, clip=pdf.Rect(bounds), annots=False)
            data = raster.tobytes("png")
        else:
            svg = plan_svg(request, lot, viewport=viewport)
            if additions:
                from .editor_variants import variant_svg

                svg, details = variant_svg(svg, request.get("layout_lot") or lot, layout,
                                           request.get("scale"), request.get("library", {}))
            data = cairo_renderer().svg2png(bytestring=svg, dpi=dpi, background_color="white")
        if details:
            atomic_write(sidecar, json.dumps(details).encode())
        atomic_write(filename, data)
        # Keep a rolling window of cache files. The newest files are always retained.
        previews = sorted(folder.glob("*.png"), key=lambda path: path.stat().st_mtime, reverse=True)
        for old in previews[256:]:
            old.unlink(missing_ok=True)
            old.with_suffix(".json").unlink(missing_ok=True)
    return {"png": str(filename), "rect": bounds, "variant_review": details}



def picking_index(request):
    def build():
        global QT_CORE
        from PySide6 import QtCore, QtSvg
        from shapely import STRtree, box

        with measure("document.spatial_index", page=request["page"]):
            QT_CORE = QtCore.QCoreApplication.instance() or QtCore.QCoreApplication([])
            renderer = QtSvg.QSvgRenderer(str(request["base"]))
            entries = []
            for key in request["objects"]:
                if renderer.elementExists(key):
                    rect = renderer.transformForElement(key).mapRect(renderer.boundsOnElement(key))
                    entries.append((key, rect.left(), rect.top(), rect.right(), rect.bottom()))
            index = STRtree([box(left-2, top-2, right+2, bottom+2)
                             for _, left, top, right, bottom in entries])
            return index, entries

    return PICKERS.get(request["key"], build)


def pick_at(request):
    from shapely import Point

    with measure("document.pick"):
        index, entries = picking_index(request)
        matches = [entries[i] for i in index.query(Point(*request["at"]))]
        return sorted(matches, key=lambda match: (match[3]-match[1]) * (match[4]-match[2]))



def pick_area(request):
    from shapely import box

    index, entries = picking_index(request)
    left, top, right, bottom = request["selection"]
    return [key for i in index.query(box(left, top, right, bottom))
            for key, x0, y0, x1, y1 in [entries[i]]
            if left <= x0 <= x1 <= right and top <= y0 <= y1 <= bottom]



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
    qa, qa_error = None, None
    with measure("export.total", jobs=count):
        if set(options["formats"]) & {"svg", "pdf"}:
            try:
                qa = baseline_qa(request)
            except Exception as error:
                qa_error = str(error)
        for number, target in enumerate(options["targets"], 1):
            lot = target["lot"]
            svg, svg_error, details = None, None, {}
            try:
                if lot and lot.get("confirmed") is not True:
                    raise ValueError("Подтвердите границу лота.")
                svg = plan_svg({**request, "variant": target["variant"]}, lot, verify=True)
                if target.get("layout_variant"):
                    from .editor_variants import variant_svg

                    svg, details = variant_svg(svg, lot, target["layout_variant"], request.get("scale"),
                                               request.get("library", {}))
            except Exception as error:
                svg_error = str(error)
            for fmt in options["formats"]:
                record = {"target": target["name"], "format": fmt,
                          "lot_id": lot.get("id") if lot else None,
                          "variant_id": (target.get("layout_variant") or {}).get("id"),
                          "variant_review": details}
                try:
                    with measure("export." + fmt, page=request["page"]):
                        if svg_error or (qa_error and fmt in {"svg", "pdf"}):
                            raise ValueError(svg_error or qa_error)
                        name = f"{options['prefix']}-{number:02d}.{fmt}"
                        if fmt == "svg":
                            data = svg
                        elif fmt == "png":
                            viewport = ET.fromstring(svg).get("viewBox").split()
                            if math.prod(float(v)*dpi/72 for v in viewport[2:]) > 20_000_000:
                                raise ValueError("PNG слишком велик. Уменьшите DPI.")
                            data = cairo_renderer().svg2png(bytestring=svg, dpi=dpi,
                                background_color=None if options["transparent"] else "white")
                        elif fmt == "pdf":
                            from PIL import Image

                            data = cairo_renderer().svg2pdf(bytestring=svg)
                            expected = Image.open(BytesIO(cairo_renderer().svg2png(
                                bytestring=svg, dpi=144, background_color="white"))).convert("RGB")
                            with pdf.open(stream=data, filetype="pdf") as doc:
                                sheet = doc[0]
                                if sheet.get_image_info():
                                    raise ValueError("PDF содержит растровые объекты.")
                                record["vector_qa"] = vector_check(expected, image(sheet, sheet.rect, 144))
                        else:
                            raise ValueError("Формат недоступен.")
                        atomic_write(run / name, data)
                        record.update(status="ok", file=name)
                except Exception as error:
                    record.update(status="error", error=str(error))
                items.append(record)
                done += 1
                send({"event": "progress", "done": done, "total": count})
    successful = sum(item["status"] == "ok" for item in items)
    status = "complete" if successful == len(items) else "partial" if successful else "failed"
    report = {"status": status,
              "publication": "internal_review_only", "base_geometry_qa": qa, "base_geometry_error": qa_error,
              "items": items, "directory": str(run)}
    (run / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def outline_source(args):
    from .contours import ContourGeometry

    source = read_source(args["source_copy"])
    page = page_at(native_document(source, args["hidden"]), args["page"])
    geometry = CONTOURS.get(args["key"], lambda: ContourGeometry(page, indexed=True))
    return source, page, geometry


def cleanup_choices(args):
    from .layers import apply_profile

    roots = [Path(__file__).resolve().parents[2]]
    bootstrap = os.environ.get("PLANSTUDIO_BOOTSTRAP")
    if bootstrap:
        roots.insert(0, Path(bootstrap).parent)
    profile = next((p for root in roots for p in (root / "configs/layer_profiles/demo_pdf.json",)
                    if p.is_file()), None)
    demo = json.loads(profile.read_bytes()) if profile else {"version": 1, "rules": []}
    normalized = {rule["name"].strip(): rule["category"] for rule in demo["rules"]}
    rules = [{**layer, "category": normalized[layer["name"].strip()],
              "visibility": "hide" if normalized[layer["name"].strip()] == "hide_candidate" else "keep"}
             for layer in args["layers"] if layer["name"].strip() in normalized]
    profile_rules = [{"xref": row["xref"], "category": row["category"], "visibility": row["visibility"]}
                     for row in rules]
    return apply_profile(args["layers"], {"version": 1, "source_sha256": args["sha256"],
                                          "label": "DEMO", "rules": profile_rules}, args["sha256"], cad=False)



def similar_objects(args):
    root = ET.fromstring(base_model(args))
    entries = {}
    fields = ("fill", "stroke", "stroke-width", "fill-rule", "opacity", "stroke-dasharray")

    def visit(parent, context=()):
        for node in parent:
            if node.tag in PAINT and node.get("id", "").startswith("psobj-"):
                shape = (node.get("d", "").rstrip().upper().endswith("Z") if node.tag == TAG + "path" else True)
                entries[node.get("id")] = (context, node.tag, shape, tuple(node.get(k) for k in fields))
            elif node.tag == TAG + "g":
                label = tuple(value for key, value in node.attrib.items() if key.endswith("}label"))
                visit(node, (*context, *label))

    visit(root)
    target = entries[args["object"]]
    return [key for key, signature in entries.items() if signature == target]


def attach_crm(args):
    from .crm import link_crm

    lot = args["lot"]
    if lot.get("confirmed") is not True:
        raise ValueError("Подтвердите границу лота перед сопоставлением.")
    manifest = json.dumps({"status": "internal_review_only",
                           "lot": {**lot, "identifier": lot["id"]},
                           "source_sha256": args["sha256"],
                           "page_1_based": args["page"]}, ensure_ascii=False).encode()
    return link_crm(load(args["path"]), manifest, sheet=args["sheet"], header_row=args["header_row"],
                    key_columns=args["key_columns"], key_values=args["key_values"], fields=args["fields"])



def dispatch(command, args):
    if command == "open":
        return import_pdf(**args)
    if command == "preview":
        return render_preview(args)
    if command == "index":
        picking_index(args)
        return {}
    if command == "pick":
        return pick_at(args)
    if command == "pick_area":
        return pick_area(args)
    if command == "export":
        return export_selection(args)
    if command == "cleanup":
        return cleanup_choices(args)
    if command == "similar":
        return similar_objects(args)
    if command == "validate_variant":
        from .editor_variants import variant_svg

        return variant_svg(b'<svg xmlns="http://www.w3.org/2000/svg"/>', args["lot"], args["variant"],
                           args["scale"], args.get("library", {}))[1]
    if command == "furniture_inspect":
        from .editor_variants import furniture_entries

        return furniture_entries(load(args["path"]))
    if command == "furniture_import":
        from .editor_variants import load_furniture_entry

        return load_furniture_entry(load(args["path"]), args["entry"])
    if command == "crm_inspect":
        from .source import inspect

        return inspect(load(args["path"]), header_row=args["header_row"])
    if command == "crm_link":
        return attach_crm(args)
    if command == "suggest":
        from .contours import suggest_page

        source, page, geometry = outline_source(args)
        return suggest_page(source.digest, page, args["hidden"], args.get("box"),
                            args.get("layer_xrefs", []), args.get("minimum_area", 100), geometry=geometry)
    if command == "validate_lot":
        from .editor_geometry import snap_point, verify_lot

        vertices = args["vertices"]
        if args.get("snap"):
            _, page, geometry = outline_source(args)
            vertices = [snap_point(page, geometry, point, 2) for point in vertices]
        return verify_lot(vertices, args["rect"], args.get("wall", "axis"))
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
    try:
        for line in sys.stdin:
            request = json.loads(line)
            try:
                result = dispatch(request["command"], request["args"])
                send({"id": request["id"], "result": result})
            except Exception as error:
                send({"id": request["id"], "error": str(error)})
    finally:
        DOCUMENTS.close()


if __name__ == "__main__":
    main()
