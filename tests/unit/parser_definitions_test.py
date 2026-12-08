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

import os
import shutil
import tempfile

import mock

from scalyr_agent.parser_definitions import ParserDefinitions
from scalyr_agent.test_base import ScalyrTestCase


class ParserDefinitionsTest(ScalyrTestCase):
    def setUp(self):
        super(ParserDefinitionsTest, self).setUp()
        self._root = tempfile.mkdtemp()
        self._dir = os.path.join(self._root, "parsers.d")
        os.makedirs(self._dir)
        patcher = mock.patch("scalyr_agent.parser_definitions.log")
        self._log = patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self._root, True)

    def _write(self, name, contents, directory=None):
        path = os.path.join(directory or self._dir, name)
        with open(path, "w") as f:
            f.write(contents)
        return path

    def _load(self, name):
        return ParserDefinitions(self._dir).get_line_groupers(name)

    def test_full_definition_file_with_comments_loads(self):
        self._write(
            "mysqlSlowQueryLog.json",
            """{
          // a comment
          formats: [ { format: "$x$" } ],
          attributes: { a: 1 },
          lineGroupers: [
            /* block comment */
            { start: "^# Time", haltBefore: "^# Time", },
            { start: "^# User@Host", haltBefore: "^# Time", },
            { start: "^a", continuePast: "\\\\\\\\$" },
          ],
        }""",
        )
        groupers = self._load("mysqlSlowQueryLog")
        self.assertEqual(len(groupers), 3)
        self.assertEqual(groupers[0]["start"], "^# Time")
        self.assertEqual(groupers[1]["haltBefore"], "^# Time")
        self.assertEqual(groupers[2]["continuePast"], "\\\\$")
        self.assertEqual(self._log.warning.call_count, 0)

    def test_missing_definition_is_none_without_warning(self):
        self.assertIsNone(self._load("nosuchparser"))
        self.assertEqual(self._log.warning.call_count, 0)

    def test_hostile_names_never_touch_the_filesystem(self):
        self._write(
            "x.json",
            '{lineGroupers: [{start: "^a", continueThrough: "^b"}]}',
            self._root,
        )
        self._write(
            ".hidden.json", '{lineGroupers: [{start: "^a", continueThrough: "^b"}]}'
        )
        with mock.patch(
            "scalyr_agent.parser_definitions.scalyr_util.read_config_file_as_json"
        ) as reader:
            for name in [
                "../x",
                "a/b",
                ".hidden",
                "..",
                "",
                "café",
                "a.b",
                "-lead",
                "a b",
                "abc\n",
                None,
                5,
            ]:
                self.assertIsNone(self._load(name), name)
            self.assertEqual(reader.call_count, 0)
        self.assertEqual(self._log.warning.call_count, 12)

    def test_invalid_definition_degrades_with_one_warning(self):
        for i, body in enumerate(
            [
                "{ lineGroupers: [ ",
                "[1, 2]",
                '{lineGroupers: [{start: "^a", continueThrough: "("}]}',
                '{lineGroupers: "nope"}',
                '{lineGroupers: ["x"]}',
                '{lineGroupers: [{start: "^a"}]}',
                '{lineGroupers: [{continueThrough: "^b"}]}',
                '{lineGroupers: [{start: "^a", continueThrough: "^b", haltWith: "^c"}]}',
                '{lineGroupers: [{start: 1, continueThrough: "^b"}]}',
                '{lineGroupers: [{start: "", continueThrough: "^b"}]}',
                '{lineGroupers: [{start: "^a", continueThrough: ""}]}',
            ]
        ):
            self._log.reset_mock()
            self._write("m%d.json" % i, body)
            self.assertIsNone(self._load("m%d" % i), body)
            self.assertEqual(self._log.warning.call_count, 1, body)

    def test_invalid_cap_is_dropped_and_the_grouper_is_kept_with_one_warning(self):
        for i, (field, value) in enumerate(
            [
                ("maxLines", "0"),
                ("maxLines", "-1"),
                ("maxChars", '"abc"'),
                ("maxChars", "true"),
            ]
        ):
            self._log.reset_mock()
            self._write(
                "c%d.json" % i,
                '{lineGroupers: [{start: "^a", continueThrough: "^b", %s: %s}]}'
                % (field, value),
            )
            groupers = self._load("c%d" % i)
            self.assertEqual(len(groupers), 1, (field, value))
            self.assertEqual(groupers[0]["start"], "^a")
            self.assertNotIn(field, groupers[0], (field, value))
            self.assertEqual(self._log.warning.call_count, 1, (field, value))

    def test_valid_caps_are_kept_and_a_bad_cap_does_not_remove_them(self):
        self._write(
            "caps.json",
            '{lineGroupers: ['
            '{start: "^a", continueThrough: "^b", maxLines: 3, maxChars: "100"}, '
            '{start: "^c", continueThrough: "^d", maxLines: 0, maxChars: 50}]}',
        )
        groupers = self._load("caps")
        self.assertEqual(groupers[0]["maxLines"], 3)
        self.assertEqual(groupers[0]["maxChars"], "100")
        self.assertNotIn("maxLines", groupers[1])
        self.assertEqual(groupers[1]["maxChars"], 50)
        self.assertEqual(self._log.warning.call_count, 1)

    def test_file_without_line_groupers_is_none(self):
        self._write("plain.json", '{formats: [{format: "$x$"}]}')
        self.assertIsNone(self._load("plain"))
        self.assertEqual(self._log.warning.call_count, 0)

    def test_explicit_empty_is_returned_as_empty(self):
        self._write("none.json", "{lineGroupers: []}")
        groupers = self._load("none")
        self.assertIsNotNone(groupers)
        self.assertEqual(len(groupers), 0)

    def test_result_is_cached_per_instance(self):
        self._write("c.json", '{lineGroupers: [{start: "^a", continueThrough: "^b"}]}')
        defs = ParserDefinitions(self._dir)
        first = defs.get_line_groupers("c")
        with mock.patch(
            "scalyr_agent.parser_definitions.scalyr_util.read_config_file_as_json"
        ) as reader:
            self.assertIs(defs.get_line_groupers("c"), first)
            self.assertIsNone(defs.get_line_groupers("absent"))
            self.assertIsNone(defs.get_line_groupers("absent"))
            self.assertEqual(reader.call_count, 0)
