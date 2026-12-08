"""Opt-in integration test using a pilot PSPLAN with a confirmed lot and a synthetic DXF."""
from pathlib import Path
import sys
import time
from PySide6 import QtCore as C, QtWidgets as W
from planstudio.gui import Studio, ExportDialog

# QA only: scale and DXF are fixtures; the real PDF does not confirm the scale.
app=W.QApplication([])
studio=Studio()
studio.show()
errors=[]
studio.worker.problem.disconnect()
studio.worker.problem.connect(errors.append)
studio.problem=errors.append
source, output = (Path(arg).resolve() for arg in sys.argv[1:])
output.mkdir(parents=True, exist_ok=True)
def wait(predicate):
    until=time.monotonic()+35
    while not predicate():
        app.processEvents()
        if errors: raise RuntimeError(errors)
        assert time.monotonic()<until
        time.sleep(.015)
studio.open_project(str(source))
wait(lambda: studio.base_item is not None)
lot=studio.active()['lots'][0]
studio.current_lot=lot['id']
studio.refresh_tree()
studio.scale.setValue(40)
studio.save_scale()
studio.change_variant(1)
studio.edit_annotation("dimensions",{"points":[[265,270],[345,270]],"confirmed":True})
wait(lambda: "annotations" in lot['variants'][1])
assert len(lot['variants'][1]['annotations']['dimensions'])==1
from planstudio.editor_variants import furniture_entries
from planstudio.source import load
from test_v04 import furniture_fixture
drawing = output / "fixture-furniture.dxf"
furniture_fixture(drawing)
entry=next(item for item in furniture_entries(load(drawing)) if item["name"]=="Стол")
studio.worker.submit("furniture_import",{"path":str(drawing),"entry":entry},studio.save_furniture)
wait(lambda: entry["id"] in studio.project.get("library",{}))
studio.change_variant(2)
studio.drop_furniture(entry["id"],[275,298])
studio.change_variant(3)
studio.drop_furniture(entry["id"],[380,325])
wait(lambda: not studio.worker.pending and not studio.preview_timer.isActive())
assert lot['variants'][2]['placements'][0]['at']!=lot['variants'][3]['placements'][0]['at']
dialog=ExportDialog(studio)
for i in range(dialog.targets.count()):
    item=dialog.targets.item(i)
    payload=item.data(C.Qt.ItemDataRole.UserRole)
    item.setCheckState(C.Qt.CheckState.Checked if payload["lot"] else C.Qt.CheckState.Unchecked)
dialog.directory.setText(str(output.resolve()))
dialog.start.click()
wait(lambda: hasattr(dialog,'export_report'))
report=dialog.export_report
assert report['status']=='complete',report
assert len(report['items'])==12
assert {row['variant_id'] for row in report['items']}=={'A','B','V1','V2'}
assert any(row['variant_review'].get('furniture') for row in report['items'])
assert any(row['variant_review'].get('annotations') for row in report['items'])
dialog.close()
path=str(output.resolve()/'fixture-variants.psplan')
studio.save_project(path)
wait(lambda: not studio.dirty)
studio.close()
print('Real PDF + synthetic DXF and scale: four independent variants, 12 exports.')
