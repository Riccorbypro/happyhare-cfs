# SPDX-License-Identifier: GPL-3.0-only
"""Fluidd gate map parsing and private snapshot storage, without a printer."""

import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from klippy.extras.cfs_happy_hare.gate_profiles import (
    load_mapping, load_profiles, parse_map, save_mapping, save_profiles,
)
from klippy.extras.cfs_happy_hare.protocol import CfsError


ROW = ("{'status':1,'spool_id':-1,'material':'PETG','color':'ffa500ff',"
       "'name':'Fillamentum Orange','temp':260,'speed_override':100}")
PROFILE = dict(spool_id=-1, material="PETG", color="ffa500ff",
               name="Fillamentum Orange", temp=260, speed_override=100)


class GateMapTests(unittest.TestCase):
    def test_fluidd_sparse_map_preserves_alpha_but_never_status(self):
        text = "{2: " + ROW + ",0: " + ROW.replace("ffa500ff", "1122AB") + "}"
        self.assertEqual(parse_map(text), {2: PROFILE, 0: dict(PROFILE, color="1122ab")})
        self.assertEqual(parse_map("  { 1 : " + ROW + " }  "), {1: PROFILE})

    def test_fluidd_edited_temperature_can_be_quoted(self):
        for temp in (100, 260, 290):
            with self.subTest(temp=temp):
                edited = ROW.replace("260", f"'{temp}'")
                rows = parse_map("{0: " + ROW + ",2: " + edited + "}")
                self.assertEqual(rows, {0: PROFILE, 2: dict(PROFILE, temp=temp)})
                self.assertIs(type(rows[2]["temp"]), int)
        for value in ("", "-1", "0", "99", "099", "291", "350", "0260", "+260", "260.0",
                      " 260", "260 ", "2e2", "2_6", "\uff12\uff16\uff10", "260;G28"):
            with self.subTest(value=value), self.assertRaises(CfsError):
                parse_map("{2: " + ROW.replace("260", f"'{value}'") + "}")

    def test_all_sensor_codes_and_unknown_placeholders(self):
        empty = dict(PROFILE, spool_id=0, material="", color="", name="", temp=-1, speed_override=10)
        rows = {gate: dict(empty, status=gate-1, name="Unknown", material="Unknown") for gate in range(4)}
        self.assertEqual(parse_map(str(rows)), {gate: empty for gate in range(4)})
        upper = dict(PROFILE, temp=350, speed_override=200, name="Natural (1.75 mm)", material="PLA+")
        self.assertEqual(parse_map(str({0: dict(upper, status=0)})), {0: upper})
        self.assertEqual(parse_map(str({0: dict(empty, status=0, temp=0)})), {0: dict(empty, temp=0)})

    def test_duplicates_missing_and_extra_fields_are_not_partial_updates(self):
        for text in ("{}", "{4:" + ROW + "}", "{-1:" + ROW + "}", "{'0':" + ROW + "}",
                     "{0:" + ROW + ",0:" + ROW + "}", "{1:" + ROW + ",2:{}}",
                     "{1:" + ROW.replace("'status':1,", "") + "}",
                     "{1:" + ROW.replace("'temp':260", "'temp':260,'temp':260") + "}",
                     "{1:" + ROW.replace("'temp':260", "'temp':260,'extra':0") + "}"):
            with self.subTest(text=text), self.assertRaises(CfsError):
                parse_map(text)

    def test_numeric_type_and_range_checks(self):
        for key, bad_values in {
            "status": (-2, 3, True, "1"), "temp": (-2, 351, False, 260.5, "351"),
            "speed_override": (9, 201, 100.0, "100"), "spool_id": (-2, 2**53, 3.5, True, "260"),
            "color": ("12345", "1234567", "00GG8822", "#123456", " FFFFFF", 123456),
            "material": (None, "X"*65), "name": ("A"*129, 3),
        }.items():
            for value in bad_values:
                row = {**PROFILE, "status": 1, key: value}
                with self.subTest(key=key, value=value), self.assertRaises(CfsError):
                    parse_map("{0:" + json.dumps(row) + "}")
        for number in ("NaN", "Infinity", "-Infinity", "1e999", "0x10", "1+1", "1_000", "9"*300):
            with self.subTest(number=number), self.assertRaises(CfsError):
                parse_map("{0:" + ROW.replace("260", number) + "}")

    def test_no_expressions_escapes_control_characters_or_gcode(self):
        text = "{0:" + ROW + "}"
        for value in (None, b"map", " " * 4096 + text, text + " M112", text + "\nG28",
                      text + "; comment", text.replace("260", "__import__('os').getcwd()"),
                      text.replace("260", "[" * 1000 + "1" + "]" * 1000),
                      text.replace("260", "{" * 1000 + "}" * 1000),
                      text.replace("'status'", "'status\""), text.replace("'PETG'", "'P' 'ETG'")):
            with self.assertRaises(CfsError):
                parse_map(value)
        for label in ("a;G28", "a\nG28", "a\rG28", "a\tG28", "abc\x00", "x\u202e", "a\\u0041",
                      "{{printer}}", "$()", "foo=bar", "<script>", "a#b", "O'Brien"):
            with self.subTest(label=label), self.assertRaises(CfsError):
                parse_map(text.replace("PETG", label))


class ProfileStorageTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.target = self.root / "profiles.json"
        self.rows = {2: PROFILE.copy()}

    def test_atomic_snapshot_roundtrip_replace_and_reset(self):
        self.assertEqual(load_profiles(self.target), {})
        save_profiles(self.target, self.rows)
        self.assertEqual(load_profiles(self.target), self.rows)
        self.assertNotIn('"status"', self.target.read_text())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o600)
        changed = {0: dict(PROFILE, name="Crème 1.75", material="PA6-CF")}
        save_profiles(self.target, changed)
        self.assertEqual(load_profiles(self.target), changed)
        save_profiles(self.target, {})
        self.assertEqual(load_profiles(self.target), {})
        self.assertEqual(list(self.root.iterdir()), [self.target])

    def test_save_revalidates_metadata_before_touching_existing_file(self):
        save_profiles(self.target, self.rows)
        before = self.target.read_bytes()
        for bad in (None, [], {True: PROFILE}, {"1": PROFILE}, {4: PROFILE}, {0: dict(PROFILE, status=1)},
                    {0: dict(PROFILE, spool_id=True)}, {1: dict(PROFILE, name="X;M112")},
                    {2: dict(PROFILE, temp="260")}):
            with self.subTest(bad=bad), self.assertRaises(CfsError):
                save_profiles(self.target, bad)
        self.assertEqual(self.target.read_bytes(), before)

    def test_corrupt_or_unrelated_files_are_never_overwritten(self):
        save_profiles(self.target, self.rows)
        original = self.target.read_bytes()
        for raw in (b"", b"{}", b"\xff", b'{"other":"data"}', b" " * 8193, b"["*1500 + b"]"*1500,
                    original.replace(b'"gates":', b'"gates":{}, "gates":'),
                    original.replace(b'"temp":', b'"temp":-1, "temp":'),
                    original.replace(b'"temp":', b'"status": 0, "temp":'),
                    original.replace(b'"temp": 260', b'"temp": "260"'),
                    original.replace(b'"temp": 260', b'"temp": false')):
            self.target.write_bytes(raw)
            with self.subTest(prefix=raw[:32]):
                with self.assertRaises(CfsError):
                    load_profiles(self.target)
                with self.assertRaises(CfsError):
                    save_profiles(self.target, self.rows)
                self.assertEqual(self.target.read_bytes(), raw)

    def test_link_or_write_failure_retains_data_and_removes_temp(self):
        with patch.object(os, "link", side_effect=OSError("link failed")), self.assertRaises(CfsError):
            save_profiles(self.target, self.rows)
        self.assertFalse(list(self.root.iterdir()))
        save_profiles(self.target, self.rows)
        before = self.target.read_bytes()
        for method in ("fsync", "replace"):
            with self.subTest(method=method):
                with patch.object(os, method, side_effect=OSError("write failed")), self.assertRaises(CfsError):
                    save_profiles(self.target, {})
                self.assertEqual(self.target.read_bytes(), before)
                self.assertEqual(list(self.root.iterdir()), [self.target])

    def test_file_appearing_or_replaced_during_save_wins(self):
        for existing in (False, True):
            with self.subTest(existing=existing), TemporaryDirectory() as folder:
                target = Path(folder) / "profiles.json"
                if existing:
                    save_profiles(target, self.rows)
                def concurrent_write(_fd):
                    unrelated = target.with_name("other")
                    unrelated.write_bytes(b"unrelated")
                    unrelated.replace(target)
                with patch.object(os, "fsync", side_effect=concurrent_write), self.assertRaises(CfsError):
                    save_profiles(target, {})
                self.assertEqual(target.read_bytes(), b"unrelated")
                self.assertEqual(list(target.parent.iterdir()), [target])

    def test_reject_directories_and_hardlinks(self):
        save_profiles(self.target, self.rows)
        other = self.root / "other"
        os.link(self.target, other)
        for path in (self.root, other):
            with self.assertRaises(CfsError):
                load_profiles(path)
            with self.assertRaises(CfsError):
                save_profiles(path, {})
        self.assertEqual(other.read_bytes(), self.target.read_bytes())

    @unittest.skipUnless(os.name == "posix", "Linux ownership, permissions and link handling")
    def test_unsafe_permissions_symlinks_and_special_files(self):
        save_profiles(self.target, self.rows)
        before = self.target.read_bytes()
        link, dangling = self.root / "alias", self.root / "dangling"
        link.symlink_to(self.target)
        dangling.symlink_to(self.root / "absent")
        parent = self.root / "linked_directory"
        parent.symlink_to(self.root, target_is_directory=True)
        fifo = self.root / "fifo"
        os.mkfifo(fifo)
        for path in (link, dangling, parent / self.target.name, fifo):
            with self.subTest(path=path):
                with self.assertRaises(CfsError):
                    load_profiles(path)
                with self.assertRaises(CfsError):
                    save_profiles(path, {})
        self.target.chmod(0o644)
        with self.assertRaises(CfsError):
            load_profiles(self.target)
        with self.assertRaises(CfsError):
            save_profiles(self.target, {})
        self.target.chmod(0o600)
        with patch.object(os, "getuid", return_value=self.target.stat().st_uid + 1), self.assertRaises(CfsError):
            load_profiles(self.target)
        self.assertEqual(self.target.read_bytes(), before)


class ToolMapStorageTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.target = self.root / "tools.json"

    def test_many_to_one_replace_and_reset(self):
        self.assertEqual(load_mapping(self.target), (None, None))
        for mapping, groups in (([0, 1, 2, 3], [1, 1, 0, 0]), ([3, 3, 0, 2], None),
                                (None, [3, 3, 3, 3]), (None, None), ([2, 2, 2, 2], [3, 2, 1, 0])):
            save_mapping(self.target, mapping, groups)
            self.assertEqual(load_mapping(self.target), (mapping, groups))
            self.assertEqual(json.loads(self.target.read_text()),
                             {"format": "happyhare-cfs-tool-map-v1", "mapping": mapping, "groups": groups})
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o600)
        self.assertEqual(list(self.root.iterdir()), [self.target])

    def test_profile_and_tool_map_files_cannot_replace_each_other(self):
        profiles = self.root / "profiles.json"
        save_profiles(profiles, {2: PROFILE})
        save_mapping(self.target, None, None)
        before = profiles.read_bytes(), self.target.read_bytes()
        with self.assertRaises(CfsError):
            load_mapping(profiles)
        with self.assertRaises(CfsError):
            save_mapping(profiles, None, None)
        with self.assertRaises(CfsError):
            load_profiles(self.target)
        with self.assertRaises(CfsError):
            save_profiles(self.target, {})
        self.assertEqual((profiles.read_bytes(), self.target.read_bytes()), before)

    def test_save_rejects_invalid_assignments_without_touching_file(self):
        save_mapping(self.target, [1, 2, 3, 0], [1, 1, 2, 2])
        before = self.target.read_bytes()
        for bad in (False, {}, "0123", (0, 1, 2, 3), [], [0, 1, 2], [0, 1, 2, 3, 0],
                    [-1, 1, 2, 3], [0, 1, 2, 4], [0, True, 2, 3], [0, 1, 2., 3],
                    [0, "1", 2, 3], [0, 1, [2], 3], [0, 1, 2, None]):
            with self.subTest(mapping=bad), self.assertRaises(CfsError):
                save_mapping(self.target, bad, None)
            with self.subTest(groups=bad), self.assertRaises(CfsError):
                save_mapping(self.target, [3, 2, 1, 0], bad)
        self.assertEqual(self.target.read_bytes(), before)

    def test_invalid_snapshot_blocks_load_and_reset(self):
        save_mapping(self.target, None, None)
        raw = self.target.read_bytes()
        for bad in (b"", b"{}", b"\xff", b" " * 8193, raw.replace(b"v1", b"v2"),
                    raw.replace(b'"mapping":', b'"mapping": null, "mapping":'),
                    raw.replace(b'"groups":', b'"groups": null, "groups":'),
                    raw.replace(b'"groups": null, ', b''),
                    raw.replace(b'"groups": null', b'"groups": [0, 1, true, 3]'),
                    raw.replace(b'"mapping": null', b'"mapping": [0, 1, 2, 4]'),
                    raw.replace(b'"mapping":', b'"other": 0, "mapping":'),
                    raw.replace(b"null", b"[0, 1, true, 3]"), raw.replace(b"null", b"[0, 1, -1, 3]"),
                    raw.replace(b"null", b"[0, 1, 2, NaN]"), raw.replace(b"null", b"[0, 1, 2]"),
                    raw.replace(b"null", b"[" * 2000 + b"]" * 2000)):
            with self.subTest(prefix=bad[:80]):
                self.target.write_bytes(bad)
                with self.assertRaises(CfsError):
                    load_mapping(self.target)
                with self.assertRaises(CfsError):
                    save_mapping(self.target, None, None)
                self.assertEqual(self.target.read_bytes(), bad)

    def test_failed_reset_and_linked_targets_preserve_assignments(self):
        save_mapping(self.target, [3, 2, 1, 0], [2, 2, 0, 1])
        before = self.target.read_bytes()
        with patch.object(os, "replace", side_effect=OSError("write failed")), self.assertRaises(CfsError):
            save_mapping(self.target, None, None)
        self.assertEqual(list(self.root.iterdir()), [self.target])
        alias = self.root / "alias"
        if os.name == "posix":
            alias.symlink_to(self.target)
        else:
            os.link(self.target, alias)
        with self.assertRaises(CfsError):
            load_mapping(alias)
        with self.assertRaises(CfsError):
            save_mapping(alias, None, None)
        self.assertEqual(self.target.read_bytes(), before)
