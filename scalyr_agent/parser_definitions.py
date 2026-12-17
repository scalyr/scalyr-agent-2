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
# ------------------------------------------------------------------------
"""Resolves a log's `parser` name to the `lineGroupers` of a local definition file `<name>.json`.

Only the `lineGroupers` array is read, so a full parser definition file can be used as it is.
"""

from __future__ import absolute_import
from __future__ import unicode_literals

import os
import re

import six

import scalyr_agent.scalyr_logging as scalyr_logging
import scalyr_agent.util as scalyr_util
from scalyr_agent.json_lib import JsonArray
from scalyr_agent.json_lib import JsonConversionException
from scalyr_agent.json_lib import JsonObject
from scalyr_agent.line_matcher import LINE_GROUPER_CAPS
from scalyr_agent.line_matcher import LINE_GROUPER_TYPES

log = scalyr_logging.getLogger(__name__)

# parser names can come from pod labels, so they must not be able to leave the directory
_PARSER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*\Z")


class ParserDefinitions(object):
    """Loads and caches the parser definitions in one directory."""

    def __init__(self, directory):
        self.__directory = directory
        self.__cache = {}

    def get_line_groupers(self, parser_name):
        """Returns the `lineGroupers` of `parser_name`, or None if there is no usable definition.

        An invalid definition is logged and treated as missing.  An empty array means no grouping.
        """
        if parser_name not in self.__cache:
            self.__cache[parser_name] = self.__load(parser_name)
        return self.__cache[parser_name]

    def __load(self, parser_name):
        if not isinstance(parser_name, six.string_types) or not _PARSER_NAME_RE.match(
            parser_name
        ):
            log.warning(
                "Ignoring parser definition lookup for invalid parser name %r.",
                parser_name,
            )
            return None

        path = os.path.join(self.__directory, parser_name + ".json")
        if not os.path.isfile(path):
            return None

        try:
            definition = scalyr_util.read_config_file_as_json(path)
            if not isinstance(definition, JsonObject):
                raise ValueError("the file does not contain a JSON object")
            groupers = definition.get("lineGroupers", none_if_missing=True)
            if groupers is None:
                return None
            self.__validate(groupers, path)
            return groupers
        except Exception as e:
            log.warning(
                "Ignoring parser definition %s, its lineGroupers cannot be used: %s",
                path,
                e,
            )
            return None

    @staticmethod
    def __validate(groupers, path):
        """Raises ValueError if the `lineGroupers` array cannot be used."""
        if not isinstance(groupers, JsonArray):
            raise ValueError("lineGroupers must be an array")
        for grouper_index, grouper in enumerate(groupers):
            grouper_label = "lineGroupers[%d]" % grouper_index
            if not isinstance(grouper, JsonObject):
                raise ValueError("%s must be an object" % grouper_label)
            ParserDefinitions.__check_patterns(grouper, grouper_label)
            ParserDefinitions.__drop_invalid_caps(grouper, grouper_label, path)

    @staticmethod
    def __check_patterns(grouper, grouper_label):
        """Raises ValueError unless the grouper has a `start` and exactly one grouper type, all valid regexes."""
        grouper_types = [t for t in LINE_GROUPER_TYPES if t in grouper]
        if "start" not in grouper or len(grouper_types) != 1:
            raise ValueError(
                "%s needs 'start' and exactly one of %s"
                % (grouper_label, ", ".join(LINE_GROUPER_TYPES))
            )
        for pattern_field in ["start"] + grouper_types:
            pattern = grouper.get(pattern_field)
            if not isinstance(pattern, six.string_types) or not pattern:
                raise ValueError(
                    "%s.%s must be a non-empty string" % (grouper_label, pattern_field)
                )
            re.compile(pattern)

    @staticmethod
    def __drop_invalid_caps(grouper, grouper_label, path):
        """Removes a `maxLines` or `maxChars` that is not a positive integer."""
        for cap_field in LINE_GROUPER_CAPS:
            if cap_field in grouper and not ParserDefinitions.__is_valid_cap(
                grouper, cap_field
            ):
                log.warning(
                    "Ignoring %s in %s of parser definition %s: it must be a positive integer",
                    cap_field,
                    grouper_label,
                    path,
                )
                del grouper[cap_field]

    @staticmethod
    def __is_valid_cap(grouper, cap_field):
        """Returns whether the cap converts to a positive integer."""
        try:
            return grouper.get_int(cap_field) >= 1
        except JsonConversionException:
            return False
