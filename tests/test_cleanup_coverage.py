#!/usr/bin/env python3
"""cleanup_coverage.py must file each key under the right type and state.

A coverage table that puts a segment blob under the wrong index state would
report Elasticsearch's cleanup as covering something it never touched.
"""
import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cleanup_coverage as cc

BEFORE = (
    "key\tdisposition\tdetail\n"
    "index-9\tlive\tx\n"
    "index-3\tevidence\tx\n"
    "snap-live.dat\tlive\tx\n"
    "meta-dead.dat\tunexplained\tx\n"
    "indices/KEPT/0/__live\tlive\tx\n"
    "indices/KEPT/0/__gone.part0\torphaned\tx\n"
    "indices/KEPT/0/snap-dead.dat\torphaned\tx\n"
    "indices/KEPT/meta-dead.dat\torphaned\tx\n"
    "indices/RETIRED/1/__old\tunexplained\tx\n"
    "indices/RETIRED/1/index-abc\tunexplained\tx\n"
    "stray-object\toutside-model\tx\n")


def table(after_keys):
    before = cc.read_classification(io.StringIO(BEFORE))
    cells, lost = cc.coverage(before, set(after_keys))
    return cells, lost


class KeyTypes(unittest.TestCase):

    def test_every_layout_shape(self):
        cases = {
            "index-12": "root generation",
            "snap-u.dat": "root snapshot document",
            "meta-u.dat": "global metadata",
            "indices/i/meta-x.dat": "index metadata",
            "indices/i/0/__a": "segment blob",
            "indices/i/0/__a.part3": "segment blob",
            "indices/i/0/snap-u.dat": "shard snapshot document",
            "indices/i/0/index-g": "shard generation",
            "tests-x/master.dat": "other",
        }
        for key, kind in cases.items():
            self.assertEqual(cc.key_type(key), kind, key)


class Coverage(unittest.TestCase):

    def test_referenced_and_retired_indices_are_kept_apart(self):
        after = ["index-9", "snap-live.dat", "indices/KEPT/0/__live",
                 "indices/KEPT/0/__gone.part0", "indices/KEPT/meta-dead.dat"]
        cells, lost = table(after)
        self.assertEqual(lost, [])
        self.assertEqual(cells[("segment blob", "referenced")], [1, 0])
        self.assertEqual(cells[("segment blob", "retired")], [1, 1])
        self.assertEqual(cells[("shard snapshot document", "referenced")],
                         [1, 1])
        self.assertEqual(cells[("index metadata", "referenced")], [1, 0])
        self.assertEqual(cells[("root generation", "root")], [1, 1])
        self.assertNotIn(("other", "root"), cells)

    def test_a_removed_live_key_is_reported(self):
        cells, lost = table(["index-9", "snap-live.dat"])
        self.assertEqual(lost, ["indices/KEPT/0/__live"])

    def test_a_manifest_that_disagrees_with_the_shape_is_refused(self):
        before = cc.read_classification(io.StringIO(BEFORE))
        with self.assertRaises(ValueError):
            cc.coverage(before, set(),
                        {"indices/KEPT/0/__gone.part0": "index metadata"})


if __name__ == "__main__":
    unittest.main()
