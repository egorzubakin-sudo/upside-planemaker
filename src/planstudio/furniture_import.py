"""Convert selected planar DXF blocks to editable millimetre vector definitions."""
import math

from ezdxf.math import Matrix44
from ezdxf.path import make_path
from shapely import LineString, Polygon

from .annotations import point
from .cad import read_dxf, unit_info

MAX_BLOCK_ENTITIES = 10_000
SUPPORTED = {"LINE", "LWPOLYLINE", "POLYLINE", "ARC", "CIRCLE", "ELLIPSE", "SPLINE"}
COMMANDS = {"LINE_TO": ("L", ("end",)), "MOVE_TO": ("M", ("end",)),
            "CURVE3_TO": ("Q", ("ctrl", "end")), "CURVE4_TO": ("C", ("ctrl1", "ctrl2", "end"))}


def footprint(values):
    if not isinstance(values, list) or not 3 <= len(values) <= 1024:
        raise ValueError("A footprint requires 3–1024 points")
    shape = Polygon([point(value) for value in values])
    if not shape.is_valid or shape.area <= 0 or not math.isfinite(shape.area):
        raise ValueError("A footprint must be a simple polygon with finite positive area")
    return shape


def import_library(source, selection):
    if (selection.get("version") != 1 or selection.get("source_sha256") != source.digest
            or not isinstance(selection.get("blocks"), list) or not 1 <= len(selection["blocks"]) <= 100):
        raise ValueError("Library selection requires a matching source SHA-256 and 1–100 blocks")
    drawing = read_dxf(source)
    result = {}
    for entry in selection["blocks"]:
        name = entry["name"]
        identifier = entry["id"]
        if not isinstance(identifier, str) or not identifier.strip() or identifier in result:
            raise ValueError("Furniture block IDs must be unique nonempty strings")
        block = drawing.blocks.get(name)
        if block is None or block.is_any_layout:
            raise ValueError(f"Unknown furniture DXF block: {name!r}")
        units = block.units or drawing.units
        if entry.get("units_confirmed") is not True:
            raise ValueError(f"Confirm the source units for block {name!r}")
        override = entry.get("assume_insunits")
        if override is not None:
            if units or type(override) is not int or override <= 0:
                raise ValueError("assume_insunits applies only to unitless blocks and drawings")
            units = override
        scale = unit_info(units)["mm_per_unit"]
        if scale is None:
            raise ValueError(f"Block {name!r} has no usable units")
        if entry.get("footprint_confirmed") is not True:
            raise ValueError(f"Confirm the collision footprint for block {name!r}")
        shape = footprint(entry["footprint_mm"])
        # This tolerance only covers curve flattening when checking the declared footprint.
        envelope = shape.buffer(0.25)
        strokes = []
        visited = 0

        def xy(vertex):
            if not all(map(math.isfinite, vertex)) or abs(vertex.z) > 0.0001:
                raise ValueError(f"Furniture block {name!r} must be planar at its insertion elevation")
            return [vertex.x, vertex.y]

        def traverse(current, parent, chain):
            nonlocal visited
            key = current.name.casefold()
            if key in chain or len(chain) >= 32:
                raise ValueError(f"Recursive or excessively nested furniture block {current.name!r}")
            if current.block.is_xref or current.block.is_xref_overlay:
                raise ValueError(f"External furniture block must be resolved first: {current.name!r}")
            for entity in current:
                visited += 1
                if visited > MAX_BLOCK_ENTITIES:
                    raise ValueError("Furniture block exceeds the entity budget")
                kind = entity.dxftype()
                if kind == "INSERT":
                    if (entity.dxf.row_count * entity.dxf.column_count != 1
                            or entity.attribs or entity.has_extension_dict or entity.block() is None):
                        raise ValueError("Furniture INSERT must be resolved, single and without attributes or clipping")
                    traverse(entity.block(), entity.matrix44() @ parent, (*chain, key))
                    continue
                if kind not in SUPPORTED:
                    raise ValueError(f"Unsupported furniture entity {kind} in {current.name!r}")
                path = make_path(entity).transform(parent)
                for subpath in path.sub_paths():
                    if not len(subpath):
                        continue
                    flattened = [xy(vertex) for vertex in subpath.flattening(0.25)]
                    if not envelope.covers(LineString(flattened)):
                        raise ValueError(f"Furniture geometry extends outside its footprint: {name!r}")
                    commands = [["M", [xy(subpath.start)]]]
                    for cmd in subpath.commands():
                        letter, attributes = COMMANDS[cmd.type.name]
                        commands.append([letter, [xy(getattr(cmd, attr)) for attr in attributes]])
                    if subpath.is_closed:
                        commands.append(["Z", []])
                    strokes.append(commands)

        base = block.block.dxf.base_point
        traverse(block, Matrix44.translate(-base.x, -base.y, -base.z) @ Matrix44.scale(scale), ())
        if not strokes:
            raise ValueError(f"Block {name!r} has no supported vector geometry")
        result[identifier] = {
            "dxf_block": block.name, "dxf_handle": block.block.dxf.handle,
            "source_insunits": units, "footprint_mm": entry["footprint_mm"], "paths_mm": strokes,
        }
    return {"version": 1, "unit": "mm", "source_sha256": source.digest, "blocks": result,
            "warnings": ["DXF arcs and splines may be converted to vector Bézier curves."]}
