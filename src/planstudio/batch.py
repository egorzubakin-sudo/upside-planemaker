"""Stage a reviewed series before delivering its exports and manifest."""
from hashlib import file_digest
from io import BytesIO
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

import cairosvg
from PIL import Image
import pymupdf as pdf

from .annotations import approved, build_overlay, ceiling_value, number, point
from .render import Lot, export, write_json

FORMATS = {"svg", "pdf", "png"}


def render_annotation(folder, formats, dpi, alpha, spec, manifest, config_dir):
    ceiling = None
    if "ceiling" in spec:
        data = spec["ceiling"]
        crm = (config_dir / data["link"]).read_bytes()
        previous = (config_dir / data["lot_manifest"]).read_bytes()
        ceiling = ceiling_value(data, manifest, crm, previous)
    layer, records = build_overlay(spec, manifest, ceiling=ceiling)
    root = ET.fromstring((folder / "plan.svg").read_bytes())
    root.append(layer)
    svg = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    if "svg" in formats:
        (folder / "annotated.svg").write_bytes(svg)
    else:
        (folder / "plan.svg").unlink()
    if "pdf" in formats:
        data = cairosvg.svg2pdf(bytestring=svg)
        with pdf.open(stream=data, filetype="pdf") as document:
            if len(document) != 1 or document[0].get_images(full=True) or document[0].get_image_info():
                raise ValueError("Annotated PDF failed the vector-only check")
        (folder / "annotated.pdf").write_bytes(data)
    if "png" in formats:
        rendered = cairosvg.svg2png(bytestring=svg, dpi=dpi,
                                   background_color=None if alpha else "white")
        with Image.open(BytesIO(rendered)) as picture:
            picture.save(folder / "annotated.png", dpi=(dpi, dpi))
    write_json(folder / "annotations.json", records)


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def export_batch(source, config_path, output):
    config = json.loads(config_path.read_bytes())
    if config.get("version") != 1 or config.get("source_sha256") != source.digest:
        raise ValueError("Batch version or source SHA-256 does not match")
    jobs = config["jobs"]
    formats = config.get("formats", ["svg", "pdf", "png"])
    if (not isinstance(jobs, list) or not 1 <= len(jobs) <= 100
            or not isinstance(formats, list) or not formats or set(formats) - FORMATS
            or len(formats) != len(set(formats))):
        raise ValueError("Batch requires 1–100 jobs and distinct svg/pdf/png formats")
    dpi = number(config.get("dpi", 96), "DPI")
    if not 0 < dpi <= 1200:
        raise ValueError("DPI must be in (0, 1200]")
    alpha = config.get("transparent", False)
    if type(alpha) is not bool:
        raise ValueError("transparent must be a boolean")
    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    records, used = [], set()
    with TemporaryDirectory(prefix=".planstudio-batch-", dir=output.parent) as temp:
        staging = Path(temp)
        for index, job in enumerate(jobs, 1):
            approved(job, "Lot boundary")
            if job.get("scale_confirmed") is not True:
                raise ValueError("Lot scale must be explicitly confirmed")
            page = job["page"]
            if type(page) is not int or page < 1:
                raise ValueError("Batch page must be a positive integer")
            identifier = job["id"]
            if not isinstance(identifier, str) or not identifier.strip() or identifier in used:
                raise ValueError("Lot identifiers must be unique nonempty strings")
            used.add(identifier)
            lot = Lot(identifier, tuple(map(point, job["vertices"])),
                      number(job["mm_per_pt"], "Scale"), job["wall"])
            hidden = job.get("hide", [])
            if not isinstance(hidden, list) or any(type(x) is not int or x <= 0 for x in hidden):
                raise ValueError("hide must list positive OCG xrefs")
            hidden = sorted(set(hidden))
            box = job.get("box")
            if box is not None:
                if not isinstance(box, list) or len(box) != 4:
                    raise ValueError("Batch box requires four coordinates")
                box = [number(value, "Box coordinate") for value in box]
            annotations = job.get("annotations")
            if annotations is not None and (not isinstance(annotations, dict) or set(annotations) -
                    {"dimensions", "symbols", "ruler", "grid", "ceiling"}):
                raise ValueError("Invalid annotation fields")
            folder = staging / f"lot-{index:03d}"
            needed = sorted(set(formats) | ({"svg"} if annotations else set()))
            try:
                export(source, page, hidden, box, lot, folder, needed, dpi, alpha)
                manifest_path = folder / "manifest.json"
                manifest = json.loads(manifest_path.read_bytes())
                if annotations:
                    render_annotation(folder, formats, dpi, alpha, annotations, manifest, config_path.parent)
                    manifest["annotation_files"] = [f"annotated.{fmt}" for fmt in formats]
                    manifest["formats"] = formats
                    write_json(manifest_path, manifest)
            except Exception as error:
                raise ValueError(f"Lot {identifier!r}: {error}") from error
            records.append({"id": identifier, "page_1_based": page, "directory": folder.name,
                            "files": {path.name: digest(path) for path in sorted(folder.iterdir())}})
        write_json(staging / "batch.json", {
            "version": 1, "status": "internal_review_only", "source_sha256": source.digest,
            "formats": formats, "lots": records,
            "warnings": ["Clipped vector plans require review before external distribution."],
        })
        # Reserve the destination only after all jobs pass. The manifest is installed last.
        output.mkdir()
        try:
            for record in records:
                (staging / record["directory"]).rename(output / record["directory"])
            (staging / "batch.json").rename(output / "batch.json")
        except OSError:
            shutil.rmtree(output)
            raise
