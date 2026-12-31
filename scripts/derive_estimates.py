"""Derive the NUTS 2027 estimates CSV from the NUTS 2024 one.

Each 2024 estimate is handled in this order:

1. the code now has an exact 2027 TERCET row -> dropped, no longer needed;
2. its region kept its code and its postal codes -> kept as is;
3. its region was recoded one-to-one -> translated to the new code;
4. its region was split -> assigned only if the closest postal codes of the old
   region (longest shared prefix, at least two characters) all went to the same
   new region, and never with more than medium confidence; otherwise dropped.

"Recoded" and "split" are read from the postal codes both TERCET releases share,
so no separate correspondence table is needed. Dropped codes still get an answer
from the runtime prefix estimation, with a confidence that reflects it.

    PC2NUTS_NUTS_VERSIONS=2027,2024 PC2NUTS_NSPL_URL= python -m scripts.derive_estimates
"""

from __future__ import annotations

import csv
import sys
from collections import Counter, defaultdict
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.data_loader import normalize_postal_code  # noqa: E402

# Share of a region's postal codes that must have gone to one 2027 region for it
# to count as the successor. Below 1.0 because a few border codes move in every
# TERCET release, whether or not the region changed.
DOMINANT = 0.95
MIN_PREFIX = 2

Lookup = dict[tuple[str, str], str]


def derive(rows: list[dict], old: Lookup, new: Lookup, regions: set[str]) -> tuple[list[dict], Counter]:
    """Return the 2027 rows and a count per outcome. `regions` = valid 2027 codes."""
    moved: dict[str, dict[str, str]] = defaultdict(dict)  # old NUTS3 -> postal code -> new NUTS3
    for (cc, pc), nuts3 in old.items():
        if (cc, pc) in new:
            moved[nuts3][pc] = new[(cc, pc)]

    out: list[dict] = []
    stats: Counter = Counter()
    for row in rows:
        cc = row["COUNTRY_CODE"].strip().upper()
        pc = normalize_postal_code(row["POSTAL_CODE"])
        nuts3 = row["ESTIMATED_NUTS3"].strip()
        if (cc, pc) in new:
            stats["exact in 2027"] += 1
            continue
        went = moved.get(nuts3, {})
        winner, count = Counter(went.values()).most_common(1)[0] if went else (nuts3, 0)
        confidence = row["CONFIDENCE"]
        if not went or count / len(went) >= DOMINANT:
            target = winner
            outcome = "kept" if target == nuts3 else "translated"
        else:
            target = _closest(pc, went)
            outcome = "kept" if target == nuts3 else "split, assigned"
            if target != nuts3 and confidence.strip().lower() == "high":
                confidence = "medium"
        if target is None or target not in regions:
            stats["dropped"] += 1
            continue
        stats[outcome] += 1
        out.append(
            {
                **row,
                "ESTIMATED_NUTS3": target,
                "ESTIMATED_NUTS2": target[:4],
                "ESTIMATED_NUTS1": target[:3],
                "CONFIDENCE": confidence,
            }
        )
    return out, stats


def _closest(pc: str, went: dict[str, str]) -> str | None:
    """The one region all of the longest-prefix neighbours went to, or None."""
    for length in range(len(pc), MIN_PREFIX - 1, -1):
        targets = {n for code, n in went.items() if code[:length] == pc[:length]}
        if targets:
            return targets.pop() if len(targets) == 1 else None
    return None


def main() -> None:
    from app.config import settings
    from app.data_loader import dataset, load_data

    load_data()
    source, target = (PROJECT_ROOT / settings.estimates_path(v).name for v in ("2024", "2027"))
    with open(source, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        fields = list(reader.fieldnames or [])
        rows = list(reader)
    old, new = dataset("2024"), dataset("2027")
    missing = {cc for cc, _ in old.lookup} - {cc for cc, _ in new.lookup} - {"UK"}
    if missing:
        # Rows whose region still exists are kept; any that turn out to have an
        # exact 2027 row are discarded when the service loads the file.
        print(f"WARNING: no 2027 postal codes for {sorted(missing)}", file=sys.stderr)
    out, stats = derive(rows, old.lookup, new.lookup, {c for c in new.nuts_names if len(c) == 5})
    with open(target, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(out)
    print(f"{len(rows)} rows in {source.name} -> {len(out)} in {target.name}: {dict(stats)}")


if __name__ == "__main__":
    main()
