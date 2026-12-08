"""Reversible PDF visibility and checked internal vector exports."""
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
from io import BytesIO
import json
import math
from pathlib import Path
from xml.etree import ElementTree as ET

import pymupdf as pdf

from .source import ocgs, page_at

SVG = "http://www.w3.org/2000/svg"
ET.register_namespace("", SVG)
MAX_PIXELS = 20_000_000


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@contextmanager
def view(source, hidden=()):
    with source.pdf() as original:
        layers = {item["xref"]: item for item in ocgs(original)}
        counts = Counter(item["name"] for item in layers.values())
        if not hidden and all(count == 1 for count in counts.values()):
            yield original
            return
        if not set(hidden) <= layers.keys():
            raise ValueError("An OCG xref does not belong to this source")
        if any(layers[x]["name"] == "0" for x in hidden):
            raise ValueError("Mixed layer 0 requires entity-level review")
        # MuPDF 1.26 resolves visibility incorrectly for some duplicate names.
        # Disambiguate only the in-memory rendering copy, preserving xrefs.
        used = set(counts)
        for xref, layer in layers.items():
            name = layer["name"]
            if counts[name] > 1:
                alias = f"{name} [OCG {xref}]"
                while alias in used:
                    alias += "_"
                used.add(alias)
                original.xref_set_key(xref, "Name", pdf.get_pdf_str(alias))
        off = [x for x, layer in layers.items() if not layer["default_on"] or x in hidden]
        original.set_layer(-1, basestate="ON", on=[x for x in layers if x not in off], off=off)
        # PDF viewer auto-state rules could otherwise override explicit visibility.
        original.xref_set_key(original.pdf_catalog(), "OCProperties/D/AS", "null")
        with pdf.open(stream=original.tobytes(), filetype="pdf") as reopened:
            reopened.planstudio_layer_names = {x: layer["name"] for x, layer in layers.items()}
            observed = {x: bool(item["on"]) for x, item in reopened.get_ocgs().items()}
            if observed != {x: x not in off for x in layers}:
                raise ValueError("Requested OCG visibility could not be verified")
            yield reopened


def region(page, box):
    rect = page.rect if box is None else pdf.Rect(box)
    if (not all(math.isfinite(value) for value in rect) or rect.is_empty
            or not page.rect.contains(rect)):
        raise ValueError("Plan region must be a nonempty rectangle inside the displayed page")
    return rect


def image(page, rect, dpi=96, alpha=False):
    from PIL import Image

    if not math.isfinite(dpi) or dpi <= 0 or dpi > 1200:
        raise ValueError("DPI must be in (0, 1200]")
    scale = dpi / 72
    if (rect.width * scale + 2) * (rect.height * scale + 2) > MAX_PIXELS:
        raise ValueError("Requested rendering exceeds the pixel budget")
    pix = page.get_pixmap(matrix=pdf.Matrix(scale, scale), clip=rect, alpha=alpha, annots=False)
    return Image.open(BytesIO(pix.tobytes("png"))).copy()


def checkpoints(page, excluded_names):
    counts, hashes = {}, {}
    for path in page.get_drawings():
        layer = path.get("layer") or "<unnamed>"
        if layer in excluded_names:
            continue
        counts[layer] = counts.get(layer, 0) + 1
        digest = hashes.setdefault(layer, sha256())
        digest.update(repr((path["type"], path["rect"], path["items"], path.get("closePath"))).encode())
    return {layer: {"paths": counts[layer], "geometry_sha256": digest.hexdigest()}
            for layer, digest in hashes.items()}


def preview(source, number, hidden, box, output, dpi):
    from PIL import ImageChops

    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    with view(source) as original, view(source, hidden) as changed:
        before, after = page_at(original, number), page_at(changed, number)
        rect = region(before, box)
        excluded = {item["name"] for xref, item in original.get_ocgs().items() if xref in hidden}
        original_checks = checkpoints(before, excluded)
        visible_checks = checkpoints(after, excluded)
        first, second = image(before, rect, dpi), image(after, rect, dpi)
        diff = ImageChops.difference(first, second)
        first.save(output / "before.png")
        second.save(output / "after.png")
        diff.save(output / "diff.png")
        result = {"source_sha256": source.digest, "page": number, "region_pt": list(rect),
                  "rotation_matrix": list(before.rotation_matrix), "hidden_xrefs": list(hidden),
                  "excluded_checkpoint_names": sorted(excluded),
                  "retained_geometry_matches": original_checks == visible_checks,
                  "before_checkpoints": original_checks, "after_checkpoints": visible_checks,
                  "pixel_difference_bbox": diff.getbbox(), "visible_ocgs": ocgs(changed)}
        write_json(output / "preview.json", result)
        return result


