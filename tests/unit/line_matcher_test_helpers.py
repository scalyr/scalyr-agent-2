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


def make_matcher(specs, max_line_length=49900, wait=300, **kwargs):
    """Builds a matcher from a list of `lineGroupers` spec dicts."""
    config = JsonObject(lineGroupers=JsonArray(*[JsonObject(spec) for spec in specs]))
    return LineMatcher.create_line_matchers(config, max_line_length, wait, **kwargs)


def drain(matcher, file_like, now=1000.0, wait=300):
    """Returns the raw records emitted until none are left, waiting out `wait` to flush a trailing group."""
    records = []
    while True:
        record = matcher.readline(file_like, now)
        if not record:
            now += 2 * wait
            record = matcher.readline(file_like, now)
            if not record:
                return records
        records.append(record)


def read_records(
    specs, data, enhanced_grouping=True, max_line_length=5 * 1024, wait=5, **kwargs
):
    """Returns `(records, final_position)` for `data` run through a matcher built from `specs`."""
    file_like = io.BytesIO(data)
    matcher = make_matcher(
        specs, max_line_length, wait, enhanced_grouping=enhanced_grouping, **kwargs
    )
    records = drain(matcher, file_like, wait=wait)
    return records, file_like.tell()
