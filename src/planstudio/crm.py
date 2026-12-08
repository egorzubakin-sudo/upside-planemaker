"""Link an exported lot to one exact, explicitly confirmed CRM key."""
from hashlib import sha256
from io import BytesIO
import json
import zipfile

from openpyxl import load_workbook

from .source import checked_members


def link_crm(source, lot_manifest_bytes, *, sheet, header_row, key_columns, key_values, fields):
    if source.suffix != ".xlsx" or not 1 <= header_row <= 1_048_576:
        raise ValueError("Expected an XLSX and a positive Excel header row")
    if len(key_columns) != len(key_values) or not key_columns or len(set(key_columns)) != len(key_columns):
        raise ValueError("Provide one value per distinct key column")
    if any(not value or not value.strip() for value in key_values):
        raise ValueError("CRM key values must be nonempty")
    if len(set(fields)) != len(fields):
        raise ValueError("CRM field names must be distinct")
    manifest = json.loads(lot_manifest_bytes)
    lot = manifest.get("lot")
    if manifest.get("status") != "internal_review_only" or not isinstance(lot, dict) or not lot.get("identifier"):
        raise ValueError("Link an exported, confirmed lot using its manifest.json")
    with zipfile.ZipFile(BytesIO(source.data)) as archive:
        checked_members(archive)
    # Formula keys are deliberately rejected, even when a cached value exists.
    workbook = load_workbook(BytesIO(source.data), read_only=True, data_only=False, keep_links=False)
    try:
        if sheet not in workbook.sheetnames:
            raise ValueError(f"Unknown CRM sheet {sheet!r}")
        rows = workbook[sheet].iter_rows(min_row=header_row)
        headers = [cell.value for cell in next(rows, ())]
        selected = {}
        for column in dict.fromkeys([*key_columns, *fields]):
            indices = [index for index, value in enumerate(headers) if value == column]
            if len(indices) != 1:
                raise ValueError(f"CRM header must occur exactly once: {column!r}")
            selected[column] = indices[0]

        matched = None
        for number, row in enumerate(rows, start=header_row + 1):
            values = [row[selected[column]] for column in key_columns]
            if any(cell.data_type in {"f", "e"} or cell.value is None or isinstance(cell.value, bool)
                   for cell in values):
                continue
            if tuple(str(cell.value) for cell in values) != tuple(key_values):
                continue
            if matched is not None:
                raise ValueError(f"CRM key is ambiguous (rows {matched['row']} and {number})")
            data = {}
            for field in fields:
                cell = row[selected[field]]
                if cell.data_type in {"f", "e"}:
                    raise ValueError(f"Requested CRM field is a formula or error: {field!r}")
                value = cell.value
                data[field] = value.isoformat() if hasattr(value, "isoformat") else value
            matched = {"row": number, "fields": data}
        if matched is None:
            raise ValueError("No row matched the exact CRM key")
    finally:
        workbook.close()
    return {
        "status": "confirmed_link_internal_review_only", "lot_id": lot["identifier"],
        "lot_manifest_sha256": sha256(lot_manifest_bytes).hexdigest(),
        "plan_source_sha256": manifest["source_sha256"], "plan_page_1_based": manifest["page_1_based"],
        "crm": {"source": source.name, "source_sha256": source.digest, "sheet": sheet,
                "header_row": header_row, "key": dict(zip(key_columns, key_values)), **matched},
    }