@dataclass(frozen=True)
class Lot:
    identifier: str
    polygon: tuple[tuple[float, float], ...]
    mm_per_pt: float
    wall: str

    def validate(self, rect):
        from shapely.geometry import Polygon

        if not self.identifier.strip() or self.wall not in {"inner", "axis", "outer"}:
            raise ValueError("Lot requires an identifier and a wall inclusion rule")
        if not math.isfinite(self.mm_per_pt) or self.mm_per_pt <= 0:
            raise ValueError("Lot requires a confirmed positive scale in building mm per point")
        if (len(self.polygon) < 3 or len(self.polygon) > 1024
                or any(not math.isfinite(x) or not math.isfinite(y)
                       or not rect.contains(pdf.Point(x, y)) for x, y in self.polygon)):
            raise ValueError("Lot vertices must be finite and inside the plan region")
        shape = Polygon(self.polygon)
        if not shape.is_valid or shape.area <= 0:
            raise ValueError("Lot boundary must be a simple polygon with positive area")
        return pdf.Rect(shape.bounds)


def snap(page, points, tolerance):
    if not math.isfinite(tolerance) or tolerance < 0:
        raise ValueError("Snap tolerance must be finite and nonnegative")
    if tolerance == 0:
        return tuple(points)
    from shapely import Point, STRtree

    endpoints = set()
    for path in page.get_drawings():
        for item in path["items"]:
            kind = item[0]
            if kind in {"l", "c"}:
                candidates = [item[1], item[-1]]
            elif kind == "re":
                r = item[1]
                candidates = [r.tl, r.tr, r.bl, r.br]
            elif kind == "qu":
                candidates = list(item[1])
            else:
                continue
            endpoints.update(tuple(pdf.Point(point) * page.rotation_matrix) for point in candidates)
    if not endpoints:
        return tuple(points)
    ordered = sorted(endpoints)
    tree = STRtree([Point(point) for point in ordered])
    snapped = []
    for point in points:
        geometry = Point(point)
        indices = tree.query(geometry.buffer(tolerance))
        nearby = [ordered[i] for i in indices if math.dist(point, ordered[i]) <= tolerance]
        snapped.append(min(nearby, key=lambda p: (math.dist(point, p), p), default=point))
    return tuple(snapped)


def svg_content(page, rect, polygon):
    tag = lambda name: f"{{{SVG}}}{name}"
    original = ET.fromstring(page.get_svg_image(text_as_path=True))
    supported = {"svg", "defs", "g", "path", "use", "symbol", "clipPath",
                 "rect", "circle", "ellipse", "line", "polygon", "polyline"}
    for node in original.iter():
        kind = node.tag.rsplit("}", 1)[-1]
        if node.tag != tag(kind) or kind not in supported:
            raise ValueError(f"Vector export rejected: source has raster or unsupported content ({kind})")
        for key, value in node.attrib.items():
            if key.rsplit("}", 1)[-1] == "href" and not value.startswith("#"):
                raise ValueError("Vector export rejected: external SVG reference")
    root = ET.Element(tag("svg"), {
        "width": f"{rect.width}pt", "height": f"{rect.height}pt",
        "viewBox": " ".join(map(str, (rect.x0, rect.y0, rect.width, rect.height))),
        "overflow": "hidden",
    })
    clip_id = "planstudio-boundary"
    ids = {node.get("id") for node in original.iter()}
    while clip_id in ids:
        clip_id += "-clip"
    defs = ET.SubElement(root, tag("defs"))
    clip = ET.SubElement(defs, tag("clipPath"), id=clip_id, clipPathUnits="userSpaceOnUse")
    ET.SubElement(clip, tag("polygon"), points=" ".join(f"{x},{y}" for x, y in polygon))
    group = ET.SubElement(root, tag("g"), {"clip-path": f"url(#{clip_id})"})
    group.extend(original)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def masked_image(page, rect, polygon, dpi, alpha):
    from PIL import Image, ImageDraw

    rendered = image(page, rect, dpi, alpha=True)
    scale = dpi / 72
    left, top = math.floor(rect.x0 * scale), math.floor(rect.y0 * scale)
    mask = Image.new("L", rendered.size)
    ImageDraw.Draw(mask).polygon([(x * scale - left, y * scale - top) for x, y in polygon], fill=255)
    clipped = Image.new("RGBA", rendered.size)
    clipped.paste(rendered, mask=mask)
    if alpha:
        return clipped
    white = Image.new("RGB", clipped.size, "white")
    white.paste(clipped, mask=clipped.getchannel("A"))
    return white


