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

from scalyr_agent import scalyr_logging
from scalyr_agent.configuration import Configuration
from scalyr_agent.parser_definitions import ParserDefinitions
from scalyr_agent.platform_controller import DefaultPaths
from scalyr_agent.test_base import ScalyrTestCase
from tests.unit.line_matcher_test_helpers import read_records

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SHIPPED_DIR = os.path.join(REPO_ROOT, "config", "parsers.d")
DOCS_DIR = os.path.join(REPO_ROOT, "docs", "parser-definitions")

TRACEBACK = [
    "2026-01-01 10:00:00 ERROR [mod] [f.py:1] boom\n",
    "Traceback (most recent call last):\n",
    '  File "x.py", line 3, in <module>\n',
    "ValueError: boom\n",
    "2026-01-01 10:00:01 INFO [mod] [f.py:2] next\n",
]


def run_client(specs, lines):
    """Returns the messages a real LineMatcher emits for `lines` with enhanced grouping."""
    data = "".join(lines).encode("utf-8")
    records, _ = read_records(specs, data)
    return [record.decode("utf-8").rstrip("\r\n") for record in records]


def _definition_files():
    """The shipped files, then the copy-ready ones, except the copy of `scalyrAgentLog` (it has its own test)."""
    for directory in (SHIPPED_DIR, DOCS_DIR):
        for name in sorted(os.listdir(directory)):
            if not name.endswith(".json"):
                continue
            name = name[: -len(".json")]
            if directory == DOCS_DIR and name == "scalyrAgentLog":
                continue
            yield directory, name


class ParserDefinitionFixturesTest(ScalyrTestCase):
    def test_every_file_loads_with_the_loader(self):
        for directory, name in _definition_files():
            groupers = ParserDefinitions(directory).get_line_groupers(name)
            self.assertTrue(groupers, "%s/%s.json" % (directory, name))

    def test_copy_ready_scalyr_agent_log_matches_the_shipped_file(self):
        shipped = ParserDefinitions(SHIPPED_DIR).get_line_groupers("scalyrAgentLog")
        copy = ParserDefinitions(DOCS_DIR).get_line_groupers("scalyrAgentLog")
        self.assertEqual(shipped, copy)


class ShippedDefaultConfigurationTest(ScalyrTestCase):
    """The shipped `scalyrAgentLog` file reaches the agent's own logs."""

    def setUp(self):
        super(ShippedDefaultConfigurationTest, self).setUp()
        self._dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._dir, True)
        shutil.copytree(SHIPPED_DIR, os.path.join(self._dir, "parsers.d"))

    def _agent_log_configs(self, enhanced=True):
        config_file = os.path.join(self._dir, "agent.json")
        with open(config_file, "w") as f:
            f.write(
                '{api_key: "fake", use_enhanced_line_grouping: %s}'
                % ("true" if enhanced else "false")
            )
        os.chmod(config_file, int("640", 8))
        paths = DefaultPaths(
            "/var/log/scalyr-agent-2",
            "/etc/scalyr-agent-2/agent.json",
            "/var/lib/scalyr-agent-2",
        )
        config = Configuration(config_file, paths, scalyr_logging.getLogger("test"))
        config.parse()
        return config, [
            c for c in config.log_configs if c.get("parser") == "scalyrAgentLog"
        ]

    def test_implicit_agent_logs_group_a_traceback_when_enabled(self):
        _, agent_logs = self._agent_log_configs()
        self.assertTrue(agent_logs)
        for log_config in agent_logs:
            self.assertEqual(1, len(log_config["lineGroupers"]))
        specs = [dict(spec.iteritems()) for spec in agent_logs[0]["lineGroupers"]]
        records = run_client(specs, TRACEBACK)
        self.assertEqual(
            [
                "".join(TRACEBACK[:4]).rstrip("\n"),
                TRACEBACK[4].rstrip("\n"),
            ],
            records,
        )

    def test_implicit_agent_logs_have_no_groupers_when_disabled_or_without_the_file(
        self,
    ):
        _, agent_logs = self._agent_log_configs(enhanced=False)
        self.assertTrue(agent_logs)
        for log_config in agent_logs:
            self.assertEqual(0, len(log_config["lineGroupers"]))

        os.remove(os.path.join(self._dir, "parsers.d", "scalyrAgentLog.json"))
        _, agent_logs = self._agent_log_configs()
        self.assertTrue(agent_logs)
        for log_config in agent_logs:
            self.assertEqual(0, len(log_config["lineGroupers"]))
