"""Place verified millimetre blocks on a confirmed PDF lot without editing the base."""
from hashlib import sha256
from itertools import combinations
import json
import math
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

import cairosvg
import pymupdf as pdf
from shapely import Polygon
from shapely.affinity import affine_transform

from .annotations import approved, number, point
from .batch import digest
from .furniture_import import footprint
from .render import Lot, SVG, export, write_json

AREA_TOLERANCE_MM2 = 1
CONSTRAINTS = {"entrance", "glazing", "column", "engineering"}
PATH_ARITY = {"M": 1, "L": 1, "Q": 2, "C": 3, "Z": 0}


def read_lot(manifest):
    if manifest.get("status") != "internal_review_only" or not isinstance(manifest.get("lot"), dict):
        raise ValueError("A confirmed lot export manifest is required")
    data = manifest["lot"]
    lot = Lot(data["identifier"], tuple(map(point, data["polygon"])),
              number(data["mm_per_pt"], "Scale"), data["wall"])
    if lot.mm_per_pt <= 0 or not lot.identifier.strip() or lot.wall not in {"inner", "axis", "outer"}:
        raise ValueError("Invalid confirmed lot")
    footprint([list(vertex) for vertex in lot.polygon])
    return lot


def read_constraints(spec):
    result = {}
    for entry in spec.get("constraints", []):
        approved(entry, "Furniture constraint")
        identifier = entry["id"]
        kind = entry["kind"]
        if not isinstance(identifier, str) or not identifier.strip() or identifier in result or kind not in CONSTRAINTS:
            raise ValueError("Constraints require a unique ID and a supported kind")
        result[identifier] = (kind, footprint(entry["polygon"]))
    return result


