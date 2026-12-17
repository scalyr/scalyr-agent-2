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
"""Shared helpers for tests that run the `LineMatcher`."""

from __future__ import absolute_import
from __future__ import unicode_literals

import io

from scalyr_agent.json_lib import JsonArray
from scalyr_agent.json_lib import JsonObject
from scalyr_agent.line_matcher import LineMatcher


def make_matcher(groupers, max_line_length=49900, wait=300, **kwargs):
    """Builds a matcher from a list of `lineGroupers` entries."""
    config = JsonObject(lineGroupers=JsonArray(*[JsonObject(grouper) for grouper in groupers]))
    return LineMatcher.create_line_matchers(config, max_line_length, wait, **kwargs)


def _readline(matcher, file_like, now, capped_matcher_indexes):
    """Reads once.  With `capped_matcher_indexes`, passes the matcher recorded for the current position as the forced start."""
    if capped_matcher_indexes is None:
        return matcher.readline(file_like, now)
    return matcher.readline(
        file_like, now, forced_start_matcher_index=capped_matcher_indexes.get(file_like.tell())
    )


def drain(matcher, file_like, now=1000.0, wait=300, forced_starts=False):
    """Returns the raw records emitted until none are left, waiting out `wait` to flush a trailing group.
    With `forced_starts`, emulates the position map of `LogFileIterator`.
    """
    records = []
    capped_matcher_indexes = {} if forced_starts else None
    while True:
        record = _readline(matcher, file_like, now, capped_matcher_indexes)
        if not record:
            now += 2 * wait
            record = _readline(matcher, file_like, now, capped_matcher_indexes)
            if not record:
                return records
        if forced_starts and matcher.capped_matcher_index is not None:
            capped_matcher_indexes[file_like.tell()] = matcher.capped_matcher_index
        records.append(record)


def read_once(groupers, data, now=1000.0):
    """Returns `(matcher, record)` for the first read of `data` by an enhanced matcher built from `groupers`."""
    matcher = make_matcher(groupers, enhanced_grouping=True)
    return matcher, matcher.readline(io.BytesIO(data), now)


def encode_lines(lines):
    """Returns the bytes of the space separated `lines`, one per line."""
    return "".join(line + "\n" for line in lines.split(" ")).encode("utf-8")


def show_groups(records):
    """Returns the records as text with the line breaks inside a group shown as `$`."""
    return [r.decode("utf-8").rstrip("\n").replace("\n", "$") for r in records]


def read_records(
    groupers, data, enhanced_grouping=True, max_line_length=5 * 1024, wait=5, **kwargs
):
    """Returns `(records, final_position)` for `data` run through a matcher built from `groupers`."""
    file_like = io.BytesIO(data)
    matcher = make_matcher(
        groupers, max_line_length, wait, enhanced_grouping=enhanced_grouping, **kwargs
    )
    records = drain(matcher, file_like, wait=wait)
    return records, file_like.tell()
