#!/usr/bin/env python3
"""cleanup_coverage.py: which leaked blob types an operation actually removed.

Reads only local files. It never talks to a store or a cluster.

Give it the audit's output from BEFORE an operation (`--classification`, and
optionally `--manifest`) and the store's keys AFTER it (`--after`), and it
reports, per orphan type and per index state, how many leaked keys were there
before and how many are gone. The operation is whatever ran between the two
audits: `POST _snapshot/<repo>/_cleanup`, a snapshot delete, a reclaim run.

`--after` takes either a later audit's `--classification` file or a plain
listing with one key per line. Only its first tab separated column is read,
so both work. A later audit is the easier source, because the classification
file already lists every key the store holds.

WHAT COUNTS AS LEAKED. A key the before-audit filed as `orphaned` (the
manifest), `evidence` (superseded root and shard generations, which the audit
never condemns because it reads them) or `unexplained`. `live` keys are
counted separately, and any live key that disappeared is reported loudly: an
operation that removed a live key is a broken repository, not a coverage gain.

INDEX STATE. An index is REFERENCED when the before-audit filed at least one
key under `indices/<uuid>/` as live, and RETIRED otherwise. Elasticsearch's
cleanup treats the two differently: it deletes a retired index's directory
whole and does not look inside a referenced one. Root keys have no index and
are reported as `root`.

A type counts as covered only when every leaked key of it is gone.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import defaultdict
from typing import Dict, Iterable, List, Optional, Set, TextIO, Tuple

LEAKED = ("orphaned", "evidence", "unexplained")

ROOT_GENERATION = re.compile(r"^index-(0|[1-9][0-9]*)$")
ROOT_SNAPSHOT = re.compile(r"^snap-[^/]+\.dat$")
GLOBAL_METADATA = re.compile(r"^meta-[^/]+\.dat$")
INDEX_METADATA = re.compile(r"^indices/([^/]+)/meta-[^/]+\.dat$")
SHARD_KEY = re.compile(r"^indices/([^/]+)/(0|[1-9][0-9]*)/([^/]+)$")
PART_SUFFIX = re.compile(r"\.part[0-9]+$")

# Report order, and the names the audit's manifest uses where it has one.
TYPES = (
    "segment blob",
    "shard snapshot document",
    "shard generation",
    "index metadata",
    "root snapshot document",
    "global metadata",
    "root generation",
    "other",
)


def key_type(key: str) -> str:
    """The orphan type a key's shape says it is."""
    if ROOT_GENERATION.match(key):
        return "root generation"
    if ROOT_SNAPSHOT.match(key):
        return "root snapshot document"
    if GLOBAL_METADATA.match(key):
        return "global metadata"
    if INDEX_METADATA.match(key):
        return "index metadata"
    match = SHARD_KEY.match(key)
    if match:
        name = PART_SUFFIX.sub("", match.group(3))
        if name.startswith("__"):
            return "segment blob"
        if name.startswith("snap-") and name.endswith(".dat"):
            return "shard snapshot document"
        if name.startswith("index-"):
            return "shard generation"
    return "other"


def index_of(key: str) -> Optional[str]:
    if key.startswith("indices/"):
        parts = key.split("/")
        if len(parts) >= 3:
            return parts[1]
    return None


def _rows(stream: TextIO) -> Iterable[List[str]]:
    """Tab separated rows, skipping the header and `#` marker lines."""
    for number, line in enumerate(stream):
        line = line.rstrip("\n")
        if not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if number == 0 and fields[0] == "key":
            continue
        yield fields


def read_classification(stream: TextIO) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for fields in _rows(stream):
        if len(fields) < 2:
            raise ValueError("classification row without a disposition: %r"
                             % fields[0])
        out[fields[0]] = fields[1]
    return out


def read_keys(stream: TextIO) -> Set[str]:
    return {fields[0] for fields in _rows(stream) if fields[0]}


def read_manifest_categories(stream: TextIO) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for fields in _rows(stream):
        if len(fields) >= 3:
            out[fields[0]] = fields[2]
    return out


Cell = Tuple[str, str]  # (type, index state)


def coverage(before: Dict[str, str], after: Set[str],
             manifest: Optional[Dict[str, str]] = None
             ) -> Tuple[Dict[Cell, List[int]], List[str]]:
    """Per (type, state): [leaked before, leaked removed]; and live keys lost.

    A manifest, when given, must agree with the key shape on every key it
    names. A disagreement means this script's reading of the layout is wrong,
    and a coverage table built on a wrong reading is worse than none.
    """
    referenced = {index_of(k) for k, d in before.items()
                  if d == "live" and index_of(k) is not None}
    cells: Dict[Cell, List[int]] = defaultdict(lambda: [0, 0])
    live_lost: List[str] = []
    for key, disposition in before.items():
        kind = key_type(key)
        if manifest and key in manifest:
            named = manifest[key]
            if named != kind:
                raise ValueError("manifest calls %s a %s but its shape says %s"
                                 % (key, named, kind))
        if disposition == "live":
            if key not in after:
                live_lost.append(key)
            continue
        if disposition not in LEAKED:
            continue
        index = index_of(key)
        if index is None:
            state = "root"
        elif index in referenced:
            state = "referenced"
        else:
            state = "retired"
        cell = cells[(kind, state)]
        cell[0] += 1
        if key not in after:
            cell[1] += 1
    return dict(cells), sorted(live_lost)


def verdict(before: int, removed: int) -> str:
    if before == 0:
        return "not present"
    if removed == before:
        return "covered"
    if removed == 0:
        return "not removed"
    return "partly removed"


def write_report(cells: Dict[Cell, List[int]], live_lost: List[str],
                 out: TextIO) -> None:
    out.write("type\tindex state\tleaked before\tremoved\tleft\tverdict\n")
    for kind in TYPES:
        for state in ("referenced", "retired", "root"):
            if (kind, state) not in cells:
                continue
            before, removed = cells[(kind, state)]
            out.write("%s\t%s\t%d\t%d\t%d\t%s\n" % (
                kind, state, before, removed, before - removed,
                verdict(before, removed)))
    if live_lost:
        out.write("\nLIVE KEYS REMOVED: %d. The operation deleted keys a live "
                  "snapshot referenced. Treat the repository as damaged.\n"
                  % len(live_lost))
        for key in live_lost:
            out.write("  %s\n" % key)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--classification", required=True, metavar="FILE",
                        help="the before-audit's --classification output")
    parser.add_argument("--after", required=True, metavar="FILE",
                        help="keys after the operation: a later "
                             "--classification file or one key per line")
    parser.add_argument("--manifest", metavar="FILE",
                        help="the before-audit's manifest, to cross-check "
                             "its categories against key shapes")
    args = parser.parse_args(argv)
    with open(args.classification, encoding="utf-8") as stream:
        before = read_classification(stream)
    with open(args.after, encoding="utf-8") as stream:
        after = read_keys(stream)
    manifest = None
    if args.manifest:
        with open(args.manifest, encoding="utf-8") as stream:
            manifest = read_manifest_categories(stream)
    try:
        cells, live_lost = coverage(before, after, manifest)
    except ValueError as error:
        sys.stderr.write("refused: %s\n" % error)
        return 2
    write_report(cells, live_lost, sys.stdout)
    return 1 if live_lost else 0


if __name__ == "__main__":
    sys.exit(main())
