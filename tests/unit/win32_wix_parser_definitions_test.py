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
"""The Windows builder copies `config/parsers.d`, but only components declared in `win32/scalyr_agent.wxs` reach the MSI."""

from __future__ import absolute_import
from __future__ import unicode_literals

import os
import xml.etree.ElementTree as ET
from collections import Counter

from scalyr_agent.test_base import ScalyrTestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WXS_PATH = os.path.join(REPO_ROOT, "win32", "scalyr_agent.wxs")
PARSERS_DIR = os.path.join(REPO_ROOT, "config", "parsers.d")
WIX = "{http://schemas.microsoft.com/wix/2006/wi}"
PARSER_SOURCE_PREFIX = "Scalyr\\config\\parsers.d\\"


class WixParserDefinitionsTest(ScalyrTestCase):
    def setUp(self):
        super(WixParserDefinitionsTest, self).setUp()
        self._root = ET.parse(WXS_PATH).getroot()

    def test_every_shipped_definition_has_a_matching_component(self):
        shipped = sorted(
            name for name in os.listdir(PARSERS_DIR) if name.endswith(".json")
        )
        self.assertTrue(shipped)
        files = []
        for component in self._parser_components():
            component_files = component.findall(WIX + "File")
            self.assertEqual(1, len(component_files), component.get("Id"))
            self.assertEqual("yes", component_files[0].get("KeyPath"))
            files.append(component_files[0])
        self.assertEqual(
            [(name, PARSER_SOURCE_PREFIX + name) for name in shipped],
            sorted((f.get("Name"), f.get("Source")) for f in files),
        )

    def _parser_components(self):
        return [
            component
            for directory_ref in self._root.iter(WIX + "DirectoryRef")
            if directory_ref.get("Id") == "DEFAULTAPPPARSERSD"
            for component in directory_ref.findall(WIX + "Component")
        ]

    def test_parsers_directory_is_declared_under_the_config_directory(self):
        config_directories = [
            directory
            for directory in self._root.iter(WIX + "Directory")
            if directory.get("Id") == "DEFAULTAPPCONFIG"
        ]
        self.assertEqual(1, len(config_directories))
        children = {
            child.get("Name"): child.get("Id")
            for child in config_directories[0].findall(WIX + "Directory")
        }
        self.assertEqual("DEFAULTAPPPARSERSD", children["parsers.d"])

    def test_component_guids_and_ids_are_unique(self):
        guids = [
            component.get("Guid").upper()
            for component in self._root.iter(WIX + "Component")
        ]
        ids = [component.get("Id") for component in self._root.iter(WIX + "Component")]
        file_ids = [
            file_element.get("Id") for file_element in self._root.iter(WIX + "File")
        ]
        for values in (guids, ids, file_ids):
            self.assertEqual([], [v for v, n in Counter(values).items() if n > 1])

    def test_every_parser_definition_component_is_referenced_in_the_feature(self):
        feature = next(self._root.iter(WIX + "Feature"))
        referenced = {r.get("Id") for r in feature.findall(WIX + "ComponentRef")}
        for component in self._root.iter(WIX + "Component"):
            if any(
                f.get("Source", "").startswith(PARSER_SOURCE_PREFIX)
                for f in component.findall(WIX + "File")
            ):
                self.assertIn(component.get("Id"), referenced)
