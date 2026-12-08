# Copyright 2026 Scalyr Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import absolute_import
from __future__ import unicode_literals

import time
import unittest

from scalyr_agent.enhanced_line_grouper import EnhancedContinuePast
from scalyr_agent.enhanced_line_grouper import EnhancedContinueThrough
from scalyr_agent.enhanced_line_grouper import EnhancedHaltBefore
from scalyr_agent.enhanced_line_grouper import EnhancedHaltWith
from tests.unit import line_matcher_test
from tests.unit.line_matcher_test_helpers import read_records


# The below runs the rule tests of `line_matcher_test` against the enhanced classes.
# Skips tests of behavior the enhanced reader changes.
LEGACY_ONLY = "legacy behavior that enhanced grouping changes"


class EnhancedContinueThroughTestCase(line_matcher_test.ContinueThroughTestCase):
    matcher_class = EnhancedContinueThrough

    @unittest.skip(LEGACY_ONLY)
    def test_first_line_match_second_line_no_match(self):
        pass

    @unittest.skip(LEGACY_ONLY)
    def test_too_long_after_matching_continue(self):
        pass


class EnhancedContinuePastTestCase(line_matcher_test.ContinuePastTestCase):
    matcher_class = EnhancedContinuePast

    @unittest.skip(LEGACY_ONLY)
    def test_too_long_after_matching_continue(self):
        pass


class EnhancedHaltBeforeTestCase(line_matcher_test.HaltBeforeTestCase):
    matcher_class = EnhancedHaltBefore

    @unittest.skip(LEGACY_ONLY)
    def test_too_long_after_matching_continue(self):
        pass

    @unittest.skip(LEGACY_ONLY)
    def test_too_long_after_matching_partial_halt(self):
        pass


class EnhancedHaltWithTestCase(line_matcher_test.HaltWithTestCase):
    matcher_class = EnhancedHaltWith

    @unittest.skip(LEGACY_ONLY)
    def test_too_long_after_matching_continue(self):
        pass


class EnhancedGroupingTestCase(unittest.TestCase):
    """The grouping behavior selected by `enhanced_grouping`."""

    HALT_BEFORE = [{"start": "^2026", "haltBefore": "^2026"}]
    HALT_BEFORE_DATA = b"2026 a\n  cont\n2026 b\n2026 c\n2026 d\n"

    def test_halt_before_loses_no_line_when_enhanced(self):
        records, position = read_records(
            self.HALT_BEFORE, self.HALT_BEFORE_DATA, True
        )
        self.assertEqual(
            [b"2026 a\n  cont\n", b"2026 b\n", b"2026 c\n", b"2026 d\n"], records
        )
        self.assertEqual(len(self.HALT_BEFORE_DATA), position)

    HALT_WITH = [{"start": "^SELECT", "haltWith": ";$"}]
    HALT_WITH_DATA = b"SELECT 1;\nSELECT 2\nFROM t;\nother\n"

    def test_halt_with_start_line_that_halts_ends_alone_when_enhanced(self):
        records, _ = read_records(self.HALT_WITH, self.HALT_WITH_DATA, True)
        self.assertEqual([b"SELECT 1;\n", b"SELECT 2\nFROM t;\n", b"other\n"], records)

    FIRST_START = [
        {"start": "X", "continueThrough": "Q"},
        {"start": "Z", "continueThrough": "Y"},
    ]

    def test_first_start_commitment_when_enhanced(self):
        records, _ = read_records(self.FIRST_START, b"dXZ\nbY\n", True)
        self.assertEqual([b"dXZ\n", b"bY\n"], records)

    def test_an_unfinished_start_line_is_held_back_until_it_is_complete(self):
        line = line_matcher_test.make_string(b"2026 a")
        matcher = EnhancedHaltBefore("^2026", "^2026")
        current_time = time.time()

        self.assertEqual(b"", matcher.readline(line, current_time))

        line = line_matcher_test.append_string(line, b"bc\n2026 b\n")
        self.assertEqual(b"2026 abc\n", matcher.readline(line, current_time))


def strip_prefix_extractor(record):
    """A fake message extractor: the message is the record without a leading `PFX `."""
    assert record, "the extractor must not be called for an empty read"
    if record.startswith(b"PFX "):
        return record[4:]
    return None


def read_all_extracted(specs, data):
    return read_records(specs, data, message_extractor=strip_prefix_extractor)[0]


class MessageExtractorTestCase(unittest.TestCase):
    """Patterns are matched against the extracted message while the raw bytes are returned."""

    def test_patterns_match_the_message_and_raw_bytes_are_returned(self):
        specs = [{"start": "^2026", "continueThrough": "^ "}]
        data = b"PFX 2026 a\nPFX   cont\nPFX 2026 b\n"
        self.assertEqual(
            [b"PFX 2026 a\nPFX   cont\n", b"PFX 2026 b\n"],
            read_all_extracted(specs, data),
        )

    def test_halt_with_start_line_that_halts_ends_alone_on_the_message(self):
        specs = [{"start": "^SELECT", "haltWith": ";$"}]
        data = b"PFX SELECT 1;\nPFX SELECT 2\nPFX FROM t;\n"
        self.assertEqual(
            [b"PFX SELECT 1;\n", b"PFX SELECT 2\nPFX FROM t;\n"],
            read_all_extracted(specs, data),
        )

    def test_extractor_returning_none_falls_back_to_the_raw_record(self):
        specs = [{"start": "^2026", "continueThrough": "^ "}]
        data = b"2026 a\n  cont\n2026 b\n"
        self.assertEqual(
            [b"2026 a\n  cont\n", b"2026 b\n"], read_all_extracted(specs, data)
        )


