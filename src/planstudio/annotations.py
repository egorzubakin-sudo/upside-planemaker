"""Editable metric and manually confirmed overlays in display PDF points."""
from hashlib import sha256
import json
import math
from xml.etree import ElementTree as ET

from shapely import LineString, Point, Polygon

from .render import SVG


def number(value, name):
    if type(value) not in {int, float} or not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    return float(value)


def point(value):
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise ValueError("A point requires two coordinates")
    return tuple(number(coordinate, "Coordinate") for coordinate in value)


def approved(item, label):
    if item.get("confirmed") is not True:
        raise ValueError(f"{label} requires explicit confirmation")


def ceiling_value(spec, lot_manifest, crm_data, previous_manifest):
    link = json.loads(crm_data)
    previous = json.loads(previous_manifest)
    field = spec["field"]
    if (link.get("status") != "confirmed_link_internal_review_only"
            or link.get("lot_manifest_sha256") != sha256(previous_manifest).hexdigest()
            or link.get("lot_id") != lot_manifest["lot"]["identifier"]
            or link.get("plan_source_sha256") != lot_manifest["source_sha256"]
            or link.get("plan_page_1_based") != lot_manifest["page_1_based"]
            or any(previous.get(key) != lot_manifest[key] for key in
                   ("source_sha256", "page_1_based", "hidden_xrefs", "lot"))):
        raise ValueError("Ceiling requires a confirmed CRM link to the same source, page and lot geometry")
    if spec["unit"] not in {"mm", "m"}:
        raise ValueError("Select ceiling field units mm or m explicitly")
    value = number(link["crm"]["fields"].get(field), "CRM ceiling field")
    mm = number(value * (1000 if spec["unit"] == "m" else 1), "Ceiling in mm")
    if mm <= 0:
        raise ValueError("Ceiling must be positive")
    return {"field": field, "value": value, "unit": spec["unit"], "mm": mm,
            "crm_source_sha256": link["crm"]["source_sha256"], "crm_row": link["crm"]["row"]}


def build_overlay(spec, manifest, *, ceiling=None):
    lot = manifest["lot"]
    vertices = [point(value) for value in lot["polygon"]]
    boundary = Polygon(vertices)
    x0, y0, x1, y1 = manifest["export_bounds_pt"]
    scale = lot["mm_per_pt"]
    layer = ET.Element(f"{{{SVG}}}g", {"data-planstudio": "editable-overlay"})
    records = {"dimensions": [], "symbols": [], "ceiling": ceiling}

    def tag(kind, **attrs):
        return ET.SubElement(layer, f"{{{SVG}}}{kind}", {key: str(value) for key, value in attrs.items()})

    def line(a, b, color="#155b80", width=0.75):
        tag("line", x1=a[0], y1=a[1], x2=b[0], y2=b[1], stroke=color,
            **{"stroke-width": width})

    def label(at, text):
        x = max(x0 + 1, min(x1 - 1, at[0]))
        y = max(y0 + 7, min(y1 - 1, at[1]))
        left = x < (x0 + x1) / 2
        tag("text", x=x, y=y, fill="#103f58", **{"font-size": 7, "font-family": "sans-serif",
                                                "text-anchor": "start" if left else "end"}).text = text

    def inside(value):
        at = point(value)
        if not boundary.covers(Point(at)):
            raise ValueError("Annotation anchor must be inside the confirmed lot")
        return at

    grid = spec.get("grid")
    if grid is not None:
        origin_x, origin_y = inside(grid["origin"])
        step = 1000 / scale
        if not math.isfinite(step) or step <= 0 or (x1 - x0 + y1 - y0) / step > 400:
            raise ValueError("Metric grid exceeds line budget")
        ix = math.ceil((x0 - origin_x) / step)
        iy = math.ceil((y0 - origin_y) / step)
        for index in range(ix, math.floor((x1 - origin_x) / step) + 1):
            x = origin_x + index * step
            line((x, y0), (x, y1), "#c0d8e4", 0.35)
        for index in range(iy, math.floor((y1 - origin_y) / step) + 1):
            y = origin_y + index * step
            line((x0, y), (x1, y), "#c0d8e4", 0.35)
        records["grid"] = {"origin": [origin_x, origin_y], "step_mm": 1000, "step_pt": step}

    for dimension in spec.get("dimensions", []):
        approved(dimension, "Dimension")
        if ("edge" in dimension) == ("points" in dimension):
            raise ValueError("A dimension requires either an edge or two points")
        if "edge" in dimension:
            edge = dimension["edge"]
            if type(edge) is not int or not 1 <= edge <= len(vertices):
                raise ValueError("Dimension edge must be a one-based boundary edge index")
            a, b = vertices[edge - 1], vertices[edge % len(vertices)]
        else:
            a, b = (inside(value) for value in dimension["points"])
            if not boundary.covers(LineString((a, b))):
                raise ValueError("Dimension between points crosses outside the confirmed lot")
        length = math.dist(a, b)
        if length == 0:
            raise ValueError("Dimension endpoints must be distinct")
        mm = number(length * scale, "Dimension in mm")
        offset = number(dimension.get("offset_pt", 0), "Dimension offset")
        nx, ny = -(b[1] - a[1]) / length, (b[0] - a[0]) / length
        start = (a[0] + nx * offset, a[1] + ny * offset)
        end = (b[0] + nx * offset, b[1] + ny * offset)
        if not all(x0 <= x <= x1 and y0 <= y <= y1 for x, y in (start, end)):
            raise ValueError("Offset dimension lies outside the export bounds")
        line(a, start)
        line(b, end)
        line(start, end)
        for x, y in (start, end):
            line((x - nx * 2, y - ny * 2), (x + nx * 2, y + ny * 2))
        label(((start[0] + end[0]) / 2, (start[1] + end[1]) / 2 - 3), f"{mm:.0f} mm")
        records["dimensions"].append({
            "edge" if "edge" in dimension else "points": dimension.get("edge", [a, b]),
            "confirmed": True, "offset_pt": offset, "resolved_points": [a, b], "length_mm": mm,
        })

    if spec.get("ruler") is True:
        candidates = [mm for mm in (1000, 500, 100, 50, 10) if mm / scale <= (x1 - x0) - 6]
        if not candidates or y1 - y0 < 10:
            raise ValueError("Export bounds are too small for a ruler")
        mm = candidates[0]
        a = (x0 + 3, y1 - 3)
        b = (a[0] + mm / scale, a[1])
        line(a, b)
        for x, y in (a, b):
            line((x, y - 2), (x, y + 2))
        label((a[0], a[1] - 3), f"{mm} mm")
        records["ruler"] = {"length_mm": mm, "endpoints": [a, b]}

    for symbol in spec.get("symbols", []):
        approved(symbol, "Engineering symbol")
        symbols = {"water": "W", "ventilation": "V", "power": "E"}
        kind = symbol["kind"]
        if kind not in symbols:
            raise ValueError(f"Unknown engineering symbol {kind!r}")
        x, y = inside(symbol["at"])
        tag("circle", cx=x, cy=y, r=3, fill="#ffffff", stroke="#155b80")
        label((x + 4, y - 2), symbols[kind])
        records["symbols"].append({"kind": kind, "at": [x, y], "confirmed": True})
    if ceiling is not None:
        label(inside(spec["ceiling"]["at"]), f"H={ceiling['mm']:.0f} mm")
    return layer, records
