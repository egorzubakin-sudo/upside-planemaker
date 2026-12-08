from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import ezdxf
from ezdxf.math import Matrix44
from openpyxl import Workbook

from planstudio.cad import import_cad
from planstudio.cli import main
from planstudio.source import Source, load
from test_mvp import fixture


def cad_fixture(path):
    doc = ezdxf.new("R2018", units=ezdxf.units.MM)
    doc.layers.new("Стены")
    leaf = doc.blocks.new("Окно", base_point=(1, 0, 0))
    leaf.units = ezdxf.units.CM
    leaf.add_arc((2, 0), 0.2, 0, 90)
    parent = doc.blocks.new("Фасад")
    parent.add_blockref("Окно", (3, 0), dxfattribs={"xscale": 2, "yscale": 3})
    insert = doc.modelspace().add_blockref(
        "Фасад", (10, 0), dxfattribs={"rotation": 90, "xscale": 2, "layer": "Стены"}
    )
    insert.grid((1, 2), (0, 5))
    doc.layouts.new("Лист 02").add_line((0, 0), (1, 2))
    doc.saveas(path)


class V02Tests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def cli(self, *args, status=0):
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
            result = main(list(map(str, args)))
        self.assertEqual(result, status, errors.getvalue())
        return errors.getvalue()

    def test_import_cad_preserves_native_and_composes_nested_arrays(self):
        path = self.root / "Этаж.dxf"
        cad_fixture(path)
        archive = self.root / "Планы.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zipped:
            zipped.write(path, "Подложки/Этаж.dxf")
        output = self.root / "cad"
        self.cli("import-cad", archive, "--layout", "Model", "--output", output)
        self.assertEqual(path.read_bytes(), (output / "source.dxf").read_bytes())
        out = json.loads((output / "manifest.json").read_text())
        self.assertEqual(out["drawing_units"]["mm_per_unit"], 1)
        self.assertEqual({b["name"]: b["units"]["mm_per_unit"] for b in out["blocks"]}["Окно"], 10)
        model, = out["layouts"]
        nested = [entry for entry in model["placements"] if entry["block"] == "Окно"]
        self.assertEqual(len(nested), 2)
        for instance, placement in enumerate(nested):
            self.assertEqual(placement["path"][0]["instance"], instance)
            self.assertEqual(placement["effective_layer"], "Стены")
            point = Matrix44(placement["local_to_layout_matrix"]).transform((2, 0, 0))
            self.assertTrue(point.isclose((10, 10 + 5 * instance, 0)), point)
        self.assertEqual(model["expanded_types"]["ARC"], 2)
        audit = self.root / "audit.json"
        self.cli("inspect", path, "--output", audit)
        self.assertIn("Лист 02", json.loads(audit.read_text())["available_layouts"])

    def test_dwg_converter_contract_and_wrong_output(self):
        dxf = self.root / "fixture.dxf"
        cad_fixture(dxf)
        dwg = Source("Этаж.dwg", b"AC1032fixture")
        converter = self.root / "ODAFileConverter"
        converter.touch()

        def mock_converter(args, **kwargs):
            self.assertEqual(Path(args[1], "drawing.dwg").read_bytes(), dwg.data)
            self.assertEqual(args[3:], ["ACAD2018", "DXF", "0", "0", "drawing.dwg"])
            self.assertEqual(kwargs["timeout"], 12)
            Path(args[2], "drawing.dxf").write_bytes(dxf.read_bytes())
            return type("Result", (), {"returncode": 0})()

        with patch("planstudio.cad.subprocess.run", side_effect=mock_converter):
            native, manifest = import_cad(dwg, "Model", converter, 12)
            self.assertEqual(native.data, dxf.read_bytes())
            self.assertEqual(manifest["conversion"]["source_version"], "AC1032")
            ezdxf.new("R2013").saveas(dxf)
            with self.assertRaisesRegex(ValueError, "AC1032"):
                import_cad(dwg, "Model", converter, 12)
        with self.assertRaisesRegex(ValueError, "requires --oda-converter"):
            import_cad(dwg, "Model")

    def test_layer_profile_xref_precedence_unknown_and_protected_layer(self):
        path = self.root / "План.pdf"
        base, first, second, _ = fixture(path)
        profile = self.root / "profile.json"
        profile.write_text(json.dumps({"version": 1, "source_sha256": load(path).digest, "rules": [
            {"name": "0", "category": "structure", "visibility": "hide"},
            {"name": "Оси", "category": "axes", "visibility": "hide"},
            {"xref": second, "category": "retain"},
        ]}), encoding="utf-8")
        mapping = self.root / "mapping.json"
        self.cli("map-layers", path, "--profile", profile, "--output", mapping)
        report = json.loads(mapping.read_text())
        self.assertEqual(report["hidden_xrefs"], [first])
        layers = {row["xref"]: row for row in report["layers"]}
        self.assertTrue(layers[base]["protected_layer_0"])
        self.assertEqual(layers[second]["category"], "retain")
        self.assertEqual(layers[second]["visibility"], "keep")
        self.assertEqual(sum(layer["category"] == "unknown_review" for layer in layers.values()), 1)
        preview = self.root / "preview"
        self.cli("preview", path, "--page", 1, "--preset", mapping, "--output", preview)
        self.assertTrue(json.loads((preview / "preview.json").read_text())["retained_geometry_matches"])

    def test_dxf_layer_names_follow_cad_case_semantics(self):
        path = self.root / "cad.dxf"
        cad_fixture(path)
        profile = self.root / "profile.json"
        profile.write_text(json.dumps({"version": 1, "rules": [
            {"name": "стены", "category": "structure"}
        ]}))
        mapping = self.root / "mapping.json"
        self.cli("map-layers", path, "--profile", profile, "--output", mapping)
        report = json.loads(mapping.read_text())
        self.assertEqual(report["unmatched_names"], [])
        self.assertEqual({row["name"]: row["category"] for row in report["layers"]}["Стены"], "structure")

    def test_crm_explicit_composite_key_and_ambiguous_match(self):
        pdf = self.root / "floor.pdf"
        fixture(pdf)
        lot = self.root / "lot"
        self.cli("export", pdf, "--page", 1, "--lot-id", "Ручной контур A", "--confirm-lot",
                 "--mm-per-pt", 40, "--wall", "axis", "--vertex", 20, 20, "--vertex", 100, 20,
                 "--vertex", 20, 100, "--formats", "svg", "pdf", "--output", lot)
        manifest = json.loads((lot / "manifest.json").read_text())
        self.assertIn("max_channel_mean", manifest["svg_appearance_check_144dpi"])
        self.assertIn("max_channel_mean", manifest["vector_appearance_check_144dpi"])
        path = self.root / "CRM.xlsx"
        book = Workbook()
        sheet = book.active
        sheet.title = "Лоты"
        sheet.append(["Корпус", "Код", "Площадь ДКПБВ", "Внутреннее поле"])
        sheet.append(["А", "007", 80.5, "скрыто"])
        sheet.append(["Б", "007", 61.0, "скрыто"])
        sheet.append(["А", 7, 42, "скрыто"])
        book.save(path)
        out = self.root / "link.json"
        args = ("link-crm", path, "--lot-manifest", lot / "manifest.json", "--sheet", "Лоты",
                "--key", "Корпус", "А", "--key", "Код", "007", "--field", "Площадь ДКПБВ",
                "--confirm-link")
        self.cli(*args, "--output", out)
        result = json.loads(out.read_text())
        self.assertEqual(result["crm"]["row"], 2)
        self.assertEqual(result["crm"]["fields"], {"Площадь ДКПБВ": 80.5})
        self.assertEqual(result["lot_id"], "Ручной контур A")
        sheet.append(["А", "007", 100])
        book.save(path)
        rejected = self.root / "rejected.json"
        self.assertIn("ambiguous", self.cli(*args, "--output", rejected, status=2))
        self.assertFalse(rejected.exists())

    def test_unitless_xref_and_recursive_block(self):
        drawing = ezdxf.new("R2018", units=0)
        drawing.add_xref_def("external.dxf", "External")
        drawing.modelspace().add_blockref("External", (0, 0))
        path = self.root / "xref.dxf"
        drawing.saveas(path)
        _, manifest = import_cad(load(path), "Model")
        self.assertIsNone(manifest["drawing_units"]["mm_per_unit"])
        self.assertTrue(manifest["layouts"][0]["placements"][0]["external_reference"])
        drawing.blocks.new("Loop").add_blockref("Loop", (0, 0))
        drawing.modelspace().add_blockref("Loop", (0, 0))
        drawing.saveas(path)
        with self.assertRaisesRegex(ValueError, "Recursive"):
            import_cad(load(path), "Model")

    def test_mirrored_insert_in_ocs(self):
        drawing = ezdxf.new("R2018")
        unit = drawing.blocks.new("Unit")
        unit.add_line((0, 0), (1, 0))
        drawing.modelspace().add_blockref(
            "Unit", (10, 2, 0), dxfattribs={"xscale": -2, "extrusion": (0, 0, -1)}
        )
        path = self.root / "mirror.dxf"
        drawing.saveas(path)
        _, manifest = import_cad(load(path), "Model")
        placement, = manifest["layouts"][0]["placements"]
        matrix = Matrix44(placement["local_to_layout_matrix"])
        self.assertTrue(matrix.transform((0, 0, 0)).isclose((-10, 2, 0)))
        self.assertTrue(matrix.transform((1, 0, 0)).isclose((-8, 2, 0)))