class GroupCapsTestCase(unittest.TestCase):
    """Per-spec `maxLines`/`maxChars` caps."""

    @staticmethod
    def groups(specs, lines, enhanced_grouping=True, max_line_length=5 * 1024):
        data = "".join(line + "\n" for line in lines.split(" ")).encode("utf-8")
        records, _ = read_records(specs, data, enhanced_grouping, max_line_length)
        return [r.decode("utf-8").rstrip("\n").replace("\n", "$") for r in records]

    CONTINUE_PAST = {"start": "X", "continuePast": "Y"}

    def spec(self, **caps):
        return [dict(self.CONTINUE_PAST, **caps)]

    def test_max_lines_ends_the_group_and_later_lines_are_reevaluated(self):
        # A numeric string, which configuration and parser definitions accept, is read as a number
        for max_lines in (3, "3"):
            self.assertEqual(
                ["aX$bY$cY", "dY", "eY"],
                self.groups(self.spec(maxLines=max_lines), "aX bY cY dY eY"),
            )
        self.assertEqual(["aX", "bY"], self.groups(self.spec(maxLines=1), "aX bY"))

    def test_max_chars_counts_joins_and_allows_exactly_the_limit(self):
        self.assertEqual(
            ["abcX$0Y$de"], self.groups(self.spec(maxChars=10), "abcX 0Y de")
        )
        self.assertEqual(
            ["abcX$0Y", "def"], self.groups(self.spec(maxChars=10), "abcX 0Y def")
        )

    def test_a_line_longer_than_max_chars_is_not_combined(self):
        # A start line that does not fit is emitted alone, and so is a continuation line that does not fit
        self.assertEqual(
            ["012345678901X", "abc", "def"],
            self.groups(self.spec(maxChars=10), "012345678901X abc def"),
        )
        self.assertEqual(
            ["abcX", "012345678901Y", "def"],
            self.groups(self.spec(maxChars=10), "abcX 012345678901Y def"),
        )

    def test_caps_apply_only_to_groups_started_by_their_own_spec(self):
        specs = [
            {"start": "^X", "continueThrough": "^Y", "maxLines": 2},
            {"start": "^Z", "continueThrough": "^Y"},
        ]
        self.assertEqual(
            ["X1$Y2", "Y3", "Z1$Y2$Y3$Y4"],
            self.groups(specs, "X1 Y2 Y3 Z1 Y2 Y3 Y4"),
        )

    def test_the_byte_budget_ends_the_group_when_it_is_reached_first(self):
        lines = " ".join(["a1X"] + ["bY"] * 20)
        capped = self.spec(maxLines=1000, maxChars=100000)
        records = self.groups(capped, lines, max_line_length=30)
        self.assertGreater(len(records), 1)
        for record in records:
            self.assertLessEqual(len(record.replace("$", "\n")) + 1, 30)

    def test_caps_are_ignored_without_enhanced_grouping(self):
        self.assertEqual(
            self.groups(self.spec(), "aX bY cY dY eY", enhanced_grouping=False),
            self.groups(
                self.spec(maxLines=2, maxChars=3),
                "aX bY cY dY eY",
                enhanced_grouping=False,
            ),
        )


class ByteBudgetTestCase(unittest.TestCase):
    """With `enhanced_grouping` an over-budget group ends at its last complete line."""

    SPECS = [{"start": "^S", "continueThrough": "^"}]
    LINE = b"Sa\n"

    def read_all(self, data, budget, enhanced_grouping, specs=None):
        return read_records(specs or self.SPECS, data, enhanced_grouping, budget)[0]

    def test_enhanced_chunks_end_on_line_boundaries_and_lose_nothing(self):
        data = self.LINE * 100
        # A budget of 100 cuts the last line, and 90 ends exactly on a line boundary
        for budget in (100, 90):
            records = self.read_all(data, budget, True)
            self.assertEqual(data, b"".join(records), budget)
            self.assertGreater(len(records), 1, budget)
            for record in records:
                self.assertTrue(record.endswith(b"\n"), budget)
                self.assertLessEqual(len(record), budget)

    def test_enhanced_second_line_that_fills_the_budget_is_joined_only_if_it_continues(
        self,
    ):
        specs = [{"start": "^S", "continueThrough": "^ "}]
        # "S1\n" leaves 7 bytes of the budget, which the 7 byte second line fills exactly
        self.assertEqual(
            [b"S1\n", b"x23456\n"], self.read_all(b"S1\nx23456\n", 10, True, specs)
        )
        self.assertEqual(
            [b"S1\n x2345\n"], self.read_all(b"S1\n x2345\n", 10, True, specs)
        )

    def test_enhanced_oversized_continuation_line_is_not_split_into_the_group(self):
        data = b"S1\n" + b" " + b"x" * 199 + b"\nS2\n"
        records = self.read_all(data, 50, True)
        self.assertEqual(data, b"".join(records))
        self.assertEqual(b"S1\n", records[0])
