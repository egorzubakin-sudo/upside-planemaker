from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from PIL import Image
import pymupdf as pdf
from openpyxl import Workbook

from planstudio.cli import main, read_profile
from planstudio.render import Lot, export, preview, snap, view
from planstudio.source import compare_reference, inspect, load


def fixture(path):
    with pdf.open() as doc:
        page = doc.new_page(width=240, height=180)
        base = doc.add_ocg("0")
        first = doc.add_ocg("Оси")
        second = doc.add_ocg("Оси")
        off = doc.add_ocg("Скрытый", on=False)
        page.draw_rect((25, 30, 130, 120), color=(0, 0, 0), width=3, oc=base)
        page.draw_bezier((35, 75), (50, 45), (85, 100), (112, 67), color=(0, 0, 0), width=2, oc=base)
        page.draw_rect((145, 30, 205, 120), fill=(0, 0, 1), oc=base)
        page.draw_rect((8, 8, 20, 20), color=(1, 0, 0), fill=(1, 0, 0), oc=first)
        page.draw_rect((212, 155, 229, 174), color=(0, 1, 0), fill=(0, 1, 0), oc=second)
        page.draw_rect((60, 10, 90, 20), fill=(1, 0, 1), oc=off)
        doc.fullcopy_page(0)
        doc[1].set_rotation(90)
        doc.save(path)
    return base, first, second, off


class MVPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.path = self.folder / "План 01.pdf"
        self.base, self.first, self.second, self.off = fixture(self.path)
        self.source = load(self.path)

    def test_inventory_and_duplicate_ocg_visibility(self):
        result = inspect(self.source, [1, 2])
        self.assertEqual((result["pages"], result["ocg_objects"], result["unique_layer_names"]), (2, 4, 3))
        self.assertEqual(result["selected_pages"][1]["rotation"], 90)
        self.assertEqual(result["selected_pages"][0]["segments_by_type"]["c"], 1)
        report = preview(self.source, 1, [self.first], None, self.folder / "preview", 72)
        self.assertTrue(report["retained_geometry_matches"])
        self.assertEqual(report["pixel_difference_bbox"], (7, 7, 21, 21))
        visible = {layer["xref"]: layer["default_on"] for layer in report["visible_ocgs"]}
        self.assertFalse(visible[self.first])
        self.assertTrue(visible[self.second])
        self.assertFalse(visible[self.off])
        with self.assertRaisesRegex(ValueError, "layer 0"):
            with view(self.source, [self.base]):
                pass
        self.assertEqual(load(self.path).digest, self.source.digest)

    def test_lot_vector_clip_and_alpha(self):
        lot = Lot("Лот 01", ((20, 25), (180, 25), (115, 135), (20, 135)), 40, "axis")
        output = self.folder / "lot"
        export(self.source, 1, [self.first], None, lot, output, ["svg", "pdf", "png"], 72, True)
        svg = (output / "plan.svg").read_text()
        self.assertIn("clipPath", svg)
        self.assertIn("C", svg)
        with pdf.open(output / "plan.pdf") as document:
            page = document[0]
            self.assertFalse(page.get_images())
            self.assertEqual(tuple(page.rect), (0, 0, 160, 110))
            pixels = page.get_pixmap()
            self.assertEqual(pixels.pixel(135, 30), (0, 0, 255))
            self.assertEqual(pixels.pixel(135, 90), (255, 255, 255))
        with Image.open(output / "plan.png") as png:
            self.assertEqual(png.getpixel((135, 90))[3], 0)
        manifest = json.loads((output / "manifest.json").read_text())
        self.assertEqual(manifest["lot"]["mm_per_pt"], 40)
        self.assertEqual(manifest["status"], "internal_review_only")

    def test_rotated_export_and_snap(self):
        with self.source.pdf() as document:
            page = document[1]
            point = tuple(pdf.Point(25, 30) * page.rotation_matrix)
            self.assertEqual(snap(page, [(point[0] + 0.1, point[1])], 1), (point,))
        export(self.source, 2, [self.first], (50, 20, 160, 140), None,
               self.folder / "rotated", ["svg", "pdf"], 72, False)

    def test_confirmed_boundary_validation(self):
        invalid = Lot("x", ((10, 10), (40, 40), (10, 40), (40, 10)), 2, "inner")
        with self.assertRaisesRegex(ValueError, "simple polygon"):
            invalid.validate(pdf.Rect(0, 0, 90, 90))
        with redirect_stderr(StringIO()):
            self.assertEqual(main(["export", str(self.path), "--page", "1",
                                   "--lot-id", "X", "--output", str(self.folder / "invalid")]), 2)
        self.assertFalse((self.folder / "invalid").exists())

    def test_zip_and_dwgs(self):
        archive = self.folder / "Чертёж.zip"
        with zipfile.ZipFile(archive, "w") as packed:
            packed.writestr("планы/Этаж.dwg", b"AC1032 test")
        result = inspect(load(archive))
        self.assertEqual(result["version"], "AC1032")
        self.assertEqual(result["status"], "inspection_only")
        with zipfile.ZipFile(archive, "a") as packed:
            packed.writestr("../escaped.pdf", b"unsafe")
        with self.assertRaisesRegex(ValueError, "Unsafe ZIP"):
            load(archive)

    def test_xlsx_and_profile_identity(self):
        path = self.folder / "Шахматка.xlsx"
        book = Workbook()
        book.active.append(["Лот", "Площадь"])
        book.active.append(["01", 100])
        book.active.append([None, 0])
        book.save(path)
        self.assertEqual(inspect(load(path))["sheets"][0]["rows_with_data_in_header_columns"], 2)
        preset = self.folder / "preset.json"
        preset.write_text(json.dumps({"version": 1, "source_sha256": "bad", "hidden_xrefs": []}))
        with self.assertRaisesRegex(ValueError, "different source"):
            read_profile(preset, self.source)

    def test_raster_is_not_exported_as_vector(self):
        raster = self.folder / "raster.pdf"
        with pdf.open() as document:
            page = document.new_page(width=80, height=80)
            img = self.folder / "image.png"
            Image.new("RGB", (10, 10), "red").save(img)
            page.insert_image(page.rect, filename=img)
            document.save(raster)
        output = self.folder / "raster-export"
        with self.assertRaisesRegex(ValueError, "raster"):
            export(load(raster), 1, [], None, None, output, ["svg", "pdf"], 72, False)
        self.assertFalse(output.exists())

    def test_cli_audit_and_reference_status(self):
        output = self.folder / "audit.json"
        with redirect_stdout(StringIO()):
            self.assertEqual(main(["inspect", str(self.path), "--page", "1", "--output", str(output)]), 0)
        audit = json.loads(output.read_text())
        expected = dict(audit)
        expected["selected_page_statistics"] = [
            {"page_1_based": 14, "page_rect_pt": [0, 0, 100, 100], "path_count": 1, "paths_by_layer": {}}
        ]
        comparison = compare_reference(audit, {"source_audit": {"pdf_archive": expected}})
        self.assertEqual(comparison["ocg_objects"]["status"], "match")
        self.assertEqual(comparison["page_14.path_count"]["status"], "unmeasured")

    def test_cli_refuses_to_overwrite_source(self):
        with redirect_stderr(StringIO()):
            self.assertEqual(main(["inspect", str(self.path), "--output", str(self.path)]), 2)
        self.assertEqual(load(self.path).digest, self.source.digest)

    def test_form_transform_and_text_outline(self):
        path = self.folder / "Форма.pdf"
        with pdf.open() as form, pdf.open() as document:
            inside = form.new_page(width=100, height=60)
            inside.draw_rect((0, 0, 100, 60), fill=(0.8, 0.8, 1))
            inside.insert_text((20, 34), "Lot 24", fontsize=15)
            page = document.new_page(width=180, height=180)
            page.show_pdf_page(pdf.Rect(25, 30, 145, 150), form, 0,
                               rotate=90, clip=pdf.Rect(15, 5, 85, 55))
            document.save(path)
        output = self.folder / "form"
        export(load(path), 1, [], (10, 10, 160, 160), None, output, ["svg", "pdf"], 96, False)
        svg = (output / "plan.svg").read_text()
        self.assertIn("transform", svg)
        self.assertNotIn("<text", svg)
