"""Import estimated Values for merged wb items and their ADO work items."""

import argparse
import re
import sys
from collections import Counter, defaultdict
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from runner import UsageError
from wb import ado, intake, state

HEADER = ("wb_id", "ado", "repo", "title", "tier", "merged", "points", "category", "reason", "estimated")
HAS_VALUE = "skipped (has a Value)"


def _rows(path: str):
    from wb import cli

    try:
        with Path(path).open(encoding="utf-8") as file:
            lines = file.readlines()
    except (OSError, ValueError):
        raise UsageError(f"cannot read {path}") from None
    if not lines or tuple(lines[0].rstrip("\n").split("\t")) != HEADER:
        raise UsageError("bad header")
    if len(lines) == 1:
        raise UsageError("no row")

    rows, seen = [], set()
    for number, line in enumerate(lines[1:], 2):
        fields = line.rstrip("\n").split("\t")
        if len(fields) != len(HEADER):
            raise UsageError(f"bad row {number} (fields)")
        item, ado_id, _, _, _, _, points, category, reason, estimated = fields
        checks = (
            ("wb_id", state.ITEM_ID.fullmatch(item) and item not in seen),
            ("ado", re.fullmatch(r"[1-9][0-9]*", ado_id)),
            ("points", re.fullmatch(r"10|[1-9]", points)),
            ("category", category in intake.VALUE_CATEGORIES),
        )
        for column, valid in checks:
            if not valid:
                raise UsageError(f"bad row {number} ({column})")
        try:
            reason = cli._text(reason)
        except argparse.ArgumentTypeError:
            raise UsageError(f"bad row {number} (reason)") from None
        if estimated != "estimated":
            raise UsageError(f"bad row {number} (estimated)")
        seen.add(item)
        rows.append((item, ado_id, int(points), category, reason))
    return rows


def part_points(points):
    return max(points)


def _wb_row(cfg, personas, item, points, category, reason, dry_run):
    from wb import cli

    try:
        st = state.load(cfg, item)
        if isinstance(st.get("value"), dict):
            return HAS_VALUE
        if dry_run:
            if not st["records"].get("merge"):
                return f"failed (item {item} has no merge record)"
            return "would write"
    except UsageError as exc:
        if dry_run:
            return f"failed ({str(exc).splitlines()[0]})"

    with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
        try:
            code = cli.main(["record", item, "value", "--points", str(points), "--category", category,
                             f"--reason={reason}", "--estimated"], cfg=cfg, personas=personas)
        except SystemExit:
            return "failed (record usage error)"
        except OSError as exc:
            return f"failed ({exc.strerror or type(exc).__name__})"
    if code == 0:
        return "written"
    prefix = f"WB: RECORD REFUSE {item} - "
    why = next((line[len(prefix):] for line in out.getvalue().splitlines() if line.startswith(prefix)), None)
    if why is None:
        why = next((line[4:] for line in err.getvalue().splitlines() if line.startswith("wb: ")), "record failed")
    if why == f"item {item} has a value that is not estimated":
        return HAS_VALUE
    return f"failed ({why})"


def command(args, cfg, personas):
    try:
        rows = _rows(args.tsv)
    except UsageError as exc:
        print(f"IMPORT: {exc}", file=sys.stderr)
        return 2
    try:
        settings = ado.settings(cfg)
        if settings is None:
            raise ado.Failed("off")
        token = ado._token(settings["token_file"])
    except (ado.Failed, ValueError) as exc:
        why = str(exc) if isinstance(exc, ado.Failed) else "config: token_file"
        print(f"IMPORT: ado {why}", file=sys.stderr)
        return 2

    wb_counts, ado_counts = Counter(), Counter()
    points_by_id = defaultdict(list)
    written = "would write" if args.dry_run else "written"
    for item, ado_id, points, category, reason in rows:
        result = _wb_row(cfg, personas, item, points, category, reason, args.dry_run)
        status = result.split(" (")[0]
        print(f"WB: {item} {result}")
        wb_counts[status] += 1
        points_by_id[ado_id].append(points)

    for ado_id in sorted(points_by_id, key=int):
        points = part_points(points_by_id[ado_id])
        try:
            changed = ado.import_estimated_value(settings, token, ado_id, points, dry_run=args.dry_run)
        except Exception as exc:  # as ado.business_value: 1 bad item must not stop the import half done
            why = exc if isinstance(exc, ado.Failed) else f"error: {type(exc).__name__}"
            print(f"ADO: {ado_id} failed ({ado.clean(why, token)})")
            ado_counts["failed"] += 1
        else:
            if changed:
                print(f"ADO: {ado_id} {written} {points}")
                ado_counts[written] += 1
            else:
                print(f"ADO: {ado_id} skipped (has a Business Value)")
                ado_counts["skipped"] += 1
    wb, remote = (f"{written} {counts[written]}, skipped {counts['skipped']}, failed {counts['failed']}"
                  for counts in (wb_counts, ado_counts))
    print(f"IMPORT: wb {wb}; ADO {remote}")
    return int(bool(wb_counts["failed"] or ado_counts["failed"]))
