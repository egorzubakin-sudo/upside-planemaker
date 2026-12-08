"""Reproducible command-line workflow."""
import argparse
import json
from pathlib import Path
import sys

from .render import Lot, export, preview, write_json
from .source import compare_reference, inspect, load


def read_profile(path, source):
    profile = json.loads(Path(path).read_text(encoding="utf-8"))
    if profile["version"] != 1 or profile["source_sha256"] != source.digest:
        raise ValueError("Layer preset is for a different source or schema")
    return profile["hidden_xrefs"]


def add_v02_commands(commands):
    for name in ("import-cad", "map-layers", "link-crm"):
        command = commands.add_parser(name)
        command.add_argument("source")
        command.add_argument("--member")
        command.add_argument("--output", required=True, type=Path)
        if name == "import-cad":
            command.add_argument("--layout")
            command.add_argument("--oda-converter", type=Path)
            command.add_argument("--oda-timeout", type=float, default=120)
        elif name == "map-layers":
            command.add_argument("--profile", required=True, type=Path)
        else:
            command.add_argument("--lot-manifest", required=True, type=Path)
            command.add_argument("--sheet", required=True)
            command.add_argument("--header-row", type=int, default=1)
            command.add_argument("--key", nargs=2, action="append", required=True,
                                 metavar=("COLUMN", "VALUE"))
            command.add_argument("--field", action="append", default=[])
            command.add_argument("--confirm-link", action="store_true", required=True)


def run_v02(args, source):
    if args.command == "import-cad":
        from .cad import import_cad

        native, summary = import_cad(source, args.layout, args.oda_converter, args.oda_timeout)
        args.output.mkdir(parents=True, exist_ok=False)
        (args.output / "source.dxf").write_bytes(native.data)
        write_json(args.output / "manifest.json", summary)
        return
    if args.command == "map-layers":
        from .layers import map_layers

        profile = json.loads(args.profile.read_text(encoding="utf-8"))
        result = map_layers(source, profile)
    else:
        from .crm import link_crm

        key_columns, key_values = zip(*args.key)
        result = link_crm(source, args.lot_manifest.read_bytes(), sheet=args.sheet,
                          header_row=args.header_row, key_columns=key_columns,
                          key_values=key_values, fields=args.field)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    write_json(args.output, result)


def add_v03_commands(commands):
    for name in ("suggest-lots", "batch-export"):
        command = commands.add_parser(name)
        command.add_argument("source")
        command.add_argument("--member")
        command.add_argument("--output", required=True, type=Path)
        if name == "batch-export":
            command.add_argument("--spec", required=True, type=Path)
        else:
            command.add_argument("--page", required=True, type=int)
            command.add_argument("--box", nargs=4, type=float)
            command.add_argument("--preset")
            command.add_argument("--hide", nargs="+", type=int, default=[])
            selection = command.add_mutually_exclusive_group(required=True)
            selection.add_argument("--layer-xref", type=int, action="append", default=[])
            selection.add_argument("--all-visible", action="store_true")
            command.add_argument("--min-area-pt2", type=float, default=100)
            command.add_argument("--preview-png", type=Path)


def run_v03(args, source):
    if args.command == "batch-export":
        from .batch import export_batch

        export_batch(source, args.spec, args.output)
        return
    from .contours import suggest

    hidden = sorted(set(args.hide + (read_profile(args.preset, source) if args.preset else [])))
    if args.preview_png is not None and args.preview_png.resolve() == args.output.resolve():
        raise ValueError("Candidate JSON and preview PNG must have separate paths")
    result = suggest(source, args.page, hidden, args.box, args.layer_xref,
                     args.min_area_pt2, args.preview_png)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    write_json(args.output, result)


def add_v04_commands(commands):
    for name in ("import-furniture", "furnish", "transfer-furniture"):
        command = commands.add_parser(name)
        command.add_argument("--spec", required=True, type=Path)
        command.add_argument("--output", required=True, type=Path)
        if name != "transfer-furniture":
            command.add_argument("source")
            command.add_argument("--member")
        if name != "import-furniture":
            command.add_argument("--lot-manifest", required=True, type=Path)
            command.add_argument("--library", required=True, type=Path)
        if name == "transfer-furniture":
            command.add_argument("--target-lot-manifest", required=True, type=Path)
            command.add_argument("--registration", required=True, type=Path)


