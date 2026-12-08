import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from planstudio.editor_project import check_style, default_design, floor, new_project, read_project, write_project
from planstudio.editor_worker import assign_ids, geometry_signature, style_svg


class EditorProjectTests(unittest.TestCase):
    def test_roundtrip_keeps_geometry_and_document_rules_out_of_design(self):
        source = b"example-source"
        model = new_project("Test.pdf", hashlib.sha256(source).hexdigest())
        first = floor(model, 1)
        first.update(scale_mm_per_pt=40, assignments={"psobj-1": "Стены"}, hidden=[12])
        first["lots"].append({"name": "A", "vertices": [[1, 1], [3, 1], [3, 3]], "confirmed": True})
        first["variants"].append({"id": "1", "name": "B", "overrides": {"psobj-1": {"visible": False}}})
        geometry = {"a" * 64: b"<svg/>"}
        with tempfile.TemporaryDirectory() as output:
            path = Path(output, "example.psplan")
            write_project(path, model, source, geometry)
            self.assertEqual(read_project(path), (model, source, geometry))
            self.assertNotIn("assignments", model["design_code"])
            with ZipFile(path, "a") as archive:
                archive.writestr("../foreign.svg", "<svg/>")
            with self.assertRaisesRegex(ValueError, "Недопустимый"):
                read_project(path)

    def test_legacy_project_migrates_without_changing_lot_geometry(self):
        source = b"v1-source"
        model = new_project("Test.pdf", hashlib.sha256(source).hexdigest())
        first = floor(model, 1)
        first["lots"].append({"name": "A", "vertices": [[1, 1], [3, 1], [3, 3]], "confirmed": True})
        model["floors"] = model.pop("building")["floors"]
        model["version"] = 1
        with tempfile.TemporaryDirectory() as output:
            path = Path(output, "example.psplan")
            with ZipFile(path, "w") as archive:
                archive.writestr("source.pdf", source)
                archive.writestr("project.json", json.dumps(model))
            restored, original, _ = read_project(path)
            self.assertEqual(restored["version"], 2)
            self.assertEqual(original, source)
            lot = floor(restored, 1)["lots"][0]
            self.assertEqual(lot["vertices"], first["lots"][0]["vertices"])
            self.assertEqual(lot["id"], "lot-1")
            self.assertIsNone(lot["crm"])

    def test_adjacent_hidden_paths_are_all_removed(self):
        svg = ET.fromstring('<svg xmlns="http://www.w3.org/2000/svg"><g>'
                            '<path d="M0 0 L6 6"/><path d="M1 1 L7 7"/>'
                            '<path d="M9 9 L10 10"/></g></svg>')
        first, second, third = assign_ids(svg)
        hidden = {key: {"visible": False} for key in (first, second)}
        result = style_svg(ET.tostring(svg), default_design(), {}, hidden, {})
        self.assertEqual(list(geometry_signature(result)), [third])

    def test_style_keeps_geometry_and_moves_object_between_clipped_groups(self):
        base = ET.fromstring('''<svg xmlns="http://www.w3.org/2000/svg"><defs/>
            <g transform="translate(2)" clip-path="url(#clip)">
              <path d="M0 0 L6 6" stroke="black"/>
            </g>
            <g transform="scale(2)"><path d="M2 3 L4 5"/></g>
            </svg>''')
        first, second = assign_ids(base)
        design = default_design()
        design["categories"]["Стены"] = {"order": 10, "stroke": "#447788", "width": 2.5,
                                         "fill": "#ddecfa", "opacity": .5}
        styled = style_svg(ET.tostring(base), design, {first: "Стены"}, {}, {})
        self.assertEqual(geometry_signature(styled), geometry_signature(base))
        paths = list(styled.iter("{http://www.w3.org/2000/svg}path"))
        self.assertEqual([path.get("id") for path in paths], [second, first])
        self.assertEqual(paths[1].get("fill"), "#ddecfa")
        self.assertEqual(paths[1].get("stroke-width"), "2.5")
        with self.assertRaises(ValueError):
            check_style({"stroke": "url(https://example.org/)"})