def resolve_placements(spec, lot, library):
    entries = spec["placements"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= 200:
        raise ValueError("Furniture variants require 1–200 placements")
    placed = {}
    for entry in entries:
        identifier = entry["id"]
        if not isinstance(identifier, str) or not identifier.strip() or identifier in placed:
            raise ValueError("Placement IDs must be unique nonempty strings")
        if "copy_of" in entry:
            if "block" in entry or entry["copy_of"] not in placed:
                raise ValueError("copy_of must refer to an earlier placement and replaces block")
            original = placed[entry["copy_of"]]
            block = original["block"]
            default_angle = original["rotation_deg"]
        else:
            block = entry["block"]
            default_angle = 0
        if block not in library["blocks"]:
            raise ValueError(f"Unknown furniture library block {block!r}")
        if ("at" in entry) == ("snap_vertex" in entry):
            raise ValueError("Specify either at or snap_vertex for each placement")
        if "at" in entry:
            at = point(entry["at"])
        else:
            vertex = entry["snap_vertex"]
            if type(vertex) is not int or not 1 <= vertex <= len(lot.polygon):
                raise ValueError("snap_vertex must be a one-based lot vertex index")
            at = lot.polygon[vertex - 1]
        rotation = number(entry.get("rotation_deg", default_angle), "Rotation") % 360
        radians = math.radians(rotation)
        x = math.cos(radians) / lot.mm_per_pt
        y = math.sin(radians) / lot.mm_per_pt
        # Rotate counterclockwise in CAD space, then flip Y into display page space.
        transform = (x, -y, -y, -x, *at)
        placed[identifier] = {"id": identifier, "block": block, "at": at,
                              "rotation_deg": rotation, "transform": transform}
    return placed


def make_furniture_layer(spec, lot, library):
    constraints = read_constraints(spec)
    placements = resolve_placements(spec, lot, library)
    layer = ET.Element(f"{{{SVG}}}g", {"data-planstudio": f"illustrative-furniture-{spec['variant']}",
                                     "fill": "none", "stroke": "#17646f"})
    shapes = {}
    for identifier, placement in placements.items():
        block = library["blocks"][placement["block"]]
        a, b, d, e, x, y = placement["transform"]
        matrix = f"matrix({a:.12g} {d:.12g} {b:.12g} {e:.12g} {x:.12g} {y:.12g})"
        group = ET.SubElement(layer, f"{{{SVG}}}g", {
            "data-placement": identifier, "transform": matrix,
            "stroke-width": str(0.7 * lot.mm_per_pt),
        })
        shapes[identifier] = affine_transform(footprint(block["footprint_mm"]), placement["transform"])
        for path in block["paths_mm"]:
            commands = []
            for letter, vertices in path:
                if letter not in PATH_ARITY or len(vertices) != PATH_ARITY[letter]:
                    raise ValueError("Invalid furniture library path command")
                commands.append(letter + " ".join(f"{x:.12g},{y:.12g}" for x, y in map(point, vertices)))
            ET.SubElement(group, f"{{{SVG}}}path", {"d": " ".join(commands)})
    boundary = Polygon(lot.polygon)
    warnings = []

    def collision(kind, ids, area, **extra):
        mm2 = area * lot.mm_per_pt ** 2
        if mm2 > AREA_TOLERANCE_MM2:
            warnings.append({"kind": kind, "placements": ids, "area_mm2": mm2, **extra})

    for identifier, shape in shapes.items():
        collision("outside_lot", [identifier], shape.difference(boundary).area)
        for constraint, (kind, area) in constraints.items():
            collision("constraint_overlap", [identifier], shape.intersection(area).area,
                      constraint=constraint, constraint_kind=kind)
    for (first, a), (second, b) in combinations(shapes.items(), 2):
        collision("furniture_overlap", [first, second], a.intersection(b).area)
    return layer, list(placements.values()), warnings


def load_bound_spec(spec_path, lot_path, library_path):
    spec = json.loads(spec_path.read_bytes())
    if spec.get("version") != 1 or spec.get("variant") not in {"V1", "V2"}:
        raise ValueError("Furniture spec requires version 1 and variant V1 or V2")
    lot_bytes, library_bytes = lot_path.read_bytes(), library_path.read_bytes()
    if (spec.get("lot_manifest_sha256") != sha256(lot_bytes).hexdigest()
            or spec.get("library_sha256") != sha256(library_bytes).hexdigest()):
        raise ValueError("Furniture spec does not match the lot or library revision")
    manifest, library = json.loads(lot_bytes), json.loads(library_bytes)
    if library.get("version") != 1 or library.get("unit") != "mm" or not isinstance(library.get("blocks"), dict):
        raise ValueError("Expected a Plan Studio millimetre furniture library")
    return spec, manifest, library


def furnish(source, lot_path, library_path, spec_path, output):
    spec, manifest, library = load_bound_spec(spec_path, lot_path, library_path)
    if "transfer" in spec:
        approved(spec["transfer"], "Transferred layout")
    if manifest["source_sha256"] != source.digest:
        raise ValueError("Lot manifest refers to a different source PDF")
    lot = read_lot(manifest)
    layer, placements, collisions = make_furniture_layer(spec, lot, library)
    dpi = number(spec.get("dpi", 96), "DPI")
    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".planstudio-furniture-", dir=output.parent) as temp:
        staging = Path(temp)
        base = staging / "base"
        export(source, manifest["page_1_based"], manifest["hidden_xrefs"], manifest["region_pt"],
               lot, base, ["svg", "png", "pdf"], dpi, False)
        root = ET.fromstring((base / "plan.svg").read_bytes())
        layer.set("clip-path", root.find(f"{{{SVG}}}g").get("clip-path"))
        root.append(layer)
        x, y, width, height = (float(value) for value in root.get("viewBox").split())
        # Put the status label above the plan so it cannot cover source geometry.
        band = 13
        root.set("viewBox", f"{x} {y - band} {width} {height + band}")
        root.set("height", f"{height + band}pt")
        status = ET.SubElement(root, f"{{{SVG}}}text", {
            "x": str(x + 2), "y": str(y - 4), "font-size": str(min(7, width / 13)),
            "font-family": "sans-serif", "fill": "#104752",
        })
        status.text = f"ILLUSTRATIVE {spec['variant']}"
        name = f"furniture-{spec['variant']}"
        svg = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        (staging / f"{name}.svg").write_bytes(svg)
        vector = cairosvg.svg2pdf(bytestring=svg)
        with pdf.open(stream=vector, filetype="pdf") as document:
            if len(document) != 1 or document[0].get_images(full=True) or document[0].get_image_info():
                raise ValueError("Furniture PDF must be vector-only")
        (staging / f"{name}.pdf").write_bytes(vector)
        (staging / f"{name}.png").write_bytes(cairosvg.svg2png(bytestring=svg, dpi=dpi, background_color="white"))
        write_json(staging / "furniture.json", {
            "version": 1, "status": "illustrative_internal_review_only", "variant": spec["variant"],
            "lot_manifest_sha256": spec["lot_manifest_sha256"], "library_sha256": spec["library_sha256"],
            "source_sha256": source.digest, "placements": placements, "collisions": collisions,
            "unchecked_constraint_categories": sorted(CONSTRAINTS - {entry["kind"] for entry in spec.get("constraints", [])}),
            "transfer": spec.get("transfer"),
            "collision_area_tolerance_mm2": AREA_TOLERANCE_MM2, "base_svg_sha256": digest(base / "plan.svg"),
        })
        output.mkdir()
        try:
            for path in staging.iterdir():
                path.rename(output / path.name)
        except OSError:
            shutil.rmtree(output)
            raise