def run_v04(args, source=None):
    if args.command == "furnish":
        from .furniture import furnish

        furnish(source, args.lot_manifest, args.library, args.spec, args.output)
        return
    if args.command == "transfer-furniture":
        from .furniture_transfer import transfer

        result = transfer(args.spec, args.lot_manifest, args.library,
                          args.target_lot_manifest, args.registration)
    else:
        from .furniture_import import import_library

        result = import_library(source, json.loads(args.spec.read_bytes()))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    write_json(args.output, result)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="planstudio")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("inspect", "preview", "export"):
        command = commands.add_parser(name)
        command.add_argument("source")
        command.add_argument("--member")
        command.add_argument("--output", required=True, type=Path)
        if name == "inspect":
            command.add_argument("--page", type=int, action="append", default=[])
            command.add_argument("--reference", type=Path)
            command.add_argument("--header-row", type=int, default=1)
            continue
        command.add_argument("--page", type=int, required=True)
        command.add_argument("--box", nargs=4, type=float, metavar=("X0", "Y0", "X1", "Y1"))
        command.add_argument("--hide", nargs="+", type=int, default=[])
        command.add_argument("--preset")
        command.add_argument("--dpi", type=float, default=96)
        if name == "export":
            command.add_argument("--formats", nargs="+", choices=("svg", "pdf", "png"),
                                 default=["svg", "pdf", "png"])
            command.add_argument("--lot-id")
            command.add_argument("--vertex", nargs=2, type=float, action="append", default=[])
            command.add_argument("--mm-per-pt", type=float)
            command.add_argument("--wall", choices=("inner", "axis", "outer"))
            command.add_argument("--confirm-lot", action="store_true")
            command.add_argument("--snap-pt", type=float, default=0)
            command.add_argument("--transparent", action="store_true")
    add_v02_commands(commands)
    add_v03_commands(commands)
    add_v04_commands(commands)
    args = parser.parse_args(argv)
    try:
        destination = args.output.resolve()
        protected = []
        for name in ("source", "reference", "profile", "lot_manifest", "oda_converter",
                     "spec", "preset", "library", "target_lot_manifest", "registration"):
            path = getattr(args, name, None)
            if path is not None:
                protected.append(Path(path))
        if any(destination == path.resolve() or
               (args.output.exists() and args.output.samefile(path)) for path in protected):
            raise ValueError("Output must be separate from the source and reference files")
        source = load(args.source, args.member) if hasattr(args, "source") else None
        if args.command in {"import-furniture", "furnish", "transfer-furniture"}:
            run_v04(args, source)
        elif args.command in {"import-cad", "map-layers", "link-crm"}:
            run_v02(args, source)
        elif args.command in {"suggest-lots", "batch-export"}:
            run_v03(args, source)
        elif args.command == "inspect":
            result = inspect(source, args.page, args.header_row)
            if args.reference:
                reference = json.loads(args.reference.read_text(encoding="utf-8"))
                result["reference_comparison"] = compare_reference(result, reference)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            write_json(args.output, result)
        else:
            hidden = sorted(set(args.hide + (read_profile(args.preset, source) if args.preset else [])))
            if args.command == "preview":
                preview(source, args.page, hidden, args.box, args.output, args.dpi)
            else:
                lot = None
                if any((args.lot_id, args.vertex, args.mm_per_pt is not None, args.wall,
                        args.confirm_lot, args.snap_pt)):
                    if not (args.confirm_lot and args.lot_id and args.vertex
                            and args.mm_per_pt is not None and args.wall):
                        raise ValueError("Provide vertices, lot ID, scale, wall rule and --confirm-lot")
                    lot = Lot(args.lot_id, tuple(map(tuple, args.vertex)), args.mm_per_pt, args.wall)
                export(source, args.page, hidden, args.box, lot, args.output, args.formats,
                       args.dpi, args.transparent, args.snap_pt)
    except Exception as error:
        print(f"planstudio: {error}", file=sys.stderr)
        return 2
    print(args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
