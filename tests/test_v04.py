from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

import ezdxf
import pymupdf as pdf

from planstudio.batch import digest
from planstudio.cli import main
from planstudio.furniture_import import import_library
from planstudio.source import load


def furniture_fixture(path):
    doc = ezdxf.new("R2018", units=ezdxf.units.MM)
    detail = doc.blocks.new("Опора")
    detail.add_circle((0, 0), 30)
    desk = doc.blocks.new("Стол", base_point=(100, 100, 0))
    desk.add_lwpolyline([(100, 100), (1300, 100), (1300, 700), (100, 700)], close=True)
    desk.add_blockref("Опора", (200, 200), dxfattribs={"xscale": 2, "rotation": 10})
    doc.saveas(path)


def floor_fixture(path):
    with pdf.open() as document:
        page = document.new_page(width=280, height=240)
        page.draw_rect((20, 20, 110, 125), width=0.8)
        page.draw_rect((120, 55, 225, 145), width=0.8)
        page.draw_rect((63, 54, 68, 61), width=0.8)
        document.save(path)


class V04Tests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.drawing = self.root / "Мебель.dxf"
        furniture_fixture(self.drawing)
        self.floor = self.root / "Этаж.pdf"
        floor_fixture(self.floor)
        self.selection = {"version": 1, "source_sha256": load(self.drawing).digest, "blocks": [
            {"id": "desk", "name": "Стол", "units_confirmed": True, "footprint_confirmed": True,
             "footprint_mm": [[0, 0], [1200, 0], [1200, 600], [0, 600]]},
        ]}
        self.library = self.root / "library.json"
        self.cli("import-furniture", self.drawing, "--spec", self.write("blocks.json", self.selection),
                 "--output", self.library)
        self.lot = self.export_lot("lot", [(20, 20), (110, 20), (110, 125), (20, 125)])
        self.constraint = {"id": "K1", "kind": "column", "confirmed": True,
                           "polygon": [[63, 54], [68, 54], [68, 61], [63, 61]]}
        self.spec = {
            "version": 1, "variant": "V1", "library_sha256": digest(self.library),
            "lot_manifest_sha256": digest(self.lot), "constraints": [self.constraint],
            "placements": [{"id": "A", "block": "desk", "at": [40, 70]},
                           {"id": "B", "copy_of": "A", "at": [50, 70]},
                           {"id": "C", "block": "desk", "snap_vertex": 3, "rotation_deg": 270}],
        }

    def write(self, name, data):
        path = self.root / name
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def cli(self, *args, status=0):
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
            result = main(list(map(str, args)))
        self.assertEqual(result, status, errors.getvalue())
        return errors.getvalue()

    def export_lot(self, identifier, vertices):
        args = [value for x, y in vertices for value in ("--vertex", x, y)]
        root = self.root / identifier
        self.cli("export", self.floor, "--page", 1, "--output", root, "--lot-id", identifier,
                 "--confirm-lot", "--wall", "axis", "--mm-per-pt", 40, *args)
        return root / "manifest.json"

    def furnish(self, spec, output, lot=None, status=0):
        return self.cli("furnish", self.floor, "--lot-manifest", lot or self.lot, "--library", self.library,
                        "--spec", spec, "--output", self.root / output, status=status)

    def test_import_preserves_metric_paths_and_rejects_bad_footprint(self):
        before = load(self.drawing).digest
        result = json.loads(self.library.read_bytes())["blocks"]["desk"]
        self.assertEqual(result["source_insunits"], 4)
        self.assertIn(["L", [[1200, 0]]], result["paths_mm"][0])
        self.assertTrue(any(command == "C" for command, _ in result["paths_mm"][1]))
        self.assertEqual(load(self.drawing).digest, before)
        self.selection["blocks"][0]["footprint_mm"][1] = [1000, 0]
        with self.assertRaisesRegex(ValueError, "outside its footprint"):
            import_library(load(self.drawing), self.selection)

    def test_variants_keep_base_and_report_collision_types(self):
        self.furnish(self.write("v1.json", self.spec), "variant-1")
        other = deepcopy(self.spec)
        other.update(variant="V2", placements=[{"id": "D", "block": "desk", "at": [80, 105],
                                                 "rotation_deg": 180}])
        self.furnish(self.write("v2.json", other), "variant-2")
        first, second = (self.root / item for item in ("variant-1", "variant-2"))
        self.assertEqual(digest(first / "base/plan.svg"), digest(second / "base/plan.svg"))
        self.assertEqual(digest(self.lot.parent / "plan.svg"), digest(first / "base/plan.svg"))
        report = json.loads((first / "furniture.json").read_bytes())
        self.assertEqual({issue["kind"] for issue in report["collisions"]},
                         {"outside_lot", "constraint_overlap", "furniture_overlap"})
        self.assertEqual(report["placements"][2]["at"], [110, 125])
        self.assertEqual(json.loads((second / "furniture.json").read_bytes())["collisions"], [])
        with pdf.open(first / "furniture-V1.pdf") as document:
            self.assertFalse(document[0].get_images())
            self.assertIn("ILLUSTRATIVE V1", document[0].get_text())
        self.assertNotEqual(digest(first / "furniture-V1.svg"), digest(second / "furniture-V2.svg"))

    def test_transfer_requires_matching_features_and_manual_review(self):
        target = self.export_lot("target", [(225, 55), (225, 145), (120, 145), (120, 55)])
        spec = self.write("source.json", self.spec)
        report = self.root / "proposed.json"
        registration = {
            "version": 1, "confirmed": True, "source_lot_manifest_sha256": digest(self.lot),
            "target_lot_manifest_sha256": digest(target), "tolerance_mm": 1,
            "source_anchors": [[20, 20], [110, 20]], "target_anchors": [[225, 55], [225, 145]],
            "source_reviewed_categories": ["entrance", "glazing", "column", "engineering"],
            "target_reviewed_categories": ["entrance", "glazing", "column", "engineering"],
            "target_constraints": [{**self.constraint, "polygon": [[191, 98], [191, 103], [184, 103], [184, 98]]}],
        }

        def transfer(status=0):
            return self.cli("transfer-furniture", "--lot-manifest", self.lot, "--target-lot-manifest",
                            target, "--library", self.library, "--spec", spec, "--registration",
                            self.write("registration.json", registration), "--output", report, status=status)

        transfer()
        proposal = json.loads(report.read_bytes())
        self.assertAlmostEqual(proposal["placements"][0]["at"][0], 175)
        self.assertAlmostEqual(proposal["placements"][0]["at"][1], 75)
        self.assertEqual(proposal["placements"][0]["rotation_deg"], 270)
        self.assertIn("requires explicit confirmation", self.furnish(report, "unconfirmed", target, status=2))
        self.assertFalse((self.root / "unconfirmed").exists())
        proposal["transfer"]["confirmed"] = True
        self.furnish(self.write("approved-transfer.json", proposal), "transferred", target)
        registration["target_constraints"][0]["polygon"][0][0] -= 2
        self.assertIn("Confirmed constraints do not match", transfer(status=2))
