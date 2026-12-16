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
"""Line groupers used with `use_enhanced_line_grouping`.

`EnhancedLineGrouper` replaces the `LineGrouper` reader in `line_matcher.py` and keeps its rules (`ContinueThrough`,
`ContinuePast`, `HaltBefore`, `HaltWith`).  Unlike the original it never drops a line, ends a `haltWith` start line
that also halts, honors `maxLines`/`maxChars`, and can match on a message extracted from a record.
"""

from __future__ import absolute_import
from __future__ import unicode_literals

from scalyr_agent.line_matcher import ContinuePast
from scalyr_agent.line_matcher import ContinueThrough
from scalyr_agent.line_matcher import HaltBefore
from scalyr_agent.line_matcher import HaltWith
from scalyr_agent.line_matcher import LineGrouper
from scalyr_agent.line_matcher import LineMatcher


class EnhancedLineGrouper(LineGrouper):
    """Reads a group of lines for the rules of the grouper type it is combined with."""

    def __init__(self, *args, **kwargs):
        """
        @param message_extractor: Optional function from a raw record to the message (bytes, or None) that the
            patterns are matched against
        @param max_lines: The most lines a group may hold, or None for no limit
        @param max_chars: The most characters a group may hold, or None for no limit
        The other arguments are those of `LineGrouper`.
        """
        self._message_extractor = kwargs.pop("message_extractor", None)
        self._max_lines = kwargs.pop("max_lines", None)
        self._max_chars = kwargs.pop("max_chars", None)
        super(EnhancedLineGrouper, self).__init__(*args, **kwargs)

    def _readline(self, file_like, max_length=0, forced_start=False):
        """Takes a file_like object (e.g. anything conforming to python's file interface)
        and returns either a full line, or a partial line.
        @param file_like: a file like object (e.g. StringIO)
        @param max_length: the maximum length to read from the file_like object
        @param forced_start: Whether the line at the current position starts a group because it hit a cap.

        @returns - (string,bool) the content read from the file_like object and whether
        this is a partial line or not.  This function always returns either an empty string ''
        or a complete multi-line string.  Sets `ended_at_cap` for the caller to read.
        """
        # default to our own max_line_length if no max_length is specified
        if max_length == 0:
            max_length = self.max_line_length

        # set by `_continues` when a cap was hit so the next group continues this one
        self.ended_at_cap = False

        start_offset = file_like.tell()
        start_line, partial = LineMatcher._readline(self, file_like, max_length)

        # the line is still being written
        if partial:
            return start_line, True

        # NOTE: When decoding line data we simply ignore any invalid or partial unicode sequences
        # This way we still ingest rest of the data even if part of it is malformed or corrupted.
        start_text = self._match_text(start_line)
        if forced_start:
            # if a cap was hit, this line starts the next one under the previous matcher without a `start` match
            if not start_line:
                return b"", False
            self._begin_forced_group()
        else:
            if not self._start_line(start_text):
                file_like.seek(start_offset)
                return b"", False
            if self._ends_on_start(start_text):
                return start_line, False

        max_length -= len(start_line)
        next_offset = file_like.tell()
        next_line, next_partial = LineMatcher._readline(self, file_like, max_length)

        # there is no second line yet, so wait for the group to grow
        if not next_line:
            return start_line, True

        group_lines = 1
        group_chars = self._cap_length(start_text)
        next_text = self._match_text(next_line)

        # the second line reaches the byte budget
        if max_length - len(next_line) <= 0:
            if next_partial or not self._continues(next_text, group_lines, group_chars):
                file_like.seek(next_offset)
                return start_line, False
            return start_line + next_line, False

        if not self._continues(next_text, group_lines, group_chars):
            if next_partial:
                # the line is still being written and is read again
                self.ended_at_cap = False
            file_like.seek(next_offset)
            return start_line, False

        group = start_line
        cont = True
        budget_reached = False
        partial = False
        while cont and next_line and max_length > 0:
            group += next_line
            group_lines += 1
            group_chars += 1 + self._cap_length(next_text)
            max_length -= len(next_line)
            next_offset = file_like.tell()
            if max_length > 0:
                next_line, partial = LineMatcher._readline(self, file_like, max_length)
                next_text = self._match_text(next_line)
                # only a complete line can continue the group
                cont = not partial and self._continues(
                    next_text, group_lines, group_chars
                )
                budget_reached = max_length - len(next_line) <= 0

        # the line that ended the group is read again by the next call
        file_like.seek(next_offset)

        # a group cut by the byte budget ends at its last complete line, otherwise it is partial while it continues
        return group, (partial or cont) and not budget_reached

    def _match_text(self, record):
        """Returns the text the patterns are matched against: the extracted message, or else the record itself.
        @param record - a raw record, as bytes
        """
        if self._message_extractor is not None and record:
            message = self._message_extractor(record)
            if message is not None:
                record = message
        return record.decode("utf-8", self.DECODE_ERRORS_VALUE)

    def _continues(self, next_text, group_lines, group_chars):
        """Returns whether the next line matches the continuation pattern and fits under the caps.
        Sets ended_at_cap when the rule should include the line but we hit a cap."""
        if not self._continue_line(next_text):
            return False
        if self._group_is_full(group_lines, group_chars, next_text):
            self.ended_at_cap = True
            return False
        return True

    def _group_is_full(self, group_lines, group_chars, next_text):
        """Returns whether adding the next line would exceed `maxLines` or `maxChars`.  Each line join counts as
        one character.
        """
        if self._max_lines is not None and group_lines >= self._max_lines:
            return True
        if self._max_chars is not None:
            return group_chars + 1 + self._cap_length(next_text) > self._max_chars
        return False

    def _cap_length(self, text):
        """Returns the length of a line counted against `maxChars`, without its line break."""
        if self._max_chars is None:
            return 0
        return len(text.rstrip("\r\n"))

    def _ends_on_start(self, line):
        """Returns whether a line that starts a multiline also ends it.  Defaults to false."""
        return False

    def _begin_forced_group(self):
        """Starts a group for a forced start without invoking `start_line`."""


class EnhancedContinueThrough(ContinueThrough, EnhancedLineGrouper):
    """The `continueThrough` rules with the enhanced reader."""


class EnhancedContinuePast(ContinuePast, EnhancedLineGrouper):
    """The `continuePast` rules with the enhanced reader."""


class EnhancedHaltBefore(HaltBefore, EnhancedLineGrouper):
    """The `haltBefore` rules with the enhanced reader."""


class EnhancedHaltWith(HaltWith, EnhancedLineGrouper):
    """The `haltWith` rules with the enhanced reader."""

    def _ends_on_start(self, line):
        return self._continuation_pattern.search(line) is not None


# the enhanced classes by grouper type, in the same precedence as `_GROUPER_CLASSES`
ENHANCED_GROUPER_CLASSES = (
    ("continueThrough", EnhancedContinueThrough),
    ("continuePast", EnhancedContinuePast),
    ("haltBefore", EnhancedHaltBefore),
    ("haltWith", EnhancedHaltWith),
)
