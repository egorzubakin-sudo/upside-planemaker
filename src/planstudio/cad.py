"""Lossless CAD source staging and a bounded index of block placements."""
from collections import Counter
import math
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

import ezdxf
from ezdxf import units
from ezdxf.math import Matrix44

from .source import MAX_BYTES, Source, load

MAX_PLACEMENTS = 100_000
MAX_DEPTH = 64
ODA_FORMAT = "ACAD2018"
ODA_VERSION = "AC1032"


def convert_dwg(source, converter, timeout):
    if source.suffix != ".dwg" or not source.data[:6].startswith(b"AC10") or not source.data[2:6].isdigit():
        raise ValueError("Expected a DWG with a recognized AC10xx header")
    executable = Path(converter).resolve(strict=True)
    if not executable.is_file():
        raise ValueError("Select the installed ODA File Converter executable")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("ODA timeout must be a positive number of seconds")
    with TemporaryDirectory(prefix="planstudio-oda-") as directory:
        root = Path(directory)
        incoming, outgoing = root / "input", root / "output"
        incoming.mkdir()
        outgoing.mkdir()
        (incoming / "drawing.dwg").write_bytes(source.data)
        # ODA arguments: input, output, version, format, recurse, audit, filter.
        try:
            result = subprocess.run(
                [str(executable), str(incoming), str(outgoing), ODA_FORMAT,
                 "DXF", "0", "0", "drawing.dwg"],
                cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise ValueError(f"ODA conversion exceeded {timeout:g} seconds") from error
        if result.returncode:
            raise ValueError(f"ODA conversion failed with exit status {result.returncode}")
        outputs = list(outgoing.iterdir())
        if (len(outputs) != 1 or outputs[0].name.casefold() != "drawing.dxf"
                or outputs[0].is_symlink() or not outputs[0].is_file()):
            raise ValueError("ODA did not produce the expected DXF")
        converted = load(outputs[0])
    return Source(f"{Path(source.name).stem}.dxf", converted.data)


def read_dxf(source):
    if source.suffix != ".dxf" or len(source.data) > MAX_BYTES:
        raise ValueError("Expected a DXF inside the input size limit")
    # readfile detects encoding and binary DXF. Keep source bytes for exact reuse.
    with TemporaryDirectory(prefix="planstudio-dxf-") as directory:
        path = Path(directory) / "drawing.dxf"
        path.write_bytes(source.data)
        doc = ezdxf.readfile(path)
        doc.filename = None
    return doc


def unit_info(code):
    try:
        label = units.decode(code) if code >= 0 else None
    except IndexError:
        label = None
    result = {"insunits": code, "label": label, "mm_per_unit": None}
    if code > 0:
        try:
            result["mm_per_unit"] = units.conversion_factor(code, units.MM)
        except (ValueError, TypeError):
            pass
    return result


def summarize_cad(doc, layout_name=None, *, include_placements=False):
    names = doc.layout_names()
    if layout_name is not None and not any(name.casefold() == layout_name.casefold() for name in names):
        raise ValueError(f"Unknown CAD layout {layout_name!r}; available: {', '.join(names)}")
    layouts = [doc.layout(layout_name)] if layout_name else list(doc.layouts)
    warnings = set()
    budget = 0

    def visit(entities, parent_matrix, inherited_layer, chain, block_names, tally, placements):
        nonlocal budget
        for entity in entities:
            budget += 1
            if budget > MAX_PLACEMENTS:
                raise ValueError("CAD entity expansion exceeds the instance budget; select a smaller layout")
            name = entity.dxf.get("layer", "0")
            effective = inherited_layer if name == "0" else name
            kind = entity.dxftype()
            tally["types"][kind] += 1
            tally["layers"][effective] += 1
            if kind != "INSERT":
                continue
            block_name = entity.dxf.name
            key = block_name.casefold()
            block = entity.block()
            if key in block_names or len(block_names) >= MAX_DEPTH:
                raise ValueError(f"Recursive or excessively nested CAD block: {block_name}")
            if block is None:
                warnings.add(f"Missing block definition: {block_name}")
                continue
            if block.block.is_xref or block.block.is_xref_overlay:
                warnings.add(f"External reference is indexed without opening its file: {block_name}")
            if entity.has_extension_dict:
                warnings.add("INSERT extension dictionaries are preserved in DXF; clipping is outside the placement index.")
            count = entity.dxf.row_count * entity.dxf.column_count
            if not 1 <= count <= MAX_PLACEMENTS:
                raise ValueError(f"Unsupported MINSERT grid size: {block_name}")
            inserts = entity.multi_insert() if count > 1 else (entity,)
            for index, insert in enumerate(inserts):
                budget += 1
                if budget > MAX_PLACEMENTS:
                    raise ValueError("CAD entity expansion exceeds the instance budget")
                path = [*chain, {"handle": entity.dxf.handle, "instance": index}]
                local = insert.matrix44()
                world = local @ parent_matrix
                if not all(map(math.isfinite, world)):
                    raise ValueError(f"Nonfinite CAD transform: {block_name}")
                if include_placements:
                    placements.append({
                        "path": path, "block": block_name, "source_layer": name, "effective_layer": effective,
                        "local_to_parent_matrix": list(local), "local_to_layout_matrix": list(world),
                        "attached_attribute_handles": [a.dxf.handle for a in entity.attribs],
                        "external_reference": bool(block.block.is_xref or block.block.is_xref_overlay),
                    })
                if not (block.block.is_xref or block.block.is_xref_overlay):
                    visit(block, world, effective, path, (*block_names, key), tally, placements)

    indexed = []
    for layout in layouts:
        totals = {"types": Counter(), "layers": Counter()}
        placements = []
        visit(layout, Matrix44(), "0", [], (), totals, placements)
        entry = {"name": layout.name, "kind": "model" if layout.is_modelspace else "paper",
                 "root_entities": len(layout), "expanded_types": totals["types"],
                 "expanded_effective_layers": totals["layers"]}
        if include_placements:
            entry["placements"] = placements
        indexed.append(entry)
    layers = [{"name": layer.dxf.name, "off": layer.is_off(), "frozen": layer.is_frozen(),
               "locked": layer.is_locked()} for layer in doc.layers]
    return {
        "version": doc.dxfversion, "encoding": doc.encoding, "available_layouts": names,
        "drawing_units": unit_info(doc.units),
        "matrix_convention": "4x4 row-major; row vectors; layout coordinates in native drawing units",
        "layouts": indexed, "layers": layers, "warnings": sorted(warnings),
        "blocks": [{"name": block.name, "base_point": list(block.block.dxf.base_point),
                    "units": unit_info(block.units), "entities": len(block)}
                   for block in doc.blocks if not block.is_any_layout],
    }


def import_cad(source, layout, converter=None, timeout=120):
    if source.suffix == ".dwg":
        if not converter:
            raise ValueError("DWG import requires --oda-converter pointing to an installed ODA File Converter")
        native = convert_dwg(source, converter, timeout)
    elif source.suffix == ".dxf" and not converter:
        native = source
    else:
        raise ValueError("Use a DXF directly or a DWG with --oda-converter")
    summary = summarize_cad(read_dxf(native), layout, include_placements=True)
    summary.update(source=source.name, source_sha256=source.digest, dxf_sha256=native.digest,
                   status="internal_review_only", retained_file="source.dxf")
    if source.suffix == ".dwg":
        if summary["version"] != ODA_VERSION:
            raise ValueError(f"ODA output has DXF version {summary['version']}; expected {ODA_VERSION}")
        summary["conversion"] = {"adapter": "ODA File Converter", "target": ODA_FORMAT,
                                 "source_version": source.data[:6].decode("ascii"),
                                 "fidelity": "requires_comparison_with_original_dwg"}
    return native, summary
