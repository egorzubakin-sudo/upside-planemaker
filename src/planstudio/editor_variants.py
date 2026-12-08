"""Compose reviewed dimensions and DXF furniture without editing source paths."""
import math
from xml.etree import ElementTree as ET

from shapely import Polygon

from .render import Lot, SVG


def variant_svg(svg, lot, variant, scale, library):
    if not lot or not variant:
        return svg, {}
    dimensions = variant.get("annotations")
    placements = variant.get("placements")
    if not dimensions and not placements:
        return svg, {}
    if not scale or lot.get("confirmed") is not True:
        raise ValueError("Подтвердите границу и масштаб перед выводом размерного или меблированного варианта.")
    bounds = list(Polygon(lot["vertices"]).bounds)
    root = ET.fromstring(svg)
    details = {}
    if dimensions:
        from .annotations import build_overlay

        manifest = {"lot": {"polygon": lot["vertices"], "mm_per_pt": scale}, "export_bounds_pt": bounds}
        settings = dict(dimensions)
        ceiling = None
        if settings.get("ceiling"):
            field = settings["ceiling"]
            link = lot.get("crm")
            entered = (link or {}).get("crm", {}).get("fields", {}).get(field["field"])
            if type(entered) not in (int, float) or not math.isfinite(entered) or entered <= 0:
                raise ValueError("Нужна подтверждённая положительная высота из CRM.")
            ceiling = {"field": field["field"], "mm": entered * (1000 if field["unit"] == "m" else 1)}
        layer, details["annotations"] = build_overlay(settings, manifest, ceiling=ceiling)
        root.append(layer)
    if placements:
        from .furniture import make_furniture_layer

        block_library = {"blocks": library}
        spec = {"variant": variant["kind"], "placements": placements,
                "constraints": variant.get("constraints", [])}
        furniture_lot = Lot(lot["id"], tuple(map(tuple, lot["vertices"])), scale, lot.get("wall", "axis"))
        layer, resolved, collisions = make_furniture_layer(spec, furniture_lot, block_library)
        details["furniture"] = {"placements": resolved, "collisions": collisions}
        if root.find(f".//{{{SVG}}}clipPath[@id='ps-lot-boundary']") is not None:
            layer.set("clip-path", "url(#ps-lot-boundary)")
        root.append(layer)
        caption = ET.SubElement(root, f"{{{SVG}}}text", {"x": str(bounds[0]+3), "y": str(bounds[1]+9),
                              "font-size": "7", "fill": "#104752", "font-family": "sans-serif"})
        caption.text = "ILLUSTRATIVE " + variant["kind"]
    return ET.tostring(root, encoding="utf-8", xml_declaration=True), details


def furniture_entries(source):
    from ezdxf import bbox

    from .cad import read_dxf, unit_info

    drawing = read_dxf(source)
    entries = []
    for block in drawing.blocks:
        if block.is_any_layout or block.name.startswith("*") or block.block.is_xref:
            continue
        units = unit_info(block.units or drawing.units)["mm_per_unit"]
        if not units or not len(block):
            continue
        box = bbox.extents(block)
        if not box.has_data:
            continue
        low = box.extmin - block.block.dxf.base_point
        high = box.extmax - block.block.dxf.base_point
        x0, y0, x1, y1 = [round(value * units, 3) for value in (low.x, low.y, high.x, high.y)]
        if x1 <= x0 or y1 <= y0:
            continue
        entries.append({"id": source.digest[:12] + "-" + block.block.dxf.handle,
                        "name": block.name, "bounds_mm": [x0, y0, x1, y1],
                        "footprint_mm": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]})
    return entries


def load_furniture_entry(source, entry):
    from .furniture_import import import_library

    result = import_library(source, {"version": 1, "source_sha256": source.digest, "blocks": [
        {**entry, "units_confirmed": True, "footprint_confirmed": True},
    ]})
    asset = result["blocks"][entry["id"]]
    return {entry["id"]: {**asset, "source_sha256": source.digest, "source_name": source.name}}