def vector_check(reference, rendered, *, max_mean=6.0, max_tile_mean=24.0):
    from PIL import Image, ImageChops, ImageStat

    # Renderer antialiasing and fractional crop origin can differ by one pixel.
    # This gate measures appearance, not an engineering tolerance in building mm.
    if any(abs(a - b) > 2 for a, b in zip(rendered.size, reference.size)):
        raise ValueError("Vector export rejected: unexpected raster dimensions")
    # Both renderers use the same physical scale. Match their pixel origins
    # without stretching thin strokes when a fractional extent rounds up/down.
    aligned = Image.new("RGB", reference.size, "white")
    aligned.paste(rendered, (0, 0))
    diff = ImageChops.difference(reference, aligned)
    mean = max(ImageStat.Stat(diff).mean)
    width, height = diff.size
    tile_mean = max(
        max(ImageStat.Stat(diff.crop((x, y, min(x + 64, width), min(y + 64, height)))).mean)
        for x in range(0, width, 64) for y in range(0, height, 64)
    )
    if mean > max_mean or tile_mean > max_tile_mean or (
            reference.getextrema() != ((255, 255),) * 3 and rendered.getextrema() == ((255, 255),) * 3):
        raise ValueError(f"Vector export rejected: appearance differs (mean {mean:.2f}, tile {tile_mean:.2f})")
    return {"max_channel_mean": mean, "max_tile_channel_mean": tile_mean,
            "max_mean_limit": max_mean, "max_tile_mean_limit": max_tile_mean}


def export(source, number, hidden, box, lot, output, formats, dpi, alpha, snap_pt=0,
           max_mean=6.0, max_tile_mean=24.0):
    output = Path(output)
    with view(source, hidden) as doc:
        page = page_at(doc, number)
        plan = region(page, box)
        if lot is not None:
            lot = Lot(lot.identifier, snap(page, lot.polygon, snap_pt), lot.mm_per_pt, lot.wall)
            rect = lot.validate(plan)
            polygon = lot.polygon
        else:
            rect = plan
            polygon = tuple(tuple(p) for p in (rect.tl, rect.tr, rect.br, rect.bl))
        payloads = {}
        checks = {}
        svg_checks = {}
        if "png" in formats:
            png = masked_image(page, rect, polygon, dpi, alpha)
            data = BytesIO()
            png.save(data, format="PNG", dpi=(dpi, dpi))
            payloads["png"] = data.getvalue()
        if {"svg", "pdf"} & set(formats):
            import cairosvg
            from PIL import Image

            svg = svg_content(page, rect, polygon)
            reference = masked_image(page, rect, polygon, 144, False)
            if "svg" in formats:
                rendered = cairosvg.svg2png(bytestring=svg, dpi=144, background_color="white")
                with Image.open(BytesIO(rendered)) as actual:
                    svg_checks = vector_check(reference, actual.convert("RGB"),
                                              max_mean=max_mean, max_tile_mean=max_tile_mean)
                payloads["svg"] = svg
            if "pdf" in formats:
                vector = cairosvg.svg2pdf(bytestring=svg)
                with pdf.open(stream=vector, filetype="pdf") as converted:
                    if converted[0].get_images(full=True) or converted[0].get_image_info():
                        raise ValueError("Vector export rejected: image objects in PDF")
                    actual = image(converted[0], converted[0].rect, 144)
                    checks = vector_check(reference, actual, max_mean=max_mean, max_tile_mean=max_tile_mean)
                payloads["pdf"] = vector
        # A fresh directory avoids stale exports being mistaken for a passed run.
        output.mkdir(parents=True, exist_ok=False)
        for kind, data in payloads.items():
            (output / f"plan.{kind}").write_bytes(data)
        write_json(output / "manifest.json", {
            "status": "internal_review_only", "source": source.name, "source_sha256": source.digest,
            "page_1_based": number, "region_pt": list(plan), "export_bounds_pt": list(rect),
            "rotation_matrix": list(page.rotation_matrix),
            "source_to_page_matrix": list(page.transformation_matrix),
            "hidden_xrefs": list(hidden), "lot": asdict(lot) if lot else None,
            "clip_polygon_display_pt": polygon, "snap_tolerance_pt": snap_pt, "dpi": dpi,
            "formats": sorted(payloads), "vector_appearance_check_144dpi": checks, "svg_appearance_check_144dpi": svg_checks,
            "warnings": ["Review only. Clipped vector files may retain extractable content outside the boundary.",
                         "Source revision, commercial labels and engineering tolerances require review."],
        })
