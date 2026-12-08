"""Bounded input loading and read-only source inspection."""
from collections import Counter
from dataclasses import dataclass
from functools import cached_property
from hashlib import sha256
from io import BytesIO
from pathlib import Path, PurePosixPath
import re
import stat
import zipfile

import pymupdf as pdf

MAX_BYTES = 192 * 1024**2
SUPPORTED = {".pdf", ".dwg", ".dxf", ".xlsx"}


def checked_members(archive):
    entries = archive.infolist()
    if len(entries) > 2048 or sum(entry.file_size for entry in entries) > MAX_BYTES:
        raise ValueError("ZIP exceeds entry or uncompressed size limit")
    names = set()
    for entry in entries:
        name = entry.filename
        path = PurePosixPath(name)
        kind = stat.S_IFMT(entry.external_attr >> 16)
        if (path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name
                or kind not in {0, stat.S_IFREG, stat.S_IFDIR} or entry.flag_bits & 1
                or name in names or entry.file_size > 250 * max(entry.compress_size, 1)):
            raise ValueError(f"Unsafe ZIP member: {name!r}")
        names.add(name)
    return entries


@dataclass(frozen=True)
class Source:
    name: str
    data: bytes

    @cached_property
    def digest(self):
        return sha256(self.data).hexdigest()

    @property
    def suffix(self):
        return PurePosixPath(self.name).suffix.lower()

    def pdf(self):
        if self.suffix != ".pdf":
            raise ValueError("Preview and lot export require a vector PDF")
        doc = pdf.open(stream=self.data, filetype="pdf")
        if doc.needs_pass:
            doc.close()
            raise ValueError("Encrypted PDF requires an unlocked local copy")
        return doc


def load(path, member=None):
    path = Path(path)
    if path.stat().st_size > MAX_BYTES:
        raise ValueError("Input exceeds size limit")
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            entries = checked_members(archive)
            candidates = [e for e in entries if not e.is_dir()
                          and PurePosixPath(e.filename).suffix.lower() in SUPPORTED]
            if member is not None:
                candidates = [e for e in candidates if e.filename == member]
            if len(candidates) != 1:
                raise ValueError(f"Select one supported ZIP member with --member: "
                                 f"{[e.filename for e in candidates]}")
            entry = candidates[0]
            return Source(entry.filename, archive.read(entry))
    if member is not None or path.suffix.lower() not in SUPPORTED:
        raise ValueError("Expected PDF, DXF, DWG, XLSX or ZIP")
    return Source(path.name, path.read_bytes())


def page_at(doc, number):
    if not 1 <= number <= len(doc):
        raise ValueError(f"Page must be in 1..{len(doc)}")
    return doc[number - 1]


def ocgs(doc):
    state = doc.get_layer() or {}
    on, off = set(state.get("on", [])), set(state.get("off", []))
    names = getattr(doc, "planstudio_layer_names", {})
    return [{"xref": xref, "name": names.get(xref, item["name"]),
             "default_on": xref not in off and (xref in on or state.get("basestate") != "OFF")}
            for xref, item in doc.get_ocgs().items()]


def inspect(source, pages=(), header_row=1):
    audit = {"source": source.name, "sha256": source.digest, "bytes": len(source.data),
             "type": source.suffix[1:]}
    if source.suffix == ".pdf":
        with source.pdf() as doc:
            layers = ocgs(doc)
            audit.update(version=doc.metadata.get("format"), pages=len(doc), ocgs=layers,
                         ocg_objects=len(layers), unique_layer_names=len({l["name"] for l in layers}),
                         layer_0_ocg_instances=sum(l["name"] == "0" for l in layers),
                         drawing_engine=pdf.VersionBind, selected_pages=[])
            for number in pages:
                page = page_at(doc, number)
                paths = page.get_drawings()
                bounds = {}
                for path in paths:
                    name = path.get("layer") or "<unnamed>"
                    x0, y0, x1, y1 = path["rect"]
                    if name in bounds:
                        a, b, c, d = bounds[name]
                        bounds[name] = (min(a, x0), min(b, y0), max(c, x1), max(d, y1))
                    else:
                        bounds[name] = (x0, y0, x1, y1)
                audit["selected_pages"].append({
                    "page_1_based": number, "page_rect_pt": list(page.rect),
                    "rotation": page.rotation, "rotation_matrix": list(page.rotation_matrix),
                    "source_to_page_matrix": list(page.transformation_matrix),
                    "path_count": len(paths), "floor_verified": False,
                    "paths_by_layer": dict(Counter(p.get("layer") or "<unnamed>" for p in paths)),
                    "paths_by_type": dict(Counter(p["type"] for p in paths)),
                    "segments_by_type": dict(Counter(item[0] for p in paths for item in p["items"])),
                    "bounds_by_layer_unrotated_pt": {key: list(rect) for key, rect in bounds.items()},
                })
    elif source.suffix == ".xlsx":
        from openpyxl import load_workbook

        if header_row < 1:
            raise ValueError("Header row must be positive")
        with zipfile.ZipFile(BytesIO(source.data)) as archive:
            checked_members(archive)
        book = load_workbook(BytesIO(source.data), read_only=True, data_only=True)
        try:
            audit["sheets"] = []
            for sheet in book:
                rows = sheet.iter_rows(min_row=header_row, values_only=True)
                header = next(rows, ())
                columns = [i for i, value in enumerate(header) if value not in (None, "")]
                audit["sheets"].append({
                    "name": sheet.title, "header_row": header_row,
                    "headers": [str(header[i]) for i in columns],
                    "rows_with_data_in_header_columns": sum(
                        any(i < len(row) and row[i] not in (None, "") for i in columns) for row in rows
                    ),
                })
        finally:
            book.close()
    elif source.suffix == ".dxf":
        from .cad import read_dxf, summarize_cad

        audit.update(summarize_cad(read_dxf(source)))
    else:
        version = re.match(rb"AC[0-9]{4}", source.data)
        audit.update(version=version[0].decode("ascii") if version else None,
                     status="inspection_only")
        if source.suffix == ".dwg":
            audit["warning"] = ("Для DWG нужен утверждённый внешний конвертер. Укажите его "
                                "исполняемый файл через import-cad --oda-converter.")
    return audit


def compare_reference(audit, reference):
    """Report differences, including missing measurements, without assuming a floor."""
    expected = reference["source_audit"]["pdf_archive"]
    values = {}
    for key in ("pages", "ocg_objects", "unique_layer_names", "layer_0_ocg_instances"):
        values[key] = {"expected": expected[key], "actual": audit.get(key)}
    actual_pages = {page["page_1_based"]: page for page in audit.get("selected_pages", [])}
    for page in expected["selected_page_statistics"]:
        number = page["page_1_based"]
        for key in ("page_rect_pt", "path_count", "paths_by_layer"):
            values[f"page_{number}.{key}"] = {
                "expected": page[key], "actual": actual_pages.get(number, {}).get(key)
            }
    for result in values.values():
        result["status"] = ("unmeasured" if result["actual"] is None
                            else "match" if result["actual"] == result["expected"] else "diff")
    return values
