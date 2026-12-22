#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Rewrite the ``affectedVins`` lists in ``meridian_recalls.json`` for the re-VIN migration.

Spec: ADP `.kiro/specs/2026-09-30-cms-adp-convergence-stage1` task 2.5c.

## Modes

``--mode expand``
  Adds each mapped new VIN **next to** its old VIN in every ``affectedVins`` list.
  Used in Group 3 task 3.2b, before the vehicle-row anchor flip, so the recall
  route returns the same result for both old and new VINs during the migration
  window.  Idempotent: a second expand run is a no-op.

``--mode contract``
  Removes the old VINs, leaving only the new ones.
  Used after the anchor flip confirms success.  Idempotent.

## Safety

Writes to a **scratch path** (``--output``) unless ``--apply`` is passed.
``--apply`` writes back to the **source** file in-place.  Key ordering and
JSON formatting (2-space indent) are preserved.

## Usage

    # Show what expand would do (dry-run, stdout):
    python3 rewrite_meridian_recall_affected_vins.py --mode expand --dry-run

    # Write to a scratch file (default — does not touch the original):
    python3 rewrite_meridian_recall_affected_vins.py --mode expand \\
        --output /tmp/meridian_recalls_expanded.json

    # In-place expand (Group 3 task 3.2b):
    python3 rewrite_meridian_recall_affected_vins.py --mode expand --apply

    # Contract (clean up after anchor flip):
    python3 rewrite_meridian_recall_affected_vins.py --mode contract --apply
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from revin_map import is_legacy_vin, new_vin  # noqa: E402

# Default feed path — the file this script manages.
_FEED_PATH = Path(__file__).resolve().parent.parent.parent / (
    "modules/cms_ui/source/handlers/main_api/meridian_recalls.json"
)


def _rewrite_feed(
    records: list[dict],
    mode: str,
) -> tuple[list[dict], int]:
    """Return (rewritten_records, n_vins_changed).

    ``mode`` is ``'expand'`` or ``'contract'``.
    """
    changed = 0
    out = []
    for record in records:
        vins: list[str] = record.get("affectedVins", [])
        # Pre-compute the full set of legacy and already-mapped VINs in this record.
        legacy_in_record: set[str] = set()
        mapped_in_record: set[str] = set()
        for vin in vins:
            if is_legacy_vin(vin):
                legacy_in_record.add(vin)
                mapped_in_record.add(new_vin(vin))

        new_vins: list[str] = []
        emitted: set[str] = set()
        for vin in vins:
            if vin in emitted:
                continue  # deduplicate
            if is_legacy_vin(vin):
                mapped = new_vin(vin)
                if mode == "expand":
                    new_vins.append(vin)
                    emitted.add(vin)
                    if mapped not in emitted:
                        # Only count as changed if the mapped VIN was not already
                        # present in the ORIGINAL list (idempotency guard).
                        if mapped not in set(vins):
                            changed += 1
                        new_vins.append(mapped)
                        emitted.add(mapped)
                elif mode == "contract":
                    # Drop the old VIN; emit the mapped one instead.
                    if mapped not in emitted:
                        new_vins.append(mapped)
                        emitted.add(mapped)
                    changed += 1  # old VIN removed
            else:
                # Non-legacy VIN: emit if not already emitted.
                new_vins.append(vin)
                emitted.add(vin)

        record_out = {k: v for k, v in record.items() if k != "affectedVins"}
        record_out["affectedVins"] = new_vins
        out.append(record_out)
    return out, changed


def _encode_record(record: dict) -> str:
    """Serialize a single recall record preserving compact inline arrays.

    ``affectedVins`` is serialised as a multi-line indented array (as it
    already is in the committed feed). Every other list (e.g. ``models``)
    stays on a single inline line, matching the feed's own style.
    """
    lines = ["{"]
    keys = list(record.keys())
    for i, k in enumerate(keys):
        v = record[k]
        comma = "," if i < len(keys) - 1 else ""
        if k == "affectedVins" and isinstance(v, list):
            if not v:
                lines.append(f'    {json.dumps(k)}: []{comma}')
            else:
                lines.append(f'    {json.dumps(k)}: [')
                for j, vin in enumerate(v):
                    vin_comma = "," if j < len(v) - 1 else ""
                    lines.append(f'      {json.dumps(vin)}{vin_comma}')
                lines.append(f'    ]{comma}')
        elif isinstance(v, list):
            # Compact inline array for models, etc.
            lines.append(f'    {json.dumps(k)}: {json.dumps(v, ensure_ascii=False)}{comma}')
        elif isinstance(v, str):
            lines.append(f'    {json.dumps(k)}: {json.dumps(v, ensure_ascii=False)}{comma}')
        else:
            lines.append(f'    {json.dumps(k)}: {json.dumps(v, ensure_ascii=False)}{comma}')
    lines.append("  }")
    return "\n".join(lines)


def rewrite_feed_from_text(
    text: str,
    mode: str,
) -> tuple[str, int]:
    """Parse ``text`` as JSON, apply the rewrite, return (new_json_text, n_changed).

    Formatting contract: ``models`` and other list fields are kept compact
    (inline) as in the original feed; only ``affectedVins`` is multi-line.
    """
    records = json.loads(text)
    new_records, changed = _rewrite_feed(records, mode)
    encoded = ",\n  ".join(_encode_record(r) for r in new_records)
    return "[\n  " + encoded + "\n]\n", changed


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Rewrite meridian_recalls.json affectedVins for the re-VIN migration "
            "(spec ADP 2026-09-30-cms-adp-convergence-stage1 task 2.5c)"
        )
    )
    parser.add_argument(
        "--mode",
        required=True,
        choices=["expand", "contract"],
        help="expand: add new VINs next to old; contract: remove old VINs",
    )
    parser.add_argument(
        "--feed",
        default=str(_FEED_PATH),
        help=f"Path to meridian_recalls.json (default: {_FEED_PATH})",
    )
    parser.add_argument(
        "--output",
        default=None,
        help=(
            "Write to this path instead of the source file. "
            "Use --apply to write back in-place."
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write back to --feed in-place (default: write to --output or dry-run)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would change without writing anywhere",
    )

    args = parser.parse_args(argv)

    feed_path = Path(args.feed)
    if not feed_path.exists():
        print(f"ERROR: feed file not found: {feed_path}", file=sys.stderr)
        sys.exit(1)

    original = feed_path.read_text(encoding="utf-8")
    new_text, changed = rewrite_feed_from_text(original, args.mode)

    if changed == 0:
        print(f"No changes needed (mode={args.mode!r}; feed is already in the target state).")
        return

    print(f"Mode:    {args.mode!r}")
    print(f"Changed: {changed} VIN insertion(s)/removal(s) across the feed")

    if args.dry_run:
        print("Dry-run — no file written.")
        return

    if args.apply:
        feed_path.write_text(new_text, encoding="utf-8")
        print(f"Written:  {feed_path} (in-place)")
    elif args.output:
        out_path = Path(args.output)
        out_path.write_text(new_text, encoding="utf-8")
        print(f"Written:  {out_path}")
    else:
        print("(No --output or --apply specified — printing to stdout)")
        sys.stdout.write(new_text)


if __name__ == "__main__":
    main()
