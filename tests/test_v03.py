"""Geometry and review workflow regressions for 0.3."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

from openpyxl import Workbook
import pymupdf as pdf

from planstudio.cli import main
from planstudio.source import load


def floor_fixture(path):
    with pdf.open() as doc:
        page = doc.new_page(width=250, height=180)
        wanted = doc.add_ocg("Контуры")
        other = doc.add_ocg("Контуры")
        page.draw_rect((20, 20, 110, 125), oc=wanted)
        for a, b in [((125, 20), (200, 20)), ((200, 20), (200, 120)),
                     ((200, 120), (125, 120)), ((125, 120), (125, 20))]:
            page.draw_line(a, b, oc=wanted)
        page.draw_polyline([(10, 140), (60, 140), (60, 165), (10, 161)], oc=wanted)
        page.draw_rect((215, 8, 245, 160), oc=other)
        doc.fullcopy_page(0)
        doc[1].set_rotation(90)
        doc.save(path)
    return wanted


class V03Tests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.pdf = self.root / "План.pdf"
        self.layer = floor_fixture(self.pdf)

    def cli(self, *args, status=0):
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
            result = main(list(map(str, args)))
        self.assertEqual(result, status, errors.getvalue())
        return errors.getvalue()

    def candidates(self, page=1):
        output = self.root / f"suggest-{page}.json"
        preview = self.root / f"suggest-{page}.png"
        args = ("--preview-png", preview) if not preview.exists() else ()
        self.cli("suggest-lots", self.pdf, "--page", page, "--layer-xref", self.layer,
                 "--output", output, *args)
        self.assertTrue(preview.read_bytes().startswith(b"\x89PNG"))
        return json.loads(output.read_bytes())

    def spec(self):
        result = self.candidates()
        return {"version": 1, "source_sha256": result["source_sha256"], "jobs": [
            {"id": "Тестовый лот", "page": 1, "confirmed": True, "scale_confirmed": True,
             "wall": "axis", "mm_per_pt": 40, "vertices": result["candidates"][0]["vertices"],
             "annotations": {
                 "dimensions": [{"points": [[30, 40], [80, 40]], "offset_pt": 8, "confirmed": True},
                                {"edge": 1, "confirmed": True}],
                 "symbols": [{"kind": "water", "at": [75, 70], "confirmed": True}],
                 "grid": {"origin": [30, 40]}, "ruler": True}}]}

    def run_batch(self, spec, name="batch", status=0):
        config = self.root / "batch-spec.json"
        config.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        output = self.root / name
        errors = self.cli("batch-export", self.pdf, "--spec", config, "--output", output, status=status)
        return output, errors

    def test_suggests_closed_and_joined_paths_preserving_open_gap_and_rotation(self):
        first = self.candidates()
        self.assertEqual([item["method"] for item in first["candidates"]],
                         ["closed_path", "connected_linework"])
        self.assertEqual(first["candidates"][0]["bounds_pt"], [20, 20, 110, 125])
        self.assertTrue(all(not item["confirmed"] for item in first["candidates"]))
        self.assertEqual(self.candidates(2)["candidates"][0]["bounds_pt"], [55, 20, 160, 110])

    def test_batch_and_editable_overlays(self):
        spec = self.spec()
        second = deepcopy(spec["jobs"][0])
        second["id"] = "../second"
        second.pop("annotations")
        spec["jobs"].append(second)
        directory, _ = self.run_batch(spec)
        manifest = json.loads((directory / "batch.json").read_bytes())
        self.assertEqual(len(manifest["lots"]), 2)
        first = directory / "lot-001"
        for name, digest in manifest["lots"][0]["files"].items():
            self.assertEqual(digest, sha256((first / name).read_bytes()).hexdigest())
        details = json.loads((first / "annotations.json").read_bytes())
        self.assertEqual(details["dimensions"][0]["length_mm"], 2000)
        self.assertEqual(details["dimensions"][1]["length_mm"], 4200)
        self.assertEqual(details["grid"]["step_pt"], 25)
        self.assertEqual(details["ruler"]["length_mm"], 1000)
        self.assertIn("editable-overlay", (first / "annotated.svg").read_text())
        self.assertNotIn("editable-overlay", (first / "plan.svg").read_text())
        with pdf.open(first / "annotated.pdf") as document:
            self.assertFalse(document[0].get_images())
            self.assertIn("2000 mm", document[0].get_text())
        self.assertTrue((directory / "lot-002" / "plan.png").exists())

    def test_rejects_unconfirmed_symbol_without_delivering_partial_batch(self):
        spec = self.spec()
        second = deepcopy(spec["jobs"][0])
        second["id"] = "Second"
        second["annotations"]["symbols"][0]["confirmed"] = False
        spec["jobs"].append(second)
        folder, errors = self.run_batch(spec, status=2)
        self.assertIn("Engineering symbol requires explicit confirmation", errors)
        self.assertFalse(folder.exists())
        spec["jobs"][0]["scale_confirmed"] = False
        folder, errors = self.run_batch(spec, status=2)
        self.assertIn("scale must be explicitly confirmed", errors)
        self.assertFalse(folder.exists())

    def test_ceiling_requires_binding_to_same_geometry(self):
        spec = self.spec()
        spec["formats"] = ["pdf"]
        clean = deepcopy(spec)
        clean["jobs"][0].pop("annotations")
        earlier, _ = self.run_batch(clean, "earlier")
        crm = self.root / "CRM.xlsx"
        workbook = Workbook()
        workbook.active.append(["Код", "Потолок согласован, м"])
        workbook.active.append(["007", 3.2])
        workbook.save(crm)
        link = self.root / "link.json"
        old = earlier / "lot-001" / "manifest.json"
        self.cli("link-crm", crm, "--lot-manifest", old, "--sheet", "Sheet", "--key", "Код", "007",
                 "--field", "Потолок согласован, м", "--confirm-link", "--output", link)
        spec["jobs"][0]["annotations"]["ceiling"] = {
            "link": link.name, "lot_manifest": str(old.relative_to(self.root)),
            "field": "Потолок согласован, м", "unit": "m", "at": [75, 90]}
        later, _ = self.run_batch(spec)
        folder = later / "lot-001"
        self.assertFalse((folder / "plan.svg").exists())
        self.assertEqual(json.loads((folder / "annotations.json").read_bytes())["ceiling"]["mm"], 3200)
        spec["jobs"][0]["mm_per_pt"] = 41
        _, errors = self.run_batch(spec, "wrong-revision", status=2)
        self.assertIn("same source, page and lot geometry", errors)
